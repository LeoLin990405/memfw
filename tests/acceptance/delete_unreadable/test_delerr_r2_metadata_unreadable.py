"""Requirement 2: 元数据读不到的条目在两版 Python 上一致地跳过.

Spec: openspec-draft changes/fix-delete-apply-unreadable-traceback,
specs/memory-delete/spec.md, scenarios S5-S9 (numbered in spec order).

The suite is run once per interpreter (py3.14 and py3.11), each run on its own
freshly built vault; every scenario expects the same result on both.  S5 and
S6 compare against the v0.8.2 / py3.14 recording, as the spec prescribes.
"""

from __future__ import annotations

import os

from delerr_goldens import GOLDENS
from delerr_support import (
    TARGET_ID,
    Run,
    World,
    assert_deleted,
    assert_matches_golden,
    assert_no_leak,
    assert_vault_unreadable,
    precondition_content_unreadable,
    precondition_dangling,
    precondition_dir_unlistable,
    precondition_listed_but_unstatable,
    precondition_metadata_unreadable,
    prepare_dangling,
    prepare_data_0000,
    prepare_dir_0000,
    prepare_link_into_locked_dir,
    prepare_read_only_dir,
    require_non_root,
)


def _delete(world: World) -> Run:
    return world.memfw("delete", TARGET_ID, "--apply", "-r", str(world.vault))


def test_s05_symlink_target_in_mode_0000_dir(world: World) -> None:
    """S5 符号链接的目标在 0000 目录里: exit 0, the one success line, empty stderr.

    Requirement: 元数据读不到的条目在两版 Python 上一致地跳过
    Scenario: 符号链接的目标在 0000 目录里
    """

    require_non_root()
    lock = prepare_link_into_locked_dir(world)
    lock()
    link = world.vault / "attachments" / "link.bin"
    precondition_metadata_unreadable(link)

    run = _delete(world)
    world.restore()

    assert_no_leak(run, world, names=("link.bin", "inner.bin"))
    assert_matches_golden(run, GOLDENS["link_into_locked_dir_apply"], "S5 链接目标在 0000 目录")
    assert_deleted(world)
    assert link.is_symlink() and link.read_bytes() == b"synthetic locked bytes\n", (
        "删除改动了 attachments/link.bin"
    )


def test_s06_read_but_no_search_dir(world: World) -> None:
    """S6 有 r 无 x 的目录 (attachments/ 0444 holding one file): delete succeeds.

    Requirement: 元数据读不到的条目在两版 Python 上一致地跳过
    Scenario: 有 r 无 x 的目录
    """

    require_non_root()
    lock = prepare_read_only_dir(world)
    lock()
    directory = world.vault / "attachments"
    precondition_listed_but_unstatable(directory, "inner.bin")

    run = _delete(world)
    world.restore()

    assert_no_leak(run, world, names=("inner.bin",))
    assert_matches_golden(run, GOLDENS["read_only_dir_apply"], "S6 有 r 无 x 的目录")
    assert_deleted(world)
    assert (directory / "inner.bin").read_bytes() == b"synthetic attachment bytes\n"


def test_s07_mode_0000_dir_still_skipped(world: World) -> None:
    """S7 0000 目录照旧静默跳过: same as v0.8.2.

    Requirement: 元数据读不到的条目在两版 Python 上一致地跳过
    Scenario: 0000 目录照旧静默跳过
    """

    require_non_root()
    lock = prepare_dir_0000(world)
    lock()
    directory = world.vault / "attachments"
    precondition_dir_unlistable(directory)

    run = _delete(world)
    world.restore()

    assert_no_leak(run, world, names=("inner.bin",))
    assert_matches_golden(run, GOLDENS["dir_0000_apply"], "S7 0000 目录")
    assert_deleted(world)
    assert (directory / "inner.bin").read_bytes() == b"synthetic attachment bytes\n"


def test_s08_dangling_symlink_still_skipped(world: World) -> None:
    """S8 悬空符号链接照旧跳过: same as v0.8.2 (no permission change, runs as root too).

    Requirement: 元数据读不到的条目在两版 Python 上一致地跳过
    Scenario: 悬空符号链接照旧跳过
    """

    prepare_dangling(world)()
    link = world.vault / "attachments" / "dangling.bin"
    precondition_dangling(link)

    run = _delete(world)

    assert_no_leak(run, world, names=("dangling.bin",))
    assert_matches_golden(run, GOLDENS["dangling_apply"], "S8 悬空符号链接")
    assert_deleted(world)
    assert link.is_symlink(), "删除移走了悬空符号链接"


def test_s09_stat_ok_but_content_unreadable_is_not_skipped(world: World) -> None:
    """S9 元数据可读但内容读不到的条目不算跳过: handled as requirement 1.

    Requirement: 元数据读不到的条目在两版 Python 上一致地跳过
    Scenario: 元数据可读但内容读不到的条目不算跳过
    """

    require_non_root()
    lock = prepare_data_0000(world)
    before = world.snapshot()
    lock()
    data = world.vault / "attachments" / "data.bin"
    assert os.stat(data.parent).st_mode & 0o700 == 0o700, "前置条件不成立：所在目录权限应正常"
    precondition_content_unreadable(data)

    run = _delete(world)
    world.restore()

    assert_vault_unreadable(run, world, before, names=("data.bin",))
