"""Stores that live under another vault key.

Requirement: vault key 使用规范化后的真实路径（仅开关开启）
Scenario: 升级前用其他写法写下的投影被确认或报 other_key
Scenario: 其他 key 下读不出时报 other_key + unverified

Before this change the vault key was computed from the path the caller spelled,
so one vault used under two spellings left projections under two keys.  With
the switch on, cascade and residue check the canonical key and the literal key
of the spelling in use, and additionally scan every other key:

* a store that records the vault path (corroboration) can be confirmed and is
  cleaned;
* a store that cannot be confirmed is left alone, named in delete's one warning
  line, and reported by residue as `origin: other_key`;
* a store under another key that cannot be read is reported as
  `origin: other_key` with `error: unverified` and a reason code, and is
  counted in the stderr summary line.

Nothing here reads src/ or packages/; every store is created by the public
commands.
"""

from __future__ import annotations

import os

import pytest

from delete_cascade_support import (
    CONTROL_ID,
    TARGET_ID,
    Sandbox,
    count_rows,
    host_paths_in,
    sha256_tree,
)
from other_key_support import (
    LISTS_REMEDY,
    UNREADABLE_REMEDY,
    build_external_related,
    build_old_key_world,
    canonical_key,
    filesystem_is_case_insensitive,
    fresh_vault,
    one_warning_line,
    other_key_checks,
    summary_line,
)


def test_projections_written_under_another_spelling_are_confirmed_or_reported_as_other_key(
    sandbox: Sandbox,
) -> None:
    """Requirement: vault key 使用规范化后的真实路径（仅开关开启）
    Scenario: 升级前用其他写法写下的投影被确认或报 other_key

    GIVEN a vault whose directory is really named MemVault and was used under
    the spelling MEMVAULT with the switch off, so corroboration, usage and a
    bm25s build all list the target under the old key.
    WHEN the switch is on, the target is deleted with the real spelling, and
    residue runs with the real spelling and with the lower-case spelling.
    THEN the old-key corroboration row of the target is cleaned (ownership
    confirmed) while the control row stays, usage and bm25s are byte-identical
    and both are named in delete's one warning line, and both residue runs exit
    1 with exactly one other_key item for usage and one for bm25s.

    New behaviour: on r2 nothing scans another key, so the old-key stores are
    never looked at and residue answers clean.
    """

    if not filesystem_is_case_insensitive(sandbox.root):
        pytest.skip(
            "文件系统大小写敏感：两种写法是两个目录，本场景只在大小写不敏感的文件系统上有意义"
        )
    world = build_old_key_world(sandbox)
    usage_before = sha256_tree(world.usage)
    bm25s_before = sha256_tree(world.bm25s_key_dir)
    assert (
        count_rows(
            world.corroboration,
            "SELECT COUNT(*) FROM mentions WHERE memory_id = ?",
            (TARGET_ID,),
        )
        == 1
    ), "前置条件：旧 key 的 corroboration 应当有目标的一行"

    sandbox.set_cascade(True)
    deleted = sandbox.delete(TARGET_ID)
    line = one_warning_line(deleted, sandbox)
    assert deleted.out.strip() == f"Deleted {TARGET_ID}; rollback is unavailable", (
        f"delete 的 stdout 应保持基线形态：{deleted.out!r}"
    )
    for store in ("usage", "bm25s"):
        assert store in line, f"这一行应当点名无法确认归属的 {store}：{line!r}"

    assert (
        count_rows(
            world.corroboration,
            "SELECT COUNT(*) FROM mentions WHERE memory_id = ?",
            (TARGET_ID,),
        )
        == 0
    ), "归属已确认的旧 key corroboration 目标行应当被清理"
    assert (
        count_rows(
            world.corroboration,
            "SELECT COUNT(*) FROM mentions WHERE memory_id = ?",
            (CONTROL_ID,),
        )
        == 1
    ), "对照行必须留下"
    assert sha256_tree(world.usage) == usage_before, "无法确认归属的 usage 不得被改动"
    assert sha256_tree(world.bm25s_key_dir) == bm25s_before, (
        "无法确认归属的 bm25s 不得被改动"
    )

    for spelling in (world.real_vault, sandbox.root / "memvault"):
        run = sandbox.memfw("forget", "residue", TARGET_ID, "-r", str(spelling))
        assert run.rc == 1, (
            f"其他 key 下仍列出目标，residue 应以 1 退出（写法 {spelling.name}），"
            f"实际 {run.rc}：{run.out[:800]}"
        )
        report = run.json()
        assert report["state"] == "deleted", f"state 应为 deleted：{report}"
        assert report["clean"] is False, f"clean 应为假：{report}"
        assert sorted(report["residue"]) == ["bm25s", "usage"], (
            f"只有 usage 与 bm25s 应报残留：{report['residue']}"
        )
        assert run.err.strip() == "", (
            f"没有读取失败时 residue 的 stderr 必须为空：{run.err!r}"
        )
        for store in ("usage", "bm25s"):
            checks = other_key_checks(report, store)
            assert len(checks) == 1, (
                f"{store} 应当恰好一项 origin=other_key 的检查：{checks}"
            )
            check = checks[0]
            assert check["detail"] == "vault key " + world.key, (
                f"{store} 的 detail 应当点名旧 key：{check}"
            )
            assert check["residue"] is True, f"{store} 列出目标即残留：{check}"
            assert check.get("error") is None, f"能读出的库不得带 error：{check}"
            assert check.get("reason") is None, f"能读出的库不得带 reason：{check}"
            assert check["remedy"] == LISTS_REMEDY, (
                f"{store} 的 remedy 应为规格钉死的文本：{check['remedy']!r}"
            )
        assert other_key_checks(report, "corroboration") == [], (
            "已确认归属并清理的 corroboration 不得再报 other_key："
            f"{other_key_checks(report, 'corroboration')}"
        )
        assert host_paths_in(run.out, sandbox) == [], "residue 的 stdout 不得含主机路径"


def test_other_key_stores_that_do_not_list_the_memory_are_not_reported(
    sandbox: Sandbox,
) -> None:
    """Requirement: vault key 使用规范化后的真实路径（仅开关开启）
    Scenario: 升级前用其他写法写下的投影被确认或报 other_key

    The control of the same scenario: a store under another key that does not
    list the memory is not reported.  GIVEN a second, independent vault whose
    related projection was built into a registered external file.
    WHEN the target of this vault is deleted and residue runs.
    THEN delete prints no warning, residue exits 0 with no other_key item, and
    the other vault's store is byte-identical.

    Guard: it holds on the baseline as well, where nothing scans another key.
    """

    sandbox.init_vault()
    sandbox.add_target_and_control()
    other_vault = fresh_vault(sandbox, sandbox.root / "other-vault")
    external = build_external_related(
        sandbox, other_vault, sandbox.root / "outside-other" / "rel.sqlite"
    )
    registry = sandbox.registry_file()
    key = registry.name.split(".")[0]
    assert key != canonical_key(sandbox.vault), (
        f"前置条件：第二个 vault 的 key 必须与本 vault 的规范 key 不同：{key}"
    )
    assert (
        count_rows(
            external,
            "SELECT COUNT(*) FROM related_items WHERE source = 'memory' AND id = ?",
            (TARGET_ID,),
        )
        == 0
    ), "前置条件：另一个 key 下的库不得列出目标"
    before = sha256_tree(external)

    deleted = sandbox.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    assert deleted.err.strip() == "", (
        f"没有级联步骤失败时 delete 不应打提示：{deleted.err!r}"
    )

    run = sandbox.residue(TARGET_ID)
    assert run.rc == 0, (
        f"其他 key 下的库不列出目标时 residue 应干净退出（0），实际 {run.rc}：{run.out[:800]}"
    )
    report = run.json()
    assert report["clean"] is True, f"clean 应为真：{report}"
    assert report["residue"] == [], f"residue 列表应为空：{report['residue']}"
    assert other_key_checks(report) == [], (
        f"不列出目标的库不得报 other_key：{other_key_checks(report)}"
    )
    assert sha256_tree(external) == before, "另一个 key 下的库不得被改动"


def test_an_unreadable_other_key_usage_projection_is_reported_as_unverified(
    sandbox: Sandbox,
) -> None:
    """Requirement: vault key 使用规范化后的真实路径（仅开关开启）
    Scenario: 其他 key 下读不出时报 other_key + unverified

    Variant A: the usage projection under the old key is mode 0000.
    WHEN the target is deleted with the real spelling and residue runs.
    THEN delete commits and names usage in its one warning line, residue exits 1
    with one other_key usage item that is unverified / permission_denied and
    carries the unreadable remedy, the stderr summary line names
    `usage: permission_denied`, and the file is byte-identical afterwards.
    After the permission is restored the same item becomes the readable
    "lists the memory" shape and stderr is empty again.

    New behaviour: on r2 nothing scans another key.
    """

    if not filesystem_is_case_insensitive(sandbox.root):
        pytest.skip(
            "文件系统大小写敏感：两种写法是两个目录，本场景只在大小写不敏感的文件系统上有意义"
        )
    world = build_old_key_world(sandbox)
    usage_before = sha256_tree(world.usage)
    os.chmod(world.usage, 0o000)
    try:
        sandbox.set_cascade(True)
        deleted = sandbox.delete(TARGET_ID)
        run = sandbox.residue(TARGET_ID)
        assert run.rc == 1, (
            f"其他 key 下读不出的库按残留处理，residue 应以 1 退出，实际 {run.rc}：{run.out[:800]}"
        )
        report = run.json()
        checks = other_key_checks(report, "usage")
        assert len(checks) == 1, f"usage 应当恰好一项 other_key 检查：{checks}"
        check = checks[0]
        assert check["error"] == "unverified", f"读不出应报 unverified：{check}"
        assert check["reason"] == "permission_denied", f"权限错误应为 permission_denied：{check}"
        assert check["detail"] == "vault key " + world.key, f"detail 应点名旧 key：{check}"
        assert check["residue"] is True, f"读不出即残留：{check}"
        assert check["remedy"] == UNREADABLE_REMEDY, (
            f"读不出的 other_key 项应带规格钉死的 remedy：{check['remedy']!r}"
        )
        line = summary_line(run, sandbox)
        assert "usage: permission_denied" in line, f"汇总行应点名这一项：{line!r}"
        line = one_warning_line(deleted, sandbox)
        assert "usage" in line, f"delete 的提示应点名 usage：{line!r}"
    finally:
        os.chmod(world.usage, 0o600)

    assert sha256_tree(world.usage) == usage_before, "旧 key 下读不出的文件字节不得改变"
    restored = sandbox.residue(TARGET_ID)
    restored_report = restored.json()
    restored_checks = other_key_checks(restored_report, "usage")
    assert len(restored_checks) == 1, f"恢复权限后应当仍恰好一项：{restored_checks}"
    assert restored_checks[0].get("error") is None, (
        f"恢复权限后该项应变回可读形状：{restored_checks[0]}"
    )
    assert restored_checks[0]["remedy"] == LISTS_REMEDY, (
        f"恢复权限后应带「列出该 id」的 remedy：{restored_checks[0]['remedy']!r}"
    )
    assert restored.err.strip() == "", (
        f"没有读取失败时 residue 的 stderr 必须为空：{restored.err!r}"
    )


def test_an_unreadable_other_key_bm25s_directory_is_reported_as_unverified(
    sandbox: Sandbox,
) -> None:
    """Requirement: vault key 使用规范化后的真实路径（仅开关开启）
    Scenario: 其他 key 下读不出时报 other_key + unverified

    Variant B: the bm25s key directory of the old key is mode 0000.
    WHEN the target is deleted with the real spelling and residue runs.
    THEN delete commits and names bm25s in its one warning line, residue exits 1
    with one other_key bm25s item that is unverified / permission_denied, the
    stderr summary line names `bm25s: permission_denied`, the usage item of the
    same key stays the readable "lists the memory" shape, and the directory is
    byte-identical afterwards.

    New behaviour: on r2 nothing scans another key.
    """

    if not filesystem_is_case_insensitive(sandbox.root):
        pytest.skip(
            "文件系统大小写敏感：两种写法是两个目录，本场景只在大小写不敏感的文件系统上有意义"
        )
    world = build_old_key_world(sandbox)
    bm25s_before = sha256_tree(world.bm25s_key_dir)
    os.chmod(world.bm25s_key_dir, 0o000)
    try:
        sandbox.set_cascade(True)
        deleted = sandbox.delete(TARGET_ID)
        run = sandbox.residue(TARGET_ID)
        assert run.rc == 1, (
            f"其他 key 下读不出的库按残留处理，residue 应以 1 退出，实际 {run.rc}：{run.out[:800]}"
        )
        report = run.json()
        checks = other_key_checks(report, "bm25s")
        assert len(checks) == 1, f"bm25s 应当恰好一项 other_key 检查：{checks}"
        check = checks[0]
        assert check["error"] == "unverified", f"读不出应报 unverified：{check}"
        assert check["reason"] == "permission_denied", f"权限错误应为 permission_denied：{check}"
        assert check["detail"] == "vault key " + world.key, f"detail 应点名旧 key：{check}"
        assert check["residue"] is True, f"读不出即残留：{check}"
        assert check["remedy"] == UNREADABLE_REMEDY, (
            f"读不出的 other_key 项应带规格钉死的 remedy：{check['remedy']!r}"
        )
        usage_checks = other_key_checks(report, "usage")
        assert len(usage_checks) == 1, f"usage 应当恰好一项 other_key 检查：{usage_checks}"
        assert usage_checks[0].get("error") is None, (
            f"可读的 usage 不得带 error：{usage_checks[0]}"
        )
        assert usage_checks[0]["remedy"] == LISTS_REMEDY, (
            f"可读的 usage 应带「列出该 id」的 remedy：{usage_checks[0]['remedy']!r}"
        )
        line = summary_line(run, sandbox)
        assert "bm25s: permission_denied" in line, f"汇总行应点名这一项：{line!r}"
        line = one_warning_line(deleted, sandbox)
        assert "bm25s" in line, f"delete 的提示应点名 bm25s：{line!r}"
    finally:
        os.chmod(world.bm25s_key_dir, 0o700)

    assert sha256_tree(world.bm25s_key_dir) == bm25s_before, (
        "旧 key 下读不出的目录内容不得改变"
    )


def test_an_unparseable_other_key_registry_is_reported_as_unverified_for_related_and_catalog(
    sandbox: Sandbox,
) -> None:
    """Requirement: vault key 使用规范化后的真实路径（仅开关开启）
    Scenario: 其他 key 下读不出时报 other_key + unverified

    Variant C: the registry file of the old key holds `{not json`.
    WHEN the target is deleted with the real spelling and residue runs.
    THEN delete commits and names related and catalog in its one warning line,
    residue exits 1 with one other_key item for related and one for catalog,
    both unverified / parse_error with the unreadable remedy, the stderr summary
    line names both, and nothing under the old key is modified.

    New behaviour: on r2 nothing scans another key.

    The registry file of the old key is written by this case: with the switch
    off the build commands write no registry, so a pre-upgrade registry under
    the old key can only be reproduced by writing the file the older version
    would have written.  Its name is the key the public commands computed.
    """

    if not filesystem_is_case_insensitive(sandbox.root):
        pytest.skip(
            "文件系统大小写敏感：两种写法是两个目录，本场景只在大小写不敏感的文件系统上有意义"
        )
    world = build_old_key_world(sandbox)
    world.registry_dir.mkdir(parents=True, exist_ok=True)
    registry = world.registry_dir / (world.key + ".json")
    registry.write_text("{not json", encoding="utf-8")
    usage_before = sha256_tree(world.usage)
    bm25s_before = sha256_tree(world.bm25s_key_dir)
    registry_before = registry.read_bytes()

    sandbox.set_cascade(True)
    deleted = sandbox.delete(TARGET_ID)
    run = sandbox.residue(TARGET_ID)
    assert run.rc == 1, (
        f"其他 key 下读不出的登记表按残留处理，residue 应以 1 退出，实际 {run.rc}：{run.out[:800]}"
    )
    report = run.json()
    for store in ("related", "catalog"):
        checks = other_key_checks(report, store)
        assert len(checks) == 1, f"{store} 应当恰好一项 other_key 检查：{checks}"
        check = checks[0]
        assert check["error"] == "unverified", f"登记表读不出应报 unverified：{check}"
        assert check["reason"] == "parse_error", f"解析失败应为 parse_error：{check}"
        assert check["detail"] == "vault key " + world.key, f"detail 应点名旧 key：{check}"
        assert check["residue"] is True, f"读不出即残留：{check}"
        assert check["remedy"] == UNREADABLE_REMEDY, (
            f"读不出的 other_key 项应带规格钉死的 remedy：{check['remedy']!r}"
        )
    line = summary_line(run, sandbox)
    for pair in ("related: parse_error", "catalog: parse_error"):
        assert pair in line, f"汇总行应含 {pair}：{line!r}"
    line = one_warning_line(deleted, sandbox)
    for store in ("related", "catalog"):
        assert store in line, f"delete 的提示应点名 {store}：{line!r}"

    assert sha256_tree(world.usage) == usage_before, "旧 key 下的 usage 不得被改动"
    assert sha256_tree(world.bm25s_key_dir) == bm25s_before, "旧 key 下的 bm25s 不得被改动"
    assert registry.read_bytes() == registry_before, (
        "residue 是只读命令，不得改写其他 key 的登记表"
    )
