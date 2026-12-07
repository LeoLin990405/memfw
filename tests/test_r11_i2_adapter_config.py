"""0.8.1 step 11 item 2: adapter entry errors stay typed and public surfaces say config_error."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.runtime.recall_adapters import RecallConfigError, parse_entries

STUB = "tests.recall_adapter_stub:factory"
HUGE = 10**399


def _config(bad: dict[str, Any] | None) -> dict[str, Any]:
    runtime: dict[str, Any] = {"recall": {"adapter_mode": "on", "adapters": []}}
    if bad is not None:
        runtime["recall"]["adapters"] = [{"factory": STUB, **bad}]
    return {"runtime": runtime}


def _parse(bad: dict[str, Any]) -> None:
    parse_entries(_config(bad))


@pytest.mark.parametrize(
    ("bad", "code"),
    [
        ({"weight": -1}, "bad_weight"),
        ({"weight": "nope"}, "bad_weight"),
        ({"weight": HUGE}, "bad_weight"),
        ({"options": "fixture"}, "bad_options"),
    ],
)
def test_parse_entries_raises_typed_config_error(bad: dict[str, Any], code: str) -> None:
    with pytest.raises(RecallConfigError) as caught:
        _parse(bad)
    assert caught.value.code == code
    assert caught.value.diagnostic == code
    assert caught.value.public_code == "config_error"
    text = str(caught.value)
    assert "Traceback" not in text
    assert str(HUGE) not in text
    assert "fixture" not in text


def _request(gateway: Gateway, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    responses: list[dict[str, Any]] = []
    gateway.respond = responses.append  # type: ignore[method-assign]
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    return responses.pop()


def _tool_text(gateway: Gateway, name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
    outer = _request(gateway, name, arguments)
    assert "error" not in outer, outer
    result = outer["result"]
    return bool(result.get("isError")), str(result["content"][0]["text"])


def test_public_entries_map_adapter_config_errors_and_recover(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Calibration", "Fixture", memory_id="fixture", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    normal = repo.read_config()
    fleet = Gateway(repo.root, app="codex", clearance="public", fleet_compat=True)
    native = Gateway(repo.root, app="codex", clearance="public", fleet_compat=False)
    runner = CliRunner()
    cases = (
        ("negative_weight", {"weight": -1}),
        ("wrong_options_type", {"options": "fixture"}),
        ("large_integer_weight", {"weight": HUGE}),
    )
    for _name, bad in cases:
        repo.configure({**normal, **_config(bad)})
        for gateway in (fleet, native):
            is_error, text = _tool_text(
                gateway, "memory_search", {"query": "Calibration", "mode": "two_stage", "limit": 2},
            )
            assert is_error and text == "config_error"
            assert "bad_weight" not in text and "bad_options" not in text
            assert "Traceback" not in text and str(HUGE) not in text
        is_error, text = _tool_text(fleet, "recall", {"query": "Calibration", "limit": 2})
        assert not is_error, text
        payload = json.loads(text)
        assert payload.get("degraded", {}).get("memory") == "config_error"
        assert str(HUGE) not in text and "bad_weight" not in text and "bad_options" not in text
        cli = runner.invoke(
            app,
            ["search", "Calibration", "--mode", "two_stage", "--json", "--root", str(repo.root)],
        )
        assert cli.exit_code == 2
        assert "config_error" in cli.stderr
        assert "Traceback" not in cli.stderr and "Traceback" not in cli.stdout
        assert str(HUGE) not in cli.stderr and "fixture" not in cli.stderr
        assert "bad_weight" not in cli.stderr and "bad_options" not in cli.stderr

    repo.configure(normal)
    for gateway, name, arguments in (
        (fleet, "memory_search", {"query": "Calibration", "mode": "two_stage", "limit": 2}),
        (native, "memory_search", {"query": "Calibration", "mode": "two_stage", "limit": 2}),
        (fleet, "recall", {"query": "Calibration", "limit": 2}),
    ):
        is_error, text = _tool_text(gateway, name, arguments)
        assert not is_error, text
        payload = json.loads(text)
        assert any(row.get("id") == "fixture" for row in payload["results"])


def test_loaded_adapter_runtime_failure_keeps_its_diagnostic(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add(
        "Calibration",
        "nightly calibration fixture notes for the public vault",
        memory_id="fixture",
        privacy="public",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    config = repo.read_config()
    config["runtime"] = {
        "recall": {
            "adapter_mode": "on",
            "adapters": [{"factory": "tests.recall_adapter_stub:down_factory"}],
        }
    }
    repo.configure(config)
    gateway = Gateway(repo.root, app="codex", clearance="public", fleet_compat=False)
    is_error, text = _tool_text(
        gateway,
        "memory_search",
        {
            "query": "nightly calibration fixture notes for the public vault",
            "mode": "two_stage",
            "limit": 2,
        },
    )
    assert not is_error, text
    payload = json.loads(text)
    assert payload["degraded"] is True
    assert payload["recall"]["degraded"] == {"down": "unavailable:unreachable"}
    assert any(row.get("id") == "fixture" for row in payload["results"])
    assert "config_error" not in text


def test_memory_status_hides_adapter_config_diagnostics(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Calibration", "Fixture", memory_id="fixture", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    normal = repo.read_config()
    fleet = Gateway(repo.root, app="codex", clearance="public", fleet_compat=True)
    secret = "secret-option-value"
    cases = (
        {"weight": -1},
        {"options": secret},
        {"weight": HUGE},
    )
    for bad in cases:
        repo.configure({**normal, **_config(bad)})
        is_error, text = _tool_text(fleet, "memory_status", {})
        assert not is_error, text
        status = json.loads(text)
        issues = status["issues"]
        assert "recall_adapter_error:config_error" in issues
        assert not any("bad_weight" in item or "bad_options" in item for item in issues)
        assert "Traceback" not in text and str(HUGE) not in text and secret not in text

    repo.configure(normal)
    is_error, text = _tool_text(fleet, "memory_status", {})
    assert not is_error, text
    status = json.loads(text)
    assert not any(str(item).startswith("recall_adapter_error:") for item in status["issues"])


def test_memory_status_hides_other_adapter_load_codes(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Calibration", "Fixture", memory_id="fixture", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    normal = repo.read_config()
    repo.configure({**normal, **_config({"factory": "tests.recall_adapter_stub"})})
    fleet = Gateway(repo.root, app="codex", clearance="public", fleet_compat=True)
    is_error, text = _tool_text(fleet, "memory_status", {})
    assert not is_error, text
    status = json.loads(text)
    assert "recall_adapter_error:bad_config" in status["issues"]
    assert "bad_factory" not in text and "recall adapter:" not in text


def test_public_entries_hide_adapter_load_codes(tmp_path: Path) -> None:
    """Load-time adapter codes stay off CLI, MCP and Fleet recall envelopes."""

    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Calibration", "Fixture", memory_id="fixture", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    normal = repo.read_config()
    fleet = Gateway(repo.root, app="codex", clearance="public", fleet_compat=True)
    native = Gateway(repo.root, app="codex", clearance="public", fleet_compat=False)
    runner = CliRunner()
    cases = (
        {"factory": "tests.recall_adapter_stub"},
        {"factory": STUB, "extra": 1},
        {"factory": "no_such_module_xyz:factory"},
    )
    leaked = ("bad_factory", "bad_entry", "not_importable", "recall adapter:")
    for bad in cases:
        repo.configure({**normal, **_config(bad)})
        for gateway in (fleet, native):
            is_error, text = _tool_text(
                gateway,
                "memory_search",
                {"query": "Calibration", "mode": "two_stage", "limit": 2},
            )
            assert is_error and text == "config_error"
            assert not any(token in text for token in leaked)
        is_error, text = _tool_text(fleet, "recall", {"query": "Calibration", "limit": 2})
        assert not is_error, text
        payload = json.loads(text)
        if bad.get("factory") == "no_such_module_xyz:factory":
            assert any(row.get("id") == "fixture" for row in payload["results"])
            assert payload.get("degraded", {}).get("memory") != "config_error"
            assert "adapter_0" in payload.get("degraded", {})
        else:
            assert payload.get("degraded", {}).get("memory") == "config_error"
        assert not any(token in text for token in leaked)
        for command in (
            ["search", "Calibration", "--mode", "two_stage", "--json", "--root", str(repo.root)],
            ["recall", "Calibration", "--json", "--root", str(repo.root)],
        ):
            cli = runner.invoke(app, command)
            assert cli.exit_code == 2
            assert "config_error" in cli.stderr
            assert "Traceback" not in cli.stderr and "Traceback" not in cli.stdout
            assert not any(token in cli.stderr for token in leaked)
