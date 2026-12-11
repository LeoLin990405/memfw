"""The registry file itself cannot be read (variant A of the spec scenario).

Requirement: 读取统一与原因码（开关开启）
Scenario: 登记文件读不出或解析失败时不报干净

That scenario names four variants of a registry file that cannot be used: A
the file's own permission is denied, B the content is not JSON, C the content
is a JSON array, D the file is a symlink.  The r3 round pinned B, C and D in
test_unverified_registered.py; this file pins A, which was measured on r5 by
black-box reproduction and found to behave as the requirement says.

Black box: the registry file is written by the public build commands and then
made mode 0000 by the test.  Nothing here reads src/ or packages/.
"""

from __future__ import annotations

import os

from delete_cascade_support import (
    TARGET_ID,
    Sandbox,
    checks_by_store,
    host_paths_in,
)
from other_key_support import one_warning_line, summary_line

STORES = ("related", "catalog")


def _one(report: object, store: str, origin: str) -> dict:
    """The single check of one store with one origin."""

    items = [
        check
        for check in checks_by_store(report).get(store, [])
        if check.get("origin") == origin
    ]
    assert len(items) == 1, (
        f"{store} 应当恰好一项 origin={origin} 检查：{checks_by_store(report).get(store, [])}"
    )
    return items[0]


def test_an_unreadable_registry_file_is_reported_as_unverified_for_both_stores(
    vault: Sandbox,
) -> None:
    """Requirement: 读取统一与原因码（开关开启）
    Scenario: 登记文件读不出或解析失败时不报干净

    GIVEN the default related and catalog are built, two more stores are built
    outside the vault and registered, and the registry file itself is then mode
    0000 while its directory stays accessible.
    WHEN the target is deleted and residue runs with no path argument.
    THEN delete commits and prints exactly one stderr line naming related and
    catalog, without a traceback and without a host path; residue exits 1 with
    valid JSON and clean false; related and catalog each carry exactly one
    origin registered item with error unverified, reason permission_denied and
    residue true; the default positions are still checked and are not residue;
    and stderr is exactly one summary line naming related: permission_denied
    and catalog: permission_denied.

    New behaviour: on r2 the registry file can be built and made unreadable the
    same way, but delete prints no stderr line at all (measured: 0 lines), so
    the case fails at its first assertion; the baseline reported no read failure
    of the registry file.
    """

    assert vault.build_related().rc == 0, "默认 related 建库失败"
    assert vault.build_catalog().rc == 0, "默认 catalog 建库失败"
    vault.build_registered_outside()
    registry = vault.registry_file()

    os.chmod(registry, 0o000)
    try:
        assert registry.stat().st_mode & 0o777 == 0, "前置条件：登记文件权限应当是 0000"
        assert registry.parent.stat().st_mode & 0o700 == 0o700, (
            "前置条件：登记文件所在目录必须保持可访问"
        )
        deleted = vault.delete(TARGET_ID)
        line = one_warning_line(deleted, vault)
        for store in STORES:
            assert store in line, f"这一行应当点名 {store}：{line!r}"
        run = vault.residue(TARGET_ID)
    finally:
        os.chmod(registry, 0o600)

    assert not run.timed_out, f"residue 没有在限时内返回：{run}"
    assert run.rc == 1, f"登记文件读不出时 residue 应以 1 退出：{run.out[:800]}"
    report = run.json()
    assert report["clean"] is False, f"clean 应为假：{report}"

    for store in STORES:
        registered = _one(report, store, "registered")
        assert registered["error"] == "unverified", (
            f"登记文件读不出时 {store} 应报 unverified：{registered}"
        )
        assert registered["reason"] == "permission_denied", (
            f"权限错误应为 permission_denied：{registered}"
        )
        assert registered["residue"] is True, f"读不出即残留：{registered}"
        remedy = registered.get("remedy")
        assert remedy, f"读不出的登记项应当给出 remedy：{registered}"
        assert host_paths_in(remedy, vault) == [], (
            f"remedy 不得含主机路径：{remedy!r}"
        )
        default = _one(report, store, "default")
        assert default.get("error") is None, f"默认位置应当照常检查：{default}"
        assert default["residue"] is False, f"默认位置应当照常清理：{default}"

    summary = summary_line(run, vault)
    for pair in ("related: permission_denied", "catalog: permission_denied"):
        assert pair in summary, f"汇总行应含 {pair}：{summary!r}"
