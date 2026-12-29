"""The usage database's journal mode, changed after the load test measured it."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from llm_gateway.usage import UsageStore


def _record(store: UsageStore, request_id: str = "r1") -> None:
    store.record(
        request_id=request_id,
        client="alice",
        provider="mock",
        model="mock-1",
        input_tokens=3,
        output_tokens=4,
        cached=False,
    )


def test_file_database_uses_write_ahead_logging(tmp_path: Path) -> None:
    # With the default rollback journal every usage row cost a full disk sync,
    # which capped the whole gateway at a few hundred requests a second.
    store = UsageStore(str(tmp_path / "usage.db"))
    try:
        conn = store._connection()
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA synchronous").fetchone() == (1,)  # NORMAL
    finally:
        store.close()


def test_rows_are_visible_to_another_connection_at_once(tmp_path: Path) -> None:
    path = str(tmp_path / "usage.db")
    store = UsageStore(path)
    try:
        _record(store)
        other = sqlite3.connect(path)
        try:
            assert other.execute("SELECT COUNT(*) FROM usage_events").fetchone() == (1,)
        finally:
            other.close()
    finally:
        store.close()


def test_database_written_by_the_old_journal_mode_still_opens(tmp_path: Path) -> None:
    path = str(tmp_path / "usage.db")
    old = sqlite3.connect(path)
    old.execute("PRAGMA journal_mode=DELETE")
    old.close()
    first = UsageStore(path)
    _record(first)
    first.close()
    second = UsageStore(path)
    try:
        _record(second, "r2")
        assert second.tokens_between("alice", 0, float("inf")) == 14
    finally:
        second.close()
    # Closing the last connection folds the log back into the one file.
    assert not Path(path + "-wal").exists()


def test_memory_database_is_unaffected() -> None:
    store = UsageStore(":memory:")
    try:
        _record(store)
        assert store.tokens_between("alice", 0, float("inf")) == 7
        assert store._connection().execute("PRAGMA journal_mode").fetchone() == ("memory",)
    finally:
        store.close()
