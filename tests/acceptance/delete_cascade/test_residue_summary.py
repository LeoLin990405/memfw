"""The stderr summary line of `forget residue`.

Requirement: 读取统一与原因码（开关开启）
Scenario: 登记库所在目录不可访问时 delete 与 residue 都不报干净
Requirement: residue 检查范围
Scenario: 没有读取失败时 stderr 为空
Requirement: 读取统一与原因码（开关开启）
Scenario: 投影目录不可遍历时 stdout 仍是 JSON

With the switch on, any read failure makes residue print exactly one summary
line of the form `warning: some derived stores could not be read (<store>:
<reason>, ...); they count as residue`, with no path and no traceback, and
without one stderr stays empty.  A projection directory that cannot be listed
is such a read failure, and it must not turn the command into a usage error:
stdout is still JSON and the item is unverified with a reason code.
"""

from __future__ import annotations

import os

from delete_cascade_support import (
    TARGET_ID,
    Sandbox,
    checks_by_store,
    create_usage_db,
    seed_rows,
)
from other_key_support import one_warning_line, summary_line

USED_COLUMNS = ("memory_id", "app", "session_id", "used_at")
SEEN = "2026-03-01T00:00:00Z"


def test_residue_prints_exactly_one_summary_line_naming_every_store_it_could_not_read(
    vault: Sandbox,
) -> None:
    """Requirement: 读取统一与原因码（开关开启）
    Scenario: 登记库所在目录不可访问时 delete 与 residue 都不报干净

    GIVEN a registered related store whose directory is mode 0000 and an
    explicit `--catalog-db` that holds random bytes.
    WHEN the target is deleted and residue runs with that parameter.
    THEN stderr is exactly one line that starts with `warning:`, names
    `related: permission_denied` and `catalog: parse_error`, ends with
    `they count as residue`, and carries no host path and no traceback, while
    stdout is valid JSON; the registered related store is one `origin:
    registered` item with `error: unverified`, `reason: permission_denied`,
    `residue: true`; the explicit catalog parameter is one `error: unreadable`,
    `reason: parse_error`, `residue: true` item; and the registered catalog is
    still checked and clean.

    This case's GIVEN differs from the scenario's in one place: the catalog side
    is an explicit `--catalog-db` on random bytes rather than a registered
    directory that cannot be listed, so that one line has to carry two different
    reason codes.  The scenario's own GIVEN is pinned, JSON and summary line
    together, by the next case.

    New behaviour: on r2 there is no summary line at all.
    """

    related_dir, _catalog_dir, _related, _catalog = vault.build_registered_outside()
    random_file = vault.root / "outside" / "random.bin"
    random_file.parent.mkdir(parents=True, exist_ok=True)
    random_file.write_bytes(bytes(range(256)) * 8)

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    os.chmod(related_dir, 0o000)
    try:
        run = vault.residue(TARGET_ID, "--catalog-db", str(random_file))
    finally:
        os.chmod(related_dir, 0o700)

    assert not run.timed_out, f"residue 没有在限时内返回：{run}"
    assert run.rc == 1, f"读不出的项按残留处理，应以 1 退出：{run.out[:800]}"
    report = run.json()
    assert report["clean"] is False, f"clean 应为假：{report}"
    grouped = checks_by_store(report)
    for store in ("related", "catalog"):
        assert store in report["residue"], (
            f"residue 列表应含 {store}：{report['residue']}"
        )
    registered_related = [
        check for check in grouped.get("related", []) if check.get("origin") == "registered"
    ]
    assert len(registered_related) == 1, (
        f"related 应当恰好一项 origin=registered 检查：{grouped.get('related')}"
    )
    assert registered_related[0]["error"] == "unverified", (
        f"登记目录列不出来应报 unverified：{registered_related[0]}"
    )
    assert registered_related[0]["reason"] == "permission_denied", (
        f"权限错误应为 permission_denied：{registered_related[0]}"
    )
    assert registered_related[0]["residue"] is True, (
        f"读不出即残留：{registered_related[0]}"
    )
    unreadable_catalog = [
        check for check in grouped.get("catalog", []) if check.get("error") == "unreadable"
    ]
    assert len(unreadable_catalog) == 1, (
        f"显式参数给出的坏内容应当恰好一项 unreadable 检查：{grouped.get('catalog')}"
    )
    assert unreadable_catalog[0]["reason"] == "parse_error", (
        f"内容不是 SQLite 库应为 parse_error：{unreadable_catalog[0]}"
    )
    assert unreadable_catalog[0]["residue"] is True, (
        f"读不出即残留：{unreadable_catalog[0]}"
    )
    registered_catalog = [
        check for check in grouped.get("catalog", []) if check.get("origin") == "registered"
    ]
    assert len(registered_catalog) == 1, (
        f"登记的 catalog 仍应当被检查：{grouped.get('catalog')}"
    )
    assert registered_catalog[0].get("error") is None, (
        f"登记的 catalog 可读，不应报错：{registered_catalog[0]}"
    )
    assert registered_catalog[0]["residue"] is False, (
        f"登记的 catalog 已被清理：{registered_catalog[0]}"
    )
    line = summary_line(run, vault)
    assert line.startswith("warning:"), f"汇总行应以 warning: 开头：{line!r}"
    assert "could not be read" in line, f"汇总行应说明读不出：{line!r}"
    assert line.rstrip().endswith("they count as residue"), (
        f"汇总行应以 they count as residue 结尾：{line!r}"
    )
    for pair in ("related: permission_denied", "catalog: parse_error"):
        assert pair in line, f"汇总行应含 {pair}：{line!r}"


def test_both_registered_store_directories_that_cannot_be_listed_are_summarised_in_one_line(
    vault: Sandbox,
) -> None:
    """Requirement: 读取统一与原因码（开关开启）
    Scenario: 登记库所在目录不可访问时 delete 与 residue 都不报干净

    GIVEN related and catalog were built outside the vault, each in its own
    directory, and both directories are then mode 0000, before the delete.
    WHEN the target is deleted and residue runs with no path argument.
    THEN delete commits and prints exactly one stderr line naming related and
    catalog; residue exits 1 with `clean` false and both stores in `residue`;
    related and catalog each carry exactly one `origin: registered` item with
    `error: unverified`, `reason: permission_denied` and `residue: true`; and
    stderr is exactly one summary line naming `related: permission_denied` and
    `catalog: permission_denied`.

    The scenario's JSON half is also pinned by
    test_unverified_registered.py::test_an_unreachable_registered_store_directory_is_reported_as_unverified,
    which was written before the summary line existed; this case adds the
    summary line for the scenario's own GIVEN, so that the whole THEN of the
    scenario is pinned by one case.

    New behaviour: on r2 the delete printed nothing and there was no summary
    line.
    """

    related_dir, catalog_dir, _related, _catalog = vault.build_registered_outside()
    os.chmod(related_dir, 0o000)
    os.chmod(catalog_dir, 0o000)
    try:
        deleted = vault.delete(TARGET_ID)
        line = one_warning_line(deleted, vault)
        for store in ("related", "catalog"):
            assert store in line, f"delete 的提示应点名 {store}：{line!r}"
        run = vault.residue(TARGET_ID)
    finally:
        os.chmod(related_dir, 0o700)
        os.chmod(catalog_dir, 0o700)

    assert not run.timed_out, f"residue 没有在限时内返回：{run}"
    assert run.rc == 1, f"读不出的项按残留处理，应以 1 退出：{run.out[:800]}"
    report = run.json()
    assert report["clean"] is False, f"clean 应为假：{report}"
    grouped = checks_by_store(report)
    for store in ("related", "catalog"):
        assert store in report["residue"], (
            f"residue 列表应含 {store}：{report['residue']}"
        )
        items = [
            check
            for check in grouped.get(store, [])
            if check.get("origin") == "registered"
        ]
        assert len(items) == 1, (
            f"{store} 应当恰好一项 origin=registered 检查：{grouped.get(store)}"
        )
        check = items[0]
        assert check["error"] == "unverified", (
            f"登记目录列不出来应报 unverified：{check}"
        )
        assert check["reason"] == "permission_denied", (
            f"权限错误应为 permission_denied：{check}"
        )
        assert check["residue"] is True, f"读不出即残留：{check}"
    summary = summary_line(run, vault)
    for pair in ("related: permission_denied", "catalog: permission_denied"):
        assert pair in summary, f"汇总行应含 {pair}：{summary!r}"


def test_residue_stderr_is_empty_when_nothing_could_not_be_read(
    built_vault: Sandbox,
) -> None:
    """Requirement: residue 检查范围
    Scenario: 没有读取失败时 stderr 为空

    GIVEN the three default derived stores are built and everything is readable.
    WHEN the target is deleted and residue runs.
    THEN delete prints no warning and residue exits 0 with empty stderr.

    Guard: the summary line only appears when something could not be read.
    """

    deleted = built_vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    assert deleted.err.strip() == "", (
        f"没有级联步骤失败时 delete 不应打提示：{deleted.err!r}"
    )
    run = built_vault.residue(TARGET_ID)
    assert run.rc == 0, f"没有残留时 residue 应干净退出（0）：{run.out[:800]}"
    assert run.err == "", f"没有读取失败时 residue 的 stderr 必须为空：{run.err!r}"
    assert run.json()["clean"] is True, "clean 应为真"


def test_an_unlistable_projection_directory_still_prints_json_and_fails_closed(
    vault: Sandbox,
) -> None:
    """Requirement: 读取统一与原因码（开关开启）
    Scenario: 投影目录不可遍历时 stdout 仍是 JSON

    GIVEN the usage projection exists and `<cache root>/usage/` is mode 0000
    after the delete.
    WHEN residue runs.
    THEN the command exits 1 (not the usage error 2), stdout is valid JSON, and
    the usage item is `error: unverified`, `reason: permission_denied`,
    `residue: true`, without an `origin`; the summary line names it.

    New behaviour: on r2 an unreadable projection directory was not reported as
    a read failure of that store.

    The other-key scan reads the same directory, so on r5 it also reports an
    other_key usage item.  This case pins the item the scenario names (the one
    without an origin), and requires that the other-key scan reports at least
    one item of its own -- the spec says a directory that cannot be listed
    SHALL NOT be skipped -- and that every such item carries no detail, which is
    what the spec's remedy text says for a directory that could not be listed.
    The spec does not say "exactly one", so the count is asserted as at least
    one.
    """

    corroboration = vault.corroboration_path()
    usage = vault.usage_path(corroboration)
    create_usage_db(usage)
    seed_rows(usage, "used", USED_COLUMNS, [(TARGET_ID, "acceptance", "s-1", SEEN)])

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    usage_dir = usage.parent
    os.chmod(usage_dir, 0o000)
    try:
        run = vault.residue(TARGET_ID)
    finally:
        os.chmod(usage_dir, 0o700)

    assert not run.timed_out, f"residue 没有在限时内返回：{run}"
    assert run.rc != 2, f"投影目录读不出不得变成用法错误（退出码 2）：{run.err[:800]}"
    assert run.rc == 1, f"读不出的投影按残留处理，应以 1 退出：{run.out[:800]}"
    report = run.json()
    assert report["clean"] is False, f"clean 应为假：{report}"
    checks = checks_by_store(report).get("usage", [])
    default = [check for check in checks if check.get("origin") != "other_key"]
    assert len(default) == 1, f"本 vault 的 usage 投影应当恰好一项检查：{checks}"
    check = default[0]
    assert check["error"] == "unverified", f"投影位置读不出应报 unverified：{check}"
    assert check["reason"] == "permission_denied", f"权限错误应为 permission_denied：{check}"
    assert check["residue"] is True, f"读不出即残留：{check}"
    assert check.get("origin") is None, f"投影位置读不出不带 origin：{check}"
    others = [check for check in checks if check.get("origin") == "other_key"]
    assert len(others) >= 1, (
        "目录列不出来时 other-key 扫描不得跳过，必须报出至少一项（规格 SHALL NOT 跳过）："
        f"{checks}"
    )
    for item in others:
        assert item.get("error") == "unverified", f"其他 key 扫描读不出也应报 unverified：{item}"
        assert item.get("reason") == "permission_denied", f"权限错误应为 permission_denied：{item}"
        assert not item.get("detail"), (
            f"目录列不出来时 other_key 项不得带 detail（规格 remedy 原文）：{item}"
        )
    line = summary_line(run, vault)
    assert "usage: permission_denied" in line, f"汇总行应点名这一项：{line!r}"
