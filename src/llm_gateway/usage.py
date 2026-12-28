"""Usage accounting per client, stored in SQLite."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    REAL    NOT NULL,
    request_id    TEXT    NOT NULL,
    client        TEXT    NOT NULL,
    provider      TEXT    NOT NULL,
    model         TEXT    NOT NULL,
    input_tokens  INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cached        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_client ON usage_events (client);
CREATE INDEX IF NOT EXISTS idx_usage_client_time ON usage_events (client, created_at);
"""


def month_bounds(timestamp: float) -> tuple[float, float]:
    """Return the start (inclusive) and end (exclusive) of the UTC calendar month."""
    moment = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    start = datetime(moment.year, moment.month, 1, tzinfo=timezone.utc)
    if moment.month == 12:
        end = datetime(moment.year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(moment.year, moment.month + 1, 1, tzinfo=timezone.utc)
    return start.timestamp(), end.timestamp()


@dataclass(frozen=True)
class ModelTotals:
    """Aggregated usage for one client on one provider/model pair."""

    provider: str
    model: str
    requests: int
    cache_hits: int
    input_tokens: int
    output_tokens: int


class UsageStore:
    """Append-only log of completed chat requests.

    Only the client *name* is stored, never the secret key. Cache hits are
    recorded with zero tokens because they cost nothing upstream.

    Args:
        path: SQLite file path, or ``":memory:"`` for a throwaway database.
        clock: Wall-clock time source (Unix seconds), injectable for tests.
    """

    def __init__(
        self, path: str = ":memory:", clock: Callable[[], float] = time.time
    ) -> None:
        self._clock = clock
        # One connection shared across FastAPI's worker threads, guarded by a lock.
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)

    def record(
        self,
        *,
        request_id: str,
        client: str,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cached: bool,
    ) -> None:
        """Append one usage event."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO usage_events (created_at, request_id, client, provider, model,"
                " input_tokens, output_tokens, cached) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    self._clock(),
                    request_id,
                    client,
                    provider,
                    model,
                    int(input_tokens),
                    int(output_tokens),
                    1 if cached else 0,
                ),
            )

    def totals(self, client: str) -> list[ModelTotals]:
        """Return usage for ``client`` grouped by provider and model."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT provider, model, COUNT(*), SUM(cached),"
                " SUM(input_tokens), SUM(output_tokens)"
                " FROM usage_events WHERE client = ?"
                " GROUP BY provider, model ORDER BY provider, model",
                (client,),
            ).fetchall()
        return [ModelTotals(*row) for row in rows]

    def tokens_between(self, client: str, start: float, end: float) -> int:
        """Return input plus output tokens ``client`` used in ``[start, end)``."""
        with self._lock:
            (total,) = self._conn.execute(
                "SELECT COALESCE(SUM(input_tokens + output_tokens), 0) FROM usage_events"
                " WHERE client = ? AND created_at >= ? AND created_at < ?",
                (client, start, end),
            ).fetchone()
        return int(total)

    def close(self) -> None:
        """Close the underlying connection."""
        with self._lock:
            self._conn.close()
