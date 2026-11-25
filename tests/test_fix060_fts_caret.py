"""fix060: a legal FTS5 initial-token query ``^term`` keeps its native meaning.

Every case runs on a synthetic in-memory SQLite FTS5 table and compares the
provider path with a parameterized native ``MATCH`` on the same table.
"""

from __future__ import annotations

import sqlite3

import pytest

from memfw.ports.fts import run_fts_match, sanitize_fts_query
from memfw.recall.simple_fts import (
    SimpleFtsProvider,
    SimpleUnavailable,
    search_memory_fts,
)

_DOCS = {
    "first": "north star over the harbor",
    "later": "river north bend",
    "other": "quiet meadow lantern",
}


def _refuse_simple(_conn: sqlite3.Connection) -> None:
    raise SimpleUnavailable()


def _raw_table() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE VIRTUAL TABLE t USING fts5(doc_id UNINDEXED, body)")
    conn.executemany("INSERT INTO t(doc_id, body) VALUES (?, ?)", list(_DOCS.items()))
    return conn


def _native(conn: sqlite3.Connection, query: str) -> list[str]:
    rows = conn.execute("SELECT doc_id FROM t WHERE t MATCH ? ORDER BY doc_id", (query,))
    return [row[0] for row in rows]


def _via_helper(conn: sqlite3.Connection, query: str, seen: list[str]) -> list[str]:
    def execute(expr: str):
        seen.append(expr)
        return conn.execute("SELECT doc_id FROM t WHERE t MATCH ? ORDER BY doc_id", (expr,))

    cursor = run_fts_match(query, execute)
    return [] if cursor is None else [row[0] for row in cursor]


@pytest.mark.parametrize(
    "query",
    [
        "^north",
        "^river",
        "^north star",
        "^north OR ^river",
        "body:^north",
        "{body}:^north",
        "^north*",
        '^"north star"',
        "(^north)",
        "^north AND star",
    ],
)
def test_helper_runs_legal_caret_query_as_written(query: str) -> None:
    conn = _raw_table()
    native = _native(conn, query)
    seen: list[str] = []
    assert _via_helper(conn, query, seen) == native
    assert seen == [query]
    conn.close()


def test_caret_north_matches_only_documents_starting_with_north() -> None:
    conn = _raw_table()
    assert _native(conn, "^north") == ["first"]
    seen: list[str] = []
    assert _via_helper(conn, "^north", seen) == ["first"]
    conn.close()


def test_simple_fts_provider_keeps_native_caret_semantics() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(conn, loader=_refuse_simple, segment=lambda _t: "")
    for doc_id, body in _DOCS.items():
        provider.index(doc_id, body)
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    rows = search_memory_fts(conn, "^north", 10)
    conn.set_trace_callback(None)
    assert rows == ["first"]
    match_sql = [s for s in statements if "MATCH" in s.upper()]
    assert match_sql, statements
    assert all("'\"north\"'" not in s for s in match_sql), match_sql
    conn.close()


@pytest.mark.parametrize(
    "query",
    [
        "^",
        "a ^ b",
        "north^",
        "^^north",
        "^(north)",
        "x^2",
        "alpha^beta",
        "^alpha^beta",
        "^_^ north",
        "中文^测试",
        "^north x^2",
    ],
)
def _assert_native_semantics(conn: sqlite3.Connection, query: str) -> None:
    """fix-fts-phrase-060 spec, "Valid FTS queries pass through unchanged".

    A query SQLite accepts runs once, as written, with SQLite's own rows. A
    query SQLite rejects with a syntax error is sanitized: at most two
    statements, the last one the sanitized string, with that string's native
    rows; when nothing is left after sanitizing there are no rows.
    """

    seen: list[str] = []
    rows = _via_helper(conn, query, seen)
    try:
        native = _native(conn, query)
    except sqlite3.OperationalError:
        native = None
    if native is not None:
        assert seen == [query]
        assert rows == native
        return
    safe = sanitize_fts_query(query)
    assert len(seen) <= 2
    assert set(seen) <= {query, safe}
    if safe is None or safe == query:
        assert rows == []
        assert safe not in seen or safe == query
    else:
        assert seen[-1] == safe
        assert rows == _native(conn, safe)


@pytest.mark.parametrize(
    "query",
    [
        "^",
        "a ^ b",
        "north^",
        "^^north",
        "^(north)",
        "x^2",
        "alpha^beta",
        "^alpha^beta",
        "^_^ north",
        "中文^测试",
        "^north x^2",
    ],
)
def test_caret_that_does_not_open_a_term_follows_native_sqlite(query: str) -> None:
    """A ``^`` SQLite accepts (``x^2``, ``a ^ b``, ``^_^ north``) keeps SQLite's
    own reading; one SQLite rejects (``^``, ``north^``, ``^(north)``) is
    sanitized once."""

    conn = _raw_table()
    _assert_native_semantics(conn, query)
    conn.close()


def test_plus_and_distance_less_near_follow_native_sqlite() -> None:
    """``^river +bend`` and ``NEAR(north star)`` are valid FTS5: run as written."""

    conn = _raw_table()
    for query in ("^river +bend", "NEAR(north star)"):
        _assert_native_semantics(conn, query)
    conn.close()
