"""forget-residue spec: the candidate skip rule and the rest of the default state.

Requirement: candidates 检查与级联使用同一跳过规则 -- the ``candidates``
check skips the same directories as the cascade's candidate step: files under
them are not counted as ``pending``, ``marked`` or ``unreadable``; a directory
that cannot be listed counts as ``unreadable`` (G3).

Requirement: residue 默认态其余输出不变 -- with the switch on, the only
differences from v0.8.2 are the ``edges`` check(s), ``edges`` in ``residue``
and candidate counts without the skipped directories (E3, E4).  With the switch
off the report is v0.8.2 byte for byte.

The v0.8.2 side of every comparison is the golden in
cascade_followups_golden.py (captured on v0.8.2 with both Pythons).
"""

from __future__ import annotations

import json
import os

import pytest
from cascade_followups_capture import (
    add_ocr_root,
    add_pending_1,
    capture_residue_closed_with_projection,
    capture_residue_default,
    capture_residue_related_unreadable,
)
from cascade_followups_golden import GOLDEN
from cascade_followups_support import (
    Sandbox,
    checks_for,
    key_orders,
    one_check,
    strip_store,
)


def test_fr_r2_s1_an_ocr_candidate_root_inside_the_vault_is_not_residue(
    built_world: Sandbox,
) -> None:
    """Requirement: candidates 检查与级联使用同一跳过规则
    Scenario: vault 内 OCR 候选根不计入残留

    GIVEN the vault of memory-delete「vault 内 OCR 候选根不被标记」(OCR root with
    ledger.jsonl, note.md, candidate.json and a trashed note, all citing
    mem:m-del; plus ``pending-1.md``), after m-del was deleted.
    WHEN ``memfw forget residue m-del`` runs.
    THEN the candidates check has ``pending`` 0, ``unreadable`` 0 and
    ``marked`` 1 (only ``pending-1.md``), and ``residue`` does not name
    ``candidates``.

    New behaviour: on v0.8.2 the OCR files are marked or left pending and
    counted.
    """

    add_ocr_root(built_world)
    add_pending_1(built_world)
    assert built_world.delete().rc == 0

    report = built_world.residue().json()
    rows = one_check(report, "candidates")["rows"]

    assert rows.get("pending") == 0, f"pending 应为 0：{rows}"
    assert rows.get("unreadable") == 0, f"unreadable 应为 0：{rows}"
    assert rows.get("marked") == 1, f"marked 应为 1（只有 pending-1.md）：{rows}"
    assert "candidates" not in report["residue"], f"residue 不应含 candidates：{report['residue']}"


def test_fr_r2_s2_an_unlistable_candidate_subdirectory_is_unreadable(
    built_world: Sandbox,
) -> None:
    """Requirement: candidates 检查与级联使用同一跳过规则
    Scenario: 列不出的候选子目录计为 unreadable

    GIVEN m-del deleted (the OCR root and ``pending-1.md`` in place), then
    ``<vault>/_candidates/ocr/`` set to mode 0000.
    WHEN ``memfw forget residue m-del`` runs.
    THEN the candidates check has ``unreadable`` >= 1, ``residue`` names
    ``candidates``, exit code 1.

    Regression guard: v0.8.2 already counts the directory as unreadable.
    """

    ocr = add_ocr_root(built_world)
    add_pending_1(built_world)
    assert built_world.delete().rc == 0
    os.chmod(ocr, 0)
    try:
        run = built_world.residue()
    finally:
        os.chmod(ocr, 0o755)

    report = run.json()
    rows = one_check(report, "candidates")["rows"]
    assert rows.get("unreadable", 0) >= 1, f"列不出的目录应计入 unreadable：{rows}"
    assert "candidates" in report["residue"], f"residue 应含 candidates：{report['residue']}"
    assert run.rc == 1, f"有残留时退出码应为 1：{run.rc}"


def _assert_equal_without_edges(capture: dict, expected: dict) -> None:
    """The scenario's comparison: drop every edges check, then compare."""

    mine = capture["residue"]
    theirs = expected["residue"]
    assert mine["rc"] == theirs["rc"], f"退出码应与 v0.8.2 相同：{mine['rc']} != {theirs['rc']}"
    assert mine["err"] == theirs["err"], (
        f"stderr 应与 v0.8.2 逐字节一致：\n本次：{mine['err']!r}\n金样：{theirs['err']!r}"
    )
    stripped = strip_store(mine["out"], "edges")
    baseline = json.loads(theirs["out"], object_pairs_hook=dict)
    assert stripped == baseline, (
        "去掉 edges 项后 JSON 应与 v0.8.2 相等：\n本次："
        + json.dumps(stripped, ensure_ascii=False)
        + "\n金样："
        + json.dumps(baseline, ensure_ascii=False)
    )
    assert key_orders(stripped) == key_orders(baseline), (
        "去掉 edges 项后其余各项的键序应与 v0.8.2 相同"
    )


def test_fr_r3_s1_without_the_edges_check_the_report_is_v082(sandbox: Sandbox) -> None:
    """Requirement: residue 默认态其余输出不变
    Scenario: 去掉 edges 项后与 v0.8.2 一致

    GIVEN the 通用约定 vault that never ran graph rebuild, ``_candidates/``
    holding only ``pending-1.md``; m-del deleted with the switch on.
    WHEN ``memfw forget residue m-del`` runs here and (golden) on v0.8.2.
    THEN once the ``store: "edges"`` item is removed from this report, the
    parsed JSON equals v0.8.2's and every remaining item keeps v0.8.2's key
    order; stderr and exit code are byte for byte the same.

    Golden case: green on v0.8.2 and on the delivery alike.
    """

    _assert_equal_without_edges(capture_residue_default(sandbox), GOLDEN["residue_default"])


def test_fr_r3_s2_another_unreadable_store_gives_the_v082_summary(sandbox: Sandbox) -> None:
    """Requirement: residue 默认态其余输出不变
    Scenario: 其他 store 读不了时汇总行与 v0.8.2 一致

    GIVEN the vault of「去掉 edges 项后与 v0.8.2 一致」with the default related
    projection built (``--related-db <vault>/.memfw-related.sqlite``); after
    m-del is deleted that file is set to mode 0000.
    WHEN ``memfw forget residue m-del`` runs here and (golden) on v0.8.2.
    THEN stderr is byte for byte v0.8.2's (the summary names only
    ``related: permission_denied``, no ``edges``), both exit 1, and without
    the edges item the parsed JSON equals v0.8.2's.

    Golden case: green on v0.8.2 and on the delivery alike.
    """

    capture = capture_residue_related_unreadable(sandbox)
    _assert_equal_without_edges(capture, GOLDEN["residue_related_unreadable"])
    assert capture["residue"]["rc"] == 1, f"退出码应为 1：{capture}"
    assert "related: permission_denied" in capture["residue"]["err"], f"汇总行：{capture}"
    assert "edges" not in capture["residue"]["err"], f"汇总行不应含 edges：{capture}"


@pytest.mark.parametrize(
    "variant",
    ["related_unreadable", "with_projection"],
)
def test_fr_r3_s3_the_closed_report_is_v082_byte_for_byte(sandbox: Sandbox, variant: str) -> None:
    """Requirement: residue 默认态其余输出不变
    Scenario: 关闭态逐字节一致

    GIVEN the vault of the scenario above (同上) with
    ``delete: {cascade_derived: false}`` written before m-del is deleted;
    variant ``related_unreadable`` keeps the default related projection at
    mode 0000 exactly as above; variant ``with_projection`` instead builds the
    typed-edge projection (graph rebuild) before the delete, so an edges file
    with m-del rows exists while the switch is off.
    WHEN ``memfw forget residue m-del`` runs here and (golden) on v0.8.2.
    THEN stdout, stderr and exit code are byte for byte v0.8.2's, and
    ``checks`` holds no ``edges`` item.

    Golden case: green on v0.8.2 and on the delivery alike.
    """

    if variant == "related_unreadable":
        capture = capture_residue_related_unreadable(sandbox, closed=True)
        expected = GOLDEN["residue_closed_related_unreadable"]
    else:
        capture = capture_residue_closed_with_projection(sandbox)
        expected = GOLDEN["residue_closed_with_projection"]
        assert sandbox.edges_path().is_file(), "前置条件：本变体里 typed-edge 投影存在"

    assert capture == expected, (
        f"关闭态 residue（{variant}）与 v0.8.2 不一致：\n本次："
        + json.dumps(capture, ensure_ascii=False)
        + "\n金样："
        + json.dumps(expected, ensure_ascii=False)
    )
    report = json.loads(capture["residue"]["out"])
    assert checks_for(report, "edges") == [], f"关闭态不应出现 edges 检查：{report['checks']}"
