"""Regression tests for rev4 Codex audit fixes (C1-C2, I1-I7)."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from memfw.context import DEGRADED_INDEX_UNAVAILABLE
from memfw.core.models import EventKind, Tier
from memfw.core.repository import Repository
from memfw.runtime import build_runtime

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
    repo = Repository(root)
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
