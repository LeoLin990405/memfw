"""An accepted configuration applies through the end of one tool call."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

import memfw.runtime.search as search_flow
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.ports.vault_yaml_io import MAX_VAULT_YAML_BYTES
from tests.test_corroboration_display import _vault as corroboration_vault
from tests.test_mcp_dream import _call


@pytest.fixture
def indexed(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Calibration", "Synthetic calibration.", memory_id="calibration", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo


def _body(response: dict[str, Any]) -> dict[str, Any]:
    assert not response["isError"], response
    return json.loads(response["content"][0]["text"])


def _config_error(response: dict[str, Any]) -> None:
    assert response["isError"]
    assert response["content"] == [{"type": "text", "text": "config_error"}]


@pytest.mark.parametrize("mode", ["fts", "two_stage", "fleet_recall"])
def test_search_finishes_with_accepted_vault_after_fifo_replacement(
    indexed: Repository, mode: str, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fleet = mode == "fleet_recall"
    gateway = Gateway(indexed.root, app="codex", clearance="public", fleet_compat=fleet)
    name = "recall" if fleet else "memory_search"
    args = {"query": "Calibration", **({} if fleet else {"mode": mode})}

    def check_hits() -> None:
        payload = _body(_call(gateway, name, args, capsys))
        assert [row["id"] for row in payload["results"]] == ["calibration"]
        assert not payload["degraded"]

    check_hits()
    fifo = indexed.root / "replacement.fifo"
    os.mkfifo(fifo)
    with monkeypatch.context() as patch:
        if fleet:
            capture = gateway.runtime.fleet_recall_config

            def rotate_after_capture(*args: Any, **kwargs: Any) -> Any:
                pair = capture(*args, **kwargs)
                assert pair[0].generation
                fifo.replace(indexed.config_path)
                return pair

            patch.setattr(gateway.runtime, "fleet_recall_config", rotate_after_capture)
        else:
            search = search_flow.memory_search

            def rotate_before_search(*args: Any, **kwargs: Any) -> Any:
                assert kwargs["vault_yaml"].generation
                fifo.replace(indexed.config_path)
                return search(*args, **kwargs)

            patch.setattr(search_flow, "memory_search", rotate_before_search)
        check_hits()

    next_response = _call(gateway, name, args, capsys)
    if fleet:
        payload = _body(next_response)
        assert payload["degraded"] == {"memory": "config_error", "notes": "config_error"}
    else:
        _config_error(next_response)


@pytest.mark.parametrize("mode", ["fts", "two_stage"])
def test_labels_use_accepted_share_policy_and_vault_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = corroboration_vault(tmp_path)
    gateway = Gateway(repo.root, app="claude", fleet_compat=False)
    args = {"query": "service port", "mode": mode, "labels": True}

    def corroboration() -> dict[str, Any]:
        payload = _body(_call(gateway, "memory_search", args, capsys))
        return next(row["corroboration"] for row in payload["results"] if row["id"] == "m-port-a")

    expected = corroboration()
    assert expected["count"] == 4
    label = search_flow._corroborate

    def rotate_before_labels(*args: Any, **kwargs: Any) -> Any:
        repo.config_path.write_bytes(b"#" * (MAX_VAULT_YAML_BYTES + 1))
        return label(*args, **kwargs)

    monkeypatch.setattr(search_flow, "_corroborate", rotate_before_labels)
    assert corroboration() == expected
    _config_error(_call(gateway, "memory_search", args, capsys))


@pytest.mark.parametrize("failure", ["invalid_utf8", "oversized", "open_denied"])
def test_native_get_validates_each_request_and_recovers(
    indexed: Repository, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    gateway = Gateway(indexed.root, fleet_compat=False)
    args = {"memory_id": "calibration"}
    accepted = _body(_call(gateway, "memory_get", args, capsys))
    original = indexed.config_path.read_bytes()
    with monkeypatch.context() as patch:
        if failure == "open_denied":
            opened = os.open

            def deny_config(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
                if Path(path) == indexed.config_path:
                    raise PermissionError("synthetic read failure")
                return opened(path, flags, *args, **kwargs)

            patch.setattr(os, "open", deny_config)
        else:
            indexed.config_path.write_bytes(
                b"\xff" if failure == "invalid_utf8" else b"#" * (MAX_VAULT_YAML_BYTES + 1)
            )
        _config_error(_call(gateway, "memory_get", args, capsys))
        _config_error(
            _call(gateway, "memory_search", {"mode": "fts", "query": "Calibration"}, capsys)
        )
    indexed.config_path.write_bytes(original)
    assert _body(_call(gateway, "memory_get", args, capsys)) == accepted


def test_native_get_preserves_clearance_on_valid_config(
    indexed: Repository, capsys: pytest.CaptureFixture[str],
) -> None:
    indexed.add("Local fixture", "Synthetic body.", memory_id="fixture", privacy="local-private")
    args = {"memory_id": "fixture"}
    unrestricted = Gateway(indexed.root, fleet_compat=False)
    assert _body(_call(unrestricted, "memory_get", args, capsys))["id"] == "fixture"
    public = Gateway(indexed.root, fleet_compat=False, clearance="public")
    hidden = _call(public, "memory_get", args, capsys)
    assert hidden["isError"]
    assert hidden["content"] == [{"type": "text", "text": "Memory not found: fixture"}]
