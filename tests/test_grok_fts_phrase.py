"""Valid FTS5 expressions must reach MATCH unchanged. Synthetic rows only."""

from __future__ import annotations

import sqlite3

from memfw.history.simple_fts import _fts_match_scores
from memfw.recall.simple_fts import search_memory_fts


def _memory() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE VIRTUAL TABLE memfw_boundary_fts USING fts5(memory_id UNINDEXED, body)"
    )
    rows = (
        ("phrase", "north star is a phrase"),
        ("split", "north one star are separated"),
        ("both", "moss ladder filament"),
        ("moss", "moss only"),
    )
    connection.executemany(
        "INSERT INTO memfw_boundary_fts(memory_id, body) VALUES (?, ?)", rows
    )
    return connection


def _turns() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE VIRTUAL TABLE conversation_turns_fts USING fts5(text)")
    connection.execute(
        "INSERT INTO conversation_turns_fts(text) VALUES ('north star is a phrase')"
    )
    connection.execute(
        "INSERT INTO conversation_turns_fts(text) VALUES ('north one star are separated')"
    )
    return connection


def _match_count(connection: sqlite3.Connection, run) -> int:
    seen: list[str] = []

    def trace(statement: str) -> None:
        if " MATCH " in statement.upper():
            seen.append(statement)

    connection.set_trace_callback(trace)
    try:
        run()
    finally:
        connection.set_trace_callback(None)
    return len(seen)


def _ids(connection: sqlite3.Connection, query: str) -> list[str]:
    return search_memory_fts(connection, query, 10)


def test_quoted_phrase_keeps_adjacency() -> None:
    connection = _memory()
    assert _ids(connection, '"north star"') == ["phrase"]
    assert _match_count(connection, lambda: _ids(connection, '"north star"')) == 1


def _raw(connection: sqlite3.Connection, query: str) -> list[str]:
    rows = connection.execute(
        "SELECT memory_id FROM memfw_boundary_fts WHERE memfw_boundary_fts MATCH ? "
        "ORDER BY rank LIMIT ?",
        (query, 10),
    ).fetchall()
    return [str(row[0]) for row in rows]


def test_boolean_prefix_column_and_near_match_the_raw_expression() -> None:
    connection = _memory()
    queries = (
        "moss OR ladder",
        "moss AND ladder",
        "moss NOT ladder",
        "fila*",
        "body:moss",
        "NEAR(north star, 10)",
    )
    for query in queries:
        assert _ids(connection, query) == _raw(connection, query), query
        assert _match_count(connection, lambda query=query: _ids(connection, query)) == 1


def test_syntax_error_is_sanitized_once_and_does_not_raise() -> None:
    connection = _memory()
    query = "How many filaments does the river sketch use?"
    assert _ids(connection, query) == []
    assert _match_count(connection, lambda: _ids(connection, query)) == 2
    assert _ids(connection, "???") == []
    assert _match_count(connection, lambda: _ids(connection, "???")) == 1


def test_simple_echo_segmenter_keeps_a_quoted_phrase() -> None:
    from memfw.ports.types import RecallBudget
    from memfw.recall.simple_fts import SimpleFtsProvider

    connection = sqlite3.connect(":memory:")

    def refuse(_connection: sqlite3.Connection) -> None:
        raise RuntimeError("no simple")

    provider = SimpleFtsProvider(connection, loader=refuse, segment=lambda text: text)
    provider.index("phrase", "north star is a phrase")
    provider.index("split", "north one star are separated")
    provider.tokenizer = "simple"
    provider.tokenizer_reason = ""
    rows = provider.search(
        '"north star"', limit=10, budget=RecallBudget(), tenant="", as_of=None
    )
    assert [row.ref for row in rows] == ["phrase"]


def test_history_match_keeps_a_phrase() -> None:
    connection = _turns()
    scores = _fts_match_scores(connection, '"north star"')
    assert list(scores) == [1]
    assert _match_count(
        connection, lambda: _fts_match_scores(connection, '"north star"')
    ) == 1
