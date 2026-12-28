"""Usage accounting per client, stored in SQLite."""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass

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
"""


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
    """

    def __init__(self, path: str = ":memory:") -> None:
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
                    time.time(),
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

    def close(self) -> None:
        """Close the underlying connection."""
        with self._lock:
            self._conn.close()
