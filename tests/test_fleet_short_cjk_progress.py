from __future__ import annotations

from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from tests.test_wire_fleet_notes_gateway import _call_tool


@pytest.mark.parametrize("query", ["迁移", "迁移 Calibrator"])
def test_strict_fleet_progress_ranks_only_admitted_change_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], query: str,
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Calibrator", "迁移 Calibrator", memory_id="ordinary", privacy="public")
    repo.add(
        "Calibrator",
        "迁移 Calibrator",
        memory_id="event-one",
        privacy="public",
        tags=["fleet_path:feedback-change-event-example-1"],
    )
    gateway = Gateway(repo.root, app="codex", fleet_compat=True, clearance="public")

    def summary() -> tuple[list[tuple[str, float]], list[tuple[str, float]]]:
        payload, failed = _call_tool(gateway, "memory_search", {
            "query": query,
            "mode": "two_stage",
            "policy": "strict",
            "intent": "progress",
        }, capsys=capsys)
        assert not failed
        return (
            [(row["id"], row["score"]) for row in payload["results"]],
            [(row["id"], row["score"]) for row in payload["events"]],
        )

    before = summary()
    assert [identifier for identifier, _ in before[0]] == ["ordinary"]
    assert [identifier for identifier, _ in before[1]] == ["event-one"]

    repo.add(
        "Calibrator",
        "迁移 Calibrator " * 30,
        memory_id="retired-event",
        privacy="public",
        tags=["fleet_path:feedback-change-event-example-2", "lifecycle:retired"],
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    assert summary() == before
