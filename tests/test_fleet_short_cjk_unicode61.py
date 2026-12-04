from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from memfw import index
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from tests.test_wire_fleet_notes_gateway import _call_tool


@pytest.mark.parametrize("mode", ["fts", "two_stage"])
@pytest.mark.parametrize("query", ["迁移", "迁移 Calibrator"])
def test_fleet_cjk_admission_applies_when_sqlite_uses_unicode61(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    query: str,
) -> None:
    monkeypatch.setattr(index, "_supports_trigram", lambda: False)
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Visible a", "迁移 Calibrator", memory_id="visible-a", privacy="public")
    repo.add(
        "Visible b", "迁移 Calibrator Calibrator Calibrator",
        memory_id="visible-b", privacy="public",
    )
    gateway = Gateway(repo.root, app="codex", fleet_compat=True, clearance="public")

    def page() -> list[tuple[str, float, float | None]]:
        index.MemoryIndex(repo.index_path).rebuild(repo)
        with sqlite3.connect(repo.index_path) as db:
            sql = db.execute("SELECT sql FROM sqlite_master WHERE name='memory_fts'").fetchone()
        assert "unicode61" in sql[0]
        payload, failed = _call_tool(gateway, "memory_search", {
            "query": query, "mode": mode,
        }, capsys=capsys)
        assert not failed
        return [(row["id"], row["score"], row.get("raw_score")) for row in payload["results"]]

    before = page()
    assert {identifier for identifier, _, _ in before} == {"visible-a", "visible-b"}
    repo.add(
        "Retired", "迁移 Calibrator " * 100, memory_id="retired",
        privacy="public", tags=["lifecycle:retired"],
    )
    assert page() == before
