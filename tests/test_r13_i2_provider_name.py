"""0.8.1 step 13 I2: an unreadable provider name is a load error, not a traceback."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway

SECRET = "fixture adapter metadata unavailable"


def _install(directory: Path, monkeypatch: pytest.MonkeyPatch, body: str, name: str) -> str:
    (directory / f"{name}.py").write_text(body, encoding="utf-8")
    monkeypatch.syspath_prepend(str(directory))
    sys.modules.pop(name, None)
    return name


def _tool_text(gateway: Gateway, name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
    responses: list[dict[str, Any]] = []
    gateway.respond = responses.append  # type: ignore[method-assign]
    gateway.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })
    outer = responses.pop()
    assert "error" not in outer, outer
    result = outer["result"]
    return bool(result.get("isError")), str(result["content"][0]["text"])


def test_unreadable_provider_name_is_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = _install(
        tmp_path, monkeypatch,
        "class Provider:\n"
        "    @property\n"
        "    def name(self):\n"
        f"        raise RuntimeError({SECRET!r})\n"
        "    def available(self):\n"
        "        raise AssertionError('available should not be called')\n"
        "    def search(self, *args, **kwargs):\n"
        "        raise AssertionError('search should not be called')\n"
        "def factory(options):\n"
        "    return Provider()\n",
        "r13_i2_name",
    )
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add(
        "Calibration", "nightly calibration fixture notes for the public vault",
        memory_id="fixture", privacy="public",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    normal = repo.read_config()
    repo.configure({
        **normal,
        "runtime": {"recall": {"adapter_mode": "on", "adapters": [{"factory": f"{name}:factory"}]}},
    })
    fleet = Gateway(repo.root, app="codex", clearance="public", fleet_compat=True)
    native = Gateway(repo.root, app="codex", clearance="public", fleet_compat=False)
    query = {"query": "nightly calibration fixture notes", "mode": "two_stage", "limit": 2}
    for gateway in (native, fleet):
        is_error, text = _tool_text(gateway, "memory_search", query)
        assert is_error and text == "config_error"
        assert SECRET not in text and "Traceback" not in text
    is_error, text = _tool_text(
        fleet, "recall", {"query": "nightly calibration fixture notes", "limit": 2},
    )
    assert not is_error, text
    assert json.loads(text).get("degraded", {}).get("memory") == "config_error"
    assert SECRET not in text
    is_error, text = _tool_text(fleet, "memory_status", {})
    assert not is_error, text
    status = json.loads(text)
    assert "recall_adapter_error:bad_config" in status["issues"]
    assert SECRET not in text
    runner = CliRunner()
    for command in (
        ["search", "nightly calibration fixture notes", "--mode", "two_stage", "--json",
         "--root", str(repo.root)],
        ["recall", "nightly calibration fixture notes", "--json", "--root", str(repo.root)],
    ):
        cli = runner.invoke(app, command)
        assert cli.exit_code == 2, (command[0], cli.exit_code, cli.stderr)
        assert "config_error" in cli.stderr
        assert "Traceback" not in cli.stderr + cli.stdout
        assert SECRET not in cli.stderr + cli.stdout

    repo.configure({
        **normal,
        "runtime": {"recall": {"adapter_mode": "on", "adapters": [
            {"factory": "tests.recall_adapter_stub:factory"},
        ]}},
    })
    is_error, text = _tool_text(fleet, "memory_search", query)
    assert not is_error, text
    assert any(row.get("id") == "fixture" for row in json.loads(text)["results"])


def test_provider_name_keyboard_interrupt_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = _install(
        tmp_path, monkeypatch,
        "class Provider:\n"
        "    @property\n"
        "    def name(self):\n"
        "        raise KeyboardInterrupt\n"
        "    def available(self):\n"
        "        return None\n"
        "    def search(self, *args, **kwargs):\n"
        "        return []\n"
        "def factory(options):\n"
        "    return Provider()\n",
        "r13_i2_interrupt",
    )
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.configure({
        **repo.read_config(),
        "runtime": {"recall": {"adapter_mode": "on", "adapters": [{"factory": f"{name}:factory"}]}},
    })
    gateway = Gateway(repo.root, app="codex", clearance="public", fleet_compat=True)
    with pytest.raises(KeyboardInterrupt):
        _tool_text(
            gateway, "memory_search",
            {"query": "Calibration", "mode": "two_stage", "limit": 2},
        )
