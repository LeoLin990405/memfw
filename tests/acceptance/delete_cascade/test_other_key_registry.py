"""Registries of another vault key: a gone file, and a backup that still lists stores.

Requirement: vault key 使用规范化后的真实路径（仅开关开启）
Scenario: 其他 key 下读不出时报 other_key + unverified
Ruling: G3 r5 复审 I-1 与 M-3（规划方裁定，2026-12-08）

Two cases the r5 review ruled on, both about the registry files of another
vault key.  The fixtures use a byte copy of this vault (the `cp -R` copy the
spec's known issues name), so the other key's registry is written by the public
build command itself; nothing here fabricates a key or a registry.

The spec has no scenario for either state yet: the r5 review ruled that the
spec has to gain a sentence for I-1 and one for M-3, and that has not been
synced.  The `Scenario:` line of each case therefore names the closest
existing scenario (the other-key read-failure family) only so that spec-trace
can place the two cases; the acceptance criterion of each case is its
`Ruling:` line, and the report raises the missing spec sentence as a QUESTION.
"""

from __future__ import annotations

import json

from delete_cascade_support import (
    TARGET_ID,
    Sandbox,
    count_rows,
    sha256_tree,
)
from other_key_support import (
    LISTS_REMEDY,
    REGISTRY_FORMAT,
    build_external_related,
    canonical_key,
    copy_vault,
    one_warning_line,
    other_key_checks,
)

TARGET_ROWS = "SELECT COUNT(*) FROM related_items WHERE source = 'memory' AND id = ?"


def test_an_other_key_registry_entry_whose_file_is_gone_is_not_reported_as_unverified(
    vault: Sandbox,
) -> None:
    """Requirement: vault key 使用规范化后的真实路径（仅开关开启）
    Scenario: 其他 key 下读不出时报 other_key + unverified
    Ruling: G3 r5 复审 I-1

    GIVEN a byte copy of this vault whose related projection was built into two
    registered external files, and one of those two files is then removed, so
    the other key's registry lists one store that exists and one that is gone.
    WHEN the target is deleted in this vault and residue runs.
    THEN the store that still exists and lists the memory is reported as exactly
    one other_key item, the entry whose file is gone counts as "there is no such
    store" (no unverified item, no stderr summary line), and delete's one warning
    line still names related because of the store that does exist.

    The read layer the spec pins maps ENOENT to "does not exist, not a failure",
    and the r5 review ruled that this holds for stores registered under another
    key as well.  Measured on r5 tip d86ba6d: the gone entry is reported as
    other_key + unverified + os_error, which is the defect this case pins.

    Note the direction: the cited scenario pins that an other-key store which
    cannot be read IS reported as unverified; this case pins that an entry
    whose file no longer exists is NOT (ruling I-1).  The spec has no scenario
    for that state yet.
    """

    other = copy_vault(vault.vault, vault.root / "other-vault")
    first = build_external_related(
        vault, other, vault.root / "outside-a" / "a.sqlite"
    )
    second = build_external_related(
        vault, other, vault.root / "outside-b" / "b.sqlite"
    )
    registry = vault.registry_file()
    key = registry.name.split(".")[0]
    assert key != canonical_key(vault.vault), (
        f"前置条件：另一个 vault 的 key 必须与本 vault 的规范 key 不同：{key}"
    )
    payload = json.loads(registry.read_text(encoding="utf-8"))
    assert sorted(payload["stores"]["related"]) == sorted([str(first), str(second)]), (
        f"前置条件：登记表应当列出两个外部库：{payload}"
    )
    assert count_rows(first, TARGET_ROWS, (TARGET_ID,)) == 1, (
        "前置条件：仍然存在的库应当列出目标"
    )
    first_before = sha256_tree(first)
    second.unlink()
    assert not second.exists(), "前置条件：第二个库文件应当已经不存在"

    deleted = vault.delete(TARGET_ID)
    run = vault.residue(TARGET_ID)
    assert run.rc == 1, (
        f"仍然存在的其他 key 库列出目标，residue 应以 1 退出，实际 {run.rc}：{run.out[:800]}"
    )
    report = run.json()
    checks = other_key_checks(report, "related")
    failed = [check for check in checks if check.get("error")]
    assert failed == [], (
        "文件已不存在的登记条目必须按「没有这个库」处理，不得报 unverified："
        f"{failed}"
    )
    assert len(checks) == 1, (
        f"只应当有一项 other_key related（存在且列出目标的那个库）：{checks}"
    )
    check = checks[0]
    assert check["detail"] == "vault key " + key, f"detail 应点名另一个 key：{check}"
    assert check["residue"] is True, f"列出目标即残留：{check}"
    assert check["remedy"] == LISTS_REMEDY, (
        f"该项应带规格钉死的 remedy：{check['remedy']!r}"
    )
    assert run.err.strip() == "", (
        f"没有读取失败时 residue 的 stderr 必须为空：{run.err!r}"
    )
    assert sha256_tree(first) == first_before, "无法确认归属的其他 key 库不得被改动"
    line = one_warning_line(deleted, vault)
    assert "related" in line, f"delete 的提示应点名 related：{line!r}"


def test_an_other_key_registry_backup_is_scanned_like_the_registry(
    vault: Sandbox,
) -> None:
    """Requirement: vault key 使用规范化后的真实路径（仅开关开启）
    Scenario: 其他 key 下读不出时报 other_key + unverified
    Ruling: G3 r5 复审 M-3

    GIVEN a byte copy of this vault whose registry was corrupted and then
    replaced by a further build, so the store of the first build now lives only
    in a `<key>.json.corrupt-<timestamp>` backup; the backup is then repaired
    into a valid registry (the documented user action) and the new registry is
    removed.
    WHEN the target is deleted in this vault and residue runs.
    THEN the store the backup lists, which still holds the memory, is reported as
    exactly one other_key item, and neither the backup nor the store is modified.

    Measured on r5 tip d86ba6d: no other_key item is reported at all, because
    the backups of another key are not scanned.

    The new registry is removed on purpose.  Measured on r5: keeping it makes
    the other-key scan report one item already -- the store of the second build,
    which also lists the memory -- and that would hide the fact that the backup
    is not scanned.  With the new registry gone, the backup is the only
    registration source left under that key, so the case is red on r5 exactly
    because the backups of another key are not scanned.

    The ruling asks only that the backups of another key are scanned too, so the
    count is asserted as at least one item, each of the pinned shape; a commit
    that reports the backup's store twice is not failed by this case.
    """

    other = copy_vault(vault.vault, vault.root / "other-vault")
    first = build_external_related(
        vault, other, vault.root / "outside-a" / "a.sqlite"
    )
    registry = vault.registry_file()
    key = registry.name.split(".")[0]
    assert key != canonical_key(vault.vault), (
        f"前置条件：另一个 vault 的 key 必须与本 vault 的规范 key 不同：{key}"
    )
    registry.write_text("{not json", encoding="utf-8")
    second = build_external_related(
        vault, other, vault.root / "outside-b" / "b.sqlite"
    )
    backups = [
        path for path in vault.derived_registry_files() if ".corrupt-" in path.name
    ]
    assert len(backups) == 1, f"应当恰好一份登记备份：{backups}"
    backup = backups[0]
    assert backup.name.startswith(key + ".json.corrupt-"), (
        f"备份名应当以 <key>.json.corrupt- 开头：{backup.name}"
    )
    backup.write_text(
        json.dumps(
            {"format": REGISTRY_FORMAT, "stores": {"related": [str(first)]}}
        ),
        encoding="utf-8",
    )
    new_registry = vault.registry_file()
    assert json.loads(new_registry.read_text(encoding="utf-8"))["stores"]["related"] == [
        str(second)
    ], "前置条件：新登记表应当只含第二次建库的路径"
    new_registry.unlink()
    assert count_rows(first, TARGET_ROWS, (TARGET_ID,)) == 1, (
        "前置条件：备份登记的库应当仍然列出目标"
    )
    first_before = sha256_tree(first)
    backup_before = backup.read_bytes()

    deleted = vault.delete(TARGET_ID)
    run = vault.residue(TARGET_ID)
    assert run.rc == 1, (
        f"备份登记的库仍列出目标，residue 应以 1 退出，实际 {run.rc}：{run.out[:800]}"
    )
    report = run.json()
    checks = other_key_checks(report, "related")
    assert len(checks) >= 1, (
        f"其他 key 的登记备份也必须被扫描，备份登记的库应当报出 other_key related：{checks}"
    )
    for check in checks:
        assert check["detail"] == "vault key " + key, f"detail 应点名另一个 key：{check}"
        assert check["residue"] is True, f"列出目标即残留：{check}"
        assert check.get("error") is None, f"能读出的库不得带 error：{check}"
        assert check["remedy"] == LISTS_REMEDY, (
            f"该项应带规格钉死的 remedy：{check['remedy']!r}"
        )
    assert run.err.strip() == "", (
        f"没有读取失败时 residue 的 stderr 必须为空：{run.err!r}"
    )
    assert sha256_tree(first) == first_before, "无法确认归属的其他 key 库不得被改动"
    assert backup.read_bytes() == backup_before, "residue 是只读命令，不得改写登记备份"
    line = one_warning_line(deleted, vault)
    assert "related" in line, f"delete 的提示应点名 related：{line!r}"
