"""Fleet must not return a disappeared memory the clearance does not admit."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway

MARKER = "quillvapor-private-marker-7714"
PUBLIC_MARKER = "quillvapor-public-marker-7715"
SHARED_MARKER = "quillvapor-shared-marker-7716"


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in (
        "MEMFW_MCP_CLEARANCE",
        "MEMFW_MCP_FLEET_COMPAT",
        "MEMFW_ROOT",
        "MEMFW_CATALOG_DB",
        "MEMFW_APP",
    ):
        monkeypatch.delenv(name, raising=False)


def _call(
    gateway: Gateway,
    name: str,
    arguments: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> Any:
    capsys.readouterr()
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    raw = capsys.readouterr().out.strip()
    assert raw
    response = json.loads(raw)
    assert "error" not in response, response
    result = response["result"]
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


def _vault(tmp_path: Path) -> tuple[Repository, Any, Any]:
    repository = Repository(tmp_path / "vault")
    repository.init()
    private = repository.add(
        f"Hidden {MARKER}",
        f"body {MARKER} must stay off the remote wire",
        memory_id="mem-quillvapor-gone",
        privacy="local-private",
    )
    public = repository.add(
        f"Shown {PUBLIC_MARKER}",
        f"body {PUBLIC_MARKER} may stay when the file vanishes mid-search",
        memory_id="mem-quillvapor-public",
        privacy="public",
    )
    MemoryIndex(repository.index_path).rebuild(repository)
    return repository, private, public


def _returned_ids(payload: dict[str, Any]) -> set[str]:
    found: set[str] = set()
    blobs: list[Any] = [payload]
    search = payload.get("search")
    if isinstance(search, dict):
        blobs.append(search)
    for blob in blobs:
        for row in blob.get("results") or []:
            if isinstance(row, dict) and row.get("id"):
                found.add(str(row["id"]))
        for item in blob.get("items") or []:
            if not isinstance(item, dict):
                continue
            result = item.get("result")
            if isinstance(result, dict) and result.get("id"):
                found.add(str(result["id"]))
            content = item.get("content")
            if isinstance(content, str):
                found.add(content)
    return found


def test_remote_explore_and_search_drop_a_deleted_private_memory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repository, private, _public = _vault(tmp_path)
    (repository.memories_dir / f"{private.id}.md").unlink()
    gateway = Gateway(repository.root, fleet_compat=True)
    explore = _call(gateway, "memory_explore", {"query": MARKER, "top": 5}, capsys)
    search = _call(gateway, "memory_search", {"query": MARKER}, capsys)
    for payload in (explore, search):
        assert private.id not in _returned_ids(payload)
        assert MARKER not in json.dumps(payload.get("items"))
        assert MARKER not in json.dumps(payload.get("results"))
        search_blob = payload.get("search")
        if isinstance(search_blob, dict):
            assert MARKER not in json.dumps(search_blob.get("results"))


def test_remote_explore_drops_a_private_file_removed_during_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repository, private, public = _vault(tmp_path)
    gateway = Gateway(repository.root, fleet_compat=True)
    private_path = repository.memories_dir / f"{private.id}.md"
    public_path = repository.memories_dir / f"{public.id}.md"
    original = gateway.runtime.search

    def search_then_unlink(*args: Any, **kwargs: Any) -> dict[str, Any]:
        payload = original(*args, **kwargs)
        private_path.unlink(missing_ok=True)
        public_path.unlink(missing_ok=True)
        return payload

    monkeypatch.setattr(gateway.runtime, "search", search_then_unlink)
    explore = _call(gateway, "memory_explore", {"query": "quillvapor", "top": 5}, capsys)
    dumped = json.dumps(explore)
    assert MARKER not in dumped
    assert private.id not in dumped
    assert public.id in dumped
    assert "source_error:memory_get" in explore["retrieval_health"]["reasons"]


def test_switch_off_still_reports_a_public_file_removed_during_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repository, _private, public = _vault(tmp_path)
    config = repository.read_config()
    config["privacy"] = {"missing_default_unified": False}
    repository.configure(config)
    gateway = Gateway(repository.root, fleet_compat=True)
    public_path = repository.memories_dir / f"{public.id}.md"
    original = gateway.runtime.search

    def search_then_unlink(*args: Any, **kwargs: Any) -> dict[str, Any]:
        payload = original(*args, **kwargs)
        public_path.unlink(missing_ok=True)
        return payload

    monkeypatch.setattr(gateway.runtime, "search", search_then_unlink)
    explore = _call(gateway, "memory_explore", {"query": PUBLIC_MARKER, "top": 5}, capsys)
    assert public.id in _returned_ids(explore)
    assert "source_error:memory_get" in explore["retrieval_health"]["reasons"]


def _privacy_labels(payload: dict[str, Any], memory_id: str) -> list[str]:
    found: list[str] = []

    def walk(value: Any, armed: bool) -> None:
        if isinstance(value, dict):
            here = armed or value.get("id") == memory_id
            privacy = value.get("privacy")
            if here and isinstance(privacy, str):
                found.append(privacy)
            for item in value.values():
                walk(item, here)
        elif isinstance(value, list):
            for item in value:
                walk(item, armed)

    walk(payload, False)
    return found


def test_shared_file_removed_during_search_is_not_labeled_public(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    shared = repository.add(
        f"Shown {SHARED_MARKER}",
        f"body {SHARED_MARKER} stays shared when the file vanishes",
        memory_id="mem-quillvapor-shared",
        privacy="shared",
    )
    MemoryIndex(repository.index_path).rebuild(repository)
    gateway = Gateway(repository.root, fleet_compat=True)
    shared_path = repository.memories_dir / f"{shared.id}.md"
    original = gateway.runtime.search

    def search_then_unlink(*args: Any, **kwargs: Any) -> dict[str, Any]:
        payload = original(*args, **kwargs)
        shared_path.unlink(missing_ok=True)
        return payload

    monkeypatch.setattr(gateway.runtime, "search", search_then_unlink)
    explore = _call(gateway, "memory_explore", {"query": SHARED_MARKER, "top": 5}, capsys)
    assert shared.id in _returned_ids(explore)
    labels = _privacy_labels(explore, shared.id)
    assert labels
    assert "public" not in labels
    assert "shared" in labels
