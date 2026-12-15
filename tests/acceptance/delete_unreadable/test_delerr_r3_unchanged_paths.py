"""Requirement 3: 成功路径与其他失败路径与 v0.8.2 一致.

Spec: openspec-draft changes/fix-delete-apply-unreadable-traceback,
specs/memory-delete/spec.md, scenarios S10-S12 (numbered in spec order).
"""

from __future__ import annotations

from collections.abc import Callable

from delerr_goldens import GOLDENS
from delerr_support import (
    ABSENT_ID,
    KEEP_ID,
    TARGET_ID,
    UNREADABLE_LINE,
    UNREADABLE_RC,
    World,
    assert_deleted,
    assert_matches_golden,
    assert_no_leak,
    precondition_content_unreadable,
    prepare_keep_0000,
    require_non_root,
    snapshot_diff,
)


def test_s10_golden_dry_run(world: World) -> None:
    """S10 正常删除与 dry-run 金样 (1/2): delete m-del --dry-run.

    Requirement: 成功路径与其他失败路径与 v0.8.2 一致
    Scenario: 正常删除与 dry-run 金样
    """

    run = world.memfw("delete", TARGET_ID, "--dry-run", "-r", str(world.vault))

    assert_no_leak(run, world)
    assert_matches_golden(run, GOLDENS["plain_dry_run"], "S10 dry-run")
    assert world.memory_file(TARGET_ID).is_file(), "dry-run 删掉了 m-del"


def test_s10_golden_apply(world: World) -> None:
    """S10 正常删除与 dry-run 金样 (2/2): dry-run, then --apply on the same vault.

    Requirement: 成功路径与其他失败路径与 v0.8.2 一致
    Scenario: 正常删除与 dry-run 金样
    """

    world.memfw("delete", TARGET_ID, "--dry-run", "-r", str(world.vault))
    run = world.memfw("delete", TARGET_ID, "--apply", "-r", str(world.vault))

    assert_no_leak(run, world)
    assert_matches_golden(run, GOLDENS["plain_apply"], "S10 apply")
    assert_deleted(world)


def test_s11_nonexistent_id(world: World) -> None:
    """S11 不存在的 id: the MemfwError output of v0.8.2, byte for byte.

    Requirement: 成功路径与其他失败路径与 v0.8.2 一致
    Scenario: 不存在的 id
    """

    before = world.snapshot()
    run = world.memfw("delete", ABSENT_ID, "--apply", "-r", str(world.vault))

    assert_no_leak(run, world)
    assert_matches_golden(run, GOLDENS["nonexistent_apply"], "S11 不存在的 id")
    diff = snapshot_diff(before["vault"], world.snapshot()["vault"])
    assert not diff, "删除不存在的 id 改动了 vault：\n" + "\n".join(diff)


def test_s12_unreadable_file_and_nonexistent_id(
    world: World, record_testsuite_property: Callable[[str, object], None]
) -> None:
    """S12 读不到的文件与不存在的 id 同时出现.

    Requirement: 成功路径与其他失败路径与 v0.8.2 一致
    Scenario: 读不到的文件与不存在的 id 同时出现

    The spec allows either the S11 output or the one vault_unreadable line
    (exit 2), and never a traceback.  Which one is left to the developer's
    design notes, which this black-box suite does not read; the test accepts
    exactly those two shapes.  One pytest run sees one interpreter, so "both
    interpreters agree" is not provable here: two green runs could have taken
    different branches.  The branch taken is recorded as the junit suite property
    ``s12_branch`` (run with --junitxml and compare the two files; README.md).
    """

    require_non_root()
    lock = prepare_keep_0000(world)
    before = world.snapshot()
    lock()
    precondition_content_unreadable(world.memory_file(KEEP_ID))

    run = world.memfw("delete", ABSENT_ID, "--apply", "-r", str(world.vault))
    world.restore()

    nonexistent = GOLDENS["nonexistent_apply"]
    as_nonexistent = (
        run.rc == nonexistent["rc"]
        and run.out_bytes == str(nonexistent["stdout"]).encode()
        and run.err_bytes == str(nonexistent["stderr"]).encode()
    )
    as_unreadable = (
        run.rc == UNREADABLE_RC
        and run.out_bytes == b""
        and run.err_bytes == (UNREADABLE_LINE + "\n").encode()
    )
    branch = "nonexistent" if as_nonexistent else "vault_unreadable" if as_unreadable else "other"
    record_testsuite_property("s12_branch", branch)
    assert_no_leak(run, world, names=(KEEP_ID,))
    assert as_nonexistent or as_unreadable, (
        "输出既不是「不存在的 id」金样，也不是一行 error: vault_unreadable（退出码 2）\n"
        + run.describe()
    )
    assert not world.pending_file().exists(), "失败后留下了 .pending.json"
    after = world.snapshot()
    diff = snapshot_diff(before["vault"], after["vault"])
    diff += snapshot_diff(before["home"], after["home"])
    assert not diff, "失败的删除改动了 vault / 派生库：\n" + "\n".join(diff)
