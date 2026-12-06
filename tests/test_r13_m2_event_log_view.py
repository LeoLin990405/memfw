"""0.8.1 step 13 Minor 2: the event round logs the event admission view."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from tests.test_wire_fleet_notes_gateway import _call_tool


def test_event_round_logs_the_admitted_event(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    area = tmp_path.resolve()
    repo = Repository(area / "vault")
    repo.init()
    repo.add(
        "Calibration", "Calibration procedure", memory_id="mem-hit", privacy="public",
    )
    repo.add(
        "Calibration", "Calibration event", memory_id="event-hit", privacy="public",
        tags=["fleet_path:feedback-change-event-event-hit.md"],
    )
    meta = repo.root / "status" / "memory-meta-index.json"
    meta.parent.mkdir(exist_ok=True)
    meta.write_text(
        json.dumps({"items": [
            {"path": "mem-hit.md", "okf_status": "confirmed"},
            {"path": "feedback-change-event-event-hit.md", "okf_status": "confirmed"},
        ]}),
        encoding="utf-8",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    log = area / "outside" / "trace.jsonl"
    config = repo.read_config()
    config["runtime"] = {"recall": {
        "adapter_mode": "on",
        "shadow_log": str(log),
        "total_timeout_seconds": 2.5,
    }}
    repo.configure(config)
    gateway = Gateway(repo.root, app="codex", clearance="public", fleet_compat=True)
    page, error = _call_tool(gateway, "memory_search", {
        "query": "Calibration", "mode": "two_stage", "policy": "strict",
        "search_scope": "all", "limit": 5,
    }, capsys=capsys)
    assert not error, page
    assert any(row["id"] == "event-hit" for row in page.get("events") or page["results"])
    deadline = time.monotonic() + 2
    lines: list[dict[str, object]] = []
    while time.monotonic() < deadline:
        if log.is_file() and log.read_text(encoding="utf-8").endswith("\n"):
            lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            if any("event-hit" in row.get("ids", []) for row in lines):
                break
        time.sleep(0.02)
    assert any("event-hit" in row.get("ids", []) for row in lines), lines
