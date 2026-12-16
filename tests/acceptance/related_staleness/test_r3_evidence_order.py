"""Requirement: evidence 确定性排序 (2 scenarios)."""

from __future__ import annotations

import pytest
from _support import (
    ENTRIES,
    CliRun,
    assert_unavailable,
    mcp_session,
    parse_related,
    related_cli,
    related_rows_any,
)

INJECTED = ["zeta", "alpha", "mid"]


def _dedupe(items: list[str]) -> list[str]:
    seen: list[str] = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen


@pytest.mark.parametrize("entry", ENTRIES)
def test_r3_s1_out_of_order_evidence_is_sorted(scenes, entry: str) -> None:
    """Requirement: evidence 确定性排序
    Scenario: 乱序写入的 evidence

    派生库例外: the edges m-pub->m-sh and m-sh->m-pub each get three more rows,
    appended in the order zeta, alpha, mid (column dependency: related_edges
    src_id, dst_id, method, evidence).  Besides the scenario's outgoing order,
    the requirement's incoming order and the order of ``methods`` are checked.
    """

    scene = scenes.disordered()
    vault = scene.reset()
    # Positive control: the injected rows are visible to the plain reader.
    control = related_cli("m-pub", vault=vault, clearance=None)
    plain = {row["id"]: row for row in parse_related(control)["related"]}
    assert set(INJECTED) <= set(plain["m-sh"]["methods"]), f"FIXTURE: {plain['m-sh']}"

    vault = scene.reset()
    outputs: list[str] = []
    rows_seen = []
    if entry == "cli":
        for _ in range(5):
            run = related_cli("m-pub", vault=vault)
            outputs.append(run.stdout)
            rows_seen.append(related_rows_any(run))
    else:
        with mcp_session(vault, fleet=(entry == "fleet")) as session:
            for _ in range(5):
                reply = session.related("m-pub")
                outputs.append(reply.normalized)
                rows_seen.append(related_rows_any(reply))
    assert len(set(outputs)) == 1, f"[{entry}] the 5 outputs differ:\n" + "\n".join(outputs)

    for rows in rows_seen:
        shared = [row for row in rows if row["id"] == "m-sh"]
        assert len(shared) == 1, rows
        evidence = shared[0]["evidence"]
        directions = [item["direction"] for item in evidence]
        outgoing = [item["method"] for item in evidence if item["direction"] == "outgoing"]
        incoming = [item["method"] for item in evidence if item["direction"] == "incoming"]
        assert directions == sorted(directions, key=lambda d: d != "outgoing"), (
            f"[{entry}] outgoing must come before incoming: {evidence}"
        )
        assert [m for m in outgoing if m in INJECTED] == ["alpha", "mid", "zeta"], (
            f"[{entry}] outgoing order of the injected methods: {outgoing}"
        )
        assert outgoing == sorted(outgoing), f"[{entry}] outgoing not ascending: {outgoing}"
        assert incoming == sorted(incoming), f"[{entry}] incoming not ascending: {incoming}"
        assert shared[0]["methods"] == _dedupe(outgoing + incoming), (
            f"[{entry}] methods must follow the evidence order: {shared[0]['methods']}"
        )


@pytest.mark.parametrize("entry", ENTRIES)
def test_r3_s2_evidence_not_an_object_fails_closed(scenes, entry: str) -> None:
    """Requirement: evidence 确定性排序
    Scenario: evidence 不是 JSON 对象

    派生库例外: the evidence of the edge m-pub->m-sh (lexical) becomes ``[1,2]``
    (column dependency: related_edges.evidence).
    """

    scene = scenes.evidence_array()
    vault = scene.reset()
    if entry == "cli":
        outcome: object = related_cli("m-pub", vault=vault)
        assert isinstance(outcome, CliRun)
    else:
        with mcp_session(vault, fleet=(entry == "fleet")) as session:
            outcome = session.related("m-pub")
    assert_unavailable(outcome, paths=[scene.vault, scene.db])
