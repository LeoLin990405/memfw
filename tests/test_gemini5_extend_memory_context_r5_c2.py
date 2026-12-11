"""TDD tests for rev5 C2: closing re-verifies historical ids per-item without SQL scope_hash."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.ports.context import MAX_CLOSING_CITED_IDS
from memfw.runtime import build_runtime
from memfw.usage import projection_path

NOW = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))


def _make_vault(
    tmp_path: Path,
    *,
    extended: bool = True,
    recall: bool = False,
    metering: bool = True,
    usage_enabled: bool = True,
    record_access: bool = False,
    task_cfg: Any = None,
) -> Repository:
    root = tmp_path / "vault"
    repo = Repository(root, clock=lambda: NOW)
    repo.init()
    cfg = repo.read_config()
    ctx_cfg: dict[str, Any] = {
        "extended": extended,
        "recall": recall,
        "metering": metering,
    }
    if task_cfg is not None:
        ctx_cfg["task"] = task_cfg
    cfg["runtime"] = {
        "record_access": record_access,
        "usage": {"enabled": usage_enabled},
        "context": ctx_cfg,
    }
    repo.configure(cfg)
    return repo


def _returned_ids(pack: dict[str, Any]) -> list[str]:
    return [entry["id"] for slot in pack["slots"] for entry in slot["entries"]]


def test_c2_revocation_keeps_shared_and_drops_private_on_start_and_closing(
    tmp_path: Path,
) -> None:
    """Spec scenario: revoking local-private keeps shared id in cited_ids and evidence."""

    repo = _make_vault(tmp_path)
    repo.add(
        "Private Alpha",
        "synthetic-c2-rev5 private one",
        memory_id="m-p1",
        layer=Layer.ANCHOR,
        privacy="local-private",
    )
    repo.add(
        "Private Beta",
        "synthetic-c2-rev5 private two",
        memory_id="m-p2",
        layer=Layer.ANCHOR,
        privacy="local-private",
    )
    repo.add(
        "Shared Gamma",
        "synthetic-c2-rev5 shared one",
        memory_id="m-s1",
        layer=Layer.ANCHOR,
        privacy="shared",
    )

    rt_local = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared", "local-private"}),
        record_access=False,
    )
    rt_local.usage_clock = lambda: NOW

    start_pack = rt_local.memory_context(
        v=2,
        phase="start",
        session_ref="synthetic-session-4",
        app="alpha",
        now=NOW,
    )
    returned = _returned_ids(start_pack)
    assert set(returned) >= {"m-p1", "m-p2", "m-s1"}

    rt_local.memory_used(["m-p1", "m-p2", "m-s1"], "synthetic-session-4", app="alpha")

    rt_remote = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    rt_remote.usage_clock = lambda: NOW + timedelta(minutes=1)

    for idx, policy in enumerate(("compat_fts", "strict"), start=1):
        closing = rt_remote.memory_context(
            v=2,
            phase="closing",
            policy=policy,
            session_ref="synthetic-session-4",
            app="alpha",
            now=NOW + timedelta(minutes=idx),
        )
        wb = closing["writeback"]
        assert wb["cited_basis"] == "metering"
        assert wb["cited_ids"] == ["m-s1"]
        assert wb["suggestions"]
        for suggestion in wb["suggestions"]:
            assert suggestion["evidence"] == ["mem:m-s1"]


def test_c2_revocation_drops_private_and_all_tasks_keeps_shared(tmp_path: Path) -> None:
    """Mixed task:* (private + shared) and memories: closing drops private memory and all task:*."""

    task_file = tmp_path / "tasks.json"
    task_file.write_text(
        json.dumps(
            {
                "schema": "memfw-task-view/1",
                "generated_at": "2026-12-03T06:00:00+00:00",
                "tasks": [
                    {
                        "id": "priv-1",
                        "title": "Private Task",
                        "status": "in_progress",
                        "next_step": "Private step",
                        "updated_at": "2026-12-03T05:55:00+00:00",
                    },
                    {
                        "id": "shared-1",
                        "title": "Shared Task",
                        "status": "in_progress",
                        "next_step": "Shared step",
                        "updated_at": "2026-12-03T05:56:00+00:00",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    repo = _make_vault(
        tmp_path,
        task_cfg={"view_file": str(task_file), "privacy": "shared"},
    )
    repo.add(
        "Private Memory",
        "synthetic-mixed private body",
        memory_id="m-p1",
        layer=Layer.ANCHOR,
        privacy="local-private",
    )
    repo.add(
        "Shared Memory",
        "synthetic-mixed shared body",
        memory_id="m-s1",
        layer=Layer.ANCHOR,
        privacy="shared",
    )

    rt_local = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared", "local-private"}),
        record_access=False,
    )
    rt_local.usage_clock = lambda: NOW

    start_pack = rt_local.memory_context(
        v=2,
        phase="start",
        slots=["core", "task"],
        session_ref="sess-mixed",
        app="alpha",
        now=NOW,
    )
    returned = _returned_ids(start_pack)
    assert {"m-p1", "m-s1", "task:priv-1", "task:shared-1"}.issubset(set(returned))

    rt_local.memory_used(
        ["m-p1", "m-s1", "task:priv-1", "task:shared-1"],
        "sess-mixed",
        app="alpha",
    )

    rt_remote = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    rt_remote.usage_clock = lambda: NOW + timedelta(minutes=1)

    closing = rt_remote.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-mixed",
        app="alpha",
        now=NOW + timedelta(minutes=1),
    )
    wb = closing["writeback"]
    assert wb["cited_basis"] == "metering"
    # Round 21: m-p1 is dropped; task.privacy is 'shared' so task:* stays in cited_ids
    # but is excluded from suggestions[].evidence under the free rule.
    assert wb["cited_ids"] == ["m-s1", "task:shared-1", "task:priv-1"]
    assert wb["suggestions"]
    for suggestion in wb["suggestions"]:
        assert suggestion["evidence"] == ["mem:m-s1"]


def test_c2_allowed_sources_narrowing_keeps_allowed_drops_disallowed(tmp_path: Path) -> None:
    """Narrowing allowed_sources retains memories from still-allowed source and drops others."""

    repo = _make_vault(tmp_path)
    repo.add(
        "Source X Memory",
        "synthetic-src from x",
        memory_id="m-from-x",
        source="src-x",
        layer=Layer.ANCHOR,
        privacy="shared",
    )
    repo.add(
        "Source Y Memory",
        "synthetic-src from y",
        memory_id="m-from-y",
        source="src-y",
        layer=Layer.ANCHOR,
        privacy="shared",
    )

    rt_both = build_runtime(
        repo.root,
        allowed_sources=("src-x", "src-y"),
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    rt_both.usage_clock = lambda: NOW

    start_pack = rt_both.memory_context(
        v=2,
        phase="start",
        session_ref="sess-src",
        app="alpha",
        now=NOW,
    )
    assert set(_returned_ids(start_pack)) >= {"m-from-x", "m-from-y"}
    rt_both.memory_used(["m-from-x", "m-from-y"], "sess-src", app="alpha")

    rt_x = build_runtime(
        repo.root,
        allowed_sources=("src-x",),
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    rt_x.usage_clock = lambda: NOW + timedelta(minutes=1)

    closing = rt_x.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-src",
        app="alpha",
        now=NOW + timedelta(minutes=1),
    )
    wb = closing["writeback"]
    assert wb["cited_basis"] == "metering"
    assert wb["cited_ids"] == ["m-from-x"]
    assert wb["suggestions"]
    for suggestion in wb["suggestions"]:
        assert suggestion["evidence"] == ["mem:m-from-x"]


def test_c2_tenant_change_returns_empty_cited_and_evidence(tmp_path: Path) -> None:
    """Switching tenant for the same app + session_ref drops all other-tenant memories."""

    repo = _make_vault(tmp_path)
    repo.add(
        "Tenant A Memory",
        "synthetic-tenant alpha body",
        memory_id="m-ta",
        tenant="tenant-a",
        layer=Layer.ANCHOR,
        privacy="shared",
    )

    rt_a = build_runtime(
        repo.root,
        tenant="tenant-a",
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    rt_a.usage_clock = lambda: NOW
    start_pack = rt_a.memory_context(
        v=2,
        phase="start",
        session_ref="sess-tenant",
        app="alpha",
        now=NOW,
    )
    assert "m-ta" in _returned_ids(start_pack)
    rt_a.memory_used(["m-ta"], "sess-tenant", app="alpha")

    rt_b = build_runtime(
        repo.root,
        tenant="tenant-b",
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    rt_b.usage_clock = lambda: NOW + timedelta(minutes=1)
    closing = rt_b.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-tenant",
        app="alpha",
        now=NOW + timedelta(minutes=1),
    )
    wb = closing["writeback"]
    assert wb["cited_basis"] == "metering"
    assert wb["cited_ids"] == []
    assert wb["suggestions"]
    for suggestion in wb["suggestions"]:
        assert suggestion["evidence"] == []


def test_c2_policy_tightening_strict_drops_local_private_keeps_shared(tmp_path: Path) -> None:
    """Tightening policy from compat_fts to strict under local clearance drops local-private."""

    repo = _make_vault(tmp_path)
    repo.add(
        "Local Private Anchor",
        "synthetic-policy local body",
        memory_id="m-p1",
        layer=Layer.ANCHOR,
        privacy="local-private",
    )
    repo.add(
        "Shared Anchor",
        "synthetic-policy shared body",
        memory_id="m-s1",
        layer=Layer.ANCHOR,
        privacy="shared",
    )

    rt_local = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared", "local-private"}),
        record_access=False,
    )
    rt_local.usage_clock = lambda: NOW
    start_pack = rt_local.memory_context(
        v=2,
        phase="start",
        policy="compat_fts",
        session_ref="sess-policy",
        app="alpha",
        now=NOW,
    )
    assert set(_returned_ids(start_pack)) >= {"m-p1", "m-s1"}
    rt_local.memory_used(["m-p1", "m-s1"], "sess-policy", app="alpha")

    closing = rt_local.memory_context(
        v=2,
        phase="closing",
        policy="strict",
        session_ref="sess-policy",
        app="alpha",
        now=NOW + timedelta(minutes=1),
    )
    wb = closing["writeback"]
    assert wb["cited_basis"] == "metering"
    assert wb["cited_ids"] == ["m-s1"]
    assert wb["suggestions"]
    for suggestion in wb["suggestions"]:
        assert suggestion["evidence"] == ["mem:m-s1"]


def test_c2_deleted_memory_after_start_dropped_in_closing(tmp_path: Path) -> None:
    """A memory deleted between start/query and closing is dropped while visible ones remain."""

    repo = _make_vault(tmp_path, recall=True)
    repo.add(
        "Keep Memory",
        "synthetic-delete-test keep body",
        memory_id="m-keep",
        privacy="shared",
    )
    repo.add(
        "Delete Memory",
        "synthetic-delete-test remove body",
        memory_id="m-del",
        privacy="shared",
    )

    rt = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    rt.ensure_index()
    rt.usage_clock = lambda: NOW

    query_pack = rt.memory_context(
        v=2,
        phase="query",
        query="synthetic-delete-test",
        session_ref="sess-del",
        app="alpha",
        now=NOW,
    )
    assert set(_returned_ids(query_pack)) >= {"m-keep", "m-del"}
    rt.memory_used(["m-keep", "m-del"], "sess-del", app="alpha")

    repo.delete("m-del", actor="human")

    closing = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-del",
        app="alpha",
        now=NOW + timedelta(minutes=1),
    )
    wb = closing["writeback"]
    assert wb["cited_basis"] == "metering"
    assert wb["cited_ids"] == ["m-keep"]
    assert wb["suggestions"]
    for suggestion in wb["suggestions"]:
        assert suggestion["evidence"] == ["mem:m-keep"]


def test_c2_legacy_empty_scope_hash_row_reverifies_per_id_while_memory_used_rejects_task(
    tmp_path: Path,
) -> None:
    """Legacy empty-scope_hash row re-verifies each id in closing, but memory_used rejects tasks."""

    task_file = tmp_path / "tasks.json"
    task_file.write_text(
        json.dumps(
            {
                "schema": "memfw-task-view/1",
                "generated_at": "2026-12-03T06:00:00+00:00",
                "tasks": [
                    {
                        "id": "t-1",
                        "title": "Legacy Task",
                        "status": "in_progress",
                        "next_step": "Check legacy task",
                        "updated_at": "2026-12-03T05:55:00+00:00",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    repo = _make_vault(
        tmp_path,
        task_cfg={"view_file": str(task_file), "privacy": "shared"},
    )
    repo.add(
        "Legacy Shared",
        "synthetic-legacy shared body",
        memory_id="m-s1",
        tenant="tenant-a",
        layer=Layer.ANCHOR,
        privacy="shared",
    )
    repo.add(
        "Legacy Private",
        "synthetic-legacy private body",
        memory_id="m-p1",
        tenant="tenant-a",
        layer=Layer.ANCHOR,
        privacy="local-private",
    )

    rt_a_public = build_runtime(
        repo.root,
        tenant="tenant-a",
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    rt_a_public.usage_clock = lambda: NOW
    # Trigger schema initialization via an unrelated session.
    rt_a_public.memory_context(
        v=2,
        phase="start",
        session_ref="sess-init",
        app="alpha",
        now=NOW,
    )

    store = projection_path(repo.root)
    with sqlite3.connect(store) as conn:
        conn.execute(
            "INSERT INTO context_assemblies ("
            " at, at_epoch, app, session_ref, phase, pack_version, slot,"
            " used_tokens_est, overflow, degraded, budget_tokens, item_ids_json,"
            " cited_count, suggestion_count, call_id, scope_hash"
            ") VALUES (?, ?, 'alpha', 'sess-legacy', 'start', ?, 'core',"
            " 10, 0, '', 2000,"
            " '[\"m-s1\", \"m-p1\", \"task:t-1\", \"kh:note/1\", \"sess-handoff-1\"]',"
            " 0, 0, 'legacy-call', '')",
            (NOW.isoformat(), NOW.timestamp(), "0" * 64),
        )
        conn.commit()

    # Under public,shared in tenant-a: m-p1 and sess-handoff-1 dropped; m-s1, visible task:t-1,
    # and external kh:note/1 kept (Round 21 Batch 2 Supp. Ruling #1).
    closing_a = rt_a_public.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-legacy",
        app="alpha",
        now=NOW + timedelta(seconds=30),
    )
    assert closing_a["writeback"]["cited_basis"] == "metering"
    assert closing_a["writeback"]["cited_ids"] == ["m-s1", "task:t-1", "kh:note/1"]

    # Under tenant-b: tenant-a memories (m-s1, m-p1) are dropped; visible task & external ref kept.
    rt_b = build_runtime(
        repo.root,
        tenant="tenant-b",
        clearance=frozenset({"public", "shared", "local-private"}),
        record_access=False,
    )
    rt_b.usage_clock = lambda: NOW + timedelta(seconds=40)
    closing_b = rt_b.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-legacy",
        app="alpha",
        now=NOW + timedelta(seconds=40),
    )
    assert closing_b["writeback"]["cited_basis"] == "metering"
    assert closing_b["writeback"]["cited_ids"] == ["task:t-1", "kh:note/1"]

    # Meanwhile memory_used still refuses non-memory task:t-1 against empty-scope_hash legacy rows.
    with sqlite3.connect(store) as conn:
        before_rows = conn.execute("SELECT COUNT(*) FROM used_items").fetchone()[0]
    rt_a_public.memory_used(["task:t-1"], "sess-legacy", app="alpha")
    with sqlite3.connect(store) as conn:
        after_rows = conn.execute("SELECT COUNT(*) FROM used_items").fetchone()[0]
    assert after_rows == before_rows


def test_c2_max_closing_cited_ids_truncation_happens_after_reverification(
    tmp_path: Path,
) -> None:
    """105 local-private ids returned before 2 shared ids: after revocation, shared ids survive."""

    repo = _make_vault(tmp_path)
    private_ids = [f"m-p{i:03d}" for i in range(105)]
    for mem_id in private_ids:
        repo.add(
            f"Private {mem_id}",
            f"p {mem_id}",
            memory_id=mem_id,
            layer=Layer.ANCHOR,
            privacy="local-private",
        )

    rt_local = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared", "local-private"}),
        record_access=False,
    )
    rt_local.usage_clock = lambda: NOW

    start_priv = rt_local.memory_context(
        limit_tokens=100_000,
        v=2,
        phase="start",
        session_ref="sess-trunc",
        app="alpha",
        now=NOW,
    )
    assert len(_returned_ids(start_priv)) == 105

    repo.add(
        "Shared One",
        "s 1",
        memory_id="m-s1",
        layer=Layer.ANCHOR,
        privacy="shared",
    )
    repo.add(
        "Shared Two",
        "s 2",
        memory_id="m-s2",
        layer=Layer.ANCHOR,
        privacy="shared",
    )
    start_shared = rt_local.memory_context(
        limit_tokens=100_000,
        v=2,
        phase="start",
        session_ref="sess-trunc",
        app="alpha",
        now=NOW + timedelta(seconds=5),
    )
    assert {"m-s1", "m-s2"}.issubset(set(_returned_ids(start_shared)))
    rt_local.memory_used(["m-s1", "m-s2"], "sess-trunc", app="alpha")

    # Local caller itself still sees truncation at MAX_CLOSING_CITED_IDS (100).
    closing_local = rt_local.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-trunc",
        app="alpha",
        now=NOW + timedelta(seconds=8),
    )
    assert len(closing_local["writeback"]["cited_ids"]) == MAX_CLOSING_CITED_IDS

    # Revoking local-private must truncate AFTER re-verification so m-s1, m-s2 survive.
    rt_remote = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    rt_remote.usage_clock = lambda: NOW + timedelta(seconds=10)
    closing_remote = rt_remote.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-trunc",
        app="alpha",
        now=NOW + timedelta(seconds=10),
    )
    wb = closing_remote["writeback"]
    assert wb["cited_basis"] == "metering"
    assert wb["cited_ids"] == ["m-s1", "m-s2"]
    assert wb["suggestions"]
    for suggestion in wb["suggestions"]:
        assert suggestion["evidence"] == ["mem:m-s1", "mem:m-s2"]
