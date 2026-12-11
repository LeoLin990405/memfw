"""Fleet identity precedence and working-slot degradation (WG r6 F6/F8)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from tests.conversation_fixtures import turn, write_store


def _rpc(gateway: Gateway, method: str, params: dict[str, Any]) -> dict[str, Any]:
    replies: list[dict[str, Any]] = []
    gateway.respond = replies.append  # type: ignore[method-assign]
    gateway.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    return replies[0]["result"]


def _call(gateway: Gateway, name: str, **arguments: Any) -> tuple[bool, Any]:
    result = _rpc(gateway, "tools/call", {"name": name, "arguments": arguments})
    text = result["content"][0]["text"]
    is_error = bool(result.get("isError"))
    return is_error, text if is_error else json.loads(text)


def _fleet(root: Path, client_name: str | None) -> Gateway:
    gateway = Gateway(root, app="", fleet_compat=True)
    if client_name is not None:
        _rpc(gateway, "initialize", {"clientInfo": {"name": client_name, "version": "1"}})
    return gateway


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repository:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    database = tmp_path / "conversations.sqlite3"
    write_store(database, [turn("appx", "s1", 0, "user", "Synthetic goal", "2026-12-03T10:00:00Z")])
    repo = Repository(tmp_path / "vault")
    repo.init()
    config = repo.read_config()
    config["runtime"] = {"context": {"extended": True}, "working": {"enabled": True}}
    config["conversation_store"] = {"path": str(database)}
    config["conversation_share"] = {"enabled": True}
    repo.config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    repo.add(
        "Public anchor",
        "Synthetic public anchor",
        memory_id="public-anchor",
        layer=Layer.ANCHOR,
        privacy="public",
    )
    repo.add(
        "Private anchor",
        "Synthetic private anchor",
        memory_id="private-anchor",
        layer=Layer.ANCHOR,
        privacy="local-private",
    )
    return repo


@pytest.mark.parametrize("tool", ["conversation_handoff", "conversations_handoff"])
def test_f6_reserved_shared_rejection_precedes_working_identity(
    vault: Repository, tool: str
) -> None:
    args = {"session_id": "s1", "app": "appx"}
    reserved = _fleet(vault.root, "operator")
    shared_denial = _call(reserved, tool, **args)
    assert shared_denial == (True, "'operator' is reserved; cannot access shared conversations")
    assert _call(reserved, tool, **args, session_ref="s1", include_working=True) == shared_denial

    ordinary = _fleet(vault.root, "appx")
    is_error, packet = _call(ordinary, tool, **args, session_ref="s1", include_working=True)
    assert not is_error, packet
    assert packet["working_omitted"] == "app_unpinned"
    assert "working_graph" not in packet


@pytest.mark.parametrize("client_name", [None, "appx", "operator"])
def test_f8_only_working_slot_degrades_without_graph_io(
    vault: Repository, monkeypatch: pytest.MonkeyPatch, client_name: str | None
) -> None:
    gateway = _fleet(vault.root, client_name)
    # A rejected identity can consume exactly the existing anonymous context scope.
    baseline = _fleet(vault.root, None) if client_name == "operator" else gateway
    is_error, plain = _call(baseline, "memory_context", v=2, slots=["core", "handoff"])
    assert not is_error, plain
    assert [entry["id"] for entry in plain["slots"][0]["entries"]] == ["public-anchor"]
    if client_name == "operator":
        assert plain["slots"][1]["entries"] == []
        denied, reason = _call(gateway, "memory_context", v=2, slots=["core", "handoff"])
        assert denied and "'operator' is reserved" in reason

    graph_accesses = []

    def unexpected_graph_access(*args: Any, **kwargs: Any) -> None:
        graph_accesses.append((args, kwargs))
        pytest.fail("an unpinned caller attempted to open working storage")

    monkeypatch.setattr(gateway.runtime, "working_store", unexpected_graph_access)
    inflight = gateway.runtime.context_inflight
    for _ in range(inflight.limit):
        assert inflight.acquire("working")
    try:
        is_error, combined = _call(
            gateway, "memory_context", v=2, slots=["core", "working", "handoff"], session_ref="s1"
        )
    finally:
        for _ in range(inflight.limit):
            inflight.release("working")
    if client_name == "operator":
        # Reserved name: the working slot fails the whole call, same code as closing.
        assert (is_error, combined) == (True, "app_unpinned")
    else:
        assert not is_error, combined
        core, working, handoff = combined["slots"]
        assert [core, handoff] == plain["slots"]
        assert working == {
            "name": "working",
            "entries": [],
            "used_tokens_est": 0,
            "overflow": 0,
            "truncated_ids": [],
            "skipped": 0,
            "degraded": "app_unpinned",
        }
    assert _call(gateway, "working_read", session_ref="s1") == (True, "app_unpinned")
    assert _call(gateway, "working_update", session_ref="s1", ops=[]) == (True, "app_unpinned")
    fixed = datetime(2026, 12, 7, 3, 0, tzinfo=UTC)
    monkeypatch.setattr(gateway.runtime, "usage_clock", lambda: fixed)
    closing_error, closing_body = _call(
        gateway, "memory_context", v=2, phase="closing", session_ref="s1"
    )
    if client_name == "operator":
        assert (closing_error, closing_body) == (True, "app_unpinned")
    else:
        # Ordinary and anonymous closing stay a free pack, byte-for-byte the
        # same request with the working graph switched off.
        assert not closing_error, closing_body
        assert closing_body["writeback"]["generator"] == "free"
        monkeypatch.setattr(gateway.runtime, "working_enabled", lambda: False)
        off_error, off_body = _call(
            gateway, "memory_context", v=2, phase="closing", session_ref="s1"
        )
        assert not off_error, off_body
        assert closing_body == off_body
        rendered = json.dumps(closing_body)
        assert "private-anchor" not in rendered
        assert "Synthetic private anchor" not in rendered
    assert graph_accesses == []
