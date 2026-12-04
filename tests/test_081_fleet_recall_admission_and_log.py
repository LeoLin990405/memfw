"""Fleet entry point regressions for 0.8.1 recall admission and trace isolation."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.runtime import recall_shadow
from tests.test_cursor_081_shadowlog_hold import ONLY_IDS, _read_shadow_row
from tests.test_wire_fleet_notes_gateway import _call_tool


def _configure(repo: Repository, recall: dict[str, Any]) -> None:
    config = repo.read_config()
    config["runtime"] = {"recall": recall}
    repo.configure(config)


def _gateway(repo: Repository) -> Gateway:
    return Gateway(repo.root, app="codex", fleet_compat=True, clearance="public")


def test_fleet_two_stage_cjk_scores_ignore_excluded_adapter_candidate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = Repository(tmp_path.resolve() / "vault")
    repo.init()
    repo.add("Visible A", "Calibrator 迁移方法。", memory_id="visible-a", privacy="public",
             tags=["fleet_path:visible-a.md"])
    repo.add("Visible B", "Calibrator Calibrator 迁移迁移，继续迁移。",
             memory_id="visible-b", privacy="public", tags=["fleet_path:visible-b.md"])
    sidecar = repo.root / "status" / "memory-meta-index.json"
    sidecar.parent.mkdir(exist_ok=True)
    sidecar.write_text(json.dumps({"items": [
        {"path": "visible-a.md", "okf_status": "confirmed"},
        {"path": "visible-b.md", "okf_status": "confirmed"},
        {"path": "excluded.md", "okf_status": "deprecated"},
    ]}), encoding="utf-8")
    _configure(repo, {"adapter_mode": "on", "adapters": [{
        "factory": ONLY_IDS, "weight": 10.0,
        "options": {"name": "test-adapter", "ids": ["excluded", "visible-a", "visible-b"]},
    }]})
    gateway = _gateway(repo)

    def search(mode: str) -> list[tuple[str, float, tuple[str, ...]]]:
        page, error = _call_tool(gateway, "memory_search", {
            "query": "迁移 Calibrator", "mode": mode, "status": "confirmed", "limit": 2,
        }, capsys=capsys)
        assert not error, page
        return [(row["id"], row["score"], tuple(row.get("providers", ())))
                for row in page["results"]]

    MemoryIndex(repo.index_path).rebuild(repo)
    baseline_fts = search("fts")
    baseline_two_stage = search("two_stage")
    assert {row[0] for row in baseline_two_stage} == {"visible-a", "visible-b"}
    assert all("test-adapter" in row[2] for row in baseline_two_stage)

    repo.add("Calibrator", "Calibrator 迁移 " * 30, memory_id="excluded", privacy="public",
             tags=["fleet_path:excluded.md"])
    MemoryIndex(repo.index_path).rebuild(repo)

    assert search("fts") == baseline_fts
    assert search("two_stage") == baseline_two_stage


def test_fleet_recall_hung_log_keeps_main_slot_available(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    area = tmp_path.resolve()
    repo = Repository(area / "vault")
    repo.init()
    repo.add("Calibration", "Calibration procedure", memory_id="mem-cal-01", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    log = area / "outside" / "trace.jsonl"
    _configure(repo, {"adapter_mode": "on", "total_timeout_seconds": 0.4,
                      "max_inflight": 1, "shadow_log": str(log)})
    gateway = _gateway(repo)
    entered, release = Event(), Event()
    finished = (Event(), Event())
    real_append = recall_shadow.append_recall_shadow
    append_count = 0

    def stalled_append(*args: Any, **kwargs: Any) -> None:
        nonlocal append_count
        attempt = append_count
        append_count += 1
        entered.set()
        try:
            assert release.wait(6)
            real_append(*args, **kwargs)
        finally:
            finished[attempt].set()

    def recall(gw: Gateway) -> tuple[list[str], Any]:
        page, error = _call_tool(gw, "recall", {"query": "calibration"}, capsys=capsys)
        assert not error, page
        return [row["id"] for row in page["results"]], page["degraded"].get("memory")

    monkeypatch.setattr(recall_shadow, "_warned_reasons", set())
    monkeypatch.setattr(recall_shadow, "append_recall_shadow", stalled_append)
    try:
        assert recall(gateway) == (["mem-cal-01"], None)
        assert entered.is_set() and not finished[0].is_set()
        timeout_warnings = [record.message for record in caplog.records]
        assert recall(gateway) == (["mem-cal-01"], None)
        assert recall(gateway) == (["mem-cal-01"], None)
        assert not finished[0].is_set()
        assert append_count == 1
        assert recall(_gateway(repo)) == (["mem-cal-01"], None)
        assert append_count == 2
        assert timeout_warnings.count("shadow_log_failed") == 1
        assert [record.message for record in caplog.records].count("shadow_log_failed") == 2
    finally:
        release.set()
        assert all(event.wait(3) for event in finished[:append_count])
    assert not log.exists()


def test_fleet_shadow_log_rechecks_since_lifecycle_and_keeps_shadow_only_hit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    area = tmp_path.resolve()
    repo = Repository(area / "vault", clock=lambda: datetime(2025, 1, 1, tzinfo=UTC))
    repo.init()
    repo.add("Older public match", "迁移 Calibrator", memory_id="old-public", privacy="public")
    latest = Repository(repo.root, clock=lambda: datetime(2026, 2, 1, tzinfo=UTC))
    latest.add("Current public match", "迁移 Calibrator", memory_id="new-public", privacy="public")
    latest.add("Current private match", "迁移 Calibrator", memory_id="new-private",
               privacy="local-private")
    latest.add("Current retired match", "迁移 Calibrator", memory_id="retired-public",
               privacy="public", tags=["lifecycle:retired"])
    latest.add("Adapter-only match", "Standalone fixture", memory_id="shadow-only",
               privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    log = area / "outside" / "trace.jsonl"
    _configure(repo, {"adapter_mode": "shadow", "shadow_log": str(log), "adapters": [{
        "factory": ONLY_IDS, "weight": 50.0,
        "options": {"ids": ["old-public", "retired-public", "new-private", "shadow-only"]},
    }]})

    page, error = _call_tool(_gateway(repo), "recall", {
        "query": "迁移 Calibrator", "since": "2026-01-01T00:00:00Z",
    }, capsys=capsys)
    assert not error, page
    assert [row["id"] for row in page["results"]] == ["new-public"]
    row = _read_shadow_row(log)
    assert set(row["ids"]) == {"new-public", "shadow-only"}
    assert row["count"] == 2
