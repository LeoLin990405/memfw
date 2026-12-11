"""A candidate is marked for this memory only when the list names it.

Requirement: 删除级联清理派生存储
Scenario: target_deleted 不含该 id 时不算已标出

Ruling 2026-12-08 supplement 5: status target-deleted alone is not enough.  The
target_deleted list has to contain the id, otherwise the candidate still
references a deleted memory and counts as pending.
"""

from __future__ import annotations

import json
from pathlib import Path

from delete_cascade_support import (
    CONTROL_ID,
    TARGET_ID,
    Sandbox,
    checks_by_store,
    rewrite_candidate_frontmatter,
)

#: The complete token a candidate must carry to reference the target.
TOKEN = "mem:" + TARGET_ID


def _delete_with_the_switch_off_then_mark(
    vault: Sandbox,
    listed_ids: list[str],
) -> tuple[Path, Path]:
    """Delete the target with the cascade off, then mark both candidates by hand.

    Both candidates reference the target and carry status target-deleted with
    the given target_deleted list; the switch is turned back on before residue
    runs, so nothing but residue decides how they are counted.
    """

    vault.set_cascade(False)
    markdown = vault.stage_referencing_markdown_candidate()
    staged = vault.stage_tailnet_candidates(hostname=TOKEN)
    assert len(staged) == 1, f"期望恰好暂存一条 JSON 候选：{staged}"
    document_path = staged[0]

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"关闭开关时 delete 应与基线一致：{deleted}"

    rewrite_candidate_frontmatter(
        markdown,
        top_status="target-deleted",
        target_deleted=listed_ids,
    )
    document = json.loads(document_path.read_text(encoding="utf-8"))
    document["status"] = "target-deleted"
    document["target_deleted"] = listed_ids
    document_path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    vault.set_cascade(True)
    return markdown, document_path


def test_a_candidate_marked_for_another_memory_is_not_counted_as_marked(
    vault: Sandbox,
) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: target_deleted 不含该 id 时不算已标出

    GIVEN one Markdown candidate and one JSON record that both reference the
    target and carry status target-deleted with target_deleted naming only the
    control memory.
    WHEN residue runs for the target.
    THEN both are pending: exit code 1, candidates in the residue list, two
    pending rows, no marked row, and a remedy.

    New behaviour: on r2 the status alone was enough, so residue counted two
    marked rows and answered clean: true.
    """

    _delete_with_the_switch_off_then_mark(vault, [CONTROL_ID])

    rc, report = vault.residue_json(TARGET_ID)
    assert rc == 1, f"仍待审的引用是残留，退出码应为 1，实际 {rc}：{report}"
    assert report["clean"] is False, f"clean 应为假：{report}"
    assert "candidates" in report["residue"], f"residue 列表应含 candidates：{report['residue']}"
    checks = checks_by_store(report).get("candidates", [])
    assert len(checks) == 1, f"应当恰好一项 candidates 检查：{checks}"
    check = checks[0]
    assert check["residue"] is True, f"candidates 应报残留：{check}"
    assert check["rows"].get("pending") == 2, f"两条都应算待审：{check}"
    assert check["rows"].get("marked", 0) == 0, f"列表不含目标，不得算已标出：{check}"
    assert check.get("remedy"), f"残留的 store 应给 remedy：{check}"


def test_a_candidate_marked_for_this_memory_is_counted_as_marked(
    vault: Sandbox,
) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: target_deleted 不含该 id 时不算已标出

    The control of the scenario: the same two candidates with the target added
    to their target_deleted list.
    WHEN residue runs for the target.
    THEN both count as marked and nothing is left pending: exit code 0.

    Guard: this holds on r2 and r3 alike; it pins that the tightened rule did
    not turn genuinely marked candidates into residue.
    """

    _delete_with_the_switch_off_then_mark(vault, [CONTROL_ID, TARGET_ID])

    rc, report = vault.residue_json(TARGET_ID)
    assert rc == 0, f"已标出的候选不算残留，退出码应为 0，实际 {rc}：{report}"
    assert report["clean"] is True, f"clean 应为真：{report}"
    checks = checks_by_store(report).get("candidates", [])
    assert len(checks) == 1, f"应当恰好一项 candidates 检查：{checks}"
    rows = checks[0]["rows"]
    assert rows.get("marked") == 2, f"两条都应算已标出：{rows}"
    assert rows.get("pending", 0) == 0, f"不应当还有待审：{rows}"
