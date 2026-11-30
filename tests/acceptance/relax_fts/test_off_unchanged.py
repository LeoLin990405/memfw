# ruff: noqa: E501  (fixture data and spec quotes are kept on one line)
"""Acceptance tests -- Requirement: Off keeps current behaviour.

Spec (``specs/recall/spec.md``, quoted):

    With ``recall.fts.term_fallback = off``, the FTS provider SHALL return
    exactly the same candidate list, in the same order and with the same
    scores, as before this change. This applies to every query.

Scenario: *byte-identical results when off* -- "the same synthetic index and
the same 105 public dev questions are searched before and after this change,
with the setting ``off``; every candidate list is identical, element by
element."

"Before" is ``_relaxfts_fixture_golden.OFF_GOLDEN``: recorded by the
acceptance author on the baseline ``release/0.6.0-r2`` @ ``07b0a323`` with
the provider built exactly as a pre-change caller builds it.  The index is the
public bank's 240 vault documents; the queries are the 105 dev questions
(raw, quoted-token form and the names in each question) plus every FTS5
syntax form (``_relaxfts_queries.SYNTAX_QUERIES``) -- 317 queries.

"With the setting ``off``" is reached three ways, each its own test:
default (nothing set), ``off`` in the environment, ``off`` as an explicit
argument.  The first two must pass on the baseline too; the third needs the
new argument (E1 of ``_relaxfts_surface``) and is expected to fail there.

The MATCH expressions the provider sends to SQLite are compared as well
(supplementary): "same results" for every query is easiest to break by
rewriting the expression, and printing it makes a failure readable.
"""

from __future__ import annotations

import sqlite3
from typing import Any

import _relaxfts_surface as surface
import pytest
from _relaxfts_env import SETTING_ENV
from _relaxfts_fixture_bank import DEV_QUESTIONS, VAULT_DOCUMENTS
from _relaxfts_fixture_golden import OFF_GOLDEN
from _relaxfts_queries import off_queries


def _run(term_fallback: str | None) -> dict[str, dict[str, Any]]:
    """Search every "off" query on a fresh index; same shape as the golden."""
    out: dict[str, dict[str, Any]] = {}
    for label, query in off_queries():
        connection = sqlite3.connect(":memory:")
        try:
            provider = surface.make_provider(connection, VAULT_DOCUMENTS, term_fallback=term_fallback)
            statements: list[str] = []
            connection.set_trace_callback(statements.append)
            try:
                results = surface.search(provider, query)
                status = "ok"
            except Exception as exc:  # recorded, compared with the golden
                results, status = [], type(exc).__name__
            out[label] = {
                "status": status,
                "results": results,
                "match": surface.match_strings(statements),
            }
        finally:
            connection.close()
    return out


def _diff(actual: dict[str, dict[str, Any]], key: str) -> list[str]:
    lines = []
    for label, query in off_queries():
        want = OFF_GOLDEN[label][key] if key != "results" else [tuple(r) for r in OFF_GOLDEN[label][key]]
        got = actual[label][key] if key != "results" else [tuple(r) for r in actual[label][key]]
        if got != want or (key == "results" and actual[label]["status"] != OFF_GOLDEN[label]["status"]):
            lines.append(f"{label} 查询={query!r}\n  基线={want!r}\n  实际={got!r} status={actual[label]['status']}")
    return lines


def test_golden_covers_the_105_dev_questions() -> None:
    """Requirement: Off keeps current behaviour
    Scenario: byte-identical results when off

    Guard on the fixture itself: 105 dev questions, 21 per category, every
    query has a golden entry, and a fair share of the golden lists is
    non-empty (otherwise "identical" would be a comparison of empty lists).
    """
    assert len(DEV_QUESTIONS) == 105
    per_category: dict[str, int] = {}
    for _qid, category, _text in DEV_QUESTIONS:
        per_category[category] = per_category.get(category, 0) + 1
    assert per_category == {c: 21 for c in ("alias", "ordinary", "stale", "conflict", "superseded")}
    labels = [label for label, _ in off_queries()]
    assert sorted(labels) == sorted(OFF_GOLDEN), "golden 与查询集不一致"
    assert sum(1 for v in OFF_GOLDEN.values() if v["results"]) >= 90


def test_byte_identical_when_off_by_default() -> None:
    """Requirement: Off keeps current behaviour
    Scenario: byte-identical results when off

    Setting ``off`` by default (no argument, no environment variable): every
    candidate list -- refs, order and scores -- equals the baseline record.
    Expected to pass on the baseline.
    """
    diff = _diff(_run(None), "results")
    assert not diff, f"{len(diff)} 条查询的候选列表与基线不同：\n" + "\n".join(diff[:20])


def test_byte_identical_when_off_in_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requirement: Off keeps current behaviour
    Scenario: byte-identical results when off

    Setting ``off`` through ``MEMFW_RECALL_FTS_TERM_FALLBACK=off``.  The
    baseline ignores the variable, so this is expected to pass there too.
    """
    monkeypatch.setenv(SETTING_ENV, "off")
    diff = _diff(_run(None), "results")
    assert not diff, f"{len(diff)} 条查询的候选列表与基线不同：\n" + "\n".join(diff[:20])


def test_byte_identical_when_off_explicit() -> None:
    """Requirement: Off keeps current behaviour
    Scenario: byte-identical results when off

    Setting ``off`` as an explicit argument (E1).  Needs the new argument, so
    it is expected to fail on the baseline.
    """
    diff = _diff(_run("off"), "results")
    assert not diff, f"{len(diff)} 条查询的候选列表与基线不同：\n" + "\n".join(diff[:20])


def test_match_expressions_unchanged_when_off() -> None:
    """Requirement: Off keeps current behaviour (supplementary)

    With the default ``off``, the MATCH expressions sent to SQLite -- and their
    number per query -- equal the baseline's: ``off`` adds no second query.
    """
    diff = _diff(_run(None), "match")
    assert not diff, f"{len(diff)} 条查询交给 MATCH 的表达式与基线不同：\n" + "\n".join(diff[:20])
