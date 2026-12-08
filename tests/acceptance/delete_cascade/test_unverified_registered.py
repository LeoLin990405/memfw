"""A registered derived store that cannot be read must fail closed.

Requirement: 登记的派生库读不到时失败关闭
Scenario: 登记库所在目录不可访问时 delete 与 residue 都不报干净
Scenario: 登记文件读不出或解析失败时不报干净

Ruling 2026-12-08 I-1 with supplements 2 and 4: a registered related or catalog
store that cannot be read is not "there is nothing there".  Residue has to
report it as unverified with a fixed reason code, and delete has to say so in
exactly one stderr line, without a traceback and without a host path.  The
registry file itself fails closed the same way.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from delete_cascade_support import (
    TARGET_ID,
    Sandbox,
    checks_by_store,
    host_paths_in,
)

#: The two stores the registry names.
STORES = ("related", "catalog")


def _one_warning_line(run, sandbox: Sandbox) -> str:
    """delete committed and printed exactly one safe warning line."""

    assert not run.timed_out, f"delete 没有在限时内返回：{run}"
    assert run.rc == 0, f"读不出的登记库不得阻止已提交的删除：{run}"
    lines = [line for line in run.err.splitlines() if line.strip()]
    assert len(lines) == 1, (
        f"级联失败应当恰好打一行 stderr 提示，实际 {len(lines)} 行：{run.err!r}"
    )
    line = lines[0]
    for store in STORES:
        assert store in line, f"这一行应当点名 {store}：{line!r}"
    assert "forget residue" in line, f"这一行应当指向 memfw forget residue：{line!r}"
    assert "Traceback" not in run.err, f"提示不得含 Traceback：{run.err!r}"
    assert host_paths_in(run.err, sandbox) == [], f"提示不得含主机路径：{run.err!r}"
    return line


def _registered_check(report, store: str) -> dict:
    checks = [
        check
        for check in checks_by_store(report).get(store, [])
        if check.get("origin") == "registered"
    ]
    assert len(checks) == 1, (
        f"{store} 应当恰好一项 origin=registered 的检查：{checks_by_store(report).get(store)}"
    )
    return checks[0]


def _assert_unverified(run, sandbox: Sandbox, reason: str) -> dict:
    """residue reports both registered stores as unverified with this reason."""

    assert run.rc == 1, f"读不出的登记库按残留处理，退出码应为 1，实际 {run.rc}：{run.out[:800]}"
    report = run.json()
    assert report["clean"] is False, f"clean 应为假：{report}"
    for store in STORES:
        assert store in report["residue"], f"residue 列表应含 {store}：{report['residue']}"
        check = _registered_check(report, store)
        assert check.get("error") == "unverified", (
            f"{store} 的登记位置应报 error: unverified：{check}"
        )
        assert check.get("reason") == reason, f"{store} 的原因码应为 {reason}：{check}"
        assert check["residue"] is True, f"{store} 读不出即残留：{check}"
    assert "Traceback" not in run.err, f"residue 不得打 Traceback：{run.err!r}"
    assert host_paths_in(run.err, sandbox) == [], f"residue 不得打主机路径：{run.err!r}"
    return report


def _assert_default_locations_clean(report) -> None:
    """The cascade still cleaned the default positions."""

    for store in STORES:
        defaults = [
            check
            for check in checks_by_store(report).get(store, [])
            if check.get("origin") == "default"
        ]
        assert len(defaults) == 1, (
            f"{store} 应当恰好一项 origin=default 的检查：{checks_by_store(report).get(store)}"
        )
        assert defaults[0].get("error") is None, f"默认位置不应报错：{defaults[0]}"
        assert defaults[0]["residue"] is False, f"默认位置应当已被清理：{defaults[0]}"


def _assert_rows_still_there(report) -> None:
    """After the permission is restored the rows the delete could not clean remain."""

    for store in STORES:
        check = _registered_check(report, store)
        assert check.get("error") is None, f"恢复权限后 {store} 应变回正常检查：{check}"
        assert check["residue"] is True, f"删除时没能清理，{store} 仍应报残留：{check}"
        assert any(value > 0 for value in check["rows"].values()), (
            f"{store} 的目标行应当还在库里：{check}"
        )


def _assert_rows_still_there_where_the_file_survives(
    report,
    related: Path,
    catalog: Path,
) -> None:
    """Where a store file survived, the rows the delete could not clean remain.

    The requirement pins "the rows are still there" for a directory that could
    not be listed.  It does not say what a store file that could not be opened
    has to look like afterwards, so this asserts only the implication: a file
    that is still on disk still carries the target rows.
    """

    for store, path in (("related", related), ("catalog", catalog)):
        if not path.exists():
            continue
        check = _registered_check(report, store)
        assert check.get("error") is None, f"恢复权限后 {store} 应变回正常检查：{check}"
        assert check["residue"] is True, f"删除时没能清理，{store} 仍应报残留：{check}"
        assert any(value > 0 for value in check["rows"].values()), (
            f"{store} 的目标行应当还在库里：{check}"
        )


def test_an_unreachable_registered_store_directory_is_reported_as_unverified(
    vault: Sandbox,
) -> None:
    """Requirement: 登记的派生库读不到时失败关闭
    Scenario: 登记库所在目录不可访问时 delete 与 residue 都不报干净

    GIVEN related and catalog were built outside the vault, each in its own
    directory, and both directories are then mode 0000.
    WHEN the target is deleted and residue runs with no path argument.
    THEN delete commits and prints one stderr line naming both stores, and
    residue exits 1 with an unverified / permission_denied check for each
    registered store; after the permission is restored the rows are still there.

    New behaviour: on r2 the delete printed nothing and residue answered
    clean: true (py3.14) or crashed with a traceback carrying host paths
    (py3.11).
    """

    related_dir, catalog_dir, _related, _catalog = vault.build_registered_outside()
    os.chmod(related_dir, 0o000)
    os.chmod(catalog_dir, 0o000)
    try:
        deleted = vault.delete(TARGET_ID)
        _one_warning_line(deleted, vault)
        blocked = vault.residue(TARGET_ID)
        _assert_unverified(blocked, vault, "permission_denied")
    finally:
        os.chmod(related_dir, 0o700)
        os.chmod(catalog_dir, 0o700)

    restored = vault.residue(TARGET_ID)
    _assert_rows_still_there(restored.json())


def test_an_unreadable_registered_store_file_is_reported_as_unverified(
    vault: Sandbox,
) -> None:
    """Requirement: 登记的派生库读不到时失败关闭
    Scenario: 登记库所在目录不可访问时 delete 与 residue 都不报干净

    The same requirement names a permission error "whether it is on the
    containing directory or on the file itself".  GIVEN both registered store
    files are mode 0000 while their directories stay accessible.
    WHEN the target is deleted and residue runs with no path argument.
    THEN residue reports unverified / permission_denied for each registered
    store, and delete prints one safe warning line.  After the permission is
    restored, a store file that is still on disk still carries the target rows.

    Measured on 2026-12-08: r2 and r3 (tip fba419b8) both report the registered
    files as `error: unreadable` with no `reason`, which is the shape reserved
    for explicitly given paths.  The case is therefore red on the baseline and
    on r3 alike; it turns green only when a registered store file whose
    permission is denied is reported as unverified / permission_denied.
    """

    _related_dir, _catalog_dir, related, catalog = vault.build_registered_outside()
    os.chmod(related, 0o000)
    os.chmod(catalog, 0o000)
    try:
        deleted = vault.delete(TARGET_ID)
        _one_warning_line(deleted, vault)
        blocked = vault.residue(TARGET_ID)
        _assert_unverified(blocked, vault, "permission_denied")
    finally:
        os.chmod(related, 0o600)
        os.chmod(catalog, 0o600)

    restored = vault.residue(TARGET_ID)
    _assert_rows_still_there_where_the_file_survives(restored.json(), related, catalog)


def _vault_with_default_and_registered_stores(vault: Sandbox) -> None:
    """Default positions plus two registered stores outside the vault."""

    assert vault.build_related().rc == 0, "默认 related 建库失败"
    assert vault.build_catalog().rc == 0, "默认 catalog 建库失败"
    vault.build_registered_outside()
    payload = json.loads(vault.registry_file().read_text(encoding="utf-8"))
    assert payload["stores"]["related"], f"登记文件应当含 related：{payload}"
    assert payload["stores"]["catalog"], f"登记文件应当含 catalog：{payload}"


def test_a_symlinked_registry_file_is_reported_as_unverified(vault: Sandbox) -> None:
    """Requirement: 登记的派生库读不到时失败关闭
    Scenario: 登记文件读不出或解析失败时不报干净

    GIVEN the registry file is replaced by a symlink to a file with the same
    content (variant D of the scenario).
    WHEN the target is deleted and residue runs.
    THEN both registered stores are unverified with reason os_error, the
    default positions are still cleaned, and delete prints one warning line.

    New behaviour: on r2 the broken registry was ignored, so residue answered
    clean: true.
    """

    _vault_with_default_and_registered_stores(vault)
    registry = vault.registry_file()
    side = registry.with_name(registry.name + ".real")
    side.write_bytes(registry.read_bytes())
    registry.unlink()
    registry.symlink_to(side)
    assert registry.is_symlink(), "前置条件：登记文件应当是符号链接"

    deleted = vault.delete(TARGET_ID)
    _one_warning_line(deleted, vault)
    report = _assert_unverified(vault.residue(TARGET_ID), vault, "os_error")
    _assert_default_locations_clean(report)


@pytest.mark.parametrize(
    "payload",
    ["{not json", "[]"],
    ids=["not-json", "top-level-array"],
)
def test_an_unparseable_registry_file_is_reported_as_unverified(
    vault: Sandbox,
    payload: str,
) -> None:
    """Requirement: 登记的派生库读不到时失败关闭
    Scenario: 登记文件读不出或解析失败时不报干净

    GIVEN the registry file is replaced by text that is not UTF-8 JSON
    (variant B) or by valid JSON whose top level is not the shape the writer
    produces (variant C).
    WHEN the target is deleted and residue runs.
    THEN both registered stores are unverified with reason parse_error, the
    default positions are still cleaned, and delete prints one warning line.

    New behaviour: on r2 the broken registry was ignored, so residue answered
    clean: true.
    """

    _vault_with_default_and_registered_stores(vault)
    registry = vault.registry_file()
    registry.write_text(payload, encoding="utf-8")

    deleted = vault.delete(TARGET_ID)
    _one_warning_line(deleted, vault)
    report = _assert_unverified(vault.residue(TARGET_ID), vault, "parse_error")
    _assert_default_locations_clean(report)
