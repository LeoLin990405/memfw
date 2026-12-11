"""0.8.1 step 18 I2: an empty SSH collection must not attach a contradictory body.

``collection=""`` is a valid SSH setting. A detail is the requested note only
when every identity field that is present normalizes to that relative path.
A ``file`` that names another note is a read error even if ``path`` matches,
and so is a detail that has neither ``path`` nor ``file``.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from memfw_adapter_remote.notes_gateway import RemoteNotesGateway
from memfw_adapter_remote.transport import SubprocessJsonTransport

from memfw.core.repository import Repository
from memfw.mcp.server import Gateway

_DOC_COLLECTION = "public-guides"
_PATHS = {"apples.md": "Apples", "pears.md": "Pears"}


def _text(title: str) -> str:
    return f"---\nprivacy: public\n---\n# {title}\n\n{title} public guide.\n"


def _detail(requested: str, shape: str) -> dict[str, str]:
    """Build one read payload. Contradictions are applied only to apples.md."""

    own = _text(_PATHS[requested])
    pears = _text("Pears")
    matched = {
        "file": f"qmd://{_DOC_COLLECTION}/{requested}",
        "path": requested,
        "content": own,
        "privacy": "public",
    }
    if requested != "apples.md" or shape == "match":
        return matched
    if shape == "file_only_same_collection":
        return {"file": f"qmd://{_DOC_COLLECTION}/pears.md", "content": pears, "privacy": "public"}
    if shape == "file_only_other_collection":
        return {"file": "qmd://other/pears.md", "content": pears, "privacy": "public"}
    if shape == "path_match_qmd_file":
        return {
            "path": requested,
            "file": f"qmd://{_DOC_COLLECTION}/pears.md",
            "content": pears,
            "privacy": "public",
        }
    if shape == "path_match_relative_file":
        return {"path": requested, "file": "pears.md", "content": pears, "privacy": "public"}
    if shape == "no_identity":
        return {"content": pears, "privacy": "public"}
    raise AssertionError(shape)


def _section(row: dict[str, Any]) -> str | None:
    sections = row.get("sections") or []
    if not sections:
        return None
    content = sections[0].get("content")
    return str(content) if content is not None else None


def _explore(tmp_path: Path, shape: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    rows = [
        {
            "file": f"qmd://{_DOC_COLLECTION}/{rel}",
            "path": rel,
            "title": title,
            "snippet": title,
            "privacy": "public",
            "score": 0.9,
        }
        for rel, title in _PATHS.items()
    ]

    def ssh(
        _transport: Any,
        payload: dict[str, Any],
        *,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        del timeout_seconds
        if payload["op"] == "notes_search":
            return {"ok": True, "collection": _DOC_COLLECTION, "results": rows}
        assert payload["op"] == "notes_read"
        body = _detail(payload["path"], shape)
        return {"ok": True, "collection": _DOC_COLLECTION, **body}

    def no_io(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("unplanned network")

    monkeypatch.setattr(RemoteNotesGateway, "_call_mcp_tool_locked", no_io)
    monkeypatch.setattr(SubprocessJsonTransport, "call", ssh)
    monkeypatch.setattr(socket.socket, "connect", no_io)
    monkeypatch.setattr(subprocess, "Popen", no_io)
    repo = Repository(tmp_path / "vault")
    repo.init()
    config = repo.read_config()
    config["mcp"] = {
        "fleet_compat": True,
        "notes_gateway": {
            "factory": "memfw_adapter_remote.notes_gateway:notes_gateway_factory",
            "options": {
                "collection": "",
                "clearance": "public",
                "transport": "ssh-stdin-json",
                "ssh_command": [sys.executable],
            },
        },
    }
    repo.configure(config)
    gateway = Gateway(repo.root, fleet_compat=True)
    try:
        responses: list[dict[str, Any]] = []
        gateway.respond = responses.append  # type: ignore[method-assign]
        gateway.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "notes_explore",
                    "arguments": {"source": "qmd", "query": "Public guide", "limit": 2},
                },
            }
        )
        result = responses.pop()["result"]
        assert not result.get("isError"), result
        return dict(json.loads(result["content"][0]["text"]))
    finally:
        gateway.close_notes_gateway()


_CONTRADICTIONS = (
    "file_only_same_collection",
    "file_only_other_collection",
    "path_match_qmd_file",
    "path_match_relative_file",
    "no_identity",
)


@pytest.mark.parametrize("shape", _CONTRADICTIONS)
def test_empty_collection_contradictory_detail_is_read_error(
    tmp_path: Path,
    shape: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _explore(tmp_path, shape, monkeypatch)
    by_path = {row["path"]: row for row in page["results"]}
    apples = by_path["apples.md"]
    pears = by_path["pears.md"]
    assert apples.get("read_error")
    assert "Pears public guide." not in json.dumps(apples)
    assert _section(apples) != "Pears public guide."
    assert pears.get("read_error") in (None, "")
    assert _section(pears) == "Pears public guide."


def test_empty_collection_matching_file_and_path_keeps_each_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _explore(tmp_path, "match", monkeypatch)
    by_path = {row["path"]: row for row in page["results"]}
    assert by_path["apples.md"].get("read_error") in (None, "")
    assert _section(by_path["apples.md"]) == "Apples public guide."
    assert by_path["pears.md"].get("read_error") in (None, "")
    assert _section(by_path["pears.md"]) == "Pears public guide."
