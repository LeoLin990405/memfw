"""JSON candidates are read the way Markdown candidates are.

Requirement: 删除级联清理派生存储
Requirement: residue 检查范围
Audit finding I-2: a JSON candidate staged by a public ingestor carries the
product status "staged", which r1 did not count as pending, and r1 never looked
at the body or title of a JSON candidate for the memory token.  A candidate
that still referenced a deleted memory therefore produced clean: true.

The ruling of 2026-12-08 (I-2 with supplement 3) requires one whitelist for
both formats, with the writer status at the top level deciding: a
metadata.status that disagrees makes the candidate pending, and
metadata.status is only consulted when there is no top-level status.  It also
requires whole-token matching of mem:<id> in the string fields of a JSON
candidate.
"""

from __future__ import annotations

import json

from delete_cascade_support import (
    MEMFW_TAILNET,
    TARGET_ID,
    Sandbox,
    checks_by_store,
    require_binaries,
)

#: The complete token a JSON candidate must carry to reference the target.
TOKEN = "mem:" + TARGET_ID

#: A status no product path writes.  The whitelist rule says anything outside
#: the settled list is still pending, so this must be reported as residue.
UNKNOWN_STATUS = "awaiting-operator"


def _add_related(document: dict) -> None:
    """Reference the target from the candidate metadata."""

    document["metadata"]["related"] = [TOKEN]


def test_a_staged_json_candidate_from_a_public_ingestor_is_not_left_pending(
    vault: Sandbox,
) -> None:
    """Audit I-2 (new behaviour).

    GIVEN a JSON candidate staged by the public tailnet ingestor, carrying the
    product status "staged" and naming the target with the complete token in a
    string field.
    WHEN the target is deleted and residue runs.
    THEN the reference is accounted for: the candidate is either marked by the
    cascade or reported as pending residue.  It must never be left referencing
    the memory while residue answers clean.

    New behaviour: on r1 the candidate stays untouched, rows are all zero and
    residue answers clean: true.
    """

    require_binaries(MEMFW_TAILNET.name)
    staged = vault.stage_tailnet_candidates(hostname=TOKEN)
    assert len(staged) == 1, f"期望恰好暂存一条 JSON 候选：{staged}"
    document = json.loads(staged[0].read_text(encoding="utf-8"))
    assert document["status"] == "staged", f"公开 ingestor 写入的状态应为 staged：{document}"
    assert TOKEN in document["title"] or TOKEN in document["body"], (
        f"前置条件：候选应当在某个字符串字段里带完整记号：{document}"
    )

    deleted = vault.delete(TARGET_ID)
    assert not deleted.timed_out, f"delete 没有在限时内返回：{deleted}"
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    rc, report = vault.residue_json(TARGET_ID)
    check = checks_by_store(report)["candidates"][0]
    rows = check["rows"]
    marked = rows.get("marked", 0)
    pending = rows.get("pending", 0)
    assert marked + pending >= 1, (
        "引用目标的 staged JSON 候选必须被级联标记或被 residue 报为待审残留，"
        f"不能既不标记也不报：{check}"
    )
    if pending:
        assert rc == 1, f"仍有待审引用时退出码应为 1，实际 {rc}：{report}"
        assert "candidates" in report["residue"], (
            f"residue 列表应含 candidates：{report['residue']}"
        )


def test_a_staged_json_candidate_that_cannot_be_marked_is_reported_as_residue(
    vault: Sandbox,
) -> None:
    """Audit I-2 (new behaviour).

    GIVEN a JSON candidate in the product status "staged" whose metadata
    references the target, and which the cascade cannot rewrite.
    WHEN the target is deleted and residue runs.
    THEN delete commits and prints exactly one stderr line naming the candidates
    store, and residue exits 1 with candidates reported as residue and one
    pending row.

    New behaviour: on r1 the staged status is not counted as pending, so
    residue answers clean: true.
    """

    require_binaries(MEMFW_TAILNET.name)
    planted = vault.plant_json_candidate(_add_related)
    document = json.loads(planted.read_text(encoding="utf-8"))
    assert document["status"] == "staged", f"前置条件：状态应为 staged：{document}"
    assert document["metadata"]["related"] == [TOKEN], "前置条件：metadata 应引用目标"

    deleted = vault.delete(TARGET_ID)
    assert not deleted.timed_out, f"delete 没有在限时内返回：{deleted}"
    assert deleted.rc == 0, f"标记不了的候选不得阻止已提交的删除：{deleted}"
    lines = [line for line in deleted.err.splitlines() if line.strip()]
    assert len(lines) == 1, (
        f"候选标记失败应当恰好打一行 stderr 提示，实际 {len(lines)} 行：{deleted.err!r}"
    )
    assert "candidates" in lines[0], f"这一行应当点名 candidates：{lines[0]!r}"

    rc, report = vault.residue_json(TARGET_ID)
    assert rc == 1, f"仍待审的引用是残留，退出码应为 1，实际 {rc}：{report}"
    assert report["clean"] is False, f"clean 应为假：{report}"
    assert "candidates" in report["residue"], f"residue 列表应含 candidates：{report['residue']}"
    check = checks_by_store(report)["candidates"][0]
    assert check["residue"] is True, f"candidates 应报残留：{check}"
    assert check["rows"].get("pending") == 1, f"应当恰好一条待审候选：{check}"
    assert check.get("remedy"), f"残留的 store 应给 remedy：{check}"


def test_an_unknown_json_candidate_status_is_still_pending(vault: Sandbox) -> None:
    """Audit I-2 (new behaviour).

    The whitelist rule: a status that is not one of approved, rejected,
    quarantined, applied, expired or deployed is still pending.  A status no
    product path writes must therefore not become a silent clean.
    """

    require_binaries(MEMFW_TAILNET.name)

    def mutate(document: dict) -> None:
        _add_related(document)
        document["status"] = UNKNOWN_STATUS

    planted = vault.plant_json_candidate(mutate)
    assert json.loads(planted.read_text(encoding="utf-8"))["status"] == UNKNOWN_STATUS

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    rc, report = vault.residue_json(TARGET_ID)
    assert rc == 1, f"未知状态仍算待审，退出码应为 1，实际 {rc}：{report}"
    assert "candidates" in report["residue"], f"residue 列表应含 candidates：{report['residue']}"
    check = checks_by_store(report)["candidates"][0]
    assert check["rows"].get("pending") == 1, f"应当恰好一条待审候选：{check}"


def test_a_settled_json_candidate_is_not_reported_as_residue(vault: Sandbox) -> None:
    """Audit I-2 control (guard).

    The same candidate with a settled status must not be reported: the
    whitelist has to cut both ways, otherwise the fix would turn every
    historical candidate into residue.
    """

    require_binaries(MEMFW_TAILNET.name)

    def mutate(document: dict) -> None:
        _add_related(document)
        document["status"] = "approved"

    planted = vault.plant_json_candidate(mutate)
    assert json.loads(planted.read_text(encoding="utf-8"))["status"] == "approved"

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    rc, report = vault.residue_json(TARGET_ID)
    assert rc == 0, f"已审结的候选不是残留，退出码应为 0，实际 {rc}：{report}"
    assert report["clean"] is True, f"clean 应为真：{report}"
    check = checks_by_store(report)["candidates"][0]
    rows = check["rows"]
    assert rows.get("pending", 0) == 0, f"已审结的候选不得算待审：{check}"
    assert rows.get("marked", 0) == 0, f"已审结的候选不得被改写：{check}"


def test_the_top_level_status_of_a_json_candidate_wins_over_metadata_status(
    vault: Sandbox,
) -> None:
    """Ruling 2026-12-08 I-2 (new behaviour).

    Requirement: 删除级联清理派生存储
    Scenario: JSON 候选的顶层状态与 metadata 状态冲突时按待审处理

    GIVEN a JSON candidate whose top-level status is the writer status
    "staged" while metadata.status claims "approved", and which the cascade
    cannot rewrite because its content_sha256 no longer matches.
    WHEN the target is deleted and residue runs.
    THEN the conflicting candidate counts as pending: delete commits and
    prints exactly one stderr line naming candidates, and residue exits 1 with
    one pending row and a remedy.  It must never be reported clean.

    New behaviour: this case used to assert the opposite (metadata.status
    settled the candidate).  r2 counted any settled status among the two
    fields, so the candidate was treated as settled and residue answered
    clean: true.
    """

    require_binaries(MEMFW_TAILNET.name)

    def mutate(document: dict) -> None:
        _add_related(document)
        document["status"] = "staged"
        document["metadata"]["status"] = "approved"

    planted = vault.plant_json_candidate(mutate)
    document = json.loads(planted.read_text(encoding="utf-8"))
    assert document["status"] == "staged" and document["metadata"]["status"] == "approved"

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
    check = checks_by_store(report)["candidates"][0]
    assert check["rows"].get("pending") == 1, f"冲突的候选应当算待审：{check}"
    assert check.get("remedy"), f"残留的 store 应给 remedy：{check}"
