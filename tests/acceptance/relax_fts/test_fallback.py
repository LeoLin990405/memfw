# ruff: noqa: E501  (fixture data and spec quotes are kept on one line)
"""Acceptance tests -- Requirement: Non-CJK all-terms-then-any fallback.

Spec (``specs/recall/spec.md``, quoted):

    With ``recall.fts.term_fallback = or``, a query without CJK characters that
    has two or more searchable terms SHALL first be searched requiring all
    terms. Only when that returns no rows SHALL it be searched again requiring
    any one term. Results SHALL be ordered by the FTS rank, as today.

Scenarios: *all-terms hit is unchanged*, *falls back to any-term*, *single term
does not double-query*, *CJK path untouched*.

The setting is passed as the explicit argument ``term_fallback=`` (assumption
E1 of ``_relaxfts_surface``).  The number of FTS queries is read from SQLite's
own trace callback (statements containing ``MATCH``), the same public
mechanism the 0.6.0 punctuation suite uses.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

import _relaxfts_surface as surface
import pytest
from _relaxfts_fixture_bank import DEV_QUESTIONS, VAULT_DOCUMENTS
from _relaxfts_fixture_golden import CJK_GOLDEN, OFF_GOLDEN
from _relaxfts_queries import CJK_DOCUMENTS, CJK_QUERIES

#: The spec's fallback scenario, made concrete: the only ``filaments`` document
#: contains none of ``How``, ``does``, ``the``.  Made-up text.
PROBE_QUERY = "How many filaments does the river sketch use?"
PROBE_DOCUMENTS = (
    ("doc_strands", "Cinder Spiral uses 3 filaments."),
    ("doc_frame", "How the harbor does look at dusk"),
    ("doc_other", "A lantern hangs over a quiet pier."),
)


_BODIES = dict(VAULT_DOCUMENTS)


class _Run:
    def __init__(self, documents: Any, term_fallback: str | None) -> None:
        self.connection = sqlite3.connect(":memory:")
        self.provider = surface.make_provider(self.connection, documents, term_fallback=term_fallback)
        self.statements: list[str] = []
        self.connection.set_trace_callback(self.statements.append)

    def search(self, query: str) -> list[tuple[str, float]]:
        self.statements.clear()
        return surface.search(self.provider, query)

    def status(self, query: str) -> tuple[str, list[str]]:
        self.statements.clear()
        return surface.search_status(self.provider, query)

    @property
    def matches(self) -> list[str]:
        return surface.match_strings(self.statements)

    def close(self) -> None:
        self.connection.close()


@pytest.fixture
def run_or():
    runs: list[_Run] = []

    def make(documents: Any = VAULT_DOCUMENTS) -> _Run:
        run = _Run(documents, "or")
        runs.append(run)
        return run

    yield make
    for run in runs:
        run.close()


def _independent_or_rank(documents: Any, terms: list[str], limit: int = 10) -> list[str]:
    """Order of an any-term FTS5 query by ``rank`` on a table the test owns.

    Plain ``unicode61`` FTS5, rows inserted in the same order as the provider
    got them.  This is the "FTS rank, as today" the spec refers to, computed
    without the code under test.
    """
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE VIRTUAL TABLE t USING fts5(memory_id UNINDEXED, body)")
        connection.executemany("INSERT INTO t(memory_id, body) VALUES (?, ?)", list(documents))
        expr = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
        rows = connection.execute(
            "SELECT memory_id FROM t WHERE t MATCH ? ORDER BY rank LIMIT ?", (expr, limit)
        ).fetchall()
        return [row[0] for row in rows]
    finally:
        connection.close()


# --------------------------------------------------------------------------- #
# Scenario: all-terms hit is unchanged
# --------------------------------------------------------------------------- #
def test_all_terms_hit_is_unchanged(run_or) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback
    Scenario: all-terms hit is unchanged

    WHEN the setting is ``or`` and the query ``Moss Ladder filaments`` has a
    document containing all three terms
    THEN the result equals the result with the setting ``off`` (the baseline
    record of the same query on the same index).
    """
    want = [tuple(r) for r in OFF_GOLDEN["syntax-00"]["results"]]
    assert want, "夹具前提不成立：基线上 Moss Ladder filaments 应当全部命中至少一篇"
    run = run_or()
    got = run.search("Moss Ladder filaments")
    assert got == want, f"or 下结果与 off 不同；MATCH={run.matches!r}"


def test_all_terms_hit_runs_one_query(run_or) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback (supplementary: "Only
    when that returns no rows SHALL it be searched again" -- an all-terms hit
    executes exactly one FTS query, the same expression as with ``off``).
    """
    run = run_or()
    run.search("Moss Ladder filaments")
    assert len(run.matches) == 1, f"执行了 {len(run.matches)} 次 MATCH：{run.matches!r}"
    assert run.matches == OFF_GOLDEN["syntax-00"]["match"]


def test_all_terms_hits_equal_off_for_every_matching_query(run_or) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback (supplementary: every
    "off" query of the golden set that already had rows gives the same result
    with ``or``).
    """
    from _relaxfts_queries import off_queries

    run = run_or()
    diffs = []
    for label, query in off_queries():
        golden = OFF_GOLDEN[label]
        if not golden["results"] or re.search(r"[㐀-鿿]", query):
            continue
        got = run.search(query)
        want = [tuple(r) for r in golden["results"]]
        if got != want:
            diffs.append(f"{label} {query!r}: off={want!r} or={got!r} MATCH={run.matches!r}")
    assert not diffs, "\n".join(diffs[:20])


# --------------------------------------------------------------------------- #
# Scenario: falls back to any-term
# --------------------------------------------------------------------------- #
def test_falls_back_to_any_term(run_or) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback
    Scenario: falls back to any-term

    WHEN the setting is ``or``, the query is ``How many filaments does the
    river sketch use?``, and the only document containing ``filaments`` does
    not contain ``How``, ``does`` or ``the``
    THEN that document is returned, and the provider status is ``ok`` (not
    ``unavailable``).
    """
    run = run_or(PROBE_DOCUMENTS)
    status, refs = run.status(PROBE_QUERY)
    assert status == "ok", f"状态={status}；MATCH={run.matches!r}"
    assert "doc_strands" in refs, f"没有退到任意命中：结果={refs!r}；MATCH={run.matches!r}"


def _off_matches(documents: Any, query: str) -> list[str]:
    """The MATCH expressions the same query runs with the default ``off``.

    The 0.6.0 punctuation fix may already add one sanitized retry (a query
    ending in ``?`` is a syntax error first).  That retry is today's
    behaviour, so query counts are compared with ``off``, not with 1.
    """
    run = _Run(documents, None)
    try:
        run.search(query)
        return list(run.matches)
    finally:
        run.close()


def test_falls_back_runs_exactly_one_extra_query(run_or) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback (supplementary: the
    fallback is one extra query on top of what ``off`` runs, not more).
    """
    run = run_or(PROBE_DOCUMENTS)
    run.search(PROBE_QUERY)
    off = _off_matches(PROBE_DOCUMENTS, PROBE_QUERY)
    assert len(run.matches) == len(off) + 1, f"or MATCH={run.matches!r}；off MATCH={off!r}"
    assert run.matches[: len(off)] == off, "退一步之前的那次查询应当与 off 完全相同"


def test_fallback_ordered_by_fts_rank(run_or) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback (supplementary:
    "Results SHALL be ordered by the FTS rank, as today").

    The fallback order equals an any-term query ordered by ``rank`` on an
    FTS5 table the test builds itself.  Terms = the question's word tokens
    (the spec does not define "searchable term"; listed as a spec gap).
    """
    run = run_or(PROBE_DOCUMENTS)
    refs = [ref for ref, _ in run.search(PROBE_QUERY)]
    terms = re.findall(r"\w+", PROBE_QUERY)
    assert refs == _independent_or_rank(PROBE_DOCUMENTS, terms), f"MATCH={run.matches!r}"


def test_off_does_not_fall_back() -> None:
    """Requirement: Non-CJK all-terms-then-any fallback (supplementary
    contrast: with ``off`` the same probe returns nothing).
    """
    run = _Run(PROBE_DOCUMENTS, None)
    try:
        assert run.search(PROBE_QUERY) == []
    finally:
        run.close()


def test_dev_questions_fall_back_and_stay_ok(run_or) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback (supplementary, on the
    public bank: every one of the 105 dev questions is ``ok`` with ``or``;
    the questions that found nothing with ``off`` now find rows, and every
    returned document contains at least one of the question's words).

    The exact order is checked only on the small probe index
    (``test_fallback_ordered_by_fts_rank``): on the bank, many documents tie on
    ``rank`` near position 10, and the spec says nothing about ties.
    """
    run = run_or()
    problems = []
    fell_back = 0
    for qid, _category, text in DEV_QUESTIONS:
        status, refs = run.status(text)
        if status != "ok":
            problems.append(f"{qid} {text!r}: status={status} MATCH={run.matches!r}")
            continue
        if OFF_GOLDEN[f"{qid}:raw"]["results"]:
            continue
        if refs:
            fell_back += 1
        words = {w.lower() for w in re.findall(r"\w+", text)}
        for ref in refs:
            body_words = {w.lower() for w in re.findall(r"\w+", _BODIES[ref])}
            if not words & body_words:
                problems.append(f"{qid} {text!r}: {ref} 不含问句里任何一个词；MATCH={run.matches!r}")
    assert not problems, f"{len(problems)} 题不符：\n" + "\n".join(problems[:15])
    assert fell_back >= 100, f"只有 {fell_back} 题退到了任意命中"


# --------------------------------------------------------------------------- #
# Scenario: single term does not double-query
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("query", ["zeppelin", "  zeppelin  "])
def test_single_term_does_not_double_query(run_or, query: str) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback
    Scenario: single term does not double-query

    WHEN the setting is ``or`` and the query has exactly one searchable term
    that matches nothing
    THEN the result is empty and only one FTS query is executed.
    """
    run = run_or()
    assert run.search(query) == []
    assert len(run.matches) == 1, f"执行了 {len(run.matches)} 次 MATCH：{run.matches!r}"


@pytest.mark.parametrize("query", ["zeppelin?", "zeppelin!", "(zeppelin"])
def test_single_term_with_punctuation_adds_no_query(run_or, query: str) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback
    Scenario: single term does not double-query

    Punctuated single term: the 0.6.0 punctuation fix may already retry once
    with ``off``; ``or`` must not add a query on top of that.  (Whether the
    scenario's "only one FTS query" counts that retry is a spec gap.)
    """
    run = run_or()
    assert run.search(query) == []
    off = _off_matches(VAULT_DOCUMENTS, query)
    assert run.matches == off, f"or MATCH={run.matches!r}；off MATCH={off!r}"


def test_single_term_hit_runs_one_query(run_or) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback (supplementary: a
    single term that matches is one query and equals ``off``).
    """
    run = run_or()
    got = run.search("filaments")
    assert got == [tuple(r) for r in OFF_GOLDEN["syntax-01"]["results"]]
    assert len(run.matches) == 1, f"MATCH={run.matches!r}"


def test_two_terms_without_any_hit_run_two_queries(run_or) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback (supplementary: two
    terms, nothing matches -- empty, at most one extra query).
    """
    run = run_or()
    assert run.search("zeppelin quasar") == []
    assert len(run.matches) == 2, f"MATCH={run.matches!r}"


# --------------------------------------------------------------------------- #
# Scenario: CJK path untouched
# --------------------------------------------------------------------------- #
def _cjk_results(term_fallback: str | None) -> dict[str, Any]:
    run = _Run(CJK_DOCUMENTS, term_fallback)
    try:
        out = {}
        for query in CJK_QUERIES:
            out[query] = {"results": run.search(query), "match": list(run.matches)}
        return out
    finally:
        run.close()


def _cjk_diff(actual: dict[str, Any]) -> list[str]:
    diffs = []
    for query in CJK_QUERIES:
        want = CJK_GOLDEN[query]
        got = actual[query]
        if [tuple(r) for r in got["results"]] != [tuple(r) for r in want["results"]] or (
            got["match"] != want["match"]
        ):
            diffs.append(f"{query!r}: 基线={want!r} 实际={got!r}")
    return diffs


def test_cjk_golden_is_meaningful() -> None:
    """Requirement: Non-CJK all-terms-then-any fallback
    Scenario: CJK path untouched

    Guard on the fixture: the baseline record contains both an all-terms hit
    and a query answered by the second (any-term) CJK query, so "unchanged"
    covers both halves of the existing CJK behaviour.
    """
    two_step = [q for q, v in CJK_GOLDEN.items() if len(v["match"]) == 2 and v["results"]]
    one_step = [q for q, v in CJK_GOLDEN.items() if len(v["match"]) == 1 and v["results"]]
    assert two_step and one_step, CJK_GOLDEN


@pytest.mark.parametrize("term_fallback", [None, "off", "or"], ids=["default", "off", "or"])
def test_cjk_path_untouched(term_fallback: str | None) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback
    Scenario: CJK path untouched

    WHEN the setting is ``or`` or ``off`` and the query contains CJK characters
    THEN the existing CJK behaviour (quoted AND, then quoted OR when the simple
    extension is unavailable) is used unchanged -- results and MATCH
    expressions equal the baseline record.  ``default`` passes on the
    baseline; ``off`` and ``or`` need the new argument.
    """
    diffs = _cjk_diff(_cjk_results(term_fallback))
    assert not diffs, "\n".join(diffs)


# --------------------------------------------------------------------------- #
# Round 2 (spec amended by Leo 2026-11-25, A219-5/6)
# --------------------------------------------------------------------------- #
def test_single_term_with_question_mark_runs_two_statements(run_or) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback
    Scenario: single term does not double-query

    The amended scenario's own example: "for ``zeppelin?`` that is two".
    """
    run = run_or()
    assert run.search("zeppelin?") == []
    assert len(run.matches) == 2, f"MATCH={run.matches!r}"
    assert len(_off_matches(VAULT_DOCUMENTS, "zeppelin?")) == 2


def _zero_row_multi_term_queries() -> list[str]:
    """Golden "off" queries without CJK that returned no rows and have 2+ terms."""
    from _relaxfts_queries import off_queries

    out = []
    for label, query in off_queries():
        golden = OFF_GOLDEN[label]
        if golden["results"] or golden["status"] != "ok" or re.search(r"[㐀-鿿]", query):
            continue
        terms = {t.casefold() for t in re.findall(r"\w+", query)}
        if len(terms) >= 2:
            out.append(query)
    return out


def test_fallback_adds_at_most_one_statement(run_or) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback
    Scenario: fallback adds at most one statement

    WHEN the setting is ``or`` and a query with two or more searchable terms
    returns no rows in the first step
    THEN at most one more FTS statement is executed than with the setting
    ``off``, and at most three in total -- checked on every such query of the
    golden set (the 105 dev questions in raw and quoted form plus the syntax
    forms), with the ``off`` count taken from the baseline record.
    """
    queries = _zero_row_multi_term_queries()
    assert len(queries) >= 150, f"夹具前提不成立：只有 {len(queries)} 条 0 行多词查询"
    from _relaxfts_queries import off_queries

    off_count = {q: len(OFF_GOLDEN[label]["match"]) for label, q in off_queries()}
    run = run_or()
    bad = []
    for query in queries:
        run.search(query)
        n = len(run.matches)
        if n > off_count[query] + 1 or n > 3:
            bad.append(f"{query!r}: or={n} off={off_count[query]} MATCH={run.matches!r}")
    assert not bad, f"{len(bad)} 条超出上限：\n" + "\n".join(bad[:15])


def test_fallback_first_step_equals_off(run_or) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback
    Scenario: fallback adds at most one statement

    The statements ``or`` executes before the extra one are exactly the ones
    ``off`` executes (the first step is unchanged; A219-5: "a valid explicit
    FTS expression is still executed unchanged in the first step").
    """
    from _relaxfts_queries import off_queries

    by_query = {q: OFF_GOLDEN[label]["match"] for label, q in off_queries()}
    run = run_or()
    bad = []
    for query in _zero_row_multi_term_queries():
        run.search(query)
        want = by_query[query]
        if run.matches[: len(want)] != want:
            bad.append(f"{query!r}: off={want!r} or={run.matches!r}")
    assert not bad, f"{len(bad)} 条第一步与 off 不同：\n" + "\n".join(bad[:15])


def test_explicit_boolean_falls_back_to_literal_or(run_or) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback (supplementary, A219-5
    "Explicit FTS syntax"): ``moss NOT ladder`` with zero rows in the first step
    falls back to its literal terms joined with OR, so the operator is lost
    and ``NOT`` is searched as a term.

    Index: one document with both ``moss`` and ``ladder`` (so ``moss NOT
    ladder`` has no row) and one with only ``ladder``.
    """
    docs = (("doc_both", "moss on the ladder"), ("doc_ladder", "a ladder leans"))
    run = run_or(docs)
    refs = [ref for ref, _ in run.search("moss NOT ladder")]
    assert run.matches[0] == "moss NOT ladder", f"第一步没有原样执行：{run.matches!r}"
    assert len(run.matches) == 2, f"MATCH={run.matches!r}"
    last = run.matches[-1]
    for term in ("moss", "NOT", "ladder"):
        assert f'"{term}"' in last, f"第二步不是字面词 OR：{last!r}"
    assert " OR " in last and " NOT " not in last.replace('"NOT"', ""), f"第二步保留了运算符：{last!r}"
    assert set(refs) == {"doc_both", "doc_ladder"}, f"refs={refs!r}"


def test_possessive_gives_two_terms(run_or) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback (supplementary, A219-5
    "Searchable term"): ``river's`` gives ``river`` and ``s`` -- two terms, so
    a zero-row first step falls back.
    """
    docs = (("doc_river", "a river bend at dusk"),)
    run = run_or(docs)
    refs = [ref for ref, _ in run.search("river's zeppelin")]
    assert "doc_river" in refs, f"MATCH={run.matches!r}"


def test_casefold_duplicates_count_once(run_or) -> None:
    """Requirement: Non-CJK all-terms-then-any fallback (supplementary, A219-5:
    terms are deduplicated by casefold, so ``Zeppelin zeppelin ZEPPELIN`` is
    one searchable term and gets no second step).
    """
    run = run_or()
    query = "Zeppelin zeppelin ZEPPELIN"
    assert run.search(query) == []
    assert len(run.matches) == len(_off_matches(VAULT_DOCUMENTS, query)), f"MATCH={run.matches!r}"
