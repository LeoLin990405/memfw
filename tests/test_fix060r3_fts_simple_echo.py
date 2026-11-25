"""fix060r3: the ``simple`` echo branch of ``SimpleFtsProvider`` runs valid MATCH as written.

When the libsimple segmenter returns the user text unchanged, the provider
used to run ``sanitize_fts_query`` before SQLite saw anything, unless the
text matched a short allow-list. Spec ``fix-fts-phrase-060``: every valid FTS5
expression keeps its match string, results and order; only a rejected query
is sanitized, with at most one extra statement.

libsimple is not available here. As in ``test_grok_fts_phrase.py`` the table
is unicode61 and the provider is switched to ``tokenizer="simple"`` with an
echoing segmenter, which exercises exactly the echo branch's call path.
"""

from __future__ import annotations

import sqlite3

import pytest

from memfw.ports.fts import sanitize_fts_query
from memfw.ports.types import RecallBudget
from memfw.recall.simple_fts import SimpleFtsProvider

_DOCS = {
    "first": "north star over the harbor",
    "apart": "north one star apart here",
    "later": "river north then star later",
    "other": "quiet meadow lantern",
}


def _refuse(_connection: sqlite3.Connection) -> None:
    raise RuntimeError("no simple")


def _echo_provider(segment=lambda text: text) -> tuple[sqlite3.Connection, SimpleFtsProvider]:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(conn, loader=_refuse, segment=segment)
    for doc_id, body in _DOCS.items():
        provider.index(doc_id, body)
    provider.tokenizer = "simple"
    provider.tokenizer_reason = ""
    return conn, provider


def _native(conn: sqlite3.Connection, query: str) -> list[str] | None:
    try:
        rows = conn.execute(
            "SELECT memory_id FROM memfw_boundary_fts WHERE memfw_boundary_fts MATCH ? "
            "ORDER BY rank LIMIT ?",
            (query, 10),
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    return [str(row[0]) for row in rows]


def _search(conn: sqlite3.Connection, provider: SimpleFtsProvider, query: str):
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        rows = provider.search(query, limit=10, budget=RecallBudget(), tenant="", as_of=None)
    finally:
        conn.set_trace_callback(None)
    matches = [s for s in statements if "MATCH" in s.upper()]
    return [row.ref for row in rows], matches


def _literal(query: str) -> str:
    return "'" + query.replace("'", "''") + "'"


_VALID = [
    "^ north",
    "^north + star",
    "NEAR(north star)",
    "north + star",
    "north+star",
    "x^2",
    "^_^ north",
    "NEAR(north star) OR meadow",
    "body:^ north",
    '"north star"',
    "north OR river",
    "north NOT river",
    "nor*",
    "body:north",
    "NEAR(north star, 2)",
    "north star",
    "(north OR river) AND star",
    "-body:north",
]


@pytest.mark.parametrize("query", _VALID)
def test_echo_branch_runs_valid_query_once_as_written(query: str) -> None:
    conn, provider = _echo_provider()
    native = _native(conn, query)
    assert native is not None, query
    rows, matches = _search(conn, provider, query)
    assert rows == native
    assert len(matches) == 1, matches
    assert _literal(query) in matches[0], matches
    conn.close()


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("^ north", ["apart", "first"]),
        ("^north + star", ["first"]),
        ("NEAR(north star)", ["apart", "first", "later"]),
    ],
)
def test_codex_counterexamples_on_echo_branch(query: str, expected: list[str]) -> None:
    conn, provider = _echo_provider()
    rows, _ = _search(conn, provider, query)
    assert sorted(rows) == expected
    conn.close()


@pytest.mark.parametrize(
    "query",
    [
        "How many filaments does the north star use?",
        "north star?",
        "NOT north",
        "+ north",
        "NEAR(north star, x)",
        'river "sketch',
        "col:north",
    ],
)
def test_echo_branch_sanitizes_rejected_query_once(query: str) -> None:
    conn, provider = _echo_provider()
    assert _native(conn, query) is None, query
    rows, matches = _search(conn, provider, query)
    safe = sanitize_fts_query(query)
    assert safe is not None
    assert len(matches) == 2, matches
    assert _literal(query) in matches[0]
    assert _literal(safe) in matches[1]
    assert rows == _native(conn, safe)
    conn.close()


def test_echo_branch_with_nothing_searchable_returns_empty() -> None:
    conn, provider = _echo_provider()
    rows, matches = _search(conn, provider, "???")
    assert rows == []
    assert len(matches) == 1  # the original attempt; sanitizing yields nothing
    conn.close()


def test_rewritten_libsimple_expression_is_still_kept() -> None:
    """A segmenter that returns a structured expression (``prepared != query``) is unchanged."""

    conn, provider = _echo_provider(segment=lambda _text: '"north" AND "star"')
    rows, matches = _search(conn, provider, "north star")
    assert rows == _native(conn, '"north" AND "star"')
    assert len(matches) == 1 and _literal('"north" AND "star"') in matches[0]
    conn.close()


def test_cjk_unicode61_fallback_keeps_baseline_and_then_or() -> None:
    """Out of this change: the unicode61 + jieba fallback for Chinese is the baseline path."""

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(conn, loader=_refuse, segment=lambda _t: "")
    provider.index("cjk", "城北渡口把潮汐表钉在木牌上")
    rows, matches = _search(conn, provider, "木牌潮汐")
    assert rows == ["cjk"]
    assert matches and " AND " in matches[0]
    conn.close()


# --- unicode61 + jieba fallback for Chinese: baseline da0e834a term list ----

_CJK_DOCS = {"m1": "北京 天气", "m2": "北京 地铁", "m3": "上海 天气"}


def _cjk_provider() -> tuple[sqlite3.Connection, SimpleFtsProvider]:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(conn, loader=_refuse, segment=lambda _t: "")
    for doc_id, body in _CJK_DOCS.items():
        provider.index(doc_id, body)
    return conn, provider


def _baseline_and_then_or(conn: sqlite3.Connection, query: str) -> tuple[list[str], list[str]]:
    """da0e834a: quote every ``_fallback_terms`` token, AND first, then OR."""

    from memfw.recall.simple_fts import _jieba_tokens

    # Frozen da0e834a ``_fallback_terms``: length >= 2, casefold dedup, at most 16.
    seen: set[str] = set()
    terms: list[str] = []
    for token in _jieba_tokens(query):
        if len(token) < 2 or token.casefold() in seen:
            continue
        seen.add(token.casefold())
        terms.append(token)
        if len(terms) == 16:
            break
    quoted = ['"' + t.replace('"', '""') + '"' for t in terms]
    sent: list[str] = []
    found: list[str] = []
    for joiner in (" AND ", " OR "):
        expr = joiner.join(quoted)
        sent.append(expr)
        found = [
            str(r[0])
            for r in conn.execute(
                "SELECT memory_id FROM memfw_boundary_fts WHERE memfw_boundary_fts MATCH ? "
                "ORDER BY rank LIMIT ?",
                (expr, 10),
            ).fetchall()
        ]
        if found or len(quoted) == 1:
            break
    return found, sent


@pytest.mark.parametrize(
    "query", ["北京...天气", "北京&&天气", "北京 -- 天气", "北京天气", "北京 天气 地铁", "北京"]
)
def test_cjk_fallback_runs_baseline_match_strings(query: str) -> None:
    conn, provider = _cjk_provider()
    expected, sent = _baseline_and_then_or(conn, query)
    rows, matches = _search(conn, provider, query)
    assert rows == expected
    assert len(matches) == len(sent), matches
    for expr, statement in zip(sent, matches, strict=True):
        assert _literal(expr) in statement, (expr, statement)
    conn.close()


def test_cjk_fallback_punct_term_falls_back_to_or_like_baseline() -> None:
    conn, provider = _cjk_provider()
    rows, _ = _search(conn, provider, "北京...天气")
    assert sorted(rows) == ["m1", "m2", "m3"]
    conn.close()


def test_cjk_fallback_uses_guarded_terms_only_when_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token SQLite cannot take (a lone surrogate) swaps in the guarded list once."""

    import memfw.recall.simple_fts as simple_fts

    conn, provider = _cjk_provider()
    monkeypatch.setattr(simple_fts, "_jieba_tokens", lambda _t: ["北京", "x\ud800y", "天气"])
    rows, matches = _search(conn, provider, "北京天气")
    assert rows == ["m1"]
    # The surrogate never reaches SQLite (bind fails), so only the guarded AND is traced.
    assert len(matches) == 1 and _literal('"北京" AND "天气"') in matches[0], matches
    conn.close()


def test_cjk_fallback_non_query_error_is_unavailable() -> None:
    from memfw.ports.types import ProviderUnavailable

    conn, provider = _cjk_provider()
    conn.execute("DROP TABLE memfw_boundary_fts")
    with pytest.raises(ProviderUnavailable):
        provider.search("北京天气", limit=10, budget=RecallBudget(), tenant="", as_of=None)
    conn.close()
