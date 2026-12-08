"""The top-level status of a candidate decides; a conflict is pending.

Requirement: 删除级联清理派生存储
Scenario: JSON 候选的顶层状态与 metadata 状态冲突时按待审处理
Scenario: Markdown 候选的顶层状态与 metadata 状态冲突时按待审处理
Scenario: 候选的 metadata 状态在没有顶层状态时仍被读取

Ruling 2026-12-08 I-2 with supplement 3: the writer status at the top level of
a candidate is the status.  When metadata.status says something else, the
candidate is pending (fail closed) for both formats; metadata.status is only
consulted when there is no top-level status.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from delete_cascade_support import (
    TARGET_ID,
    Sandbox,
    candidate_body,
    candidate_frontmatter_mapping,
    checks_by_store,
    rewrite_candidate_frontmatter,
)

#: The complete token a candidate must carry to reference the target.
TOKEN = "mem:" + TARGET_ID


def _stage_json_candidate(
    vault: Sandbox,
    *,
    top_status: str | None,
    metadata_status: str | None,
) -> Path:
    """Stage one JSON candidate through the public ingestor, then set statuses.

    The document keeps the shape the ingestor wrote.  Editing it leaves
    content_sha256 stale unless the key is removed, so a case chooses between
    "the cascade may rewrite it" (no hash to verify) and "the cascade cannot
    rewrite it" (a hash that no longer matches).
    """

    staged = vault.stage_tailnet_candidates(hostname=TOKEN)
    assert len(staged) == 1, f"期望恰好暂存一条 JSON 候选：{staged}"
    path = staged[0]
    document = json.loads(path.read_text(encoding="utf-8"))
    assert TOKEN in json.dumps(document, ensure_ascii=False), (
        f"前置条件：暂存文档应带完整 token {TOKEN}：{document}"
    )
    if top_status is None:
        document.pop("status", None)
    else:
        document["status"] = top_status
    if metadata_status is not None:
        document["metadata"]["status"] = metadata_status
    document.pop("content_sha256", None)
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _candidates_rows(report) -> dict:
    checks = checks_by_store(report).get("candidates", [])
    assert len(checks) == 1, f"应当恰好一项 candidates 检查：{checks}"
    return checks[0]["rows"]


@pytest.mark.parametrize(
    ("top_status", "metadata_status"),
    [("staged", "approved"), ("approved", "pending")],
    ids=["top-staged-meta-approved", "top-approved-meta-pending"],
)
def test_a_conflicting_json_candidate_that_can_be_marked_is_marked(
    vault: Sandbox,
    top_status: str,
    metadata_status: str,
) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: JSON 候选的顶层状态与 metadata 状态冲突时按待审处理

    GIVEN a JSON candidate whose top-level status and metadata.status disagree,
    and which the cascade may rewrite.  Both directions are pinned: the writer
    status "staged" against a metadata "approved", and a top-level "approved"
    against a metadata "pending".  The second direction is the one the scenario
    names, and it is what tells this rule apart from "read the top-level status
    and stop": an implementation that only read the top level would call that
    candidate settled and leave it alone.
    WHEN the target is deleted and residue runs.
    THEN the conflicting candidate counts as pending, so the cascade marks it:
    top-level status becomes target-deleted, target_deleted contains the target,
    every other key keeps its value, and residue counts one marked row.

    New behaviour: on r2 any settled status among the two fields made the
    candidate settled, so it was neither marked nor reported.
    """

    path = _stage_json_candidate(vault, top_status=top_status, metadata_status=metadata_status)
    before = json.loads(path.read_text(encoding="utf-8"))
    assert before["status"] == top_status and before["metadata"]["status"] == metadata_status, (
        f"前置条件：两处状态应当冲突：{before}"
    )

    deleted = vault.delete(TARGET_ID)
    assert not deleted.timed_out, f"delete 没有在限时内返回：{deleted}"
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    assert deleted.err.strip() == "", (
        f"能被标记的冲突候选不应让级联失败：{deleted.err!r}"
    )

    after = json.loads(path.read_text(encoding="utf-8"))
    assert after["status"] == "target-deleted", f"顶层状态应被标记：{after}"
    assert TARGET_ID in after.get("target_deleted", []), (
        f"target_deleted 应含目标：{after.get('target_deleted')}"
    )
    assert after["metadata"]["status"] == metadata_status, f"其余键值不应改变：{after}"
    assert after["body"] == before["body"] and after["title"] == before["title"], (
        f"其余键值不应改变：{after}"
    )

    rc, report = vault.residue_json(TARGET_ID)
    assert rc == 0, f"被标记的候选不算残留，退出码应为 0，实际 {rc}：{report}"
    rows = _candidates_rows(report)
    assert rows.get("marked") == 1, f"应当恰好一条被标记：{rows}"
    assert rows.get("pending") == 0, f"不应当还有待审：{rows}"


def test_a_conflicting_json_candidate_that_cannot_be_marked_is_reported_as_residue(
    vault: Sandbox,
) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: JSON 候选的顶层状态与 metadata 状态冲突时按待审处理

    GIVEN a JSON candidate whose top-level status is the settled "approved"
    while metadata.status says "pending", and whose content_sha256 no longer
    matches, so the cascade must not rewrite it.
    WHEN the target is deleted and residue runs.
    THEN the conflicting candidate counts as pending: delete commits and
    prints exactly one stderr line naming candidates, and residue exits 1 with
    one pending row and a remedy.  It must never be reported clean.

    This is the direction the scenario names.  New behaviour: on r2 a settled
    status among the two fields made the candidate settled, so delete printed
    nothing and residue answered clean: true.
    """

    def mutate(document: dict) -> None:
        document["metadata"]["related"] = [TOKEN]
        document["status"] = "approved"
        document["metadata"]["status"] = "pending"

    path = vault.plant_json_candidate(mutate)
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["status"] == "approved" and document["metadata"]["status"] == "pending", (
        f"前置条件：两处状态应当冲突：{document}"
    )
    assert TOKEN in document["metadata"]["related"], f"前置条件：候选应引用目标：{document}"

    deleted = vault.delete(TARGET_ID)
    assert not deleted.timed_out, f"delete 没有在限时内返回：{deleted}"
    assert deleted.rc == 0, f"标记不了的候选不得阻止已提交的删除：{deleted}"
    lines = [line for line in deleted.err.splitlines() if line.strip()]
    assert len(lines) == 1, (
        f"候选标记失败应当恰好打一行 stderr 提示，实际 {len(lines)} 行：{deleted.err!r}"
    )
    assert "candidates" in lines[0], f"这一行应当点名 candidates：{lines[0]!r}"

    rc, report = vault.residue_json(TARGET_ID)
    assert rc == 1, f"冲突按待审处理，退出码应为 1，实际 {rc}：{report}"
    assert report["clean"] is False, f"clean 应为假：{report}"
    assert "candidates" in report["residue"], f"residue 列表应含 candidates：{report['residue']}"
    checks = checks_by_store(report)["candidates"]
    assert len(checks) == 1, f"应当恰好一项 candidates 检查：{checks}"
    assert checks[0]["rows"].get("pending") == 1, f"冲突的候选应当算待审：{checks[0]}"
    assert checks[0].get("remedy"), f"残留的 store 应给 remedy：{checks[0]}"


@pytest.mark.parametrize(
    ("top_status", "metadata_status"),
    [("staged", "approved"), ("approved", "pending")],
    ids=["top-staged-meta-approved", "top-approved-meta-pending"],
)
def test_a_conflicting_markdown_candidate_is_marked(
    vault: Sandbox,
    top_status: str,
    metadata_status: str,
) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: Markdown 候选的顶层状态与 metadata 状态冲突时按待审处理

    GIVEN a Markdown candidate whose related list names the target, whose
    frontmatter top-level status and metadata.status disagree.
    WHEN the target is deleted and residue runs.
    THEN the candidate counts as pending, so the cascade marks it: frontmatter
    top-level status becomes target-deleted, target_deleted contains the target,
    the body is unchanged, and residue counts one marked row.

    New behaviour: on r2 a settled status among the two fields made the
    candidate settled, so it was neither marked nor reported.
    """

    path = vault.stage_referencing_markdown_candidate()
    rewrite_candidate_frontmatter(
        path,
        top_status=top_status,
        metadata_status=metadata_status,
    )
    front = candidate_frontmatter_mapping(path)
    assert front["status"] == top_status, f"前置条件：顶层状态：{front}"
    assert front["metadata"]["status"] == metadata_status, (
        f"前置条件：metadata 状态：{front}"
    )
    body_before = candidate_body(path)

    deleted = vault.delete(TARGET_ID)
    assert not deleted.timed_out, f"delete 没有在限时内返回：{deleted}"
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    assert deleted.err.strip() == "", (
        f"能被标记的冲突候选不应让级联失败：{deleted.err!r}"
    )

    marked = candidate_frontmatter_mapping(path)
    assert marked.get("status") == "target-deleted", f"顶层状态应被标记：{marked}"
    assert TARGET_ID in marked.get("target_deleted", []), (
        f"target_deleted 应含目标：{marked.get('target_deleted')}"
    )
    assert candidate_body(path) == body_before, "候选正文不应改变"

    rc, report = vault.residue_json(TARGET_ID)
    assert rc == 0, f"被标记的候选不算残留，退出码应为 0，实际 {rc}：{report}"
    rows = _candidates_rows(report)
    assert rows.get("marked") == 1, f"应当恰好一条被标记：{rows}"
    assert rows.get("pending") == 0, f"不应当还有待审：{rows}"


def test_a_conflicting_markdown_candidate_that_cannot_be_marked_is_reported_as_residue(
    vault: Sandbox,
) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: Markdown 候选的顶层状态与 metadata 状态冲突时按待审处理

    GIVEN a Markdown candidate whose frontmatter top-level status and
    metadata.status disagree, and whose body no longer matches its recorded
    content_hash, so the cascade must not rewrite it.
    WHEN the target is deleted and residue runs.
    THEN the conflicting candidate counts as pending: delete commits and
    prints exactly one stderr line naming candidates, and residue exits 1 with
    one pending row and a remedy.  It must never be reported clean.

    New behaviour: on r2 a settled status among the two fields made the
    candidate settled, so delete printed nothing and residue answered clean.
    """

    path = vault.stage_referencing_markdown_candidate()
    rewrite_candidate_frontmatter(path, top_status="staged", metadata_status="approved")
    path.write_text(
        path.read_text(encoding="utf-8")
        + "\nAn appended line the recorded content hash does not cover.\n",
        encoding="utf-8",
    )
    front = candidate_frontmatter_mapping(path)
    assert front["status"] == "staged" and front["metadata"]["status"] == "approved", (
        f"前置条件：两处状态应当冲突：{front}"
    )

    deleted = vault.delete(TARGET_ID)
    assert not deleted.timed_out, f"delete 没有在限时内返回：{deleted}"
    assert deleted.rc == 0, f"标记不了的候选不得阻止已提交的删除：{deleted}"
    lines = [line for line in deleted.err.splitlines() if line.strip()]
    assert len(lines) == 1, (
        f"候选标记失败应当恰好打一行 stderr 提示，实际 {len(lines)} 行：{deleted.err!r}"
    )
    assert "candidates" in lines[0], f"这一行应当点名 candidates：{lines[0]!r}"

    rc, report = vault.residue_json(TARGET_ID)
    assert rc == 1, f"冲突按待审处理，退出码应为 1，实际 {rc}：{report}"
    assert report["clean"] is False, f"clean 应为假：{report}"
    assert "candidates" in report["residue"], f"residue 列表应含 candidates：{report['residue']}"
    checks = checks_by_store(report)["candidates"]
    assert len(checks) == 1, f"应当恰好一项 candidates 检查：{checks}"
    assert checks[0]["rows"].get("pending") == 1, f"冲突的候选应当算待审：{checks[0]}"
    assert checks[0].get("remedy"), f"残留的 store 应给 remedy：{checks[0]}"


@pytest.mark.parametrize(
    "metadata_status",
    ["approved", "staged"],
    ids=["settled", "pending"],
)
def test_a_json_candidate_with_only_a_metadata_status_follows_the_whitelist(
    vault: Sandbox,
    metadata_status: str,
) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: 候选的 metadata 状态在没有顶层状态时仍被读取

    GIVEN a JSON candidate with no top-level status and only metadata.status.
    WHEN the target is deleted and residue runs.
    THEN the whitelist still decides: "approved" is settled and stays
    untouched, "staged" is pending and gets marked.

    Guard: this rule is unchanged by the ruling, so it holds on r2 and r3.
    """

    path = _stage_json_candidate(vault, top_status=None, metadata_status=metadata_status)
    document = json.loads(path.read_text(encoding="utf-8"))
    assert "status" not in document, f"前置条件：不应有顶层 status：{document}"

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    after = json.loads(path.read_text(encoding="utf-8"))
    rc, report = vault.residue_json(TARGET_ID)
    rows = _candidates_rows(report)
    if metadata_status == "approved":
        assert after.get("status") is None, f"已审结的候选不得被改写：{after}"
        assert rc == 0, f"已审结的候选不是残留，退出码应为 0，实际 {rc}：{report}"
        assert rows.get("pending", 0) == 0, f"不得算待审：{rows}"
        assert rows.get("marked", 0) == 0, f"不得被标记：{rows}"
    else:
        assert after.get("status") == "target-deleted", f"待审候选应被标记：{after}"
        assert TARGET_ID in after.get("target_deleted", []), f"target_deleted 应含目标：{after}"
        assert rc == 0, f"被标记的候选不算残留，退出码应为 0，实际 {rc}：{report}"
        assert rows.get("marked") == 1, f"应当恰好一条被标记：{rows}"
        assert rows.get("pending", 0) == 0, f"不应当还有待审：{rows}"


@pytest.mark.parametrize(
    "metadata_status",
    ["approved", "staged"],
    ids=["settled", "pending"],
)
def test_a_markdown_candidate_with_only_a_metadata_status_follows_the_whitelist(
    vault: Sandbox,
    metadata_status: str,
) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: 候选的 metadata 状态在没有顶层状态时仍被读取

    GIVEN a Markdown candidate with no frontmatter top-level status and only
    metadata.status.
    WHEN the target is deleted and residue runs.
    THEN the whitelist still decides: "approved" is settled and stays
    untouched, "staged" is pending and gets marked.

    Guard: this rule is unchanged by the ruling, so it holds on r2 and r3.
    """

    path = vault.stage_referencing_markdown_candidate()
    rewrite_candidate_frontmatter(path, metadata_status=metadata_status)
    front = candidate_frontmatter_mapping(path)
    assert front.get("status") is None, f"前置条件：不应有顶层 status：{front}"

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    after = candidate_frontmatter_mapping(path)
    rc, report = vault.residue_json(TARGET_ID)
    rows = _candidates_rows(report)
    if metadata_status == "approved":
        assert after.get("status") is None, f"已审结的候选不得被改写：{after}"
        assert "target_deleted" not in after, f"已审结的候选不得被改写：{after}"
        assert rc == 0, f"已审结的候选不是残留，退出码应为 0，实际 {rc}：{report}"
        assert rows.get("pending", 0) == 0, f"不得算待审：{rows}"
        assert rows.get("marked", 0) == 0, f"不得被标记：{rows}"
    else:
        assert after.get("status") == "target-deleted", f"待审候选应被标记：{after}"
        assert TARGET_ID in after.get("target_deleted", []), f"target_deleted 应含目标：{after}"
        assert rc == 0, f"被标记的候选不算残留，退出码应为 0，实际 {rc}：{report}"
        assert rows.get("marked") == 1, f"应当恰好一条被标记：{rows}"
        assert rows.get("pending", 0) == 0, f"不应当还有待审：{rows}"
