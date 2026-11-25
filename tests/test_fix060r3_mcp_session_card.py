"""fix060r3 G3: MCP ``conversations_search`` takes ``with_session_card``.

Same meaning as Python ``ConversationShare.search(with_session_card=True)`` and
CLI ``--with-session-card``, on both MCP handlers:

* the regular handler (``mcp/tools_conversations.py`` via ``mcp/server.py``);
* the Fleet compat handler (``runtime/fleet_compat.py``), reached as
  ``conversations_search`` and as its alias ``conversation_search``.

For each: absent -> the seven contract fields, no card (and the same bytes as
``with_session_card: false``); ``true`` -> a ``session_card`` per item whose
``suggested_start`` is the item ``offset``; a non-boolean -> a tool error the
way that handler already rejects a non-boolean ``with_archive_state``.

Synthetic data only; every store and vault lives under ``tmp_path`` and HOME
is isolated.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from memfw.conversations import open_share
from memfw.mcp.server import Gateway
from tests.conversation_fixtures import make_vault, standard_rows, write_store

SEARCH_FIELDS = ("ref", "app", "session_id", "offset", "role", "ts", "snippet")
CALLER = "kimi"
QUERY = "uploader"

# (gateway kind, tool name): every way an MCP client reaches conversations_search.
ROUTES = (
    ("regular", "conversations_search"),
    ("compat", "conversations_search"),
    ("compat", "conversation_search"),
)
ROUTE_IDS = ("regular", "compat-plural", "compat-alias")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in (
        "MEMFW_MCP_FLEET_COMPAT",
        "MEMFW_MCP_CLEARANCE",
        "MEMFW_APP",
        "MEMFW_SESSION_ID",
        "FLEET_MEMORY_APP",
        "MEMFW_ROOT",
        "MEMFW_EMBEDDING_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    store = write_store(tmp_path / "data" / "conversations.sqlite", standard_rows())
    vault = make_vault(
        tmp_path / "vault",
        {
            "conversation_share": {"enabled": True},
            "conversation_store": {"path": str(store)},
            "conversation_worker": {"state_path": str(tmp_path / "data" / "work.sqlite")},
        },
    )
    return {"vault": vault, "store": store}


def _gateway(env: dict[str, Any], kind: str) -> Gateway:
    return Gateway(env["vault"], app=CALLER, fleet_compat=(kind == "compat"))


def _call(
    gateway: Gateway,
    name: str,
    arguments: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> dict[str, Any]:
    capsys.readouterr()
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    response = json.loads(capsys.readouterr().out.strip())
    assert "error" not in response, response
    return response["result"]  # type: ignore[no-any-return]


def _ok_text(gateway: Gateway, name: str, arguments: dict[str, Any], capsys) -> str:
    result = _call(gateway, name, arguments, capsys)
    assert result["isError"] is False, result
    return str(result["content"][0]["text"])


def _hits(text: str) -> list[dict[str, Any]]:
    payload = json.loads(text)
    assert payload["results"], payload
    return payload["results"]  # type: ignore[no-any-return]


# --- absent: the default shape stays exactly as before ------------------------------


@pytest.mark.parametrize(("kind", "tool"), ROUTES, ids=ROUTE_IDS)
def test_absent_flag_keeps_seven_fields_and_no_card(env, capsys, kind, tool) -> None:
    gateway = _gateway(env, kind)
    plain = _ok_text(gateway, tool, {"query": QUERY}, capsys)
    for hit in _hits(plain):
        assert tuple(hit) == SEARCH_FIELDS
    assert "session_card" not in plain
    # Explicit false and explicit null are the absent call, byte for byte.
    for off in (False, None):
        assert _ok_text(gateway, tool, {"query": QUERY, "with_session_card": off}, capsys) == plain


def test_regular_default_equals_python_default(env, capsys) -> None:
    """The regular handler's default answer is the Python default, unchanged."""

    text = _ok_text(_gateway(env, "regular"), "conversations_search", {"query": QUERY}, capsys)
    direct = open_share(env["vault"], CALLER, store=env["store"]).search(QUERY)
    assert json.loads(text) == json.loads(json.dumps(direct, ensure_ascii=False))


# --- true: each item carries the card, as Python/CLI do -----------------------------


@pytest.mark.parametrize(("kind", "tool"), ROUTES, ids=ROUTE_IDS)
def test_flag_true_adds_a_card_per_item(env, capsys, kind, tool) -> None:
    gateway = _gateway(env, kind)
    plain = _hits(_ok_text(gateway, tool, {"query": QUERY}, capsys))
    carded = _hits(_ok_text(gateway, tool, {"query": QUERY, "with_session_card": True}, capsys))
    assert [hit["ref"] for hit in carded] == [hit["ref"] for hit in plain]
    for hit in carded:
        assert tuple(hit) == (*SEARCH_FIELDS, "session_card")
        card = hit["session_card"]
        assert isinstance(card, dict)
        assert card["suggested_start"] == hit["offset"]
        assert card["app"] == hit["app"]
        assert card["session_id"] == hit["session_id"]


@pytest.mark.parametrize(("kind", "tool"), ROUTES, ids=ROUTE_IDS)
def test_flag_true_with_archive_state_keeps_both(env, capsys, kind, tool) -> None:
    gateway = _gateway(env, kind)
    args = {"query": QUERY, "with_session_card": True, "with_archive_state": True}
    for hit in _hits(_ok_text(gateway, tool, args, capsys)):
        assert tuple(hit) == (*SEARCH_FIELDS, "session_card", "archived")


def test_regular_card_equals_python_card(env, capsys) -> None:
    text = _ok_text(
        _gateway(env, "regular"),
        "conversations_search",
        {"query": QUERY, "with_session_card": True},
        capsys,
    )
    direct = open_share(env["vault"], CALLER, store=env["store"]).search(
        QUERY, with_session_card=True
    )
    assert json.loads(text) == json.loads(json.dumps(direct, ensure_ascii=False))


# --- wrong type: rejected the way a non-boolean with_archive_state is ---------------


@pytest.mark.parametrize(("kind", "tool"), ROUTES, ids=ROUTE_IDS)
@pytest.mark.parametrize("bad", ["true", 1, 0, "yes", [True], {"on": True}])
def test_non_boolean_flag_is_a_tool_error(env, capsys, kind, tool, bad) -> None:
    gateway = _gateway(env, kind)
    result = _call(gateway, tool, {"query": QUERY, "with_session_card": bad}, capsys)
    assert result["isError"] is True, result
    message = str(result["content"][0]["text"])
    assert "with_session_card must be a boolean" in message
    # Same rejection path as the flag the handler already validates.
    sibling = _call(gateway, tool, {"query": QUERY, "with_archive_state": bad}, capsys)
    assert sibling["isError"] is True, sibling
    assert str(sibling["content"][0]["text"]) == message.replace(
        "with_session_card", "with_archive_state"
    )


# --- tools/list: the property is advertised on both surfaces ------------------------


@pytest.mark.parametrize(
    ("kind", "tool"),
    [("regular", "conversations_search"), *ROUTES[1:]],
    ids=ROUTE_IDS,
)
def test_tools_list_advertises_the_flag(env, capsys, kind, tool) -> None:
    gateway = _gateway(env, kind)
    capsys.readouterr()
    gateway.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
    listed = json.loads(capsys.readouterr().out.strip())["result"]["tools"]
    entry = next(item for item in listed if item["name"] == tool)
    prop = entry["inputSchema"]["properties"]["with_session_card"]
    assert prop["type"] == "boolean"
    assert prop["default"] is False
    assert "with_session_card" not in entry["inputSchema"].get("required", [])
