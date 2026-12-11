"""0.8.1 step 19 M-a: a null structuredContent is not an identity.

The outer payload can carry the key with a null value and no path or file.
That is both identities missing, so the read is path_mismatch. The other
note's body must not come back. SSH does not skip this check for an empty
mapping either. An HTTP wrapper whose structuredContent is a real detail
still returns that detail.
"""

from __future__ import annotations

import socket
import sys
from typing import Any

import pytest
from memfw_adapter_remote.config import Settings
from memfw_adapter_remote.notes_gateway import RemoteNotesGateway
from memfw_adapter_remote.transport import SubprocessJsonTransport

PEARS = "Pears public guide.\n"
APPLES = "Apples public guide.\n"


def _http_gateway(
    monkeypatch: pytest.MonkeyPatch, result: dict[str, Any],
) -> RemoteNotesGateway:
    def http(
        _gateway: Any, op: str, args: dict[str, Any], *, deadline: float,
    ) -> dict[str, Any]:
        del deadline, args
        assert op == "get"
        return result

    def no_io(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("unplanned network")

    monkeypatch.setattr(RemoteNotesGateway, "_call_mcp_tool_locked", http)
    monkeypatch.setattr(socket.socket, "connect", no_io)
    settings = Settings(
        backend="qmd-http",
        transport="ssh-tunnel",
        endpoint="http://127.0.0.1:65530",
        collection="",
        clearance=frozenset({"public"}),
    )
    return RemoteNotesGateway(settings)


def _ssh_gateway(
    monkeypatch: pytest.MonkeyPatch, resp: dict[str, Any],
) -> RemoteNotesGateway:
    def ssh(
        _transport: Any, payload: dict[str, Any], *, timeout_seconds: float,
    ) -> dict[str, Any]:
        del timeout_seconds
        assert payload["op"] == "notes_read"
        assert payload["path"] == "apples.md"
        return resp

    monkeypatch.setattr(SubprocessJsonTransport, "call", ssh)
    settings = Settings(
        backend="ssh-stdin-json",
        transport="ssh-stdin-json",
        ssh_argv=(sys.executable,),
        collection="",
        clearance=frozenset({"public"}),
    )
    return RemoteNotesGateway(settings)


def test_http_null_structured_content_is_path_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = _http_gateway(monkeypatch, {
        "structuredContent": None,
        "content": [{"type": "text", "text": PEARS}],
        "privacy": "public",
    })
    try:
        with pytest.raises(RuntimeError, match="path_mismatch"):
            gateway.read("apples.md")
    finally:
        gateway.close()


def test_ssh_null_structured_content_is_path_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = _ssh_gateway(monkeypatch, {
        "ok": True,
        "content": PEARS,
        "privacy": "public",
        "structuredContent": None,
    })
    try:
        with pytest.raises(RuntimeError, match="path_mismatch"):
            gateway.read("apples.md")
    finally:
        gateway.close()


def test_ssh_empty_structured_content_is_path_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = _ssh_gateway(monkeypatch, {
        "ok": True,
        "content": PEARS,
        "privacy": "public",
        "structuredContent": {},
    })
    try:
        with pytest.raises(RuntimeError, match="path_mismatch"):
            gateway.read("apples.md")
    finally:
        gateway.close()


def test_http_mapping_wrapper_still_returns_the_requested_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = _http_gateway(monkeypatch, {
        "structuredContent": {
            "file": "apples.md",
            "path": "apples.md",
            "content": APPLES,
            "privacy": "public",
        },
        "content": [{"type": "text", "text": PEARS}],
    })
    try:
        text = gateway.read("apples.md")
    finally:
        gateway.close()
    assert APPLES in text
    assert PEARS not in text
