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

    # Strict closing must not leak m-priv or task:priv-1, while retaining still-visible m-shared.
    closing_strict = rt_remote.memory_context(
        v=2,
        phase="closing",
        policy="strict",
        session_ref="sess-c2",
        app="alpha",
        now=NOW + timedelta(minutes=1),
    )
    wb_strict = closing_strict["writeback"]
    assert wb_strict["cited_ids"] == ["m-shared"]
    assert wb_strict["suggestions"]
    for suggestion in wb_strict["suggestions"]:
        assert suggestion["evidence"] == ["mem:m-shared"]

    # compat_fts closing under revoked clearance drops m-priv/task:priv-1 and keeps m-shared.
    closing_compat = rt_remote.memory_context(
        v=2,
        phase="closing",
        policy="compat_fts",
        session_ref="sess-c2",
        app="alpha",
        now=NOW + timedelta(minutes=2),
    )
    assert closing_compat["writeback"]["cited_ids"] == ["m-shared"]
    for suggestion in closing_compat["writeback"]["suggestions"]:
        assert suggestion["evidence"] == ["mem:m-shared"]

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

    # 4) Legacy projection rows (empty scope_hash): closing re-verifies each id per caller scope
    # and policy (dropping unauthorized memories and all unverifiable non-memory refs), while
    # memory_used still refuses non-memory item reporting against empty-scope_hash rows.
    store = projection_path(repo.root)
    with sqlite3.connect(store) as conn:
        conn.execute(
            "INSERT INTO context_assemblies ("
            " at, at_epoch, app, session_ref, phase, pack_version, slot,"
            " used_tokens_est, overflow, degraded, budget_tokens, item_ids_json,"
            " cited_count, suggestion_count, call_id, scope_hash"
            ") VALUES (?, ?, 'alpha', 'sess-legacy', 'start', ?, 'recall',"
            " 10, 0, '', 2000,"
            " '[\"m-ax\", \"m-apriv\", \"task:t-1\", \"kh:note/1\", \"sess-handoff-1\"]',"
            " 0, 0, 'legacy-call', '')",
            (NOW.isoformat(), NOW.timestamp(), "0" * 64),
        )
        conn.commit()

    closing_legacy_a = rt_a.memory_context(
        v=2,
        phase="closing",
        policy="strict",
        session_ref="sess-legacy",
        app="alpha",
        now=NOW + timedelta(seconds=40),
    )
    # Round 21: m-apriv/task:t-1/sess-handoff-1 dropped; external kh:note/1 preserved as-is.
    assert closing_legacy_a["writeback"]["cited_ids"] == ["m-ax", "kh:note/1"]

    closing_legacy_b = rt_b.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-legacy",
        app="alpha",
        now=NOW + timedelta(seconds=45),
    )
    assert closing_legacy_b["writeback"]["cited_ids"] == ["kh:note/1"]

    with sqlite3.connect(store) as conn:
        before_used_items = conn.execute("SELECT COUNT(*) FROM used_items").fetchone()[0]
    rt_a.memory_used(["task:t-1"], "sess-legacy", app="alpha")
    with sqlite3.connect(store) as conn:
        after_used_items = conn.execute("SELECT COUNT(*) FROM used_items").fetchone()[0]
    assert after_used_items == before_used_items

    # With matching scope_hash, private memory & unconfigured task stay dropped; kh:note/1 stays.
    with sqlite3.connect(store) as conn:
        conn.execute(
            "UPDATE context_assemblies SET scope_hash = ? WHERE session_ref = 'sess-legacy'",
            (rt_a._context_scope_hash(),),
        )
        conn.commit()
    closing_verified = rt_a.memory_context(
        v=2,
        phase="closing",
        policy="strict",
        session_ref="sess-legacy",
        app="alpha",
        now=NOW + timedelta(seconds=50),
    )
    assert closing_verified["writeback"]["cited_ids"] == ["m-ax", "kh:note/1"]


# --- I3: max 200 items per extended slot + no_session_ref excluded from rate --


def test_i3_extended_slots_capped_at_200_and_all_returned_reportable(tmp_path: Path) -> None:
    """Task and recall slots return at most 200 items, matching metering so every id reports."""

    import json
    import sqlite3
    from datetime import timedelta

    from memfw.context import RecallCard, RecallSlotProvider
    from memfw.ports.context import MAX_METERING_SLOT_IDS, SlotRequest
    from memfw.usage import projection_path

    # 201 short tasks in view; max_items=250.
    tasks = [
        {
            "id": f"t-{i:03d}",
            "title": "A",
            "status": "open",
            "next_step": "B",
            "updated_at": (NOW - timedelta(seconds=i)).isoformat(),
        }
        for i in range(201)
    ]
    task_file = tmp_path / "many-tasks.json"
    task_file.write_text(
        json.dumps(
            {"schema": "memfw-task-view/1", "generated_at": NOW.isoformat(), "tasks": tasks}
        ),
        encoding="utf-8",
    )
    repo = _make_vault(
        tmp_path,
        extended=True,
        metering=True,
        usage_enabled=True,
        record_access=False,
        task_cfg={"view_file": str(task_file), "privacy": "shared", "max_items": 250},
    )
    rt = build_runtime(repo.root, clearance=frozenset({"public", "shared"}), record_access=False)
    rt.usage_clock = lambda: NOW

    pack = rt.memory_context(
        v=2,
        limit_tokens=64000,
        phase="start",
        slots=["task"],
        slot_budgets={"task": 16000},
        session_ref="sess-201",
        app="alpha",
        now=NOW,
    )
    task_slot = pack["slots"][0]
    assert len(task_slot["entries"]) == MAX_METERING_SLOT_IDS == 200
    assert task_slot["overflow"] == 1
    assert task_slot["truncated_ids"] == ["task:t-200"]

    first_id = task_slot["entries"][0]["id"]
    last_returned_id = task_slot["entries"][-1]["id"]
    overflow_id = "task:t-200"
    assert first_id == "task:t-000"
    assert last_returned_id == "task:t-199"

    # Both first and 200th returned ids are reportable; overflowed 201st is not.
    rt.memory_used([first_id, last_returned_id, overflow_id], "sess-201", app="alpha")
    with sqlite3.connect(projection_path(repo.root)) as conn:
        recorded = {r[0] for r in conn.execute("SELECT item_id FROM used_items").fetchall()}
    assert recorded == {first_id, last_returned_id}

    # Recall slot also caps at 200 items.
    cards = [
        RecallCard(
            item_id=f"m-{i:03d}",
            label="L",
            text="T",
            refs=(f"mem:m-{i:03d}",),
            attrs={
                "source": "s",
                "at": None,
                "epistemic": None,
                "stale": False,
                "disputed": None,
                "score": 1.0,
            },
        )
        for i in range(205)
    ]
    recall_slot = RecallSlotProvider(lambda _q, _p: cards).build(
        SlotRequest(limit_tokens=16000, policy="compat_fts", now=NOW, query="q")
    )
    assert len(recall_slot.entries) == 200
    assert recall_slot.overflow == 5


def test_i3_no_session_ref_excluded_from_use_rate_denominator(tmp_path: Path) -> None:
    """Calls without session_ref are excluded from use_rate denominator and counted separately."""

    from memfw.ports.usage import UsageSignal
    from memfw.usage import SqliteUsageSink

    sink = SqliteUsageSink(tmp_path / "usage.sqlite3")
    # Two calls without session_ref returning items.
    sink.record_context_assembly(
        at=NOW,
        app="alpha",
        session_ref="",
        phase="start",
        pack_version="a" * 64,
        call_id="nosess-1",
        slots=[
            ("core", 50, 0, "", 2000, ("m-ns-1", "m-ns-2")),
            ("task", 20, 0, "", 1000, ("task:ns-1",)),
        ],
    )
    sink.record_context_assembly(
        at=NOW,
        app="alpha",
        session_ref="",
        phase="query",
        pack_version="b" * 64,
        call_id="nosess-2",
        slots=[("recall", 30, 0, "", 2000, ("m-ns-3",))],
    )
    # One call with session_ref returning 2 items, 1 reported -> use_rate == 0.5.
    sink.record_context_assembly(
        at=NOW,
        app="alpha",
        session_ref="sess-ok",
        phase="start",
        pack_version="c" * 64,
        call_id="withsess-1",
        slots=[("core", 50, 0, "", 2000, ("m-ok-1", "m-ok-2"))],
    )
    sink.record(UsageSignal(("m-ok-1",), "sess-ok", "alpha", NOW))

    summary = sink.summarize_context_usage(days=7, now=NOW)
    assert summary["no_session_ref"] == 2
    assert summary["returned_items"] == 2
    assert summary["reported_items"] == 1
    assert summary["use_rate"] == pytest.approx(0.5)


# --- I5: metadata string cap (1024 chars + ellipsis) & budget accounting ------


def test_i5_overlong_task_and_recall_metadata_truncated_and_budgeted(tmp_path: Path) -> None:
    """Overlong string attrs in task and recall are capped at 1024 chars and counted in budget."""

    import json

    from memfw.context import RecallCard, RecallSlotProvider
    from memfw.ports.context import ITEM_ATTR_STR_CHARS, ContextItem, SlotRequest

    huge_branch = "B" * 131072
    task_file = tmp_path / "huge-branch.json"
    task_file.write_text(
        json.dumps(
            {
                "schema": "memfw-task-view/1",
                "generated_at": NOW.isoformat(),
                "tasks": [
                    {
                        "id": "t-huge",
                        "title": "X",
                        "status": "open",
                        "next_step": "Y",
                        "updated_at": NOW.isoformat(),
                        "branch": huge_branch,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    repo = _make_vault(
        tmp_path,
        extended=True,
        record_access=False,
        task_cfg={"view_file": str(task_file), "privacy": "shared"},
    )
    rt = build_runtime(repo.root, clearance=frozenset({"public", "shared"}), record_access=False)

    # Tight budget (1 token -> 100 chars): truncated 1024-char branch must NOT fit!
    tight = rt.memory_context(
        v=2,
        limit_tokens=1,
        phase="start",
        slots=["task"],
        now=NOW,
    )
    tight_slot = tight["slots"][0]
    assert tight_slot["entries"] == []
    assert tight_slot["overflow"] == 1
    assert tight_slot["truncated_ids"] == ["task:t-huge"]
    assert tight_slot["used_tokens_est"] == 0

    # Generous budget: included, truncated to 1024 chars ending with ellipsis, counted in tokens.
    wide = rt.memory_context(
        v=2,
        limit_tokens=1000,
        phase="start",
        slots=["task"],
        now=NOW,
    )
    wide_slot = wide["slots"][0]
    assert len(wide_slot["entries"]) == 1
    branch_out = wide_slot["entries"][0]["attrs"]["branch"]
    assert len(branch_out) == ITEM_ATTR_STR_CHARS == 1024
    assert branch_out.endswith("…")
    assert wide_slot["used_tokens_est"] >= 256

    # Recall string metadata also capped at 1024 chars and counted in budget.
    cards = [
        RecallCard(
            item_id="m-long-attr",
            label="A",
            text="B",
            refs=("mem:m-long-attr",),
            attrs={
                "source": "S" * 5000,
                "at": "T" * 2000,
                "epistemic": "E" * 1500,
                "stale": False,
                "disputed": None,
                "score": 0.9,
            },
        )
    ]
    recall_tight = RecallSlotProvider(lambda _q, _p: cards).build(
        SlotRequest(limit_tokens=1, policy="compat_fts", now=NOW, query="q")
    )
    assert recall_tight.entries == ()
    assert recall_tight.overflow == 1

    recall_wide = RecallSlotProvider(lambda _q, _p: cards).build(
        SlotRequest(limit_tokens=2000, policy="compat_fts", now=NOW, query="q")
    )
    assert len(recall_wide.entries) == 1
    out_attrs = recall_wide.entries[0].attrs
    for key in ("source", "at", "epistemic"):
        val = out_attrs[key]
        assert isinstance(val, str)
        assert len(val) == 1024
        assert val.endswith("…")
    assert recall_wide.used_tokens_est >= 768

    # Direct ContextItem rejects overlong string attrs (> 1024 chars).
    with pytest.raises(ValueError, match="1024"):
        ContextItem.build("card", "m-x", label="l", text="t", attrs={"source": "Z" * 1025})


# --- I7: task view path resolution failure degrades only task slot ------------


def test_i7_unresolvable_task_view_path_degrades_only_task_slot(tmp_path: Path) -> None:
    """Path.expanduser() RuntimeError degrades task slot to unavailable; core still returns."""

    from memfw.core.models import Layer

    repo = _make_vault(
        tmp_path,
        extended=True,
        record_access=False,
        task_cfg={
            "view_file": "~nonexistent_user_for_memfw_i7_test/tasks.json",
            "privacy": "shared",
        },
    )
    repo.add(
        "Core Rule",
        "Always verify core survives.",
        memory_id="a-core",
        layer=Layer.ANCHOR,
        privacy="shared",
    )
    rt = build_runtime(repo.root, clearance=frozenset({"public", "shared"}), record_access=False)

    pack = rt.memory_context(v=2, phase="start", slots=["core", "task"], now=NOW)
    by_name = {slot["name"]: slot for slot in pack["slots"]}
    assert set(by_name) == {"core", "task"}
    assert by_name["core"].get("degraded") is None
    assert [e["id"] for e in by_name["core"]["entries"]] == ["a-core"]
    assert by_name["task"]["degraded"] == "unavailable"
    assert by_name["task"]["entries"] == []


# --- I1: per-slot monotonic deadline independent of slot ordering -------------


def test_i1_slot_timeout_independent_of_request_slot_order() -> None:
    """Short-deadline slot finishing late times out regardless of slot order."""

    from memfw.context import SlotInflight, assemble_pack
    from memfw.ports.context import ContextSlot, SlotRequest

    class DelayedSlot:
        def __init__(self, name: str, delay_s: float) -> None:
            self.name = name
            self.delay_s = delay_s
            self.finished = threading.Event()

        def build(self, request: SlotRequest) -> ContextSlot:
            del request
            time.sleep(self.delay_s)
            self.finished.set()
            return ContextSlot(name=self.name, entries=(), used_tokens_est=0)

    req = SlotRequest(limit_tokens=1000, policy="compat_fts", now=NOW)
    timeouts = {"recall": 0.03, "task": 0.50}

    for order in (("task", "recall"), ("recall", "task")):
        inflight = SlotInflight()
        providers = [
            DelayedSlot("task", 0.14) if name == "task" else DelayedSlot("recall", 0.07)
            for name in order
        ]
        pack = assemble_pack(
            providers, req, timeouts=timeouts, default_timeout=0.50, inflight=inflight
        )
        assert tuple(s.name for s in pack.slots) == order
        by_name = {s.name: s for s in pack.slots}
        assert by_name["task"].degraded is None
        assert by_name["recall"].degraded == "timeout"
        for provider in providers:
            assert provider.finished.wait(timeout=2.0)
        # Allow finally block to release inflight count.
        deadline = time.monotonic() + 2.0
        while (inflight.running("task") or inflight.running("recall")) and (
            time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert inflight.running("task") == 0
        assert inflight.running("recall") == 0


# --- I2: invalid provider return values degrade only that slot to invalid -----


@pytest.mark.parametrize(
    ("bad_return", "expected_degraded"),
    [
        ("arbitrary_reason", "invalid"),
        ("bad reason with spaces", "invalid"),
        (12345, "invalid"),
        (None, "invalid"),
    ],
)
def test_i2_provider_non_slot_return_degrades_slot_to_invalid_never_raises(
    bad_return: Any, expected_degraded: str
) -> None:
    """Returning strings/ints/None degrades only that slot to invalid without crashing pack."""

    from memfw.context import assemble_pack
    from memfw.ports.context import ContextSlot, SlotRequest

    class GoodCore:
        name = "core"

        def build(self, request: SlotRequest) -> ContextSlot:
            del request
            return ContextSlot(name="core", entries=(), used_tokens_est=0)

    class BadRecall:
        name = "recall"

        def build(self, request: SlotRequest) -> Any:
            del request
            return bad_return

    req = SlotRequest(limit_tokens=1000, policy="compat_fts", now=NOW)
    pack = assemble_pack([GoodCore(), BadRecall()], req, timeouts={}, default_timeout=1.0)
    by_name = {s.name: s for s in pack.slots}
    assert by_name["core"].degraded is None
    assert by_name["recall"].degraded == expected_degraded


def test_i2_provider_wrong_slot_name_and_bad_exception_degrade_safely() -> None:
    """Wrong slot name, malformed SlotDegraded reason, and RuntimeError never crash pack."""

    from memfw.context import SlotDegraded, assemble_pack
    from memfw.ports.context import ContextSlot, SlotRequest

    class GoodCore:
        name = "core"

        def build(self, request: SlotRequest) -> ContextSlot:
            del request
            return ContextSlot(name="core", entries=(), used_tokens_est=0)

    class WrongNameSlot:
        name = "recall"

        def build(self, request: SlotRequest) -> ContextSlot:
            del request
            return ContextSlot(name="task", entries=(), used_tokens_est=0)

    class BadReasonExcSlot:
        name = "task"

        def build(self, request: SlotRequest) -> ContextSlot:
            del request
            raise SlotDegraded("invalid reason with spaces")

    class BoomSlot:
        name = "topics"

        def build(self, request: SlotRequest) -> ContextSlot:
            del request
            raise RuntimeError("boom")

    req = SlotRequest(limit_tokens=1000, policy="compat_fts", now=NOW)
    pack = assemble_pack(
        [GoodCore(), WrongNameSlot(), BadReasonExcSlot(), BoomSlot()],
        req,
        timeouts={},
        default_timeout=1.0,
    )
    by_name = {s.name: s for s in pack.slots}
    assert by_name["core"].degraded is None
    assert by_name["recall"].degraded == "invalid"
    assert by_name["task"].degraded == "invalid"
    assert by_name["topics"].degraded == "error"


# --- I4: metering requires BOTH YAML usage.enabled and context.metering -------


def test_i4_metering_requires_yaml_usage_enabled_env_override_cannot_enable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MEMFW_USAGE_SIGNAL=1 keeps memory_used working but cannot enable context metering."""

    import sqlite3

    from memfw.usage import projection_path

    repo = _make_vault(
        tmp_path,
        extended=True,
        metering=True,
        usage_enabled=False,
        record_access=False,
    )
    repo.add("Sample", "Synthetic sample body", memory_id="m-i4", privacy="shared")

    # Env override turns usage_signal ON, but YAML runtime.usage.enabled is False.
    from memfw.runtime.settings import resolve_settings

    monkeypatch.setenv("MEMFW_USAGE_SIGNAL", "1")
    settings_on = resolve_settings(environ=os.environ)
    assert settings_on.usage_signal is True
    rt_env_on = build_runtime(
        repo.root, usage_signal=settings_on.usage_signal, record_access=False
    )
    rt_env_on.usage_clock = lambda: NOW
    assert rt_env_on.usage_enabled() is True
    assert rt_env_on.context_metering_enabled() is False

    store = projection_path(repo.root)
    rt_env_on.memory_context(v=2, slots=["core"], session_ref="s-i4", app="alpha", now=NOW)
    assert not store.exists()

    # Existing memory_used override behavior is preserved.
    assert rt_env_on.memory_used(["m-i4"], "s-i4", app="alpha") == {"ok": True}
    assert store.is_file()
    with sqlite3.connect(store) as conn:
        used_rows = conn.execute("SELECT memory_id FROM used").fetchall()
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
    assert used_rows == [("m-i4",)]
    assert "context_assemblies" not in tables

    # Reverse combination: YAML usage=True & metering=True, env MEMFW_USAGE_SIGNAL=0 -> both OFF.
    repo2 = _make_vault(
        tmp_path / "r2",
        extended=True,
        metering=True,
        usage_enabled=True,
        record_access=False,
    )
    monkeypatch.setenv("MEMFW_USAGE_SIGNAL", "0")
    settings_off = resolve_settings(environ=os.environ)
    assert settings_off.usage_signal is False
    rt_env_off = build_runtime(
        repo2.root, usage_signal=settings_off.usage_signal, record_access=False
    )
    assert rt_env_off.usage_enabled() is False
    assert rt_env_off.context_metering_enabled() is False
    rt_env_off.memory_context(v=2, slots=["core"], session_ref="s-i4b", app="alpha", now=NOW)
    assert not projection_path(repo2.root).exists()

    # Both YAML switches True (no disabling override) -> context metering ON.
    monkeypatch.delenv("MEMFW_USAGE_SIGNAL", raising=False)
    settings_none = resolve_settings(environ=os.environ)
    assert settings_none.usage_signal is None
    rt_both_on = build_runtime(
        repo2.root, usage_signal=settings_none.usage_signal, record_access=False
    )
    rt_both_on.usage_clock = lambda: NOW
    assert rt_both_on.context_metering_enabled() is True
    rt_both_on.memory_context(v=2, slots=["core"], session_ref="s-i4c", app="alpha", now=NOW)
    assert projection_path(repo2.root).is_file()


# --- I6: metering sync wait <= 50ms, drops row + logs stderr + increments -----


def test_i6_metering_sqlite_lock_timeout_drops_row_and_bounds_latency(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """When usage SQLite is write-locked, metering drops within 50ms cap and logs stderr."""

    import sqlite3

    from memfw.usage import projection_path

    repo = _make_vault(
        tmp_path,
        extended=True,
        metering=True,
        usage_enabled=True,
        record_access=False,
    )
    rt = build_runtime(repo.root, record_access=False)
    rt.usage_clock = lambda: NOW

    # Seed the usage database with one clean call first.
    first = rt.memory_context(v=2, slots=["core"], session_ref="s-seed", app="alpha", now=NOW)
    assert first["v"] == 2
    assert rt.context_metering_dropped == 0
    store = projection_path(repo.root)
    assert store.is_file()

    # Hold an exclusive write transaction from a second connection.
    locker = sqlite3.connect(store, isolation_level=None)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        capsys.readouterr()
        t0 = time.monotonic()
        second = rt.memory_context(
            v=2, slots=["core"], session_ref="s-locked", app="alpha", now=NOW
        )
        elapsed = time.monotonic() - t0
    finally:
        locker.execute("ROLLBACK")
        locker.close()

    # Response is unaffected and did NOT wait 5 seconds.
    assert second["v"] == 2
    assert second["pack_version"] == first["pack_version"]
    assert elapsed < 0.25
    err = capsys.readouterr().err
    assert "context_metering_dropped" in err
    assert rt.context_metering_dropped == 1

    # Confirm the dropped row was NOT written even after lock release.
    time.sleep(0.05)
    with sqlite3.connect(store) as conn:
        sessions = {
            r[0] for r in conn.execute("SELECT session_ref FROM context_assemblies").fetchall()
        }
    assert sessions == {"s-seed"}


def test_i6_metering_slow_custom_sink_drops_at_50ms_cap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A slow custom usage sink cannot delay response past the 50ms cap."""

    repo = _make_vault(
        tmp_path,
        extended=True,
        metering=True,
        usage_enabled=True,
        record_access=False,
    )
    release = threading.Event()

    class SlowSink:
        def record(self, signal: Any) -> None:
            del signal

        def record_context_assembly(self, **kwargs: Any) -> None:
            del kwargs
            release.wait(timeout=2.0)

    rt = build_runtime(repo.root, record_access=False, usage_sink=SlowSink())
    rt.usage_clock = lambda: NOW
    capsys.readouterr()
    t0 = time.monotonic()
    res = rt.memory_context(v=2, slots=["core"], session_ref="s-slow", app="alpha", now=NOW)
    elapsed = time.monotonic() - t0
    release.set()

    assert res["v"] == 2
    assert elapsed < 0.25
    assert "context_metering_dropped" in capsys.readouterr().err
    assert rt.context_metering_dropped == 1
