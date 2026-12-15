"""Requirement 1: 内容读不到的普通文件让删除失败关闭且只报一行.

Spec: openspec-draft changes/fix-delete-apply-unreadable-traceback,
specs/memory-delete/spec.md, scenarios S1-S4 (numbered in spec order).
"""

from __future__ import annotations

from delerr_goldens import GOLDENS
from delerr_support import (
    CONCEPT_REL,
    CONCEPT_TEXT,
    KEEP_ID,
    TARGET_ID,
    Run,
    World,
    assert_deleted,
    assert_matches_golden,
    assert_no_leak,
    assert_vault_unreadable,
    precondition_content_unreadable,
    prepare_concept_0000,
    prepare_keep_0000,
    prepare_link_to_0000_file,
    require_non_root,
)


def _delete(world: World) -> Run:
    return world.memfw("delete", TARGET_ID, "--apply", "-r", str(world.vault))


def test_s01_memory_file_mode_0000(world: World) -> None:
    """S1 权限 0000 的记忆文件: one line, exit 2, nothing written.

    Requirement: 内容读不到的普通文件让删除失败关闭且只报一行
    Scenario: 权限 0000 的记忆文件
    """

    require_non_root()
    lock = prepare_keep_0000(world)
    before = world.snapshot()
    lock()
    precondition_content_unreadable(world.memory_file(KEEP_ID))

    run = _delete(world)
    world.restore()

    assert_vault_unreadable(run, world, before, names=(KEEP_ID,))


def test_s02_symlink_to_mode_0000_file(world: World) -> None:
    """S2 指向 0000 文件的符号链接 (target outside the vault, its directory open).

    Requirement: 内容读不到的普通文件让删除失败关闭且只报一行
    Scenario: 指向 0000 文件的符号链接
    """

    require_non_root()
    lock = prepare_link_to_0000_file(world)
    before = world.snapshot()
    lock()
    link = world.vault / "attachments" / "link.bin"
    precondition_content_unreadable(link)

    run = _delete(world)
    world.restore()

    assert_vault_unreadable(run, world, before, names=("link.bin", "target.bin"))


def test_s03_delete_succeeds_after_restore(world: World) -> None:
    """S3 恢复权限后删除成功: byte-identical to v0.8.2 on the same vault.

    Requirement: 内容读不到的普通文件让删除失败关闭且只报一行
    Scenario: 恢复权限后删除成功
    """

    require_non_root()
    prepare_keep_0000(world)()
    precondition_content_unreadable(world.memory_file(KEEP_ID))
    _delete(world)  # the S1 step; its output is S1's business
    world.restore()
    assert world.memory_file(TARGET_ID).is_file(), (
        "前置条件不成立：第一次（读不到文件时的）删除已经删掉了 m-del"
    )

    run = _delete(world)

    assert_no_leak(run, world)
    assert_matches_golden(run, GOLDENS["after_restore_apply"], "S3 恢复权限后删除")
    assert_deleted(world)


def test_s04_unreadable_concept_does_not_block(world: World) -> None:
    """S4 concepts 下读不到的文件照旧不挡删除: same as v0.8.2 (success).

    Requirement: 内容读不到的普通文件让删除失败关闭且只报一行
    Scenario: concepts 下读不到的文件照旧不挡删除
    """

    require_non_root()
    lock = prepare_concept_0000(world)
    lock()
    concept = world.vault / CONCEPT_REL
    precondition_content_unreadable(concept)

    run = _delete(world)
    world.restore()

    assert_no_leak(run, world)
    assert_matches_golden(run, GOLDENS["concept_0000_apply"], "S4 concepts 0000")
    assert_deleted(world)
    assert concept.read_text(encoding="utf-8") == CONCEPT_TEXT, "删除改动了 concepts/c-alpha.md"
