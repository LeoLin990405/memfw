"""fix-cjk-short-term-scoring r5, same-source review #4 I1 (conversation_sessions).

r4 made :func:`conversation_sessions.sync` regroup the whole turns table when
the two generations differ with no dirty key. With ``sessions_write_gen``
missing, or ``sessions_version`` not ``"1"`` while the generations differ,
``sessions_synced_gen`` is never advanced, so every sync of every ingest
(sessions + 1 per pass) regrouped the table again, inside the write
transaction, until someone ran ``rebuild``.

r5: the regroup needs ``sessions_version == "1"`` and ``sessions_write_gen``
present; any other meta stays stale (readers group the turns), ``sessions
status`` reports ``repair: rebuild``, and ``rebuild`` restores it.

Synthetic stores only; ``HOME`` is a temp dir.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

from memfw.cli import app as cli_app
from memfw.conversations.adapter import SqliteStoreSource
from memfw.history import conversation_sessions
from tests.conversation_fixtures import make_vault
from tests.test_perf082_conversation_sessions import (
    RUNNER,
    _grouped,
    _Projects,
    _rebuild,
    _synthetic_store,
)

SESSIONS = 40
TURNS = 20_000


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


def _break_write_gen_missing(connection: sqlite3.Connection) -> None:
    connection.execute("DELETE FROM conversation_meta WHERE key = 'sessions_write_gen'")


def _break_version_2_gens_differ(connection: sqlite3.Connection) -> None:
    connection.execute("UPDATE conversation_meta SET value = '2' WHERE key = 'sessions_version'")
    connection.execute(
        "UPDATE conversation_meta SET value = CAST(value AS INTEGER) - 1"
        " WHERE key = 'sessions_synced_gen'"
    )


BREAKS: dict[str, Callable[[sqlite3.Connection], None]] = {
    "write_gen_missing": _break_write_gen_missing,
    "version_2_gens_differ": _break_version_2_gens_differ,
}


class _RegroupCounter:
    """Counts whole-table regroups (``INSERT … SELECT … GROUP BY``) issued by ``sync``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.count = 0
        self.syncs = 0
        original = conversation_sessions._register

        def register(connection: sqlite3.Connection) -> None:
            original(connection)
            self.syncs += 1
            connection.set_trace_callback(self._trace)

        monkeypatch.setattr(conversation_sessions, "_register", register)

    def _trace(self, statement: str) -> None:
        if (
            f"INSERT INTO {conversation_sessions.TABLE}" in statement
            and "GROUP BY agent, session_id" in statement
        ):
            self.count += 1


def _store(tmp_path: Path) -> _Projects:
    """``SESSIONS`` ingested sessions plus ``TURNS`` synthetic turns, summary built."""

    projects = _Projects(tmp_path)
    for index in range(SESSIONS):
        projects.append(f"s{index:02d}", f"2026-02-01T10:{index % 60:02d}:00Z")
    projects.ingest()
    _synthetic_store(projects.db, TURNS)
    _rebuild(projects.db)
    return projects


def _copy(projects: _Projects, tmp_path: Path) -> _Projects:
    copy = _Projects(tmp_path)
    shutil.copytree(projects.root, copy.root, dirs_exist_ok=True)
    copy.db.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(projects.db, copy.db)
    copy.count = projects.count
    return copy


def _state(db: Path) -> str:
    with closing(sqlite3.connect(db)) as connection:
        return conversation_sessions.state(connection)


def _status(tmp_path: Path, db: Path) -> dict[str, object]:
    vault = make_vault(tmp_path / "vault")
    result = RUNNER.invoke(
        cli_app,
        ["conversations", "sessions", "status", "--root", str(vault), "--store", str(db)],
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def _timed_ingest(projects: _Projects) -> tuple[float, dict[str, object]]:
    start = time.perf_counter()
    counts = projects.ingest()
    return time.perf_counter() - start, counts


@pytest.mark.parametrize("case", sorted(BREAKS))
def test_a_meta_sync_cannot_record_is_never_regrouped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Review #4 I1 trigger (q3_meta_after_sync), scaled down: two ingests, no regroup."""

    healthy = _store(tmp_path / "healthy")
    broken = _copy(healthy, tmp_path / "broken")
    with closing(sqlite3.connect(broken.db)) as connection:
        BREAKS[case](connection)
        # A wrong row on every session: it must never be served while stale.
        connection.execute("UPDATE conversation_sessions SET turns = 999999")
        connection.commit()
    assert _state(broken.db) == "stale"

    for projects in (healthy, broken):  # one changed session, the rest unchanged
        projects.append("s00", "2026-03-01T00:00:00Z")

    counter = _RegroupCounter(monkeypatch)
    healthy_seconds, healthy_counts = _timed_ingest(healthy)
    assert counter.count == 0 and healthy_counts["sessions_failed"] == 0
    assert _state(healthy.db) == "ok"

    counter.count = counter.syncs = 0
    first_seconds, first = _timed_ingest(broken)
    assert counter.syncs >= SESSIONS + 1  # one sync per session plus the end of the pass
    assert counter.count == 0, f"{counter.count} whole-table regroups in one ingest"
    assert first["sessions_failed"] == 0
    counter.count = counter.syncs = 0
    _second_seconds, second = _timed_ingest(broken)  # nothing changed: still no regroup
    assert counter.syncs >= 1
    assert counter.count == 0
    assert second["sessions_failed"] == 0

    # r4: 41 regroups of 20k turns, seconds against a healthy ingest's tenths.
    assert first_seconds < healthy_seconds * 5 + 0.5, (first_seconds, healthy_seconds)

    assert _state(broken.db) == "stale"
    status = _status(tmp_path, broken.db)
    assert status["state"] == "stale" and status["repair"] == "rebuild"
    assert SqliteStoreSource(broken.db).sessions(limit=100) == _grouped(broken.db, limit=100)

    monkeypatch.undo()
    _rebuild(broken.db)
    assert _state(broken.db) == "ok"
    assert "repair" not in _status(tmp_path, broken.db)
    with closing(sqlite3.connect(broken.db)) as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM conversation_sessions WHERE turns = 999999"
            ).fetchone()[0]
            == 0
        )
    broken.append("s01", "2026-03-02T00:00:00Z")
    broken.ingest()
    assert _state(broken.db) == "ok"
    assert SqliteStoreSource(broken.db).sessions(limit=100) == _grouped(broken.db, limit=100)


def test_repair_says_sync_for_a_pending_dirty_key(tmp_path: Path) -> None:
    """A foreign writer (no sync) leaves a dirty key: the next memfw write repairs it."""

    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 300)
    _rebuild(db)
    with closing(sqlite3.connect(db)) as connection:
        connection.execute("DELETE FROM conversation_turns WHERE session_id = 'syn-00001'")
        connection.commit()
    assert _status(tmp_path, db)["repair"] == "sync"
    with closing(sqlite3.connect(db)) as connection:
        conversation_sessions.sync(connection)
        connection.commit()
    status = _status(tmp_path, db)
    assert status["state"] == "ok" and "repair" not in status


def test_repair_says_rebuild_for_a_missing_trigger(tmp_path: Path) -> None:
    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 300)
    _rebuild(db)
    with closing(sqlite3.connect(db)) as connection:
        connection.execute(f"DROP TRIGGER {conversation_sessions.TRIGGERS[0]}")
        connection.commit()
    assert _status(tmp_path, db)["repair"] == "rebuild"
