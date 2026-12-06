"""0.8.1 step 12 item 4: Fleet search logs only ids the response admits."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from tests.test_cursor_081_shadowlog_hold import _read_shadow_row
from tests.test_wire_fleet_notes_gateway import _call_tool


def _configure(repo: Repository, recall: dict[str, Any]) -> None:
    config = repo.read_config()
    config["runtime"] = {"recall": recall}
    repo.configure(config)


@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_search_shadow_log_matches_admitted_response(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: str,
) -> None:
    repo = Repository(tmp_path.resolve() / "vault")
    repo.init()
    repo.add(
        "Eligible fixture", "Calibration fixture eligible",
        memory_id="eligible", privacy="public", tags=["fleet_path:eligible.md"],
    )
    repo.add(
        "Deprecated fixture", "Calibration fixture deprecated",
        memory_id="deprecated", privacy="public", tags=["fleet_path:deprecated.md"],
    )
    sidecar = repo.root / "status" / "memory-meta-index.json"
    sidecar.parent.mkdir(exist_ok=True)
    sidecar.write_text(json.dumps({"items": [
        {"path": "eligible.md", "okf_status": "confirmed"},
        {"path": "deprecated.md", "okf_status": "deprecated"},
    ]}), encoding="utf-8")
    MemoryIndex(repo.index_path).rebuild(repo)
    log = tmp_path.resolve() / "shadow.jsonl"
    _configure(repo, {
        "adapter_mode": mode,
        "shadow_log": str(log),
        "lifecycle_source": str(sidecar),
    })
    gateway = Gateway(repo.root, app="codex", fleet_compat=True, clearance="public")
    page, error = _call_tool(gateway, "memory_search", {
        "query": "Calibration fixture",
        "mode": "two_stage",
        "status": "confirmed",
        "limit": 5,
    }, capsys=capsys)
    assert not error, page
    response_ids = [row["id"] for row in page["results"]]
    assert response_ids == ["eligible"]
    row = _read_shadow_row(log)
    assert "deprecated" not in row["ids"]
    assert row["ids"] == response_ids
    assert row["count"] == len(row["ids"])
