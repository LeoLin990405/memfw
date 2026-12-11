"""A leftover bm25s temporary directory is reported, never cleaned.

Requirement: residue 检查范围
Scenario: 构建中断留下的 .tmp-* 目录被报告且不被清理

Ruling 2026-12-08 M-2: a build that was interrupted leaves a .tmp-* directory
next to the idx-* builds.  Residue has to check those directories and report
them; neither delete nor residue may remove them.
"""

from __future__ import annotations

import json
from pathlib import Path

from delete_cascade_support import (
    CONTROL_ID,
    TARGET_ID,
    Sandbox,
    checks_by_store,
)


def _leftover_tmp_directory(
    vault: Sandbox,
    listed_ids: list[str] | None,
) -> tuple[Path, dict[str, bytes]]:
    """A real bm25s build plus one .tmp-* directory beside it."""

    built = vault.build_bm25s()
    assert built.rc == 0, f"bm25s 建库失败：{built}"
    key_dir = Path(built.json()["index_dir"])
    leftover = key_dir / ".tmp-acceptance0001"
    leftover.mkdir()
    if listed_ids is not None:
        (leftover / "docs.json").write_text(
            json.dumps({"ids": listed_ids}),
            encoding="utf-8",
        )
    before = {
        str(path.relative_to(leftover)): path.read_bytes()
        for path in sorted(leftover.rglob("*"))
        if path.is_file()
    }
    return leftover, before


def _delete_and_residue(vault: Sandbox, leftover: Path, before: dict[str, bytes]):
    """Delete the target, run residue, and prove the leftover survived."""

    deleted = vault.delete(TARGET_ID)
    assert not deleted.timed_out, f"delete 没有在限时内返回：{deleted}"
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    run = vault.residue(TARGET_ID)
    assert leftover.is_dir(), f".tmp-* 目录不得被删除：{leftover}"
    after = {
        str(path.relative_to(leftover)): path.read_bytes()
        for path in sorted(leftover.rglob("*"))
        if path.is_file()
    }
    assert after == before, f".tmp-* 目录的内容不得改变：{before} -> {after}"
    return deleted, run


def _bm25s_checks(report) -> list[dict]:
    checks = checks_by_store(report).get("bm25s", [])
    assert checks, f"residue 应当检查 bm25s：{report}"
    return checks


def test_a_leftover_tmp_directory_that_lists_the_target_is_reported(
    vault: Sandbox,
) -> None:
    """Requirement: residue 检查范围
    Scenario: 构建中断留下的 .tmp-* 目录被报告且不被清理

    GIVEN a .tmp-* directory whose docs.json lists the target (variant A).
    WHEN the target is deleted and residue runs.
    THEN residue exits 1 with bm25s in the residue list and a reported check
    that carries a remedy, and the directory survives byte for byte.

    New behaviour: on r2 only idx-* builds were looked at, so residue answered
    clean: true while the leftover still listed the deleted memory.
    """

    leftover, before = _leftover_tmp_directory(vault, [TARGET_ID, CONTROL_ID])
    _deleted, run = _delete_and_residue(vault, leftover, before)

    assert run.rc == 1, f"列出目标的临时目录是残留，退出码应为 1，实际 {run.rc}：{run.out[:800]}"
    report = run.json()
    assert report["clean"] is False, f"clean 应为假：{report}"
    assert "bm25s" in report["residue"], f"residue 列表应含 bm25s：{report['residue']}"
    reported = [check for check in _bm25s_checks(report) if check["residue"] is True]
    assert reported, f"应当有一项 bm25s 检查报残留：{_bm25s_checks(report)}"
    assert any(
        "tmp" in check.get("remedy", "").lower()
        or "temporary" in check.get("remedy", "").lower()
        for check in reported
    ), f"残留项的 remedy 应当指向临时目录：{reported}"


def test_a_leftover_tmp_directory_without_a_manifest_is_reported_unreadable(
    vault: Sandbox,
) -> None:
    """Requirement: residue 检查范围
    Scenario: 构建中断留下的 .tmp-* 目录被报告且不被清理

    GIVEN a .tmp-* directory with no docs.json at all (variant B).
    WHEN the target is deleted and residue runs.
    THEN residue exits 1 with an unreadable bm25s check that carries a remedy,
    and the directory survives.

    New behaviour: on r2 the directory was not looked at, so residue answered
    clean: true.
    """

    leftover, before = _leftover_tmp_directory(vault, None)
    _deleted, run = _delete_and_residue(vault, leftover, before)

    assert run.rc == 1, f"读不出的临时目录是残留，退出码应为 1，实际 {run.rc}：{run.out[:800]}"
    report = run.json()
    assert report["clean"] is False, f"clean 应为假：{report}"
    assert "bm25s" in report["residue"], f"residue 列表应含 bm25s：{report['residue']}"
    unreadable = [
        check
        for check in _bm25s_checks(report)
        if check.get("error") == "unreadable" and check["residue"] is True
    ]
    assert unreadable, f"应当有一项 unreadable 的 bm25s 检查：{_bm25s_checks(report)}"
    assert all(check.get("remedy") for check in unreadable), (
        f"残留项应给 remedy：{unreadable}"
    )


def test_a_leftover_tmp_directory_that_lists_only_the_control_is_not_residue(
    vault: Sandbox,
) -> None:
    """Requirement: residue 检查范围
    Scenario: 构建中断留下的 .tmp-* 目录被报告且不被清理

    GIVEN a .tmp-* directory whose docs.json lists only the control memory
    (variant C).
    WHEN the target is deleted and residue runs.
    THEN the directory is still checked: while a .tmp-* directory sits in the
    key directory, no bm25s check may report that key directory as a missing
    build (present: false).  It is not residue either: exit code 0, and the
    directory survives.

    New behaviour: on r2 the directory was not looked at at all, so the only
    bm25s check was a present: false placeholder for the key directory.
    """

    leftover, before = _leftover_tmp_directory(vault, [CONTROL_ID])
    _deleted, run = _delete_and_residue(vault, leftover, before)

    assert run.rc == 0, f"只列出对照的临时目录不是残留，退出码应为 0，实际 {run.rc}：{run.out[:800]}"
    report = run.json()
    assert report["clean"] is True, f"clean 应为真：{report}"
    checks = _bm25s_checks(report)
    assert all(check["residue"] is False for check in checks), (
        f"不应当有 bm25s 残留：{checks}"
    )
    assert not any(check.get("present") is False for check in checks), (
        f"临时目录确实存在，不得被报成缺失的构建占位：{checks}"
    )
