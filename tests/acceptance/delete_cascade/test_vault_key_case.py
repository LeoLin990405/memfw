"""A vault path that differs only in case must not leave a build behind.

Requirement: vault key 使用规范化后的真实路径
Scenario: 不同大小写写法的 vault 得到同一 key

Ruling 2026-12-08 M-3 with supplement 1: the vault key is computed from the
normalised real path of the vault directory, on a case-insensitive filesystem
that means the spelling on disk.  A build written under another spelling must
still be found by the cascade and by residue.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from delete_cascade_support import (
    TARGET_ID,
    Sandbox,
    checks_by_store,
)

#: The name the vault directory really has on disk.
REAL_NAME = "CaseVault"


def _filesystem_is_case_insensitive(root: Path) -> bool:
    probe = root / "CaseProbe"
    probe.mkdir()
    try:
        return (root / "caseprobe").is_dir() and (root / "CASEPROBE").is_dir()
    finally:
        probe.rmdir()


def test_a_bm25s_build_written_under_a_differently_cased_vault_path_is_removed(
    sandbox: Sandbox,
) -> None:
    """Requirement: vault key 使用规范化后的真实路径
    Scenario: 不同大小写写法的 vault 得到同一 key

    GIVEN a vault whose directory is really named CaseVault, and a bm25s build
    written with the path spelled in lower case.
    WHEN the target is deleted with the real spelling and residue runs with the
    path spelled in upper case.
    THEN the build that listed the target is gone, residue reports no bm25s
    residue, and only one vault key directory exists.

    New behaviour: on r2 the two spellings produced two keys, so the build was
    never looked at and survived the delete while residue answered clean.
    """

    sandbox.vault = sandbox.root / REAL_NAME
    assert sandbox.init_vault().rc == 0, "vault 初始化失败"
    sandbox.add_target_and_control()
    if not _filesystem_is_case_insensitive(sandbox.root):
        pytest.skip("文件系统大小写敏感，本场景只在大小写不敏感的文件系统上有意义")

    built = sandbox.bm25s("build", "--vault", str(sandbox.root / REAL_NAME.lower()))
    assert built.rc == 0, f"bm25s 建库失败：{built}"
    docs = sandbox.bm25s_docs()
    assert len(docs) == 1, f"应当恰好一个构建目录：{docs}"
    listed = json.loads(docs[0].read_text(encoding="utf-8")).get("ids", [])
    assert TARGET_ID in listed, f"前置条件：构建应当列出目标：{listed}"
    key_dirs_before = sorted(path.name for path in sandbox.bm25s_root().iterdir())

    deleted = sandbox.delete(TARGET_ID)
    assert not deleted.timed_out, f"delete 没有在限时内返回：{deleted}"
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    assert sandbox.bm25s_docs() == [], (
        f"列出过目标的构建应当整份删除：{sandbox.bm25s_docs()}"
    )

    run = sandbox.memfw(
        "forget",
        "residue",
        TARGET_ID,
        "-r",
        str(sandbox.root / REAL_NAME.upper()),
    )
    assert run.rc == 0, f"没有残留时退出码应为 0，实际 {run.rc}：{run.out[:800]}"
    report = run.json()
    assert report["clean"] is True, f"clean 应为真：{report}"
    bm25s_checks = checks_by_store(report).get("bm25s", [])
    assert bm25s_checks, f"residue 应当检查 bm25s：{report}"
    assert all(check["residue"] is False for check in bm25s_checks), (
        f"bm25s 不应有残留：{bm25s_checks}"
    )

    key_dirs_after = sorted(path.name for path in sandbox.bm25s_root().iterdir())
    assert key_dirs_after == key_dirs_before, (
        f"同一目录的两种写法应当只有一个 vault key：{key_dirs_before} -> {key_dirs_after}"
    )
    assert len(key_dirs_after) == 1, f"应当只有一个 vault key 目录：{key_dirs_after}"
