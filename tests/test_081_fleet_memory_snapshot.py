"""Fleet memory search uses one accepted vault configuration through both lookups."""

from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.runtime.runtime import Runtime
from memfw.runtime.vault_yaml import MAX_VAULT_YAML_BYTES
from tests.test_wire_fleet_notes_gateway import _call_tool, _rpc


def _calibration_vault(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "vault")
    repo.init()
    config = repo.read_config()
    config["legacy_privacy_default"] = "public"
    repo.configure(config)
    repo.add("Calibration fixture", "Synthetic calibration body", memory_id="visible")
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo


def _swap_config(repo: Repository) -> None:
    replacement = repo.root / "replacement.yaml"
    replacement.write_bytes(b"#" + b"x" * MAX_VAULT_YAML_BYTES)
    replacement.replace(repo.config_path)


def _assert_config_error(
    gateway: Gateway, tool: str, args: dict[str, Any], capsys: pytest.CaptureFixture[str],
) -> None:
    envelope = _rpc(
        gateway, "tools/call", {"name": tool, "arguments": args}, capsys=capsys,
    )["result"]
    assert envelope["isError"] is True
    assert envelope["content"] == [{"type": "text", "text": "config_error"}]


def test_fleet_scope_all_uses_accepted_config_for_primary_and_lexical_probe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _calibration_vault(tmp_path)
    search = Runtime.search
    calls: list[str] = []

    def replace_before_primary(runtime: Runtime, *args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append("primary")
        _swap_config(repo)
        payload = search(runtime, *args, **kwargs)
        assert [row["id"] for row in payload["results"]] == ["visible"]
        # The wrapper must fill this page via its real read-only lexical probe.
        return {**payload, "results": []}

    monkeypatch.setattr(Runtime, "search", replace_before_primary)
    gateway = Gateway(repo.root, fleet_compat=True, clearance="public", app="codex")
    args = {"query": "calibration", "mode": "fts", "scope": "all"}

    page, is_error = _call_tool(gateway, "memory_search", args, capsys=capsys)

    assert not is_error, page
    assert [row["id"] for row in page["results"]] == ["visible"]
    assert page["events"] == []
    assert calls == ["primary"]

    _assert_config_error(gateway, "memory_search", args, capsys)
    assert calls == ["primary"]


def test_fleet_memory_explore_keeps_snapshot_through_detail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _calibration_vault(tmp_path)
    search = Runtime.search
    calls: list[str] = []

    def replace_after_primary(runtime: Runtime, *args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append("primary")
        payload = search(runtime, *args, **kwargs)
        assert [row["id"] for row in payload["results"]] == ["visible"]
        _swap_config(repo)
        return payload

    monkeypatch.setattr(Runtime, "search", replace_after_primary)
    gateway = Gateway(repo.root, fleet_compat=True, clearance="public", app="codex")
    args = {"query": "calibration", "top": 1}

    page, is_error = _call_tool(gateway, "memory_explore", args, capsys=capsys)

    assert not is_error, page
    (item,) = page["items"]
    assert item["path"] == "memories/visible.md"
    assert item["content"] == "Synthetic calibration body"
    assert calls == ["primary"]

    _assert_config_error(gateway, "memory_explore", args, capsys)
    assert calls == ["primary"]
