"""SSH notes search and explore preserve collection-relative path identity."""

import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from memfw.mcp.server import Gateway
from tests.test_wire_fleet_notes_gateway import _call_tool, _init_vault


@pytest.mark.parametrize(
    ("field", "prefix"),
    [
        ("path", ""),
        ("path", "qmd://notes-col/"),
        ("file", "qmd://notes-col/"),
        ("file", "notes-col/"),
    ],
    ids=["relative-path", "qmd-path", "qmd-file", "prefixed-file"],
)
def test_ssh_fleet_explore_reads_same_named_subdirectory_and_root(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    prefix: str,
) -> None:
    from memfw_adapter_remote.transport import SubprocessJsonTransport

    notes = {
        "notes-col/example.md": ("Nested Example", "Synthetic nested note body."),
        "example.md": ("Root Example", "Synthetic root note body."),
    }
    rows = [
        {"path": "notes-col/../escaped.md", "title": "Rejected", "privacy": "public", "score": 1},
        {
            "path": "notes-col/%2e%2e/escaped.md",
            "title": "Rejected",
            "privacy": "public",
            "score": 1,
        },
        {
            "path": "notes-col/fleet-memory/forbidden.md",
            "title": "Rejected",
            "privacy": "public",
            "score": 1,
        },
        *(
            {field: f"{prefix}{path}", "title": title, "privacy": "public", "score": 0.9}
            for path, (title, _) in notes.items()
        ),
    ]
    read_paths: list[str] = []

    def reply(
        _transport: SubprocessJsonTransport, payload: Mapping[str, Any], *, timeout_seconds: float,
    ) -> dict[str, Any]:
        assert timeout_seconds > 0
        assert payload["collection"] == "notes-col"
        if payload["op"] == "notes_search":
            return {"ok": True, "collection": "notes-col", "results": rows}
        assert payload["op"] == "notes_read"
        path = payload["path"]
        read_paths.append(path)
        title, body = notes[path]
        return {
            "ok": True,
            "collection": "notes-col",
            "path": path,
            "content": f"# {title}\n\n{body}\n",
        }

    monkeypatch.setattr(SubprocessJsonTransport, "call", reply)
    vault = _init_vault(tmp_path / "vault", {
        "mcp": {
            "fleet_compat": True,
            "notes_gateway": {
                "factory": "memfw_adapter_remote.notes_gateway:notes_gateway_factory",
                "options": {
                    "transport": "ssh-stdin-json",
                    "ssh_command": [sys.executable],
                    "collection": "notes-col",
                },
            },
        },
    })
    gateway = Gateway(vault)
    try:
        args = {"query": "example", "limit": 3, "source": "qmd"}
        searched, search_error = _call_tool(gateway, "notes_search", args, capsys=capsys)
        explored, explore_error = _call_tool(gateway, "notes_explore", args, capsys=capsys)
    finally:
        gateway.close_notes_gateway()

    assert not search_error and searched["ok"] is True
    assert not explore_error and explored["ok"] is True
    titles = {path: title for path, (title, _) in notes.items()}
    assert {row["path"]: row["title"] for row in searched["results"]} == titles
    assert {row["path"]: row["title"] for row in explored["results"]} == titles
    assert all("read_error" not in row for row in explored["results"])
    assert {
        row["path"]: (row["headings"][0]["text"], row["sections"][0]["content"])
        for row in explored["results"]
    } == notes
    assert sorted(read_paths) == sorted(notes)
