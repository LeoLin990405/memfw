"""Tests for opt-in MCP toolset profiles (``--profile lean`` / ``--toolsets``)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.mcp.profiles import (
    LEAN_FLEET_TOOLS,
    LEAN_NATIVE_TOOLS,
    TOOLSET_GROUPS,
    resolve_toolset_selection,
)
from memfw.mcp.schema import TOOLS
from memfw.mcp.server import Gateway, main


def _init_vault(tmp_path: Path) -> Path:
    repo = Repository(tmp_path / "vault")
    repo.init()
    return repo.root


def _capture_handle(gateway: Gateway, message: dict[str, Any]) -> list[dict[str, Any]]:
    replies: list[dict[str, Any]] = []
    gateway.respond = replies.append  # type: ignore[method-assign]
    gateway.handle(message)
    return replies


def test_default_unfiltered_is_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_PROFILE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_TOOLSETS", raising=False)
    vault = _init_vault(tmp_path)

    gw = Gateway(vault)
    assert gw.tools() == TOOLS
    assert json.dumps(gw.tools(), sort_keys=True) == json.dumps(TOOLS, sort_keys=True)

    gw_full = Gateway(vault, tool_profile="full")
    assert gw_full.tools() == TOOLS


def test_lean_native_profile_slims_schema_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_PROFILE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_TOOLSETS", raising=False)
    vault = _init_vault(tmp_path)

    full_gw = Gateway(vault)
    lean_gw = Gateway(vault, tool_profile="lean")

    full_bytes = len(json.dumps(full_gw.tools(), ensure_ascii=False))
    lean_tools = lean_gw.tools()
    lean_bytes = len(json.dumps(lean_tools, ensure_ascii=False))

    listed_names = [t["name"] for t in lean_tools]
    assert set(listed_names) == set(LEAN_NATIVE_TOOLS)
    assert len(listed_names) == 6
    assert lean_bytes < full_bytes * 0.55

    # Enabled tool succeeds
    ok_replies = _capture_handle(
        lean_gw,
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "memory_status"}},
    )
    assert len(ok_replies) == 1
    assert "result" in ok_replies[0]
    assert ok_replies[0]["result"]["isError"] is False

    # Disabled tool fails closed with tool_not_enabled
    blocked = _capture_handle(
        lean_gw,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "dream_run", "arguments": {"dry_run": True}},
        },
    )
    assert len(blocked) == 1
    assert blocked[0]["error"]["code"] == -32601
    assert blocked[0]["error"]["message"] == "tool_not_enabled: dream_run"
    assert "dream_run" not in lean_gw.handlers()


def test_lean_fleet_compat_profile_exposes_six_core_fleet_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_PROFILE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_TOOLSETS", raising=False)
    vault = _init_vault(tmp_path)

    full_fleet = Gateway(vault, fleet_compat=True)
    lean_fleet = Gateway(vault, fleet_compat=True, tool_profile="lean")

    full_bytes = len(json.dumps(full_fleet.tools(), ensure_ascii=False))
    lean_tools = lean_fleet.tools()
    lean_bytes = len(json.dumps(lean_tools, ensure_ascii=False))

    assert {t["name"] for t in lean_tools} == set(LEAN_FLEET_TOOLS)
    assert len(lean_tools) == 6
    assert lean_bytes < full_bytes * 0.45

    blocked = _capture_handle(
        lean_fleet,
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "okf_status"}},
    )
    assert blocked[0]["error"]["code"] == -32601
    assert blocked[0]["error"]["message"] == "tool_not_enabled: okf_status"


def test_explicit_toolsets_and_composition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEMFW_MCP_PROFILE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_TOOLSETS", raising=False)
    vault = _init_vault(tmp_path)

    gw = Gateway(vault, toolsets="history,dream")
    expected = set(TOOLSET_GROUPS["history"]) | set(TOOLSET_GROUPS["dream"])
    assert {t["name"] for t in gw.tools()} == expected
    assert "memory_search" not in gw.handlers()
    assert "dream_list" in gw.handlers()

    composed = Gateway(vault, tool_profile="lean", toolsets=["dream"])
    assert {t["name"] for t in composed.tools()} == (
        set(LEAN_NATIVE_TOOLS) | set(TOOLSET_GROUPS["dream"])
    )


def test_env_vars_and_explicit_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault = _init_vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_PROFILE", "lean")
    monkeypatch.delenv("MEMFW_MCP_TOOLSETS", raising=False)

    env_gw = Gateway(vault)
    assert {t["name"] for t in env_gw.tools()} == set(LEAN_NATIVE_TOOLS)

    override_gw = Gateway(vault, tool_profile="full")
    assert override_gw.tools() == TOOLS


@pytest.mark.parametrize(
    ("kwargs", "err_substring"),
    [
        ({"profile": "turbo"}, "unknown MCP profile"),
        ({"profile": ""}, "unknown MCP profile"),
        ({"toolsets": "core,bogus"}, "unknown MCP toolset"),
        ({"toolsets": ""}, "toolsets must name at least one group"),
        ({"toolsets": "core,"}, "empty entry"),
    ],
)
def test_invalid_profile_or_toolsets_fail_closed(
    kwargs: dict[str, Any], err_substring: str
) -> None:
    with pytest.raises(ValueError, match=err_substring):
        resolve_toolset_selection(**kwargs, env={})


def test_cli_rejects_unknown_toolset_with_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = _init_vault(tmp_path)
    monkeypatch.delenv("MEMFW_MCP_PROFILE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_TOOLSETS", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        main(["--root", str(vault), "--toolsets", "core,nope"])
    assert excinfo.value.code == 2


def test_stdio_subprocess_lean_profile(tmp_path: Path) -> None:
    vault = _init_vault(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    src_dir = Path(__file__).resolve().parents[1] / "src"
    env = {
        "HOME": str(home),
        "PATH": os.environ.get("PATH", os.defpath),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_DATA_HOME": str(home / "data"),
        "XDG_STATE_HOME": str(home / "state"),
        "PYTHONPATH": str(src_dir),
    }
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "history_list", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "memory_status", "arguments": {}},
        },
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "memfw.mcp.server", "--root", str(vault), "--profile", "lean"],
        input="".join(json.dumps(r) + "\n" for r in requests),
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    responses = {row["id"]: row for row in (json.loads(line) for line in proc.stdout.splitlines())}
    listed = {t["name"] for t in responses[2]["result"]["tools"]}
    assert listed == set(LEAN_NATIVE_TOOLS)
    assert responses[3]["error"]["code"] == -32601
    assert responses[3]["error"]["message"] == "tool_not_enabled: history_list"
    assert responses[4]["result"]["isError"] is False
