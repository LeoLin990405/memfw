"""Rewrite the derived database (spec: 派生库例外, QUESTION 4 ruled 2026-12-15).

The spec lets a test rewrite the derived database directly only in the
scenarios it marks as a derived-database exception; QUESTION 4 confirmed the
extension to out-of-order evidence, non-object evidence, NaN/Infinity and a
dropped ``related_edges`` table.  The old-schema scenarios need it too: no
released memfw (v0.2.0 to v0.8.2 were tried) writes a ``related_items`` table
without ``tenant``/``scope``, so the old schema is made by dropping the two
columns from a freshly built database (listed as a spec gap in the README).

Column-name dependencies (all of them are named by the spec or the proposal):

* ``related_items``: ``id``, ``title``, ``tenant``, ``scope``;
* ``related_edges``: ``src_id``, ``dst_id``, ``method``, ``score``,
  ``evidence``, plus the remaining key columns copied as they are when an edge
  is cloned.

Every helper checks its precondition and reads its change back; a failed
precondition is an ``AssertionError`` carrying ``FIXTURE:``.  No assertion of
the suite reads the database through this module.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from _support import fixture_error


def _connect(db: Path) -> sqlite3.Connection:
    if not db.is_file():
        raise fixture_error(f"no derived database at {db}")
    return sqlite3.connect(str(db), isolation_level=None)


def _columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table}")')]


def _no_side_files(db: Path) -> None:
    leftovers = sorted(p.name for p in db.parent.glob(db.name + "*") if p.name != db.name)
    if leftovers:
        raise fixture_error(f"the rewrite left side files behind: {leftovers}")


def drop_tenant_scope(db: Path) -> None:
    """Old schema: ``related_items`` without ``tenant`` and ``scope``."""

    connection = _connect(db)
    try:
        columns = _columns(connection, "related_items")
        if not {"tenant", "scope"} <= set(columns):
            raise fixture_error(f"related_items has no tenant/scope to drop: {columns}")
        connection.execute("ALTER TABLE related_items DROP COLUMN scope")
        connection.execute("ALTER TABLE related_items DROP COLUMN tenant")
        connection.execute("VACUUM")
        after = _columns(connection, "related_items")
        if "tenant" in after or "scope" in after:
            raise fixture_error(f"the columns are still there: {after}")
    finally:
        connection.close()
    _no_side_files(db)


def has_columns(db: Path, table: str, *names: str) -> bool:
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return set(names) <= set(_columns(connection, table))
    finally:
        connection.close()


def set_item_title_blob(db: Path, memory_id: str) -> None:
    """``related_items.title`` of one row becomes a BLOB of the same bytes."""

    connection = _connect(db)
    try:
        cursor = connection.execute(
            "UPDATE related_items SET title = CAST(title AS BLOB) WHERE id = ?", (memory_id,)
        )
        if cursor.rowcount != 1:
            raise fixture_error(f"title rewrite touched {cursor.rowcount} rows")
        kind = connection.execute(
            "SELECT typeof(title) FROM related_items WHERE id = ?", (memory_id,)
        ).fetchone()
        if kind != ("blob",):
            raise fixture_error(f"title of {memory_id} is {kind}, not a blob")
    finally:
        connection.close()
    _no_side_files(db)


def _edge_rowids(connection: sqlite3.Connection, src: str, dst: str, method: str) -> list[int]:
    return [
        int(row[0])
        for row in connection.execute(
            "SELECT rowid FROM related_edges WHERE src_id = ? AND dst_id = ? AND method = ?",
            (src, dst, method),
        )
    ]


def clone_edge(db: Path, src: str, dst: str, template_method: str, methods: list[str]) -> None:
    """Append copies of one edge under other method names, in the given order.

    The rows are appended one by one, so their physical (rowid) order is the
    order of methods - deliberately not ascending.  Evidence is a JSON object
    ``{"method": <name>}`` like the built rows, with the method name swapped.
    """

    connection = _connect(db)
    try:
        columns = _columns(connection, "related_edges")
        for needed in ("src_id", "dst_id", "method", "score", "evidence"):
            if needed not in columns:
                raise fixture_error(f"related_edges has no {needed}: {columns}")
        rowids = _edge_rowids(connection, src, dst, template_method)
        if len(rowids) != 1:
            raise fixture_error(f"edge {src}->{dst} {template_method} found {len(rowids)} times")
        template = connection.execute(
            f"SELECT {', '.join(columns)} FROM related_edges WHERE rowid = ?", (rowids[0],)
        ).fetchone()
        for method in methods:
            values = dict(zip(columns, template, strict=True))
            values["method"] = method
            values["evidence"] = json.dumps({"method": method})
            connection.execute(
                f"INSERT INTO related_edges ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                [values[name] for name in columns],
            )
        stored = [
            row[0]
            for row in connection.execute(
                "SELECT method FROM related_edges WHERE src_id = ? AND dst_id = ? ORDER BY rowid",
                (src, dst),
            )
        ]
        if stored[-len(methods) :] != methods:
            raise fixture_error(f"physical order of the clones is {stored}, wanted {methods} last")
    finally:
        connection.close()
    _no_side_files(db)


def set_edge_evidence(db: Path, src: str, dst: str, method: str, text: str) -> None:
    connection = _connect(db)
    try:
        cursor = connection.execute(
            "UPDATE related_edges SET evidence = ? WHERE src_id = ? AND dst_id = ? AND method = ?",
            (text, src, dst, method),
        )
        if cursor.rowcount != 1:
            raise fixture_error(f"evidence rewrite touched {cursor.rowcount} rows")
        stored = connection.execute(
            "SELECT evidence FROM related_edges WHERE src_id = ? AND dst_id = ? AND method = ?",
            (src, dst, method),
        ).fetchone()
        if stored != (text,):
            raise fixture_error(f"evidence reads back as {stored!r}")
    finally:
        connection.close()
    _no_side_files(db)


def set_edge_score_sql(db: Path, src: str, dst: str, method: str, literal: str) -> float:
    """Set the score through an SQL literal (``9e999`` reads back as +Infinity)."""

    connection = _connect(db)
    try:
        cursor = connection.execute(
            f"UPDATE related_edges SET score = {literal} "
            "WHERE src_id = ? AND dst_id = ? AND method = ?",
            (src, dst, method),
        )
        if cursor.rowcount != 1:
            raise fixture_error(f"score rewrite touched {cursor.rowcount} rows")
        value = connection.execute(
            "SELECT score FROM related_edges WHERE src_id = ? AND dst_id = ? AND method = ?",
            (src, dst, method),
        ).fetchone()[0]
    finally:
        connection.close()
    _no_side_files(db)
    return float(value)


def drop_table(db: Path, table: str) -> None:
    connection = _connect(db)
    try:
        connection.execute(f'DROP TABLE "{table}"')
        left = [row[0] for row in connection.execute("SELECT name FROM sqlite_master")]
        if table in left:
            raise fixture_error(f"{table} is still there: {left}")
    finally:
        connection.close()
    _no_side_files(db)


def overwrite_not_sqlite(db: Path) -> None:
    db.write_bytes(b"this is not a sqlite database at all\n" * 8)


def set_semantic_model(db: Path, src: str, dst: str, model: str) -> None:
    """The ``model`` of one semantic edge's evidence becomes another value."""

    connection = _connect(db)
    try:
        row = connection.execute(
            "SELECT evidence FROM related_edges "
            "WHERE src_id = ? AND dst_id = ? AND method = 'semantic'",
            (src, dst),
        ).fetchone()
        if row is None:
            raise fixture_error(f"no semantic edge {src}->{dst}")
        evidence = json.loads(row[0])
        if not isinstance(evidence, dict) or "model" not in evidence:
            raise fixture_error(f"semantic evidence carries no model: {row[0]!r}")
        if evidence["model"] == model:
            raise fixture_error("the new model equals the old one")
        evidence["model"] = model
        text = json.dumps(evidence)
    finally:
        connection.close()
    set_edge_evidence(db, src, dst, "semantic", text)


def semantic_models(db: Path, src: str) -> dict[str, str]:
    """dst id -> evidence model of the subject's outgoing semantic edges."""

    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT dst_id, evidence FROM related_edges WHERE src_id = ? AND method = 'semantic'",
            (src,),
        ).fetchall()
    finally:
        connection.close()
    return {str(dst): json.loads(evidence).get("model", "") for dst, evidence in rows}


_LOCKER = r"""
import sqlite3, sys
connection = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=30)
connection.execute("BEGIN EXCLUSIVE")
sys.stdout.write("locked\n")
sys.stdout.flush()
sys.stdin.readline()
connection.execute("ROLLBACK")
connection.close()
sys.stdout.write("released\n")
sys.stdout.flush()
"""


@contextmanager
def exclusive_lock(db: Path) -> Iterator[None]:
    """Another process holds ``BEGIN EXCLUSIVE`` on db until the block ends."""

    proc = subprocess.Popen(
        [sys.executable, "-c", _LOCKER, str(db)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        if line.strip() != "locked":
            raise fixture_error(f"lock holder did not lock: {line!r} {proc.stderr.read()!r}")
        yield
    finally:
        if proc.poll() is None:
            assert proc.stdin is not None
            proc.stdin.write("\n")
            proc.stdin.flush()
            released = proc.stdout.readline() if proc.stdout else ""
            proc.wait(timeout=60)
            if released.strip() != "released":
                raise fixture_error(f"lock holder did not release cleanly: {released!r}")
