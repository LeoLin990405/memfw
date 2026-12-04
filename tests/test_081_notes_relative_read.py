"""Fleet notes search and explore must agree on collection-relative paths."""

from pathlib import Path

import pytest

from memfw.mcp.server import Gateway
from tests.test_wire_fleet_notes_gateway import _call_tool, _init_vault
from tests.test_wire_fleet_notes_gateway import _loopback_only as _loopback_only


def test_qmd_explore_reads_collection_named_subdirectory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = {
        "demo/example.md": ("Nested Example", "Synthetic nested note body."),
        "example.md": ("Root Example", "Synthetic root note body."),
    }
    rows = [
        {
            "file": f"qmd://demo/{path}",
            "title": title,
            "snippet": "Synthetic example.",
            "score": 0.9,
            "privacy": "public",
            "collection": "demo",
        }
        for path, (title, _) in notes.items()
    ]
    documents = {
        f"qmd://demo/{path}": f"# {title}\n\n{body}\n"
        for path, (title, body) in notes.items()
    }

    from memfw_adapter_remote.fake import FakeQmdMcp

    with FakeQmdMcp(results=rows, documents=documents) as fake_qmd:
        vault = _init_vault(tmp_path / "vault", {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": "memfw_adapter_remote.notes_gateway:notes_gateway_factory",
                    "options": {
                        "backend": "qmd-http",
                        "transport": "ssh-tunnel",
                        "endpoint": fake_qmd.url,
                        "collection": "demo",
                    },
                },
            },
        })
        gateway = Gateway(vault)
        try:
            args = {"query": "example", "limit": 2, "source": "qmd"}
            searched, search_error = _call_tool(gateway, "notes_search", args, capsys=capsys)
            explored, explore_error = _call_tool(gateway, "notes_explore", args, capsys=capsys)
        finally:
            gateway.close_notes_gateway()

        assert not search_error and searched["ok"] is True
        titles = {path: title for path, (title, _) in notes.items()}
        assert {row["path"]: row["title"] for row in searched["results"]} == titles
        assert not explore_error and explored["ok"] is True
        assert {row["path"]: row["title"] for row in explored["results"]} == titles
        assert all("read_error" not in row for row in explored["results"])
        assert {
            row["path"]: (row["headings"][0]["text"], row["sections"][0]["content"])
            for row in explored["results"]
        } == notes
        assert sorted(
            call["params"]["arguments"]["file"]
            for call in fake_qmd.tool_calls()
            if call["params"]["name"] == "get"
        ) == sorted(documents)
