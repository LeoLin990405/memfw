"""0.8.1 step 13 I3: Fleet health reads Availability.available."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.notes import HashEmbeddingProvider


def _status(root: Path, *, embedder: Any | None = None) -> dict[str, Any]:
    gateway = Gateway(
        root, app="codex", clearance="public", fleet_compat=True, embedder=embedder,
    )
    responses: list[dict[str, Any]] = []
    gateway.respond = responses.append  # type: ignore[method-assign]
    gateway.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "memory_status", "arguments": {}},
    })
    result = responses.pop()["result"]
    assert not result.get("isError"), result
    return dict(json.loads(result["content"][0]["text"]))


def _search(root: Path, *, embedder: Any | None = None) -> dict[str, Any]:
    gateway = Gateway(
        root, app="codex", clearance="public", fleet_compat=True, embedder=embedder,
    )
    responses: list[dict[str, Any]] = []
    gateway.respond = responses.append  # type: ignore[method-assign]
    gateway.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "memory_search", "arguments": {
            "query": "nightly calibration fixture", "mode": "two_stage", "limit": 2,
        }},
    })
    result = responses.pop()["result"]
    assert not result.get("isError"), result
    return dict(json.loads(result["content"][0]["text"]))


def _vault(tmp_path: Path, factory: str) -> Path:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add(
        "Calibration", "nightly calibration fixture notes for the public vault",
        memory_id="fixture", privacy="public",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    config = repo.read_config()
    config["runtime"] = {"recall": {"adapter_mode": "on", "adapters": [{"factory": factory}]}}
    repo.configure(config)
    return repo.root


def test_confirmed_unavailable_adapter_is_not_reported_available(tmp_path: Path) -> None:
    root = _vault(tmp_path, "tests.recall_adapter_stub:down_factory")
    embedder = HashEmbeddingProvider(8)
    status = _status(root, embedder=embedder)
    row = status["recall_adapters"][0]
    assert row["name"] == "down"
    assert row["available"] is False
    assert row["reason"] == "unreachable"
    assert status["state"] == "degraded"
    assert "unavailable:unreachable" in status["issues"]
    page = _search(root, embedder=embedder)
    assert [row["id"] for row in page["results"]] == ["fixture"]
    assert page["degraded"] is True


def test_available_adapter_stays_available(tmp_path: Path) -> None:
    root = _vault(tmp_path, "tests.recall_adapter_stub:factory")
    status = _status(root, embedder=HashEmbeddingProvider(8))
    row = status["recall_adapters"][0]
    assert row["name"] == "stub"
    assert row["available"] is True
    assert "reason" not in row
    assert not any(str(issue).startswith("unavailable:") for issue in status["issues"])


def test_qdrant_without_embedder_matches_query_degradation(tmp_path: Path) -> None:
    root = _vault(tmp_path, "memfw_adapter_qdrant:factory")
    status = _status(root)
    row = status["recall_adapters"][0]
    assert row["available"] is False
    assert row["reason"] == "no_embedder"
    assert status["state"] == "degraded"
    assert "no_embedder" in status["issues"]
