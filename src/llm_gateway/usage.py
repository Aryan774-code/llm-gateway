"""Usage accounting per client, stored in SQLite."""

from __future__ import annotations

import math
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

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
    moment = datetime.fromtimestamp(timestamp, tz=UTC)
    start = datetime(moment.year, moment.month, 1, tzinfo=UTC)
    if moment.month == 12:
        end = datetime(moment.year + 1, 1, 1, tzinfo=UTC)
    else:
        end = datetime(moment.year, moment.month + 1, 1, tzinfo=UTC)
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
        self._path = path
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()
        with self._lock:
            # Opened now so an unusable path fails at start-up, not on a request.
            self._connection()

    def _connection(self) -> sqlite3.Connection:
        """Return the open connection, opening it first if needed. Caller holds the lock.

        Reopening after :meth:`close` lets one application object be started,
        stopped and started again.
        """
        if self._conn is None:
            # One connection shared across FastAPI's worker threads, guarded by a lock.
            conn = sqlite3.connect(self._path, check_same_thread=False)
            try:
                # Write-ahead logging: a commit appends to the log and does not
                # wait for a disk sync, where the default journal syncs on every
                # row. Rows survive a crash of the gateway; a power cut or OS
                # crash can lose the last few, without corrupting the file.
                # ``synchronous=NORMAL`` is only that safe together with WAL, so
                # it is set only when WAL was really turned on (it is not for
                # ``:memory:`` or on file systems that cannot do it).
                (mode,) = conn.execute("PRAGMA journal_mode=WAL").fetchone()
                if str(mode).lower() == "wal":
                    conn.execute("PRAGMA synchronous=NORMAL")
                with conn:
                    conn.executescript(_SCHEMA)
            except BaseException:
                conn.close()
                raise
            self._conn = conn
        return self._conn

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
        with self._lock, self._connection() as conn:
            conn.execute(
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

    def totals(self, client: str, since: float | None = None) -> list[ModelTotals]:
        """Return usage for ``client`` grouped by provider and model.

        ``since`` (Unix seconds, inclusive) limits the totals to newer events.
        """
        with self._lock:
            rows = self._connection().execute(
                "SELECT provider, model, COUNT(*), SUM(cached),"
                " SUM(input_tokens), SUM(output_tokens)"
                " FROM usage_events WHERE client = ? AND created_at >= ?"
                " GROUP BY provider, model ORDER BY provider, model",
                (client, -math.inf if since is None else since),
            ).fetchall()
        return [ModelTotals(*row) for row in rows]

    def tokens_between(self, client: str, start: float, end: float) -> int:
        """Return input plus output tokens ``client`` used in ``[start, end)``."""
        with self._lock:
            (total,) = self._connection().execute(
                "SELECT COALESCE(SUM(input_tokens + output_tokens), 0) FROM usage_events"
                " WHERE client = ? AND created_at >= ? AND created_at < ?",
                (client, start, end),
            ).fetchone()
        return int(total)

    def prune(self, older_than: float) -> int:
        """Delete events recorded before ``older_than`` (Unix seconds); return the count."""
        with self._lock, self._connection() as conn:
            cursor = conn.execute(
                "DELETE FROM usage_events WHERE created_at < ?", (older_than,)
            )
            return int(cursor.rowcount)

    def close(self) -> None:
        """Close the underlying connection. The next use opens a new one."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


class UsageReadError(Exception):
    """The usage database could not be read."""


def read_usage(
    path: str, *, since: float | None = None, client: str | None = None
) -> dict[str, list[ModelTotals]]:
    """Read usage totals per client straight from a database file, without changing it.

    The file is opened read-only, so this is safe while a gateway is writing
    to it and never creates a file. ``since`` (Unix seconds, inclusive) and
    ``client`` narrow the result.

    Raises:
        UsageReadError: The file is missing, unreadable or not a usage database.
    """
    if path == ":memory:":
        raise UsageReadError("an in-memory usage database cannot be read by another process")
    try:
        location = Path(path).resolve()
        if not location.is_file():
            raise UsageReadError(f"no usage database at {path!r}")
        conn = sqlite3.connect(f"{location.as_uri()}?mode=ro", uri=True)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise UsageReadError(f"cannot open the usage database {path!r}: {exc}") from None
    try:
        rows = conn.execute(
            "SELECT client, provider, model, COUNT(*), SUM(cached),"
            " SUM(input_tokens), SUM(output_tokens)"
            " FROM usage_events WHERE created_at >= ? AND (? IS NULL OR client = ?)"
            " GROUP BY client, provider, model ORDER BY client, provider, model",
            (-math.inf if since is None else since, client, client),
        ).fetchall()
    except sqlite3.Error as exc:
        raise UsageReadError(f"{path!r} is not a usage database: {exc}") from None
    finally:
        conn.close()
    totals: dict[str, list[ModelTotals]] = {}
    for name, *rest in rows:
        totals.setdefault(name, []).append(ModelTotals(*rest))
    return totals
