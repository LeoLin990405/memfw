"""0.8.1 step 12 item 5: Fleet search does not wait out a stalled shadow append."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.runtime import recall_shadow
from tests.test_wire_fleet_notes_gateway import _call_tool


def test_memory_search_returns_inside_budget_when_log_append_stalls(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    area = tmp_path.resolve()
    repo = Repository(area / "vault")
    repo.init()
    repo.add("Calibration", "Calibration procedure", memory_id="mem-cal-01", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    log = area / "outside" / "trace.jsonl"
    config = repo.read_config()
    config["runtime"] = {"recall": {
        "adapter_mode": "on",
        "total_timeout_seconds": 2.5,
        "source_timeouts": {"shadow": 1.5},
        "shadow_log": str(log),
    }}
    repo.configure(config)
    gateway = Gateway(repo.root, app="codex", fleet_compat=True, clearance="public")

    def stalled_append(*_args: Any, **_kwargs: Any) -> None:
        time.sleep(4)

    monkeypatch.setattr(recall_shadow, "_warned_reasons", set())
    monkeypatch.setattr(recall_shadow, "append_recall_shadow", stalled_append)
    started = time.monotonic()
    page, error = _call_tool(gateway, "memory_search", {
        "query": "Calibration", "mode": "two_stage", "limit": 2,
    }, capsys=capsys)
    elapsed = time.monotonic() - started
    assert not error, page
    assert [row["id"] for row in page["results"]] == ["mem-cal-01"]
    assert elapsed < 2.5, elapsed
    assert [record.message for record in caplog.records].count("shadow_log_failed") == 1
