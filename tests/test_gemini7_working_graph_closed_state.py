"""Closed-state byte-identical self-check (D8, CONVENTIONS §6.2).

Verifies that when working graph is off (default), all MCP surfaces
(tools/list normal & fleet-compat, resources/list, memory_context v1/v2,
conversations_handoff with/without new args) stay unchanged and no working/
directory is created.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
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
from tests.conversation_fixtures import turn, write_store

FIXED_NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
runner = CliRunner(
    env={
        "NO_COLOR": "1",
        "FORCE_COLOR": None,
        "TERM": "dumb",
        "COLUMNS": "200",
        "_TYPER_FORCE_DISABLE_TERMINAL": "1",
    }
)
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _rpc(gw: Gateway, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    replies: list[dict[str, Any]] = []
    gw.respond = replies.append  # type: ignore[method-assign]
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        msg["params"] = params
    gw.handle(msg)
    return replies[0]


def test_closed_state_surface_and_no_working_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)

    conv_db = tmp_path / "conversations.sqlite3"
    write_store(
        conv_db,
        [
            turn(
                "appx",
                "s1",
                0,
                "user",
                "Goal: synthetic closed-state check.",
                "2026-12-02T10:00:00Z",
            ),
            turn("appx", "s1", 1, "assistant", "Decided on option alpha.", "2026-12-02T10:01:00Z"),
        ],
    )

    repo = Repository(tmp_path / "vault")
    repo.init()
    cfg = repo.read_config()
    cfg["conversation_store"] = {"path": str(conv_db)}
    cfg["conversation_share"] = {"enabled": True}
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    repo.add("anchor note", "synthetic anchor body", anchor="rule-1")

    gw = Gateway(repo.root, app="appx")
    gw_compat = Gateway(repo.root, app="appx", fleet_compat=True)

    # 1. tools/list (normal & compat) and resources/list
    assert _rpc(gw, "tools/list")["result"]["tools"] == TOOLS
    assert _rpc(gw_compat, "tools/list")["result"]["tools"] == compat_tools(TOOLS)
    assert _rpc(gw, "resources/list")["result"]["resources"] == RESOURCES

    # 2. memory_context v1 & v2 (core, handoff, topics, if_version)
    v1 = _rpc(gw, "tools/call", {"name": "memory_context", "arguments": {"v": 1}})
    assert v1["result"]["isError"] is False
    v2_core = _rpc(
        gw, "tools/call", {"name": "memory_context", "arguments": {"v": 2, "slots": ["core"]}}
    )
    assert v2_core["result"]["isError"] is False
    pack_v = json.loads(v2_core["result"]["content"][0]["text"])["pack_version"]
    v2_all = _rpc(
        gw,
        "tools/call",
        {"name": "memory_context", "arguments": {"v": 2, "slots": ["core", "handoff", "topics"]}},
    )
    assert v2_all["result"]["isError"] is False
    v2_hit = _rpc(
        gw,
        "tools/call",
        {
            "name": "memory_context",
            "arguments": {"v": 2, "slots": ["core"], "if_version": pack_v},
        },
    )
    assert json.loads(v2_hit["result"]["content"][0]["text"])["unchanged"] is True

    # 3. conversations_handoff: with and without session_ref/include_working byte-identical
    h_plain = _rpc(
        gw,
        "tools/call",
        {"name": "conversations_handoff", "arguments": {"session_id": "s1", "app": "appx"}},
    )["result"]["content"][0]["text"]
    h_extra = _rpc(
        gw,
        "tools/call",
        {
            "name": "conversations_handoff",
            "arguments": {
                "session_id": "s1",
                "app": "appx",
                "session_ref": "wg-1",
                "include_working": True,
            },
        },
    )["result"]["content"][0]["text"]
    assert h_extra == h_plain

    # 4. fleet-compat conversation_handoff also ignores new args in closed state
    hc_plain = _rpc(
        gw_compat,
        "tools/call",
        {"name": "conversation_handoff", "arguments": {"session_id": "s1", "app": "appx"}},
    )["result"]["content"][0]["text"]
    hc_extra = _rpc(
        gw_compat,
        "tools/call",
        {
            "name": "conversation_handoff",
            "arguments": {
                "session_id": "s1",
                "app": "appx",
                "session_ref": "wg-1",
                "include_working": True,
            },
        },
    )["result"]["content"][0]["text"]
    assert hc_extra == hc_plain

    # 5. CLI --help contains 'working'; working CLI exits 2 when closed; working/ dir never created
    help_res = runner.invoke(cli_app, ["--help"])
    assert help_res.exit_code == 0
    assert "working" in ANSI.sub("", help_res.stdout)
    upd_closed = runner.invoke(
        cli_app,
        ["working", "update", "-r", str(repo.root), "--as-app", "appx", "--session-ref", "s1"],
        input='{"ops":[]}',
    )
    assert upd_closed.exit_code == 2
    read_closed = runner.invoke(
        cli_app,
        ["working", "read", "-r", str(repo.root), "--as-app", "appx", "--session-ref", "s1"],
    )
    assert read_closed.exit_code == 2
    assert not (home / ".local" / "share" / "memfw" / "working").exists()


def test_closed_state_post_l3_combinations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Post-L3 closed-state matrix:
    (a) extended=True, working=False: working slot & closing generator completely invisible;
        slots=['working'] matches slots=['nope'] byte-for-byte in all phases.
    (b) extended=False, working=True: working MCP tools exist, but memory_context stays in
        closed v0.8.0 mode (slots=['working'] matches slots=['nope'], phase/session_ref ignored).
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)
    monkeypatch.delenv("MEMFW_CONTEXT_EXTENDED", raising=False)

    # Case (a): context.extended=True, working.enabled=False
    repo_a = Repository(tmp_path / "vault_a")
    repo_a.init()
    cfg_a = repo_a.read_config()
    cfg_a["runtime"] = {"context": {"extended": True}, "working": {"enabled": False}}
    repo_a.config_path.write_text(yaml.safe_dump(cfg_a, sort_keys=False), encoding="utf-8")
    repo_a.add("anchor note", "synthetic anchor body", anchor="rule-a")

    gw_a = Gateway(repo_a.root, app="appx")
    tool_names_a = [t["name"] for t in _rpc(gw_a, "tools/list")["result"]["tools"]]
    assert "working_update" not in tool_names_a
    assert "working_read" not in tool_names_a

    # slots=['working'] vs slots=['nope'] identical across omitted phase, start, query
    for extra in (
        {},
        {"phase": "start", "session_ref": "wg-1"},
        {"phase": "query", "query": "synthetic", "session_ref": "wg-1"},
    ):
        err_w = _rpc(
            gw_a,
            "tools/call",
            {"name": "memory_context", "arguments": {"v": 2, "slots": ["working"], **extra}},
        )["result"]
        err_n = _rpc(
            gw_a,
            "tools/call",
            {"name": "memory_context", "arguments": {"v": 2, "slots": ["nope"], **extra}},
        )["result"]
        assert err_w["isError"] is True
        assert err_w == err_n

    # slot_budgets={'working': 200} vs slot_budgets={'nope': 200} identical
    err_bw = _rpc(
        gw_a,
        "tools/call",
        {
            "name": "memory_context",
            "arguments": {"v": 2, "slots": ["core"], "slot_budgets": {"working": 200}},
        },
    )["result"]
    err_bn = _rpc(
        gw_a,
        "tools/call",
        {
            "name": "memory_context",
            "arguments": {"v": 2, "slots": ["core"], "slot_budgets": {"nope": 200}},
        },
    )["result"]
    assert err_bw["isError"] is True
    assert err_bw == err_bn

    # phase=closing uses 'free' generator (not 'working') when working.enabled=False
    closing_res = _rpc(
        gw_a,
        "tools/call",
        {
            "name": "memory_context",
            "arguments": {"v": 2, "phase": "closing", "session_ref": "wg-1"},
        },
    )["result"]
    assert closing_res["isError"] is False
    closing_payload = json.loads(closing_res["content"][0]["text"])
    assert closing_payload["writeback"]["generator"] == "free"
    assert not (home / ".local" / "share" / "memfw" / "working").exists()

    # Case (b): context.extended=False, working.enabled=True
    repo_b = Repository(tmp_path / "vault_b")
    repo_b.init()
    cfg_b = repo_b.read_config()
    cfg_b["runtime"] = {"context": {"extended": False}, "working": {"enabled": True}}
    repo_b.config_path.write_text(yaml.safe_dump(cfg_b, sort_keys=False), encoding="utf-8")
    repo_b.add("anchor note", "synthetic anchor body", anchor="rule-b")

    gw_b = Gateway(repo_b.root, app="appx")
    # memory_context stays in closed v0.8.0 mode: slots=['working'] == slots=['nope']
    err_b_w = _rpc(
        gw_b,
        "tools/call",
        {"name": "memory_context", "arguments": {"v": 2, "slots": ["working"]}},
    )["result"]
    err_b_n = _rpc(
        gw_b,
        "tools/call",
        {"name": "memory_context", "arguments": {"v": 2, "slots": ["nope"]}},
    )["result"]
    assert err_b_w["isError"] is True
    assert err_b_w == err_b_n

    # phase/session_ref/slot_budgets ignored in closed v0.8.0 mode
    plain_b = json.loads(
        _rpc(
            gw_b,
            "tools/call",
            {"name": "memory_context", "arguments": {"v": 2, "slots": ["core"]}},
        )["result"]["content"][0]["text"]
    )
    extra_b = json.loads(
        _rpc(
            gw_b,
            "tools/call",
            {
                "name": "memory_context",
                "arguments": {
                    "v": 2,
                    "slots": ["core"],
                    "phase": "closing",
                    "session_ref": "wg-1",
                    "slot_budgets": {"core": 100},
                },
            },
        )["result"]["content"][0]["text"]
    )
    assert list(extra_b.keys()) == list(plain_b.keys())
    assert isinstance(plain_b.pop("generated_at"), str)
    assert isinstance(extra_b.pop("generated_at"), str)
    assert extra_b == plain_b
    assert not (home / ".local" / "share" / "memfw" / "working").exists()
