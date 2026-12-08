"""0.8.1 step 13 Minor 1: vector event pages use the original page width."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.memory_hybrid import MemoryHybridRetriever
from tests.test_wire_fleet_notes_gateway import _call_tool


class _Vector:
    dimension = 3
    fingerprint = "r13-m1-vec"

    def embed(self, texts: list[str], *, role: str = "document") -> list[list[float]]:
        del role
        return [[0.8, 0.6, 0.0] if "weaker" in text else [1.0, 0.0, 0.0] for text in texts]

TERM = "Spectrometer"


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_EMBEDDING_URL", raising=False)
    monkeypatch.delenv("MEMFW_EMBEDDING_MODEL", raising=False)


def test_vector_event_small_page_hides_rank_21(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    blocked = [f"blocked-{index:02d}" for index in range(20)]
    eligible = "event-hit"

    def event_path(identifier: str) -> str:
        return f"feedback-change-event-{identifier}.md"

    for identifier in (*blocked, eligible):
        repo.add(
            "Synthetic event",
            TERM + (" weaker" if identifier == eligible else " stronger"),
            memory_id=identifier,
            privacy="public",
            tags=[f"fleet_path:{event_path(identifier)}"],
        )
    meta = repo.root / "status" / "memory-meta-index.json"
    meta.parent.mkdir(exist_ok=True)
    meta.write_text(
        json.dumps({
            "items": [
                {"path": event_path(eligible), "okf_status": "confirmed"},
                *[
                    {"path": event_path(identifier), "okf_status": "deprecated"}
                    for identifier in blocked
                ],
            ]
        }),
        encoding="utf-8",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    embedder = _Vector()
    MemoryHybridRetriever(
        repo, embedder=embedder, record_access=False, autowarm=False,
    ).rebuild()
    gateway = Gateway(
        repo.root, app="codex", clearance="public", fleet_compat=True, embedder=embedder,
    )
    found: dict[int, list[str]] = {}
    for limit in (2, 25):
        payload, is_error = _call_tool(
            gateway,
            "memory_search",
            {
                "query": TERM,
                "mode": "vector",
                "scope": "events",
                "status": "confirmed",
                "limit": limit,
            },
            capsys=capsys,
        )
        assert not is_error, payload
        assert not payload.get("degraded"), payload.get("degraded")
        found[limit] = [str(row["id"]) for row in payload["results"]]
    assert found[2] == []
    assert found[25] == [eligible]
