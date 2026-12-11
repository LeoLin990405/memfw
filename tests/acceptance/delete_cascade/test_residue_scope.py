"""The extended check scope of memfw forget residue.

Requirement: residue 检查范围
Scenario: 删除后候选残留被检出
Scenario: 不带参数也查默认 catalog 与 bm25s
Scenario: handoff 与 OKF 导出残留被检出
Scenario: residue 不写任何文件

Requirement: 关闭开关回到基线
Scenario: 关闭态 residue 与基线一致
"""

from __future__ import annotations

import json
from pathlib import Path

from delete_cascade_support import (
    REFERENCING_CANDIDATE_BODY,
    REFERENCING_CANDIDATE_TITLE,
    TARGET_ID,
    Sandbox,
    checks_by_store,
    snapshot,
)

#: The synthetic agent session the handoff pack is built from.  The id is a
#: fixed UUID-shaped token; it names no real session.
SESSION_ID = "11111111-1111-4111-8111-111111111111"



def stage_handoff_pack(sandbox: Sandbox) -> Path:
    """Write a handoff pack that mentions the target, through the public CLI.

    The conversation store has no public "create a session" command, so the
    session is put there the way the product does it: a synthetic agent
    transcript under the temp HOME, replayed by memfw history ingest.  The
    pack itself is then printed by memfw handoff and captured into a directory
    the test chooses.
    """

    projects = sandbox.home / ".claude" / "projects" / "-synthetic-project"
    projects.mkdir(parents=True, exist_ok=True)
    turns = [
        {
            "sessionId": SESSION_ID,
            "uuid": "aaaaaaaa-1111-4111-8111-111111111111",
            "parentUuid": None,
            "timestamp": "2026-03-01T10:00:00.000Z",
            "cwd": str(sandbox.outside),
            "message": {
                "role": "user",
                "content": "Please continue the work on mem:" + TARGET_ID + " regarding widgets.",
            },
        },
        {
            "sessionId": SESSION_ID,
            "uuid": "bbbbbbbb-1111-4111-8111-111111111111",
            "parentUuid": "aaaaaaaa-1111-4111-8111-111111111111",
            "timestamp": "2026-03-01T10:00:05.000Z",
            "cwd": str(sandbox.outside),
            "message": {
                "role": "assistant",
                "content": "Acknowledged: " + TARGET_ID + " covers widgets.",
            },
        },
    ]
    transcript = projects / (SESSION_ID + ".jsonl")
    transcript.write_text(
        "".join(json.dumps(turn) + "\n" for turn in turns),
        encoding="utf-8",
    )

    ingest = sandbox.memfw("history", "ingest", "--root", str(sandbox.vault), "claude")
    assert ingest.rc == 0, f"history ingest 失败：{ingest}"

    pack_dir = sandbox.root / "packs"
    pack_dir.mkdir(parents=True, exist_ok=True)
    handoff = sandbox.memfw(
        "handoff",
        "claude",
        SESSION_ID,
        "--format",
        "json",
        "--no-git",
        "--root",
        str(sandbox.vault),
    )
    assert handoff.rc == 0, f"handoff 失败：{handoff}"
    assert TARGET_ID in handoff.out, (
        f"handoff 包应当提到目标记忆：{handoff.out[:2000]}"
    )
    pack = pack_dir / "pack.json"
    pack.write_text(handoff.out, encoding="utf-8")
    return pack_dir


def test_a_pending_candidate_is_reported_as_residue_after_the_switch_is_turned_on(vault: Sandbox) -> None:
    """Requirement: residue 检查范围
    Scenario: 删除后候选残留被检出

    GIVEN a vault with the cascade switched off, where the target is deleted
    while a candidate whose related list names it stays pending; the switch is
    then turned back on.
    WHEN memfw forget residue runs with no arguments.
    THEN it exits 1, names candidates as residue, counts exactly one pending
    candidate and gives the documented remedy.

    New behaviour: the baseline never inspects _candidates at all.
    """

    vault.mcp_remember(
        content=REFERENCING_CANDIDATE_BODY,
        title=REFERENCING_CANDIDATE_TITLE,
        related=[TARGET_ID],
        privacy="public",
    )
    vault.set_cascade(False)
    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    assert vault.candidate_by_title(REFERENCING_CANDIDATE_TITLE)["status"] == "pending", (
        "关闭态下候选不应被标记（这是本场景的前提）"
    )
    vault.set_cascade(True)

    rc, report = vault.residue_json(TARGET_ID)

    assert rc == 1, f"应当以 1（有残留）退出：{rc}；报告：{report}"
    assert "candidates" in report["residue"], (
        f"residue 列表应含 candidates：{report['residue']}"
    )
    grouped = checks_by_store(report)
    assert "candidates" in grouped, f"residue 没有检查 candidates：{sorted(grouped)}"
    check = grouped["candidates"][0]
    assert check["residue"] is True, f"candidates 应报告残留：{check}"
    assert check["rows"]["pending"] == 1, (
        f"应当恰好 1 条待审候选引用目标：{check}"
    )
    assert check.get("remedy") == "review or reject the candidates that reference the memory", (
        f"candidates 的 remedy 应按规格给出：{check}"
    )


def test_the_default_catalog_and_bm25s_are_checked_without_arguments(built_vault: Sandbox) -> None:
    """Requirement: residue 检查范围
    Scenario: 不带参数也查默认 catalog 与 bm25s

    GIVEN the default catalog and bm25s stores built while the cascade is
    switched off, and the target deleted in that state; the switch is then
    turned back on.
    WHEN memfw forget residue runs with no path arguments at all.
    THEN it exits 1 and names both catalog and bm25s as residue.

    New behaviour: the baseline only ever checks the related projection by
    default, so neither store appears in its report.
    """

    built_vault.set_cascade(False)
    built_vault.build_catalog()
    built_vault.build_bm25s()
    deleted = built_vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    built_vault.set_cascade(True)

    rc, report = built_vault.residue_json(TARGET_ID)

    assert rc == 1, f"应当以 1（有残留）退出：{rc}；报告：{report}"
    for store in ("catalog", "bm25s"):
        assert store in report["residue"], (
            f"不带参数时 {store} 应被自动检查并报残留：{report['residue']}"
        )
        grouped = checks_by_store(report)
        assert store in grouped, f"checks 里应出现 {store}：{sorted(grouped)}"
        assert any(check["residue"] is True for check in grouped[store])
        assert any(check.get("origin") == "default" for check in grouped[store]), (
            f"{store} 的默认位置检查应带 origin=default：{grouped[store]}"
        )


def test_handoff_and_okf_export_residue_is_detected_and_can_be_remedied(built_vault: Sandbox) -> None:
    """Requirement: residue 检查范围
    Scenario: handoff 与 OKF 导出残留被检出

    GIVEN a handoff pack that mentions the target and one OKF export, both
    produced before the target is deleted.
    WHEN residue runs with --handoff-dir and --okf-export after the delete.
    THEN it exits 1 and names handoff and okf_export; and once the pack is
    deleted and the export is redone into a fresh directory, checking that
    fresh directory no longer reports either store.

    New behaviour: the baseline has neither parameter.
    """

    pack_dir = stage_handoff_pack(built_vault)
    okf_dir = built_vault.root / "okf-old"
    export = built_vault.memfw("okf", "export", str(okf_dir), "-r", str(built_vault.vault))
    assert export.rc == 0, f"okf export 失败：{export}"

    deleted = built_vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    run = built_vault.residue(
        TARGET_ID,
        "--handoff-dir",
        str(pack_dir),
        "--okf-export",
        str(okf_dir),
    )

    assert run.rc == 1, f"应当以 1（有残留）退出，实际 {run.rc}：{run}"
    report = run.json()
    for store in ("handoff", "okf_export"):
        assert store in report["residue"], (
            f"residue 列表应含 {store}：{report['residue']}"
        )
    grouped = checks_by_store(report)
    assert grouped["handoff"][0]["remedy"] == "delete the handoff packs that carry the memory", (
        f"handoff 的 remedy 应按规格给出：{grouped['handoff'][0]}"
    )
    assert grouped["okf_export"][0]["remedy"] == "re-run memfw okf export to a fresh directory", (
        f"okf_export 的 remedy 应按规格给出：{grouped['okf_export'][0]}"
    )

    # The remedy: drop the pack, export again into a fresh directory.
    for path in pack_dir.iterdir():
        path.unlink()
    fresh = built_vault.root / "okf-fresh"
    reexport = built_vault.memfw("okf", "export", str(fresh), "-r", str(built_vault.vault))
    assert reexport.rc == 0, f"重新导出失败：{reexport}"

    run2 = built_vault.residue(
        TARGET_ID,
        "--handoff-dir",
        str(pack_dir),
        "--okf-export",
        str(fresh),
    )
    report2 = run2.json()
    assert "handoff" not in report2["residue"], (
        f"删掉 handoff 包后不应再有 handoff 残留：{report2}"
    )
    assert "okf_export" not in report2["residue"], (
        f"导出到新目录后不应再有 okf_export 残留：{report2}"
    )
    assert run2.rc == 0, f"按 remedy 处理后应当干净退出，实际 {run2.rc}：{report2}"


def test_residue_writes_no_files(built_vault: Sandbox) -> None:
    """Requirement: residue 检查范围
    Scenario: residue 不写任何文件

    GIVEN a vault whose derived stores still carry the target, because the
    delete happened with the cascade switched off.
    WHEN residue runs on it, with the vault and the derived stores made
    read-only.
    THEN the command still produces a report and no file under the vault, the
    bm25s data directory or the cache root changes name, size or mtime.

    Guard: the baseline residue is already read-only, and the same assertion
    holds there (its exit code is 1 because the stores still carry the id).
    """

    built_vault.set_cascade(False)
    deleted = built_vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    built_vault.set_cascade(True)

    roots = [built_vault.vault, built_vault.home / ".local" / "share" / "memfw"]
    before = {str(root): snapshot(root) for root in roots}
    _make_read_only(roots)
    try:
        run = built_vault.residue(TARGET_ID)
    finally:
        _make_writable(roots)
    after = {str(root): snapshot(root) for root in roots}

    assert run.rc in (0, 1), (
        f"只读目录下 residue 仍应正常给出报告（0 或 1），实际 {run.rc}：{run}"
    )
    assert run.out.strip().startswith("{"), f"residue 应当输出 JSON：{run.out[:800]}"
    assert before == after, (
        "residue 不得写任何文件（含 SQLite 旁路文件）；差异："
        + _diff(before, after)
    )


def test_residue_with_the_new_parameters_writes_no_files(built_vault: Sandbox) -> None:
    """Requirement: residue 检查范围
    Scenario: residue 不写任何文件

    The same read-only guarantee, exercised through the three new explicit
    parameters.  New behaviour: the baseline rejects those parameters with a
    usage error, so it cannot produce a report at all.
    """

    pack_dir = stage_handoff_pack(built_vault)
    okf_dir = built_vault.root / "okf"
    export = built_vault.memfw("okf", "export", str(okf_dir), "-r", str(built_vault.vault))
    assert export.rc == 0, f"okf export 失败：{export}"

    # Delete with the cascade off so the derived stores still carry the id and
    # residue has real work to do on a read-only tree.
    built_vault.set_cascade(False)
    deleted = built_vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    built_vault.set_cascade(True)

    roots = [built_vault.vault, built_vault.home / ".local" / "share" / "memfw"]
    before = {str(root): snapshot(root) for root in roots}
    _make_read_only(roots)
    try:
        run = built_vault.residue(
            TARGET_ID,
            "--handoff-dir",
            str(pack_dir),
            "--okf-export",
            str(okf_dir),
        )
    finally:
        _make_writable(roots)
    after = {str(root): snapshot(root) for root in roots}

    assert run.rc in (0, 1), (
        f"只读目录下带新参数的 residue 仍应给出报告（0 或 1），实际 {run.rc}：{run}"
    )
    assert run.out.strip().startswith("{"), f"residue 应当输出 JSON：{run.out[:800]}"
    assert before == after, (
        "带新参数的 residue 不得写任何文件；差异：" + _diff(before, after)
    )


def test_the_new_parameters_are_refused_when_the_switch_is_off(built_vault: Sandbox) -> None:
    """Requirement: residue 检查范围
    Scenario: 关闭态 residue 与基线一致

    With delete.cascade_derived false, the three new parameters must be
    refused as a usage error (exit 2) and the report must stay baseline
    shaped.  New behaviour: the baseline has no such parameters, so it also
    answers with a usage error -- but for the different reason that the
    option does not exist; here the option exists and is refused by the
    switch, and the error text says so.
    """

    built_vault.set_cascade(False)

    for flag in ("--worker-state", "--handoff-dir", "--okf-export"):
        run = built_vault.residue(TARGET_ID, flag, str(built_vault.root / "nowhere"))
        assert run.rc == 2, (
            f"关闭态下 {flag} 应以用法错误（2）拒绝，实际 {run.rc}：{run}"
        )
        combined = run.out + run.err
        assert "cascade_derived" in combined, (
            f"拒绝理由应当点名开关：{combined[:800]}"
        )

    rc, report = built_vault.residue_json(TARGET_ID)
    assert {check["store"] for check in report["checks"]} == {
        "index",
        "related",
        "corroboration",
        "usage",
        "vault",
    }, f"关闭态的检查集合应与基线一致：{report}"
    assert all("origin" not in check for check in report["checks"]), (
        f"关闭态不应出现 origin 字段：{report}"
    )


def _make_read_only(roots: list[Path]) -> None:
    for root in roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*"), reverse=True):
            path.chmod(path.stat().st_mode & ~0o222)
        root.chmod(root.stat().st_mode & ~0o222)


def _make_writable(roots: list[Path]) -> None:
    for root in roots:
        if not root.exists():
            continue
        root.chmod(root.stat().st_mode | 0o200)
        for path in root.rglob("*"):
            path.chmod(path.stat().st_mode | 0o200)


def _diff(before: dict[str, dict[str, tuple[int, int]]], after: dict[str, dict[str, tuple[int, int]]]) -> str:
    lines: list[str] = []
    for root in sorted(set(before) | set(after)):
        left = before.get(root, {})
        right = after.get(root, {})
        for name in sorted(set(left) | set(right)):
            if left.get(name) != right.get(name):
                lines.append(f"  {root}/{name}: {left.get(name)} -> {right.get(name)}")
    return "\n".join(lines) if lines else "  (无)"
