"""improve-memory-retrieval-perf, integration fixes (design section 11; perf audit #1 M2, M3).

M2: a failing ``conversation_sessions.sync`` used ``in_transaction`` to decide
"the transaction was rolled back"; a session with nothing to write had no
transaction open, so every unchanged session was counted failed and the
end-of-pass sync raised out of ``ingest``.

M3: ``state()`` did not check the three triggers (a dropped trigger or a
recreated ``conversation_turns`` left the table "ok" and stale), and a
generation mismatch with no dirty key was "repaired" by advancing the synced
generation without re-aggregating anything.

Synthetic stores only; ``HOME`` is a temp dir.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from memfw.conversations.adapter import SqliteStoreSource
from memfw.history import conversation_sessions
from memfw.history.transcripts import ts_key as real_ts_key
from tests.test_perf082_conversation_sessions import (
    _grouped,
    _Projects,
    _rebuild,
    _synthetic_store,
)


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


def _state(db: Path) -> str:
    with closing(sqlite3.connect(db)) as connection:
        return conversation_sessions.state(connection)


def _count(db: Path, sql: str) -> int:
    with closing(sqlite3.connect(db)) as connection:
        return int(connection.execute(sql).fetchone()[0])


def _five_sessions(tmp_path: Path) -> _Projects:
    projects = _Projects(tmp_path)
    for index in range(10):
        projects.append(f"s{index % 5}", f"2026-02-01T10:{index:02d}:00Z")
    projects.ingest()
    _rebuild(projects.db)
    return projects


# --- M2 ---------------------------------------------------------------------


def test_failing_sync_counts_no_session_failed_and_keeps_the_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Audit probe p6b: one dirty key whose aggregation fails; four unchanged sessions."""

    projects = _five_sessions(tmp_path)
    with closing(sqlite3.connect(projects.db)) as connection:  # a foreign writer
        connection.execute(
            "UPDATE conversation_turns SET ts = '2026-07-07T07:07:07Z'"
            " WHERE session_id = 's4' AND offset = 0"
        )
        connection.commit()

    def failing(value: Any) -> Any:
        if value and "07:07:07" in str(value):
            raise ValueError("synthetic unreadable ts")
        return real_ts_key(value)

    monkeypatch.setattr(conversation_sessions, "ts_key", failing)
    projects.count = 100
    projects.append("s1", "2026-03-01T00:00:00Z")  # one changed session
    counts = projects.ingest()  # must not raise
    assert counts["sessions_failed"] == 0
    assert counts["records_new"] == 1
    assert _count(projects.db,
                  "SELECT COUNT(*) FROM conversation_turns WHERE ts LIKE '2026-03-01%'") == 1
    assert _count(projects.db, "SELECT COUNT(*) FROM conversation_cursors") == 5
    # The failed sync left its dirty keys: readers group the turns.
    assert _state(projects.db) == "stale"
    monkeypatch.setattr(conversation_sessions, "ts_key", real_ts_key)
    assert SqliteStoreSource(projects.db).sessions(limit=50) == _grouped(projects.db, limit=50)
    # Once the bad value is readable again, the next pass syncs.
    projects.ingest()
    assert _state(projects.db) == "ok"
    assert SqliteStoreSource(projects.db).sessions(limit=50) == _grouped(projects.db, limit=50)


def test_non_utf8_ts_from_a_foreign_writer_does_not_break_ingest(tmp_path: Path) -> None:
    """Audit probe p6c: a real non-UTF-8 ``ts`` (no monkeypatch)."""

    projects = _Projects(tmp_path)
    for index in range(6):
        projects.append(f"s{index % 3}", f"2026-02-01T10:{index:02d}:00Z")
    projects.ingest()
    _rebuild(projects.db)
    with closing(sqlite3.connect(projects.db)) as connection:
        connection.execute(
            "UPDATE conversation_turns SET ts = CAST(X'C328' AS TEXT)"
            " WHERE session_id = 's2' AND offset = 0"
        )
        connection.commit()
    assert _state(projects.db) == "stale"
    projects.count = 100
    projects.append("s1", "2026-03-01T00:00:00Z")
    counts = projects.ingest()
    assert counts["sessions_failed"] == 0 and counts["records_new"] == 1
    assert _count(projects.db,
                  "SELECT COUNT(*) FROM conversation_turns WHERE ts LIKE '2026-03-01%'") == 1
    assert _state(projects.db) == "stale"


def test_sync_failure_inside_an_open_write_keeps_that_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The savepoint is rolled back, not the caller's transaction."""

    from memfw.history.conversations import _sync_sessions

    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 200)
    _rebuild(db)
    monkeypatch.setattr(conversation_sessions, "ts_key",
                        lambda value: (_ for _ in ()).throw(ValueError("x")))
    with closing(sqlite3.connect(db)) as connection:
        connection.execute(
            "UPDATE conversation_turns SET text = 'r4-marker'"
            " WHERE ts != '' AND rowid = (SELECT MIN(rowid) FROM conversation_turns WHERE ts != '')"
        )
        assert connection.in_transaction
        _sync_sessions(connection)
        assert connection.in_transaction  # the caller's transaction survives
        connection.commit()
    assert _count(db, "SELECT COUNT(*) FROM conversation_turns WHERE text = 'r4-marker'") == 1
    assert _count(db, "SELECT COUNT(*) FROM conversation_sessions_dirty") >= 1
    assert _state(db) == "stale"


# --- M3 ---------------------------------------------------------------------


_TURN = (
    "agent00", "syn-late", 0, 0, "user", "2026-12-01T00:00:00Z", "late", "[]",
    "/synthetic", "p", "m", "interactive", 0, "1", "x", "d", "",
)


def _insert_late(connection: sqlite3.Connection) -> None:
    connection.execute(
        "INSERT INTO conversation_turns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", _TURN
    )


@pytest.mark.parametrize("trigger", conversation_sessions.TRIGGERS)
def test_a_missing_trigger_makes_the_table_stale(tmp_path: Path, trigger: str) -> None:
    """Audit probe p2: DROP TRIGGER, then a write the table never hears of."""

    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 600)
    _rebuild(db)
    with closing(sqlite3.connect(db)) as connection:
        connection.execute(f"DROP TRIGGER {trigger}")
        if trigger.endswith("delete"):
            connection.execute("DELETE FROM conversation_turns WHERE session_id = 'syn-00001'")
        elif trigger.endswith("update"):
            connection.execute(
                "UPDATE conversation_turns SET ts = '2026-12-31T00:00:00Z'"
                " WHERE session_id = 'syn-00001'"
            )
        else:
            _insert_late(connection)
        connection.commit()
    assert _state(db) == "stale"
    assert SqliteStoreSource(db).sessions(limit=200) == _grouped(db, limit=200)


@pytest.mark.parametrize("case", ["recreated", "renamed_away"])
def test_a_replaced_turns_table_makes_the_table_stale(tmp_path: Path, case: str) -> None:
    """Audit probe p2: the triggers stay on the old table, or go with it."""

    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 600)
    _rebuild(db)
    with closing(sqlite3.connect(db)) as connection:
        sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'conversation_turns'"
        ).fetchone()[0]
        if case == "recreated":
            connection.execute("CREATE TABLE turns_copy AS SELECT * FROM conversation_turns")
            connection.execute("DROP TABLE conversation_turns")
            connection.execute(sql)
            connection.execute("INSERT INTO conversation_turns SELECT * FROM turns_copy")
            connection.execute("DROP TABLE turns_copy")
        else:
            connection.execute("ALTER TABLE conversation_turns RENAME TO turns_old")
            connection.execute(sql)
        _insert_late(connection)
        connection.commit()
    assert _state(db) == "stale"
    assert SqliteStoreSource(db).sessions(limit=200) == _grouped(db, limit=200)


@pytest.mark.parametrize("value", ["lowered", "raised"])
def test_generation_mismatch_without_dirty_keys_recomputes(tmp_path: Path, value: str) -> None:
    """Audit probe p3: synced_gen moved by hand; the next sync must recompute the table."""

    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 800)
    _rebuild(db)
    with closing(sqlite3.connect(db)) as connection:
        connection.execute("UPDATE conversation_sessions SET turns = 999999")  # wrong rows
        connection.execute(
            "UPDATE conversation_meta SET value = CAST(value AS INTEGER) "
            + ("- 1" if value == "lowered" else "+ 5")
            + " WHERE key = 'sessions_synced_gen'"
        )
        connection.commit()
    assert _state(db) == "stale"
    with closing(sqlite3.connect(db)) as connection:
        conversation_sessions.sync(connection)
        connection.commit()
    assert _state(db) == "ok"
    assert _count(db, "SELECT COUNT(*) FROM conversation_sessions WHERE turns = 999999") == 0
    assert SqliteStoreSource(db).sessions(limit=500) == _grouped(db, limit=500)


@pytest.mark.parametrize("case", ["dropped", "renamed_away"])
def test_rebuild_restores_the_triggers(tmp_path: Path, case: str) -> None:
    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 300)
    _rebuild(db)
    with closing(sqlite3.connect(db)) as connection:
        if case == "dropped":
            connection.execute(f"DROP TRIGGER {conversation_sessions.TRIGGERS[0]}")
        else:
            sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table'"
                " AND name = 'conversation_turns'"
            ).fetchone()[0]
            connection.execute("ALTER TABLE conversation_turns RENAME TO turns_old")
            connection.execute(sql)
            _insert_late(connection)
        connection.commit()
    assert _state(db) == "stale"
    _rebuild(db)
    assert _state(db) == "ok"
    with closing(sqlite3.connect(db)) as connection:  # the triggers fire again
        if case == "dropped":
            _insert_late(connection)
        else:
            connection.execute("DELETE FROM conversation_turns WHERE session_id = 'syn-late'")
        connection.commit()
    assert _state(db) == "stale"
    assert SqliteStoreSource(db).sessions(limit=200) == _grouped(db, limit=200)
