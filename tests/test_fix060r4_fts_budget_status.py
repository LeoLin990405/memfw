"""fix060r4: a spent budget never turns a failed query into an ok empty result.

When the non-CJK compatibility retry needs a sanitized attempt but the query's
two statements are used up, no statement has succeeded: the provider stays
``unavailable`` (``ProviderUnavailable``), as before the shared budget. In the
CJK fallback, a spent budget only stops OR after a successful AND, and the
result so far (ok) is returned.

Failures are injected with a controlled connection proxy; synthetic data only.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

import pytest

import memfw.recall.simple_fts as simple_fts
from memfw.ports.types import ProviderUnavailable, RecallBudget
from memfw.recall.simple_fts import SimpleFtsProvider

_EN_DOCS = {"first": "north star over the harbor", "other": "quiet meadow lantern"}
_CJK_DOCS = {"m1": "北京 天气", "m2": "北京 地铁", "m3": "上海 天气"}
_SYNTAX = 'fts5: syntax error near "?"'


def _refuse(_connection: sqlite3.Connection) -> None:
    raise RuntimeError("no simple")


def _no_segment(_text: str) -> str:
    raise RuntimeError("segmenter down")


class _Proxy:
    def __init__(
        self,
        conn: sqlite3.Connection,
        fail: Callable[[int], BaseException | None],
    ) -> None:
        self._conn = conn
        self._fail = fail
        self.matches: list[str] = []

    def execute(self, sql: str, params: tuple = ()):
        if "MATCH" in sql.upper():
            self.matches.append(str(params[0]))
            exc = self._fail(len(self.matches))
            if exc is not None:
                raise exc
        return self._conn.execute(sql, params)


def _provider(docs: dict[str, str], segment) -> tuple[sqlite3.Connection, SimpleFtsProvider]:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(conn, loader=_refuse, segment=segment)
    for doc_id, body in docs.items():
        provider.index(doc_id, body)
    return conn, provider


def _search(provider: SimpleFtsProvider, query: str) -> list[str]:
    rows = provider.search(query, limit=10, budget=RecallBudget(), tenant="", as_of=None)
    return [row.ref for row in rows]


@pytest.mark.parametrize(
    "second",
    [
        sqlite3.OperationalError(_SYNTAX),
        UnicodeEncodeError("utf-8", "x", 0, 1, "surrogates not allowed"),
    ],
    ids=["syntax", "unbindable"],
)
def test_compat_retry_without_budget_for_sanitizing_stays_unavailable(
    second: BaseException,
) -> None:
    """Statement 1: non-query error. Statement 2 (compat retry) rejected: no third one."""

    conn, provider = _provider(_EN_DOCS, _no_segment)
    faults = {1: sqlite3.OperationalError("database is locked"), 2: second}
    proxy = _Proxy(conn, faults.get)
    provider.connection = proxy  # type: ignore[assignment]
    with pytest.raises(ProviderUnavailable):
        _search(provider, "north star?")
    assert proxy.matches == ["north star?", "north star?"]
    conn.close()


def test_compat_first_attempt_sanitized_then_non_query_error_stays_unavailable() -> None:
    conn, provider = _provider(_EN_DOCS, _no_segment)
    faults = {1: sqlite3.OperationalError(_SYNTAX), 2: sqlite3.OperationalError("disk I/O error")}
    proxy = _Proxy(conn, faults.get)
    provider.connection = proxy  # type: ignore[assignment]
    with pytest.raises(ProviderUnavailable):
        _search(provider, "north star?")
    assert proxy.matches == ["north star?", '"north" "star"']
    conn.close()


def test_compat_retry_that_succeeds_returns_rows() -> None:
    conn, provider = _provider(_EN_DOCS, _no_segment)
    proxy = _Proxy(conn, {1: sqlite3.OperationalError("database is locked")}.get)
    provider.connection = proxy  # type: ignore[assignment]
    assert _search(provider, "north star") == ["first"]
    assert proxy.matches == ["north star", "north star"]
    conn.close()


def test_cjk_or_rejected_after_empty_and_returns_ok_empty() -> None:
    """AND ran (empty); OR rejected and no statement left: the result so far, status ok."""

    conn, provider = _provider(_CJK_DOCS, lambda _t: "")
    proxy = _Proxy(conn, {2: sqlite3.OperationalError(_SYNTAX)}.get)
    provider.connection = proxy  # type: ignore[assignment]
    assert _search(provider, "北京上海") == []
    assert proxy.matches == ['"北京" AND "上海"', '"北京" OR "上海"']
    conn.close()


def test_cjk_and_rejected_with_empty_guarded_list_sends_only_the_and(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, provider = _provider(_CJK_DOCS, lambda _t: "")
    monkeypatch.setattr(simple_fts, "_guarded_terms", lambda _q: [])
    proxy = _Proxy(conn, {1: sqlite3.OperationalError(_SYNTAX)}.get)
    provider.connection = proxy  # type: ignore[assignment]
    assert _search(provider, "北京天气") == []
    assert proxy.matches == ['"北京" AND "天气"']
    conn.close()


def test_cjk_and_rejected_guarded_retry_is_the_second_and_last_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, provider = _provider(_CJK_DOCS, lambda _t: "")
    monkeypatch.setattr(simple_fts, "_guarded_terms", lambda _q: ["上海", "地铁"])
    proxy = _Proxy(conn, {1: sqlite3.OperationalError(_SYNTAX)}.get)
    provider.connection = proxy  # type: ignore[assignment]
    assert _search(provider, "北京天气") == []
    assert proxy.matches == ['"北京" AND "天气"', '"上海" AND "地铁"']
    conn.close()
