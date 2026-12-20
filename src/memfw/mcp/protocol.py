"""JSON-RPC handling for the MCP server: requests, errors and client-safe messages."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from memfw.mcp.base import GatewayBase
from memfw.mcp.schema import INSTRUCTIONS, PROTOCOL, RESOURCES, SERVER_INFO, TOOLS
from memfw.mcp.tools_context import ResourceQueryError
from memfw.runtime.recall_adapters import RecallAdapterError, public_config_token
from memfw.runtime.vault_yaml import VaultYamlReadError

_CONCEPT_ERROR = "alias expansion skipped: a concept file is invalid"
_INTERNAL_ERROR = "internal error (details in server log)"
_INTERNAL_ERROR_PATTERN = re.compile(
    r"(?i)(?:traceback \(most recent|file is not a database|no such table|"
    r"no such column|has no column named|ambiguous column name|"
    r"unable to open database|constraint failed|readonly database|"
    r"database is locked|database disk image|database schema|disk i/o error|"
    r"database or disk is full|like or glob|pattern too complex|"
    r"sqlite3?\.|syntax error near|fts5:|malformed database)"
)


def _client_message(message: str, root: Path) -> str:
    """A message safe to return to an MCP client.

    Errors raised below the gateway (the ontology loader, for one) can name
    absolute vault paths. Those never reach the client: the detail goes to
    stderr and the client gets the message with vault paths made relative,
    or a fixed message when an absolute path would remain. SQLite internal
    errors and tracebacks are also logged to stderr and replaced with a safe
    message.
    """

    text = message
    for base in {str(root.expanduser()), str(root.expanduser().resolve())}:
        if base and base != "/":
            text = text.replace(base.rstrip("/") + "/", "").replace(base, ".")
    has_internal = bool(_INTERNAL_ERROR_PATTERN.search(text))
    has_abs_path = bool(_ABSOLUTE_PATH.search(text))
    if text != message or has_abs_path or has_internal:
        sys.stderr.write(f"memfw MCP: {message}\n")
        sys.stderr.flush()
    if has_internal:
        return _INTERNAL_ERROR
    if has_abs_path:
        return _CONCEPT_ERROR if "concept" in text else _INTERNAL_ERROR
    return text


def _exception_message(exc: Exception, root: Path) -> str:
    """Return a client-safe message for an exception caught at the protocol boundary."""

    if isinstance(exc, VaultYamlReadError):
        # The 0.8.1 envelope: ``config_error`` only. A reader refusal (alias
        # caps, nesting, recursive anchor) keeps its text for the CLI; here
        # only its fixed reason ``bad_option`` reaches the server log, never
        # the text, which can carry key names or value fragments. Other read
        # codes log nothing new, as in 0.8.1.
        if exc.reason == "bad_option":
            sys.stderr.write("memfw MCP config_error: bad_option\n")
            sys.stderr.flush()
        return "config_error"
    if isinstance(exc, RecallAdapterError):
        # Load-time codes share one public token. The internal code stays on exc.
        token = public_config_token(exc)
        if token is not None:
            return token
    if isinstance(exc, sqlite3.Error) or _INTERNAL_ERROR_PATTERN.search(str(exc)):
        sys.stderr.write(f"memfw MCP: {exc}\n")
        sys.stderr.flush()
        return _INTERNAL_ERROR
    return _client_message(str(exc), root)[:500]


_ABSOLUTE_PATH = re.compile(r"(?:^|[\s'\"(=:])(?:/|~/|[A-Za-z]:\\)[^\s'\"]+")


def _flag(arguments: dict[str, Any], key: str, default: bool) -> bool:
    value = arguments.get(key, default)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _rpc_error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


_ENDPOINT_KEYS = frozenset(
    {
        "endpoint",
        "base_url",
        "embedding_endpoint",
        "embedding_url",
        "rerank_endpoint",
        "rerank_url",
        "judge_endpoint",
        "judge_url",
        "rewrite_endpoint",
        "rewrite_url",
        "model_endpoint",
        "openai_base_url",
    }
)


def client_endpoint_fields(arguments: dict[str, Any]) -> list[str]:
    """Return request keys that try to name a model endpoint."""

    found: list[str] = []
    for key in arguments:
        normalized = str(key).strip().lower().replace("-", "_")
        if (
            normalized in _ENDPOINT_KEYS
            or normalized.endswith("_endpoint")
            or normalized.endswith("_url")
        ):
            found.append(str(key))
    return found


def _capabilities() -> dict[str, Any]:
    """``initialize`` capabilities: ``resources`` only when there are resources."""

    capabilities: dict[str, Any] = {"tools": {"listChanged": False}}
    if RESOURCES:
        capabilities["resources"] = {"listChanged": False}
    return capabilities


class ProtocolMixin(GatewayBase):
    """``initialize``, ``tools/*`` and ``resources/*`` over the gateway's handlers."""

    def handlers(self) -> dict[str, Callable[[dict[str, Any]], Any]]:
        """The tool table; ``memfw.mcp.server.Gateway`` defines it."""
        raise NotImplementedError

    def _tool_handler(
        self, name: str, *, started_mono: float,
    ) -> Callable[[dict[str, Any]], Any] | None:
        return self.handlers().get(name)

    def _is_tool_disabled_by_profile(self, name: str) -> bool:
        """True when an active MCP profile/toolset filter disables ``name``."""
        del name
        return False

    def resources(self) -> list[dict[str, Any]]:
        """``resources/list``; ``memfw.mcp.tools_context.ContextTools`` defines it."""
        raise NotImplementedError

    def read_resource(self, uri: str) -> dict[str, Any] | None:
        """``resources/read``; ``None`` for an unknown URI (``ContextTools``)."""
        raise NotImplementedError

    def tools(self) -> list[dict[str, Any]]:
        """``tools/list``: ``TOOLS`` (``memfw.mcp.tools_usage.UsageTools`` may add one)."""
        return TOOLS

    def fleet_compat_enabled(self) -> bool:
        """Whether S4 Fleet compatibility mode is active (default off)."""
        return bool(getattr(self, "_fleet_compat", False))

    def compat_initialize(self, params: dict[str, Any]) -> None:
        """Hook called on ``initialize`` in compat mode (overridden by FleetCompatTools)."""
        del params

    def respond(self, payload: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    def handle(self, message: Any) -> None:
        started_mono = time.monotonic()
        if isinstance(message, list):
            if not message:
                self.respond(_rpc_error(None, -32600, "invalid request"))
                return
            for item in message:
                if isinstance(item, dict):
                    self.handle(item)
                else:
                    self.respond(_rpc_error(None, -32600, "invalid request"))
            return
        if not isinstance(message, dict):
            self.respond(_rpc_error(None, -32600, "invalid request"))
            return
        method = message.get("method")
        msg_id = message.get("id")
        params = message.get("params", None)
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if msg_id is not None:
                self.respond(_rpc_error(msg_id, -32602, "invalid params"))
            return
        if method == "initialize":
            if self.fleet_compat_enabled():
                self.compat_initialize(params)
            self.respond(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": PROTOCOL,
                        "capabilities": _capabilities(),
                        "serverInfo": SERVER_INFO,
                        "instructions": INSTRUCTIONS,
                    },
                }
            )
            return
        if method in ("notifications/initialized", "initialized"):
            return
        if method == "ping":
            self.respond({"jsonrpc": "2.0", "id": msg_id, "result": {}})
            return
        if method == "tools/list":
            self.respond({"jsonrpc": "2.0", "id": msg_id, "result": {"tools": self.tools()}})
            return
        if method == "resources/list" and RESOURCES:
            self.respond(
                {"jsonrpc": "2.0", "id": msg_id, "result": {"resources": self.resources()}}
            )
            return
        if method == "resources/read" and RESOURCES:
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri:
                self.respond(_rpc_error(msg_id, -32602, "invalid params"))
                return
            try:
                result = self.read_resource(uri)
            except ResourceQueryError:
                self.respond(_rpc_error(msg_id, -32602, "invalid params"))
                return
            except Exception as exc:  # pragma: no cover - protocol boundary
                text = _exception_message(exc, self.root)
                self.respond(_rpc_error(msg_id, -32603, text))
                return
            if result is None:
                self.respond(_rpc_error(msg_id, -32002, "resource not found"))
                return
            self.respond({"jsonrpc": "2.0", "id": msg_id, "result": result})
            return
        if method == "tools/call":
            name = str(params.get("name") or "")
            if self._is_tool_disabled_by_profile(name):
                self.respond(_rpc_error(msg_id, -32601, f"tool_not_enabled: {name}"))
                return
            handler = self._tool_handler(name, started_mono=started_mono)
            if handler is None:
                self.respond(_rpc_error(msg_id, -32601, f"unknown tool: {name}"))
                return
            if "arguments" not in params or params["arguments"] is None:
                arguments: Any = {}
            else:
                arguments = params["arguments"]
            if not isinstance(arguments, dict):
                self.respond(_rpc_error(msg_id, -32602, "invalid params"))
                return
            if client_endpoint_fields(arguments):
                self.respond(_rpc_error(msg_id, -32602, "endpoint fields are not accepted"))
                return
            try:
                result = handler(arguments)
                is_error = (
                    self.fleet_compat_enabled()
                    and isinstance(result, dict)
                    and result.get("ok") is False
                )
                self.respond(
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(result, ensure_ascii=False),
                                }
                            ],
                            "isError": is_error,
                        },
                    }
                )
            except Exception as exc:  # pragma: no cover - protocol boundary
                text = _exception_message(exc, self.root)
                self.respond(
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "content": [{"type": "text", "text": text}],
                            "isError": True,
                        },
                    }
                )
            return
        if msg_id is not None:
            self.respond(_rpc_error(msg_id, -32601, f"unknown method: {method}"))
