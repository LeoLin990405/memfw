"""Candidates that reference a deleted memory are marked, not left pending.

Requirement: 删除级联清理派生存储
Scenario: 引用被删记忆的候选被标出
"""

from __future__ import annotations

from delete_cascade_support import (
    REFERENCING_CANDIDATE_BODY,
    REFERENCING_CANDIDATE_TITLE,
    TARGET_ID,
    UNRELATED_CANDIDATE_BODY,
    UNRELATED_CANDIDATE_TITLE,
    Sandbox,
    candidate_body,
)


def _stage_two_candidates(sandbox: Sandbox) -> None:
    sandbox.mcp_remember(
        content=REFERENCING_CANDIDATE_BODY,
        title=REFERENCING_CANDIDATE_TITLE,
        related=[TARGET_ID],
        privacy="public",
    )
    sandbox.mcp_remember(
        content=UNRELATED_CANDIDATE_BODY,
        title=UNRELATED_CANDIDATE_TITLE,
        privacy="public",
    )


def test_a_candidate_referencing_the_deleted_memory_is_marked(vault: Sandbox) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: 引用被删记忆的候选被标出

    GIVEN the target memory and, staged through the real stdio MCP server, one
    candidate whose related list names the target and one that names nothing.
    WHEN the target is deleted and memfw candidates is run.
    THEN the referencing candidate reports status target-deleted instead of
    pending, the unrelated candidate is still pending, and both candidate
    bodies and content hashes are unchanged.

    New behaviour: on the baseline nothing touches the candidates, so the
    referencing candidate stays pending and still looks approvable.
    """

    _stage_two_candidates(vault)

    before_referencing = vault.candidate_by_title(REFERENCING_CANDIDATE_TITLE)
    before_unrelated = vault.candidate_by_title(UNRELATED_CANDIDATE_TITLE)
    assert before_referencing["status"] == "pending", (
        f"删除前引用候选应为 pending：{before_referencing}"
    )
    assert TARGET_ID in before_referencing["related"], (
        f"引用候选的 related 应当含目标：{before_referencing}"
    )
    assert before_unrelated["status"] == "pending"
    assert TARGET_ID not in before_unrelated["related"], (
        "夹具前提：无关候选不得引用目标（memory_remember 会自行加词法 related 建议，"
        f"所以正文用词必须与两条记忆无交集）：{before_unrelated}"
    )

    files_before = {path: path.read_bytes() for path in vault.candidate_files()}
    assert len(files_before) == 2, f"应当恰好两份候选文件：{sorted(files_before)}"

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    after_referencing = vault.candidate_by_title(REFERENCING_CANDIDATE_TITLE)
    after_unrelated = vault.candidate_by_title(UNRELATED_CANDIDATE_TITLE)

    assert after_referencing["status"] == "target-deleted", (
        "引用被删记忆的候选应当被标为 target-deleted，不再是 pending："
        f"{after_referencing}"
    )
    assert after_unrelated["status"] == "pending", (
        f"无关候选应当仍为 pending：{after_unrelated}"
    )

    # The body and the content hash of both candidates must survive the marking.
    assert after_referencing["content_hash"] == before_referencing["content_hash"], (
        f"引用候选的 content_hash 不应改变：{before_referencing['content_hash']} -> "
        f"{after_referencing['content_hash']}"
    )
    assert after_unrelated["content_hash"] == before_unrelated["content_hash"]
    for path, data in files_before.items():
        assert path.is_file(), f"候选文件不应被删除：{path}"
        assert candidate_body(path) == candidate_body_bytes(data), (
            f"候选正文不应改变：{path}"
        )


def candidate_body_bytes(data: bytes) -> bytes:
    """Body bytes of an in-memory candidate file (same split as the helper)."""

    from delete_cascade_support import split_frontmatter

    return split_frontmatter(data)[1]


def test_applying_the_marked_candidate_is_still_refused(vault: Sandbox) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: 引用被删记忆的候选被标出

    The scenario AND clause: candidate-apply on the referencing candidate is
    refused.  The spec is explicit that this is the baseline related_not_found
    refusal and not a new behaviour, so this case is a guard: it must hold on
    the baseline and on the delivery commit alike.
    """

    _stage_two_candidates(vault)
    referencing = vault.candidate_by_title(REFERENCING_CANDIDATE_TITLE)
    staged = referencing["path"]

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    after = vault.memfw("candidate-apply", staged, "-r", str(vault.vault), "--apply")
    assert after.rc != 0, (
        f"目标被删后 candidate-apply 应当被拒：{after}"
    )
    combined = after.out + after.err
    assert "related_not_found" in combined, (
        "拒绝理由应当是基线已有的 related_not_found（不新增行为）："
        f"{combined[:2000]}"
    )
    # Nothing was written to the authoritative vault by the refused apply.
    listed = vault.memfw("list", "--root", str(vault.vault))
    assert listed.rc == 0
    assert REFERENCING_CANDIDATE_TITLE not in listed.out, (
        f"被拒的 candidate-apply 不应写入任何记忆：{listed.out}"
    )
