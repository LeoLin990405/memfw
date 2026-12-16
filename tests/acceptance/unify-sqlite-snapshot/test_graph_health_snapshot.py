"""Requirement: graph health 的快照读法不变 (card ``agy-083-sqlitesnap``).

``memfw graph health --json`` must give the same stdout, stderr and exit code
as ``v0.8.2`` for every projection state below; an unusable projection is
still reported as ``*_projection_unreadable`` without paths or SQLite details,
and the projection directories and the vault are left untouched (checked
inside ``sqlitesnap_support.measure_health`` for every case).

Each test compares with the golden recorded on ``v0.8.2`` and then checks the
card's expectation directly, so a golden that was itself wrong would show up
as a red on the base.  All tests here are regression goldens: they are green
on ``v0.8.2`` by design and are listed in the red-green exclusion list
(README.md, CONVENTIONS §6.1).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import sqlitesnap_support as support
from sqlitesnap_fixtures import (
    assert_golden,
    assert_no_leaks,
    golden_payload,
    measure,
)
from sqlitesnap_fixtures import template_base as template_base


def _cases(prefix: str) -> list[str]:
    return [case for case in support.graph_case_ids() if case.startswith(prefix)]


def _short(case_id: str) -> str:
    return case_id.split("/", 2)[2]


def _payload(measured: support.Measured) -> dict[str, Any]:
    payload = measured.facts["payload"]
    assert isinstance(payload, dict), (
        f"stdout is not a JSON object: {measured.facts['raw_stdout'][:800]!r}"
    )
    return payload


def _common(measured: support.Measured) -> dict[str, Any]:
    """Exit 0, a schema-1 report, no path and no SQLite detail anywhere."""

    payload = _payload(measured)
    assert measured.golden["exit"] == 0, measured.golden
    assert payload.get("schema") == "memfw-graph-health/1", payload
    secrets = measured.facts["secrets"]
    assert_no_leaks(measured.facts["raw_stderr"], secrets, where="stderr")
    for secret in secrets:
        assert secret not in measured.facts["raw_stdout"], f"stdout leaks {secret!r}"
    return payload


def _assert_unavailable(payload: dict[str, Any], projection: str) -> None:
    other = "typed" if projection == "related" else "related"
    assert payload["projections"][projection] == {
        "status": "unavailable",
        "projected_at": None,
        "reason": f"{projection}_projection_unreadable",
    }, payload["projections"]
    assert payload["projections"][other]["status"] == "ok", payload["projections"]
    assert payload["graphs"][projection] is None, payload["graphs"][projection]
    # Nothing of the unusable projection (in particular no uncommitted edge
    # of a foreign writer) reaches the merged graph.
    assert payload["graphs"]["merged"] == payload["graphs"][other], (
        f"merged must equal the {other} graph alone: {payload['graphs']['merged']!r}"
    )


def _assert_both_ok(payload: dict[str, Any]) -> None:
    for name in support.PROJECTIONS:
        assert payload["projections"][name]["status"] == "ok", payload["projections"]
        assert payload["projections"][name]["reason"] is None, payload["projections"]
        assert isinstance(payload["graphs"][name], dict), payload["graphs"]


@pytest.mark.parametrize("case_id", _cases("graph/normal/"), ids=_short)
def test_scenario_normal_projections(case_id: str, tmp_path: Path, template_base: Path) -> None:
    """Requirement: graph health 的快照读法不变

    Scenario: 正常投影
    """

    measured = measure(case_id, tmp_path, template_base)
    assert_golden(case_id, measured)
    payload = _common(measured)
    _assert_both_ok(payload)
    assert payload["graphs"]["merged"]["nodes"] == support.MEMORY_COUNT, payload["graphs"]
    if case_id.endswith("/wal"):
        # The committed transaction lives only in the -wal files: it must be
        # applied (docs/ontology.md: committed WAL transactions are replayed).
        reference = golden_payload("graph/normal/delete")
        for name in support.PROJECTIONS:
            measured_edges = payload["graphs"][name]["edges"]
            assert measured_edges < reference["graphs"][name]["edges"], (
                f"{name}: committed WAL frames were not applied ({measured_edges} edges, "
                f"DELETE-mode file has {reference['graphs'][name]['edges']})"
            )


@pytest.mark.parametrize("case_id", _cases("graph/writer/"), ids=_short)
def test_scenario_active_writer_holds_lock(
    case_id: str, tmp_path: Path, template_base: Path
) -> None:
    """Requirement: graph health 的快照读法不变

    Scenario: 活跃写者持锁
    """

    measured = measure(case_id, tmp_path, template_base)
    assert_golden(case_id, measured)
    payload = _common(measured)
    _assert_unavailable(payload, measured.facts["projection"])


@pytest.mark.parametrize("case_id", _cases("graph/stray_wal/"), ids=_short)
def test_scenario_stray_wal(case_id: str, tmp_path: Path, template_base: Path) -> None:
    """Requirement: graph health 的快照读法不变

    Scenario: 旁置 WAL
    """

    measured = measure(case_id, tmp_path, template_base)
    assert_golden(case_id, measured)
    payload = _common(measured)
    projection = measured.facts["projection"]
    if measured.facts["variant"] == "b_same_page_uncommitted":
        # (b) only uncommitted frames: ignored, the projection stays usable
        # and reads exactly what the main file holds.
        _assert_both_ok(payload)
        reference = golden_payload("graph/normal/delete")
        assert payload["graphs"] == reference["graphs"], (
            "an uncommitted stray WAL must not change any metric"
        )
    else:
        _assert_unavailable(payload, projection)


@pytest.mark.parametrize("case_id", _cases("graph/bad_file/"), ids=_short)
def test_scenario_symlinks_and_bad_files(case_id: str, tmp_path: Path, template_base: Path) -> None:
    """Requirement: graph health 的快照读法不变

    Scenario: 拒绝符号链接与坏文件
    """

    measured = measure(case_id, tmp_path, template_base)
    assert_golden(case_id, measured)
    payload = _common(measured)
    if measured.facts["variant"] == "mode_0644":
        _assert_both_ok(payload)
    else:
        _assert_unavailable(payload, measured.facts["projection"])
