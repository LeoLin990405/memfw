"""How the status of a Markdown candidate is decided: applied, expires_at, expired.

Requirement: 删除级联清理派生存储
Scenario: Markdown 候选的 applied、expires_at、expired 判定
Scenario: lifecycle: expired、expired 优先于 status、判状态不校验哈希

The r6 spec writes down how a Markdown candidate counts as settled (ruling
"minimax G3 r5 验收 REJECT — 答 Q1–Q4" Q3 and r6 review M-3): a top-level
`applied: true` gives `applied`; `expired: true` or `lifecycle: expired` gives
`expired`, even next to `status: staged`; an `expires_at` alone, past or not,
is still pending.  The content hash is not checked when the status is decided.

Both scenarios are guards (existing behaviour); they are pinned black box so a
later change cannot start rewriting or counting a settled candidate.

Every candidate is staged through the public MCP `memory_remember`, so it is a
real candidate with a correct hash; the frontmatter lines the scenario names
are then inserted at the top level.  The hash covers the body only, so the
inserted lines keep the hash correct; variant (f) changes the body on purpose.
"""

from __future__ import annotations

from pathlib import Path

from delete_cascade_support import (
    TARGET_ID,
    Sandbox,
    candidate_body,
    candidate_frontmatter_mapping,
    checks_by_store,
)

#: Fictional titles and bodies; each variant gets its own so that the public
#: candidate list can tell them apart.
VARIANTS = {
    "a": ("Synthetic applied candidate", "A staged note that was applied already."),
    "b": ("Synthetic expiring candidate", "A staged note that carries an expiry time."),
    "c": ("Synthetic expired candidate", "A staged note that has expired already."),
    "d": ("Synthetic lifecycle candidate", "A staged note whose lifecycle ended."),
    "e": ("Synthetic expired staged candidate", "A staged note expired yet staged."),
    "f": ("Synthetic expired stale-hash candidate", "A staged note expired with a stale hash."),
}

PAST = "2020-01-01T00:00:00Z"


def _stage(vault: Sandbox, key: str) -> Path:
    """Stage one Markdown candidate that references the target; return its file."""

    title, body = VARIANTS[key]
    before = {path for path in vault.candidate_files() if path.suffix == ".md"}
    vault.mcp_remember(content=body, title=title, related=[TARGET_ID], privacy="public")
    new = [
        path
        for path in vault.candidate_files()
        if path.suffix == ".md" and path not in before
    ]
    assert len(new) == 1, f"应当新增恰好一份 Markdown 候选（{key}）：{new}"
    path = new[0]
    mapping = candidate_frontmatter_mapping(path)
    assert "status" not in mapping, f"前置条件：候选不应有顶层 status（{key}）：{mapping}"
    for name in ("applied", "expired", "expires_at"):
        assert name not in mapping, f"前置条件：候选不应已有顶层 {name}（{key}）：{mapping}"
    assert mapping.get("lifecycle") == "active", (
        f"前置条件：刚暂存的候选顶层 lifecycle 应为 active（{key}）：{mapping.get('lifecycle')}"
    )
    assert TARGET_ID in (mapping.get("related") or []), (
        f"前置条件：候选应当引用目标（{key}）：{mapping.get('related')}"
    )
    return path


def _add_top_level_lines(path: Path, *lines: str) -> None:
    """Insert frontmatter lines right after the top-level type line."""

    text = path.read_text(encoding="utf-8").split("\n")
    out: list[str] = []
    inserted = False
    for item in text:
        out.append(item)
        if not inserted and item.startswith('type: "candidate"'):
            out.extend(lines)
            inserted = True
    assert inserted, f"没有找到 frontmatter 顶层的 type 行：{path}"
    path.write_text("\n".join(out), encoding="utf-8")


def _set_top_level_lifecycle(path: Path, value: str) -> None:
    """Replace the value of the top-level lifecycle line (metadata is left alone)."""

    text = path.read_text(encoding="utf-8").split("\n")
    hits = [index for index, item in enumerate(text) if item.startswith("lifecycle:")]
    assert len(hits) == 1, f"frontmatter 顶层应当恰好一行 lifecycle：{path}"
    text[hits[0]] = "lifecycle: " + value
    path.write_text("\n".join(text), encoding="utf-8")


def _listed(vault: Sandbox) -> dict[str, dict]:
    run = vault.candidates()
    assert run.rc == 0, f"memfw candidates 失败：{run}"
    entries: dict[str, dict] = {}
    for item in run.json()["candidates"]:
        entries.setdefault(item.get("title"), item)
    return entries


def _candidate_rows(vault: Sandbox):
    run = vault.residue(TARGET_ID)
    assert not run.timed_out, f"residue 没有在限时内返回：{run}"
    report = run.json()
    checks = checks_by_store(report).get("candidates", [])
    assert len(checks) == 1, f"candidates 应当恰好一项检查：{checks}"
    return run, report, checks[0]["rows"]


def test_applied_expires_at_and_expired_markdown_candidates_are_decided_as_the_spec_says(
    vault: Sandbox,
) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: Markdown 候选的 applied、expires_at、expired 判定

    GIVEN three Markdown candidates with a correct hash and `related: [target]`,
    none with an explicit status: (a) top-level `applied: true`; (b) only an
    `expires_at` in the past; (c) top-level `expired: true`.
    WHEN `memfw candidates` runs before the delete, and `memfw candidates` and
    `memfw forget residue` run after it.
    THEN before: (a) is listed as `applied`, (b) as `pending`, (c) is not listed.
    AND after: (a) and (c) are byte-identical and not pending; (b) is marked
    `target-deleted`; the residue candidates rows are marked 1, pending 0.

    Guard: existing behaviour (ruling Q3).
    """

    paths = {key: _stage(vault, key) for key in ("a", "b", "c")}
    _add_top_level_lines(paths["a"], "applied: true")
    _add_top_level_lines(paths["b"], 'expires_at: "' + PAST + '"')
    _add_top_level_lines(paths["c"], "expired: true")
    assert candidate_frontmatter_mapping(paths["a"]).get("applied") is True
    assert "expires_at" in candidate_frontmatter_mapping(paths["b"])
    assert candidate_frontmatter_mapping(paths["c"]).get("expired") is True

    listed = _listed(vault)
    title = {key: VARIANTS[key][0] for key in VARIANTS}
    assert listed.get(title["a"], {}).get("status") == "applied", (
        f"(a) 顶层 applied: true 应显示为 applied：{listed.get(title['a'])}"
    )
    assert listed.get(title["b"], {}).get("status") == "pending", (
        f"(b) 只有 expires_at 仍应显示为 pending：{listed.get(title['b'])}"
    )
    assert title["c"] not in listed, (
        f"(c) expired: true 的候选不应出现在列表中：{listed.get(title['c'])}"
    )

    before = {key: path.read_bytes() for key, path in paths.items()}
    body_b = candidate_body(paths["b"])

    deleted = vault.delete(TARGET_ID)
    assert not deleted.timed_out, f"delete 没有在限时内返回：{deleted}"
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    assert paths["a"].read_bytes() == before["a"], "(a) 已审结（applied）的候选不得被改写"
    assert paths["c"].read_bytes() == before["c"], "(c) 已过期（expired）的候选不得被改写"
    marked = candidate_frontmatter_mapping(paths["b"])
    assert marked.get("status") == "target-deleted", (
        f"(b) 只有 expires_at 的候选按待审处理，应被标为 target-deleted：{marked}"
    )
    assert TARGET_ID in (marked.get("target_deleted") or []), (
        f"(b) target_deleted 应含目标 id：{marked.get('target_deleted')}"
    )
    assert candidate_body(paths["b"]) == body_b, (
        "(b) 标记只改 frontmatter，正文不得改变"
    )

    after = _listed(vault)
    assert after.get(title["a"], {}).get("status") == "applied", (
        f"(a) 删除后仍应为 applied：{after.get(title['a'])}"
    )
    assert after.get(title["b"], {}).get("status") == "target-deleted", (
        f"(b) 删除后应显示为 target-deleted：{after.get(title['b'])}"
    )
    assert title["c"] not in after, f"(c) 删除后仍不应出现在列表中：{after.get(title['c'])}"

    run, report, rows = _candidate_rows(vault)
    assert rows.get("marked") == 1, f"rows.marked 应为 1（只有 (b)）：{rows}"
    assert rows.get("pending") == 0, f"rows.pending 应为 0：{rows}"
    assert rows.get("unreadable") == 0, f"候选都可读，rows.unreadable 应为 0：{rows}"
    assert "candidates" not in report["residue"], (
        f"标记过的候选不算残留：{report['residue']}"
    )


def test_lifecycle_expired_and_expired_over_status_are_settled_and_the_hash_is_not_checked(
    vault: Sandbox,
) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: lifecycle: expired、expired 优先于 status、判状态不校验哈希

    GIVEN three Markdown candidates referencing the target: (d) only a
    top-level `lifecycle: expired` (the staged candidate's own top-level
    `lifecycle: active` is turned into `expired`; nothing else is added); (e) `expired: true` plus `status: staged`;
    (f) `expired: true` with a `content_hash` that no longer matches the body.
    WHEN the target is deleted and `memfw forget residue` runs.
    THEN all three count as `expired`: their bytes are unchanged, none is
    pending, and delete prints no hint that names `candidates`.

    Guard: existing behaviour (r6 review M-3).
    """

    paths = {key: _stage(vault, key) for key in ("d", "e", "f")}
    _set_top_level_lifecycle(paths["d"], "expired")
    _add_top_level_lines(paths["e"], "expired: true", 'status: "staged"')
    _add_top_level_lines(paths["f"], "expired: true")
    with paths["f"].open("a", encoding="utf-8") as handle:
        handle.write("\nA line added after staging, so the hash no longer matches.\n")

    mapping_e = candidate_frontmatter_mapping(paths["e"])
    assert mapping_e.get("expired") is True and mapping_e.get("status") == "staged", (
        f"前置条件：(e) 应同时有 expired: true 与 status: staged：{mapping_e}"
    )
    assert candidate_frontmatter_mapping(paths["d"]).get("lifecycle") == "expired"
    assert candidate_frontmatter_mapping(paths["f"]).get("expired") is True

    before = {key: path.read_bytes() for key, path in paths.items()}

    deleted = vault.delete(TARGET_ID)
    assert not deleted.timed_out, f"delete 没有在限时内返回：{deleted}"
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    assert "candidates" not in deleted.err, (
        f"三条都按 expired 处理，delete 不应输出含 candidates 的提示：{deleted.err!r}"
    )
    for key, path in paths.items():
        assert path.read_bytes() == before[key], f"({key}) 按 expired 处理，文件字节不得改变"

    run, report, rows = _candidate_rows(vault)
    assert rows.get("pending") == 0, f"三条都按 expired 处理，不计 pending：{rows}"
    assert rows.get("marked") == 0, f"三条都未被标记：{rows}"
    assert rows.get("unreadable") == 0, f"候选都可读，rows.unreadable 应为 0：{rows}"
    assert "candidates" not in report["residue"], (
        f"已过期的候选不算残留：{report['residue']}"
    )
