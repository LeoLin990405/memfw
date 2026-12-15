"""Requirement: 与原生 labels=true 一致 (MODIFIED).

Fleet `recall` labels equal native `memory_search {mode: fts, labels: true}`
labels, compared on Fleet-visible questions only; a question Fleet would not
return as a row (here: YAML anchors and aliases) labels only on the native side.
"""

from __future__ import annotations

from typing import Any

from _g5f_support import (
    ALPHA_MARKER,
    ANCHOR_MARKER,
    TOKEN,
    anchor_question,
    configure,
    contradiction_library,
    degraded,
    memory_rows,
    native_rows,
    payload,
    row_labels,
)

NATIVE_ARGS = {"query": TOKEN, "mode": "fts", "labels": True, "limit": 50}


def _fleet_and_native(vault: Any, mcp: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    configure(vault, labels=True)
    with mcp(vault) as session:
        fleet = payload(session.call("recall", {"query": TOKEN, "limit": 20}))
    with mcp(vault, compat=False) as session:
        native = payload(session.call("memory_search", NATIVE_ARGS))
    return fleet, native


def _fleet_row_ids(vault: Any, mcp: Any, query: str) -> set[str]:
    """The memory rows Fleet returns for a query with labels off."""
    configure(vault, labels=False)
    with mcp(vault) as session:
        return set(memory_rows(payload(session.call("recall", {"query": query, "limit": 20}))))


def test_s1_1_both_entries_agree_row_by_row_on_fleet_visible_questions(
    make_vault: Any, mcp: Any
) -> None:
    """Requirement: 与原生 labels=true 一致
    Scenario: 两个入口在 Fleet 可见的问题上逐行一致
    """
    vault = make_vault(contradiction_library())
    # GIVEN: every question of the library is Fleet visible.
    assert "q-alpha" in _fleet_row_ids(vault, mcp, ALPHA_MARKER)

    fleet, native = _fleet_and_native(vault, mcp)

    fleet_rows = memory_rows(fleet)
    native_by_id = native_rows(native)
    assert {"m-row1", "m-row2", "m-row3", "m-other"} <= set(fleet_rows), sorted(fleet_rows)
    for mid, row in fleet_rows.items():
        assert mid in native_by_id, (mid, sorted(native_by_id))
        assert row_labels(row) == row_labels(native_by_id[mid]), (
            mid,
            row_labels(row),
            row_labels(native_by_id[mid]),
        )
    # Not an empty comparison: the conflicting rows do carry labels.
    assert row_labels(fleet_rows["m-row1"]) == ["open_question:q-alpha", "conflicted"]


def test_s1_2_a_question_fleet_cannot_return_labels_only_natively(
    make_vault: Any, mcp: Any
) -> None:
    """Requirement: 与原生 labels=true 一致
    Scenario: Fleet 不可见的问题只在原生出现
    """
    documents = contradiction_library()
    documents["q-anchor"] = anchor_question("q-anchor")
    vault = make_vault(documents)
    # GIVEN: q-anchor is a question Fleet does not return as a row (anchors and
    # aliases), while native search does index it.
    assert "q-anchor" not in _fleet_row_ids(vault, mcp, ANCHOR_MARKER)
    with mcp(vault, compat=False) as session:
        hits = native_rows(
            payload(
                session.call("memory_search", {"query": ANCHOR_MARKER, "mode": "fts", "limit": 50})
            )
        )
    assert "q-anchor" in hits, sorted(hits)

    fleet, native = _fleet_and_native(vault, mcp)

    fleet_rows = memory_rows(fleet)
    native_by_id = native_rows(native)
    native_row1 = row_labels(native_by_id["m-row1"])
    fleet_row1 = row_labels(fleet_rows["m-row1"])
    assert "open_question:q-anchor" in native_row1, native_row1
    assert "open_question:q-anchor" not in fleet_row1, fleet_row1
    for mid, row in fleet_rows.items():
        native_rest = [x for x in row_labels(native_by_id[mid]) if x != "open_question:q-anchor"]
        assert row_labels(row) == native_rest, (mid, row_labels(row), native_rest)
    assert "memory_labels" not in degraded(fleet), degraded(fleet)
