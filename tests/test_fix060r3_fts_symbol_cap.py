"""fix060r3: symbol-only tokens do not crowd out CJK terms in the unicode61 fallback.

Spec ``fix-fts-phrase-060`` (recall), Exception (Leo 2026-11-25), read narrowly
(planner ruling A): only when a query has more than 16 candidate tokens
(length >= 2, casefold dedup) are symbol-only tokens dropped before the cap.
Every other query keeps the baseline ``da0e834a`` match strings byte for byte,
and no FTS statement is added (at most two per query).

All data is synthetic and in memory.
"""

from __future__ import annotations

import random
import sqlite3

import pytest

from memfw.ports.fts import fts_safe_tokens
from memfw.ports.types import RecallBudget
from memfw.recall.simple_fts import SimpleFtsProvider, _jieba_tokens

_DOCS = {
    "dock": "城北渡口把潮汐表钉在木牌上",
    "gate": "南门木牌写着停航",
    "m1": "北京 天气",
    "m2": "北京 地铁",
    "m3": "上海 天气",
}


def _refuse(_connection: sqlite3.Connection) -> None:
    raise RuntimeError("no simple")


def _provider() -> tuple[sqlite3.Connection, SimpleFtsProvider]:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(conn, loader=_refuse, segment=lambda _t: "")
    for doc_id, body in _DOCS.items():
        provider.index(doc_id, body)
    assert provider.tokenizer == "unicode61"
    return conn, provider


def _search(conn: sqlite3.Connection, provider: SimpleFtsProvider, query: str):
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        rows = provider.search(query, limit=10, budget=RecallBudget(), tenant="", as_of=None)
    finally:
        conn.set_trace_callback(None)
    return [row.ref for row in rows], [s for s in statements if "MATCH" in s.upper()]


def _literal(expr: str) -> str:
    return "'" + expr.replace("'", "''") + "'"


def _baseline_terms(query: str) -> list[str]:
    """Frozen da0e834a ``_fallback_terms``: length >= 2, casefold dedup, at most 16."""

    seen: set[str] = set()
    terms: list[str] = []
    for token in _jieba_tokens(query):
        if len(token) < 2 or token.casefold() in seen:
            continue
        seen.add(token.casefold())
        terms.append(token)
        if len(terms) == 16:
            break
    return terms


def _run_and_then_or(conn: sqlite3.Connection, terms: list[str]):
    quoted = ['"' + t.replace('"', '""') + '"' for t in terms]
    sent: list[str] = []
    found: list[str] = []
    if not quoted:
        return found, sent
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


def _assert_runs(conn, provider, query: str, terms: list[str]) -> list[str]:
    expected, sent = _run_and_then_or(conn, terms)
    rows, matches = _search(conn, provider, query)
    assert len(matches) <= 2, (query, matches)
    assert len(matches) == len(sent), (query, matches, sent)
    for expr, statement in zip(sent, matches, strict=True):
        assert _literal(expr) in statement, (query, expr, statement)
    assert rows == expected, (query, rows, expected)
    return rows


# --- the spec scenario (:791 in test_fts_query_punct.py) --------------------


def test_spec_scenario_symbol_runs_do_not_crowd_out_cjk() -> None:
    conn, provider = _provider()
    prefix = " ".join("#" * count for count in range(2, 20))  # 18 symbol-only tokens
    rows, matches = _search(conn, provider, f"{prefix} 潮汐")
    assert rows == ["dock"]
    assert len(matches) <= 2, matches
    assert _literal('"潮汐"') in matches[0], matches
    conn.close()


def test_over_cap_query_drops_symbol_tokens_before_the_cap() -> None:
    conn, provider = _provider()
    symbols = ["#" * n for n in range(2, 17)]  # 15 symbol-only tokens
    query = " ".join([*symbols[:8], "木牌", *symbols[8:], "潮汐"])
    baseline = _baseline_terms(query)  # 17 candidates: the baseline cap cuts "潮汐"
    assert len(baseline) == 16 and "潮汐" not in baseline
    _assert_runs(conn, provider, query, ["木牌", "潮汐"])
    conn.close()


def test_over_cap_query_keeps_word_tokens_in_order_and_caps_at_16() -> None:
    conn, provider = _provider()
    words = [f"w{n:02d}" for n in range(20)]
    # The fallback only runs for CJK queries; the trailing CJK word is past the cap.
    query = " ".join(f"{w} %%" if n == 3 else w for n, w in enumerate(words)) + " 潮汐"
    _assert_runs(conn, provider, query, words[:16])
    conn.close()


# --- everything else keeps the baseline match string byte for byte --------


@pytest.mark.parametrize(
    "query",
    [
        "北京...天气",  # symbol token, under the cap: baseline AND with "..." then OR
        "北京&&天气",
        "北京 -- 天气",
        "## 潮汐",
        "北京天气",
        "木牌潮汐",
        " ".join(f"w{n:02d}" for n in range(20)) + " 潮汐",  # over the cap, no symbol token
    ],
)
def test_under_cap_or_symbol_free_query_matches_baseline(query: str) -> None:
    conn, provider = _provider()
    _assert_runs(conn, provider, query, _baseline_terms(query))
    conn.close()


def test_punct_term_under_cap_still_falls_back_to_or() -> None:
    conn, provider = _provider()
    rows, matches = _search(conn, provider, "北京...天气")
    assert sorted(rows) == ["m1", "m2", "m3"]
    assert len(matches) == 2
    conn.close()


_WORDS = ["北京", "天气", "地铁", "上海", "潮汐", "木牌", "渡口", "停航", "alpha", "beta7", "城北"]
_SYMBOLS = ["##", "...", "&&", "--", "%%%", "@@", "~~"]


def test_random_queries_follow_the_narrow_exception() -> None:
    rng = random.Random(20261125)
    conn, provider = _provider()
    for _ in range(400):
        pool = _WORDS + [f"t{n}" for n in range(rng.randint(0, 20))]
        pieces = [rng.choice(_WORDS[:8])]  # at least one CJK word: the fallback path
        pieces += [rng.choice(pool) for _ in range(rng.randint(0, 24))]
        if rng.random() < 0.6:
            pieces += [rng.choice(_SYMBOLS) * rng.randint(1, 4) for _ in range(rng.randint(1, 20))]
            rng.shuffle(pieces)
        query = " ".join(pieces)
        seen: set[str] = set()
        candidates: list[str] = []
        for token in _jieba_tokens(query):
            if len(token) < 2 or token.casefold() in seen:
                continue
            seen.add(token.casefold())
            candidates.append(token)
        if len(candidates) > 16:
            words = [t for t in candidates if fts_safe_tokens(t)]
            terms = words[:16]
        else:
            terms = _baseline_terms(query)
        _assert_runs(conn, provider, query, terms)
    conn.close()


# --- the cap boundary and the symbol-only definition ------------------------


def test_exactly_16_candidates_with_a_symbol_token_stays_baseline() -> None:
    conn, provider = _provider()
    query = " ".join("#" * n for n in range(2, 17)) + " 潮汐"  # 15 symbol runs + 1 word
    terms = _baseline_terms(query)
    assert len(terms) == 16 and '"潮汐"' not in terms
    _assert_runs(conn, provider, query, terms)
    conn.close()


def test_17_candidates_with_a_symbol_token_drops_it() -> None:
    conn, provider = _provider()
    query = " ".join("#" * n for n in range(2, 18)) + " 潮汐"  # 16 symbol runs + 1 word
    rows = _assert_runs(conn, provider, query, ["潮汐"])
    assert rows == ["dock"]
    conn.close()


def test_underscore_mark_and_number_tokens_are_not_symbol_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Letters, marks, numbers and ``_`` keep a token; only the rest is symbol-only.

    Real jieba splits most such tokens into single characters, so the tokens
    are fed in directly.
    """

    import memfw.recall.simple_fts as simple_fts

    keep = ["__", "\u0301\u0301", "１２", "ⅫⅫ", "潮汐"]
    symbols = ["#" * n for n in range(2, 19)]
    conn, provider = _provider()  # index with real jieba first
    monkeypatch.setattr(simple_fts, "_jieba_tokens", lambda _t: [*symbols, *keep])
    _assert_runs(conn, provider, "潮汐 (tokens fed in)", keep)
    conn.close()
