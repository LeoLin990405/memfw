"""memory-delete spec: the closed switch and the rest of the default state.

Requirement: 关闭开关回到 v0.8.2 -- with ``delete.cascade_derived: false``,
``memfw delete`` and ``memfw recover`` print byte for byte what v0.8.2 prints
for the same operation, and neither the typed-edge projection nor any
candidate file changes.  Only a YAML boolean false closes the switch.

Requirement: 默认态其余输出不变 -- with the switch on, the only differences
from v0.8.2 are the exception list E1, E2, E4 of the proposal.

The v0.8.2 side of every byte-for-byte comparison is the golden in
cascade_followups_golden.py (captured on v0.8.2 with both Pythons).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from cascade_followups_capture import (
    CLOSED_SPELLINGS,
    capture_closed_delete,
    capture_default_without_projection,
    capture_other_step_failure,
    outside_related_unreachable,
)
from cascade_followups_golden import GOLDEN
from cascade_followups_support import (
    Sandbox,
    assert_world_edges,
    endpoint_rows,
)


def _diff(expected: object, actual: object) -> str:
    return (
        "\n--- v0.8.2 金样 ---\n"
        + json.dumps(expected, ensure_ascii=False, indent=2)
        + "\n--- 本次 ---\n"
        + json.dumps(actual, ensure_ascii=False, indent=2)
    )


@pytest.mark.parametrize("spelling", CLOSED_SPELLINGS)
def test_md_r3_s1_the_closed_state_is_v082_byte_for_byte(sandbox: Sandbox, spelling: str) -> None:
    """Requirement: 关闭开关回到 v0.8.2
    Scenario: 关闭态逐字节一致

    GIVEN the 通用约定 vault with the OCR root and ``pending-1.md`` of the
    candidate requirement, ``delete: {cascade_derived: <spelling>}`` in
    vault.yaml (``false``; also ``no``, ``off``, ``False``, the YAML 1.1
    boolean spellings listed by the card's 测试要求), after graph rebuild.
    WHEN m-del is deleted and ``memfw recover`` runs, as on v0.8.2.
    THEN stdout, stderr and exit code of both equal the v0.8.2 golden, and the
    projection and every candidate file keep their sha256.

    Golden (rollback) case: green on v0.8.2 and on the delivery alike.
    """

    observed: dict[str, Any] = {}
    capture = capture_closed_delete(sandbox, spelling, observed)

    expected = GOLDEN["closed_delete"][spelling]
    assert capture == expected, f"关闭态（{spelling}）与 v0.8.2 不一致：" + _diff(expected, capture)
    before, after = observed["before"], observed["after"]
    assert after["projection"] == before["projection"], "关闭态下投影文件字节不应改变"
    assert len(before["candidates"]) == 5, f"前置条件：应有 5 个候选文件：{before['candidates']}"
    assert after["candidates"] == before["candidates"], "关闭态下候选文件字节不应改变"


def test_md_r3_s2_a_non_boolean_switch_value_counts_as_on(world: Sandbox) -> None:
    """Requirement: 关闭开关回到 v0.8.2
    Scenario: 非布尔取值仍按开

    GIVEN vault.yaml holds ``delete: {cascade_derived: "false"}`` (a string).
    WHEN m-del is deleted.
    THEN the projection holds no row with m-del as an endpoint (switch on).

    New behaviour: v0.8.2 has no edges step.
    """

    world.set_switch('"false"')
    world.graph_rebuild()
    assert_world_edges(world.edge_rows())

    run = world.delete()

    assert run.rc == 0, f"删除应成功：{run}"
    remaining = endpoint_rows(world.edge_rows())
    assert remaining == [], f'字符串 "false" 应按开处理，端点行应已删除：{remaining}'


def test_md_r4_s1_without_projection_or_ocr_root_delete_and_recover_match_v082(
    sandbox: Sandbox,
) -> None:
    """Requirement: 默认态其余输出不变
    Scenario: 没有 typed-edge 投影、没有 OCR 根时与 v0.8.2 一致

    GIVEN the 通用约定 vault that never ran graph rebuild, with only
    ``pending-1.md`` under ``_candidates/``.
    WHEN m-del is deleted (and ``memfw recover`` runs), as on v0.8.2.
    THEN stdout, stderr and exit code equal the v0.8.2 golden, and the bytes
    of ``pending-1.md`` after the delete equal those v0.8.2 leaves.

    Golden case: green on v0.8.2 and on the delivery alike.
    """

    capture = capture_default_without_projection(sandbox)
    expected = GOLDEN["default_without_projection"]
    assert capture == expected, "默认态（无投影、无 OCR 根）与 v0.8.2 不一致：" + _diff(
        expected, capture
    )


def test_md_r4_s2_another_failing_step_adds_no_edges_to_the_warning(sandbox: Sandbox) -> None:
    """Requirement: 默认态其余输出不变
    Scenario: 其他步骤失败时 warning 不多出 edges（GIVEN per question Q5）

    GIVEN the 通用约定 vault after graph rebuild; a related projection built
    and registered outside the vault, its directory mode 0000 (Q5 as ruled:
    the default related projection lives in the vault and cannot be made
    unreadable without breaking the delete itself); every other projection is
    readable.
    WHEN m-del is deleted, as on v0.8.2.
    THEN stdout, stderr and exit code equal the v0.8.2 golden: the warning's
    parentheses hold ``related`` only, not ``edges``.

    Golden case: green on v0.8.2 and on the delivery alike.
    """

    capture = capture_other_step_failure(sandbox)
    expected = GOLDEN["other_step_failure"]
    assert capture == expected, "其他步骤失败时的输出与 v0.8.2 不一致：" + _diff(expected, capture)
    assert "edges" not in capture["delete"]["err"], f"warning 不应多出 edges：{capture}"


def test_md_r4_s2_another_failing_step_still_cleans_the_edges(built_world: Sandbox) -> None:
    """Requirement: 默认态其余输出不变
    Scenario: 其他步骤失败时 warning 不多出 edges（GIVEN per question Q5）

    Same GIVEN and WHEN as the golden case above.
    THEN the projection holds no row with m-del as an endpoint.

    New behaviour: v0.8.2 has no edges step.
    """

    assert_world_edges(built_world.edge_rows())
    directory = outside_related_unreachable(built_world)
    try:
        run = built_world.delete()
    finally:
        directory.chmod(0o700)

    assert run.rc == 0, f"删除应成功：{run}"
    remaining = endpoint_rows(built_world.edge_rows())
    assert remaining == [], f"related 步骤失败不应妨碍清边：{remaining}"
