"""Quality audit: filter builtin hybrid and event pages before the caller cuts them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.ports.types import Availability, Candidate
from memfw.recall.builtin import HybridProvider
from tests.test_cursor_081_shadowlog_hold import ONLY_IDS
from tests.test_wire_fleet_notes_gateway import _call_tool

TERM = "Quokkaplume"


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_EMBEDDING_URL", raising=False)
    monkeypatch.delenv("MEMFW_EMBEDDING_MODEL", raising=False)


def _ids(payload: dict[str, Any]) -> list[str]:
    return [str(row["id"]) for row in payload["results"]]


def test_hybrid_status_filter_keeps_the_eligible_hit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    blocked = [f"blocked-{index:02d}" for index in range(1, 21)]
    eligible = "adapter-hit"
    for identifier in blocked:
        repo.add(
            "Synthetic record",
            "An unrelated public fixture.",
            memory_id=identifier,
            privacy="public",
            tags=[f"fleet_path:{identifier}.md"],
        )
    repo.add(
        "Synthetic record",
        "An unrelated public fixture.",
        memory_id=eligible,
        privacy="public",
        tags=[f"fleet_path:{eligible}.md"],
    )
    meta = repo.root / "status" / "memory-meta-index.json"
    meta.parent.mkdir(exist_ok=True)
    meta.write_text(
        json.dumps(
            {
                "items": [
                    {"path": f"{eligible}.md", "okf_status": "confirmed"},
                    *[
                        {"path": f"{identifier}.md", "okf_status": "deprecated"}
                        for identifier in blocked
                    ],
                ]
            }
        ),
        encoding="utf-8",
    )
    config = repo.read_config()
    config["runtime"] = {
        "recall": {
            "adapter_mode": "on",
            "adapters": [
                {
                    "factory": ONLY_IDS,
                    "weight": 0.5,
                    "options": {"name": "sample", "ids": [eligible]},
                }
            ],
        }
    }
    repo.configure(config)
    MemoryIndex(repo.index_path).rebuild(repo)

    def available(self: HybridProvider) -> Availability:
        return Availability.ok()

    def search(self: HybridProvider, query: str, **kwargs: object) -> list[Candidate]:
        del query, kwargs
        return [
            Candidate(
                ref=identifier,
                ref_kind="memory_id",
                score=1.0,
                provider=self.name,
                rank=index,
            )
            for index, identifier in enumerate(blocked, start=1)
        ]

    monkeypatch.setattr(HybridProvider, "available", available)
    monkeypatch.setattr(HybridProvider, "search", search)
    gateway = Gateway(
        repo.root, app="codex", clearance="public", fleet_compat=True, embedder=object(),
    )
    found: dict[int, list[str]] = {}
    for limit in (2, 25):
        payload, is_error = _call_tool(
            gateway,
            "memory_search",
            {
                "query": "Calibrator policy",
                "mode": "two_stage",
                "status": "confirmed",
                "limit": limit,
            },
            capsys=capsys,
        )
        assert not is_error, payload
        assert payload["degraded"] is False, payload
        found[limit] = _ids(payload)
    for limit, ids in found.items():
        assert eligible in ids, (limit, ids)
        assert not any(item.startswith("blocked-") for item in ids), (limit, ids)


def test_event_status_filter_keeps_the_weaker_hit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    blocked = [f"blocked-{index:02d}" for index in range(1, 21)]
    eligible = "event-hit"

    def event_path(identifier: str) -> str:
        # One fleet_path tag has to be both the change-event marker and the meta join.
        return f"feedback-change-event-{identifier}.md"

    for identifier in (*blocked, eligible):
        repo.add(
            "Synthetic event",
            (TERM + " ") * (30 if identifier != eligible else 1),
            memory_id=identifier,
            privacy="public",
            tags=[f"fleet_path:{event_path(identifier)}"],
        )
    meta = repo.root / "status" / "memory-meta-index.json"
    meta.parent.mkdir(exist_ok=True)
    meta.write_text(
        json.dumps(
            {
                "items": [
                    {"path": event_path(eligible), "okf_status": "confirmed"},
                    *[
                        {"path": event_path(identifier), "okf_status": "deprecated"}
                        for identifier in blocked
                    ],
                ]
            }
        ),
        encoding="utf-8",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    gateway = Gateway(repo.root, app="codex", clearance="public", fleet_compat=True)
    found: dict[int, list[str]] = {}
    for limit in (2, 25):
        payload, is_error = _call_tool(
            gateway,
            "memory_search",
            {
                "query": TERM,
                "mode": "fts",
                "scope": "events",
                "status": "confirmed",
                "limit": limit,
            },
            capsys=capsys,
        )
        assert not is_error, payload
        found[limit] = _ids(payload)
    # limit=2 keeps the original internal page of 20, so rank 21 is absent.
    # A wider page still returns the one eligible event.
    assert found[2] == []
    assert found[25] == [eligible]
