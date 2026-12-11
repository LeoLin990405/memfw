"""The other two deletion entry points cascade like memfw delete.

Requirement: 删除级联清理派生存储
Scenario: forget hard 与批准的删除提案同样级联

The spec marks this scenario as developer-unit-test territory but still
requires it to be reachable: both entry points are public CLI, so the
acceptance suite drives them for real.
"""

from __future__ import annotations

from typing import Any

from delete_cascade_support import (
    CONTROL_ID,
    TARGET_ID,
    Sandbox,
    checks_by_store,
)

#: A fixed pair of clocks so FIFO picks the target deterministically: the
#: target is created first, the control one hour later.
TARGET_NOW = "2026-03-04T05:06:07Z"
CONTROL_NOW = "2026-03-04T06:06:07Z"
SEED = "delete-cascade-entrypoints"


def _assert_cascade_clean(report: Any, rc: int) -> None:
    assert rc == 0, f"residue 应干净退出（0），实际 {rc}；报告：{report}"
    assert report["state"] == "deleted", f"state 应为 deleted：{report}"
    assert report["clean"] is True, f"clean 应为真：{report}"
    grouped = checks_by_store(report)
    for store in ("related", "catalog", "bm25s", "candidates"):
        assert store in grouped, f"residue 没有检查 {store}：{sorted(grouped)}"
        assert all(check["residue"] is False for check in grouped[store]), (
            f"{store} 仍有残留：{grouped[store]}"
        )


def test_forget_run_hard_cascades_like_delete(sandbox: Sandbox) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: forget hard 与批准的删除提案同样级联

    GIVEN a vault whose budget is configured so that a policy run really
    deletes something, with the target created before the control so FIFO
    selects it, and the three derived stores built.
    WHEN memfw forget run --policy fifo --action hard --apply runs.
    THEN the target is deleted and residue reports related, catalog, bm25s
    and candidates clean.

    New behaviour: on the baseline the same run deletes the memory and leaves
    the related projection behind, so residue exits 1.
    """

    sandbox.init_vault(now=TARGET_NOW, seed=SEED)
    sandbox.add_memory(TARGET_ID, "Synthetic target note", "Alpha body text about widgets.", now=TARGET_NOW, seed=SEED)
    sandbox.add_memory(CONTROL_ID, "Synthetic control note", "Beta body text about gadgets.", now=CONTROL_NOW, seed=SEED)
    sandbox.build_default_stores()

    budget = sandbox.memfw("budget", "configure", "--max-count", "1", "--root", str(sandbox.vault), "--apply")
    assert budget.rc == 0, f"budget configure 失败：{budget}"

    run = sandbox.memfw("forget", "run", "--policy", "fifo", "--scope", "hot", "--action", "hard", "--root", str(sandbox.vault), "--apply")
    assert run.rc == 0, f"forget run 失败：{run}"
    payload = run.json()
    assert payload["applied_ids"] == [TARGET_ID], (
        f"FIFO 应当恰好删掉目标：{payload}"
    )
    assert not sandbox.memory_file(TARGET_ID).exists(), "目标文件应当被删除"
    assert sandbox.memory_file(CONTROL_ID).exists(), "对照记忆不应被删除"

    rc, report = sandbox.residue_json(TARGET_ID)
    _assert_cascade_clean(report, rc)


def test_an_approved_deletion_proposal_cascades_like_delete(sandbox: Sandbox) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: forget hard 与批准的删除提案同样级联

    GIVEN the same vault, and a deletion proposal for the target recorded and
    then approved by a human through the public commands.
    WHEN approve-proposal --apply executes the approved delete.
    THEN the target is deleted and residue reports the derived stores clean.

    New behaviour: on the baseline the approved delete leaves the related
    projection behind, so residue exits 1.
    """

    sandbox.init_vault(now=TARGET_NOW, seed=SEED)
    sandbox.add_memory(TARGET_ID, "Synthetic target note", "Alpha body text about widgets.", now=TARGET_NOW, seed=SEED)
    sandbox.add_memory(CONTROL_ID, "Synthetic control note", "Beta body text about gadgets.", now=CONTROL_NOW, seed=SEED)
    sandbox.build_default_stores()

    payload = '{"memory_id":"' + TARGET_ID + '","operation":"delete","changes":{}}'
    recorded = sandbox.memfw(
        "record-proposal",
        TARGET_ID,
        "--operation",
        "delete",
        "--rationale",
        "synthetic acceptance probe",
        "--payload",
        payload,
        "--agent-id",
        "acceptance",
        "--signature",
        "acceptance-signature",
        "--root",
        str(sandbox.vault),
        "--apply",
    )
    assert recorded.rc == 0, f"record-proposal 失败：{recorded}"
    proposal_id = recorded.out.strip()
    assert proposal_id, f"record-proposal 应当打印提案 id：{recorded}"

    approved = sandbox.memfw(
        "approve-proposal",
        proposal_id,
        "--payload",
        payload,
        "--root",
        str(sandbox.vault),
        "--apply",
    )
    assert approved.rc == 0, f"approve-proposal 失败：{approved}"
    decision = approved.json()
    assert decision["deleted"] is True, f"批准后应当真的执行删除：{decision}"
    assert decision["memory_id"] == TARGET_ID
    assert not sandbox.memory_file(TARGET_ID).exists(), "目标文件应当被删除"

    rc, report = sandbox.residue_json(TARGET_ID)
    _assert_cascade_clean(report, rc)
