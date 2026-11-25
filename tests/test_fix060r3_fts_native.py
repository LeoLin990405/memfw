"""fix060r3: every valid FTS5 ``MATCH`` runs exactly as SQLite would run it.

Spec ``fix-fts-phrase-060`` (recall): a query that is a valid FTS5 expression
keeps the same match string, the same results and the same order. Only a query
that SQLite rejects is sanitized, with at most one extra statement.

Every case uses a synthetic in-memory FTS5 table. For each query the helper's
actual ``MATCH`` parameters are recorded and compared with a native
parameterized ``MATCH`` on the same table.
"""

from __future__ import annotations

import random
import sqlite3

import pytest

from memfw.ports.fts import is_fts_syntax_error, run_fts_match, sanitize_fts_query
from memfw.recall.simple_fts import (
    SimpleFtsProvider,
    SimpleUnavailable,
    search_memory_fts,
)

_DOCS = {
    "first": "north star over the harbor",
    "apart": "north one star apart here",
    "later": "river north then star later",
    "other": "quiet meadow lantern",
}

_SQL = "SELECT doc_id FROM t WHERE t MATCH ? ORDER BY rank, doc_id"


def _table() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE VIRTUAL TABLE t USING fts5(doc_id UNINDEXED, body)")
    conn.executemany("INSERT INTO t(doc_id, body) VALUES (?, ?)", list(_DOCS.items()))
    return conn


def _native(conn: sqlite3.Connection, query: str) -> list[str] | sqlite3.OperationalError:
    try:
        return [row[0] for row in conn.execute(_SQL, (query,)).fetchall()]
    except sqlite3.OperationalError as exc:
        return exc


def _via_helper(conn: sqlite3.Connection, query: str) -> tuple[list[str] | None, list[str]]:
    seen: list[str] = []

    def execute(expr: str):
        seen.append(expr)
        return conn.execute(_SQL, (expr,))

    cursor = run_fts_match(query, execute)
    rows = None if cursor is None else [row[0] for row in cursor.fetchall()]
    return rows, seen


def _assert_native_contract(conn: sqlite3.Connection, query: str) -> None:
    native = _native(conn, query)
    rows, seen = _via_helper(conn, query)
    assert len(seen) <= 2, (query, seen)
    if isinstance(native, list):
        assert seen == [query], (query, seen)
        assert rows == native, (query, rows, native)
        return
    assert is_fts_syntax_error(native), (query, native)
    assert seen[:1] == [query], (query, seen)
    safe = sanitize_fts_query(query)
    if safe is None or safe == query:
        assert seen == [query] and rows is None, (query, seen, rows)
    else:
        assert seen == [query, safe], (query, seen)
        assert rows == _native(conn, safe), (query, rows)


# --- the three Codex r2 counterexamples ------------------------------------


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("^ north", ["apart", "first"]),
        ("^north + star", ["first"]),
        ("NEAR(north star)", ["apart", "first", "later"]),
    ],
)
def test_codex_counterexamples_run_as_written(query: str, expected: list[str]) -> None:
    conn = _table()
    native = _native(conn, query)
    assert isinstance(native, list) and sorted(native) == expected
    rows, seen = _via_helper(conn, query)
    assert seen == [query]
    assert rows == native
    conn.close()


# --- valid forms keep native semantics -------------------------------------

_VALID = [
    "north",
    "^north",
    "^ north",
    "^  north",
    "^\tnorth",
    "( ^ north )",
    "^ north star",
    "^ north OR ^ river",
    "body:^ north",
    "body: ^ north",
    "{body}:^ north",
    "^ north*",
    '^ "north star"',
    "^north + star",
    "^ north + star",
    "north + star",
    "north+star",
    "north + one + star",
    '"north" + "star"',
    "north + star*",
    "NEAR(north star)",
    "NEAR( north star )",
    "NEAR(north star, 2)",
    "NEAR(north star,0)",
    "NEAR(north star river)",
    "NEAR(north + star harbor)",
    "NEAR(north star) OR meadow",
    "body:NEAR(north star)",
    "body : NEAR(north star)",
    "x^2",
    "alpha ^beta",
    "north ^star",
    '"north star"',
    "moss OR ladder",
    "moss NOT ladder",
    "north NOT river",
    "north AND star",
    "fila*",
    "nor*",
    "(north OR river) AND star",
    "body:north",
    "{body}:north",
    "- body:north",
    "-body:north",
    "-{body}:north",
    "north star",
    "^_^ north",
    "BM25 算法？",
    "north\x00star",
]


@pytest.mark.parametrize("query", _VALID)
def test_valid_query_is_executed_once_unchanged(query: str) -> None:
    conn = _table()
    native = _native(conn, query)
    assert isinstance(native, list), (query, native)
    rows, seen = _via_helper(conn, query)
    assert seen == [query]
    assert rows == native
    conn.close()


def test_spec_scenario_quoted_phrase_keeps_adjacency() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE VIRTUAL TABLE t USING fts5(doc_id UNINDEXED, body)")
    conn.executemany(
        "INSERT INTO t(doc_id, body) VALUES (?, ?)",
        [("a", "north star is a phrase"), ("b", "north one star are separated")],
    )
    rows, seen = _via_helper(conn, '"north star"')
    assert rows == ["a"] and seen == ['"north star"']
    conn.close()


# --- invalid input still sanitized, once -----------------------------------

_INVALID = [
    "How many filaments does the river sketch use?",
    "^",
    "^ ",
    "+ north",
    "north +",
    "north + + star",
    "NEAR(north star",
    "NEAR(north star, x)",
    "NEAR()",
    "NEAR(,)",
    "north AND",
    "NOT north",
    "OR",
    'river "sketch',
    "col:river",
    "((north star",
    "north)",
    "()",
    "^^north",
    "^(north)",
    "north^",
    "river; sketch!",
    "???",
    "*():^+-",
]


@pytest.mark.parametrize("query", _INVALID)
def test_rejected_query_is_sanitized_at_most_once(query: str) -> None:
    conn = _table()
    native = _native(conn, query)
    assert isinstance(native, sqlite3.OperationalError), (query, native)
    _assert_native_contract(conn, query)
    conn.close()


def test_spec_scenario_broken_syntax_still_returns_rows() -> None:
    conn = _table()
    rows, seen = _via_helper(conn, "Does the north star shine?")
    assert seen == ["Does the north star shine?", sanitize_fts_query("Does the north star shine?")]
    assert rows == []  # implicit AND of all words; no doc holds "Does"
    rows, _ = _via_helper(conn, "north star?")
    assert rows == _native(conn, '"north" "star"')
    conn.close()


def test_bad_near_distance_is_a_rejection_not_a_crash() -> None:
    """SQLite says ``expected integer, got "x"`` for ``NEAR(a b, x)``: still a rejected query."""

    conn = _table()
    native = _native(conn, "NEAR(north star, x)")
    assert isinstance(native, sqlite3.OperationalError)
    assert is_fts_syntax_error(native)
    rows, seen = _via_helper(conn, "NEAR(north star, x)")
    assert seen == ["NEAR(north star, x)", sanitize_fts_query("NEAR(north star, x)")]
    assert rows == []
    conn.close()


def test_non_syntax_errors_propagate() -> None:
    def execute(_expr: str):
        raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        run_fts_match("^ north", execute)


# --- randomized grammar-boundary sweep -------------------------------------

_PIECES = [
    "north",
    "star",
    "river",
    "nor",
    "^",
    "+",
    "*",
    "(",
    ")",
    '"',
    ",",
    ":",
    "body",
    "{body}",
    "{",
    "}",
    "-",
    "NEAR",
    "AND",
    "OR",
    "NOT",
    "2",
    "0",
    " ",
    " ",
    " ",
    "\t",
    "?",
    "中文",
]


def test_random_queries_follow_native_contract() -> None:
    rng = random.Random(20261125)
    conn = _table()
    checked = 0
    for _ in range(3000):
        query = "".join(rng.choice(_PIECES) for _ in range(rng.randint(1, 8)))
        _assert_native_contract(conn, query)
        checked += 1
    assert checked == 3000
    conn.close()


# --- provider path (SimpleFtsProvider) -------------------------------------


def _refuse_simple(_conn: sqlite3.Connection) -> None:
    raise SimpleUnavailable()


@pytest.mark.parametrize("query", ["^ north", "^north + star", "NEAR(north star)"])
def test_simple_fts_provider_sends_valid_query_unchanged(query: str) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(conn, loader=_refuse_simple, segment=lambda _t: "")
    for doc_id, body in _DOCS.items():
        provider.index(doc_id, body)
    native = sorted(_native(_table(), query))
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    rows = search_memory_fts(conn, query, 10)
    conn.set_trace_callback(None)
    assert sorted(rows) == native
    match_sql = [s for s in statements if "MATCH" in s.upper()]
    assert len(match_sql) == 1, match_sql
    assert "'" + query + "'" in match_sql[0], match_sql
    conn.close()


def test_parser_stack_overflow_is_a_rejection() -> None:
    conn = _table()
    query = "(" * 300 + "north" + ")" * 300
    native = _native(conn, query)
    assert isinstance(native, sqlite3.OperationalError) and is_fts_syntax_error(native)
    rows, seen = _via_helper(conn, query)
    assert seen == [query, '"north"']
    assert rows == _native(conn, '"north"')
    conn.close()


@pytest.mark.parametrize(
    "query", ['"north star"', "body:north", "NEAR(north star)", "north + star"]
)
def test_detail_none_refusal_is_a_rejection(query: str) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE VIRTUAL TABLE t USING fts5(doc_id UNINDEXED, body, detail=none)")
    conn.executemany("INSERT INTO t(doc_id, body) VALUES (?, ?)", list(_DOCS.items()))
    native = _native(conn, query)
    assert isinstance(native, sqlite3.OperationalError) and is_fts_syntax_error(native)
    _assert_native_contract(conn, query)
    conn.close()


@pytest.mark.parametrize("query", ["north + star\ud800", "NEAR(north star\udc00)", "x^2 \ud800"])
def test_lone_surrogate_falls_back_to_sanitized(query: str) -> None:
    conn = _table()
    rows, seen = _via_helper(conn, query)
    safe = sanitize_fts_query(query)
    assert seen == [query, safe]
    assert rows == _native(conn, safe)
    conn.close()
