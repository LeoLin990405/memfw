"""A corrupt derived-store registry is renamed to a backup, never overwritten.

Requirement: 读取统一与原因码（开关开启）
Scenario: 损坏的登记文件改名备份，不被覆盖

A build command that finds the registry unreadable or unparseable must not
overwrite it: it renames the file to `<key>.json.corrupt-<UTC timestamp>`,
writes a new registry holding only the path of this build, and says so in one
stderr line.  Cascade and residue read every `.corrupt-*` backup next to the
registry: a backup that cannot be read keeps related and catalog unverified and
carries a remedy that fits a backup; a repaired backup is treated as a registry;
a deleted backup is no longer read.
"""

from __future__ import annotations

import json
import re

from delete_cascade_support import (
    CONTROL_ID,
    TARGET_ID,
    Sandbox,
    checks_by_store,
    count_rows,
    host_paths_in,
)
from other_key_support import (
    REGISTRY_FORMAT,
    one_warning_line,
    summary_line,
)

TARGET_ROWS = "SELECT COUNT(*) FROM related_items WHERE source = 'memory' AND id = ?"
BACKUP_NAME = re.compile(r"^[0-9a-f]{24}\.json\.corrupt-\d{8}T\d{12}Z$")


def _backups(vault: Sandbox) -> list:
    return sorted(
        path for path in vault.derived_registry_files() if ".corrupt-" in path.name
    )


def _corrupt_then_build(vault: Sandbox, payload: str, name: str):
    """Corrupt the current registry, then build another external related store."""

    registry = vault.registry_file()
    registry.write_text(payload, encoding="utf-8")
    target = vault.root / name / "rel.sqlite"
    target.parent.mkdir(parents=True, exist_ok=True)
    built = vault.build_related(db=target)
    assert built.rc == 0, f"建库命令不得因登记表损坏而失败：{built}"
    return registry, target, built


def test_a_corrupt_registry_is_renamed_to_a_backup_and_a_new_registry_is_started(
    vault: Sandbox,
) -> None:
    """Requirement: 读取统一与原因码（开关开启）
    Scenario: 损坏的登记文件改名备份，不被覆盖

    GIVEN an external related store R1 is registered and the registry file is
    then replaced by `{not json`.
    WHEN another external path R2 is built with `memory-related-build`.
    THEN the command exits 0 with its baseline stdout, prints exactly one stderr
    line that names `parse_error` and the backup file and carries no host path,
    the backup `<key>.json.corrupt-<timestamp>` holds the corrupt bytes, and the
    new registry lists only R2.

    New behaviour: on r2 the corrupt registry was silently overwritten.
    """

    vault.build_registered_outside()
    registry = vault.registry_file()
    registry.write_text("{not json", encoding="utf-8")
    second = vault.root / "outside-related-2" / "rel2.sqlite"
    second.parent.mkdir(parents=True, exist_ok=True)
    built = vault.build_related(db=second)

    assert not built.timed_out, f"建库没有在限时内返回：{built}"
    assert built.rc == 0, f"退出码应与基线相同：{built}"
    assert built.json()["related_db"] == str(second), (
        f"stdout 应保持基线形态并指向本次写的库：{built.out!r}"
    )
    lines = [line for line in built.err.splitlines() if line.strip()]
    assert len(lines) == 1, f"应当恰好一行 stderr 提示，实际 {len(lines)} 行：{built.err!r}"
    line = lines[0]
    assert "parse_error" in line, f"这一行应当含原因码：{line!r}"
    assert "Traceback" not in built.err, f"提示不得含 Traceback：{built.err!r}"
    assert host_paths_in(built.err, vault) == [], f"提示不得含主机路径：{built.err!r}"

    backups = _backups(vault)
    assert len(backups) == 1, f"应当恰好一份备份：{backups}"
    backup = backups[0]
    assert BACKUP_NAME.match(backup.name), (
        f"备份名应为 <key>.json.corrupt-<UTC 时间戳>：{backup.name}"
    )
    assert backup.name.startswith(registry.name + ".corrupt-"), (
        f"备份名应以登记表名为前缀：{backup.name}"
    )
    assert backup.name in line, f"这一行应当点名备份文件名：{line!r}"
    assert backup.read_bytes() == b"{not json", (
        f"备份内容应与损坏内容逐字节相同：{backup.read_bytes()!r}"
    )

    new_payload = json.loads(vault.registry_file().read_text(encoding="utf-8"))
    assert new_payload["stores"]["related"] == [str(second)], (
        f"新登记表应当只含本次路径：{new_payload}"
    )
    assert new_payload["stores"].get("catalog", []) == [], (
        f"损坏登记里的另一类不得被猜出来写进新表：{new_payload}"
    )


def test_residue_reports_the_registry_backups_as_unverified_and_still_checks_the_new_registry(
    vault: Sandbox,
) -> None:
    """Requirement: 读取统一与原因码（开关开启）
    Scenario: 损坏的登记文件改名备份，不被覆盖

    GIVEN the backup of the previous case exists next to a new registry that
    lists R2.
    WHEN the target is deleted and residue runs.
    THEN delete commits and names related and catalog in one warning line,
    residue exits 1 with one unverified / parse_error item for related and one
    for catalog whose detail names the backup and whose remedy fits a backup
    (not `memfw memory-related-build`), the stderr summary line names both, and
    the store of the new registry is still checked and was still cleaned.

    New behaviour: on r2 the corrupt registry was silently overwritten, so
    nothing was unverified.
    """

    vault.build_registered_outside()
    _registry, second, _built = _corrupt_then_build(
        vault, "{not json", "outside-related-2"
    )
    backup = _backups(vault)[0]

    deleted = vault.delete(TARGET_ID)
    line = one_warning_line(deleted, vault)
    for store in ("related", "catalog"):
        assert store in line, f"这一行应当点名 {store}：{line!r}"

    run = vault.residue(TARGET_ID)
    assert run.rc == 1, f"读不出的登记备份按残留处理，应以 1 退出：{run.out[:800]}"
    report = run.json()
    grouped = checks_by_store(report)
    for store in ("related", "catalog"):
        unverified = [
            check for check in grouped.get(store, []) if check.get("error") == "unverified"
        ]
        assert len(unverified) == 1, (
            f"{store} 应当恰好一项 unverified 检查：{grouped.get(store)}"
        )
        check = unverified[0]
        assert check["origin"] == "registered", f"该项来自登记位置：{check}"
        assert check["reason"] == "parse_error", f"解析失败应为 parse_error：{check}"
        assert check["residue"] is True, f"读不出即残留：{check}"
        assert check["detail"].startswith("registry backup "), (
            f"detail 应当点名登记备份：{check['detail']!r}"
        )
        assert backup.name in check["detail"], (
            f"detail 应当含备份文件名：{check['detail']!r}"
        )
        remedy = check["remedy"]
        assert "memory-related-build" not in remedy, (
            f"登记备份读不出时不得给建库 remedy：{remedy!r}"
        )
        assert "catalog build" not in remedy, (
            f"登记备份读不出时不得给建库 remedy：{remedy!r}"
        )
        assert "forget residue" in remedy, (
            f"remedy 应当指向修好或放开权限后重跑 residue：{remedy!r}"
        )

    readable = [
        check
        for check in grouped.get("related", [])
        if check.get("origin") == "registered" and check.get("error") is None
    ]
    assert len(readable) == 1, (
        f"新登记表登记的库仍应被检查：{grouped.get('related')}"
    )
    assert readable[0]["residue"] is False, f"新登记的库应当已被清理：{readable[0]}"
    assert count_rows(second, TARGET_ROWS, (TARGET_ID,)) == 0, (
        "新登记表登记的库里的目标行应当已被清理"
    )
    line = summary_line(run, vault)
    for pair in ("related: parse_error", "catalog: parse_error"):
        assert pair in line, f"汇总行应含 {pair}：{line!r}"


def test_a_repaired_backup_is_treated_as_a_registry_and_a_deleted_backup_is_not_read(
    vault: Sandbox,
) -> None:
    """Requirement: 读取统一与原因码（开关开启）
    Scenario: 损坏的登记文件改名备份，不被覆盖

    GIVEN the backup of the previous case, after the target was deleted while
    the backup was still unreadable, so R1 still holds the target rows.
    WHEN the backup is repaired into a valid registry that lists R1, another
    memory is deleted and residue runs for it; the backup is then deleted and
    residue runs again.
    THEN R1 is checked and cleaned as `origin: registered`, and once the backup
    is gone residue reads only the new registry.

    New behaviour: on r2 there is no backup at all.
    """

    _related_dir, _catalog_dir, related, catalog = vault.build_registered_outside()
    _registry, second, _built = _corrupt_then_build(
        vault, "{not json", "outside-related-2"
    )
    backup = _backups(vault)[0]

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    blocked = vault.residue(TARGET_ID)
    assert blocked.rc == 1, f"备份读不出时 residue 应以 1 退出：{blocked.out[:800]}"
    assert count_rows(related, TARGET_ROWS, (TARGET_ID,)) == 1, (
        "前置条件：备份读不出时 R1 里的目标行没有被清理"
    )

    backup.write_text(
        json.dumps(
            {
                "format": REGISTRY_FORMAT,
                "stores": {"related": [str(related)], "catalog": [str(catalog)]},
            }
        ),
        encoding="utf-8",
    )
    assert count_rows(related, TARGET_ROWS, (CONTROL_ID,)) == 1, (
        "前置条件：R1 里应当还有对照的行"
    )

    deleted_second = vault.delete(CONTROL_ID)
    assert deleted_second.rc == 0, f"delete 失败：{deleted_second}"
    run = vault.residue(CONTROL_ID)
    assert run.rc == 0, (
        f"修好备份后 R1 应按登记处理并被清理，residue 应干净退出（0），实际 {run.rc}："
        f"{run.out[:800]}"
    )
    report = run.json()
    registered = [
        check
        for check in checks_by_store(report).get("related", [])
        if check.get("origin") == "registered"
    ]
    assert len(registered) == 2, (
        f"备份登记的 R1 与新登记的 R2 都应当被检查：{registered}"
    )
    for check in registered:
        assert check.get("error") is None, f"修好的备份不应再报错：{check}"
        assert check["residue"] is False, f"两处登记的库都应当已清理：{check}"
    assert count_rows(related, TARGET_ROWS, (CONTROL_ID,)) == 0, (
        "R1 里对照的行应当已被清理"
    )

    backup.unlink()
    after = vault.residue(CONTROL_ID)
    after_report = after.json()
    registered_after = [
        check
        for check in checks_by_store(after_report).get("related", [])
        if check.get("origin") == "registered"
    ]
    assert len(registered_after) == 1, (
        f"删除备份后 residue 只看新登记表：{registered_after}"
    )
    catalog_after = [
        check
        for check in checks_by_store(after_report).get("catalog", [])
        if check.get("origin") == "registered"
    ]
    assert catalog_after == [], (
        f"删除备份后新登记表里没有 catalog 项：{catalog_after}"
    )


def test_two_corrupt_registries_leave_two_backups_and_neither_overwrites_the_other(
    vault: Sandbox,
) -> None:
    """Requirement: 读取统一与原因码（开关开启）
    Scenario: 损坏的登记文件改名备份，不被覆盖

    GIVEN the registry is corrupted twice in a row, with a build in between.
    WHEN the target is deleted and residue runs.
    THEN both backups exist with their own bytes, both names start with the
    registry name and differ, the new registry lists only the latest path, and
    the unverified item of residue names both backups.

    This pins "an existing backup is never overwritten" as far as the public
    commands can reach it.  The spec also asks for a `-<n>` suffix when two
    backups would get the same timestamp; the timestamp is a wall-clock
    microsecond value that no public option can inject (measured: `--now`,
    `SOURCE_DATE_EPOCH` and the file mtime do not change it), so a collision
    cannot be forced from outside the product.  That half is raised as a
    QUESTION instead of being asserted here.
    """

    vault.build_registered_outside()
    _registry, _second, _built = _corrupt_then_build(
        vault, "{not json", "outside-related-2"
    )
    _new_registry, third, _built_again = _corrupt_then_build(
        vault, "[]", "outside-related-3"
    )

    backups = _backups(vault)
    assert len(backups) == 2, f"应当留下两份备份：{backups}"
    assert len({path.name for path in backups}) == 2, f"两份备份名应当不同：{backups}"
    for path in backups:
        assert BACKUP_NAME.match(path.name), (
            f"备份名应为 <key>.json.corrupt-<UTC 时间戳>：{path.name}"
        )
    assert sorted(path.read_bytes() for path in backups) == [b"[]", b"{not json"], (
        f"两份备份各自的内容不得被覆盖：{[p.read_bytes() for p in backups]}"
    )

    payload = json.loads(vault.registry_file().read_text(encoding="utf-8"))
    assert payload["stores"]["related"] == [str(third)], (
        f"新登记表应当只含最后一次建库的路径：{payload}"
    )
    assert payload["stores"].get("catalog", []) == [], (
        f"另一类应当为空列表或缺席（规格：<kind> 键缺失＝该类未登记）：{payload}"
    )

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    run = vault.residue(TARGET_ID)
    assert run.rc == 1, f"两份读不出的备份按残留处理，应以 1 退出：{run.out[:800]}"
    unverified = [
        check
        for check in checks_by_store(run.json()).get("related", [])
        if check.get("error") == "unverified"
    ]
    assert len(unverified) == 1, f"related 应当恰好一项 unverified：{unverified}"
    for path in backups:
        assert path.name in unverified[0]["detail"], (
            f"detail 应当点名两份备份：{unverified[0]['detail']!r}"
        )
