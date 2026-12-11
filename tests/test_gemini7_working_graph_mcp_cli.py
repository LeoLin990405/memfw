"""Unit tests (TDD) for D4/D5: Runtime switches, MCP working tools, and CLI.

Synthetic vault, synthetic temp HOME, synthetic app names and session_refs only.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.core.repository import Repository
from memfw.mcp.fleet_schema import compat_tools
from memfw.mcp.schema import RESOURCES, TOOLS
from memfw.mcp.server import Gateway
from memfw.working.store import working_store_path

runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"})


def _init_vault(tmp_path: Path, runtime_cfg: dict[str, Any] | None = None) -> Repository:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    if runtime_cfg is not None:
        cfg = repo.read_config()
        cfg["runtime"] = runtime_cfg
        repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return repo


def _rpc(gateway: Gateway, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    replies: list[dict[str, Any]] = []
    gateway.respond = replies.append  # type: ignore[method-assign]
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        msg["params"] = params
    gateway.handle(msg)
    assert len(replies) == 1
    return replies[0]


def _call_tool(gateway: Gateway, name: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
    reply = _rpc(gateway, "tools/call", {"name": name, "arguments": arguments})
    assert "result" in reply, reply
    res = reply["result"]
    text = res["content"][0]["text"]
    is_error = bool(res.get("isError"))
    if is_error:
        return True, text
    return False, json.loads(text)


def _vault_snapshot(vault: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    for p in sorted(vault.rglob("*")):
        if p.is_file():
            rel = p.relative_to(vault).as_posix()
            snap[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


# --- D4: Switches, tools/list, resources/list --------------------------------


def test_default_closed_state_tools_and_unknown_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)
    repo = _init_vault(tmp_path)

    gw = Gateway(repo.root, app="appx")
    listed = _rpc(gw, "tools/list")["result"]["tools"]
    assert json.dumps(listed, sort_keys=True) == json.dumps(TOOLS, sort_keys=True)
    res_list = _rpc(gw, "resources/list")["result"]["resources"]
    assert json.dumps(res_list, sort_keys=True) == json.dumps(RESOURCES, sort_keys=True)

    # Fleet compat closed state byte-identical.
    gw_compat = Gateway(repo.root, app="appx", fleet_compat=True)
    compat_listed = _rpc(gw_compat, "tools/list")["result"]["tools"]
    assert json.dumps(compat_listed, sort_keys=True) == json.dumps(
        compat_tools(TOOLS), sort_keys=True
    )

    # Calling working_update / working_read when disabled -> -32601 unknown tool.
    for tool_name in ("working_update", "working_read"):
        reply = _rpc(
            gw,
            "tools/call",
            {
                "name": tool_name,
                "arguments": {
                    "session_ref": "s1",
                    "ops": [{"op": "add", "id": "g1", "type": "goal", "text": "x"}],
                },
            },
        )
        assert reply["error"]["code"] == -32601
        assert reply["error"]["message"] == f"unknown tool: {tool_name}"
    assert not (home / ".local" / "share" / "memfw" / "working").exists()


def test_env_switch_precedence_and_invalid_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path, {"working": {"enabled": False}})

    # Env overrides vault.yaml=false.
    monkeypatch.setenv("MEMFW_WORKING_GRAPH", "1")
    gw = Gateway(repo.root, app="appx")
    names = [t["name"] for t in _rpc(gw, "tools/list")["result"]["tools"]]
    assert names[-2:] == ["working_update", "working_read"]

    # Invalid env refuses startup.
    monkeypatch.setenv("MEMFW_WORKING_GRAPH", "maybe")
    with pytest.raises(ValueError, match="MEMFW_WORKING_GRAPH"):
        Gateway(repo.root, app="appx")

    # Non-boolean vault.yaml value treated as closed.
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)
    repo2 = _init_vault(tmp_path / "v2", {"working": {"enabled": "yes"}})
    gw2 = Gateway(repo2.root, app="appx")
    names2 = [t["name"] for t in _rpc(gw2, "tools/list")["result"]["tools"]]
    assert "working_update" not in names2 and "working_read" not in names2


def test_enabled_tools_list_schema_normal_and_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)
    repo = _init_vault(tmp_path, {"working": {"enabled": True}})

    gw = Gateway(repo.root, app="appx")
    listed = _rpc(gw, "tools/list")["result"]["tools"]
    assert [t["name"] for t in listed[:-2]] == [t["name"] for t in TOOLS]
    for got, base in zip(listed[:-2], TOOLS, strict=True):
        if base["name"] == "conversations_handoff":
            got_props = got["inputSchema"]["properties"]
            base_props = base["inputSchema"]["properties"]
            assert set(got_props) == set(base_props) | {"session_ref", "include_working"}
        else:
            assert json.dumps(got, sort_keys=True) == json.dumps(base, sort_keys=True)
    upd, rd = listed[-2], listed[-1]
    assert upd["name"] == "working_update"
    assert rd["name"] == "working_read"
    assert upd["inputSchema"]["required"] == ["session_ref", "ops"]
    assert upd["inputSchema"]["properties"]["ops"]["maxItems"] == 50
    assert rd["inputSchema"]["required"] == ["session_ref"]
    assert rd["inputSchema"]["properties"]["include_removed"]["default"] is False
    for tool in (upd, rd):
        desc = tool["description"].lower()
        assert "local" in desc
        assert "outside the vault" in desc or "vault" in desc
        assert "expir" in desc
        assert "authoritative" in desc
        assert "remove" in desc

    # Resources unchanged when enabled.
    res_list = _rpc(gw, "resources/list")["result"]["resources"]
    assert json.dumps(res_list, sort_keys=True) == json.dumps(RESOURCES, sort_keys=True)

    # Fleet compat also appends the two tools and exposes handoff params per Ruling 1.
    gw_compat = Gateway(repo.root, app="appx", fleet_compat=True)
    compat_listed = _rpc(gw_compat, "tools/list")["result"]["tools"]
    assert [t["name"] for t in compat_listed[-2:]] == ["working_update", "working_read"]
    base_compat = compat_tools(TOOLS)
    assert [t["name"] for t in compat_listed[:-2]] == [t["name"] for t in base_compat]
    for got, base in zip(compat_listed[:-2], base_compat, strict=True):
        if base["name"] in ("conversations_handoff", "conversation_handoff"):
            got_props = got["inputSchema"]["properties"]
            base_props = base["inputSchema"]["properties"]
            assert set(got_props) == set(base_props) | {"session_ref", "include_working"}
        else:
            assert json.dumps(got, sort_keys=True) == json.dumps(base, sort_keys=True)


# --- D4: App isolation, error shapes, vault invariance -----------------------


@pytest.mark.parametrize("bad_app_arg", ["appx", None, "", "   ", 123, "operator"])
def test_mcp_rejects_app_argument_normal_and_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_app_arg: Any
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path, {"working": {"enabled": True}})

    for compat in (False, True):
        gw = Gateway(repo.root, app="appx", fleet_compat=compat)
        is_err, text = _call_tool(gw, "working_read", {"session_ref": "s1", "app": bad_app_arg})
        assert is_err is True
        assert "app_not_accepted" in text
        is_err2, text2 = _call_tool(
            gw,
            "working_update",
            {
                "session_ref": "s1",
                "app": bad_app_arg,
                "ops": [{"op": "add", "id": "g1", "type": "goal", "text": "x"}],
            },
        )
        assert is_err2 is True
        assert "app_not_accepted" in text2
    assert not (home / ".local" / "share" / "memfw" / "working").exists()


def test_mcp_app_required_and_cross_app_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_APP", raising=False)
    repo = _init_vault(tmp_path, {"working": {"enabled": True}})

    gw_no_app = Gateway(repo.root)
    is_err, text = _call_tool(gw_no_app, "working_read", {"session_ref": "s1"})
    assert is_err is True and "app_required" in text
    assert not (home / ".local" / "share" / "memfw" / "working").exists()

    gw_x = Gateway(repo.root, app="AppX")
    gw_y = Gateway(repo.root, app="appy")
    is_err, payload = _call_tool(
        gw_x,
        "working_update",
        {"session_ref": "wg-1", "ops": [{"op": "add", "id": "g1", "type": "goal", "text": "x"}]},
    )
    assert is_err is False and payload["visible_nodes"] == 1
    is_err_y, payload_y = _call_tool(gw_y, "working_read", {"session_ref": "wg-1"})
    assert is_err_y is False and payload_y["nodes"] == []


def test_mcp_error_shapes_and_vault_never_modified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path, {"working": {"enabled": True}})
    repo.add("seed memory", "synthetic searchable content about cobalt")

    gw = Gateway(repo.root, app="appx")
    # Capture baseline recall & search (and vault snapshot after index build) before working ops.
    search_before = _call_tool(gw, "memory_search", {"query": "cobalt", "mode": "fts"})[1]
    snap_before = _vault_snapshot(repo.root)

    # Op-level error is NOT isError=True.
    is_err, res = _call_tool(
        gw,
        "working_update",
        {
            "session_ref": "s1",
            "ops": [
                {"op": "add", "id": "g1", "type": "goal", "text": "cobalt working note"},
                {"op": "add", "id": "b1", "type": "INVALID", "text": "bad"},
                {"op": "add", "id": "f1", "type": "finding", "text": "ok"},
            ],
        },
    )
    assert is_err is False
    assert res["results"][1] == {"index": 1, "ok": False, "error": "invalid_type"}

    # Request-level error IS isError=True.
    is_err_req, txt = _call_tool(
        gw,
        "working_update",
        {"session_ref": "", "ops": [{"op": "add", "id": "g2", "type": "goal", "text": "x"}]},
    )
    assert is_err_req is True and "session_ref" in txt

    # Vault unchanged & search unaffected.
    assert _vault_snapshot(repo.root) == snap_before
    search_after = _call_tool(gw, "memory_search", {"query": "cobalt", "mode": "fts"})[1]
    assert json.dumps(search_after, sort_keys=True) == json.dumps(search_before, sort_keys=True)

    # Symlink store error leaks no path, sqlite, or traceback.
    db_path = working_store_path(repo.root, home=home)
    db_path.unlink()
    target = tmp_path / "target.db"
    target.write_bytes(b"secret")
    os.symlink(target, db_path)
    is_err_sym, sym_txt = _call_tool(gw, "working_read", {"session_ref": "s1"})
    assert is_err_sym is True
    assert "store_unavailable" in sym_txt
    assert str(home) not in sym_txt
    assert "sqlite" not in sym_txt.lower()
    assert "traceback" not in sym_txt.lower()


# --- D5: CLI memfw working update|read ---------------------------------------


def test_cli_closed_and_open_parity_and_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)
    monkeypatch.setenv("MEMFW_APP", "appx")

    # Closed state -> exit 2, "working graph is disabled", no store created.
    closed_repo = _init_vault(tmp_path / "closed")
    res_closed = runner.invoke(
        cli_app,
        ["working", "read", "--root", str(closed_repo.root), "--session-ref", "s1"],
    )
    assert res_closed.exit_code == 2
    assert "working graph is disabled" in res_closed.output
    assert not (home / ".local" / "share" / "memfw" / "working").exists()

    # Open state -> CLI matches MCP JSON.
    open_repo = _init_vault(tmp_path / "open", {"working": {"enabled": True}})
    ops = [
        {"op": "add", "id": "g1", "type": "goal", "text": "Synthetic CLI goal"},
        {"op": "add", "id": "bad", "type": "BAD_TYPE", "text": "bad"},
        {"op": "add", "id": "f1", "type": "finding", "text": "Found it", "parents": ["g1"]},
    ]
    ops_file = tmp_path / "ops.json"
    ops_file.write_text(json.dumps(ops), encoding="utf-8")

    # Run via CLI on session s-cli (file input) and via MCP on session s-mcp.
    cli_upd = runner.invoke(
        cli_app,
        [
            "working",
            "update",
            "--root",
            str(open_repo.root),
            "--session-ref",
            "s-cli",
            "--ops",
            str(ops_file),
        ],
    )
    assert cli_upd.exit_code == 0, cli_upd.output
    cli_upd_json = json.loads(cli_upd.stdout)

    gw = Gateway(open_repo.root, app="appx")
    is_err, mcp_upd_json = _call_tool(gw, "working_update", {"session_ref": "s-mcp", "ops": ops})
    assert is_err is False
    assert cli_upd_json == mcp_upd_json

    # Read via CLI and MCP -> nodes identical except timestamps.
    cli_rd = runner.invoke(
        cli_app,
        ["working", "read", "--root", str(open_repo.root), "--session-ref", "s-cli"],
    )
    assert cli_rd.exit_code == 0, cli_rd.output
    cli_rd_json = json.loads(cli_rd.stdout)
    _, mcp_rd_json = _call_tool(gw, "working_read", {"session_ref": "s-mcp"})

    def _strip_ts(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {k: v for k, v in n.items() if k not in ("created_at", "updated_at")} for n in nodes
        ]

    assert _strip_ts(cli_rd_json["nodes"]) == _strip_ts(mcp_rd_json["nodes"])

    # Stdin --ops - works.
    cli_stdin = runner.invoke(
        cli_app,
        [
            "working",
            "update",
            "--root",
            str(open_repo.root),
            "--session-ref",
            "s-cli",
            "--ops",
            "-",
        ],
        input=json.dumps([{"op": "remove", "id": "f1"}]),
    )
    assert cli_stdin.exit_code == 0, cli_stdin.output
    cli_rd_inc = runner.invoke(
        cli_app,
        [
            "working",
            "read",
            "--root",
            str(open_repo.root),
            "--session-ref",
            "s-cli",
            "--include-removed",
        ],
    )
    assert cli_rd_inc.exit_code == 0
    assert json.loads(cli_rd_inc.stdout)["removed_nodes"] == 1

    # Invalid session_ref -> exit 2.
    bad_cli = runner.invoke(
        cli_app,
        ["working", "read", "--root", str(open_repo.root), "--session-ref", "bad ref"],
    )
    assert bad_cli.exit_code == 2

    # Store failure (symlink) -> exit 1, no path in error.
    db_path = working_store_path(open_repo.root, home=home)
    db_path.unlink()
    os.symlink(tmp_path / "nowhere.db", db_path)
    store_err = runner.invoke(
        cli_app,
        ["working", "read", "--root", str(open_repo.root), "--session-ref", "s-cli"],
    )
    assert store_err.exit_code == 1
    assert "store_unavailable" in store_err.output
    assert str(home) not in store_err.output


def test_cli_update_rejects_non_utf8_ops_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MEDIUM #6: non-UTF-8 --ops file exits cleanly with code 2, no traceback/path leak."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)
    repo = _init_vault(tmp_path, runtime_cfg={"working": {"enabled": True}})

    bad_file = tmp_path / "binary_ops.json"
    bad_file.write_bytes(b"\xff\xfe\x00\x01")
    res = runner.invoke(
        cli_app,
        [
            "working",
            "update",
            "--root",
            str(repo.root),
            "--session-ref",
            "s-bin",
            "--ops",
            str(bad_file),
        ],
    )
    assert res.exit_code == 2
    assert res.exception is None or isinstance(res.exception, SystemExit)
    assert "unable to read ops input" in res.output
    assert str(bad_file) not in res.output
