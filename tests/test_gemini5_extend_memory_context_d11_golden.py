"""TDD unit tests for extend-memory-context D11 (MCP tools/list, fleet-compat, closed-state)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import memfw.runtime.runtime as runtime_mod
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.mcp.schema import RESOURCES, TOOLS
from memfw.mcp.server import Gateway
from memfw.ports.usage import SESSION_REF_RULE

FIXED_NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        if tz is None:
            return FIXED_NOW.replace(tzinfo=None)
        return FIXED_NOW.astimezone(tz)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(runtime_mod, "datetime", _FixedDatetime)


def _rpc(gateway: Gateway, method: str, params: Any = None) -> dict[str, Any]:
    sent: list[dict[str, Any]] = []
    gateway.respond = sent.append  # type: ignore[method-assign]
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        msg["params"] = params
    gateway.handle(msg)
    assert len(sent) == 1
    return sent[0]


def _make_vault(tmp_path: Path, runtime_cfg: dict[str, Any] | None = None) -> Path:
    vault = tmp_path / "vault"
    repo = Repository(vault, clock=lambda: FIXED_NOW)
    repo.init()
    repo.add(
        "Synthetic Anchor", "Always verify synthetic rules.", memory_id="a-001", layer=Layer.ANCHOR
    )
    repo.add(
        "Synthetic Procedure", "1. Inspect 2. Verify", memory_id="p-001", memory_type="procedural"
    )
    repo.add(
        "Synthetic Topic Mem",
        "Body about synthetic port.",
        memory_id="m-001",
        about=["concept:synthetic-port"],
    )
    concept_path = vault / "concepts" / "Concept" / "synthetic-port.md"
    concept_path.parent.mkdir(parents=True, exist_ok=True)
    concept_path.write_text(
        "---\noid: concept:synthetic-port\nclass: Concept\n"
        "pref_label: Synthetic Port\nstatus: active\n---\n\nDef.\n",
        encoding="utf-8",
    )
    if runtime_cfg is not None:
        cfg = repo.read_config()
        cfg["runtime"] = runtime_cfg
        repo.configure(cfg)
    return vault


def test_d11_closed_state_ignores_new_params_and_matches_base_tools(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    gw = Gateway(vault, app="alpha")

    assert _rpc(gw, "tools/list")["result"]["tools"] == TOOLS
    assert _rpc(gw, "resources/list")["result"]["resources"] == RESOURCES

    plain = _rpc(
        gw, "tools/call", {"name": "memory_context", "arguments": {"v": 2, "slots": ["core"]}}
    )
    with_new = _rpc(
        gw,
        "tools/call",
        {
            "name": "memory_context",
            "arguments": {
                "v": 2,
                "slots": ["core"],
                "phase": "closing",
                "slot_budgets": {"core": 0},
                "query": "x",
                "session_ref": "bad ref",
            },
        },
    )
    assert json.dumps(with_new, ensure_ascii=False) == json.dumps(plain, ensure_ascii=False)


def test_d11_metering_only_preserves_v2_output_byte_for_byte(tmp_path: Path) -> None:
    v_off = _make_vault(tmp_path / "off")
    v_on = _make_vault(
        tmp_path / "on",
        runtime_cfg={"usage": {"enabled": True}, "context": {"metering": True}},
    )
    gw_off = Gateway(v_off, app="alpha")
    gw_on = Gateway(v_on, app="alpha")

    r_off = _rpc(
        gw_off,
        "tools/call",
        {"name": "memory_context", "arguments": {"v": 2, "slots": ["core", "topics"]}},
    )
    r_on = _rpc(
        gw_on,
        "tools/call",
        {"name": "memory_context", "arguments": {"v": 2, "slots": ["core", "topics"]}},
    )
    assert json.dumps(r_on, ensure_ascii=False) == json.dumps(r_off, ensure_ascii=False)


@pytest.mark.parametrize("bad_ext", ["true", 1, None, []])
def test_d11_non_bool_extended_ignores_phase_start(tmp_path: Path, bad_ext: Any) -> None:
    vault = _make_vault(tmp_path, runtime_cfg={"context": {"extended": bad_ext}})
    gw = Gateway(vault, app="alpha")
    resp = _rpc(
        gw,
        "tools/call",
        {"name": "memory_context", "arguments": {"v": 2, "phase": "start"}},
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert "phase" not in payload


def test_d11_recall_without_extended_not_in_enum_and_unknown_slot(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path, runtime_cfg={"context": {"recall": True}})
    gw = Gateway(vault, app="alpha")
    tools = _rpc(gw, "tools/list")["result"]["tools"]
    ctx_tool = next(t for t in tools if t["name"] == "memory_context")
    assert "recall" not in ctx_tool["inputSchema"]["properties"]["slots"]["items"]["enum"]
    resp = _rpc(
        gw,
        "tools/call",
        {"name": "memory_context", "arguments": {"v": 2, "slots": ["recall"]}},
    )
    assert resp["result"]["isError"] is True
    assert resp["result"]["content"][0]["text"] == "unknown slot (known: core, handoff, topics)"


def test_d11_tools_list_extended_and_recall_schema_exact(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path, runtime_cfg={"context": {"extended": True, "recall": True}})
    gw = Gateway(vault, app="alpha")
    tools = _rpc(gw, "tools/list")["result"]["tools"]
    ctx_tool = next(t for t in tools if t["name"] == "memory_context")
    props = ctx_tool["inputSchema"]["properties"]
    assert props["slot_budgets"] == {
        "type": "object",
        "additionalProperties": {"type": "integer", "minimum": 1, "maximum": 100000},
    }
    assert props["phase"] == {"type": "string", "enum": ["start", "query", "closing"]}
    assert props["query"] == {"type": "string", "maxLength": 512}
    assert props["session_ref"] == {"type": "string", "pattern": SESSION_REF_RULE.pattern}
    assert props["slots"]["items"]["enum"] == ["core", "handoff", "topics", "recall"]

    other_tools = [t for t in tools if t["name"] != "memory_context"]
    base_others = [t for t in TOOLS if t["name"] != "memory_context"]
    assert other_tools == base_others
    assert _rpc(gw, "resources/list")["result"]["resources"] == RESOURCES


def test_d11_tools_list_task_only_adds_enum_without_extended_properties(tmp_path: Path) -> None:
    vault = _make_vault(
        tmp_path,
        runtime_cfg={"context": {"task": {"view_file": str(tmp_path / "tasks.json")}}},
    )
    gw = Gateway(vault, app="alpha")
    tools = _rpc(gw, "tools/list")["result"]["tools"]
    ctx_tool = next(t for t in tools if t["name"] == "memory_context")
    props = ctx_tool["inputSchema"]["properties"]
    assert props["slots"]["items"]["enum"] == ["core", "handoff", "topics", "task"]
    for key in ("slot_budgets", "phase", "query", "session_ref"):
        assert key not in props
    assert _rpc(gw, "resources/list")["result"]["resources"] == RESOURCES


def test_d11_tools_list_slot_enum_order_all_enabled(tmp_path: Path) -> None:
    vault = _make_vault(
        tmp_path,
        runtime_cfg={
            "context": {
                "current": True,
                "extended": True,
                "recall": True,
                "task": {"view_file": str(tmp_path / "tasks.json")},
            }
        },
    )
    gw = Gateway(vault, app="alpha")
    tools = _rpc(gw, "tools/list")["result"]["tools"]
    ctx_tool = next(t for t in tools if t["name"] == "memory_context")
    assert ctx_tool["inputSchema"]["properties"]["slots"]["items"]["enum"] == [
        "core",
        "handoff",
        "topics",
        "current",
        "task",
        "recall",
    ]
    res_uris = [r["uri"] for r in _rpc(gw, "resources/list")["result"]["resources"]]
    assert res_uris == [
        "memfw://context/core",
        "memfw://context/handoff",
        "memfw://context/topics",
        "memfw://context/current",
    ]


def test_d11_fleet_compat_includes_memory_context_and_accepts_extended_params(
    tmp_path: Path,
) -> None:
    vault = _make_vault(tmp_path, runtime_cfg={"context": {"extended": True}})
    gw = Gateway(vault, app="alpha", fleet_compat=True)

    tools = _rpc(gw, "tools/list")["result"]["tools"]
    ctx_tool = next(t for t in tools if t["name"] == "memory_context")
    assert "phase" in ctx_tool["inputSchema"]["properties"]

    resp = _rpc(
        gw,
        "tools/call",
        {"name": "memory_context", "arguments": {"v": 2, "phase": "start"}},
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["phase"] == "start"
    assert [s["name"] for s in payload["slots"]] == ["core"]

    # Compat argument guard still blocks reserved operator app argument.
    blocked = _rpc(
        gw,
        "tools/call",
        {"name": "memory_context", "arguments": {"v": 2, "phase": "start", "app": "operator"}},
    )
    assert blocked["result"]["isError"] is True
