"""Requirement: 三个入口统一错误映射 (3 scenarios + the missing-database clause)."""

from __future__ import annotations

import _tamper as tamper
import pytest
from _support import (
    ENTRIES,
    Request,
    assert_same_as_reference,
    assert_unavailable,
    mcp_session,
    related_cli,
    related_rows_any,
    run_three,
)


@pytest.mark.parametrize("entry", ENTRIES)
def test_r4_s1_locked_database(scenes, entry: str) -> None:
    """Requirement: 三个入口统一错误映射
    Scenario: 派生库被锁

    Another process holds BEGIN EXCLUSIVE on the database during the query.
    For the MCP entries the same server process then answers again once the
    lock is gone.
    """

    scene = scenes.standard()
    vault = scene.reset()
    paths = [scene.vault, scene.db]
    if entry == "cli":
        with tamper.exclusive_lock(scene.db):
            locked = related_cli("m-pub", vault=vault)
        assert_unavailable(locked, paths=paths)
        again = related_cli("m-pub", vault=vault)
        assert [row["id"] for row in related_rows_any(again)] == ["m-sh"], again.describe()
        return
    with mcp_session(vault, fleet=(entry == "fleet")) as session:
        with tamper.exclusive_lock(scene.db):
            locked_reply = session.related("m-pub")
        assert_unavailable(locked_reply, paths=paths)
        assert session.alive(), f"[{entry}] the MCP server exited after the locked query"
        again_reply = session.related("m-pub")
        assert session.alive(), f"[{entry}] the MCP server exited"
        assert [row["id"] for row in related_rows_any(again_reply)] == ["m-sh"], (
            f"[{entry}] the query after the lock was released must succeed: {again_reply.raw}"
        )


@pytest.mark.parametrize("entry", ENTRIES)
def test_r4_s2_missing_edges_table(scenes, entry: str) -> None:
    """Requirement: 三个入口统一错误映射
    Scenario: 派生库缺 related_edges 表

    派生库例外: ``DROP TABLE related_edges`` (table-name dependency).
    """

    scene = scenes.no_edges_table()
    vault = scene.reset()
    if entry == "cli":
        outcome: object = related_cli("m-pub", vault=vault)
    else:
        with mcp_session(vault, fleet=(entry == "fleet")) as session:
            outcome = session.related("m-pub")
    assert_unavailable(outcome, paths=[scene.vault, scene.db])


def test_r4_s3_healthy_database_three_entries_agree(scenes) -> None:
    """Requirement: 三个入口统一错误映射
    Scenario: 健康派生库三个入口结论一致
    """

    results = run_three(scenes.standard(), [Request("m-pub", 10)])
    rows = {entry: related_rows_any(outcomes[0]) for entry, (outcomes, _) in results.items()}
    for entry, found in rows.items():
        assert [row["id"] for row in found] == ["m-sh"], f"[{entry}] {found}"
    keys = ("title", "path", "score", "methods", "evidence")
    reference = {key: rows["cli"][0][key] for key in keys}
    for entry in ("native", "fleet"):
        assert {key: rows[entry][0][key] for key in keys} == reference, (
            f"[{entry}] differs from the CLI: {rows[entry][0]} vs {rows['cli'][0]}"
        )


@pytest.mark.parametrize("entry", ENTRIES)
def test_r4_extra_missing_database_same_as_v082(scenes, refs, entry: str) -> None:
    """Requirement: 三个入口统一错误映射
    Clause: 派生库不存在时，三个入口 SHALL 与 v0.8.2 相同（空邻居列表）.
    """

    scene = scenes.missing_db()
    outcomes = assert_same_as_reference(
        scene, entry, [Request("m-pub")], refs.v082(), compare_db=False
    )
    assert related_rows_any(outcomes[0]) == [], f"[{entry}] expected an empty neighbour list"
    assert not scene.db.exists(), f"[{entry}] a database was created by a read"
