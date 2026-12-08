"""Fleet notes search and explore must agree on collection-relative paths."""

from pathlib import Path
from typing import Any

import pytest

from memfw.mcp.server import Gateway
from memfw.notes.index import NotesIndex
from memfw.notes.retrieval import NotesRetriever
from memfw.runtime.vault_yaml import MAX_VAULT_YAML_BYTES
from tests.test_wire_fleet_notes_gateway import _call_tool, _init_vault, _SyntheticNotesGateway
from tests.test_wire_fleet_notes_gateway import _loopback_only as _loopback_only


def _replace_vault_config(vault: Path) -> None:
    replacement = vault / "replacement.yaml"
    replacement.write_bytes(b"#" + b"x" * MAX_VAULT_YAML_BYTES)
    replacement.replace(vault / "vault.yaml")


def test_remote_explore_keeps_accepted_config_between_search_and_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = _init_vault(tmp_path / "vault", {"mcp": {
        "fleet_compat": True,
        "notes_gateway": {"factory": "tests.test_wire_fleet_notes_gateway:make_synthetic_gateway"},
    }})
    calls: list[str] = []
    search = _SyntheticNotesGateway.search
    read = _SyntheticNotesGateway.read

    def swap_after_search(
        gateway: _SyntheticNotesGateway, query: str, limit: int,
    ) -> list[dict[str, Any]]:
        calls.append("search")
        hits = search(gateway, query, limit)
        _replace_vault_config(vault)
        return hits

    def observe_read(gateway: _SyntheticNotesGateway, path: str) -> str:
        calls.append("read")
        return read(gateway, path)

    monkeypatch.setattr(_SyntheticNotesGateway, "search", swap_after_search)
    monkeypatch.setattr(_SyntheticNotesGateway, "read", observe_read)
    gateway = Gateway(vault)
    try:
        args = {"query": "alpha", "source": "qmd", "limit": 1}
        page, is_error = _call_tool(gateway, "notes_explore", args, capsys=capsys)
        assert not is_error and page["ok"], page
        assert page["results"][0]["headings"][0]["text"] == "Alpha Calibration"
        assert calls == ["search", "read"]

        page, is_error = _call_tool(gateway, "notes_explore", args, capsys=capsys)
        assert is_error and page["reason_code"] == "config_error"
        assert calls == ["search", "read"]
    finally:
        gateway.close_notes_gateway()


@pytest.mark.parametrize("route", ["local", "search-only-qmd"])
def test_explore_reuses_accepted_local_backend_for_details(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    notes_root = tmp_path / "notes"
    notes_root.mkdir()
    (notes_root / "calibration.md").write_text(
        "---\ntitle: Calibration fixture\nprivacy: public\n---\n\n"
        "# Calibration fixture\n\nSynthetic calibration body.\n",
        encoding="utf-8",
    )
    index_path = tmp_path / "notes.sqlite"
    NotesIndex(index_path).index(notes_root)
    vault = _init_vault(tmp_path / "vault", {
        "mcp": {"fleet_compat": True, "notes_allow_local": True},
        "runtime": {"recall": {"notes": {"root": str(notes_root), "index": str(index_path)}}},
    })
    calls: list[str] = []

    class SearchOnly:
        def search(self, query: str, limit: int) -> list[dict[str, Any]]:
            calls.append("search")
            _replace_vault_config(vault)
            return [{
                "path": "calibration.md", "title": "Calibration fixture",
                "snippet": "Synthetic calibration body.", "privacy": "public", "score": 1.0,
            }]

    if route == "local":
        source = "local"
        search = NotesRetriever.search

        def swap_after_local_search(retriever: NotesRetriever, *args: Any, **kwargs: Any) -> Any:
            calls.append("search")
            result = search(retriever, *args, **kwargs)
            _replace_vault_config(vault)
            index_path.unlink()
            return result

        monkeypatch.setattr(NotesRetriever, "search", swap_after_local_search)
        gateway = Gateway(vault)
    else:
        source = "qmd"
        gateway = Gateway(vault, notes_gateway=SearchOnly())
    try:
        args = {"query": "calibration", "source": source, "mode": "fts", "limit": 1}
        page, is_error = _call_tool(gateway, "notes_explore", args, capsys=capsys)
        assert not is_error and page["ok"], page
        assert page["results"][0]["headings"][0]["text"] == "Calibration fixture"
        assert calls == ["search"]

        page, is_error = _call_tool(gateway, "notes_explore", args, capsys=capsys)
        assert is_error and page["reason_code"] == "config_error"
        assert calls == ["search"]
    finally:
        gateway.close_notes_gateway()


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
