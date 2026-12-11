"""Materialised per-session summary of ``conversation_turns`` (``conversation_sessions``).

Why: listing sessions grouped the whole turns table and called the Python
``memfw_ts_key`` function twice per row on every call (seconds on a store of a
million turns). This table holds the same aggregate per ``(agent,
session_id)``, so a list is one ordered index read.

Lifecycle (the operator decides; ingest never creates it):

* ``memfw conversations sessions rebuild`` creates the table, its index, a
  dirty-key table and three triggers, then fills the table from the turns.
* The triggers (plain SQL, no Python function, so any SQLite client can still
  write the store) record every touched ``(agent, session_id)`` in
  ``conversation_sessions_dirty`` and bump ``sessions_write_gen``.
* A memfw writer calls :func:`sync` before it commits: the dirty sessions are
  re-aggregated from their turns (the primary-key index) and
  ``sessions_synced_gen`` catches up. A writer that does not know the table
  (an older memfw, the sqlite3 shell) leaves dirty keys behind; readers then see
  the generations differ and fall back to grouping the turns, until the next
  memfw write or rebuild syncs it again.
* ``memfw conversations sessions drop`` removes the tables, triggers and keys:
  the file's schema is as if the table never existed.

Readers use the table only when :func:`usable` holds: the table exists, its
three triggers sit on the current ``conversation_turns``, ``sessions_version``
is ``1``, both generations are equal and no dirty key is pending. A missing
trigger keeps the table stale until ``rebuild`` (which recreates them). Two
generations that differ with no dirty key pending (moved by hand) make the
next :func:`sync` re-aggregate every session instead of trusting the keys, but
only while ``sessions_version`` is ``1`` and ``sessions_write_gen`` exists; a
meta without them stays stale until ``rebuild`` (:func:`repair` says which).
With a dirty key pending, a hand-moved generation is not detected: the sync
re-aggregates only the dirty sessions.
Values are exactly those of the grouping query (``started_at`` and
``updated_at`` are ``memfw_ts_key`` results), so a list answers the same rows
in the same order either way.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from typing import Any

from .transcripts import ts_key

TABLE = "conversation_sessions"
DIRTY_TABLE = "conversation_sessions_dirty"
INDEX = "conversation_sessions_updated"
TRIGGERS = (
    "conversation_sessions_turn_insert",
    "conversation_sessions_turn_update",
    "conversation_sessions_turn_delete",
)
VERSION = "1"
VERSION_KEY = "sessions_version"
WRITE_GEN_KEY = "sessions_write_gen"
SYNCED_GEN_KEY = "sessions_synced_gen"
META_KEYS = (VERSION_KEY, WRITE_GEN_KEY, SYNCED_GEN_KEY)
TS_FUNCTION = "memfw_ts_key"
TURNS_TABLE = "conversation_turns"

#: The per-session aggregate; the same expressions as the grouping list query.
AGGREGATE = (
    "COUNT(*) AS turns, MIN(offset) AS first_offset, MAX(offset) AS last_offset,"
    f" MIN({TS_FUNCTION}(NULLIF(ts, ''))) AS started_at,"
    f" MAX({TS_FUNCTION}(NULLIF(ts, ''))) AS updated_at,"
    " MAX(cwd) AS cwd, MAX(project) AS project, MAX(origin) AS origin"
)
COLUMNS = (
    "agent",
    "session_id",
    "turns",
    "first_offset",
    "last_offset",
    "started_at",
    "updated_at",
    "cwd",
    "project",
    "origin",
)

_BUMP = (
    "UPDATE conversation_meta SET value = CAST(value AS INTEGER) + 1"
    f" WHERE key = '{WRITE_GEN_KEY}';"
)
# Columns carry no declared type: values keep the exact type the grouping
# query produced (no affinity conversion), so a list compares and sorts alike.
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    agent NOT NULL, session_id NOT NULL, turns, first_offset, last_offset,
    started_at, updated_at, cwd, project, origin,
    PRIMARY KEY (agent, session_id)
);
CREATE INDEX IF NOT EXISTS {INDEX} ON {TABLE} (updated_at DESC, agent, session_id);
CREATE TABLE IF NOT EXISTS {DIRTY_TABLE} (
    agent NOT NULL, session_id NOT NULL, PRIMARY KEY (agent, session_id)
);
CREATE TRIGGER IF NOT EXISTS {TRIGGERS[0]} AFTER INSERT ON {TURNS_TABLE} BEGIN
    INSERT OR IGNORE INTO {DIRTY_TABLE} (agent, session_id) VALUES (NEW.agent, NEW.session_id);
    {_BUMP}
END;
CREATE TRIGGER IF NOT EXISTS {TRIGGERS[1]} AFTER UPDATE ON {TURNS_TABLE} BEGIN
    INSERT OR IGNORE INTO {DIRTY_TABLE} (agent, session_id) VALUES (OLD.agent, OLD.session_id);
    INSERT OR IGNORE INTO {DIRTY_TABLE} (agent, session_id) VALUES (NEW.agent, NEW.session_id);
    {_BUMP}
END;
CREATE TRIGGER IF NOT EXISTS {TRIGGERS[2]} AFTER DELETE ON {TURNS_TABLE} BEGIN
    INSERT OR IGNORE INTO {DIRTY_TABLE} (agent, session_id) VALUES (OLD.agent, OLD.session_id);
    {_BUMP}
END;
"""


def exists(connection: sqlite3.Connection) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (TABLE,)
    ).fetchone()
    return row is not None


def _meta(connection: sqlite3.Connection) -> dict[str, str]:
    try:
        rows = connection.execute(
            "SELECT key, value FROM conversation_meta WHERE key IN (?, ?, ?)", META_KEYS
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {str(row[0]): str(row[1]) for row in rows}


def _triggers_attached(connection: sqlite3.Connection) -> bool:
    """Whether all three triggers exist and sit on the current ``conversation_turns``.

    A dropped trigger, or a turns table recreated or renamed by hand (the
    triggers stay on the old table or vanish with it), means writes no longer
    reach the dirty keys: the table can no longer be trusted.
    """

    placeholders = ", ".join("?" * len(TRIGGERS))
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ?"
        f" AND name IN ({placeholders})",
        (TURNS_TABLE, *TRIGGERS),
    ).fetchall()
    return {str(row[0]) for row in rows} == set(TRIGGERS)


def state(connection: sqlite3.Connection) -> str:
    """``absent``, ``ok`` or ``stale`` (see the module docstring)."""

    if not exists(connection):
        return "absent"
    if not _triggers_attached(connection):
        return "stale"
    meta = _meta(connection)
    if (
        meta.get(VERSION_KEY) != VERSION
        or WRITE_GEN_KEY not in meta
        or meta.get(WRITE_GEN_KEY) != meta.get(SYNCED_GEN_KEY)
    ):
        return "stale"
    try:
        pending = connection.execute(f"SELECT 1 FROM {DIRTY_TABLE} LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return "stale"
    return "stale" if pending is not None else "ok"


def _generations_trusted(meta: dict[str, str]) -> bool:
    """Whether :func:`sync` can record what it re-aggregated (``synced_gen``)."""

    return meta.get(VERSION_KEY) == VERSION and WRITE_GEN_KEY in meta


def repair(connection: sqlite3.Connection) -> str | None:
    """How a ``stale`` table gets back to ``ok``: ``"sync"``, ``"rebuild"`` or ``None``.

    ``None`` when the table is not stale. ``"rebuild"`` when no memfw write can
    repair it: a trigger is missing, ``sessions_version`` is not current or
    ``sessions_write_gen`` is gone. Otherwise the next memfw write syncs it
    (a rebuild repairs it too).
    """

    if state(connection) != "stale":
        return None
    if not _triggers_attached(connection) or not _generations_trusted(_meta(connection)):
        return "rebuild"
    return "sync"


def usable(connection: sqlite3.Connection) -> bool:
    """Whether a reader may answer a session list from the table."""

    try:
        return state(connection) == "ok"
    except sqlite3.Error:
        return False


def _register(connection: sqlite3.Connection) -> None:
    connection.create_function(TS_FUNCTION, 1, ts_key, deterministic=True)


def _refresh(connection: sqlite3.Connection, keys: Iterable[tuple[Any, Any]]) -> int:
    """Re-aggregate ``keys`` from their turns; a session without turns is removed."""

    count = 0
    for agent, session_id in keys:
        row = connection.execute(
            f"SELECT {AGGREGATE} FROM {TURNS_TABLE} WHERE agent = ? AND session_id = ?",
            (agent, session_id),
        ).fetchone()
        if row is None or not row[0]:
            connection.execute(
                f"DELETE FROM {TABLE} WHERE agent = ? AND session_id = ?", (agent, session_id)
            )
        else:
            connection.execute(
                f"INSERT OR REPLACE INTO {TABLE} ({', '.join(COLUMNS)})"
                f" VALUES ({', '.join('?' * len(COLUMNS))})",
                (agent, session_id, *tuple(row)),
            )
        count += 1
    return count


def sync(connection: sqlite3.Connection) -> int:
    """Bring the table up to date inside the caller's open write transaction.

    A no-op (``0``) when the table does not exist; never creates it. Returns
    the number of sessions re-aggregated.
    """

    if not exists(connection):
        return 0
    _register(connection)
    keys = connection.execute(f"SELECT agent, session_id FROM {DIRTY_TABLE}").fetchall()
    meta = _meta(connection)
    trusted = _generations_trusted(meta)
    if not keys and trusted and meta.get(WRITE_GEN_KEY) != meta.get(SYNCED_GEN_KEY):
        # The generations differ with no dirty key: something other than the
        # triggers moved them (a hand edit, a restore). The dirty keys cannot
        # say which sessions changed, so every session is re-aggregated. Only
        # when the meta can record the result (version current, write
        # generation present): otherwise ``synced_gen`` never catches up and
        # every later sync would regroup the whole table again; the table
        # stays stale (readers group the turns) until ``rebuild``.
        connection.execute(f"DELETE FROM {TABLE}")
        connection.execute(
            f"INSERT INTO {TABLE} ({', '.join(COLUMNS)})"
            f" SELECT agent, session_id, {AGGREGATE} FROM {TURNS_TABLE}"
            " GROUP BY agent, session_id"
        )
        count = int(connection.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0])
    else:
        count = _refresh(connection, [(row[0], row[1]) for row in keys])
    connection.execute(f"DELETE FROM {DIRTY_TABLE}")
    if trusted:
        connection.execute(
            "INSERT OR REPLACE INTO conversation_meta (key, value) VALUES (?, ?)",
            (SYNCED_GEN_KEY, meta[WRITE_GEN_KEY]),
        )
    return count


def rebuild(connection: sqlite3.Connection) -> dict[str, int]:
    """Create (if needed) and refill the table in one ``BEGIN IMMEDIATE`` transaction.

    ``connection`` must be in autocommit mode (``isolation_level=None``); the
    caller holds the store's writer lock.
    """

    _register(connection)
    connection.execute("BEGIN IMMEDIATE")
    try:
        # A trigger of the same name may sit on a turns table renamed away by
        # hand; ``CREATE TRIGGER IF NOT EXISTS`` would then keep it there.
        for trigger in TRIGGERS:
            connection.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        for statement in _statements(_SCHEMA):
            connection.execute(statement)
        connection.execute(f"DELETE FROM {TABLE}")
        connection.execute(f"DELETE FROM {DIRTY_TABLE}")
        connection.execute(
            f"INSERT INTO {TABLE} ({', '.join(COLUMNS)})"
            f" SELECT agent, session_id, {AGGREGATE} FROM {TURNS_TABLE}"
            " GROUP BY agent, session_id"
        )
        sessions = int(connection.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0])
        meta = _meta(connection)
        generation = meta.get(WRITE_GEN_KEY) or "0"
        for key, value in (
            (VERSION_KEY, VERSION),
            (WRITE_GEN_KEY, generation),
            (SYNCED_GEN_KEY, generation),
        ):
            connection.execute(
                "INSERT OR REPLACE INTO conversation_meta (key, value) VALUES (?, ?)",
                (key, value),
            )
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    return {"sessions": sessions}


def drop(connection: sqlite3.Connection) -> bool:
    """Remove the table, its index, triggers, dirty table and meta keys.

    Returns whether anything was there. Same transaction rules as :func:`rebuild`.
    """

    connection.execute("BEGIN IMMEDIATE")
    try:
        present = exists(connection) or bool(_meta(connection))
        for trigger in TRIGGERS:
            connection.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        connection.execute(f"DROP INDEX IF EXISTS {INDEX}")
        connection.execute(f"DROP TABLE IF EXISTS {TABLE}")
        connection.execute(f"DROP TABLE IF EXISTS {DIRTY_TABLE}")
        try:
            connection.execute("DELETE FROM conversation_meta WHERE key IN (?, ?, ?)", META_KEYS)
        except sqlite3.OperationalError:
            pass
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    return present


def _statements(script: str) -> list[str]:
    """Split ``_SCHEMA`` into statements (trigger bodies keep their inner ``;``)."""

    out: list[str] = []
    buffer = ""
    for line in script.strip().splitlines():
        buffer += line + "\n"
        if sqlite3.complete_statement(buffer):
            out.append(buffer.strip())
            buffer = ""
    return out


__all__ = [
    "DIRTY_TABLE",
    "META_KEYS",
    "TABLE",
    "TRIGGERS",
    "drop",
    "exists",
    "rebuild",
    "state",
    "sync",
    "usable",
]
