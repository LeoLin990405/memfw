"""fix060r4: one provider query shares one FTS execution budget.

Spec ``fix-fts-phrase-060`` (recall), "at most one extra execution": any query
executes at most two FTS statements (the original attempt and, only on a
syntax error, one sanitized attempt). Codex r3 found that the CJK fallback
(``_and_then_or``: AND, then OR) and the non-CJK compatibility retry each
gave every helper call its own two attempts, so one query could run three or
four statements once SQLite rejected the first one.

The failures are injected with a controlled connection proxy; all data is
synthetic and in memory.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

import pytest

import memfw.recall.simple_fts as simple_fts
from memfw.ports.types import ProviderUnavailable, RecallBudget
from memfw.recall.simple_fts import SimpleFtsProvider

_CJK_DOCS = {
    "m1": "北京 天气",
    "m2": "北京 地铁",
    "m3": "上海 天气",
    "dock": "城北渡口把潮汐表钉在木牌上",
}
_EN_DOCS = {
    "first": "north star over the harbor",
    "apart": "north one star apart here",
    "later": "river north then star later",
    "other": "quiet meadow lantern",
}

_SYNTAX = 'fts5: syntax error near "x"'


def _refuse(_connection: sqlite3.Connection) -> None:
    raise RuntimeError("no simple")


def _no_segment(_text: str) -> str:
    raise RuntimeError("segmenter down")


class _Proxy:
    """Delegates to a real connection; ``fail`` may raise for the n-th statement."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        fail: Callable[[str, tuple, int], BaseException | None],
    ) -> None:
        self._conn = conn
        self._fail = fail
        self.calls: list[tuple[str, tuple]] = []

    def execute(self, sql: str, params: tuple = ()):
        self.calls.append((sql, params))
        exc = self._fail(sql, params, len(self.calls))
        if exc is not None:
            raise exc
        return self._conn.execute(sql, params)


def _provider(docs: dict[str, str], segment) -> tuple[sqlite3.Connection, SimpleFtsProvider]:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(conn, loader=_refuse, segment=segment)
    for doc_id, body in docs.items():
        provider.index(doc_id, body)
    assert provider.tokenizer == "unicode61"
    return conn, provider


def _search(provider: SimpleFtsProvider, query: str) -> list[str]:
    rows = provider.search(query, limit=10, budget=RecallBudget(), tenant="", as_of=None)
    return [row.ref for row in rows]


def _traced(conn: sqlite3.Connection, provider: SimpleFtsProvider, query: str):
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        rows = _search(provider, query)
    finally:
        conn.set_trace_callback(None)
    return rows, [s for s in statements if "MATCH" in s.upper()]


def _native(conn: sqlite3.Connection, expr: str) -> list[str]:
    return [
        str(r[0])
        for r in conn.execute(
            "SELECT memory_id FROM memfw_boundary_fts WHERE memfw_boundary_fts MATCH ? "
            "ORDER BY rank LIMIT ?",
            (expr, 10),
        ).fetchall()
    ]


# --- CJK fallback: AND rejected --------------------------------------------


def test_cjk_and_rejected_with_empty_guarded_retry_stops_within_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex r3 case: AND rejected, guarded retry empty; OR used to run as a third statement."""

    conn, provider = _provider(_CJK_DOCS, lambda _t: "")
    monkeypatch.setattr(simple_fts, "_guarded_terms", lambda _q: [])
    proxy = _Proxy(conn, lambda _s, _p, n: sqlite3.OperationalError(_SYNTAX) if n == 1 else None)
    provider.connection = proxy  # type: ignore[assignment]
    rows = _search(provider, "北京天气")
    assert len(proxy.calls) <= 2, proxy.calls
    assert rows == []  # nothing searchable is left; status stays ok (no exception)
    conn.close()


def test_cjk_and_rejected_then_guarded_and_empty_does_not_run_or(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AND rejected, guarded AND empty: the budget is spent, so OR is not executed."""

    conn, provider = _provider(_CJK_DOCS, lambda _t: "")
    monkeypatch.setattr(simple_fts, "_query_terms", lambda _q: ["北京", "坏词", "天气"])
    monkeypatch.setattr(simple_fts, "_guarded_terms", lambda _q: ["北京", "停航"])

    def fail(_sql: str, params: tuple, _n: int) -> BaseException | None:
        if params and '"坏词"' in str(params[0]):
            return sqlite3.OperationalError(_SYNTAX)
        return None

    proxy = _Proxy(conn, fail)
    provider.connection = proxy  # type: ignore[assignment]
    rows = _search(provider, "北京坏词天气")
    assert len(proxy.calls) <= 2, proxy.calls
    assert [p[0] for _s, p in proxy.calls] == ['"北京" AND "坏词" AND "天气"', '"北京" AND "停航"']
    assert rows == []
    conn.close()


def test_cjk_and_rejected_guarded_and_finds_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, provider = _provider(_CJK_DOCS, lambda _t: "")
    monkeypatch.setattr(simple_fts, "_query_terms", lambda _q: ["北京", "坏词", "天气"])
    monkeypatch.setattr(simple_fts, "_guarded_terms", lambda _q: ["北京", "天气"])
    proxy = _Proxy(
        conn,
        lambda _s, p, _n: sqlite3.OperationalError(_SYNTAX) if '"坏词"' in str(p[0]) else None,
    )
    provider.connection = proxy  # type: ignore[assignment]
    assert _search(provider, "北京坏词天气") == ["m1"]
    assert len(proxy.calls) == 2
    conn.close()


def test_cjk_non_query_error_is_still_unavailable() -> None:
    conn, provider = _provider(_CJK_DOCS, lambda _t: "")
    proxy = _Proxy(conn, lambda _s, _p, _n: sqlite3.OperationalError("database is locked"))
    provider.connection = proxy  # type: ignore[assignment]
    with pytest.raises(ProviderUnavailable):
        _search(provider, "北京天气")
    assert len(proxy.calls) == 1
    conn.close()


# --- non-CJK compatibility retry -------------------------------------------


def test_non_cjk_compat_retry_shares_the_budget() -> None:
    """Syntax error, then a non-query error on the sanitized try: no third statement."""

    conn, provider = _provider(_EN_DOCS, _no_segment)

    def fail(_sql: str, _params: tuple, n: int) -> BaseException | None:
        return sqlite3.OperationalError(_SYNTAX if n == 1 else "database is locked")

    proxy = _Proxy(conn, fail)
    provider.connection = proxy  # type: ignore[assignment]
    with pytest.raises(ProviderUnavailable):
        _search(provider, "north star?")
    assert len(proxy.calls) <= 2, proxy.calls
    conn.close()


def test_non_cjk_compat_retry_after_one_failed_statement_still_recovers() -> None:
    """A non-query error on the first statement leaves one attempt: the retry still runs."""

    conn, provider = _provider(_EN_DOCS, _no_segment)
    proxy = _Proxy(
        conn, lambda _s, _p, n: sqlite3.OperationalError("database is locked") if n == 1 else None
    )
    provider.connection = proxy  # type: ignore[assignment]
    assert sorted(_search(provider, "north star")) == ["apart", "first", "later"]
    assert len(proxy.calls) == 2
    conn.close()


# --- valid queries are unchanged -------------------------------------------


def test_valid_cjk_query_runs_and_then_or_in_two_statements() -> None:
    conn, provider = _provider(_CJK_DOCS, lambda _t: "")
    rows, matches = _traced(conn, provider, "北京上海")
    assert len(matches) == 2
    assert '\'"北京" AND "上海"\'' in matches[0]
    assert '\'"北京" OR "上海"\'' in matches[1]
    assert rows == _native(conn, '"北京" OR "上海"')
    conn.close()


def test_punct_cjk_query_keeps_baseline_results() -> None:
    conn, provider = _provider(_CJK_DOCS, lambda _t: "")
    rows, matches = _traced(conn, provider, "北京...天气")
    assert len(matches) == 2
    assert rows == _native(conn, '"北京" OR "..." OR "天气"')
    assert sorted(rows) == ["m1", "m2", "m3"]
    conn.close()


def test_symbol_cap_scenario_keeps_its_result() -> None:
    conn, provider = _provider(_CJK_DOCS, lambda _t: "")
    prefix = " ".join("#" * count for count in range(2, 20))
    rows, matches = _traced(conn, provider, f"{prefix} 潮汐")
    assert rows == ["dock"]
    assert len(matches) == 1
    conn.close()


@pytest.mark.parametrize("query", ["^ north", "^north + star", "NEAR(north star)", "north star"])
def test_valid_non_cjk_query_runs_once_as_written(query: str) -> None:
    conn, provider = _provider(_EN_DOCS, _no_segment)
    rows, matches = _traced(conn, provider, query)
    assert rows == _native(conn, query)
    assert len(matches) == 1
    assert "'" + query + "'" in matches[0]
    conn.close()


def test_rejected_non_cjk_query_is_sanitized_once() -> None:
    conn, provider = _provider(_EN_DOCS, _no_segment)
    rows, matches = _traced(conn, provider, "north star?")
    assert len(matches) == 2
    assert rows == _native(conn, '"north" "star"')
    conn.close()
