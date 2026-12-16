"""memory-delete spec, Requirement: 删除级联清理 typed-edge 投影.

With ``delete.cascade_derived`` on (the default) the cascade after a committed
delete removes every row of this vault's typed-edge projection that has the
deleted memory as an endpoint (``source_kind='memory' AND source=<id>`` or
``target_kind='memory' AND target=<id>``) and leaves every other row alone.
A projection that cannot be read, or whose schema or ``vault_identity`` does
not match, is not touched: the delete still succeeds and the one G3 warning
line names ``edges``.  ``memfw recover`` replays the step.

Question Q1 (ruled 2026-12-15 as recommended): ``m-keep`` refers to ``m-del``
with ``related: [m-del]`` (a memory-kind incoming edge, which must go) and
keeps ``about: [m-del]`` (a concept node named "m-del", not an endpoint of
the memory, which must stay).
"""

from __future__ import annotations

import os
import signal

import pytest
from cascade_followups_capture import FAIL_STATES, make_fail_state, restore
from cascade_followups_golden import GOLDEN
from cascade_followups_support import (
    KEEP,
    TARGET,
    Sandbox,
    assert_one_delete_warning,
    assert_world_edges,
    endpoint_rows,
    other_rows,
    sha256_file,
    tree_digest,
)


def test_md_r1_s1_delete_leaves_no_edge_with_the_deleted_memory_as_endpoint(
    built_world: Sandbox,
) -> None:
    """Requirement: 删除级联清理 typed-edge 投影
    Scenario: 删除后不留以被删记忆为端点的边

    GIVEN the 通用约定 vault after graph rebuild; the rows that are not
    endpoints of m-del are recorded (ORDER BY relation, source, target).
    WHEN m-del is deleted.
    THEN no row has m-del as an endpoint (including m-keep -related-> m-del),
    every other row is identical to before, including the concept-kind row
    m-keep -about-> "m-del" (Q1), exit code 0 and stderr empty.

    New behaviour: v0.8.2 has no edges step, so all four endpoint rows stay.
    """

    before = built_world.edge_rows()
    assert_world_edges(before)
    kept_before = other_rows(before)

    run = built_world.delete()
    after = built_world.edge_rows()

    assert run.rc == 0, f"删除应成功：{run}"
    assert not built_world.memory_file(TARGET).exists(), "m-del 应已被删除"
    assert endpoint_rows(after) == [], f"投影里不应再有以 m-del 为端点的行：{endpoint_rows(after)}"
    assert after == kept_before, (
        f"其余行应与删除前逐行相同：\n删除前（非端点行）：{kept_before}\n删除后：{after}"
    )
    concept_rows = [
        row
        for row in after
        if row["source"] == KEEP and row["target"] == TARGET and row["target_kind"] == "concept"
    ]
    assert len(concept_rows) == 1, (
        f"m-keep 的 about: [m-del]（concept 节点）不是端点，应保留：{after}"
    )
    assert run.err == "", f"stderr 应为空：{run.err!r}"


@pytest.mark.parametrize("state", FAIL_STATES)
def test_md_r1_s2_an_unreadable_projection_fails_closed(built_world: Sandbox, state: str) -> None:
    """Requirement: 删除级联清理 typed-edge 投影
    Scenario: 投影读不了时失败关闭

    GIVEN the 通用约定 vault after graph rebuild, its projection put into one
    of five states, one vault each: file mode 0000; the edges/ directory mode
    0000; the projection path is a symlink to a SQLite file elsewhere (a copy
    of this vault's own projection); the file is not SQLite; the projection of
    another synthetic vault copied over it (identity mismatch).
    WHEN m-del is deleted.
    THEN the delete succeeds (m-del is gone) with the exit code v0.8.2 gives
    for the same operation (golden), stderr is exactly one line starting with
    the G3 delete warning whose parenthesised step names include ``edges``,
    without traceback or temporary path, and the projection file (and the
    symlink target) keeps its sha256.

    New behaviour: v0.8.2 prints no warning (it never looks at the projection).
    """

    info = make_fail_state(built_world, state)
    try:
        run = built_world.delete()
    finally:
        restore(info)

    assert not built_world.memory_file(TARGET).exists(), f"[{state}] m-del 应已被删除：{run}"
    expected_rc = GOLDEN["fail_state_delete_rc"][state]
    assert run.rc == expected_rc, f"[{state}] 退出码应与 v0.8.2 相同（{expected_rc}）：{run}"
    names = assert_one_delete_warning(run, built_world)
    assert "edges" in names, f"[{state}] 警告行括号内的步骤名应含 edges：{run.err!r}"
    after = {path: sha256_file(path) for path in info["files"]}
    assert after == info["before"], f"[{state}] 投影文件（及符号链接目标）的字节不应改变"
    if "link" in info:
        link, target = info["link"]
        assert link.is_symlink() and os.readlink(link) == target, (
            f"[{state}] 投影路径应仍是指向原目标的符号链接"
        )


def test_md_r1_s3_recover_finishes_the_edges_step_after_a_kill(built_world: Sandbox) -> None:
    """Requirement: 删除级联清理 typed-edge 投影
    Scenario: 清边前被杀，recover 补做

    GIVEN the 通用约定 vault after graph rebuild; the delete runs under a
    PEP 578 audit hook that SIGKILLs the process the first time it opens a
    database in the typed-edge projection directory after m-del's file is gone
    (DELETE committed, edges step not yet run).
    WHEN ``memfw recover -r <vault>`` runs.
    THEN no row has m-del as an endpoint and every other row is unchanged;
    a second ``memfw recover`` changes no file (vault and HOME, byte for byte).

    The G3 acceptance suites have no black-box way to stop a delete between
    the commit and one cascade step (their recover case is a developer unit
    test with a hook inside memfw), so this suite injects the kill from
    outside, through the standard-library ``sqlite3.connect`` audit event; see
    README "Kill injection".

    New behaviour: on v0.8.2 the delete never opens the projection, so the
    kill never fires and the rows stay.
    """

    before = built_world.edge_rows()
    assert_world_edges(before)
    kept_before = other_rows(before)

    killed, marker = built_world.delete_killed_before_edges()
    assert killed.rc == -signal.SIGKILL and marker.is_file(), (
        "删除提交后应在打开 typed-edge 投影时被注入的 SIGKILL 终止；"
        f"实际退出码 {killed.rc}，标记文件存在={marker.is_file()}：{killed}"
    )
    assert not built_world.memory_file(TARGET).exists(), (
        "被杀时 DELETE 应已提交（m-del 文件已不在）"
    )
    assert len(endpoint_rows(built_world.edge_rows())) == len(endpoint_rows(before)), (
        "前置条件：被杀时 edges 步骤尚未执行，端点行应仍在"
    )

    first = built_world.recover()
    assert first.rc == 0, f"memfw recover 应成功：{first}"
    after = built_world.edge_rows()
    assert endpoint_rows(after) == [], (
        f"recover 后不应再有以 m-del 为端点的行：{endpoint_rows(after)}"
    )
    assert after == kept_before, f"recover 后其余行应不变：\n前：{kept_before}\n后：{after}"

    snapshot = (tree_digest(built_world.vault), tree_digest(built_world.home))
    second = built_world.recover()
    assert second.rc == 0, f"第二次 memfw recover 应成功：{second}"
    assert (tree_digest(built_world.vault), tree_digest(built_world.home)) == snapshot, (
        "第二次 recover 不应改变任何文件（幂等）"
    )
