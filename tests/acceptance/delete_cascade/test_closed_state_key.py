"""With the switch off, the vault key is the baseline key.

Requirement: vault key 使用规范化后的真实路径（仅开关开启）
Scenario: 开关关闭时 key 与基线相同

This is the golden (rollback) comparison, not a red-green case: it must be green
on the baseline and on the delivery commit alike.  The comparison is against
closed-state-key-golden.json, which was produced by running
closed_state_key_capture.py on the baseline commit.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from closed_state_key_capture import capture_closed_state_key
from delete_cascade_support import (
    Sandbox,
    create_usage_db,
    require_case_insensitive_filesystem,
)

GOLDEN = Path(__file__).with_name("closed-state-key-golden.json")

#: Why the two capture tests need a case-insensitive volume.  The capture
#: creates the vault as MemVault and gives every command the spelling MEMVAULT;
#: the golden was recorded on such a volume, where both spellings name one
#: directory.  On a case-sensitive volume MEMVAULT names no directory, so every
#: command would refuse it as "Not a memfw vault" and the scenario (which key a
#: non-canonical spelling yields with the switch off) cannot be set up at all.
CASE_PRECONDITION = "捕获用 MEMVAULT 指代磁盘上的 MemVault，本场景只在大小写不敏感的文件系统上有意义"


def _differences(expected: Any, actual: Any, path: str = "") -> list[str]:
    """Every leaf where the two captures differ, as readable lines."""

    if isinstance(expected, dict) and isinstance(actual, dict):
        lines: list[str] = []
        for key in sorted(set(expected) | set(actual)):
            child = f"{path}.{key}" if path else str(key)
            lines.extend(_differences(expected.get(key), actual.get(key), child))
        return lines
    if isinstance(expected, list) and isinstance(actual, list):
        lines = []
        for index in range(max(len(expected), len(actual))):
            left = expected[index] if index < len(expected) else None
            right = actual[index] if index < len(actual) else None
            lines.extend(_differences(left, right, f"{path}[{index}]"))
        return lines
    if expected == actual:
        return []
    return [
        f"{path}\n  基线: {json.dumps(expected, ensure_ascii=False)}"
        f"\n  本次: {json.dumps(actual, ensure_ascii=False)}"
    ]


def test_the_closed_state_key_capture_is_stable_within_one_ref(tmp_path: Path) -> None:
    """Requirement: vault key 使用规范化后的真实路径（仅开关开启）
    Scenario: 开关关闭时 key 与基线相同

    Two independent sandboxes on the same commit must produce the same capture.
    This is what makes the golden comparison meaningful: it shows that
    everything the capture leaves out really is volatile, and that nothing else
    moves between two runs of the same code.
    """

    require_case_insensitive_filesystem(tmp_path, CASE_PRECONDITION)
    first = capture_closed_state_key(Sandbox(tmp_path / "one"))
    second = capture_closed_state_key(Sandbox(tmp_path / "two"))

    lines = _differences(first, second)
    assert not lines, "同一提交上两次独立捕获应当完全一致；差异：\n" + "\n".join(lines)


def test_the_closed_state_key_matches_the_baseline_golden(sandbox: Sandbox) -> None:
    """Requirement: vault key 使用规范化后的真实路径（仅开关开启）
    Scenario: 开关关闭时 key 与基线相同

    GIVEN a vault whose directory is really named MemVault and
    delete.cascade_derived false, with every command given the spelling
    MEMVAULT.
    WHEN the derived stores are built, the target is deleted and residue runs.
    THEN the key the stores are written under follows the same path spelling as
    on the baseline, one key names the bm25s directory and both projections,
    the stdout, stderr and exit codes of every step equal the baseline golden,
    and no derived-store registry directory exists.
    """

    require_case_insensitive_filesystem(sandbox.root, CASE_PRECONDITION)
    assert GOLDEN.is_file(), (
        f"缺少金样文件 {GOLDEN}；在基线提交上运行 closed_state_key_capture.py 生成它"
    )
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    capture = capture_closed_state_key(sandbox)

    assert capture["derived_dir_exists"] is False, (
        f"关闭态下不得写派生库登记目录：{capture['derived_dir_exists']}"
    )

    lines = _differences(golden, capture)
    assert not lines, "关闭态 vault key 与基线金样不一致：\n" + "\n".join(lines)


def test_the_key_of_a_canonically_spelled_vault_is_the_baseline_key(vault: Sandbox) -> None:
    """Requirement: vault key 使用规范化后的真实路径（仅开关开启）
    Scenario: 规范写法的 key 与基线相同

    GIVEN a vault whose path is given in its canonical spelling (no symlink on
    the way, the case that is on disk), with the switch left at its default.
    WHEN the corroboration and usage projections and the bm25s build are written.
    THEN all three are named by sha256 of the real path of the vault, which is
    exactly the key the baseline rule computes for that path, and there is no
    second key directory.

    Guard: true on the baseline, where the switch does not exist at all.
    """

    corroboration = vault.corroboration_path()
    key = corroboration.name.split(".")[0]
    expected = hashlib.sha256(os.path.realpath(str(vault.vault)).encode()).hexdigest()[:24]
    assert key == expected, f"规范写法下 key 应当与基线规则一致：{key} != {expected}"

    create_usage_db(vault.usage_path(corroboration))
    built = vault.bm25s("build", "--vault", str(vault.vault))
    assert built.rc == 0, f"bm25s 建库失败：{built}"

    cache = vault.home / ".local" / "share" / "memfw"
    assert sorted(path.name for path in (cache / "adapters" / "bm25s").iterdir()) == [key], (
        "bm25s 目录下应当只有这一个 vault key 目录"
    )
    assert sorted(path.name for path in (cache / "corroboration").iterdir()) == [
        key + ".sqlite3"
    ], "corroboration 投影文件名应当由同一个 key 决定"
    assert sorted(path.name for path in (cache / "usage").iterdir()) == [key + ".sqlite3"], (
        "usage 投影文件名应当由同一个 key 决定"
    )
