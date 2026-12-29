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
    """One lock per key, created on demand and dropped when nobody holds it.

    Used so that concurrent identical requests reach the provider once: the
    first caller holds the key's lock while it calls upstream and fills the
    cache, and the others wait, then find the cached answer.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, tuple[threading.Lock, int]] = {}

    def __len__(self) -> int:
        with self._guard:
            return len(self._locks)

    @contextmanager
    def holding(self, key: str) -> Iterator[None]:
        """Hold the lock for ``key`` for the duration of the ``with`` block."""
        with self._guard:
            lock, waiters = self._locks.get(key, (threading.Lock(), 0))
            self._locks[key] = (lock, waiters + 1)
        try:
            with lock:
                yield
        finally:
            with self._guard:
                lock, waiters = self._locks[key]
                if waiters <= 1:
                    del self._locks[key]
                else:
                    self._locks[key] = (lock, waiters - 1)
