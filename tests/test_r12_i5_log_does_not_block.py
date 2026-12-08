"""0.8.1 step 12 item 5: Fleet search does not wait out a stalled shadow append."""

from __future__ import annotations

import threading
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
    entered = threading.Event()
    release = threading.Event()

    def stalled_append(*_args: Any, **_kwargs: Any) -> None:
        entered.set()
        release.wait(3)

    monkeypatch.setattr(recall_shadow, "_warned_reasons", set())
    monkeypatch.setattr(recall_shadow, "append_recall_shadow", stalled_append)
    box: dict[str, Any] = {}

    def run() -> None:
        started = time.monotonic()
        box["out"] = _call_tool(gateway, "memory_search", {
            "query": "Calibration", "mode": "two_stage", "limit": 2,
        }, capsys=capsys)
        box["elapsed"] = time.monotonic() - started

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert entered.wait(2)
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline and "elapsed" not in box:
            time.sleep(0.01)
        assert "elapsed" in box
        assert box["elapsed"] < 1.0, box["elapsed"]
        page, error = box["out"]
        assert not error, page
        assert [row["id"] for row in page["results"]] == ["mem-cal-01"]
    finally:
        release.set()
        worker.join(3)
