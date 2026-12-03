"""Acceptance, parity, and adversarial security test suite for Replacement Plan S4 (``mcp-fleet-compat-v1``)."""  # noqa: E501

from __future__ import annotations

import gc
import hashlib
import io
import json
import os
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.agents.models import (
    MOCK_EPOCH,
    Proposal,
    canonical_payload_hash,
    mock_signature,
)
from memfw.core.models import Layer, Tier
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp import server
from memfw.mcp.server import TOOLS, Gateway
from memfw.notes.index import NotesIndex
from memfw.notes.mcp import NotesGateway
from memfw.okf import export_okf
from memfw.retrieval import health
from tests.conversation_fixtures import turn, write_store

ORIGINAL_MEMFW_TOOLS = frozenset(
    {
        "memory_search",
        "memory_get",
        "memory_remember",
        "memory_related",
        "memory_context",
        "memory_status",
        "history_list",
        "history_search",
        "history_read",
        "conversations_search",
        "conversations_list",
        "conversations_get",
        "conversations_handoff",
        "dream_run",
        "dream_list",
    }
)
FLEET_SHARED_TOOLS = frozenset(
    {
        "memory_search",
        "memory_get",
        "memory_remember",
        "memory_status",
    }
)
FLEET_ONLY_TOOLS = frozenset(
    {
        "memory_propose",
        "memory_explore",
        "notes_search",
        "notes_explore",
        "okf_propose",
        "okf_status",
        "conversation_list",
        "conversation_search",
        "conversation_get",
        "conversation_handoff",
        "candidates_stats",
        "recall",
    }
)
ALL_16_FLEET_TOOLS = sorted(FLEET_SHARED_TOOLS | FLEET_ONLY_TOOLS)

PRIVATE_MARKER = "zebracorn_vault_canary"
NOTE_PRIVATE_MARKER = "quokkalith_note_canary"
UNKNOWN_MARKER = "narwhaline_unknown_canary"
BODY_CANARY = "CANDIDATE_BODY_CANARY_NEVER_READ_9911"


class FailingEmbedder:
    """Deterministic embedder double that always fails without touching the network."""

    dimension = 8

    def embed(self, texts: list[str], *, role: str = "document") -> list[list[float]]:
        del texts, role
        raise RuntimeError("simulated embedder outage")


@pytest.fixture(autouse=True)
def _isolated_compat_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for var in (
        "MEMFW_MCP_FLEET_COMPAT",
        "MEMFW_MCP_CLEARANCE",
        "MEMFW_APP",
        "MEMFW_SESSION_ID",
        "FLEET_MEMORY_APP",
        "MEMFW_ROOT",
        "MEMFW_EMBEDDING_URL",
        "MEMFW_USAGE_SIGNAL",
        "MEMFW_RECORD_ACCESS",
    ):
        monkeypatch.delenv(var, raising=False)
    return home


def _stable_id(rel: str) -> str:
    return "f" + hashlib.sha256(rel.encode("utf-8")).hexdigest()[:12]


def _rpc(
    gateway: Gateway,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    capsys: pytest.CaptureFixture[str],
    msg_id: int = 1,
) -> dict[str, Any]:
    capsys.readouterr()
    gateway.handle({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}})
    raw = capsys.readouterr().out.strip()
    assert raw, f"expected JSON-RPC output for {method}"
    return json.loads(raw)  # type: ignore[no-any-return]


def _initialize(
    gateway: Gateway,
    *,
    capsys: pytest.CaptureFixture[str],
    client_name: str | None = "codex",
    msg_id: int = 1,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if client_name is not None:
        params["clientInfo"] = {"name": client_name, "version": "1.0"}
    return _rpc(gateway, "initialize", params, capsys=capsys, msg_id=msg_id)


def _call_tool(
    gateway: Gateway,
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    capsys: pytest.CaptureFixture[str],
    msg_id: int = 2,
) -> dict[str, Any]:
    return _rpc(
        gateway,
        "tools/call",
        {"name": name, "arguments": arguments or {}},
        capsys=capsys,
        msg_id=msg_id,
    )


def _tool_ok(
    gateway: Gateway,
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    capsys: pytest.CaptureFixture[str],
    msg_id: int = 2,
) -> Any:
    resp = _call_tool(gateway, name, arguments, capsys=capsys, msg_id=msg_id)
    assert "error" not in resp, resp
    result = resp["result"]
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


def _tool_err_text(
    gateway: Gateway,
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    capsys: pytest.CaptureFixture[str],
    msg_id: int = 2,
) -> str:
    resp = _call_tool(gateway, name, arguments, capsys=capsys, msg_id=msg_id)
    assert "error" not in resp, resp
    result = resp["result"]
    assert result["isError"] is True, result
    return str(result["content"][0]["text"])


def _assert_no_leaks(payload_or_text: Any, *forbidden: str) -> None:
    dumped = (
        payload_or_text
        if isinstance(payload_or_text, str)
        else json.dumps(payload_or_text, ensure_ascii=False)
    )
    assert "Traceback" not in dumped
    for needle in forbidden:
        if needle:
            assert needle not in dumped, f"leaked forbidden value: {needle!r}"


def _assert_valid_retrieval_health(payload: dict[str, Any]) -> dict[str, Any]:
    assert health.HEALTH_KEY in payload
    rh = payload[health.HEALTH_KEY]
    assert rh["schema"] == health.SCHEMA
    assert rh["mode"] in health.MODES
    assert rh["confidence"] in health.CONFIDENCES
    assert rh["score_kind"] in health.SCORE_KINDS
    assert isinstance(rh["note"], str) and rh["note"]
    assert isinstance(rh["reasons"], list)
    for code in rh["reasons"]:
        health.check_reason(code)
    return rh  # type: ignore[no-any-return]


def _patch_memory_frontmatter(path: Path, updates: dict[str, Any]) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    _, fm_raw, body = text.split("---\n", 2)
    fm = dict(yaml.safe_load(fm_raw) or {})
    fm.update(updates)
    rendered = yaml.safe_dump(fm, allow_unicode=True, sort_keys=False)
    path.write_text(f"---\n{rendered}---\n{body}", encoding="utf-8")


def _write_vault_config(vault: Path, updates: dict[str, Any]) -> None:
    repo = Repository(vault)
    cfg = repo.read_config()
    cfg.update(updates)
    repo.configure(cfg)


def _record_decided_proposal(
    repo: Repository,
    *,
    proposal_id: str,
    target_id: str,
    decision: str,
) -> None:
    output: dict[str, Any] = {"strength": 0.85}
    payload_hash = canonical_payload_hash(output)
    sig = mock_signature(proposal_id, "in-hash", payload_hash, MOCK_EPOCH)
    proposal = Proposal(
        proposal_id=proposal_id,
        kind="salience",
        target_ids=(target_id,),
        agent_name="test-agent",
        model_name="test-model",
        input_hash="in-hash",
        output=output,
        reason="synthetic review fixture",
        payload_hash=payload_hash,
        actor="agent:test-agent",
        signature=sig,
    )
    repo.record_proposal(proposal)
    repo.decide_proposal(proposal_id, decision=decision, payload_hash=payload_hash)


def _build_populated_vault(
    tmp_path: Path,
    *,
    mcp_cfg: dict[str, Any] | None = None,
    share_cfg: dict[str, Any] | None = None,
    extra_adapters: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()

    pub_rel = "guides/pump.md"
    pub_id = _stable_id(pub_rel)
    pub_doc = repo.add(
        "Quarry Pump Guide",
        "Quarry pump cron calibration and turbine backup procedure.",
        memory_id=pub_id,
        tags=[f"fleet_path:{pub_rel}", "topic:pump"],
        about=["quarry-pump"],
        layer=Layer.ANCHOR,
        epistemic="fact",
        privacy="public",
    )
    pub2_doc = repo.add(
        "Valve Inspection Guide",
        "Quarry valve pressure check and pump manifold guide.",
        memory_id="mem-valve-pub",
        tags=["topic:pump"],
        privacy="public",
    )
    shared_doc = repo.add(
        "Fleet Shared Procedure",
        "Shared quarry pump deployment checklist.",
        memory_id="mem-shared-pub",
        privacy="shared",
    )
    priv_doc = repo.add(
        "Private Secret Note",
        f"Sensitive {PRIVATE_MARKER} turbine credentials.",
        memory_id="mem-private-sec",
        privacy="local-private",
    )

    _patch_memory_frontmatter(
        repo.memories_dir / f"{pub_doc.id}.md",
        {"okf_status": "stable", "stale_after": "2099-01-01T00:00:00Z"},
    )
    _patch_memory_frontmatter(
        repo.memories_dir / f"{shared_doc.id}.md",
        {"okf_status": "stable", "stale_after": "2099-01-01T00:00:00Z"},
    )

    concepts_dir = vault / "concepts"
    concepts_dir.mkdir(parents=True, exist_ok=True)
    (concepts_dir / "quarry-pump.md").write_text(
        "---\n"
        "oid: quarry-pump\n"
        "pref_label: quarry-pump\n"
        "alt_labels: [pump-rig]\n"
        "---\n\n"
        "Quarry pump concept.\n",
        encoding="utf-8",
    )

    MemoryIndex(repo.index_path).rebuild(repo)

    notes_root = tmp_path / "notes"
    notes_root.mkdir(parents=True, exist_ok=True)
    (notes_root / "guides").mkdir(parents=True, exist_ok=True)
    (notes_root / "guides" / "pump.md").write_text(
        "---\n"
        "title: Quarry Pump Notes\n"
        "privacy: public\n"
        "tags: [pump, ops]\n"
        "---\n\n"
        "# Quarry Pump\n\n"
        "## Calibration\n\n"
        "Calibrate the quarry pump weekly. See [[valve-check]].\n",
        encoding="utf-8",
    )
    (notes_root / "valve-check.md").write_text(
        "---\ntitle: Valve Check\nprivacy: shared\n---\n\n# Valve Check\n\nCheck pump seal.\n",
        encoding="utf-8",
    )
    (notes_root / "private-note.md").write_text(
        f"---\ntitle: Secret Note\nprivacy: local-private\n---\n\n"
        f"# Secret\n\n{NOTE_PRIVATE_MARKER}\n",
        encoding="utf-8",
    )
    notes_db = tmp_path / "notes.sqlite"
    NotesIndex(notes_db).index(notes_root)

    conv_db = tmp_path / "data" / "conversations.sqlite"
    write_store(
        conv_db,
        [
            turn(
                "codex",
                "s-alpha",
                0,
                "user",
                "Add a retry wrapper to the quarry pump uploader.",
                "2026-06-10T10:00:00Z",
            ),
            turn(
                "codex",
                "s-alpha",
                1,
                "assistant",
                "We decided on exponential backoff for quarry pump retries.",
                "2026-06-10T10:01:00Z",
                calls=[("apply_patch", "src/pump.py +10 -2")],
            ),
            turn(
                "claude",
                "s-beta",
                0,
                "user",
                "Review quarry pump calibration logs.",
                "2026-06-11T10:00:00Z",
            ),
        ],
    )

    okf_src = Repository(tmp_path / "okf-src")
    okf_src.init()
    okf_src.add(
        "Exported Pump Fact",
        "Pump pressure stays under 60 PSI.",
        memory_id="okf-src-1",
        tags=["type:fact"],
        privacy="public",
    )
    okf_bundle = vault / "okf-bundle"
    export_okf(okf_src.root, okf_bundle)

    cand_dir = vault / "_candidates" / "remember"
    cand_dir.mkdir(parents=True, exist_ok=True)
    (cand_dir / "pending-item.md").write_text(
        "---\ntitle: Pending Item\nstatus: pending\n---\n\nCandidate text.\n",
        encoding="utf-8",
    )

    meta_path = vault / "status" / "memory-meta-index.json"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(
        json.dumps(
            {
                "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "root": "/synthetic/files",
                "stats": {"items": 1},
                "items": [
                    {
                        "path": pub_rel,
                        "lifecycle": "active",
                        "okf_status": "stable",
                        "stale_after": "2099-01-01T00:00:00Z",
                        "privacy": "public",
                        "scope": "fleet",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    recall_section: dict[str, Any] = {
        "lifecycle_source": str(meta_path),
        "notes": {
            "root": str(notes_root),
            "index": str(notes_db),
            "legacy_privacy": "local-private",
            "tenant": "",
        },
    }
    if extra_adapters is not None:
        recall_section["adapters"] = extra_adapters

    cfg_updates: dict[str, Any] = {
        "conversation_store": {"path": str(conv_db)},
        "conversation_share": share_cfg if share_cfg is not None else {"enabled": True},
        "runtime": {"recall": recall_section},
    }
    if mcp_cfg is not None:
        cfg_updates["mcp"] = mcp_cfg
    _write_vault_config(vault, cfg_updates)

    return {
        "vault": vault,
        "repo": repo,
        "pub_id": pub_doc.id,
        "pub2_id": pub2_doc.id,
        "pub_rel": pub_rel,
        "shared_id": shared_doc.id,
        "priv_id": priv_doc.id,
        "notes_root": notes_root,
        "notes_db": notes_db,
        "conv_db": conv_db,
        "okf_bundle": okf_bundle,
        "meta_path": meta_path,
    }


# ---------------------------------------------------------------------------
# 1. Default-off Byte-Identical Guarantee
# ---------------------------------------------------------------------------


def test_default_off_tools_list_and_unknown_fleet_tools(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    gw = Gateway(env["vault"])

    listed = _rpc(gw, "tools/list", capsys=capsys)
    names = {tool["name"] for tool in listed["result"]["tools"]}
    assert names == {tool["name"] for tool in TOOLS} == ORIGINAL_MEMFW_TOOLS
    assert names.isdisjoint(FLEET_ONLY_TOOLS)

    for fleet_only in ("recall", "memory_explore", "conversation_list", "candidates_stats"):
        err_resp = _call_tool(gw, fleet_only, {}, capsys=capsys)
        assert err_resp["error"]["code"] == -32601


def test_default_off_explicit_false_and_yaml_false_match_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    vault = env["vault"]
    default_gw = Gateway(vault)
    explicit_off_gw = Gateway(vault, fleet_compat=False)

    assert json.dumps(default_gw.status(), sort_keys=True) == json.dumps(
        explicit_off_gw.status(), sort_keys=True
    )
    listed_off = _rpc(explicit_off_gw, "tools/list", capsys=capsys)
    assert {tool["name"] for tool in listed_off["result"]["tools"]} == ORIGINAL_MEMFW_TOOLS

    monkeypatch.setenv("MEMFW_MCP_FLEET_COMPAT", "0")
    listed_env_off = _rpc(Gateway(vault), "tools/list", capsys=capsys)
    assert {tool["name"] for tool in listed_env_off["result"]["tools"]} == ORIGINAL_MEMFW_TOOLS


def test_default_off_baseline_shapes_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    vault = env["vault"]
    default_gw = Gateway(vault)
    explicit_off_gw = Gateway(vault, fleet_compat=False)

    assert json.dumps(default_gw.status(), sort_keys=True) == json.dumps(
        explicit_off_gw.status(), sort_keys=True
    )
    status = _tool_ok(default_gw, "memory_status", {}, capsys=capsys)
    assert set(status) == {
        "memories",
        "memory_documents",
        "change_event_documents",
        "vault_documents_considered",
        "layers",
        "tiers",
        "index_exists",
        "log",
    }
    for compat_key in ("state", "issues", "info", "candidates", "recall_adapters"):
        assert compat_key not in status

    got = _tool_ok(default_gw, "memory_get", {"memory_id": env["pub_id"]}, capsys=capsys)
    got_off = _tool_ok(
        explicit_off_gw, "memory_get", {"memory_id": env["pub_id"]}, capsys=capsys
    )
    assert got == got_off
    for extra_key in ("path", "requested_path", "content", "truncated"):
        assert extra_key not in got

    searched = _tool_ok(default_gw, "memory_search", {"query": "pump"}, capsys=capsys)
    searched_off = _tool_ok(explicit_off_gw, "memory_search", {"query": "pump"}, capsys=capsys)
    assert searched == searched_off
    assert "output_meta" not in searched
    for row in searched["results"]:
        assert "okf" not in row


def test_default_off_initialize_byte_identical(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    vault = env["vault"]
    a = _initialize(Gateway(vault), capsys=capsys, client_name="codex")
    b = _initialize(Gateway(vault, fleet_compat=False), capsys=capsys, client_name="codex")
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


# ---------------------------------------------------------------------------
# 2. Switch Activation, Precedence, CLI & Parameterized 16+15 Tool Parity
# ---------------------------------------------------------------------------


def test_activation_methods_and_invalid_env_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    vault = env["vault"]

    # 1) Explicit Gateway kwarg
    gw_kw = Gateway(vault, fleet_compat=True)
    names_kw = {t["name"] for t in _rpc(gw_kw, "tools/list", capsys=capsys)["result"]["tools"]}
    assert set(ALL_16_FLEET_TOOLS) <= names_kw

    # 2) Env var MEMFW_MCP_FLEET_COMPAT=1
    monkeypatch.setenv("MEMFW_MCP_FLEET_COMPAT", "1")
    gw_env = Gateway(vault)
    names_env = {t["name"] for t in _rpc(gw_env, "tools/list", capsys=capsys)["result"]["tools"]}
    assert set(ALL_16_FLEET_TOOLS) <= names_env

    # Invalid env var must raise ValueError (never silently fall back)
    monkeypatch.setenv("MEMFW_MCP_FLEET_COMPAT", "maybe")
    with pytest.raises(ValueError):
        Gateway(vault)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT")

    # 3) vault.yaml mcp.fleet_compat: true
    _write_vault_config(vault, {"mcp": {"fleet_compat": True}})
    gw_yaml = Gateway(vault)
    names_yaml = {t["name"] for t in _rpc(gw_yaml, "tools/list", capsys=capsys)["result"]["tools"]}
    assert set(ALL_16_FLEET_TOOLS) <= names_yaml

    # Precedence: explicit > env > vault.yaml > False
    monkeypatch.setenv("MEMFW_MCP_FLEET_COMPAT", "0")
    names_env_off = {
        t["name"] for t in _rpc(Gateway(vault), "tools/list", capsys=capsys)["result"]["tools"]
    }
    assert names_env_off == ORIGINAL_MEMFW_TOOLS
    names_kw_override = {
        t["name"]
        for t in _rpc(Gateway(vault, fleet_compat=True), "tools/list", capsys=capsys)["result"][
            "tools"
        ]
    }
    assert set(ALL_16_FLEET_TOOLS) <= names_kw_override


def test_activation_via_cli_fleet_compat_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    vault = env["vault"]
    req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO(req))
    capsys.readouterr()

    rc = server.main(["--root", str(vault), "--fleet-compat"])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out.strip())
    names = {t["name"] for t in payload["result"]["tools"]}
    assert ORIGINAL_MEMFW_TOOLS <= names
    assert set(ALL_16_FLEET_TOOLS) <= names


def test_tools_list_coexistence_15_original_and_16_fleet(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    gw = Gateway(env["vault"], fleet_compat=True)
    listed = _rpc(gw, "tools/list", capsys=capsys)["result"]["tools"]
    names = {tool["name"] for tool in listed}
    assert ORIGINAL_MEMFW_TOOLS <= names
    assert set(ALL_16_FLEET_TOOLS) <= names
    assert len(names) == 27


@pytest.mark.parametrize("tool_name", ALL_16_FLEET_TOOLS)
def test_all_16_fleet_tools_callable_without_internal_error_or_path_leak(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], tool_name: str
) -> None:
    env = _build_populated_vault(
        tmp_path,
        mcp_cfg={"fleet_compat": True, "notes_allow_local": True, "notes_auto_source": "local"},
    )
    gw = Gateway(env["vault"])
    _initialize(gw, capsys=capsys, client_name="codex")

    listed = _rpc(gw, "tools/list", capsys=capsys)
    listed_names = {tool["name"] for tool in listed["result"]["tools"]}
    assert tool_name in listed_names
    assert ORIGINAL_MEMFW_TOOLS <= listed_names
    assert set(ALL_16_FLEET_TOOLS) <= listed_names

    args_map: dict[str, dict[str, Any]] = {
        "memory_search": {"query": "pump"},
        "memory_get": {"path": f"memories/{env['pub_id']}.md"},
        "memory_remember": {"content": "Synthetic pump calibration note."},
        "memory_status": {},
        "memory_explore": {"query": "pump", "top": 2},
        "memory_propose": {
            "path": f"memories/{env['pub_id']}.md",
            "lifecycle": "retired",
            "reason": "synthetic lifecycle update",
        },
        "notes_search": {"query": "pump", "source": "local", "limit": 5},
        "notes_explore": {"query": "pump", "source": "local", "limit": 2},
        "okf_propose": {"bundle": "okf-bundle", "reason": "synthetic bundle staging"},
        "okf_status": {},
        "conversation_list": {"limit": 10},
        "conversation_search": {"query": "pump", "limit": 5},
        "conversation_get": {"session_id": "s-alpha"},
        "conversation_handoff": {"session_id": "s-alpha", "for_app": "claude"},
        "candidates_stats": {},
        "recall": {"query": "pump", "intent": "any", "limit": 5},
    }

    resp = _call_tool(gw, tool_name, args_map[tool_name], capsys=capsys)
    assert "error" not in resp, f"{tool_name} returned JSON-RPC error: {resp}"
    result = resp["result"]
    assert result["isError"] is False, f"{tool_name} failed: {result}"
    parsed = json.loads(result["content"][0]["text"])
    assert isinstance(parsed, dict)
    _assert_no_leaks(
        parsed,
        str(tmp_path),
        str(tmp_path.resolve()),
        str(env["vault"]),
        str(env["notes_root"]),
    )


# ---------------------------------------------------------------------------
# 3. Group A: initialize caller lock, conversation_*, memory_search/get, notes_search
# ---------------------------------------------------------------------------


def test_initialize_caller_app_lock_and_operator_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(
        tmp_path,
        share_cfg={
            "enabled": True,
            "apps": {
                "codex": {"can_read": ["codex"]},
                "claude": {"can_read": ["claude"]},
            },
        },
    )
    gw = Gateway(env["vault"], fleet_compat=True)

    # First initialize locks caller_app to codex
    init1 = _initialize(gw, capsys=capsys, client_name="codex", msg_id=1)
    assert "result" in init1
    listed1 = _tool_ok(gw, "conversation_list", {}, capsys=capsys, msg_id=2)
    assert {s["app"] for s in listed1["sessions"]} == {"codex"}

    # Second initialize cannot rebind caller_app to claude
    _initialize(gw, capsys=capsys, client_name="claude", msg_id=3)
    listed2 = _tool_ok(gw, "conversation_list", {}, capsys=capsys, msg_id=4)
    assert {s["app"] for s in listed2["sessions"]} == {"codex"}

    # clientInfo.name="operator" must fail closed
    gw_op = Gateway(env["vault"], fleet_compat=True)
    init_op = _initialize(gw_op, capsys=capsys, client_name="operator", msg_id=5)
    if "error" not in init_op:
        resp_op = _call_tool(gw_op, "conversation_list", {}, capsys=capsys, msg_id=6)
        assert resp_op["result"]["isError"] is True

    # Explicit app="operator" via env or kwarg must fail closed
    with pytest.raises(ValueError):
        Gateway(env["vault"], fleet_compat=True, app="operator")
    monkeypatch.setenv("MEMFW_APP", "operator")
    with pytest.raises(ValueError):
        Gateway(env["vault"], fleet_compat=True)


@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        ("conversation_list", {"app": "operator"}),
        ("conversation_list", {"app": "-rf"}),
        ("conversation_search", {"query": "pump", "app": "-rf"}),
        ("conversation_search", {"query": "pump", "app": "operator"}),
        ("conversation_get", {"session_id": "--bad"}),
        ("conversation_get", {"session_id": "../escape"}),
        ("conversation_handoff", {"session_id": "s-alpha", "for_app": "-x"}),
        ("conversation_handoff", {"session_id": "s-alpha", "for_app": "operator"}),
        ("conversation_handoff", {"session_id": "s-alpha", "for_agent": "operator"}),
        ("conversation_handoff", {"session_id": "--bad", "for_app": "claude"}),
    ],
)
def test_conversation_tools_reject_operator_and_leading_dash_args(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], tool_name: str, args: dict[str, Any]
) -> None:
    env = _build_populated_vault(tmp_path)
    gw = Gateway(env["vault"], fleet_compat=True)
    _initialize(gw, capsys=capsys, client_name="codex")
    err_text = _tool_err_text(gw, tool_name, args, capsys=capsys)
    assert err_text
    _assert_no_leaks(err_text, str(tmp_path), str(tmp_path.resolve()))


def test_conversation_singular_plural_parity_and_handoff_for_app_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    gw = Gateway(env["vault"], fleet_compat=True, app="codex")

    assert _tool_ok(gw, "conversation_list", {"limit": 10}, capsys=capsys) == _tool_ok(
        gw, "conversations_list", {"limit": 10}, capsys=capsys
    )
    assert _tool_ok(
        gw, "conversation_search", {"query": "pump", "limit": 5}, capsys=capsys
    ) == _tool_ok(gw, "conversations_search", {"query": "pump", "limit": 5}, capsys=capsys)
    assert _tool_ok(gw, "conversation_get", {"session_id": "s-alpha"}, capsys=capsys) == _tool_ok(
        gw, "conversations_get", {"session_id": "s-alpha"}, capsys=capsys
    )

    plural_handoff = _tool_ok(
        gw, "conversations_handoff", {"session_id": "s-alpha", "for_agent": "claude"}, capsys=capsys
    )
    by_for_app = _tool_ok(
        gw, "conversation_handoff", {"session_id": "s-alpha", "for_app": "claude"}, capsys=capsys
    )
    by_for_agent = _tool_ok(
        gw, "conversation_handoff", {"session_id": "s-alpha", "for_agent": "claude"}, capsys=capsys
    )
    by_both_same = _tool_ok(
        gw,
        "conversation_handoff",
        {"session_id": "s-alpha", "for_app": "claude", "for_agent": "claude"},
        capsys=capsys,
    )
    for pack in (by_for_app, by_for_agent, by_both_same):
        assert pack["kind"] == plural_handoff["kind"] == "handoff"
        assert pack["source"] == plural_handoff["source"]
        assert pack["system"] == plural_handoff["system"]
        assert pack["for_agent"] == plural_handoff["for_agent"] == "claude"

    # Mismatched for_app vs for_agent must fail with isError: True
    _tool_err_text(
        gw,
        "conversation_handoff",
        {"session_id": "s-alpha", "for_app": "claude", "for_agent": "grok"},
        capsys=capsys,
    )


def test_memory_search_max_tokens_and_output_meta(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    for idx in range(4):
        repo.add(
            f"Quorum Rule {idx}",
            f"Quorum rule {idx}: " + ("consensus details about quorum nodes. " * 25),
            memory_id=f"mem-quorum-{idx}",
            privacy="public",
        )
    MemoryIndex(repo.index_path).rebuild(repo)

    gw = Gateway(vault, fleet_compat=True)
    full = _tool_ok(gw, "memory_search", {"query": "quorum"}, capsys=capsys)
    trimmed = _tool_ok(gw, "memory_search", {"query": "quorum", "max_tokens": 60}, capsys=capsys)
    assert len(full["results"]) == 4
    assert len(trimmed["results"]) < len(full["results"])
    assert isinstance(trimmed.get("output_meta"), dict)


def test_memory_search_include_retired_filtering_and_health_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    old = repo.add(
        "Old Turbine Spec",
        "Legacy turbine calibration procedure.",
        memory_id="mem-turbine-old",
        privacy="public",
    )
    repo.supersede(
        old.id,
        "Current Turbine Spec",
        "Current turbine calibration procedure.",
        memory_id_new="mem-turbine-new",
    )
    MemoryIndex(repo.index_path).rebuild(repo)

    gw = Gateway(vault, fleet_compat=True)
    default_res = _tool_ok(gw, "memory_search", {"query": "turbine"}, capsys=capsys)
    default_ids = {row["id"] for row in default_res["results"]}
    assert "mem-turbine-new" in default_ids
    assert old.id not in default_ids
    rh = _assert_valid_retrieval_health(default_res)
    assert any(r.startswith("withheld:retired:") for r in rh["reasons"])

    explicit_false = _tool_ok(
        gw, "memory_search", {"query": "turbine", "include_retired": False}, capsys=capsys
    )
    assert old.id not in {row["id"] for row in explicit_false["results"]}

    with_retired = _tool_ok(
        gw, "memory_search", {"query": "turbine", "include_retired": True}, capsys=capsys
    )
    assert {row["id"] for row in with_retired["results"]} >= {old.id, "mem-turbine-new"}


def test_memory_search_status_and_fresh_only_configured_and_unconfigured(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Configured OKF status & freshness metadata
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    docs = [
        ("mem-stable-fresh", "Stable Fresh", "okf_status", "stable", "2099-01-01T00:00:00Z"),
        ("mem-draft-fresh", "Draft Fresh", "okf_status", "draft", "2099-01-01T00:00:00Z"),
        (
            "mem-depr-stale",
            "Deprecated Stale",
            "okf_status",
            "deprecated",
            "2020-01-01T00:00:00Z",
        ),
    ]
    for mem_id, title, _k, okf_status, stale_after in docs:
        repo.add(title, f"Signal {title} filter target.", memory_id=mem_id, privacy="public")
        _patch_memory_frontmatter(
            repo.memories_dir / f"{mem_id}.md",
            {"okf_status": okf_status, "stale_after": stale_after},
        )
    MemoryIndex(repo.index_path).rebuild(repo)

    gw = Gateway(vault, fleet_compat=True)
    stable_res = _tool_ok(
        gw, "memory_search", {"query": "Signal", "status": "stable"}, capsys=capsys
    )
    assert [row["id"] for row in stable_res["results"]] == ["mem-stable-fresh"]

    draft_res = _tool_ok(
        gw, "memory_search", {"query": "Signal", "status": "draft"}, capsys=capsys
    )
    assert [row["id"] for row in draft_res["results"]] == ["mem-draft-fresh"]

    fresh_res = _tool_ok(
        gw, "memory_search", {"query": "Signal", "fresh_only": True}, capsys=capsys
    )
    fresh_ids = {row["id"] for row in fresh_res["results"]}
    assert "mem-depr-stale" not in fresh_ids
    assert {"mem-stable-fresh", "mem-draft-fresh"} <= fresh_ids

    # Unconfigured vault (no okf_status, no stale_after, no meta-index): must not crash
    plain = tmp_path / "plain"
    plain_repo = Repository(plain)
    plain_repo.init()
    plain_repo.add("Plain", "Plain signal text.", memory_id="mem-plain", privacy="public")
    MemoryIndex(plain_repo.index_path).rebuild(plain_repo)
    gw_plain = Gateway(plain, fleet_compat=True)

    unconf_status = _tool_ok(
        gw_plain, "memory_search", {"query": "Plain", "status": "stable"}, capsys=capsys
    )
    _assert_valid_retrieval_health(unconf_status)
    unconf_fresh = _tool_ok(
        gw_plain, "memory_search", {"query": "Plain", "fresh_only": True}, capsys=capsys
    )
    _assert_valid_retrieval_health(unconf_fresh)


def test_memory_get_by_id_and_relative_paths_with_max_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    repo: Repository = env["repo"]
    long_lines = "\n".join(f"line {i:02d} content" for i in range(1, 26))
    long_doc = repo.add("Long Doc", long_lines, memory_id="mem-long-pub", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)

    gw = Gateway(env["vault"], fleet_compat=True)

    by_id = _tool_ok(gw, "memory_get", {"memory_id": env["pub_id"]}, capsys=capsys)
    assert by_id["id"] == env["pub_id"]
    assert "calibration" in by_id["body"]

    by_rel = _tool_ok(gw, "memory_get", {"path": f"memories/{env['pub_id']}.md"}, capsys=capsys)
    assert "calibration" in by_rel["content"]

    by_fleet = _tool_ok(
        gw, "memory_get", {"path": f"fleet_path:{env['pub_rel']}"}, capsys=capsys
    )
    assert "calibration" in by_fleet["content"]

    truncated = _tool_ok(
        gw, "memory_get", {"path": f"memories/{long_doc.id}.md", "max_lines": 5}, capsys=capsys
    )
    assert "line 01" in truncated["content"]
    assert "line 25" not in truncated["content"]


def test_memory_get_rejects_unsafe_paths_symlinks_and_hostile_frontmatter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    repo: Repository = env["repo"]

    outside = tmp_path / "outside.md"
    outside.write_text("---\nid: sym\nprivacy: public\n---\n\nleaked\n", encoding="utf-8")
    os.symlink(outside, repo.memories_dir / "sym.md")

    long_fm = "---\n" + "".join(f"k{i}: v{i}\n" for i in range(205)) + "---\n\nhidden\n"
    (repo.memories_dir / "longfm.md").write_text(long_fm, encoding="utf-8")
    (repo.memories_dir / "unclosed.md").write_text(
        "---\nid: unclosed\nprivacy: public\nno close\n", encoding="utf-8"
    )
    (repo.memories_dir / "flowmap.md").write_text(
        "---\n{id: flowmap, privacy: public}\n---\n\nbody\n", encoding="utf-8"
    )

    gw = Gateway(env["vault"], fleet_compat=True)
    bad_args = [
        {"path": "../vault/memories/sym.md"},
        {"path": str(repo.memories_dir / f"{env['pub_id']}.md")},
        {"path": "memories/sym.md"},
        {"path": "memories/longfm.md"},
        {"path": "memories/unclosed.md"},
        {"path": "memories/flowmap.md"},
    ]
    for args in bad_args:
        err = _tool_err_text(gw, "memory_get", args, capsys=capsys)
        assert err
        _assert_no_leaks(err, str(tmp_path), str(tmp_path.resolve()))


def test_memory_get_identical_error_for_missing_vs_private(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    gw = Gateway(env["vault"], fleet_compat=True)

    err_missing_id = _tool_err_text(
        gw, "memory_get", {"memory_id": "nonexistent-mem-id"}, capsys=capsys
    )
    err_priv_id = _tool_err_text(
        gw, "memory_get", {"memory_id": env["priv_id"]}, capsys=capsys
    )
    assert err_missing_id == err_priv_id
    _assert_no_leaks(err_priv_id, env["priv_id"], "nonexistent-mem-id", PRIVATE_MARKER)

    err_missing_path = _tool_err_text(
        gw, "memory_get", {"path": "memories/nonexistent-mem-id.md"}, capsys=capsys
    )
    err_priv_path = _tool_err_text(
        gw, "memory_get", {"path": f"memories/{env['priv_id']}.md"}, capsys=capsys
    )
    assert err_missing_path == err_priv_path
    _assert_no_leaks(err_priv_path, env["priv_id"], "nonexistent-mem-id", PRIVATE_MARKER)


def test_notes_search_limits_and_source_routing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1) Without notes_allow_local and without QMD adapter
    env_locked = _build_populated_vault(
        tmp_path / "locked", mcp_cfg={"fleet_compat": True, "notes_allow_local": False}
    )
    gw_locked = Gateway(env_locked["vault"])

    for bad_limit in (0, -1, 21, True, False):
        _tool_err_text(
            gw_locked,
            "notes_search",
            {"query": "pump", "source": "local", "limit": bad_limit},
            capsys=capsys,
        )

    groove_text = _tool_err_text(
        gw_locked, "notes_search", {"query": "pump", "source": "groove"}, capsys=capsys
    )
    groove_payload = json.loads(groove_text)
    assert groove_payload["ok"] is False
    assert groove_payload["reason_code"] == "not_supported"

    qmd_text = _tool_err_text(
        gw_locked, "notes_search", {"query": "pump", "source": "qmd"}, capsys=capsys
    )
    qmd_payload = json.loads(qmd_text)
    assert qmd_payload["ok"] is False
    assert qmd_payload["reason_code"] == "not_supported"
    _assert_valid_retrieval_health(qmd_payload)

    # source="local" without mcp.notes_allow_local: true must fail with isError: True
    _tool_err_text(gw_locked, "notes_search", {"query": "pump", "source": "local"}, capsys=capsys)

    # 2) With mcp.notes_allow_local: true and notes_auto_source: local
    env_open = _build_populated_vault(
        tmp_path / "open",
        mcp_cfg={"fleet_compat": True, "notes_allow_local": True, "notes_auto_source": "local"},
    )
    gw_open = Gateway(env_open["vault"])
    ok_res = _tool_ok(
        gw_open, "notes_search", {"query": "pump", "source": "local", "limit": 5}, capsys=capsys
    )
    assert ok_res["ok"] is True
    assert ok_res["results"]
    _assert_valid_retrieval_health(ok_res)

    auto_res = _tool_ok(
        gw_open, "notes_search", {"query": "pump", "source": "auto", "limit": 5}, capsys=capsys
    )
    assert auto_res["ok"] is True
    assert auto_res["results"]
    _assert_valid_retrieval_health(auto_res)


def test_notes_search_min_query_coverage_abstains_both_standalone_and_compat(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(
        tmp_path, mcp_cfg={"fleet_compat": True, "notes_allow_local": True}
    )
    query = "pump refrigerator quantum maintenance"

    standalone = NotesGateway(env["notes_root"], env["notes_db"])
    standalone_res = standalone.call(
        "notes_search", {"query": query, "min_query_coverage": 0.99}
    )
    assert standalone_res["abstained"] is True
    assert standalone_res["results"] == []
    assert standalone_res["abstain_reason"]

    gw = Gateway(env["vault"])
    compat_res = _tool_ok(
        gw,
        "notes_search",
        {"query": query, "source": "local", "min_query_coverage": 0.99},
        capsys=capsys,
    )
    assert compat_res["abstained"] is True
    assert compat_res["results"] == []
    assert compat_res["abstain_reason"]


# ---------------------------------------------------------------------------
# 4. Group B: retrieval_health, recall, memory_explore, notes_explore, memory_status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        ("memory_search", {"query": "pump"}),
        ("memory_explore", {"query": "pump", "top": 2}),
        ("notes_search", {"query": "pump", "source": "local"}),
        ("notes_explore", {"query": "pump", "source": "local"}),
        ("recall", {"query": "pump", "intent": "any", "limit": 5}),
        ("conversation_search", {"query": "pump"}),
    ],
)
def test_retrieval_tools_emit_valid_retrieval_health(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], tool_name: str, args: dict[str, Any]
) -> None:
    env = _build_populated_vault(
        tmp_path, mcp_cfg={"fleet_compat": True, "notes_allow_local": True}
    )
    gw = Gateway(env["vault"])
    _initialize(gw, capsys=capsys, client_name="codex")

    listed = _rpc(gw, "tools/list", capsys=capsys)
    listed_names = {tool["name"] for tool in listed["result"]["tools"]}
    assert tool_name in listed_names
    assert ORIGINAL_MEMFW_TOOLS <= listed_names
    assert set(ALL_16_FLEET_TOOLS) <= listed_names
    payload = _tool_ok(gw, tool_name, args, capsys=capsys)
    _assert_valid_retrieval_health(payload)


@pytest.mark.parametrize(
    "bad_args",
    [
        {"query": ""},
        {"query": "line1\nline2"},
        {"query": "x" * 501},
        {"query": "-bad"},
        {"query": "pump", "intent": "invalid-intent"},
        {"query": "pump", "limit": 0},
        {"query": "pump", "limit": 51},
        {"query": "pump", "limit": True},
        {"query": "pump", "since": "not-an-iso-date"},
    ],
)
def test_recall_parameter_errors_omit_retrieval_health_and_set_is_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_args: dict[str, Any]
) -> None:
    env = _build_populated_vault(tmp_path)
    gw = Gateway(env["vault"], fleet_compat=True)
    _initialize(gw, capsys=capsys, client_name="codex")
    err_text = _tool_err_text(gw, "recall", bad_args, capsys=capsys)
    payload = json.loads(err_text)
    assert payload["ok"] is False
    assert isinstance(payload["error"], str) and payload["error"]
    assert "retrieval_health" not in payload
    _assert_no_leaks(payload, str(tmp_path), str(tmp_path.resolve()))


def test_memory_explore_live_read_failure_keeps_result_and_emits_source_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    broken = repo.add(
        "Broken Turbine Zenith",
        "zenith turbine failure diagnostic exact match",
        memory_id="mem-zenith-broken",
        privacy="public",
    )
    repo.add(
        "Healthy Turbine Guide",
        "zenith calibration healthy guide",
        memory_id="mem-zenith-good",
        privacy="public",
    )
    MemoryIndex(repo.index_path).rebuild(repo)

    gw = Gateway(vault, fleet_compat=True)
    broken_path = repo.memories_dir / f"{broken.id}.md"
    orig_search = gw.runtime.search

    def search_then_break(*args: Any, **kwargs: Any) -> dict[str, Any]:
        out = orig_search(*args, **kwargs)
        if broken_path.exists():
            broken_path.unlink()
        return out

    monkeypatch.setattr(gw.runtime, "search", search_then_break)

    payload = _tool_ok(
        gw, "memory_explore", {"query": "zenith turbine diagnostic", "top": 2}, capsys=capsys
    )
    rh = _assert_valid_retrieval_health(payload)
    assert "source_error:memory_get" in rh["reasons"]

    items = payload["items"]
    assert len(items) == 2
    broken_item = next(item for item in items if item["result"]["id"] == broken.id)
    assert "result" in broken_item
    assert isinstance(broken_item.get("read_error"), str) and broken_item["read_error"]
    healthy_item = next(item for item in items if item["result"]["id"] == "mem-zenith-good")
    assert "content" in healthy_item
    _assert_no_leaks(payload, str(tmp_path), str(tmp_path.resolve()))


def test_notes_explore_live_read_failure_has_no_result_wrapper_and_emits_source_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(
        tmp_path, mcp_cfg={"fleet_compat": True, "notes_allow_local": True}
    )
    notes_root: Path = env["notes_root"]
    # >300 KiB note passes NotesIndex/admitted() but fails live-read size cap in notes_explore
    oversized = notes_root / "oversized-pump.md"
    oversized.write_text(
        "---\ntitle: Oversized Pump\nprivacy: public\n---\n\n"
        "# Oversized Pump\n\n"
        "quarry pump calibration oversized diagnostic.\n\n"
        + ("z" * (320 * 1024)),
        encoding="utf-8",
    )
    NotesIndex(env["notes_db"]).index(notes_root)

    gw = Gateway(env["vault"])
    payload = _tool_ok(
        gw, "notes_explore", {"query": "quarry pump calibration", "source": "local", "limit": 5},
        capsys=capsys,
    )
    rh = _assert_valid_retrieval_health(payload)
    assert "source_error:notes_get" in rh["reasons"]

    results = payload["results"]
    bad = next(row for row in results if row["path"] == "oversized-pump.md")
    assert "result" not in bad
    assert isinstance(bad.get("read_error"), str) and bad["read_error"]

    good = next(row for row in results if row["path"] == "guides/pump.md")
    assert "read_error" not in good
    assert good["headings"]
    assert good["sections"]
    assert "valve-check" in good["links"]
    assert isinstance(good["content_chars"], int) and good["content_chars"] > 0
    _assert_no_leaks(payload, str(tmp_path), str(tmp_path.resolve()))


def test_recall_excludes_own_session_and_tags_possibly_stale_concept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()

    old_doc = repo.add(
        "Old Pump Setting",
        "Legacy quarry-pump pressure threshold is 40 PSI.",
        memory_id="mem-pump-v1",
        about=["quarry-pump"],
        privacy="public",
    )
    _patch_memory_frontmatter(
        repo.memories_dir / f"{old_doc.id}.md",
        {
            "created_at": "2025-01-01T00:00:00+00:00",
            "updated_at": "2025-01-01T00:00:00+00:00",
            "recorded_at": "2025-01-01T00:00:00+00:00",
        },
    )
    new_doc = repo.add(
        "Updated Pump Setting",
        "Current quarry-pump pressure threshold is 60 PSI.",
        memory_id="mem-pump-v2",
        about=["quarry-pump"],
        privacy="public",
    )
    _patch_memory_frontmatter(
        repo.memories_dir / f"{new_doc.id}.md",
        {
            "created_at": "2026-06-01T00:00:00+00:00",
            "updated_at": "2026-06-01T00:00:00+00:00",
            "recorded_at": "2026-06-01T00:00:00+00:00",
        },
    )
    (vault / "concepts").mkdir(parents=True, exist_ok=True)
    (vault / "concepts" / "quarry-pump.md").write_text(
        "---\noid: quarry-pump\npref_label: quarry-pump\nalt_labels: [pump-rig]\n---\n\nPump.\n",
        encoding="utf-8",
    )
    MemoryIndex(repo.index_path).rebuild(repo)

    conv_db = tmp_path / "data" / "conversations.sqlite"
    write_store(
        conv_db,
        [
            turn(
                "codex",
                "s-current",
                0,
                "user",
                "Current session checking quarry-pump pressure threshold.",
                "2026-06-15T10:00:00Z",
            ),
            turn(
                "codex",
                "s-other",
                0,
                "user",
                "Earlier session raised quarry-pump pressure threshold to 60 PSI.",
                "2026-06-14T10:00:00Z",
            ),
        ],
    )
    _write_vault_config(
        vault,
        {
            "conversation_store": {"path": str(conv_db)},
            "conversation_share": {"enabled": True},
        },
    )

    monkeypatch.setenv("MEMFW_SESSION_ID", "s-current")
    gw = Gateway(vault, fleet_compat=True)
    _initialize(gw, capsys=capsys, client_name="codex")

    # Progress intent pulls conversations and filters own active session
    prog = _tool_ok(
        gw, "recall", {"query": "quarry-pump pressure", "intent": "progress", "limit": 10},
        capsys=capsys,
    )
    assert prog["ok"] is True
    assert prog["output_meta"]["own_session_excluded"] >= 1
    dumped_prog = json.dumps(prog["results"])
    assert "s-current" not in dumped_prog
    assert "s-other" in dumped_prog

    # Balanced recall flags older memory on same concept as possibly_stale
    bal = _tool_ok(
        gw, "recall", {"query": "quarry-pump pressure", "intent": "any", "limit": 10},
        capsys=capsys,
    )
    _assert_valid_retrieval_health(bal)
    old_hits = [r for r in bal["results"] if r.get("id") == old_doc.id]
    assert old_hits, f"expected {old_doc.id} in recall results: {bal['results']}"
    old_hit = old_hits[0]
    assert old_hit["possibly_stale"] is True
    assert old_hit.get("newer_ref")
    assert old_hit.get("stale_concept") == "quarry-pump"


def test_recall_multisource_fallback_marks_degraded_not_fallback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(
        tmp_path,
        mcp_cfg={"fleet_compat": True, "notes_allow_local": True, "notes_auto_source": "local"},
        extra_adapters=[{"factory": "tests.recall_adapter_stub:down_factory"}],
    )
    gw = Gateway(env["vault"], fleet_compat=True, embedder=FailingEmbedder())
    _initialize(gw, capsys=capsys, client_name="codex")

    payload = _tool_ok(
        gw, "recall", {"query": "quarry pump", "intent": "any", "limit": 10}, capsys=capsys
    )
    assert payload["ok"] is True
    assert payload["results"]
    rh = _assert_valid_retrieval_health(payload)
    assert "by_source" in rh
    assert set(rh["by_source"]) >= {"memory", "notes", "conversations"}
    assert rh["mode"] == "degraded"
    assert rh["mode"] != "fallback"


def test_memory_status_compat_fields_and_redaction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    vault: Path = env["vault"]
    cand = vault / "_candidates" / "remember" / "backlog-secret-name.md"
    cand.write_text(
        "---\ntitle: Backlog Secret\nstatus: pending\n---\n\nBacklog body.\n",
        encoding="utf-8",
    )
    old_epoch = time.time() - (10 * 86400)
    os.utime(cand, (old_epoch, old_epoch))

    gw = Gateway(vault, fleet_compat=True)
    status = _tool_ok(gw, "memory_status", {}, capsys=capsys)

    assert status["state"] == "degraded"
    assert isinstance(status["issues"], list)
    assert "no_embedder" in status["issues"]
    assert any(issue.startswith("candidates_backlog:") for issue in status["issues"])
    assert isinstance(status["info"], list)
    assert isinstance(status["candidates"], dict)
    assert "recall_adapters" in status

    dumped = json.dumps(status, ensure_ascii=False)
    _assert_no_leaks(
        dumped,
        "oldest_pending_id",
        "backlog-secret-name",
        str(vault),
        str(tmp_path),
        str(tmp_path.resolve()),
    )


# ---------------------------------------------------------------------------
# 5. Group C & E: Privacy Default Tightening, Staging & Redaction
# ---------------------------------------------------------------------------


def test_default_clearance_hides_local_private_memories_and_notes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(
        tmp_path, mcp_cfg={"fleet_compat": True, "notes_allow_local": True}
    )
    gw = Gateway(env["vault"], fleet_compat=True)

    # Mixed query: public/shared returned, private excluded + counted in retrieval_health
    mixed = _tool_ok(gw, "memory_search", {"query": "turbine"}, capsys=capsys)
    _assert_no_leaks(mixed, PRIVATE_MARKER, env["priv_id"])
    rh_mixed = _assert_valid_retrieval_health(mixed)
    assert any(r.startswith("withheld:privacy:") for r in rh_mixed["reasons"])

    # Query matching ONLY local-private memory: withheld_only
    priv_only = _tool_ok(gw, "memory_search", {"query": PRIVATE_MARKER}, capsys=capsys)
    assert priv_only["results"] == []
    _assert_no_leaks(priv_only, PRIVATE_MARKER, env["priv_id"])
    rh_priv = _assert_valid_retrieval_health(priv_only)
    assert rh_priv["mode"] == "empty"
    assert "withheld_only" in rh_priv["reasons"]
    assert any(r.startswith("withheld:privacy:") for r in rh_priv["reasons"])

    # Notes search must also hide local-private notes by default
    note_priv = _tool_ok(
        gw, "notes_search", {"query": NOTE_PRIVATE_MARKER, "source": "local"}, capsys=capsys
    )
    assert note_priv["results"] == []
    note_check = {k: v for k, v in note_priv.items() if k != "query"}
    _assert_no_leaks(note_check, NOTE_PRIVATE_MARKER, "private-note.md")


def test_fleet_clearance_token_admits_fleet_and_hides_private_and_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    repo.add("Pub Beacon", "beacon pub doc", memory_id="mem-pub", privacy="public")
    repo.add("Shared Beacon", "beacon shared doc", memory_id="mem-shared", privacy="shared")
    fleet_doc = repo.add(
        "Fleet Beacon", "beacon fleet doc", memory_id="mem-fleet", privacy="shared"
    )
    _patch_memory_frontmatter(repo.memories_dir / f"{fleet_doc.id}.md", {"privacy": "fleet"})
    priv_doc = repo.add(
        "Priv Beacon", f"beacon {PRIVATE_MARKER}", memory_id="mem-priv", privacy="local-private"
    )
    unk_doc = repo.add(
        "Unknown Beacon", f"beacon {UNKNOWN_MARKER}", memory_id="mem-unk", privacy="shared"
    )
    _patch_memory_frontmatter(repo.memories_dir / f"{unk_doc.id}.md", {"privacy": "team-secret"})
    MemoryIndex(repo.index_path).rebuild(repo)

    notes_root = tmp_path / "notes"
    notes_root.mkdir(parents=True, exist_ok=True)
    (notes_root / "fleet-note.md").write_text(
        "---\ntitle: Fleet Note\nprivacy: fleet\n---\n\n# Fleet\n\nbeacon note fleet.\n",
        encoding="utf-8",
    )
    (notes_root / "priv-note.md").write_text(
        f"---\ntitle: Priv Note\nprivacy: local-private\n---\n\n"
        f"# Priv\n\nbeacon {NOTE_PRIVATE_MARKER}.\n",
        encoding="utf-8",
    )
    notes_db = tmp_path / "notes.sqlite"
    NotesIndex(notes_db).index(notes_root)

    _write_vault_config(
        vault,
        {
            "mcp": {"fleet_compat": True, "notes_allow_local": True},
            "runtime": {
                "recall": {
                    "notes": {
                        "root": str(notes_root),
                        "index": str(notes_db),
                        "legacy_privacy": "local-private",
                    }
                }
            },
        },
    )

    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,fleet")
    gw = Gateway(vault, fleet_compat=True)

    mem_res = _tool_ok(gw, "memory_search", {"query": "beacon"}, capsys=capsys)
    found_ids = {row["id"] for row in mem_res["results"]}
    assert {"mem-pub", "mem-shared", "mem-fleet"} <= found_ids
    assert priv_doc.id not in found_ids
    assert unk_doc.id not in found_ids
    _assert_no_leaks(mem_res, PRIVATE_MARKER, UNKNOWN_MARKER)

    note_res = _tool_ok(
        gw, "notes_search", {"query": "beacon", "source": "local", "limit": 5}, capsys=capsys
    )
    note_paths = {row["path"] for row in note_res["results"]}
    assert "fleet-note.md" in note_paths
    assert "priv-note.md" not in note_paths
    _assert_no_leaks(note_res, NOTE_PRIVATE_MARKER)


def test_memory_remember_compat_defaults_and_fleet_privacy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    repo: Repository = env["repo"]
    before_count = len(repo.list())

    gw = Gateway(env["vault"], fleet_compat=True)
    staged = _tool_ok(
        gw,
        "memory_remember",
        {"content": "Fleet compat staged candidate.", "privacy": "fleet"},
        capsys=capsys,
    )
    assert staged["authority"] is False
    rel_path = Path(staged["staged_candidate"])
    assert not rel_path.is_absolute()
    cand_file = env["vault"] / rel_path
    assert cand_file.is_file()
    raw_text = cand_file.read_text(encoding="utf-8")
    _, fm_raw, _ = raw_text.split("---\n", 2)
    fm = yaml.safe_load(fm_raw)
    assert fm["title"] == "agent-memory"
    assert fm["privacy"] == "shared"
    assert len(repo.list()) == before_count

    _tool_err_text(
        gw,
        "memory_remember",
        {"content": "Bad privacy", "privacy": "top-secret"},
        capsys=capsys,
    )


def test_memory_propose_validation_non_authority_and_no_oracle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    repo: Repository = env["repo"]
    gw = Gateway(env["vault"], fleet_compat=True)
    _initialize(gw, capsys=capsys, client_name="codex")

    ok_retire = _tool_ok(
        gw,
        "memory_propose",
        {
            "path": f"memories/{env['pub_id']}.md",
            "lifecycle": "retired",
            "reason": "superseded in staging",
        },
        capsys=capsys,
    )
    assert ok_retire["authority"] is False
    assert ok_retire["requires_human_approval"] is True
    assert isinstance(ok_retire["proposal"], dict)
    # Authoritative memory remains untouched
    assert repo.get(env["pub_id"]).superseded_by is None

    ok_sup = _tool_ok(
        gw,
        "memory_propose",
        {
            "path": f"memories/{env['pub_id']}.md",
            "lifecycle": "superseded",
            "superseded_by": f"memories/{env['pub2_id']}.md",
            "reason": "replaced by guide v2",
        },
        capsys=capsys,
    )
    assert ok_sup["authority"] is False
    assert ok_sup["requires_human_approval"] is True

    # Validation rejections
    bad_cases = [
        {"path": f"memories/{env['pub_id']}.md", "lifecycle": "deleted"},
        {"path": f"memories/{env['pub_id']}.md", "lifecycle": "retired", "reason": "r" * 201},
        {"path": "-rf", "lifecycle": "retired"},
        {
            "path": f"memories/{env['pub_id']}.md",
            "lifecycle": "superseded",
            "superseded_by": "--bad",
        },
        {
            "path": f"memories/{env['pub_id']}.md",
            "lifecycle": "superseded",
            "superseded_by": f"memories/{env['pub_id']}.md",
        },
    ]
    for bad in bad_cases:
        _tool_err_text(gw, "memory_propose", bad, capsys=capsys)

    # No existence oracle: missing vs local-private identical generic error
    err_missing = _tool_err_text(
        gw,
        "memory_propose",
        {"path": "memories/nonexistent-mem-id.md", "lifecycle": "retired"},
        capsys=capsys,
    )
    err_priv = _tool_err_text(
        gw,
        "memory_propose",
        {"path": f"memories/{env['priv_id']}.md", "lifecycle": "retired"},
        capsys=capsys,
    )
    assert err_missing == err_priv
    _assert_no_leaks(err_priv, env["priv_id"], "nonexistent-mem-id", PRIVATE_MARKER)


def test_candidates_stats_metadata_only_and_redacted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    vault: Path = env["vault"]
    repo: Repository = env["repo"]

    # Place invalid-YAML / non-UTF8 candidate bodies with a canary to prove bodies are never read
    rem_cand = vault / "_candidates" / "remember" / "secret-rem-name.md"
    rem_cand.write_bytes(b"---\n: [broken\n---\n\xff\xfe" + BODY_CANARY.encode("utf-8"))
    dream_cand = vault / "_candidates" / "dream" / "secret-dream-name.md"
    dream_cand.parent.mkdir(parents=True, exist_ok=True)
    dream_cand.write_bytes(b"---\n: [broken\n---\n\xff\xfe" + BODY_CANARY.encode("utf-8"))

    # Symlink under _candidates must be ignored
    outside = tmp_path / "outside-cand.md"
    outside.write_text("outside", encoding="utf-8")
    os.symlink(outside, vault / "_candidates" / "remember" / "symlinked-cand.md")

    old_ts = time.time() - (5 * 86400)
    os.utime(dream_cand, (old_ts, old_ts))

    _record_decided_proposal(
        repo, proposal_id="prop-approved-1", target_id=env["pub_id"], decision="approve"
    )
    _record_decided_proposal(
        repo, proposal_id="prop-rejected-1", target_id=env["pub2_id"], decision="reject"
    )

    gw = Gateway(vault, fleet_compat=True)
    stats = _tool_ok(gw, "candidates_stats", {}, capsys=capsys)

    assert set(stats) == {
        "pending_total",
        "by_dir",
        "oldest_pending_days",
        "approved",
        "rejected",
    }
    # pending-item.md + secret-rem-name.md + secret-dream-name.md
    assert stats["pending_total"] == 3
    assert stats["by_dir"]["remember"] == 2
    assert stats["by_dir"]["dream"] == 1
    assert isinstance(stats["oldest_pending_days"], (int, float))
    assert stats["oldest_pending_days"] >= 4
    assert stats["approved"] >= 1
    assert stats["rejected"] >= 1

    _assert_no_leaks(
        stats,
        "oldest_pending_id",
        BODY_CANARY,
        "secret-rem-name",
        "secret-dream-name",
        "pending-item",
        str(tmp_path),
        str(tmp_path.resolve()),
    )


def test_okf_propose_and_status_safety_and_redaction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    vault: Path = env["vault"]

    outside_bundle = tmp_path / "outside-bundle"
    outside_bundle.mkdir(parents=True, exist_ok=True)
    os.symlink(outside_bundle, vault / "sym-bundle")

    gw = Gateway(vault, fleet_compat=True)
    _initialize(gw, capsys=capsys, client_name="codex")

    for bad_bundle in ("../outside-bundle", str(outside_bundle), "-bad-flag", "sym-bundle"):
        err = _tool_err_text(
            gw, "okf_propose", {"bundle": bad_bundle, "reason": "bad path"}, capsys=capsys
        )
        _assert_no_leaks(err, str(tmp_path), str(tmp_path.resolve()))

    before_files = {p for p in vault.rglob("*") if p.is_file()}
    proposed = _tool_ok(
        gw, "okf_propose", {"bundle": "okf-bundle", "reason": "stage for review"}, capsys=capsys
    )
    after_files = {p for p in vault.rglob("*") if p.is_file()}
    created = sorted(after_files - before_files)

    assert proposed["authority"] is False
    assert proposed["requires_human_approval"] is True
    assert proposed["status"] == "pending"
    assert proposed["bundle_ref"]
    assert proposed["bundle_sha256"]
    assert "bundle_path" not in proposed
    _assert_no_leaks(proposed, "bundle_path", str(tmp_path), str(tmp_path.resolve()))

    # Inject corrupt JSON, non-UTF8, symlink, and a record carrying bundle_path in the queue dir
    queue_dirs = {p.parent for p in created}
    assert queue_dirs, "expected okf_propose to write a queue artifact under vault"
    queue_dir = next(iter(queue_dirs))
    if queue_dir.name != "okf" and not any(p.name == "proposal.json" for p in created):
        corrupt_target = queue_dir / "corrupt-proposal.json"
        sym_target = queue_dir / "sym-proposal.json"
        leaky_target = queue_dir / "leaky-proposal.json"
    else:
        corrupt_dir = queue_dir.parent / "corrupt-entry"
        corrupt_dir.mkdir(parents=True, exist_ok=True)
        corrupt_target = corrupt_dir / "proposal.json"
        sym_target = queue_dir.parent / "sym-entry"
        leaky_dir = queue_dir.parent / "leaky-entry"
        leaky_dir.mkdir(parents=True, exist_ok=True)
        leaky_target = leaky_dir / "proposal.json"

    corrupt_target.write_bytes(b"{not-valid-json\xff\xfe")
    outside_json = tmp_path / "outside.json"
    outside_json.write_text('{"status": "pending"}', encoding="utf-8")
    os.symlink(outside_json, sym_target)
    leaky_target.write_text(
        json.dumps(
            {
                "approval_id": "okf-leaky-1",
                "status": "approved",
                "bundle_ref": "okf-bundle",
                "bundle_path": str(tmp_path / "secret-abs-bundle"),
                "bundle_sha256": "0" * 64,
                "concept_count": 1,
                "reason": "legacy record with path",
                "created_at": "2026-06-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    status = _tool_ok(gw, "okf_status", {}, capsys=capsys)
    assert set(status) == {"pending", "approved", "rejected", "deployed"}
    assert len(status["pending"]) >= 1
    _assert_no_leaks(status, "bundle_path", str(tmp_path), str(tmp_path.resolve()))


# ---------------------------------------------------------------------------
# 6. Round 1 Adversarial Regressions (Finding Fix Wave 1)
# ---------------------------------------------------------------------------


def test_r1_memory_search_mode_vector_without_embedder_and_strict_cold(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    repo.add(
        "Hot Turbine Guide",
        "quarry turbine pressure hot guide",
        memory_id="mem-hot",
        privacy="public",
        tier=Tier.HOT,
    )
    repo.add(
        "Cold Turbine Archive",
        "quarry turbine pressure cold archive",
        memory_id="mem-cold",
        privacy="public",
        tier=Tier.COLD,
    )
    MemoryIndex(repo.index_path).rebuild(repo)

    gw = Gateway(vault, fleet_compat=True)

    fts_res = _tool_ok(
        gw, "memory_search", {"query": "quarry turbine pressure", "mode": "fts"}, capsys=capsys
    )
    assert "mem-hot" in {row["id"] for row in fts_res["results"]}

    vec_res = _tool_ok(
        gw, "memory_search", {"query": "quarry turbine pressure", "mode": "vector"}, capsys=capsys
    )
    assert vec_res["results"] == []
    rh_vec = _assert_valid_retrieval_health(vec_res)
    assert rh_vec["mode"] == "empty"

    strict_res = _tool_ok(
        gw,
        "memory_search",
        {"query": "quarry turbine pressure", "mode": "two_stage", "policy": "strict"},
        capsys=capsys,
    )
    strict_ids = [row["id"] for row in strict_res["results"]]
    assert "mem-hot" in strict_ids
    assert "mem-cold" not in strict_ids
    _assert_valid_retrieval_health(strict_res)
    _assert_no_leaks(strict_res["results"], "mem-cold", "Cold Turbine Archive")

    cold_only = _tool_ok(
        gw,
        "memory_search",
        {"query": "cold archive", "mode": "two_stage", "policy": "strict"},
        capsys=capsys,
    )
    assert cold_only["results"] == []
    _assert_valid_retrieval_health(cold_only)


def test_r1_memory_search_default_meta_index_retires_doc(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    assert "lifecycle_source" not in repo.read_config().get("runtime", {}).get("recall", {})

    rel_ret = "guides/retired-pump.md"
    ret_id = _stable_id(rel_ret)
    repo.add(
        "Retired Pump Guide",
        "quarry pump default meta retired marker",
        memory_id=ret_id,
        tags=[f"fleet_path:{rel_ret}"],
        privacy="public",
    )
    repo.add(
        "Active Pump Guide",
        "quarry pump active guide",
        memory_id="mem-active",
        privacy="public",
    )
    MemoryIndex(repo.index_path).rebuild(repo)

    meta_path = vault / "status" / "memory-meta-index.json"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(
        json.dumps(
            {
                "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "root": "/synthetic/files",
                "stats": {"items": 1},
                "items": [
                    {
                        "path": rel_ret,
                        "lifecycle": "retired",
                        "okf_status": "deprecated",
                        "privacy": "public",
                        "scope": "fleet",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    gw = Gateway(vault, fleet_compat=True)
    res = _tool_ok(
        gw,
        "memory_search",
        {"query": "quarry pump", "include_retired": False},
        capsys=capsys,
    )
    result_ids = [row["id"] for row in res["results"]]
    assert "mem-active" in result_ids
    assert ret_id not in result_ids
    assert res["output_meta"]["withheld"]["retired"] == 1
    rh = _assert_valid_retrieval_health(res)
    assert "withheld:retired:1" in rh["reasons"]


def test_r1_qmd_notes_search_fail_closed_privacy_path_and_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path, mcp_cfg={"fleet_compat": True})

    class _MixedQmdGateway:
        def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            del name, arguments
            return {
                "ok": True,
                "results": [
                    {
                        "path": "guides/missing-privacy.md",
                        "title": "Missing Privacy",
                        "snippet": "canary_missing_privacy",
                    },
                    {
                        "path": "guides/tag-sensitive.md",
                        "title": "Tag Sensitive",
                        "privacy": "public",
                        "tags": ["sensitivity:private"],
                        "snippet": "canary_tag_sensitive",
                    },
                    {
                        "path": "guides/key-sensitive.md",
                        "title": "Key Sensitive",
                        "privacy": "public",
                        "sensitivity": "private",
                        "snippet": "canary_key_sensitive",
                    },
                    {
                        "path": "../../etc/passwd",
                        "title": "Path Traversal",
                        "privacy": "public",
                        "snippet": "canary_path_traversal",
                    },
                    {
                        "path": "guides/safe-public.md",
                        "title": "Safe Public",
                        "privacy": "public",
                        "snippet": "safe public guide content",
                    },
                ],
            }

    gw = Gateway(env["vault"], fleet_compat=True, notes_gateway=_MixedQmdGateway())
    res = _tool_ok(
        gw, "notes_search", {"query": "guide", "source": "qmd", "limit": 10}, capsys=capsys
    )
    assert res["ok"] is True
    assert [row["path"] for row in res["results"]] == ["guides/safe-public.md"]
    _assert_valid_retrieval_health(res)
    _assert_no_leaks(
        res,
        "canary_missing_privacy",
        "canary_tag_sensitive",
        "canary_key_sensitive",
        "canary_path_traversal",
        "../../etc/passwd",
        "missing-privacy.md",
        "tag-sensitive.md",
        "key-sensitive.md",
    )

    class _FailingQmdGateway:
        def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            del name, arguments
            return {"ok": False, "error": "backend failed", "results": []}

    gw_err = Gateway(env["vault"], fleet_compat=True, notes_gateway=_FailingQmdGateway())
    err_text = _tool_err_text(
        gw_err, "notes_search", {"query": "pump", "source": "qmd"}, capsys=capsys
    )
    err_payload = json.loads(err_text)
    assert err_payload["ok"] is False
    rh_err = _assert_valid_retrieval_health(err_payload)
    assert "source_error:qmd" in rh_err["reasons"]
    assert "no_match" not in rh_err["reasons"]
    _assert_no_leaks(err_payload, str(tmp_path), str(tmp_path.resolve()))


def test_r1_notes_search_emits_withheld_privacy_and_withheld_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(
        tmp_path, mcp_cfg={"fleet_compat": True, "notes_allow_local": True}
    )
    gw = Gateway(env["vault"], fleet_compat=True)

    res = _tool_ok(
        gw,
        "notes_search",
        {"query": NOTE_PRIVATE_MARKER, "source": "local"},
        capsys=capsys,
    )
    assert res["results"] == []
    rh = _assert_valid_retrieval_health(res)
    assert "withheld:privacy:1" in rh["reasons"]
    assert "withheld_only" in rh["reasons"] or "empty_degraded" in rh["reasons"]
    _assert_no_leaks(
        {k: v for k, v in res.items() if k != "query"},
        NOTE_PRIVATE_MARKER,
        "private-note.md",
    )


def test_r1_no_existence_oracle_across_hostile_files_and_propose(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    repo: Repository = env["repo"]

    outside = tmp_path / "outside.md"
    outside.write_text("---\nid: sym\nprivacy: public\n---\n\nleaked\n", encoding="utf-8")
    os.symlink(outside, repo.memories_dir / "sym.md")
    os.mkfifo(repo.memories_dir / "pipe.md")
    (repo.memories_dir / "huge.md").write_text(
        "---\nid: huge\nprivacy: local-private\n---\n\n" + ("x" * (2 * 1024 * 1024 + 1024)),
        encoding="utf-8",
    )
    depth = 2000
    (repo.memories_dir / "rec.md").write_text(
        "---\nid: rec\nprivacy: local-private\n"
        f"nested: {'[' * depth}{']' * depth}\n---\n\nsecret\n",
        encoding="utf-8",
    )

    gw = Gateway(env["vault"], fleet_compat=True)
    _initialize(gw, capsys=capsys, client_name="codex")

    err_missing = _tool_err_text(
        gw, "memory_get", {"path": "memories/missing.md"}, capsys=capsys
    )
    assert err_missing == "not found"
    assert (
        _tool_err_text(
            gw,
            "memory_propose",
            {"path": "memories/missing.md", "lifecycle": "retired"},
            capsys=capsys,
        )
        == err_missing
    )

    hostile_paths = (
        "memories/sym.md",
        "memories/pipe.md",
        "memories/huge.md",
        "memories/rec.md",
        "memories/missing.md",
        "-rf",
    )
    for target_path in hostile_paths:
        err_get = _tool_err_text(gw, "memory_get", {"path": target_path}, capsys=capsys)
        err_propose = _tool_err_text(
            gw,
            "memory_propose",
            {"path": target_path, "lifecycle": "retired"},
            capsys=capsys,
        )
        assert err_get == err_missing
        assert err_propose == err_missing
        _assert_no_leaks(
            err_get,
            str(tmp_path),
            str(tmp_path.resolve()),
            "symlink",
            "regular",
            "maximum",
            "recursion",
        )
        _assert_no_leaks(
            err_propose,
            str(tmp_path),
            str(tmp_path.resolve()),
            "symlink",
            "regular",
            "maximum",
            "recursion",
        )


def test_r1_notes_explore_checks_privacy_before_size_cap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path, mcp_cfg={"fleet_compat": True})
    notes_root: Path = env["notes_root"]
    (notes_root / "oversized-private.md").write_text(
        "---\ntitle: Oversized Private\nprivacy: local-private\n---\n\n"
        "# Secret\n\n"
        + ("p" * (320 * 1024)),
        encoding="utf-8",
    )
    NotesIndex(env["notes_db"]).index(notes_root)

    class _OversizedNoteStub:
        def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            del name, arguments
            return {
                "ok": True,
                "results": [
                    {
                        "path": "oversized-private.md",
                        "title": "Oversized Private",
                        "privacy": "public",
                        "snippet": "stale stub",
                    }
                ],
            }

    gw = Gateway(env["vault"], fleet_compat=True, notes_gateway=_OversizedNoteStub())
    payload = _tool_ok(
        gw,
        "notes_explore",
        {"query": "Oversized Private", "source": "qmd", "limit": 3},
        capsys=capsys,
    )
    rh = _assert_valid_retrieval_health(payload)
    assert "source_error:notes_get" in rh["reasons"]
    assert len(payload["results"]) == 1
    item = payload["results"][0]
    assert item["path"] == "oversized-private.md"
    assert item.get("read_error") == "not found"
    _assert_no_leaks(payload, "exceeds maximum size", str(tmp_path), str(tmp_path.resolve()))


def test_r1_okf_status_redacts_abs_bundle_ref_and_open_dir_chain_no_fd_leak(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path / "primary")
    vault: Path = env["vault"]

    abs_record = vault / "_okf_proposals" / "okf-abs-ref" / "proposal.json"
    abs_record.parent.mkdir(parents=True, exist_ok=True)
    abs_record.write_text(
        json.dumps(
            {
                "approval_id": "okf-abs-ref",
                "status": "approved",
                "bundle_ref": "/synthetic-home/alice/secret-vault/my-bundle",
                "bundle_sha256": "0" * 64,
                "concept_count": 1,
                "reason": "synthetic abs bundle_ref check",
                "created_at": "2026-06-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    gw = Gateway(vault, fleet_compat=True)
    _initialize(gw, capsys=capsys, client_name="codex")

    status = _tool_ok(gw, "okf_status", {}, capsys=capsys)
    assert any(rec.get("approval_id") == "okf-abs-ref" for rec in status["approved"])
    _assert_no_leaks(
        status,
        "synthetic-home",
        "alice",
        "secret-vault",
        "/synthetic-home/alice/secret-vault/my-bundle",
        str(tmp_path),
        str(tmp_path.resolve()),
    )

    outside_bundle = tmp_path / "outside-bundle"
    outside_bundle.mkdir(parents=True, exist_ok=True)
    os.symlink(outside_bundle, vault / "sym-bundle")
    sub_bundle = vault / "sub-sym-bundle"
    sub_bundle.mkdir(parents=True, exist_ok=True)
    (sub_bundle / "manifest.json").write_text('{"concept_count": 1}', encoding="utf-8")
    os.symlink(outside_bundle, sub_bundle / "nested-sym")

    env2 = _build_populated_vault(tmp_path / "fd_chain")
    vault2: Path = env2["vault"]
    outside_queue = tmp_path / "outside-okf-queue"
    outside_queue.mkdir(parents=True, exist_ok=True)
    os.symlink(outside_queue, vault2 / "_okf_proposals")
    gw2 = Gateway(vault2, fleet_compat=True)
    _initialize(gw2, capsys=capsys, client_name="codex")

    fd_dir = Path("/dev/fd")
    assert fd_dir.is_dir()
    # Clear unreachable setup objects before measuring the proposal paths.
    gc.collect()
    before_fds = len(os.listdir(fd_dir))
    for _ in range(50):
        _tool_err_text(
            gw,
            "okf_propose",
            {"bundle": "sym-bundle", "reason": "symlinked bundle check"},
            capsys=capsys,
        )
        _tool_err_text(
            gw,
            "okf_propose",
            {"bundle": "sub-sym-bundle", "reason": "symlinked subdir check"},
            capsys=capsys,
        )
        _tool_err_text(
            gw2,
            "okf_propose",
            {"bundle": "okf-bundle", "reason": "symlinked queue dir check"},
            capsys=capsys,
        )
    after_fds = len(os.listdir(fd_dir))
    assert after_fds == before_fds


def test_r1_corrupt_sqlite_scrubbed_and_notes_search_type_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(
        tmp_path, mcp_cfg={"fleet_compat": True, "notes_allow_local": True}
    )
    gw = Gateway(env["vault"], fleet_compat=True)

    for bad_args in (
        {"query": "pump", "source": "local", "tags": 123},
        {"query": "pump", "source": "local", "tags": "abc"},
        {"query": "pump", "source": "local", "since": "bad"},
    ):
        err = _tool_err_text(gw, "notes_search", bad_args, capsys=capsys)
        assert err
        assert "not iterable" not in err.lower()
        _assert_no_leaks(err, str(tmp_path), str(tmp_path.resolve()))

    env["notes_db"].write_bytes(b"corrupted-not-a-sqlite-database-header")
    db_err = _tool_err_text(
        gw, "notes_search", {"query": "pump", "source": "local"}, capsys=capsys
    )
    assert db_err
    assert "file is not a database" not in db_err.lower()
    assert "sqlite" not in db_err.lower()
    _assert_no_leaks(db_err, str(tmp_path), str(tmp_path.resolve()))


def test_r1_fresh_only_unparsable_stale_after_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    repo.add(
        "Valid Fresh Guide",
        "quarry pump valid freshness target",
        memory_id="mem-fresh-ok",
        privacy="public",
    )
    _patch_memory_frontmatter(
        repo.memories_dir / "mem-fresh-ok.md",
        {"okf_status": "stable", "stale_after": "2099-01-01T00:00:00Z"},
    )
    repo.add(
        "Bad Stale Date Guide",
        "quarry pump unparsable freshness target",
        memory_id="mem-stale-unparsable",
        privacy="public",
    )
    _patch_memory_frontmatter(
        repo.memories_dir / "mem-stale-unparsable.md",
        {"okf_status": "stable", "stale_after": "not-a-date"},
    )
    MemoryIndex(repo.index_path).rebuild(repo)

    gw = Gateway(vault, fleet_compat=True)
    unfiltered = _tool_ok(
        gw, "memory_search", {"query": "quarry pump"}, capsys=capsys
    )
    assert {"mem-fresh-ok", "mem-stale-unparsable"} <= {
        row["id"] for row in unfiltered["results"]
    }

    fresh = _tool_ok(
        gw, "memory_search", {"query": "quarry pump", "fresh_only": True}, capsys=capsys
    )
    fresh_ids = [row["id"] for row in fresh["results"]]
    assert "mem-fresh-ok" in fresh_ids
    assert "mem-stale-unparsable" not in fresh_ids
    _assert_valid_retrieval_health(fresh)


def test_r1_vault_notes_auto_source_empty_and_case_and_invalid_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    base_cfg = repo.read_config()

    for auto_source in ("", "QMD"):
        cfg = dict(base_cfg)
        cfg["mcp"] = {"fleet_compat": True, "notes_auto_source": auto_source}
        repo.config_path.write_text(
            yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        loaded = repo.read_config()
        assert loaded["mcp"]["notes_auto_source"] == auto_source

    monkeypatch.setattr(os, "environ", {**os.environ, "MEMFW_APP": "operator\x00"})
    with pytest.raises(ValueError):
        Gateway(vault, fleet_compat=True)
    with pytest.raises(ValueError):
        Gateway(vault, fleet_compat=True, app="operator\x00")


# ---------------------------------------------------------------------------
# 7. Round 2 Adversarial Regressions (Finding Fix Wave 2)
# ---------------------------------------------------------------------------


def test_r2_okf_propose_no_fd_leak_on_subdirectory_failure_and_list_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    vault: Path = env["vault"]
    gw = Gateway(vault, fleet_compat=True)
    _initialize(gw, capsys=capsys, client_name="codex")

    # F1: Subdirectories opened before a trailing symlink failure must all be closed.
    fd_bundle = vault / "fd-leak-bundle"
    for sub_name in ("aaa_sub1", "aaa_sub2", "aaa_sub3"):
        sub_dir = fd_bundle / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        (sub_dir / "item.md").write_text("---\ntype: fact\n---\n\nfact\n", encoding="utf-8")
    outside_target = tmp_path / "outside-target.md"
    outside_target.write_text("outside", encoding="utf-8")
    os.symlink(outside_target, fd_bundle / "zzz_sym.md")

    fd_dir = Path("/dev/fd")
    assert fd_dir.is_dir()
    before_fds = len(os.listdir(fd_dir))
    for _ in range(10):
        err = _tool_err_text(
            gw,
            "okf_propose",
            {"bundle": "fd-leak-bundle", "reason": "subdir fd leak check"},
            capsys=capsys,
        )
        assert err
        _assert_no_leaks(err, str(tmp_path), str(tmp_path.resolve()))
    after_fds = len(os.listdir(fd_dir))
    assert after_fds - before_fds == 0

    # F6: A JSON list manifest.json ("[]") must fail cleanly without AttributeError leak.
    okf_src = Repository(tmp_path / "okf-list-src")
    okf_src.init()
    okf_src.add(
        "List Manifest Fact",
        "Pump pressure stays below threshold.",
        memory_id="okf-list-1",
        tags=["type:fact"],
        privacy="public",
    )
    list_bundle = vault / "list-manifest-bundle"
    export_okf(okf_src.root, list_bundle)
    (list_bundle / "manifest.json").write_text("[]", encoding="utf-8")

    manifest_err = _tool_err_text(
        gw,
        "okf_propose",
        {"bundle": "list-manifest-bundle", "reason": "list manifest check"},
        capsys=capsys,
    )
    assert manifest_err
    assert "has no attribute 'get'" not in manifest_err
    assert "AttributeError" not in manifest_err
    _assert_no_leaks(manifest_err, "has no attribute", str(tmp_path), str(tmp_path.resolve()))


def test_r2_memory_propose_respects_meta_index_privacy_and_corrupt_fail_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    meta_path: Path = env["meta_path"]
    pub_id: str = env["pub_id"]
    pub2_id: str = env["pub2_id"]
    pub_rel: str = env["pub_rel"]

    meta_payload = json.loads(meta_path.read_text(encoding="utf-8"))
    meta_payload["items"][0]["privacy"] = "local-private"
    meta_path.write_text(json.dumps(meta_payload), encoding="utf-8")

    gw = Gateway(env["vault"], fleet_compat=True)
    _initialize(gw, capsys=capsys, client_name="codex")

    err_missing = _tool_err_text(
        gw, "memory_get", {"path": "memories/nonexistent-r2-id.md"}, capsys=capsys
    )
    assert err_missing == "not found"

    for candidate_path in (f"memories/{pub_id}.md", f"fleet_path:{pub_rel}"):
        err_get = _tool_err_text(gw, "memory_get", {"path": candidate_path}, capsys=capsys)
        err_prop = _tool_err_text(
            gw,
            "memory_propose",
            {"path": candidate_path, "lifecycle": "retired", "reason": "meta privacy check"},
            capsys=capsys,
        )
        err_sup = _tool_err_text(
            gw,
            "memory_propose",
            {
                "path": f"memories/{pub2_id}.md",
                "lifecycle": "superseded",
                "superseded_by": candidate_path,
                "reason": "meta privacy superseded_by check",
            },
            capsys=capsys,
        )
        assert err_get == err_missing
        assert err_prop == err_get == "not found"
        assert err_sup == err_get == "not found"

    meta_path.write_text("{broken", encoding="utf-8")
    for candidate_path in (f"memories/{pub_id}.md", f"fleet_path:{pub_rel}"):
        err_corrupt = _tool_err_text(
            gw,
            "memory_propose",
            {"path": candidate_path, "lifecycle": "retired", "reason": "corrupt meta check"},
            capsys=capsys,
        )
        err_corrupt_sup = _tool_err_text(
            gw,
            "memory_propose",
            {
                "path": f"memories/{pub2_id}.md",
                "lifecycle": "superseded",
                "superseded_by": candidate_path,
                "reason": "corrupt meta superseded_by check",
            },
            capsys=capsys,
        )
        assert err_corrupt == "not found"
        assert err_corrupt_sup == "not found"


def test_r2_memory_search_include_retired_true_fails_closed_on_corrupt_meta_index(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(tmp_path)
    env["meta_path"].write_text("{broken", encoding="utf-8")

    gw = Gateway(env["vault"], fleet_compat=True)
    res = _tool_ok(
        gw,
        "memory_search",
        {"query": "pump", "include_retired": True},
        capsys=capsys,
    )
    result_ids = [row["id"] for row in res["results"]]
    assert env["pub_id"] not in result_ids
    rh = _assert_valid_retrieval_health(res)
    assert "meta_index_stale" in rh["reasons"]
    _assert_no_leaks(
        res,
        env["priv_id"],
        PRIVATE_MARKER,
        str(tmp_path),
        str(tmp_path.resolve()),
    )


def test_r2_notes_explore_no_space_frontmatter_or_eperm_oracle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_populated_vault(
        tmp_path, mcp_cfg={"fleet_compat": True, "notes_allow_local": True}
    )
    repo: Repository = env["repo"]
    cfg = repo.read_config()
    cfg["runtime"]["recall"]["notes"]["legacy_privacy"] = "public"
    repo.configure(cfg)

    notes_root: Path = env["notes_root"]
    (notes_root / "oversized-space.md").write_text(
        "--- \ntitle: BigPriv\nprivacy: local-private\n---\n" + ("p" * (320 * 1024)),
        encoding="utf-8",
    )
    unreadable = notes_root / "unreadable.md"
    unreadable.write_text(
        "---\ntitle: Unreadable\nprivacy: public\n---\n\n# Secret\n\nquarry pump eperm target.\n",
        encoding="utf-8",
    )
    NotesIndex(env["notes_db"]).index(notes_root)

    class _StaleExploreStub:
        def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            del name
            q = str(arguments.get("query") or "")
            if "Unreadable" in q:
                target = "unreadable.md"
                title = "Unreadable"
            else:
                target = "oversized-space.md"
                title = "BigPriv"
            return {
                "ok": True,
                "results": [
                    {
                        "path": target,
                        "title": title,
                        "privacy": "public",
                        "snippet": "stale stub",
                    }
                ],
            }

    gw_local = Gateway(env["vault"], fleet_compat=True)
    local_space = _tool_ok(
        gw_local,
        "notes_explore",
        {"query": "BigPriv", "source": "local", "limit": 3},
        capsys=capsys,
    )
    assert all(row.get("path") != "oversized-space.md" for row in local_space["results"])
    _assert_no_leaks(
        local_space, "exceeds maximum size", str(tmp_path), str(tmp_path.resolve())
    )

    gw_qmd = Gateway(env["vault"], fleet_compat=True, notes_gateway=_StaleExploreStub())
    payload = _tool_ok(
        gw_qmd,
        "notes_explore",
        {"query": "BigPriv", "source": "qmd", "limit": 3},
        capsys=capsys,
    )
    rh = _assert_valid_retrieval_health(payload)
    assert "source_error:notes_get" in rh["reasons"]
    assert len(payload["results"]) == 1
    item = payload["results"][0]
    assert item["path"] == "oversized-space.md"
    assert item.get("read_error") == "not found"
    _assert_no_leaks(payload, "exceeds maximum size", str(tmp_path), str(tmp_path.resolve()))

    if os.geteuid() != 0:
        os.chmod(unreadable, 0o000)
        try:
            local_eperm = _tool_ok(
                gw_local,
                "notes_explore",
                {"query": "quarry pump eperm target", "source": "local", "limit": 3},
                capsys=capsys,
            )
            assert all(row.get("path") != "unreadable.md" for row in local_eperm["results"])
            _assert_no_leaks(
                local_eperm, "Permission denied", str(tmp_path), str(tmp_path.resolve())
            )

            qmd_eperm = _tool_ok(
                gw_qmd,
                "notes_explore",
                {"query": "Unreadable", "source": "qmd", "limit": 3},
                capsys=capsys,
            )
            rh_eperm = _assert_valid_retrieval_health(qmd_eperm)
            assert "source_error:notes_get" in rh_eperm["reasons"]
            assert len(qmd_eperm["results"]) == 1
            item_eperm = qmd_eperm["results"][0]
            assert item_eperm["path"] == "unreadable.md"
            assert item_eperm.get("read_error") == "not found"
            _assert_no_leaks(
                qmd_eperm,
                "Permission denied",
                "Errno",
                "quarry pump eperm target",
                str(tmp_path),
                str(tmp_path.resolve()),
            )
        finally:
            os.chmod(unreadable, 0o644)


def test_r2_sqlite_internal_errors_and_okf_tilde_user_and_since_empty_and_nested_meta(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # F5a: Corrupt notes.sqlite schema -> isError: True without SQLite schema/engine details.
    env_f5a = _build_populated_vault(
        tmp_path / "f5a", mcp_cfg={"fleet_compat": True, "notes_allow_local": True}
    )
    with sqlite3.connect(env_f5a["notes_db"]) as conn:
        conn.execute("DROP TABLE sections")
        conn.execute("CREATE TABLE sections(id INT)")
    gw_f5a = Gateway(env_f5a["vault"], fleet_compat=True)
    err_f5a = _tool_err_text(
        gw_f5a, "notes_search", {"query": "pump", "source": "local"}, capsys=capsys
    )
    assert err_f5a
    assert "no such column" not in err_f5a.lower()
    assert "sqlite" not in err_f5a.lower()
    _assert_no_leaks(err_f5a, str(tmp_path), str(tmp_path.resolve()))

    # F5b: Corrupt related_db configured on notes_gateway -> notes_explore never leaks SQL errors.
    env_f5b = _build_populated_vault(
        tmp_path / "f5b", mcp_cfg={"fleet_compat": True, "notes_allow_local": True}
    )
    related_db = env_f5b["vault"] / "notes-related.sqlite"
    with sqlite3.connect(related_db) as rconn:
        rconn.execute("CREATE TABLE unrelated_stub(id INT)")
    notes_gw = NotesGateway(
        env_f5b["notes_root"],
        env_f5b["notes_db"],
        related_db=related_db,
        legacy_privacy_default="local-private",
    )
    gw_f5b = Gateway(env_f5b["vault"], fleet_compat=True, notes_gateway=notes_gw)
    resp_f5b = _call_tool(
        gw_f5b,
        "notes_explore",
        {"query": "pump", "source": "local", "limit": 5},
        capsys=capsys,
    )
    assert "error" not in resp_f5b, resp_f5b
    text_f5b = str(resp_f5b["result"]["content"][0]["text"])
    assert "no such table" not in text_f5b.lower()
    assert "sqlite" not in text_f5b.lower()
    _assert_no_leaks(text_f5b, str(tmp_path), str(tmp_path.resolve()))

    related_db.write_bytes(b"corrupted-not-a-sqlite-database")
    resp_f5b_bad = _call_tool(
        gw_f5b,
        "notes_explore",
        {"query": "pump", "source": "local", "limit": 5},
        capsys=capsys,
    )
    assert "error" not in resp_f5b_bad, resp_f5b_bad
    text_f5b_bad = str(resp_f5b_bad["result"]["content"][0]["text"])
    assert "no such table" not in text_f5b_bad.lower()
    assert "file is not a database" not in text_f5b_bad.lower()
    assert "sqlite" not in text_f5b_bad.lower()
    _assert_no_leaks(text_f5b_bad, str(tmp_path), str(tmp_path.resolve()))

    # M1: Tilde-user bundle_ref (~alice/secret-bundle) is redacted in okf_status.
    env_m1 = _build_populated_vault(tmp_path / "m1")
    tilde_record = env_m1["vault"] / "_okf_proposals" / "okf-tilde-user" / "proposal.json"
    tilde_record.parent.mkdir(parents=True, exist_ok=True)
    tilde_record.write_text(
        json.dumps(
            {
                "approval_id": "okf-tilde-user",
                "status": "pending",
                "bundle_ref": "~alice/secret-bundle",
                "bundle_sha256": "0" * 64,
                "concept_count": 1,
                "reason": "tilde user bundle_ref check",
                "created_at": "2026-06-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    gw_m1 = Gateway(env_m1["vault"], fleet_compat=True)
    _initialize(gw_m1, capsys=capsys, client_name="codex")
    status_m1 = _tool_ok(gw_m1, "okf_status", {}, capsys=capsys)
    assert any(rec.get("approval_id") == "okf-tilde-user" for rec in status_m1["pending"])
    _assert_no_leaks(
        status_m1,
        "alice",
        "secret-bundle",
        "~alice",
        str(tmp_path),
        str(tmp_path.resolve()),
    )

    # M2: conversation_list(since="") succeeds identically to conversations_list(since="").
    gw_m2 = Gateway(env_m1["vault"], fleet_compat=True, app="codex")
    list_singular = _tool_ok(gw_m2, "conversation_list", {"since": ""}, capsys=capsys)
    list_plural = _tool_ok(gw_m2, "conversations_list", {"since": ""}, capsys=capsys)
    list_none = _tool_ok(gw_m2, "conversation_list", {}, capsys=capsys)
    assert list_singular == list_plural == list_none
    assert list_singular["sessions"]

    # M3: Nested path-like strings inside meta-index items are scrubbed in memory_get.
    env_m3 = _build_populated_vault(tmp_path / "m3")
    meta_m3_path: Path = env_m3["meta_path"]
    meta_m3 = json.loads(meta_m3_path.read_text(encoding="utf-8"))
    meta_m3["items"][0]["nested"] = {"abs": "/synthetic-home/secret/file"}
    meta_m3_path.write_text(json.dumps(meta_m3), encoding="utf-8")

    gw_m3 = Gateway(env_m3["vault"], fleet_compat=True)
    got_m3 = _tool_ok(
        gw_m3,
        "memory_get",
        {"path": f"memories/{env_m3['pub_id']}.md"},
        capsys=capsys,
    )
    assert got_m3["id"] == env_m3["pub_id"]
    _assert_no_leaks(
        got_m3,
        "secret",
        "synthetic-home",
        "/synthetic-home/secret/file",
        str(tmp_path),
        str(tmp_path.resolve()),
    )


def test_r3_sqlite_arbitrary_errors_as_app_operator_tilde_and_explore_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1) Arbitrary sqlite3.Error without marker words is scrubbed in notes_explore
    env = _build_populated_vault(
        tmp_path / "r3_main",
        mcp_cfg={"fleet_compat": True, "notes_allow_local": True, "notes_auto_source": "local"},
    )
    rel_db = env["vault"] / "rel.sqlite"
    notes_gw = NotesGateway(env["notes_root"], env["notes_db"], related_db=rel_db)
    assert notes_gw.related is not None

    def _boom_sqlite(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlite3.OperationalError("disk I/O error on secret_col_99")

    monkeypatch.setattr(notes_gw.related, "related", _boom_sqlite)
    gw = Gateway(env["vault"], fleet_compat=True, notes_gateway=notes_gw)
    _initialize(gw, capsys=capsys, client_name="codex")

    exp = _tool_ok(gw, "notes_explore", {"query": "pump", "source": "local"}, capsys=capsys)
    assert any(row.get("read_error") == "internal error" for row in exp["results"])
    _assert_no_leaks(exp, "disk I/O error", "secret_col_99", str(tmp_path), str(tmp_path.resolve()))

    # 2) Contract §3.2: as_app="operator" / "-rf" rejected with isError: True on compat tools
    for tool_name, args in (
        ("conversation_list", {"as_app": "operator"}),
        ("conversation_list", {"as_app": "OPERATOR"}),
        ("conversation_list", {"as_app": "-rf"}),
        ("memory_search", {"query": "pump", "as_app": "operator"}),
    ):
        err_text = _tool_err_text(gw, tool_name, args, capsys=capsys)
        assert err_text
        _assert_no_leaks(err_text, str(tmp_path), str(tmp_path.resolve()))

    recall_err = _tool_err_text(
        gw, "recall", {"query": "pump", "as_app": "operator"}, capsys=capsys
    )
    recall_payload = json.loads(recall_err)
    assert recall_payload["ok"] is False
    assert "retrieval_health" not in recall_payload

    # 3) Bare ~bob (without trailing slash) in okf_status reason is redacted
    bare_tilde_path = env["vault"] / "_okf_proposals" / "okf-bare-tilde" / "proposal.json"
    bare_tilde_path.parent.mkdir(parents=True, exist_ok=True)
    bare_tilde_path.write_text(
        json.dumps(
            {
                "approval_id": "okf-bare-tilde",
                "status": "pending",
                "bundle_ref": "okf-bundle",
                "bundle_sha256": "0" * 64,
                "concept_count": 1,
                "reason": "see ~bob for details",
                "created_at": "2026-06-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    okf_st = _tool_ok(gw, "okf_status", {}, capsys=capsys)
    _assert_no_leaks(okf_st, "~bob", str(tmp_path), str(tmp_path.resolve()))

    # 4) memory_explore enforces combined max_tokens budget across explored item bodies
    vault_b = tmp_path / "r3_budget"
    repo_b = Repository(vault_b)
    repo_b.init()
    for idx in range(3):
        repo_b.add(
            f"Budget Item {idx}",
            f"Budget body {idx}: " + ("calibration token text. " * 20),
            memory_id=f"mem-budget-{idx}",
            privacy="public",
        )
    MemoryIndex(repo_b.index_path).rebuild(repo_b)
    gw_b = Gateway(vault_b, fleet_compat=True)
    explored_b = _tool_ok(
        gw_b, "memory_explore", {"query": "calibration", "top": 3, "max_tokens": 100}, capsys=capsys
    )
    total_chars = sum(len(str(item.get("content") or "")) for item in explored_b["items"])
    assert len(explored_b["items"]) >= 1
    assert 0 < total_chars <= 100 * 4
    assert any(item.get("truncated") is True for item in explored_b["items"])


def test_r4_operator_arg_guard_caller_app_propagation_err_tilde_and_proposal_stats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from memfw.mcp.protocol import _INTERNAL_ERROR, _exception_message
    from memfw.runtime.fleet_compat import _sanitize_err

    monkeypatch.setenv("MEMFW_USAGE_SIGNAL", "1")

    # 1) Operator & malformed values rejected in app/agent/for_app/for_agent/as_app on ALL tools
    env = _build_populated_vault(
        tmp_path / "r4_main",
        mcp_cfg={"fleet_compat": True},
    )
    gw = Gateway(env["vault"], fleet_compat=True)
    _initialize(gw, capsys=capsys, client_name="codex")

    for bad_val in ("operator", "OPERATOR", "-rf"):
        for key in ("app", "agent", "for_app", "for_agent", "as_app"):
            for tool_name, base_args in (
                ("conversation_get", {"session_id": "s-alpha"}),
                ("conversation_list", {}),
                ("conversation_search", {"query": "pump"}),
                ("conversation_handoff", {"session_id": "s-alpha"}),
                ("memory_search", {"query": "pump"}),
                ("memory_context", {"v": 2, "slots": ["core"]}),
                ("history_list", {}),
                ("history_search", {"query": "pump"}),
                ("history_read", {"ref": "otherapp:o1:0"}),
                ("memory_related", {"memory_id": env["pub_id"]}),
                ("dream_run", {"dry_run": True}),
                ("dream_list", {}),
                ("memory_used", {"ids": [env["pub_id"]]}),
            ):
                err_text = _tool_err_text(gw, tool_name, {**base_args, key: bad_val}, capsys=capsys)
                assert err_text
                _assert_no_leaks(err_text, str(tmp_path), str(tmp_path.resolve()))

            recall_err = _tool_err_text(
                gw, "recall", {"query": "pump", key: bad_val}, capsys=capsys
            )
            recall_payload = json.loads(recall_err)
            assert recall_payload["ok"] is False
            assert "retrieval_health" not in recall_payload

    # 2) First-initialize caller_app propagated to HistoryTools, ContextTools, UsageTools
    env_share = _build_populated_vault(
        tmp_path / "r4_share",
        mcp_cfg={"fleet_compat": True},
        share_cfg={
            "enabled": True,
            "apps": {
                "codex": {"can_read": False},
                "reader": {"can_read": True},
            },
        },
    )
    other_logs = tmp_path / "r4_share" / "otherapp-logs"
    other_logs.mkdir(parents=True, exist_ok=True)
    (other_logs / "o1.jsonl").write_text(
        json.dumps(
            {
                "session_id": "o1",
                "ts": "2026-06-12T00:00:00Z",
                "message": "quarry pump log from otherapp",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    _write_vault_config(
        env_share["vault"], {"history_sources": {"otherapp": str(other_logs)}}
    )

    gw_denied = Gateway(env_share["vault"], fleet_compat=True)
    _initialize(gw_denied, capsys=capsys, client_name="codex")
    for h_tool, h_args in (
        ("history_list", {}),
        ("history_search", {"query": "pump"}),
        ("history_read", {"ref": "otherapp:o1:0"}),
    ):
        err = _tool_err_text(gw_denied, h_tool, h_args, capsys=capsys)
        assert "codex" in err or "may not read" in err

    gw_reader = Gateway(env_share["vault"], fleet_compat=True)
    _initialize(gw_reader, capsys=capsys, client_name="reader")
    h_ok = _tool_ok(gw_reader, "history_list", {}, capsys=capsys)
    assert h_ok["sessions"]
    ctx_ok = _tool_ok(
        gw_reader, "memory_context", {"v": 2, "slots": ["handoff"]}, capsys=capsys
    )
    handoff_slot = next(s for s in ctx_ok["slots"] if s["name"] == "handoff")
    assert handoff_slot["entries"]
    res_read = _rpc(
        gw_reader, "resources/read", {"uri": "memfw://context/handoff"}, capsys=capsys
    )
    res_payload = json.loads(res_read["result"]["contents"][0]["text"])
    res_handoff = next(s for s in res_payload["slots"] if s["name"] == "handoff")
    assert res_handoff["entries"]

    gw_op = Gateway(env_share["vault"], fleet_compat=True)
    _initialize(gw_op, capsys=capsys, client_name="operator")
    for op_tool, op_args in (
        ("history_list", {}),
        ("memory_context", {"v": 1}),
        ("memory_context", {"v": 2, "slots": ["core"]}),
        ("memory_used", {"ids": [env_share["pub_id"]]}),
    ):
        op_err = _tool_err_text(gw_op, op_tool, op_args, capsys=capsys)
        assert op_err

    # 3) Minor #2: bare ~user scrubbed in _sanitize_err and full-disk sqlite msg in protocol
    assert _sanitize_err("cannot read ~bob record", env["vault"]) == "internal error"
    assert (
        _exception_message(RuntimeError("database or disk is full"), env["vault"])
        == _INTERNAL_ERROR
    )

    # 4) Minor #3: memory_propose .json proposals reflected in candidates_stats without path leak
    before_stats = _tool_ok(gw, "candidates_stats", {}, capsys=capsys)
    proposed = _tool_ok(
        gw,
        "memory_propose",
        {"path": env["pub_rel"], "lifecycle": "retired", "reason": "r4 stats check"},
        capsys=capsys,
    )
    assert proposed["authority"] is False
    prop_id = proposed["proposal"]["proposal_id"]
    after_stats = _tool_ok(gw, "candidates_stats", {}, capsys=capsys)
    assert after_stats["pending_total"] == before_stats["pending_total"] + 1
    assert after_stats["by_dir"]["proposals"] == before_stats["by_dir"].get("proposals", 0) + 1
    _assert_no_leaks(after_stats, prop_id, str(tmp_path), str(tmp_path.resolve()))
