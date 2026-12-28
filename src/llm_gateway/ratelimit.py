"""Per-client token-bucket rate limiting."""

from __future__ import annotations

import math
import threading
import time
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
    """

    def __init__(
        self,
        capacity: float,
        refill_per_sec: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        if refill_per_sec < 0:
            raise ValueError("refill_per_sec must not be negative")
        self.capacity = float(capacity)
        self.refill_per_sec = float(refill_per_sec)
        self._clock = clock
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    def check(self, client: str, cost: float = 1.0) -> RateDecision:
        """Spend ``cost`` tokens for ``client`` if available and report the outcome."""
        now = self._clock()
        with self._lock:
            bucket = self._buckets.get(client)
            if bucket is None:
                bucket = self._buckets[client] = _Bucket(self.capacity, now)
            # Another thread may have read a later time and got the lock first.
            # Moving ``updated`` backwards would refill the same interval twice.
            now = max(now, bucket.updated)
            elapsed = now - bucket.updated
            bucket.tokens = min(self.capacity, bucket.tokens + elapsed * self.refill_per_sec)
            bucket.updated = now

            if bucket.tokens >= cost:
                bucket.tokens -= cost
                return RateDecision(True, int(bucket.tokens), 0.0)

            if self.refill_per_sec > 0:
                retry_after = (cost - bucket.tokens) / self.refill_per_sec
            else:
                retry_after = math.inf
            return RateDecision(False, int(bucket.tokens), retry_after)
