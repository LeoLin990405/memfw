"""An unlistable bm25s build directory must fail closed, not fail open.

Requirement: 删除级联清理派生存储 / residue 检查范围
Audit finding I-1: a bm25s build directory that exists but cannot be listed
was treated as "there is nothing there", so the cascade removed nothing, said
nothing, and residue answered clean: true.

The ruling requires three outcomes to be distinguishable: the directory does
not exist, the directory cannot be read, and the directory is readable.  This
module pins the middle one and, as the audit asks, keeps a readable empty build
directory as the control that must NOT be reported as unreadable.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from delete_cascade_support import (
    TARGET_BODY,
    TARGET_ID,
    Sandbox,
    checks_by_store,
    host_paths_in,
)


def test_an_unlistable_bm25s_build_directory_fails_closed(vault: Sandbox) -> None:
    """Audit I-1 (new behaviour).

    GIVEN the default bm25s data directory of this vault holds a build whose
    docs.json lists the target, and the per-vault directory is mode 0300 so the
    current user cannot list it.
    WHEN the target is deleted and residue runs with no path argument.
    THEN the delete still commits and prints exactly one stderr line naming the
    bm25s store, and residue exits 1 with a bm25s check that carries
    error: unreadable, present: true and residue: true.

    New behaviour: on r1 the cascade removed nothing, printed nothing, and
    residue answered clean: true with bm25s present: false.
    """

    built = vault.build_bm25s()
    assert built.rc == 0, f"bm25s 建库失败：{built}"
    key_dir = Path(built.json()["index_dir"])
    assert vault.bm25s_docs(), f"建库后应当有 docs.json：{key_dir}"

    os.chmod(key_dir, 0o300)
    try:
        deleted = vault.delete(TARGET_ID)
        assert not deleted.timed_out, f"delete 没有在限时内返回：{deleted}"
        assert deleted.rc == 0, f"读不出的 bm25s 目录不得阻止已提交的删除：{deleted}"

        lines = [line for line in deleted.err.splitlines() if line.strip()]
        assert len(lines) == 1, (
            f"级联失败应当恰好打一行 stderr 提示，实际 {len(lines)} 行：{deleted.err!r}"
        )
        assert "bm25s" in lines[0], f"这一行应当点名 bm25s：{lines[0]!r}"
        assert "forget residue" in lines[0], (
            f"这一行应当指向 memfw forget residue：{lines[0]!r}"
        )
        assert TARGET_BODY not in deleted.err, f"提示不得含正文：{deleted.err!r}"
        assert host_paths_in(deleted.err, vault) == [], (
            f"提示不得含主机路径：{deleted.err!r}"
        )

        rc, report = vault.residue_json(TARGET_ID)
        assert rc == 1, f"读不出的构建目录按残留处理，退出码应为 1，实际 {rc}：{report}"
        assert report["clean"] is False, f"clean 应为假：{report}"
        assert "bm25s" in report["residue"], f"residue 列表应含 bm25s：{report['residue']}"

        check = checks_by_store(report)["bm25s"][0]
        assert check.get("error") == "unreadable", (
            f"bm25s 检查应带 error: unreadable：{check}"
        )
        assert check["present"] is True, f"目录存在，present 应为真：{check}"
        assert check["residue"] is True, f"读不出即残留：{check}"
        assert check.get("remedy"), f"残留的 store 应给 remedy：{check}"
    finally:
        os.chmod(key_dir, 0o700)


def test_a_readable_empty_bm25s_build_directory_is_not_unreadable(vault: Sandbox) -> None:
    """Audit I-1 control (guard).

    GIVEN the per-vault bm25s directory holds one readable build directory that
    is empty.
    WHEN the target is deleted and residue runs.
    THEN nothing is reported: no stderr line, exit code 0, clean true, and the
    bm25s check carries no error.

    This is the control the audit asks for: "cannot be listed" must stay
    distinguishable from "there is nothing in it".
    """

    built = vault.build_bm25s()
    assert built.rc == 0, f"bm25s 建库失败：{built}"
    key_dir = Path(built.json()["index_dir"])
    for child in sorted(key_dir.iterdir()):
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    (key_dir / "idx-empty").mkdir()
    assert not vault.bm25s_docs(), "对照场景里不应当再留有 docs.json"

    deleted = vault.delete(TARGET_ID)
    assert not deleted.timed_out, f"delete 没有在限时内返回：{deleted}"
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    assert deleted.err.strip() == "", (
        f"可读的目录不算失败，不应有提示：{deleted.err!r}"
    )

    rc, report = vault.residue_json(TARGET_ID)
    assert rc == 0, f"可读的空构建目录不算残留，退出码应为 0，实际 {rc}：{report}"
    assert report["clean"] is True, f"clean 应为真：{report}"
    check = checks_by_store(report)["bm25s"][0]
    assert check.get("error") is None, f"可读目录不得报 unreadable：{check}"
    assert check["residue"] is False, f"可读的空目录不是残留：{check}"
