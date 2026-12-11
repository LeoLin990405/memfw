"""A Markdown candidate the parser already calls settled is not pending.

Requirement: 删除级联清理派生存储
Scenario: Markdown 解析器的已审结状态先于顶层状态

For a Markdown candidate the status the candidate parser derives from the
frontmatter (`applied: true` gives `applied`, an expired candidate gives
`expired`) is decided before an explicit `status` field.  A candidate the
parser calls settled is not rewritten and not counted as pending, even when its
top-level `status` says `staged`.
"""

from __future__ import annotations

from pathlib import Path

from delete_cascade_support import (
    REFERENCING_CANDIDATE_TITLE,
    TARGET_ID,
    Sandbox,
    candidate_frontmatter_mapping,
    checks_by_store,
    rewrite_candidate_frontmatter,
)


def _add_top_level_line(path: Path, line: str) -> None:
    """Insert one frontmatter line right after the top-level type line."""

    lines = path.read_text(encoding="utf-8").split("\n")
    out: list[str] = []
    inserted = False
    for item in lines:
        out.append(item)
        if not inserted and item.startswith('type: "candidate"'):
            out.append(line)
            inserted = True
    assert inserted, f"没有找到 frontmatter 顶层的 type 行：{path}"
    path.write_text("\n".join(out), encoding="utf-8")


def test_a_markdown_candidate_the_parser_calls_applied_is_not_rewritten_and_not_pending(
    vault: Sandbox,
) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: Markdown 解析器的已审结状态先于顶层状态

    GIVEN a Markdown candidate that references the target, whose frontmatter
    carries `applied: true` and a top-level `status: staged`.
    WHEN the target is deleted and residue runs.
    THEN `memfw candidates` reports the candidate as `applied`, the file is
    byte-identical after the delete, residue exits 0 and its candidates check
    counts neither pending nor marked.

    Guard, not new behaviour: this holds on the baseline as well as on r5
    (measured on r2 12dcf8e, py3.14 and py3.11).  The candidate parser already
    decided `applied` there, so the explicit top-level `staged` never won.  The
    spec files this scenario under developer unit tests (r3 audit M-7); it is
    pinned here as a black-box guard so that a later change cannot start
    rewriting a candidate the parser calls settled.
    """

    candidate = vault.stage_referencing_markdown_candidate()
    rewrite_candidate_frontmatter(candidate, top_status="staged")
    _add_top_level_line(candidate, "applied: true")
    mapping = candidate_frontmatter_mapping(candidate)
    assert mapping.get("applied") is True, f"前置条件：frontmatter 应有 applied: true：{mapping}"
    assert mapping.get("status") == "staged", f"前置条件：顶层 status 应为 staged：{mapping}"
    assert TARGET_ID in (mapping.get("related") or []), (
        f"前置条件：候选应当引用目标：{mapping.get('related')}"
    )
    before = candidate.read_bytes()

    entry = vault.candidate_by_title(REFERENCING_CANDIDATE_TITLE)
    assert entry.get("status") == "applied", (
        f"解析器给出的已审结状态应当先于顶层 status：{entry}"
    )

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    assert deleted.err.strip() == "", (
        f"没有级联步骤失败时 delete 不应打提示：{deleted.err!r}"
    )
    assert candidate.read_bytes() == before, "已审结的候选不得被改写"

    run = vault.residue(TARGET_ID)
    assert run.rc == 0, f"已审结的候选不算残留，residue 应干净退出（0）：{run.out[:800]}"
    report = run.json()
    assert report["clean"] is True, f"clean 应为真：{report}"
    checks = checks_by_store(report).get("candidates", [])
    assert len(checks) == 1, f"candidates 应当恰好一项检查：{checks}"
    rows = checks[0]["rows"]
    assert rows.get("pending") == 0, f"已审结的候选不计 pending：{rows}"
    assert rows.get("marked") == 0, f"已审结的候选不得被标记：{rows}"
    assert rows.get("unreadable") == 0, f"候选可读，不计 unreadable：{rows}"
