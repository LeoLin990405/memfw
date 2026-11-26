"""Acceptance tests for the M14 MCP Fleet compatibility layer (contract S4).

Contract
--------
``mcp-fleet-compat-v1`` (normative) is the authority for every assertion in
this file; ``fleet-parity-v1`` lines 43-64 is the cross-check table for the
16 Fleet tool names.  Line references below (``:NN``) point at
``mcp-fleet-compat-v1.md`` unless stated otherwise.

What this file covers
---------------------
T1 default-off and switch precedence   -> ``test_t1_*``
T2 27-tool coexistence                  -> ``test_t2_*``
T3 clearance tightening and ``"fleet"`` -> ``test_t3_*``
T4 ``operator`` rejection               -> ``test_t4_*``
closed-state invariants (:43, :44)      -> ``test_t1_closed_state_*``
``caller_app`` locking (:89-:91)        -> ``test_t4_first_initialize_*`` /
                                           ``test_t4_second_initialize_*``

Black-box rules obeyed here
----------------------------
* The ref under test is imported **inside** test bodies only.  The baseline
  (``gemini/qdrant``) ships ``memfw.mcp.server`` but no compatibility layer,
  and ``memfw.runtime.fleet_compat`` does not exist there at all, so a
  module-level import would turn "feature missing" into a collection error
  instead of a clean failure.  Every lookup therefore goes through
  :func:`_require` / :func:`_require_module`, which fail the single test that
  needs them.
* Only public API of the ref is called: ``memfw.mcp.server``,
  ``memfw.mcp.fleet_schema`` and ``memfw.runtime.fleet_compat``.
* Everything is synthetic: a throwaway ``tmp_path`` vault, a throwaway
  ``vault.yaml``, a throwaway conversation store.  No real vault, note tree,
  conversation store, private evaluation set, keychain or production ``.env``
  is read, and no network is touched.

Contract clauses this file does **not** cover, and why
-----------------------------------------------------
The contract describes the behaviour of the ``memfw-mcp`` **MCP service**.
The MCP runtime (``fastmcp`` / ``mcp``) is not installed in this environment
(``find_spec`` finds neither), so the service cannot be started end to end.
What *is* available is the local JSON-RPC dispatcher ``Gateway.handle()``,
which the contract itself describes in terms of (``initialize`` /
``tools/list`` / ``tools/call``).  This file uses it for the two clauses that
are stated as properties of memfw's own server -- the closed-state
``-32601`` answer (:44) and the ``caller_app`` lock (:89-:91) -- and leaves
the rest to a runtime-backed suite:

* T5 path-shaped identifiers (``path`` / ``session_id`` / ``bundle`` /
  ``since`` / ``recall.query``): no public function takes those values
  directly; they are only reachable as MCP tool arguments of a running
  server.  :func:`test_t5_path_shaped_identifiers_are_not_covered` records
  the gap.  The app-family identifiers that ``validate_compat_tool_app_args``
  does accept are covered (:99-:102).
* T6 ``isError`` semantics across the whole tool matrix (:107): the MCP
  response envelope that carries ``isError`` is produced by the MCP runtime.
* T7 ``retrieval_health`` (:127-:146): asserted per tool result, i.e. by the
  MCP runtime.
* T8 ``notes_*`` source routing (:228-:245): additionally needs a configured
  notes backend (QMD / local notes index) to route to.
* T9 write staging and the non-authoritative queues (:205-:322): additionally
  needs a vault whose authority store and candidate queue are wired up by
  the service.

Contract ambiguities recorded here
----------------------------------
1. **§2.2 (:57-:61) vs §2 note (:66).**  §2.2 calls the 11 retained
   ``memfw`` base tools "保留不变" (kept unchanged), while the §2 compatibility
   note allows new parameters to be added as long as the existing ``memfw``
   arguments stay usable, and :66 lists the plural ``conversations_*`` tools
   explicitly.  The two readings conflict for a retained tool that gains a
   Fleet-only argument.  This file asserts the unambiguous half (existing
   arguments stay usable -- :66) strictly, and records the strict
   "byte-identical" half as ``xfail(strict=True)``.
2. **§5 T3 (:334) counting.**  T3 requires blocked ``local-private`` entries
   to be counted in ``withheld:privacy:<n>``.  Whether the counter must be
   non-zero when the *search* layer already filtered the row out (so the
   compatibility layer never observes it) is not specified by the contract.
   No assertion on the counter is made here; see the module report.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
from pathlib import Path
from typing import Any

import pytest

# ---------------------------------------------------------------------------
# Contract constants (mcp-fleet-compat-v1.md :52-:61)
# ---------------------------------------------------------------------------

#: The 16 ``fleet-memory`` compatible tool names (:52-:56).
FLEET_COMPAT_TOOL_NAMES: tuple[str, ...] = (
    "memory_search",
    "memory_explore",
    "memory_get",
    "memory_status",
    "memory_remember",
    "memory_propose",
    "notes_search",
    "notes_explore",
    "recall",
    "conversation_list",
    "conversation_search",
    "conversation_get",
    "conversation_handoff",
    "candidates_stats",
    "okf_propose",
    "okf_status",
)

#: The 4 tools that are backward-compatible enhancements of existing ones (:53-:54).
FLEET_SHARED_TOOL_NAMES: tuple[str, ...] = (
    "memory_search",
    "memory_get",
    "memory_status",
    "memory_remember",
)

#: The 12 tools that exist only in compatibility mode (:55-:56).
FLEET_NEW_TOOL_NAMES: tuple[str, ...] = (
    "memory_explore",
    "memory_propose",
    "notes_search",
    "notes_explore",
    "recall",
    "conversation_list",
    "conversation_search",
    "conversation_get",
    "conversation_handoff",
    "candidates_stats",
    "okf_propose",
    "okf_status",
)

#: The 11 retained ``memfw`` base tools (:57-:61).
RETAINED_BASE_TOOL_NAMES: tuple[str, ...] = (
    "history_list",
    "history_search",
    "history_read",
    "dream_run",
    "dream_list",
    "memory_related",
    "memory_context",
    "conversations_list",
    "conversations_search",
    "conversations_get",
    "conversations_handoff",
)

#: The number of base tools ``tools/list`` must expose in compatibility mode (:50).
COMPAT_TOOL_COUNT = 27

#: The number of base tools ``tools/list`` must expose when the layer is off (:43).
BASE_TOOL_COUNT = 15

#: The environment variable that switches the layer (:15).
FLEET_COMPAT_ENV = "MEMFW_MCP_FLEET_COMPAT"


# ---------------------------------------------------------------------------
# Helpers: locate the ref's public surface without importing it at module level
# ---------------------------------------------------------------------------


def _require(module: Any, name: str) -> Any:
    """Return ``module.name`` or fail this single test with a clear message.

    The baseline ref has no compatibility layer, so a missing attribute is a
    *feature-missing* failure, not a collection error.
    """
    value = getattr(module, name, None)
    assert value is not None, (
        f"本 ref 没有该兼容层入口: {getattr(module, '__name__', module)}.{name}"
    )
    return value


def _require_module(dotted: str) -> Any:
    """Import ``dotted`` inside the test body, failing cleanly when absent."""
    try:
        return importlib.import_module(dotted)
    except ModuleNotFoundError as exc:  # pragma: no cover - baseline path
        pytest.fail(f"本 ref 没有该兼容层模块: {dotted} ({exc})")


def _write_vault_yaml(root: Path, text: str) -> Path:
    """Write a synthetic ``vault.yaml`` into ``root`` and return its path."""
    path = root / "vault.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _rpc(gateway: Any, method: str, params: Any = None, request_id: int = 1) -> dict[str, Any]:
    """Send one JSON-RPC message through the gateway and return the response."""
    buffer = io.StringIO()
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    with contextlib.redirect_stdout(buffer):
        gateway.handle(message)
    output = buffer.getvalue().strip()
    assert output, f"网关没有回应 {method}"
    for line in reversed(output.splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    pytest.fail(f"网关回应不是 JSON: {output!r}")


def _tool_names(tools: list[dict[str, Any]]) -> set[str]:
    return {str(tool["name"]) for tool in tools}


# ---------------------------------------------------------------------------
# T1 -- default off and switch precedence (:9-:44)
# ---------------------------------------------------------------------------


def test_t1_default_is_disabled_without_configuration(mcp_server: Any, tmp_path: Path) -> None:
    """Contract :22 / :39 -- with no switch anywhere the layer stays off."""
    resolve = _require(mcp_server, "resolve_fleet_compat")

    assert resolve(None, tmp_path, {}) is False


def test_t1_explicit_beats_environment_variable(mcp_server: Any, tmp_path: Path) -> None:
    """Contract :36-:37 -- explicit Gateway(..., fleet_compat=...) outranks the env var."""
    resolve = _require(mcp_server, "resolve_fleet_compat")

    assert resolve(True, tmp_path, {FLEET_COMPAT_ENV: "0"}) is True
    assert resolve(False, tmp_path, {FLEET_COMPAT_ENV: "1"}) is False


def test_t1_explicit_beats_vault_yaml(mcp_server: Any, tmp_path: Path) -> None:
    """Contract :36 / :38 -- explicit outranks ``vault.yaml``."""
    resolve = _require(mcp_server, "resolve_fleet_compat")
    _write_vault_yaml(tmp_path, "mcp:\n  fleet_compat: true\n")

    assert resolve(False, tmp_path, {}) is False


def test_t1_environment_variable_beats_vault_yaml(mcp_server: Any, tmp_path: Path) -> None:
    """Contract :37-:38 -- the env var outranks ``vault.yaml``."""
    resolve = _require(mcp_server, "resolve_fleet_compat")
    _write_vault_yaml(tmp_path, "mcp:\n  fleet_compat: true\n")

    assert resolve(None, tmp_path, {FLEET_COMPAT_ENV: "0"}) is False


def test_t1_environment_variable_accepts_documented_true_tokens(
    mcp_server: Any, tmp_path: Path
) -> None:
    """Contract :17 -- ``1 | true | yes | on`` enable the layer."""
    resolve = _require(mcp_server, "resolve_fleet_compat")

    for token in ("1", "true", "yes", "on"):
        assert resolve(None, tmp_path, {FLEET_COMPAT_ENV: token}) is True, token


def test_t1_environment_variable_accepts_documented_false_tokens(
    mcp_server: Any, tmp_path: Path
) -> None:
    """Contract :18 -- ``0 | false | no | off`` disable the layer."""
    resolve = _require(mcp_server, "resolve_fleet_compat")

    for token in ("0", "false", "no", "off"):
        assert resolve(None, tmp_path, {FLEET_COMPAT_ENV: token}) is False, token


def test_t1_environment_variable_strips_whitespace_and_lowercases(
    mcp_server: Any, tmp_path: Path
) -> None:
    """Contract :16 -- the token is stripped and lower-cased before it is read."""
    resolve = _require(mcp_server, "resolve_fleet_compat")

    assert resolve(None, tmp_path, {FLEET_COMPAT_ENV: " TRUE "}) is True
    assert resolve(None, tmp_path, {FLEET_COMPAT_ENV: " OFF "}) is False


def test_t1_blank_environment_variable_falls_through_to_vault_yaml(
    mcp_server: Any, tmp_path: Path
) -> None:
    """Contract :19 / :39 -- a blank token defers to the next level down."""
    resolve = _require(mcp_server, "resolve_fleet_compat")

    assert resolve(None, tmp_path, {FLEET_COMPAT_ENV: "  "}) is False

    _write_vault_yaml(tmp_path, "mcp:\n  fleet_compat: true\n")
    assert resolve(None, tmp_path, {FLEET_COMPAT_ENV: "  "}) is True


def test_t1_invalid_environment_variable_raises_value_error(
    mcp_server: Any, tmp_path: Path
) -> None:
    """Contract :20 -- any other token must abort startup, not fall back."""
    resolve = _require(mcp_server, "resolve_fleet_compat")

    with pytest.raises(ValueError):
        resolve(None, tmp_path, {FLEET_COMPAT_ENV: "maybe"})


def test_t1_vault_yaml_mcp_fleet_compat_enables_layer(mcp_server: Any, tmp_path: Path) -> None:
    """Contract :22 -- ``vault.yaml`` ``mcp.fleet_compat: true`` turns the layer on."""
    resolve = _require(mcp_server, "resolve_fleet_compat")
    _write_vault_yaml(tmp_path, "mcp:\n  fleet_compat: true\n")

    assert resolve(None, tmp_path, {}) is True


def test_t1_vault_yaml_non_boolean_fails_closed(mcp_server: Any, tmp_path: Path) -> None:
    """Contract :22 -- a non-boolean ``mcp.fleet_compat`` fails closed to false."""
    resolve = _require(mcp_server, "resolve_fleet_compat")

    _write_vault_yaml(tmp_path, 'mcp:\n  fleet_compat: "true"\n')
    assert resolve(None, tmp_path, {}) is False

    _write_vault_yaml(tmp_path, "mcp:\n  fleet_compat: 1\n")
    assert resolve(None, tmp_path, {}) is False


def test_t1_unreadable_vault_yaml_fails_closed(mcp_server: Any, tmp_path: Path) -> None:
    """Contract :22 -- an unreadable / unparseable ``vault.yaml`` fails closed."""
    resolve = _require(mcp_server, "resolve_fleet_compat")
    _write_vault_yaml(tmp_path, "mcp: [unclosed\n")

    assert resolve(None, tmp_path, {}) is False


# ---------------------------------------------------------------------------
# Closed-state invariants (:42-:44)
# ---------------------------------------------------------------------------


def test_t1_closed_state_tools_list_is_the_base_catalog(
    mcp_server: Any, tmp_path: Path
) -> None:
    """Contract :43 -- with the layer off, ``tools/list`` is the 15 base tools."""
    gateway_cls = _require(mcp_server, "Gateway")
    _require(mcp_server, "FleetCompatTools")  # the layer must exist to be switched off
    base_tools = _require(mcp_server, "TOOLS")

    listed = gateway_cls(tmp_path, fleet_compat=False).tools()

    assert len(listed) == BASE_TOOL_COUNT
    assert listed == base_tools
    assert _tool_names(listed) == set(RETAINED_BASE_TOOL_NAMES) | set(FLEET_SHARED_TOOL_NAMES)


def test_t1_closed_state_excludes_fleet_only_tools(mcp_server: Any, tmp_path: Path) -> None:
    """Contract :44 -- the Fleet-only tool names never show up while off."""
    gateway_cls = _require(mcp_server, "Gateway")
    _require(mcp_server, "FleetCompatTools")

    names = _tool_names(gateway_cls(tmp_path, fleet_compat=False).tools())

    for tool_name in FLEET_NEW_TOOL_NAMES:
        assert tool_name not in names, tool_name


def test_t1_closed_state_fleet_only_tool_call_returns_rpc_32601(
    mcp_server: Any, tmp_path: Path
) -> None:
    """Contract :44 -- calling a Fleet-only tool answers ``-32601``."""
    gateway_cls = _require(mcp_server, "Gateway")
    _require(mcp_server, "FleetCompatTools")
    gateway = gateway_cls(tmp_path, fleet_compat=False)

    response = _rpc(gateway, "tools/call", {"name": "recall", "arguments": {"query": "alpha"}})

    assert response.get("error", {}).get("code") == -32601
    assert response["error"]["message"] == "unknown tool: recall"


# ---------------------------------------------------------------------------
# T2 -- 27-tool coexistence (:48-:66)
# ---------------------------------------------------------------------------


def test_t2_compat_tools_lists_exactly_twenty_seven_tools(mcp_server: Any) -> None:
    """Contract :50 -- compatibility mode exposes 27 base tools."""
    compat_tools = _require(mcp_server, "compat_tools")
    base_tools = _require(mcp_server, "TOOLS")

    listed = compat_tools(base_tools)

    assert len(listed) == COMPAT_TOOL_COUNT


def test_t2_compat_tools_contains_all_sixteen_fleet_tool_names(mcp_server: Any) -> None:
    """Contract :52-:56 -- all 16 Fleet compatible tools are listed."""
    compat_tools = _require(mcp_server, "compat_tools")
    base_tools = _require(mcp_server, "TOOLS")

    names = _tool_names(compat_tools(base_tools))

    for tool_name in FLEET_COMPAT_TOOL_NAMES:
        assert tool_name in names, tool_name
    assert len(FLEET_COMPAT_TOOL_NAMES) == 16


def test_t2_compat_tools_contains_all_twelve_new_fleet_tool_names(mcp_server: Any) -> None:
    """Contract :55-:56 -- the 12 compatibility-only tools are listed."""
    compat_tools = _require(mcp_server, "compat_tools")
    base_tools = _require(mcp_server, "TOOLS")

    names = _tool_names(compat_tools(base_tools))

    for tool_name in FLEET_NEW_TOOL_NAMES:
        assert tool_name in names, tool_name
    assert len(FLEET_NEW_TOOL_NAMES) == 12


def test_t2_compat_tools_contains_all_eleven_retained_tool_names(mcp_server: Any) -> None:
    """Contract :57-:61 -- the 11 retained ``memfw`` base tools stay listed."""
    compat_tools = _require(mcp_server, "compat_tools")
    base_tools = _require(mcp_server, "TOOLS")

    names = _tool_names(compat_tools(base_tools))

    for tool_name in RETAINED_BASE_TOOL_NAMES:
        assert tool_name in names, tool_name
    assert len(RETAINED_BASE_TOOL_NAMES) == 11


def test_t2_retained_tool_entries_stay_byte_identical(mcp_server: Any) -> None:
    """Contract :57-:61 -- the retained base tools are not rewritten."""
    compat_tools = _require(mcp_server, "compat_tools")
    base_tools = _require(mcp_server, "TOOLS")

    base_by_name = {str(tool["name"]): tool for tool in base_tools}
    compat_by_name = {str(tool["name"]): tool for tool in compat_tools(base_tools)}

    # ``conversations_handoff`` is excluded: the contract is ambiguous for it
    # (see the module docstring, ambiguity 1) and it is asserted separately.
    for tool_name in RETAINED_BASE_TOOL_NAMES:
        if tool_name == "conversations_handoff":
            continue
        assert compat_by_name[tool_name] == base_by_name[tool_name], tool_name


def test_t2_conversations_handoff_keeps_existing_arguments(mcp_server: Any) -> None:
    """Contract :66 -- the existing ``memfw`` arguments stay usable."""
    compat_tools = _require(mcp_server, "compat_tools")
    base_tools = _require(mcp_server, "TOOLS")

    base_by_name = {str(tool["name"]): tool for tool in base_tools}
    compat_by_name = {str(tool["name"]): tool for tool in compat_tools(base_tools)}

    base_props = base_by_name["conversations_handoff"]["inputSchema"]["properties"]
    compat_props = compat_by_name["conversations_handoff"]["inputSchema"]["properties"]

    for argument in base_props:
        assert argument in compat_props, argument
    assert (
        compat_by_name["conversations_handoff"]["inputSchema"]["required"]
        == base_by_name["conversations_handoff"]["inputSchema"]["required"]
    )


@pytest.mark.xfail(
    strict=True,
    reason=(
        "契约歧义：§2.2(:57-:61) 称 11 个既有工具「保留不变」，"
        "§2 注(:66) 又允许新增可选参数且要求既有入参继续可用；"
        "两种读法对新增了 Fleet 专有参数的既有工具无法同时满足。"
    ),
)
def test_t2_retained_tool_schemas_are_byte_identical(mcp_server: Any) -> None:
    """Contract :57-:61 -- the strict "unchanged" reading of the retained tools."""
    compat_tools = _require(mcp_server, "compat_tools")
    base_tools = _require(mcp_server, "TOOLS")

    base_by_name = {str(tool["name"]): tool for tool in base_tools}
    compat_by_name = {str(tool["name"]): tool for tool in compat_tools(base_tools)}

    for tool_name in RETAINED_BASE_TOOL_NAMES:
        assert compat_by_name[tool_name] == base_by_name[tool_name], tool_name


def test_t2_input_schema_is_flat_object_without_oneof_anyof(mcp_server: Any) -> None:
    """Contract :66 -- ``inputSchema`` is a flat ``object`` with no oneOf/anyOf."""
    compat_tools = _require(mcp_server, "compat_tools")
    base_tools = _require(mcp_server, "TOOLS")

    for tool in compat_tools(base_tools):
        schema = tool["inputSchema"]
        assert schema["type"] == "object", tool["name"]
        assert "oneOf" not in schema, tool["name"]
        assert "anyOf" not in schema, tool["name"]


# ---------------------------------------------------------------------------
# T3 -- clearance tightening and the ``"fleet"`` synonym (:74-:83)
# ---------------------------------------------------------------------------


def test_t3_parse_compat_clearance_maps_fleet_to_shared() -> None:
    """Contract :80 -- ``"fleet"`` is a case-insensitive synonym of ``"shared"``."""
    runtime = _require_module("memfw.runtime.fleet_compat")
    parse = _require(runtime, "parse_compat_clearance")

    assert parse("fleet") == frozenset({"shared"})
    assert parse("FLEET") == frozenset({"shared"})
    assert parse("public,shared,fleet") == frozenset({"public", "shared"})


def test_t3_parse_compat_clearance_malformed_falls_back_to_public_only() -> None:
    """Contract :82 -- an illegal token tightens to ``MALFORMED_CLEARANCE``."""
    runtime = _require_module("memfw.runtime.fleet_compat")
    parse = _require(runtime, "parse_compat_clearance")
    malformed = _require(runtime, "MALFORMED_CLEARANCE")

    assert malformed == frozenset({"public"})
    assert parse("bogus") == frozenset({"public"})
    assert parse("public,bogus") == frozenset({"public"})


def test_t3_parse_compat_clearance_unset_returns_none() -> None:
    """Contract :19 / :77 -- an unset clearance hands over to the default."""
    runtime = _require_module("memfw.runtime.fleet_compat")
    parse = _require(runtime, "parse_compat_clearance")

    assert parse(None) is None
    assert parse("") is None


def test_t3_compat_clearance_is_valid_accepts_documented_tokens(mcp_server: Any) -> None:
    """Contract :82 -- the legal clearance tokens are public | shared | fleet | local-private."""
    is_valid = _require(mcp_server, "compat_clearance_is_valid")

    for raw in (None, "", "public", "shared", "fleet", "local-private", "public,shared"):
        assert is_valid(raw) is True, raw


def test_t3_compat_clearance_is_valid_rejects_unknown_and_malformed(mcp_server: Any) -> None:
    """Contract :81-:82 -- ``unknown`` and any other illegal token are rejected."""
    is_valid = _require(mcp_server, "compat_clearance_is_valid")

    for raw in ("unknown", "public,bogus", "bogus"):
        assert is_valid(raw) is False, raw


def test_t3_default_clearance_is_public_and_shared() -> None:
    """Contract :77 -- the default clearance tightens to ``{public, shared}``."""
    runtime = _require_module("memfw.runtime.fleet_compat")
    remote_clearance = _require(runtime, "REMOTE_CLEARANCE")

    assert remote_clearance == frozenset({"public", "shared"})


def test_t3_admits_never_allows_unknown() -> None:
    """Contract :81 -- ``unknown`` is admitted by no clearance at all."""
    runtime = _require_module("memfw.runtime.fleet_compat")
    admits = _require(runtime, "admits")
    remote_clearance = _require(runtime, "REMOTE_CLEARANCE")

    assert admits(remote_clearance, "unknown") is False
    assert admits(frozenset({"public", "shared", "local-private"}), "unknown") is False


def test_t3_admits_never_allows_local_private_by_default() -> None:
    """Contract :81 -- ``local-private`` needs an explicit clearance."""
    runtime = _require_module("memfw.runtime.fleet_compat")
    admits = _require(runtime, "admits")
    remote_clearance = _require(runtime, "REMOTE_CLEARANCE")

    assert admits(remote_clearance, "local-private") is False


def test_t3_admits_allows_shared_by_default() -> None:
    """Contract :77 -- ``shared`` stays inside the default clearance."""
    runtime = _require_module("memfw.runtime.fleet_compat")
    admits = _require(runtime, "admits")
    remote_clearance = _require(runtime, "REMOTE_CLEARANCE")

    assert admits(remote_clearance, "shared") is True


# ---------------------------------------------------------------------------
# T4 -- ``operator`` rejection (:93, :89-:92)
# ---------------------------------------------------------------------------


def test_t4_operator_is_rejected_for_app_argument(mcp_server: Any) -> None:
    """Contract :93 -- ``app="operator"`` is refused."""
    validate = _require(mcp_server, "validate_compat_tool_app_args")

    with pytest.raises(ValueError) as excinfo:
        validate({"app": "operator"})
    assert "app" in str(excinfo.value)


def test_t4_operator_is_rejected_for_agent_argument(mcp_server: Any) -> None:
    """Contract :93 -- ``agent="operator"`` is refused."""
    validate = _require(mcp_server, "validate_compat_tool_app_args")

    with pytest.raises(ValueError) as excinfo:
        validate({"agent": "operator"})
    assert "agent" in str(excinfo.value)


def test_t4_operator_is_rejected_for_for_app_argument(mcp_server: Any) -> None:
    """Contract :93 -- ``for_app="operator"`` is refused."""
    validate = _require(mcp_server, "validate_compat_tool_app_args")

    with pytest.raises(ValueError) as excinfo:
        validate({"for_app": "operator"})
    assert "for_app" in str(excinfo.value)


def test_t4_operator_is_rejected_for_for_agent_argument(mcp_server: Any) -> None:
    """Contract :93 -- ``for_agent="operator"`` is refused."""
    validate = _require(mcp_server, "validate_compat_tool_app_args")

    with pytest.raises(ValueError) as excinfo:
        validate({"for_agent": "operator"})
    assert "for_agent" in str(excinfo.value)


def test_t4_operator_is_rejected_for_as_app_argument(mcp_server: Any) -> None:
    """Contract :93 -- ``as_app="operator"`` is refused."""
    validate = _require(mcp_server, "validate_compat_tool_app_args")

    with pytest.raises(ValueError) as excinfo:
        validate({"as_app": "operator"})
    assert "as_app" in str(excinfo.value)


def test_t4_operator_rejection_is_case_insensitive(mcp_server: Any) -> None:
    """Contract :93 -- ``"operator"`` is refused whatever its case is."""
    validate = _require(mcp_server, "validate_compat_tool_app_args")

    with pytest.raises(ValueError):
        validate({"agent": "OPERATOR"})


def test_t4_valid_app_argument_is_accepted(mcp_server: Any) -> None:
    """Contract :93 -- an ordinary caller name passes the guard."""
    validate = _require(mcp_server, "validate_compat_tool_app_args")

    assert validate({"app": "codex"}) is None


def test_t4_startup_app_operator_is_refused(mcp_server: Any, tmp_path: Path) -> None:
    """Contract :92 -- ``app="operator"`` at startup refuses to start."""
    gateway_cls = _require(mcp_server, "Gateway")
    _require(mcp_server, "FleetCompatTools")

    with pytest.raises(ValueError):
        gateway_cls(tmp_path, app="operator", fleet_compat=True)


def test_t4_server_configured_app_overrides_client_info(
    mcp_server: Any, tmp_path: Path
) -> None:
    """Contract :92 -- a server-side ``app`` wins over ``clientInfo.name``."""
    gateway_cls = _require(mcp_server, "Gateway")
    _require(mcp_server, "FleetCompatTools")
    gateway = gateway_cls(tmp_path, app="codex", fleet_compat=True)

    _rpc(gateway, "initialize", {"clientInfo": {"name": "otherapp"}})

    assert gateway.effective_caller_app() == "codex"


def test_t4_first_initialize_locks_caller_app(mcp_server: Any, tmp_path: Path) -> None:
    """Contract :89 -- the first ``initialize`` locks ``caller_app``."""
    gateway_cls = _require(mcp_server, "Gateway")
    _require(mcp_server, "FleetCompatTools")
    gateway = gateway_cls(tmp_path, fleet_compat=True)

    _rpc(gateway, "initialize", {"clientInfo": {"name": "probeapp"}})

    assert gateway.effective_caller_app() == "probeapp"


def test_t4_second_initialize_cannot_rewrite_caller_app(
    mcp_server: Any, tmp_path: Path
) -> None:
    """Contract :91 -- a later ``initialize`` may not change the locked caller."""
    gateway_cls = _require(mcp_server, "Gateway")
    _require(mcp_server, "FleetCompatTools")
    gateway = gateway_cls(tmp_path, fleet_compat=True)

    _rpc(gateway, "initialize", {"clientInfo": {"name": "probeapp"}})
    _rpc(gateway, "initialize", {"clientInfo": {"name": "operator"}})

    assert gateway.effective_caller_app() == "probeapp"


# ---------------------------------------------------------------------------
# T5 -- identifier form validation (:95-:103)
# ---------------------------------------------------------------------------


def test_t5_dash_prefixed_identifier_is_rejected(mcp_server: Any) -> None:
    """Contract :99 -- a leading ``-`` is refused (argument injection)."""
    validate = _require(mcp_server, "validate_compat_tool_app_args")

    for value in ("-rf", "--help", "-"):
        with pytest.raises(ValueError):
            validate({"app": value})


def test_t5_nul_byte_identifier_is_rejected(mcp_server: Any) -> None:
    """Contract :100 -- a NUL byte is refused."""
    validate = _require(mcp_server, "validate_compat_tool_app_args")

    with pytest.raises(ValueError):
        validate({"app": "a\x00b"})


def test_t5_parent_traversal_identifier_is_rejected(mcp_server: Any) -> None:
    """Contract :101 -- a ``..`` segment is refused."""
    validate = _require(mcp_server, "validate_compat_tool_app_args")

    for value in ("../x", "x..y", ".."):
        with pytest.raises(ValueError):
            validate({"app": value})


def test_t5_path_separators_and_absolute_paths_are_rejected(mcp_server: Any) -> None:
    """Contract :102 -- ``\\``, a leading ``/`` and ``~`` are refused."""
    validate = _require(mcp_server, "validate_compat_tool_app_args")

    for value in ("a/b", "a\\b", "/abs", "~root"):
        with pytest.raises(ValueError):
            validate({"app": value})


#: Contract :97 -- the parameters the contract names explicitly, with the
#: arguments each tool needs besides the one under test.
CONTRACT_PARAMETERS = (
    ("conversation_list", "app", {}),
    ("conversation_list", "agent", {}),
    ("conversation_list", "since", {}),
    ("conversation_handoff", "for_app", {"session_id": "s1"}),
    ("conversation_handoff", "for_agent", {"session_id": "s1"}),
    ("conversation_get", "session_id", {}),
    ("memory_get", "path", {}),
    ("memory_get", "memory_id", {}),
    ("memory_propose", "path", {"lifecycle": "retired"}),
    ("memory_propose", "superseded_by", {"lifecycle": "retired", "path": "memories/x.md"}),
    ("okf_propose", "bundle", {"reason": "x"}),
    ("recall", "query", {}),
)

#: Contract :99 -- a leading ``-``.  Every parameter must refuse it.
INJECTION_SHAPES = ("-rf", "a\x00b")

#: Contract :101-:102 -- the path shapes.  A parameter that *is* a path has to
#: refuse them; ``recall.query`` is the ambiguous one (see below).
PATH_SHAPES = ("../x", "a\\b", "/abs/x", "~/x")

#: Contract :99-:102 -- the shapes that have to be refused.
UNSAFE_SHAPES = INJECTION_SHAPES + PATH_SHAPES

#: The parameters whose refusal names them -- the identifier family.  The
#: path-shaped ones (``path``, ``memory_id``, ``bundle``, ``superseded_by``)
#: answer with a generic "not found" / "invalid path" instead, which the
#: contract allows: it demands the *refusal*, not a particular wording.
IDENTIFIER_PARAMETERS = frozenset(
    {"app", "agent", "since", "for_app", "for_agent", "session_id"}
)

#: ``recall.query`` sat in a **contract-internal conflict**:
#:
#: * ``mcp-fleet-compat-v1.md:97`` lists ``recall.query`` among the
#:   parameters that must refuse the path shapes as well;
#: * ``fleet-parity-v1.md`` (the tool-parameter contract, row 9) says
#:   ``recall.query`` must be "a single line, at most 500 characters, and not
#:   start with '-'".
#:
#: Adjudicated 2026-11-24 (openspec change ``fix-mcp-path-nofollow-060``,
#: ``specs/mcp-tools/spec.md``, "``recall.query`` is free text"): Fleet parity
#: wins.  A query SHALL be refused for a leading ``-``, NUL, a line break or
#: more than 500 characters, and SHALL NOT be refused for ``/``, ``..`` or
#: ``\``.  The injection shapes therefore still have to be refused; for the
#: path shapes the refusal assertion below is the opposite of the spec and is
#: marked ``xfail(strict=True)`` -- if the product ever starts refusing a path
#: shape in a query (a Fleet-parity regression) the XPASS fails the suite.
AMBIGUOUS_QUERY_PARAMETERS = frozenset({"query"})

#: The tools whose contract answer is the identical ``not found`` envelope
#: (:114-:119).
NOT_FOUND_TOOLS = frozenset({"memory_get", "memory_propose"})


def _compat_gateway(mcp_server: Any, root: Path) -> Any:
    """A gateway with the Fleet compat layer on, over a synthetic vault."""
    gateway_cls = _require(mcp_server, "Gateway")
    _require(mcp_server, "FleetCompatTools")
    _write_vault_yaml(root, "schema_version: 1\n")
    (root / "memories").mkdir(parents=True, exist_ok=True)
    gateway = gateway_cls(root, fleet_compat=True)
    # The conversation tools read the caller app that ``initialize`` locks.
    _rpc(
        gateway,
        "initialize",
        {
            "clientInfo": {"name": "acceptance-probe", "version": "1"},
            "protocolVersion": "2024-11-05",
        },
    )
    return gateway


def _tool_text(response: dict[str, Any]) -> str:
    """The text of a ``tools/call`` result."""
    for item in response.get("result", {}).get("content") or []:
        if item.get("type") == "text":
            return str(item.get("text", ""))
    return ""


def _is_error(response: dict[str, Any]) -> bool:
    """Is this a failed tool call?"""
    return bool(response.get("result", {}).get("isError"))


@pytest.mark.parametrize(("tool", "parameter", "extra"), CONTRACT_PARAMETERS)
@pytest.mark.parametrize("shape", UNSAFE_SHAPES)
def test_t5_every_contract_parameter_refuses_the_unsafe_shapes(
    mcp_server: Any,
    tmp_path: Path,
    tool: str,
    parameter: str,
    extra: dict[str, Any],
    shape: str,
    request: pytest.FixtureRequest,
) -> None:
    """Contract :97-:102 -- every named parameter refuses every unsafe shape.

    This is T5 **through the server entry point**: the calls go through
    ``Gateway.handle()`` -- the same ``_rpc`` helper this file already uses
    for ``initialize`` and ``tools/call`` -- so no MCP runtime is involved.
    """
    if parameter in AMBIGUOUS_QUERY_PARAMETERS and shape in PATH_SHAPES:
        # Adjudicated for Fleet parity -- see the constant's docstring.
        request.node.add_marker(
            pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason=(
                    "现行 spec（fix-mcp-path-nofollow-060 mcp-tools，2026-11-24 裁定）"
                    "采用 fleet-parity-v1：recall.query 是自由文本，含 / .. \\ 时不得拒绝；"
                    "本断言要求拒绝，与 spec 相反，故 strict 预期失败。"
                ),
            )
        )

    gateway = _compat_gateway(mcp_server, tmp_path)
    arguments = dict(extra)
    arguments[parameter] = shape

    response = _rpc(gateway, "tools/call", {"name": tool, "arguments": arguments})

    assert _is_error(response), (
        f"{tool}({parameter}={shape!r}) 没有被拒绝：{response}"
    )
    if tool in NOT_FOUND_TOOLS:
        # :114 -- the answer must be the identical "not found" envelope.
        assert _tool_text(response) == "not found", (tool, parameter, shape, response)


@pytest.mark.parametrize(
    ("tool", "parameter", "extra"),
    [row for row in CONTRACT_PARAMETERS if row[1] in IDENTIFIER_PARAMETERS],
)
def test_t5_the_rejection_names_the_offending_parameter(
    mcp_server: Any, tmp_path: Path, tool: str, parameter: str, extra: dict[str, Any]
) -> None:
    """The refusal has to say **which** parameter was refused.

    A blanket "invalid" would hide a parameter that stopped being checked.
    Only the identifier family is covered here: the path-shaped parameters
    answer with a generic "not found" / "invalid path", which the contract
    allows (it demands the refusal, not a particular wording).
    """
    gateway = _compat_gateway(mcp_server, tmp_path)
    arguments = dict(extra)
    arguments[parameter] = "-rf"

    response = _rpc(gateway, "tools/call", {"name": tool, "arguments": arguments})

    assert _is_error(response), response
    text = _tool_text(response)
    assert parameter in text, (tool, parameter, text)


def test_t5_missing_and_unsafe_paths_share_one_not_found_envelope(
    mcp_server: Any, tmp_path: Path
) -> None:
    """Contract :114-:119 -- every failure mode answers exactly the same.

    The point of the contract is that a caller cannot tell a missing file
    from a refused path, a symlink or a private file.
    """
    gateway = _compat_gateway(mcp_server, tmp_path)
    answers = set()
    for arguments in (
        {"path": "memories/does-not-exist.md"},
        {"path": "-rf"},
        {"path": "a\x00b"},
        {"path": "../x"},
        {"path": "a\\b"},
        {"path": "/etc/passwd"},
        {"path": "~/x"},
        {"memory_id": "-rf"},
    ):
        response = _rpc(gateway, "tools/call", {"name": "memory_get", "arguments": arguments})
        assert _is_error(response), (arguments, response)
        answers.add(_tool_text(response))
    assert answers == {"not found"}, answers


def test_t5_a_symlinked_parent_directory_is_not_followed(
    mcp_server: Any, tmp_path: Path
) -> None:
    """The spec scenario: a symlinked **parent** directory is not followed.

    ``memory_get(path="a/b.md")`` where ``a`` is a symlink to a directory
    outside the vault root: the answer must be ``not found`` and the outside
    file's content must not appear.
    """
    gateway = _compat_gateway(mcp_server, tmp_path)
    vault = tmp_path
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "b.md").write_text("OUTSIDE-SECRET-CONTENT\n", encoding="utf-8")
    (vault / "memories" / "real").mkdir(parents=True, exist_ok=True)
    (vault / "memories" / "real" / "b.md").write_text("inside\n", encoding="utf-8")
    (vault / "memories" / "a").symlink_to(outside, target_is_directory=True)

    response = _rpc(
        gateway, "tools/call", {"name": "memory_get", "arguments": {"path": "memories/a/b.md"}}
    )

    assert _is_error(response), response
    assert _tool_text(response) == "not found", response
    assert "OUTSIDE-SECRET-CONTENT" not in json.dumps(response)


# ---------------------------------------------------------------------------
# T6 / T7 / T8 / T9 -- need the MCP runtime (see the module docstring)
# ---------------------------------------------------------------------------


#: Contract :107 -- the two ways a tool call can fail.
OK_FALSE_CASES = (
    ("recall", {"query": "-bad"}),
    ("notes_search", {"query": "x", "source": "groove"}),
)
EXCEPTION_CASES = (
    ("conversation_list", {"app": "operator"}),
)


@pytest.mark.parametrize(("tool", "arguments"), OK_FALSE_CASES)
def test_t6_an_ok_false_result_sets_is_error(
    mcp_server: Any, tmp_path: Path, tool: str, arguments: dict[str, Any]
) -> None:
    """Contract :107 -- a handler that returns ``{"ok": false}`` sets isError."""
    gateway = _compat_gateway(mcp_server, tmp_path)

    response = _rpc(gateway, "tools/call", {"name": tool, "arguments": arguments})

    assert _is_error(response), response
    assert '"ok": false' in _tool_text(response), response


@pytest.mark.parametrize(("tool", "arguments"), EXCEPTION_CASES)
def test_t6_a_raised_exception_sets_is_error(
    mcp_server: Any, tmp_path: Path, tool: str, arguments: dict[str, Any]
) -> None:
    """Contract :107 -- a handler that raises sets isError too."""
    gateway = _compat_gateway(mcp_server, tmp_path)

    response = _rpc(gateway, "tools/call", {"name": tool, "arguments": arguments})

    assert _is_error(response), response
    assert _tool_text(response), response


def test_t6_the_error_text_leaks_no_path_and_no_stack_trace(
    mcp_server: Any, tmp_path: Path
) -> None:
    """Contract :108-:110 -- no physical path, no bundle id, no stack trace.

    The forbidden things are named by the contract: the vault root, the notes
    root, ``bundle_path``, ``oldest_pending_id``, SQLite internals and the
    Python stack trace.
    """
    gateway = _compat_gateway(mcp_server, tmp_path)
    vault_root = str(tmp_path)

    for tool, arguments in OK_FALSE_CASES + EXCEPTION_CASES:
        response = _rpc(gateway, "tools/call", {"name": tool, "arguments": arguments})
        text = json.dumps(response, ensure_ascii=False)
        assert vault_root not in text, (tool, text)
        for forbidden in ("bundle_path", "oldest_pending_id", "Traceback", "sqlite3", ".py"):
            assert forbidden not in text, (tool, forbidden, text)


@pytest.mark.skip(
    reason=(
        "契约 §4.1(:127-:146) 的 retrieval_health 断言逐工具返回体，"
        "由 MCP 运行时调用工具后返回；本机未安装 fastmcp/mcp。"
    )
)
def test_t7_retrieval_health_matrix_is_not_covered() -> None:
    """Contract §4.1 (:129-:146) -- per-tool ``retrieval_health``."""
    pytest.skip("见本函数的 skip reason")


@pytest.mark.skip(
    reason=(
        "契约 §4.2(7)(:228-:245) 的 notes_* 源路由除了 MCP 运行时，"
        "还需要一个已配置好的笔记后端（QMD 或本地笔记索引）才能路由到；"
        "本机未安装 fastmcp/mcp，且没有配置好的笔记后端。"
    )
)
def test_t8_notes_source_routing_is_not_covered() -> None:
    """Contract §4.2(7) (:236-:243) -- single-source notes routing."""
    pytest.skip("见本函数的 skip reason")


@pytest.mark.skip(
    reason=(
        "契约 §4.2(5)(6)(14)(15)(16)(:205-:322) 的写暂存与非权威队列语义，"
        "需要 MCP 运行时调用写侧工具、并由服务接好权威库与候选队列；"
        "本机未安装 fastmcp/mcp。"
    )
)
def test_t9_write_staging_and_non_authoritative_queue_are_not_covered() -> None:
    """Contract §4.2(5)/(6)/(15) (:213, :226, :315) -- ``authority: False`` and queues."""
    pytest.skip("见本函数的 skip reason")
