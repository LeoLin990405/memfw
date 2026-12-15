"""Requirement: 判定路径只读读取派生库 (3 scenarios)."""

from __future__ import annotations

import os
import stat

import _tamper as tamper
import pytest
from _support import (
    ENTRIES,
    Request,
    assert_unavailable,
    db_state,
    mcp_session,
    parse_related,
    related_cli,
    related_rows_any,
)


def _run_entry(scene, entry: str, request: Request) -> object:
    """One query through one entry on the scene as it is now (no reset)."""

    if entry == "cli":
        return related_cli(request.subject, vault=scene.vault, limit=request.limit)
    with mcp_session(scene.vault, fleet=(entry == "fleet")) as session:
        return session.related(request.subject, request.limit)


@pytest.mark.parametrize("entry", ENTRIES)
def test_r2_s1_old_schema_database_is_not_written(scenes, entry: str) -> None:
    """Requirement: 判定路径只读读取派生库
    Scenario: 读旧 schema 派生库不改文件

    The old schema (related_items without tenant/scope) is made by dropping the
    two columns from a built database: no released memfw writes that schema
    (see README, spec gaps).  Column dependency: related_items.tenant/scope.
    """

    scene = scenes.old_schema()
    scene.reset()
    assert not tamper.has_columns(scene.db, "related_items", "tenant"), "FIXTURE: not old schema"
    assert not tamper.has_columns(scene.db, "related_items", "scope"), "FIXTURE: not old schema"
    before = db_state(scene.db)
    outcome = _run_entry(scene, entry, Request("m-pub"))
    after = db_state(scene.db)
    ids = [row["id"] for row in related_rows_any(outcome)]
    assert "m-sh" in ids, f"[{entry}] neighbours must be returned normally: {ids}"
    assert after["sha256"] == before["sha256"], f"[{entry}] the derived database was rewritten"
    assert after["listing"] == before["listing"], (
        f"[{entry}] the directory listing changed: {before['listing']} -> {after['listing']}"
    )
    assert after["side_files"] == [], f"[{entry}] side files appeared: {after['side_files']}"


def test_r2_s2_read_only_old_schema_database(scenes) -> None:
    """Requirement: 判定路径只读读取派生库
    Scenario: 只读权限的旧 schema 派生库

    The old-schema database sits alone in its own directory (``live/ro``), so
    the directory can be made 0555 without touching the vault.
    """

    scene = scenes.old_schema_outside()
    scene.reset()
    folder = scene.live / "ro"
    db = folder / "related.sqlite"
    assert not tamper.has_columns(db, "related_items", "tenant"), "FIXTURE: not old schema"
    db.chmod(0o444)
    folder.chmod(0o555)
    try:
        assert not os.access(db, os.W_OK) or os.geteuid() == 0, "FIXTURE: file still writable"
        before = db_state(db)
        run = related_cli("m-pub", vault=scene.vault, related_db=db)
        after = db_state(db)
    finally:
        folder.chmod(stat.S_IRWXU)
        db.chmod(stat.S_IRUSR | stat.S_IWUSR)
    payload = parse_related(run)
    assert "m-sh" in [row["id"] for row in payload["related"]], run.describe()
    assert after == before, f"the read-only database changed: {before} -> {after}"


@pytest.mark.parametrize("entry", ENTRIES)
def test_r2_s3_not_sqlite_fails_closed_and_is_kept(scenes, entry: str) -> None:
    """Requirement: 判定路径只读读取派生库
    Scenario: 派生库不是 SQLite
    """

    scene = scenes.not_sqlite()
    scene.reset()
    before = db_state(scene.db)
    outcome = _run_entry(scene, entry, Request("m-pub"))
    after = db_state(scene.db)
    assert_unavailable(outcome, paths=[scene.vault, scene.db])
    assert after["sha256"] == before["sha256"], f"[{entry}] the file was rewritten"
    assert after["side_files"] == [], f"[{entry}] side files appeared: {after['side_files']}"
