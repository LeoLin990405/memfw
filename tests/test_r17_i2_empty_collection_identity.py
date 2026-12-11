"""0.8.1 step 17 I2: empty-collection detail identity is per item.

A configured collection name and ``collection=""`` are both valid SSH
settings. qmd-http still requires a non-empty collection at config time;
its empty-collection read path is exercised on the gateway directly.
The audit scratch probe expected the swapped body to be attached. These
tests expect the opposite: that item is a read error, and the other
item keeps its own body.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from memfw_adapter_remote.config import Settings
from memfw_adapter_remote.notes_gateway import RemoteNotesGateway
from memfw_adapter_remote.transport import SubprocessJsonTransport

from memfw.core.repository import Repository
from memfw.mcp.server import Gateway

_DOC_COLLECTION = "public-guides"
_PATHS = {"apples.md": "Apples", "pears.md": "Pears"}


def _text(title: str) -> str:
    return f"---\nprivacy: public\n---\n# {title}\n\n{title} public guide.\n"


def _detail(requested: str, *, swapped: bool) -> dict[str, str]:
    chosen = "pears.md" if swapped and requested == "apples.md" else requested
    title = _PATHS[chosen]
    return {
        "file": f"qmd://{_DOC_COLLECTION}/{chosen}",
        "path": chosen,
        "content": _text(title),
        "privacy": "public",
    }


def _section(row: dict[str, Any]) -> str | None:
    sections = row.get("sections") or []
    if not sections:
        return None
    content = sections[0].get("content")
    return str(content) if content is not None else None


def _explore(
    tmp_path: Path,
    backend: str,
    *,
    collection: str,
    swapped: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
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

    def http(
        _gateway: Any,
        op: str,
        args: dict[str, Any],
        *,
        deadline: float,
    ) -> dict[str, Any]:
        del deadline
        if op == "query":
            return {
                "structuredContent": {"results": rows, "collection": _DOC_COLLECTION},
                "content": [],
            }
        assert op == "get"
        prefix = f"qmd://{collection}/"
        raw_file = args["file"]
        rel = raw_file.removeprefix(prefix) if raw_file.startswith(prefix) else raw_file
        return {"structuredContent": _detail(rel, swapped=swapped), "content": []}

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
        body = _detail(payload["path"], swapped=swapped)
        return {"ok": True, "collection": _DOC_COLLECTION, **body}

    def no_io(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("unplanned network")

    options: dict[str, Any] = {"collection": collection, "clearance": "public"}
    if backend == "http":
        options.update(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": "http://127.0.0.1:65530",
            }
        )
    else:
        options.update({"transport": "ssh-stdin-json", "ssh_command": [sys.executable]})
    monkeypatch.setattr(RemoteNotesGateway, "_call_mcp_tool_locked", http)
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
            "options": options,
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


_EXPLORE_CASES = [
    ("ssh", "public-guides"),
    ("ssh", ""),
    ("http", "public-guides"),
]


@pytest.mark.parametrize(("backend", "collection"), _EXPLORE_CASES)
def test_i2_matching_detail_keeps_each_body(
    tmp_path: Path,
    backend: str,
    collection: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _explore(
        tmp_path,
        backend,
        collection=collection,
        swapped=False,
        monkeypatch=monkeypatch,
    )
    by_path = {row["path"]: row for row in page["results"]}
    assert _section(by_path["apples.md"]) == "Apples public guide."
    assert _section(by_path["pears.md"]) == "Pears public guide."
    assert by_path["apples.md"].get("read_error") in (None, "")
    assert by_path["pears.md"].get("read_error") in (None, "")


@pytest.mark.parametrize(("backend", "collection"), _EXPLORE_CASES)
def test_i2_swapped_detail_is_read_error_for_that_item_only(
    tmp_path: Path,
    backend: str,
    collection: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _explore(
        tmp_path,
        backend,
        collection=collection,
        swapped=True,
        monkeypatch=monkeypatch,
    )
    by_path = {row["path"]: row for row in page["results"]}
    apples = by_path["apples.md"]
    pears = by_path["pears.md"]
    assert apples.get("read_error")
    assert _section(apples) != "Pears public guide."
    assert "Pears public guide." not in json.dumps(apples)
    assert pears.get("read_error") in (None, "")
    assert _section(pears) == "Pears public guide."


def _http_empty_gateway(
    monkeypatch: pytest.MonkeyPatch,
    *,
    swapped: bool,
) -> RemoteNotesGateway:
    def http(
        _gateway: Any,
        op: str,
        args: dict[str, Any],
        *,
        deadline: float,
    ) -> dict[str, Any]:
        del deadline
        assert op == "get"
        return {
            "structuredContent": _detail(args["file"], swapped=swapped),
            "content": [],
        }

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


def test_i2_http_empty_collection_mismatch_is_not_attached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """qmd-http rejects ``collection=""`` in config; the read branch still must not swap."""

    matched = _http_empty_gateway(monkeypatch, swapped=False)
    try:
        apples = matched.read("apples.md")
        pears = matched.read("pears.md")
    finally:
        matched.close()
    assert "Apples public guide." in apples
    assert "Pears public guide." not in apples
    assert "Pears public guide." in pears
    assert "Apples public guide." not in pears

    mismatched = _http_empty_gateway(monkeypatch, swapped=True)
    try:
        with pytest.raises(RuntimeError, match="path_mismatch"):
            mismatched.read("apples.md")
        pears = mismatched.read("pears.md")
    finally:
        mismatched.close()
    assert "Pears public guide." in pears
    assert "Apples public guide." not in pears
