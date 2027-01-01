"""Per-client limits: a token bucket for requests, and places for unfinished streams."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections import OrderedDict, deque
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


@dataclass(eq=False)
class _Turn:
    """One caller waiting for a place; ``given`` once it has been handed one."""

    place: asyncio.Future[None]
    given: bool = False


@dataclass
class _Line:
    """The places one client has taken, and who waits for the next one."""

    taken: int
    waiting: deque[_Turn]


class Places:
    """At most ``limit`` places per client; whoever finds none waits, first come first served.

    Made for coroutines: waiting takes up no thread. Places may be taken and
    given back from different event loops.
    """

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._guard = threading.Lock()
        self._lines: dict[str, _Line] = {}

    def __len__(self) -> int:
        """How many clients have a place."""
        with self._guard:
            return len(self._lines)

    def take(self, client: str) -> bool:
        """Take a place if one is free."""
        with self._guard:
            return self._take(client)

    def _take(self, client: str) -> bool:
        line = self._lines.setdefault(client, _Line(0, deque()))
        if line.taken >= self.limit:
            return False
        line.taken += 1
        return True

    async def wait(self, client: str) -> None:
        """Take a place, waiting until there is one. Cancelling the wait gives up the turn."""
        turn = _Turn(asyncio.get_running_loop().create_future())
        with self._guard:
            if self._take(client):
                return
            line = self._lines[client]
            line.waiting.append(turn)
        try:
            await turn.place
        except BaseException:
            with self._guard:
                if turn in line.waiting:
                    line.waiting.remove(turn)
            if turn.given:  # handed over just now, too late to be used
                self.release(client)
            raise

    def release(self, client: str) -> None:
        """Give a place back: to the one who has waited longest, if anybody waits."""
        with self._guard:
            line = self._lines[client]
            while line.waiting:
                turn = line.waiting.popleft()
                try:
                    turn.place.get_loop().call_soon_threadsafe(_hand_over, turn.place)
                except RuntimeError:  # its event loop is closed, so nobody waits there any more
                    continue
                turn.given = True
                return
            line.taken -= 1
            if not line.taken:
                del self._lines[client]


def _hand_over(place: asyncio.Future[None]) -> None:
    if not place.done():
        place.set_result(None)
