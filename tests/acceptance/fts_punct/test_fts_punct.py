"""Acceptance tests for the FTS punctuation fix (0.6.0, A2.18).

Normative document
------------------
``/Users/leo/conductor-wt/inbox/openspec-draft/changes/fix-fts-phrase-060/specs/recall/spec.md``
-- **only its scenarios** are used here; the implementation is never read.

The spec has two requirements:

*Valid FTS queries pass through unchanged.*  A query that is a valid FTS5
expression and ran without error before the punctuation fix SHALL be executed
exactly as before -- **same match string, same results, same order**.  Only
queries that would raise an FTS5 syntax error may be sanitized.

*At most one extra execution.*  Any query may execute at most two FTS
statements: the original attempt and, only on a syntax error, one sanitized
attempt.

The five scenarios
------------------
1. quoted phrase keeps adjacency -- ``"north star"`` returns only the
   adjacent document;
2. boolean operators kept -- ``moss OR ladder`` / ``moss NOT ladder``;
3. prefix kept -- ``fila*``;
4. broken syntax still sanitized -- a sentence ending in ``?`` comes back
   ``ok``, not ``unavailable``;
5. at most one extra execution.

On top of those, the suite covers the inputs the punctuation fix was supposed
to handle at all: a trailing ``?``, an unbalanced quote, a star, a colon,
parentheses, punctuation only, and the full-width question mark.

How the expectations were derived
----------------------------------
They are the **baseline** behaviour of the ref that predates the punctuation
fix (``da0e834a``): the spec asks for "exactly as before", so the expected
values are the ones the pre-fix ref produces -- not the ones the punctuation
fix happens to produce.  Every expected value below was measured on
``da0e834a`` and is written out literally, so this file does not compute
its expectations with the code under test.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

#: The FTS statements a query executes, extracted from the trace.
_MATCH = re.compile(r"MATCH\s+'((?:[^']|'')*)'", re.IGNORECASE)


def _search(provider: Any, query: str) -> list[tuple[str, float]]:
    """Search and return ``[(ref, score), ...]`` in the provider's order."""
    from memfw.ports import RecallBudget

    candidates = provider.search(
        query,
        limit=10,
        budget=RecallBudget(timeout_seconds=5.0),
        tenant="",
        as_of=None,
    )
    return [(candidate.ref, round(candidate.score, 4)) for candidate in candidates]


def _match_strings(statements: list[str]) -> list[str]:
    """The MATCH expression of every FTS statement in the trace."""
    found: list[str] = []
    for statement in statements:
        match = _MATCH.search(statement)
        if match:
            found.append(match.group(1).replace("''", "'"))
    return found


# --------------------------------------------------------------------------- #
# Scenario 1 -- quoted phrase keeps adjacency
# --------------------------------------------------------------------------- #


def test_scenario_quoted_phrase_keeps_adjacency(fts_provider: Any) -> None:
    """Scenario: quoted phrase keeps adjacency.

    WHEN the index holds ``north star is a phrase`` and ``north one star are
    separated``, and the query is ``"north star"`` THEN only the first document
    is returned, as on the baseline.
    """
    assert _search(fts_provider, '"north star"') == [("doc_adjacent", 1.0)]


def test_scenario_quoted_phrase_keeps_the_same_match_string(
    fts_provider: Any, match_statements: list[str]
) -> None:
    """The spec's requirement: "same match string, same results, same order".

    A quoted phrase must reach FTS5 **as it was written**.  Flattening it
    into implicit AND would keep the results' order but change the expression
    -- and that is exactly how a phrase stops being a phrase.
    """
    match_statements.clear()
    _search(fts_provider, '"north star"')

    assert _match_strings(match_statements) == ['"north star"']


# --------------------------------------------------------------------------- #
# Scenario 2 -- boolean operators kept
# --------------------------------------------------------------------------- #


def test_scenario_boolean_or_is_kept(fts_provider: Any) -> None:
    """Scenario: boolean operators kept -- ``moss OR ladder``."""
    assert _search(fts_provider, "moss OR ladder") == [("doc_ladder", 1.0), ("doc_moss", 0.5)]


def test_scenario_boolean_not_is_kept(fts_provider: Any) -> None:
    """Scenario: boolean operators kept -- ``moss NOT ladder``."""
    assert _search(fts_provider, "moss NOT ladder") == [("doc_moss", 1.0)]


def test_scenario_boolean_operators_keep_the_same_match_string(
    fts_provider: Any, match_statements: list[str]
) -> None:
    """``OR`` / ``NOT`` must not be quoted into ordinary terms.

    Quoting ``OR`` turns the operator into a search term -- the query then
    parses, matches nothing, and looks like "no results" rather than
    "broken".
    """
    for query in ("moss OR ladder", "moss NOT ladder"):
        match_statements.clear()
        _search(fts_provider, query)
        assert _match_strings(match_statements) == [query], query


# --------------------------------------------------------------------------- #
# Scenario 3 -- prefix kept
# --------------------------------------------------------------------------- #


def test_scenario_prefix_is_kept(fts_provider: Any) -> None:
    """Scenario: prefix kept -- ``fila*``."""
    assert _search(fts_provider, "fila*") == [("doc_filament", 1.0)]


def test_scenario_prefix_keeps_the_same_match_string(
    fts_provider: Any, match_statements: list[str]
) -> None:
    """``fila*`` must reach FTS5 with its star intact."""
    match_statements.clear()
    _search(fts_provider, "fila*")

    assert _match_strings(match_statements) == ["fila*"]


# --------------------------------------------------------------------------- #
# Scenario 4 -- broken syntax still sanitized
# --------------------------------------------------------------------------- #


#: The inputs that make FTS5 raise a syntax error.  The spec: "only queries
#: that would raise an FTS5 syntax error SHALL be sanitized".
SYNTAX_ERROR_QUERIES = (
    ("trailing_question_mark", "How many filaments does the river sketch use?"),
    ("unbalanced_quote", 'quote"inside'),
    ("star_only", "*"),
    ("colon", "a:b"),
)


@pytest.mark.parametrize(("label", "query"), SYNTAX_ERROR_QUERIES)
def test_scenario_broken_syntax_is_sanitized(
    fts_provider: Any, label: str, query: str
) -> None:
    """Scenario: broken syntax still sanitized.

    WHEN the query is a sentence ending in ``?`` THEN the provider status is
    ``ok``, not ``unavailable``.
    """
    availability = fts_provider.available()
    assert availability.available is True, (label, availability)
    assert availability.reason == "", (label, availability)

    # The search must come back normally: a ProviderUnavailable here would
    # mean the provider reported itself unavailable.
    results = _search(fts_provider, query)
    assert isinstance(results, list), (label, results)


def test_scenario_broken_syntax_leaves_the_provider_available(fts_provider: Any) -> None:
    """The provider must not be left unusable by a sanitized query."""
    for _label, query in SYNTAX_ERROR_QUERIES:
        _search(fts_provider, query)
    availability = fts_provider.available()
    assert availability.available is True, availability
    assert availability.reason == "", availability


# --------------------------------------------------------------------------- #
# Scenario 5 -- at most one extra execution
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "query",
    [
        '"north star"',
        "moss OR ladder",
        "moss NOT ladder",
        "fila*",
        "How many filaments does the river sketch use?",
        "*",
        "a:b",
        "(x)",
    ],
)
def test_scenario_at_most_one_extra_execution(
    fts_provider: Any, match_statements: list[str], query: str
) -> None:
    """Scenario: at most one extra execution.

    WHEN any query is searched THEN at most two FTS statements are executed
    for it (one original attempt and, only on syntax error, one sanitized
    attempt).
    """
    match_statements.clear()
    try:
        _search(fts_provider, query)
    except Exception:
        pass  # the statement count is what matters here

    assert len(_match_strings(match_statements)) <= 2, (
        query,
        _match_strings(match_statements),
    )


# --------------------------------------------------------------------------- #
# The punctuation inputs the fix was supposed to handle at all
# --------------------------------------------------------------------------- #

#: Every input the punctuation fix was supposed to cope with.
PUNCTUATION_INPUTS = (
    ("trailing_question_mark", "How many filaments does the river sketch use?"),
    ("unbalanced_quote", 'quote"inside'),
    ("star", "fila*"),
    ("colon", "a:b"),
    ("parentheses", "(x)"),
    ("punctuation_only", "*"),
    ("fullwidth_question_mark", "？全角问号？"),
)


@pytest.mark.parametrize(("label", "query"), PUNCTUATION_INPUTS)
def test_punctuation_inputs_never_make_the_provider_unavailable(
    fts_provider: Any, label: str, query: str
) -> None:
    """None of the punctuation inputs may take the provider down.

    The baseline raises ``ProviderUnavailable`` for four of the seven; the
    fix has to turn those into ordinary (possibly empty) results.
    """
    availability = fts_provider.available()
    assert availability.available is True, (label, availability)

    results = _search(fts_provider, query)
    assert isinstance(results, list), (label, results)


@pytest.mark.parametrize(
    ("label", "query"),
    [row for row in PUNCTUATION_INPUTS if row[0] in ("parentheses", "fullwidth_question_mark")],
)
def test_valid_fts_expressions_keep_the_baseline_behaviour(
    fts_provider: Any, label: str, query: str
) -> None:
    """A query that FTS5 accepts must behave exactly as before the fix.

    ``(x)`` and the full-width question mark are **valid** FTS5 expressions:
    the baseline executes them and returns no rows.  The spec forbids
    sanitizing them, so their behaviour -- including the empty result -- has
    to stay.
    """
    assert _search(fts_provider, query) == []
