"""Per-client token-bucket rate limiting."""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass


@dataclass
class _Bucket:
    tokens: float
    updated: float


@dataclass(frozen=True)
class RateDecision:
    """Outcome of one rate-limit check."""

    allowed: bool
    remaining: int
    retry_after: float


class TokenBucketLimiter:
    """One token bucket per client.

    Each bucket holds up to ``capacity`` tokens and refills continuously at
    ``refill_per_sec``. A request spends one token; a client with an empty
    bucket is refused until enough time has passed to refill one.

    Args:
        capacity: Maximum burst size.
        refill_per_sec: Tokens added per second. ``0`` means no refill.
        clock: Monotonic time source, injectable for tests.
        max_buckets: Upper bound on the number of buckets kept. When it is
            reached the least recently used bucket is dropped (and so starts
            full again). ``None`` means no bound, which is only safe when the
            set of client names is fixed.
    """

    def __init__(
        self,
        capacity: float,
        refill_per_sec: float,
        clock: Callable[[], float] = time.monotonic,
        max_buckets: int | None = None,
    ) -> None:
        if max_buckets is not None and max_buckets < 1:
            raise ValueError("max_buckets must be at least 1")
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        if refill_per_sec < 0:
            raise ValueError("refill_per_sec must not be negative")
        self.capacity = float(capacity)
        self.refill_per_sec = float(refill_per_sec)
        self._clock = clock
        self._max_buckets = max_buckets
        self._buckets: OrderedDict[str, _Bucket] = OrderedDict()
        self._lock = threading.Lock()

    def __len__(self) -> int:
        with self._lock:
            return len(self._buckets)

    def _refilled(self, client: str, now: float) -> _Bucket:
        """Return the client's bucket, topped up to ``now``. Caller holds the lock."""
        bucket = self._buckets.get(client)
        if bucket is None:
            bucket = self._buckets[client] = _Bucket(self.capacity, now)
            if self._max_buckets is not None:
                while len(self._buckets) > self._max_buckets:
                    self._buckets.popitem(last=False)
        else:
            self._buckets.move_to_end(client)
        # Another thread may have read a later time and got the lock first.
        # Moving ``updated`` backwards would refill the same interval twice.
        now = max(now, bucket.updated)
        elapsed = now - bucket.updated
        bucket.tokens = min(self.capacity, bucket.tokens + elapsed * self.refill_per_sec)
        bucket.updated = now
        return bucket

    def _retry_after(self, bucket: _Bucket, cost: float) -> float:
        if self.refill_per_sec > 0:
            return (cost - bucket.tokens) / self.refill_per_sec
        return math.inf

    def peek(self, client: str, cost: float = 1.0) -> RateDecision:
        """Report whether ``cost`` tokens are available, without spending them."""
        now = self._clock()
        with self._lock:
            if client not in self._buckets:
                return RateDecision(True, int(self.capacity), 0.0)
            bucket = self._refilled(client, now)
            if bucket.tokens >= cost:
                return RateDecision(True, int(bucket.tokens), 0.0)
            return RateDecision(False, int(bucket.tokens), self._retry_after(bucket, cost))

    def check(self, client: str, cost: float = 1.0) -> RateDecision:
        """Spend ``cost`` tokens for ``client`` if available and report the outcome."""
        now = self._clock()
        with self._lock:
            bucket = self._refilled(client, now)
            if bucket.tokens >= cost:
                bucket.tokens -= cost
                return RateDecision(True, int(bucket.tokens), 0.0)
            return RateDecision(False, int(bucket.tokens), self._retry_after(bucket, cost))
