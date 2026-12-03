"""Regression tests for rev4 Codex audit fixes (C1-C2, I1-I7)."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.context import DEGRADED_INDEX_UNAVAILABLE
from memfw.core.models import EventKind, Tier
from memfw.core.repository import Repository
from memfw.runtime import build_runtime


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def _make_vault(
    tmp_path: Path,
    *,
    extended: bool = True,
    task_cfg: Any = None,
    recall: bool = False,
    metering: bool = False,
    usage_enabled: bool = False,
    record_access: bool = True,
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


def _vault_fingerprint(root: Path) -> dict[str, tuple[str, int]]:
    """Snapshot every file under ``root`` as relative path -> (sha256, mtime_ns)."""

    snapshot: dict[str, tuple[str, int]] = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        for filename in sorted(filenames):
            full = Path(dirpath) / filename
            rel = str(full.relative_to(root))
            digest = hashlib.sha256(full.read_bytes()).hexdigest()
            snapshot[rel] = (digest, full.stat().st_mtime_ns)
    return snapshot


# --- C1: context recall is strictly read-only + index_unavailable -------------


def test_c1_context_recall_strictly_readonly_on_cold_memory(tmp_path: Path) -> None:
    """Context recall must not append memory_access, autowarm cold memories, or touch index."""

    repo = _make_vault(
        tmp_path,
        extended=True,
        recall=True,
        metering=False,
        usage_enabled=False,
        record_access=True,
    )
    repo.add(
        "Cold Orchid Note",
        "synthetic-c1-orchid shared cold content",
        memory_id="m-cold-shared",
        privacy="shared",
        tier=Tier.COLD,
    )
    assert repo.get("m-cold-shared").tier == Tier.COLD

    rt = build_runtime(repo.root, clearance=frozenset({"public", "shared"}))
    rt.ensure_index()
    assert repo.index_path.is_file()

    before = _vault_fingerprint(repo.root)
    before_events = (repo.root / "events.jsonl").read_bytes()

    payload = rt.memory_context(
        v=2,
        phase="query",
        query="synthetic-c1-orchid",
        now=NOW,
    )
    slot = payload["slots"][0]
    assert slot["name"] == "recall"
    assert slot.get("degraded") is None
    assert [e["id"] for e in slot["entries"]] == ["m-cold-shared"]

    after = _vault_fingerprint(repo.root)
    assert after == before
    assert (repo.root / "events.jsonl").read_bytes() == before_events
    assert repo.get("m-cold-shared").tier == Tier.COLD


def test_c1_context_recall_missing_index_degrades_without_creating_index(tmp_path: Path) -> None:
    """Missing index.sqlite3 degrades recall slot to index_unavailable without creating files."""

    repo = _make_vault(tmp_path, extended=True, recall=True, metering=False, record_access=True)
    repo.add(
        "No Index Memory",
        "synthetic-c1-missing shared content",
        memory_id="m-missing-idx",
        privacy="shared",
    )
    assert not repo.index_path.exists()
    before = _vault_fingerprint(repo.root)

    rt = build_runtime(repo.root, clearance=frozenset({"public", "shared"}))
    payload = rt.memory_context(v=2, phase="query", query="synthetic-c1-missing", now=NOW)
    slot = payload["slots"][0]
    assert slot["name"] == "recall"
    assert slot["degraded"] == DEGRADED_INDEX_UNAVAILABLE
    assert slot["entries"] == []
    assert not repo.index_path.exists()
    assert _vault_fingerprint(repo.root) == before
    assert "source_unavailable:recall" in payload["retrieval_health"]["reasons"]


def test_c1_context_recall_stale_index_degrades_without_rebuilding(tmp_path: Path) -> None:
    """Stale index.sqlite3 degrades recall slot to index_unavailable and leaves index untouched."""

    repo = _make_vault(tmp_path, extended=True, recall=True, metering=False, record_access=True)
    repo.add("Initial Memory", "synthetic-c1-stale initial", memory_id="m-init", privacy="shared")
    rt = build_runtime(repo.root, clearance=frozenset({"public", "shared"}))
    rt.ensure_index()

    # Backdate index.sqlite3 so the newly added memory is guaranteed newer.
    old_mtime = time.time() - 60.0
    os.utime(repo.index_path, (old_mtime, old_mtime))
    repo.add("Newer Memory", "synthetic-c1-stale newer", memory_id="m-newer", privacy="shared")

    before = _vault_fingerprint(repo.root)
    payload = rt.memory_context(v=2, phase="query", query="synthetic-c1-stale", now=NOW)
    slot = payload["slots"][0]
    assert slot["name"] == "recall"
    assert slot["degraded"] == DEGRADED_INDEX_UNAVAILABLE
    assert slot["entries"] == []
    assert _vault_fingerprint(repo.root) == before


def test_c1_context_recall_timeout_background_worker_remains_readonly(tmp_path: Path) -> None:
    """Even after recall slot times out and background worker finishes, nothing is written."""

    repo = _make_vault(tmp_path, extended=True, recall=True, metering=False, record_access=True)
    repo.add(
        "Slow Cold Memory",
        "synthetic-c1-timeout shared content",
        memory_id="m-slow-cold",
        privacy="shared",
        tier=Tier.COLD,
    )
    rt = build_runtime(repo.root, clearance=frozenset({"public", "shared"}))
    rt.ensure_index()

    release = threading.Event()
    finished = threading.Event()
    orig_recall_query = rt.recall_query

    def slow_recall_query(*args: Any, **kwargs: Any) -> dict[str, Any]:
        release.wait(timeout=5.0)
        try:
            return orig_recall_query(*args, **kwargs)
        finally:
            finished.set()

    rt.recall_query = slow_recall_query  # type: ignore[method-assign]
    rt.context_slot_timeouts = {**rt.context_slot_timeouts, "recall": 0.02}

    before = _vault_fingerprint(repo.root)
    payload = rt.memory_context(v=2, phase="query", query="synthetic-c1-timeout", now=NOW)
    assert payload["slots"][0]["name"] == "recall"
    assert payload["slots"][0]["degraded"] == "timeout"

    release.set()
    assert finished.wait(timeout=5.0)

    assert _vault_fingerprint(repo.root) == before
    assert repo.get("m-slow-cold").tier == Tier.COLD


def test_c1_normal_search_still_warms_logs_and_rebuilds_index(tmp_path: Path) -> None:
    """Normal two_stage search keeps access-log, autowarm, and index rebuild unchanged."""

    repo = _make_vault(tmp_path, extended=True, recall=True, metering=False, record_access=True)
    repo.add(
        "Normal Cold Memory",
        "synthetic-c1-normal shared content",
        memory_id="m-normal-cold",
        privacy="shared",
        tier=Tier.COLD,
    )
    assert not repo.index_path.exists()

    rt = build_runtime(repo.root, clearance=frozenset({"public", "shared"}))
    result = rt.recall_query("synthetic-c1-normal", policy="compat_fts")
    assert [row["id"] for row in result["results"]] == ["m-normal-cold"]
    assert repo.index_path.is_file()
    assert repo.get("m-normal-cold").tier == Tier.HOT
    events_text = (repo.root / "events.jsonl").read_text(encoding="utf-8")
    assert EventKind.MEMORY_ACCESS.value in events_text


# --- C2: closing & memory_used re-verify visibility against caller scope ------


def test_c2_closing_and_reporting_reverify_clearance_revocation(tmp_path: Path) -> None:
    """Revoking local-private clearance drops private ids from closing and reporting."""

    import json
    import sqlite3
    from datetime import timedelta

    from memfw.usage import projection_path

    task_file = tmp_path / "tasks.json"
    task_file.write_text(
        json.dumps(
            {
                "schema": "memfw-task-view/1",
                "generated_at": "2026-12-02T12:00:00+00:00",
                "tasks": [
                    {
                        "id": "priv-1",
                        "title": "Private Task",
                        "status": "in_progress",
                        "next_step": "Private step",
                        "updated_at": "2026-12-02T11:55:00+00:00",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    repo = _make_vault(
        tmp_path,
        extended=True,
        recall=True,
        metering=True,
        usage_enabled=True,
        record_access=False,
        task_cfg={"view_file": str(task_file), "privacy": "local-private"},
    )
    repo.add(
        "Private Secret",
        "synthetic-c2-secret local private body",
        memory_id="m-priv",
        privacy="local-private",
    )
    repo.add(
        "Shared Public",
        "synthetic-c2-secret shared body",
        memory_id="m-shared",
        privacy="shared",
    )

    rt_local = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared", "local-private"}),
        record_access=False,
    )
    rt_local.ensure_index()
    rt_local.usage_clock = lambda: NOW

    # Local-clearance caller receives private memory card & private task.
    start_pack = rt_local.memory_context(
        v=2,
        phase="start",
        slots=["task"],
        session_ref="sess-c2",
        app="alpha",
        now=NOW,
    )
    query_pack = rt_local.memory_context(
        v=2,
        phase="query",
        query="synthetic-c2-secret",
        session_ref="sess-c2",
        app="alpha",
        now=NOW,
    )
    returned_ids = [
        e["id"]
        for p in (start_pack, query_pack)
        for s in p["slots"]
        for e in s["entries"]
    ]
    assert "m-priv" in returned_ids
    assert "m-shared" in returned_ids
    assert "task:priv-1" in returned_ids

    rt_local.memory_used(["m-priv", "m-shared", "task:priv-1"], "sess-c2", app="alpha")

    # Same app + same session_ref, now with public/shared-only clearance.
    rt_remote = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    rt_remote.usage_clock = lambda: NOW + timedelta(minutes=1)

    # Strict closing must not leak m-priv or task:priv-1 or evidence for m-priv.
    closing_strict = rt_remote.memory_context(
        v=2,
        phase="closing",
        policy="strict",
        session_ref="sess-c2",
        app="alpha",
        now=NOW + timedelta(minutes=1),
    )
    wb_strict = closing_strict["writeback"]
    assert "m-priv" not in wb_strict["cited_ids"]
    assert "task:priv-1" not in wb_strict["cited_ids"]
    for suggestion in wb_strict["suggestions"]:
        assert "mem:m-priv" not in suggestion["evidence"]

    # Even compat_fts closing under revoked clearance must drop m-priv and task:priv-1.
    closing_compat = rt_remote.memory_context(
        v=2,
        phase="closing",
        policy="compat_fts",
        session_ref="sess-c2",
        app="alpha",
        now=NOW + timedelta(minutes=2),
    )
    assert "m-priv" not in closing_compat["writeback"]["cited_ids"]
    assert "task:priv-1" not in closing_compat["writeback"]["cited_ids"]

    # Remote caller attempting to report private task id must NOT write it to used_items.
    store = projection_path(repo.root)
    with sqlite3.connect(store) as conn:
        before_rows = conn.execute("SELECT COUNT(*) FROM used_items").fetchone()[0]
    rt_remote.memory_used(["task:priv-1"], "sess-c2", app="alpha")
    with sqlite3.connect(store) as conn:
        after_rows = conn.execute("SELECT COUNT(*) FROM used_items").fetchone()[0]
    assert after_rows == before_rows


def test_c2_closing_reverify_tenant_source_policy_and_legacy_rows(tmp_path: Path) -> None:
    """Tenant, allowed_sources, strict policy, unverifiable ids, and legacy rows fail closed."""

    import sqlite3
    from datetime import timedelta

    from memfw.usage import projection_path

    repo = _make_vault(
        tmp_path,
        extended=True,
        recall=True,
        metering=True,
        usage_enabled=True,
        record_access=False,
    )
    repo.add(
        "Tenant A Source X",
        "synthetic-c2-scope alpha",
        memory_id="m-ax",
        tenant="tenant-a",
        source="src-x",
        privacy="shared",
    )
    repo.add(
        "Tenant A Private",
        "synthetic-c2-scope alpha private",
        memory_id="m-apriv",
        tenant="tenant-a",
        source="src-x",
        privacy="local-private",
    )

    rt_a = build_runtime(
        repo.root,
        tenant="tenant-a",
        allowed_sources=("src-x",),
        clearance=frozenset({"public", "shared", "local-private"}),
        record_access=False,
    )
    rt_a.ensure_index()
    rt_a.usage_clock = lambda: NOW

    rt_a.memory_context(
        v=2,
        phase="query",
        query="synthetic-c2-scope",
        session_ref="sess-scope",
        app="alpha",
        now=NOW,
    )
    rt_a.memory_used(["m-ax", "m-apriv"], "sess-scope", app="alpha")

    # 1) Same caller with strict policy must drop m-apriv (strict excludes local-private).
    closing_strict = rt_a.memory_context(
        v=2,
        phase="closing",
        policy="strict",
        session_ref="sess-scope",
        app="alpha",
        now=NOW + timedelta(seconds=10),
    )
    assert closing_strict["writeback"]["cited_ids"] == ["m-ax"]
    for s in closing_strict["writeback"]["suggestions"]:
        assert s["evidence"] == ["mem:m-ax"]

    # 2) Different tenant with same app + session_ref sees nothing.
    rt_b = build_runtime(
        repo.root,
        tenant="tenant-b",
        allowed_sources=("src-x",),
        clearance=frozenset({"public", "shared", "local-private"}),
        record_access=False,
    )
    closing_b = rt_b.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-scope",
        app="alpha",
        now=NOW + timedelta(seconds=20),
    )
    assert closing_b["writeback"]["cited_ids"] == []

    # 3) Narrower allowed_sources with same tenant + app + session_ref sees nothing.
    rt_other_src = build_runtime(
        repo.root,
        tenant="tenant-a",
        allowed_sources=("src-y",),
        clearance=frozenset({"public", "shared", "local-private"}),
        record_access=False,
    )
    closing_src = rt_other_src.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-scope",
        app="alpha",
        now=NOW + timedelta(seconds=30),
    )
    assert closing_src["writeback"]["cited_ids"] == []

    # 4) Legacy projection rows (empty scope_hash) and unverifiable external refs fail closed.
    store = projection_path(repo.root)
    with sqlite3.connect(store) as conn:
        conn.execute(
            "INSERT INTO context_assemblies ("
            " at, at_epoch, app, session_ref, phase, pack_version, slot,"
            " used_tokens_est, overflow, degraded, budget_tokens, item_ids_json,"
            " cited_count, suggestion_count, call_id, scope_hash"
            ") VALUES (?, ?, 'alpha', 'sess-legacy', 'start', ?, 'recall',"
            " 10, 0, '', 2000, '[\"m-ax\", \"task:t-1\", \"kh:note/1\", \"sess-handoff-1\"]',"
            " 0, 0, 'legacy-call', '')",
            (NOW.isoformat(), NOW.timestamp(), "0" * 64),
        )
        conn.commit()

    closing_legacy = rt_a.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-legacy",
        app="alpha",
        now=NOW + timedelta(seconds=40),
    )
    assert closing_legacy["writeback"]["cited_ids"] == []

    # Even if an external ref or task id was stored with matching scope_hash, closing drops it.
    with sqlite3.connect(store) as conn:
        conn.execute(
            "UPDATE context_assemblies SET scope_hash = ? WHERE session_ref = 'sess-legacy'",
            (rt_a._context_scope_hash(),),
        )
        conn.commit()
    closing_verified = rt_a.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-legacy",
        app="alpha",
        now=NOW + timedelta(seconds=50),
    )
    assert closing_verified["writeback"]["cited_ids"] == ["m-ax"]
