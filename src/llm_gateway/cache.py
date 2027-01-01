"""In-memory response cache keyed on a hash of the request."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Generic, TypeVar

from .providers.base import ProviderRequest

V = TypeVar("V")


def request_hash(
    provider: str, model: str, request: ProviderRequest, *, client: str | None = None
) -> str:
    """Return a stable SHA-256 hex digest identifying a provider request.

    The payload is serialised as canonical JSON (sorted keys, fixed
    separators) so logically equal requests always hash the same. Passing
    ``client`` makes the digest specific to that client, so clients cannot
    receive each other's cached answers.
    """
    payload: dict[str, object] = {
        "provider": provider,
        "model": model,
        "max_tokens": request.max_tokens,
        "messages": [[m.role, m.content] for m in request.messages],
    }
    if request.params is not None:
        # A Messages request: everything the caller sent decides the answer.
        payload["params"] = request.params
    if client is not None:
        payload["client"] = client
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class TTLCache(Generic[V]):
    """A small thread-safe cache with per-entry expiry and a size bound.

    Entries expire ``ttl_seconds`` after they are stored. When the cache is
    full the oldest entry is evicted. A TTL of ``0`` disables caching.
    """

    def __init__(
        self,
        ttl_seconds: float,
        max_entries: int = 1024,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self.ttl_seconds = float(ttl_seconds)
        self.max_entries = max_entries
        self._clock = clock
        self._entries: OrderedDict[str, tuple[float, V]] = OrderedDict()
        self._lock = threading.Lock()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def get(self, key: str) -> V | None:
        """Return the cached value for ``key``, or ``None`` if absent or expired."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if self._clock() >= expires_at:
                del self._entries[key]
                return None
            return value

    def delete(self, key: str) -> None:
        """Forget ``key`` if it is stored."""
        with self._lock:
            self._entries.pop(key, None)

    def set(self, key: str, value: V) -> None:
        """Store ``value`` under ``key`` for ``ttl_seconds``."""
        if self.ttl_seconds <= 0:
            return
        with self._lock:
            self._entries.pop(key, None)
            self._entries[key] = (self._clock() + self.ttl_seconds, value)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)


class KeyedLocks:
    """Lets the first caller for a key go ahead alone, and then everyone who waited.

    Used so that concurrent identical requests reach the provider once: the
    first caller holds the key while it calls upstream and fills the cache,
    and the others wait, then find the cached answer. If there is none (the
    call failed, or the answer may not be cached) they go on side by side:
    waiting for each other would gain nothing.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Event] = {}

    def __len__(self) -> int:
        with self._guard:
            return len(self._locks)

    @contextmanager
    def holding(self, key: str) -> Iterator[None]:
        """Hold ``key`` for the ``with`` block, or wait until the one who holds it is done."""
        with self._guard:
            holder = self._locks.get(key)
            if holder is None:
                done = self._locks[key] = threading.Event()
        if holder is not None:
            holder.wait()
            yield
            return
        try:
            yield
        finally:
            with self._guard:
                del self._locks[key]
            done.set()
