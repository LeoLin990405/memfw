"""Canon TDD tests for K3 P0-1 ``fleet-compat-contract-parity`` (rev 49).

Covers the five mechanical contract parity alignments on top of ``rehearsal/080``
(``342d2066``) without weakening any ``mcp-fleet-compat-v1`` security invariant:

1. ``memory_search`` compat rows carry vault-relative ``path`` (round-trippable
   into ``memory_get(path=...)``, zero host absolute path leakage) while keeping
   ``output_meta.withheld`` dict + ``withheld_total`` int and ``fleet_compat=False``
   byte-identical.
2. ``memory_get`` / ``memory_propose`` strip default (``fleet-memory/``,
   ``fleet-memory-legacy/``) and configurable (``mcp.legacy_path_prefixes``)
   collection prefixes and perform ``-`` <-> ``_`` filename fallback on exact
   miss only, preserving ``O_NOFOLLOW``, traversal rejection, hostile-file
   rejection, and no-existence-oracle ``not found`` parity.
3. ``conversation_search`` compat validation accepts ``windows=0`` and
   ``window_turns=0`` while still rejecting negatives, booleans, floats, and strings.
4. ``candidates_stats`` excludes ``approved/`` and ``rejected/`` subdirectories
   and returns ``oldest_pending_days`` as ``int | None`` (never ``float``).
5. Caller identity supports ``MEMFW_APP > FLEET_MEMORY_APP > clientInfo.name >
   "unknown"`` plus generic public + configurable ``mcp.app_aliases`` while
   never allowing ``"operator"`` escalation (even via aliases) and staying
   fail-closed for unbound cross-app conversation access.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.fleet_schema import compat_tools
from memfw.mcp.schema import TOOLS
from memfw.mcp.server import Gateway
from tests.conversation_fixtures import turn, write_store

PRIVATE_MARKER = "zephyr_private_canary_49"


@pytest.fixture(autouse=True)
def _clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for var in (
        "MEMFW_MCP_FLEET_COMPAT",
        "MEMFW_MCP_CLEARANCE",
        "MEMFW_APP",
        "FLEET_MEMORY_APP",
        "MEMFW_SESSION_ID",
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
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert lines, f"no JSON-RPC output for {method}"
    parsed: dict[str, Any] = json.loads(lines[-1])
    return parsed


def _initialize(
    gateway: Gateway,
    *,
    capsys: pytest.CaptureFixture[str],
    client_name: str | None = None,
    msg_id: int = 1,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if client_name is not None:
        params["clientInfo"] = {"name": client_name, "version": "1.0"}
    return _rpc(gateway, "initialize", params, capsys=capsys, msg_id=msg_id)


def _call_tool(
    gateway: Gateway,
    name: str,
    arguments: dict[str, Any],
    *,
    capsys: pytest.CaptureFixture[str],
    msg_id: int = 2,
) -> dict[str, Any]:
    return _rpc(
        gateway,
        "tools/call",
        {"name": name, "arguments": arguments},
        capsys=capsys,
        msg_id=msg_id,
    )


def _tool_ok(
    gateway: Gateway,
    name: str,
    arguments: dict[str, Any],
    *,
    capsys: pytest.CaptureFixture[str],
    msg_id: int = 2,
) -> dict[str, Any]:
    resp = _call_tool(gateway, name, arguments, capsys=capsys, msg_id=msg_id)
    assert "error" not in resp, resp
    result = resp["result"]
    assert result["isError"] is False, result
    parsed: dict[str, Any] = json.loads(result["content"][0]["text"])
    return parsed


def _tool_err_text(
    gateway: Gateway,
    name: str,
    arguments: dict[str, Any],
    *,
    capsys: pytest.CaptureFixture[str],
    msg_id: int = 2,
) -> str:
    resp = _call_tool(gateway, name, arguments, capsys=capsys, msg_id=msg_id)
    assert "error" not in resp, resp
    result = resp["result"]
    assert result["isError"] is True, result
    return str(result["content"][0]["text"])


def _write_vault_yaml(vault: Path, payload: dict[str, Any]) -> None:
    (vault / "vault.yaml").write_text(
        yaml.safe_dump(payload, sort_keys=False), encoding="utf-8"
    )


def _build_vault(
    tmp_path: Path,
    *,
    mcp_cfg: dict[str, Any] | None = None,
    share_cfg: dict[str, Any] | None = None,
    with_conversations: bool = False,
) -> dict[str, Any]:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()

    pub = repo.add(
        "Turbine Calibration",
        "Public quarry turbine calibration threshold is 42 PSI.",
        memory_id="mem_turbine_pub",
        privacy="public",
    )
    priv = repo.add(
        "Private Turbine Key",
        f"Secret calibration note {PRIVATE_MARKER} for quarry turbine.",
        memory_id="mem_turbine_priv",
        privacy="local-private",
    )
    fleet_rel = "guides/pump_spec.md"
    fleet_doc = repo.add(
        "Fleet Pump Spec",
        "Legacy fleet pump specification with underscore filename.",
        memory_id=_stable_id(fleet_rel),
        privacy="shared",
        tags=[f"fleet_path:{fleet_rel}"],
    )
    hyphen_rel = "guides/valve-check.md"
    hyphen_doc = repo.add(
        "Fleet Valve Check",
        "Legacy fleet valve checklist with hyphen filename.",
        memory_id=_stable_id(hyphen_rel),
        privacy="shared",
        tags=[f"fleet_path:{hyphen_rel}"],
    )
    priv_rel = "guides/secret_guide.md"
    priv_fleet_doc = repo.add(
        "Secret Fleet Guide",
        f"Private fleet guide {PRIVATE_MARKER}.",
        memory_id=_stable_id(priv_rel),
        privacy="local-private",
        tags=[f"fleet_path:{priv_rel}"],
    )
    MemoryIndex(repo.index_path).rebuild(repo)

    cfg: dict[str, Any] = {"schema_version": 1}
    if mcp_cfg is not None:
        cfg["mcp"] = mcp_cfg
    if with_conversations:
        conv_db = tmp_path / "data" / "conversations.sqlite"
        write_store(
            conv_db,
            [
                turn(
                    "codex",
                    "sess-codex-1",
                    0,
                    "user",
                    "Investigate quarry turbine alignment settings.",
                    "2026-06-10T10:00:00Z",
                ),
                turn(
                    "codex",
                    "sess-codex-1",
                    1,
                    "assistant",
                    "Confirmed quarry turbine threshold is 42 PSI.",
                    "2026-06-10T10:01:00Z",
                ),
                turn(
                    "claude",
                    "sess-claude-1",
                    0,
                    "user",
                    "Reviewed quarry turbine maintenance log.",
                    "2026-06-11T10:00:00Z",
                ),
                turn(
                    "gemini",
                    "sess-gemini-1",
                    0,
                    "user",
                    "Checked quarry turbine telemetry alerts.",
                    "2026-06-12T10:00:00Z",
                ),
            ],
        )
        cfg["conversation_store"] = {"path": str(conv_db)}
        cfg["conversation_share"] = share_cfg or {"enabled": True}

    _write_vault_yaml(vault, cfg)
    return {
        "vault": vault,
        "repo": repo,
        "pub_id": pub.id,
        "priv_id": priv.id,
        "fleet_rel": fleet_rel,
        "fleet_id": fleet_doc.id,
        "hyphen_rel": hyphen_rel,
        "hyphen_id": hyphen_doc.id,
        "priv_rel": priv_rel,
        "priv_fleet_id": priv_fleet_doc.id,
    }


# ---------------------------------------------------------------------------
# 1. memory_search: relative `path` field + output_meta.withheld parity
# ---------------------------------------------------------------------------


def test_memory_search_compat_rows_include_relative_path_and_roundtrip_memory_get(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_vault(tmp_path)
    gw = Gateway(env["vault"], fleet_compat=True)

    res = _tool_ok(gw, "memory_search", {"query": "turbine"}, capsys=capsys)
    rows = res["results"]
    assert rows, "expected at least one public turbine hit"

    pub_row = next(r for r in rows if r["id"] == env["pub_id"])
    assert pub_row["path"] == f"memories/{env['pub_id']}.md"
    assert not Path(pub_row["path"]).is_absolute()
    assert str(tmp_path) not in pub_row["path"]
    assert str(env["vault"].resolve()) not in pub_row["path"]

    # Round-trip search result `path` directly into `memory_get(path=...)`
    got = _tool_ok(gw, "memory_get", {"path": pub_row["path"]}, capsys=capsys)
    assert got["id"] == env["pub_id"]
    assert got["path"] == pub_row["path"]
    assert "42 PSI" in got["content"]

    # `output_meta.withheld` remains dict (existing S4 contract) with aggregate `withheld_total` int
    out_meta = res["output_meta"]
    assert isinstance(out_meta["withheld"], dict)
    assert out_meta["withheld"]["privacy"] >= 1
    assert isinstance(out_meta["withheld_total"], int)
    assert not isinstance(out_meta["withheld_total"], bool)
    assert out_meta["withheld_total"] == sum(out_meta["withheld"].values())

    # Closed state (`fleet_compat=False`) stays untouched (no `path` or `output_meta`)
    gw_off = Gateway(env["vault"], fleet_compat=False)
    off_res = _tool_ok(gw_off, "memory_search", {"query": "turbine"}, capsys=capsys)
    assert "output_meta" not in off_res
    for row in off_res["results"]:
        assert "path" not in row


# ---------------------------------------------------------------------------
# 2. memory_get & memory_propose: legacy prefix stripping + `-` <-> `_` fallback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_path",
    [
        "fleet-memory/guides/pump_spec.md",
        "fleet-memory-legacy/guides/pump_spec.md",
        "fleet-memory/guides/pump-spec.md",
        "fleet-memory-legacy/guides/pump-spec.md",
        "guides/pump-spec.md",
        "fleet_path:guides/pump-spec.md",
        "fleet_path:fleet-memory/guides/pump-spec.md",
    ],
)
def test_memory_get_strips_default_prefixes_and_falls_back_hyphen_to_underscore(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], raw_path: str
) -> None:
    env = _build_vault(tmp_path)
    gw = Gateway(env["vault"], fleet_compat=True)

    got = _tool_ok(gw, "memory_get", {"path": raw_path}, capsys=capsys)
    assert got["id"] == env["fleet_id"]
    assert got["requested_path"] == raw_path
    assert got["path"] == f"memories/{env['fleet_id']}.md"
    assert "underscore filename" in got["content"]


@pytest.mark.parametrize(
    "raw_path",
    [
        "guides/valve_check.md",
        "fleet-memory/guides/valve_check.md",
        "fleet-memory-legacy/guides/valve_check.md",
        "fleet-memory/memories/mem-turbine-pub.md",
        "memories/mem-turbine-pub.md",
        "mem-turbine-pub.md",
    ],
)
def test_memory_get_bidirectional_underscore_to_hyphen_and_direct_id_fallback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], raw_path: str
) -> None:
    env = _build_vault(tmp_path)
    gw = Gateway(env["vault"], fleet_compat=True)

    got = _tool_ok(gw, "memory_get", {"path": raw_path}, capsys=capsys)
    assert got["id"] in {env["hyphen_id"], env["pub_id"]}
    assert got["requested_path"] == raw_path


def test_memory_get_and_propose_support_configurable_legacy_path_prefixes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_vault(
        tmp_path,
        mcp_cfg={
            "fleet_compat": True,
            "legacy_path_prefixes": ["archive-col/", "legacy-notes"],
        },
    )
    gw = Gateway(env["vault"], fleet_compat=True, app="codex")

    got = _tool_ok(gw, "memory_get", {"path": "archive-col/guides/pump-spec.md"}, capsys=capsys)
    assert got["id"] == env["fleet_id"]

    got2 = _tool_ok(
        gw,
        "memory_get",
        {"path": "legacy-notes/memories/mem-turbine-pub.md"},
        capsys=capsys,
    )
    assert got2["id"] == env["pub_id"]

    # memory_propose also strips legacy prefix + falls back on `-` <-> `_`
    prop = _tool_ok(
        gw,
        "memory_propose",
        {
            "path": "fleet-memory/guides/pump-spec.md",
            "lifecycle": "superseded",
            "reason": "replaced by newer guide",
            "superseded_by": "archive-col/guides/valve_check.md",
        },
        capsys=capsys,
    )
    assert prop["requires_human_approval"] is True
    assert prop["authority"] is False
    assert prop["proposal"]["target_id"] == env["fleet_id"]
    assert prop["proposal"]["superseded_by"] == f"memories/{env['hyphen_id']}.md"

    # Self-reference across prefix + hyphen/underscore alias must still be rejected
    err_self = _tool_err_text(
        gw,
        "memory_propose",
        {
            "path": "fleet-memory/guides/pump-spec.md",
            "lifecycle": "superseded",
            "superseded_by": "fleet-memory-legacy/guides/pump_spec.md",
        },
        capsys=capsys,
    )
    assert "superseded_by" in err_self


def test_prefix_and_fallback_preserve_security_nofollow_and_no_existence_oracle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_vault(tmp_path)
    vault: Path = env["vault"]

    # Create a symlink at exact hyphenated name while real public underscore sibling exists:
    # hostile symlink at exact path must return "not found" and NEVER fall back to sibling.
    outside = tmp_path / "outside-secret.md"
    outside.write_text(
        "---\nid: mem-turbine-pub\nprivacy: public\n---\nOUTSIDE_SECRET\n",
        encoding="utf-8",
    )
    os.symlink(outside, vault / "memories" / "mem-turbine-pub.md")

    gw = Gateway(vault, fleet_compat=True, app="codex")

    missing_err = _tool_err_text(
        gw, "memory_get", {"path": "memories/does-not-exist-49.md"}, capsys=capsys
    )
    assert missing_err == "not found"

    oracle_cases = [
        # Traversal / injection after legacy prefix stripping
        "fleet-memory/../vault.yaml",
        "fleet-memory-legacy/../../etc/passwd",
        "fleet-memory/-rf",
        "fleet-memory/a\\b.md",
        "fleet-memory/~/secret.md",
        "fleet-memory/",
        # Private memories accessed via prefix and `-`/`_` fallback
        f"fleet-memory/memories/{env['priv_id']}.md",
        "fleet-memory/memories/mem-turbine-priv.md",
        "fleet-memory-legacy/guides/secret-guide.md",
        "guides/secret-guide.md",
        # Exact symlink must not follow or fall back to sibling `mem_turbine_pub.md`
        "memories/mem-turbine-pub.md",
        "fleet-memory/memories/mem-turbine-pub.md",
    ]
    for bad_path in oracle_cases:
        err_get = _tool_err_text(gw, "memory_get", {"path": bad_path}, capsys=capsys)
        assert err_get == "not found", (bad_path, err_get)
        assert "OUTSIDE_SECRET" not in err_get
        assert PRIVATE_MARKER not in err_get

        err_prop = _tool_err_text(
            gw,
            "memory_propose",
            {"path": bad_path, "lifecycle": "retired", "reason": "probe"},
            capsys=capsys,
        )
        assert err_prop == "not found", (bad_path, err_prop)


# ---------------------------------------------------------------------------
# 3. conversation_search: allow windows=0 and window_turns=0
# ---------------------------------------------------------------------------


def test_conversation_search_allows_zero_windows_and_window_turns_and_rejects_bad_types(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_vault(tmp_path, with_conversations=True)
    gw = Gateway(env["vault"], fleet_compat=True, app="codex")

    # Schema exposes minimum: 0 for conversation_search (retained conversations_search unchanged)
    listed = {tool["name"]: tool for tool in compat_tools(TOOLS)}
    conv_props = listed["conversation_search"]["inputSchema"]["properties"]
    assert conv_props["windows"]["minimum"] == 0
    assert conv_props["window_turns"]["minimum"] == 0

    for tool_name in ("conversation_search", "conversations_search"):
        res = _tool_ok(
            gw,
            tool_name,
            {
                "query": "turbine",
                "mode": "two_stage",
                "windows": 0,
                "window_turns": 0,
            },
            capsys=capsys,
        )
        assert res["as_app"] == "codex"
        assert res["sessions"], f"expected session hit for {tool_name}"
        assert res["sessions"][0]["windows"] == []

        res_zero_turns = _tool_ok(
            gw,
            tool_name,
            {
                "query": "turbine",
                "mode": "two_stage",
                "windows": 1,
                "window_turns": 0,
            },
            capsys=capsys,
        )
        assert res_zero_turns["sessions"]

        # Reject negatives, bools, floats, strings
        for bad_field, bad_val in (
            ("windows", -1),
            ("window_turns", -1),
            ("windows", True),
            ("windows", False),
            ("window_turns", True),
            ("window_turns", False),
            ("windows", 1.5),
            ("window_turns", "0"),
            ("max_bytes", 0),
            ("max_bytes", -10),
        ):
            err = _tool_err_text(
                gw,
                tool_name,
                {"query": "turbine", "mode": "two_stage", bad_field: bad_val},
                capsys=capsys,
            )
            assert bad_field in err, (tool_name, bad_field, bad_val, err)


# ---------------------------------------------------------------------------
# 4. candidates_stats: exclude approved/ and rejected/ + int | None oldest_pending_days
# ---------------------------------------------------------------------------


def test_candidates_stats_excludes_approved_and_rejected_and_returns_int_or_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_vault(tmp_path)
    vault: Path = env["vault"]
    cand_root = vault / "_candidates"

    # Empty candidates -> oldest_pending_days must be None
    gw = Gateway(vault, fleet_compat=True)
    empty_stats = _tool_ok(gw, "candidates_stats", {}, capsys=capsys)
    assert empty_stats["pending_total"] == 0
    assert empty_stats["by_dir"] == {}
    assert empty_stats["oldest_pending_days"] is None

    # Create settled dirs (top-level and nested) with very old mtimes that MUST be ignored
    for settled_file in (
        cand_root / "approved" / "old-approved.md",
        cand_root / "rejected" / "old-rejected.md",
        cand_root / "remember" / "approved" / "nested-approved.md",
        cand_root / "remember" / "rejected" / "nested-rejected.md",
    ):
        settled_file.parent.mkdir(parents=True, exist_ok=True)
        settled_file.write_text("# settled\n", encoding="utf-8")
        very_old = time.time() - (90 * 86400)
        os.utime(settled_file, (very_old, very_old))

    # Only settled files exist -> still 0 pending and None oldest_pending_days
    settled_only = _tool_ok(gw, "candidates_stats", {}, capsys=capsys)
    assert settled_only["pending_total"] == 0
    assert settled_only["by_dir"] == {}
    assert settled_only["oldest_pending_days"] is None

    # Add 2 real pending candidates (3.7 days old and 0.2 days old -> integer floor 3 days)
    p1 = cand_root / "remember" / "pending-one.md"
    p1.parent.mkdir(parents=True, exist_ok=True)
    p1.write_text("# pending 1\n", encoding="utf-8")
    t1 = time.time() - (3.7 * 86400)
    os.utime(p1, (t1, t1))

    p2 = cand_root / "dream" / "pending-two.md"
    p2.parent.mkdir(parents=True, exist_ok=True)
    p2.write_text("# pending 2\n", encoding="utf-8")
    t2 = time.time() - (0.2 * 86400)
    os.utime(p2, (t2, t2))

    stats = _tool_ok(gw, "candidates_stats", {}, capsys=capsys)
    assert stats["pending_total"] == 2
    assert stats["by_dir"] == {"remember": 1, "dream": 1}
    assert "approved" not in stats["by_dir"]
    assert "rejected" not in stats["by_dir"]
    assert type(stats["oldest_pending_days"]) is int
    assert stats["oldest_pending_days"] == 3


# ---------------------------------------------------------------------------
# 5. Identity resolution: MEMFW_APP > FLEET_MEMORY_APP > clientInfo.name > "unknown"
#    + generic public & configurable mcp.app_aliases + operator guard
# ---------------------------------------------------------------------------


def test_identity_precedence_fleet_memory_app_and_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_vault(
        tmp_path,
        mcp_cfg={
            "fleet_compat": True,
            "app_aliases": {
                "acme-ide": "cursor-ide",
                "Custom-Bot": "codex",
                # Hostile aliases MUST be ignored and never allow operator escalation/bypass
                "evil-alias": "operator",
                "operator": "codex",
                "bad-traversal": "../etc",
            },
        },
        with_conversations=True,
        share_cfg={
            "enabled": True,
            "apps": {
                "codex": {"can_read": ["codex"]},
                "claude": {"can_read": ["claude"]},
                "gemini": {"can_read": ["gemini"]},
            },
        },
    )
    vault: Path = env["vault"]

    # 1) Nothing set & no clientInfo -> "unknown", and conversations stay fail-closed
    gw_none = Gateway(vault, fleet_compat=True)
    _initialize(gw_none, capsys=capsys, client_name=None)
    assert gw_none.effective_caller_app() == "unknown"
    err_unbound = _tool_err_text(gw_none, "conversation_list", {}, capsys=capsys)
    assert "calling app" in err_unbound

    # 2) clientInfo.name normalized via built-in public alias ("Claude-Code" -> "claude")
    gw_client = Gateway(vault, fleet_compat=True)
    _initialize(gw_client, capsys=capsys, client_name="Claude-Code")
    assert gw_client.effective_caller_app() == "claude"
    listed_claude = _tool_ok(gw_client, "conversation_list", {}, capsys=capsys)
    assert listed_claude["as_app"] == "claude"
    assert {s["app"] for s in listed_claude["sessions"]} == {"claude"}

    # 3) clientInfo.name normalized via configured vault.yaml mcp.app_aliases
    gw_custom = Gateway(vault, fleet_compat=True)
    _initialize(gw_custom, capsys=capsys, client_name="acme-ide")
    assert gw_custom.effective_caller_app() == "cursor-ide"

    # 4) FLEET_MEMORY_APP beats clientInfo.name and normalizes built-in alias
    monkeypatch.setenv("FLEET_MEMORY_APP", "gemini-cli")
    gw_fleet_env = Gateway(vault, fleet_compat=True)
    _initialize(gw_fleet_env, capsys=capsys, client_name="codex")
    assert gw_fleet_env.effective_caller_app() == "gemini"
    listed_gem = _tool_ok(gw_fleet_env, "conversation_list", {}, capsys=capsys)
    assert listed_gem["as_app"] == "gemini"
    assert {s["app"] for s in listed_gem["sessions"]} == {"gemini"}

    # 5) MEMFW_APP beats FLEET_MEMORY_APP and normalizes configured alias
    monkeypatch.setenv("MEMFW_APP", "Custom-Bot")
    gw_memfw_env = Gateway(vault, fleet_compat=True)
    _initialize(gw_memfw_env, capsys=capsys, client_name="claude")
    assert gw_memfw_env.effective_caller_app() == "codex"
    listed_codex = _tool_ok(gw_memfw_env, "conversation_list", {}, capsys=capsys)
    assert listed_codex["as_app"] == "codex"
    assert {s["app"] for s in listed_codex["sessions"]} == {"codex"}

    # 6) Explicit app kwarg beats MEMFW_APP
    gw_explicit = Gateway(vault, fleet_compat=True, app="claude-code")
    assert gw_explicit.effective_caller_app() == "claude"

    # 7) Hostile alias `evil-alias -> operator` is ignored (does NOT become operator!)
    monkeypatch.delenv("MEMFW_APP", raising=False)
    monkeypatch.delenv("FLEET_MEMORY_APP", raising=False)
    gw_evil_alias = Gateway(vault, fleet_compat=True)
    _initialize(gw_evil_alias, capsys=capsys, client_name="evil-alias")
    assert gw_evil_alias.effective_caller_app() != "operator"

    # 8) `operator` is NEVER allowed even if vault.yaml attempts `operator: codex`
    monkeypatch.setenv("FLEET_MEMORY_APP", "operator")
    with pytest.raises(ValueError):
        Gateway(vault, fleet_compat=True)

    monkeypatch.delenv("FLEET_MEMORY_APP", raising=False)
    gw_op_init = Gateway(vault, fleet_compat=True)
    _initialize(gw_op_init, capsys=capsys, client_name="operator")
    assert gw_op_init.effective_caller_app() != "operator"
    err_op = _tool_err_text(gw_op_init, "conversation_list", {}, capsys=capsys)
    assert "operator" in err_op.lower()

    # 9) Closed-state (`fleet_compat=False`) does NOT read FLEET_MEMORY_APP
    monkeypatch.setenv("FLEET_MEMORY_APP", "gemini-cli")
    gw_off = Gateway(vault, fleet_compat=False)
    assert gw_off.app == ""


def test_review_hardening_hostile_fleet_slot_post_prefix_dash_and_degraded_withheld_total(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_vault(tmp_path)
    vault: Path = env["vault"]
    repo: Repository = env["repo"]

    # Decoy memory tagged `fleet_path:fleet-memory/_rf`: `fleet-memory/-rf` MUST fail closed
    # immediately after prefix strip and NEVER rewrite `-rf` -> `_rf`.
    repo.add(
        "Decoy RF",
        "Decoy content that must never be reached via -rf.",
        memory_id=_stable_id("fleet-memory/_rf"),
        privacy="public",
        tags=["fleet_path:fleet-memory/_rf"],
    )

    # Hostile unclosed-frontmatter file occupying exact `stable_id("guides/pump-spec.md")` slot
    # while valid `guides/pump_spec.md` sibling exists -> MUST fail closed, never fall back.
    exact_slot = vault / "memories" / f"{_stable_id('guides/pump-spec.md')}.md"
    exact_slot.write_text("---\ntitle: Unclosed Hostile\nno closing fence\n", encoding="utf-8")

    gw = Gateway(vault, fleet_compat=True, app="codex")

    for bad_path in (
        "fleet-memory/-rf",
        "guides/pump-spec.md",
        "fleet_path:guides/pump-spec.md",
        "fleet-memory/guides/pump-spec.md",
    ):
        err = _tool_err_text(gw, "memory_get", {"path": bad_path}, capsys=capsys)
        assert err == "not found", (bad_path, err)

    # Degraded early-return (`mode="vector"` without embedder) still emits `withheld_total` int
    degraded = _tool_ok(
        gw, "memory_search", {"query": "turbine", "mode": "vector"}, capsys=capsys
    )
    assert degraded["degraded"] is True
    assert degraded["output_meta"]["withheld_total"] == 0
    assert type(degraded["output_meta"]["withheld_total"]) is int

