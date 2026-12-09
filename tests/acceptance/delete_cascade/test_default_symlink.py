"""A default position that is a symlink is never followed.

Requirement: 读取统一与原因码（开关开启）
Scenario: 默认位置是符号链接时不跟随、不清理
Requirement: 派生库路径登记
Scenario: 默认路径的符号链接不遮蔽登记的真实文件

The cascade and residue locate a store before they open it.  A default position
that is a symlink is not followed: the store behind it is left alone and the
position is reported as unverified / os_error.  The one exception the r4 review
ratified: when the default position is a symlink to the very file that is also
registered, that file is handled once as a registered store and the link itself
is not reported.
"""

from __future__ import annotations

import shutil

from delete_cascade_support import (
    TARGET_ID,
    Sandbox,
    checks_by_store,
    count_rows,
)
from other_key_support import one_warning_line, summary_line

CATALOG_META_ROWS = "SELECT COUNT(*) FROM meta WHERE key = ?"


def test_a_default_catalog_that_is_a_symlink_to_an_unregistered_copy_is_not_followed(
    vault: Sandbox,
) -> None:
    """Requirement: 读取统一与原因码（开关开启）
    Scenario: 默认位置是符号链接时不跟随、不清理

    GIVEN the default catalog was built and `<vault>/catalog.sqlite3` is then
    replaced by a symlink to a copy outside the vault that is not registered.
    WHEN the target is deleted and residue runs.
    THEN delete commits and names catalog in its one warning line, the copy still
    holds the target row, residue exits 1 with one catalog item of
    `origin: default`, `error: unverified`, `reason: os_error`, and the stderr
    summary line names `catalog: os_error`.

    New behaviour: on r2 the link was followed, so the copy was cleaned and
    residue answered clean.
    """

    assert vault.build_catalog().rc == 0, "默认 catalog 建库失败"
    assert not vault.derived_registry_dir().exists(), (
        "前置条件：默认位置的建库不写登记表，副本因此未登记"
    )
    copy = vault.root / "outside" / "catalog-copy.sqlite3"
    copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(vault.catalog_db(), copy)
    vault.catalog_db().unlink()
    vault.catalog_db().symlink_to(copy)
    assert vault.catalog_db().is_symlink(), "前置条件：默认位置应当是符号链接"
    assert count_rows(copy, CATALOG_META_ROWS, ("input:mem:" + TARGET_ID,)) == 1, (
        "前置条件：副本里应当有目标的 meta 行"
    )

    deleted = vault.delete(TARGET_ID)
    line = one_warning_line(deleted, vault)
    assert "catalog" in line, f"delete 的提示应点名 catalog：{line!r}"
    assert count_rows(copy, CATALOG_META_ROWS, ("input:mem:" + TARGET_ID,)) == 1, (
        "符号链接不得被跟随清理：副本里的目标行必须还在"
    )

    run = vault.residue(TARGET_ID)
    assert run.rc == 1, f"默认位置读不出按残留处理，应以 1 退出：{run.out[:800]}"
    report = run.json()
    assert report["clean"] is False, f"clean 应为假：{report}"
    defaults = [
        check
        for check in checks_by_store(report).get("catalog", [])
        if check.get("origin") == "default"
    ]
    assert len(defaults) == 1, (
        f"catalog 应当恰好一项 origin=default 的检查：{checks_by_store(report).get('catalog')}"
    )
    check = defaults[0]
    assert check["error"] == "unverified", f"默认位置是符号链接应报 unverified：{check}"
    assert check["reason"] == "os_error", f"符号链接的原因码应为 os_error：{check}"
    assert check["residue"] is True, f"读不出即残留：{check}"
    line = summary_line(run, vault)
    assert "catalog: os_error" in line, f"汇总行应点名这一项：{line!r}"


def test_a_default_symlink_that_points_at_a_registered_file_is_handled_once_as_registered(
    vault: Sandbox,
) -> None:
    """Requirement: 派生库路径登记
    Scenario: 默认路径的符号链接不遮蔽登记的真实文件

    GIVEN a catalog was built outside the vault and registered, and
    `<vault>/catalog.sqlite3` is a symlink to that very file.
    WHEN the target is deleted and residue runs.
    THEN the registered file is cleaned, the link is not reported, delete prints
    no warning, and residue reports exactly one catalog item of
    `origin: registered` with no error.

    The spec marks this scenario as developer-unit-test coverage; it is pinned
    here as well because it is the ratified exception to the rule above and a
    black-box run is cheap.

    New behaviour: on r2 the default position was reported as an item of its own
    (`origin: default`, measured), so the registered file was not handled once
    as registered; on r5 the single item is `origin: registered`.
    """

    registered = vault.root / "outside-catalog" / "cat.sqlite3"
    registered.parent.mkdir(parents=True, exist_ok=True)
    assert vault.build_catalog(db=registered).rc == 0, "登记位置的 catalog 建库失败"
    payload = vault.registry_file().read_text(encoding="utf-8")
    assert str(registered) in payload, f"前置条件：库路径应当被登记：{payload}"
    assert count_rows(registered, CATALOG_META_ROWS, ("input:mem:" + TARGET_ID,)) == 1, (
        "前置条件：登记的真实文件里应当有目标的 meta 行"
    )
    vault.catalog_db().symlink_to(registered)
    assert vault.catalog_db().is_symlink(), "前置条件：默认位置应当是符号链接"

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    assert deleted.err.strip() == "", (
        f"按登记路径处理一次时不应有失败提示：{deleted.err!r}"
    )
    assert count_rows(registered, CATALOG_META_ROWS, ("input:mem:" + TARGET_ID,)) == 0, (
        "登记的真实文件里的目标行应当被清理"
    )

    run = vault.residue(TARGET_ID)
    assert run.rc == 0, f"没有残留时 residue 应干净退出（0）：{run.out[:800]}"
    report = run.json()
    catalog_checks = checks_by_store(report).get("catalog", [])
    assert len(catalog_checks) == 1, (
        f"同一个真实文件只应出现一项检查：{catalog_checks}"
    )
    check = catalog_checks[0]
    assert check["origin"] == "registered", f"该项应按登记位置报告：{check}"
    assert check.get("error") is None, f"链接本身不得另报 unverified：{check}"
    assert check["residue"] is False, f"登记文件应当已被清理：{check}"
