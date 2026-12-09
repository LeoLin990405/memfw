"""A leftover bm25s .tmp-* directory under another vault key.

Requirement: vault key 使用规范化后的真实路径（仅开关开启）
Scenario: 其他 key 下的 .tmp-* 目录报 other_key，给出先确认再删除的步骤

The other key is made by a byte copy of this vault (the `cp -R` copy the
spec's known issues name), built with the public bm25s adapter, so the key
directory is written by the product itself.  The `.tmp-*` directory stands in
for an interrupted build, the same way `test_bm25s_tmp_dirs.py` makes one for
this vault's own key.
"""

from __future__ import annotations

import json
from pathlib import Path

from delete_cascade_support import (
    CONTROL_ID,
    TARGET_ID,
    Sandbox,
)
from other_key_support import canonical_key, copy_vault, other_key_checks

TMP_NAME = ".tmp-acceptance0002"
STEPS = (
    "make sure no bm25s build is running",
    "delete that directory",
    "run forget residue again",
)


def _tree(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_an_other_key_tmp_directory_is_reported_with_the_confirm_then_delete_steps(
    vault: Sandbox,
) -> None:
    """Requirement: vault key 使用规范化后的真实路径（仅开关开启）
    Scenario: 其他 key 下的 .tmp-* 目录报 other_key，给出先确认再删除的步骤

    GIVEN the bm25s data directory of another key holds a `.tmp-<random>`
    directory whose docs.json lists the target.
    WHEN the switch is on, the target is deleted in this vault and residue runs.
    THEN the directory is not deleted; residue has an item with
    `origin: other_key`, `residue: true` and
    `detail: vault key <key>, bm25s temporary directory .tmp-<random>`, whose
    remedy contains "make sure no bm25s build is running", "delete that
    directory" and "run forget residue again" in that order, and does not
    contain "make it readable".
    """

    other = copy_vault(vault.vault, vault.root / "other-vault")
    built = vault.bm25s("build", "--vault", str(other))
    assert built.rc == 0, f"另一个 vault 的 bm25s 建库失败：{built}"
    key_dir = Path(built.json()["index_dir"])
    key = key_dir.name
    assert key != canonical_key(vault.vault), (
        f"前置条件：另一个 vault 的 key 必须与本 vault 的规范 key 不同：{key}"
    )
    leftover = key_dir / TMP_NAME
    leftover.mkdir()
    (leftover / "docs.json").write_text(
        json.dumps({"ids": [TARGET_ID, CONTROL_ID]}), encoding="utf-8"
    )
    before = _tree(leftover)

    deleted = vault.delete(TARGET_ID)
    assert not deleted.timed_out, f"delete 没有在限时内返回：{deleted}"
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    assert "Traceback" not in deleted.err, f"delete 不得输出 Traceback：{deleted.err!r}"
    assert leftover.is_dir(), f"其他 key 下的 .tmp-* 目录不得被删除：{leftover}"

    run = vault.residue(TARGET_ID)
    assert not run.timed_out, f"residue 没有在限时内返回：{run}"
    assert leftover.is_dir(), f"residue 不得删除 .tmp-* 目录：{leftover}"
    assert _tree(leftover) == before, ".tmp-* 目录的内容不得改变"
    assert run.rc == 1, f"其他 key 的临时目录列出目标，residue 应以 1 退出，实际 {run.rc}：{run.out[:800]}"
    report = run.json()
    detail = "vault key " + key + ", bm25s temporary directory " + TMP_NAME
    matching = [check for check in other_key_checks(report) if check.get("detail") == detail]
    assert len(matching) == 1, (
        f"应当恰好一项 detail 为 {detail!r} 的 other_key 项：{other_key_checks(report)}"
    )
    check = matching[0]
    assert check["store"] == "bm25s", f"该项应属于 bm25s：{check}"
    assert check["residue"] is True, f"列出目标即残留：{check}"
    remedy = check.get("remedy", "")
    positions = [remedy.find(step) for step in STEPS]
    assert all(pos >= 0 for pos in positions), f"remedy 应含三步：{remedy!r}"
    assert positions == sorted(positions), f"三步应按先确认、再删除、再重跑的顺序：{remedy!r}"
    assert "make it readable" not in remedy, f"临时目录的 remedy 不得用 make it readable：{remedy!r}"
