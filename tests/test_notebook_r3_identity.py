"""Regressions for notebook r3: declared source identity, allowlist, load isolation.

These expectations come from the T6 r2 ruling. On the rebased r2 tree they fail:
a configured ``source`` other than the adapter's declaration still labels rows,
a missing module with no ``source`` fail-closes the whole recall, and an
allowlisted-out notebooks item is still reported when its module is missing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from memfw_adapter_notebook_catalog.snapshot import (
    NotebookRecord,
    SourceRecord,
    write_snapshot_atomic,
)

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway

NB_TITLE = "Synthetic Qubits Notebook"
QUERY = "qubits"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_ALLOWED_SOURCES", raising=False)


def _vault(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add(
        "Synthetic Architecture Note",
        "Quantum computing qubits notes for baseline memory recall.",
        memory_id="m-quantum",
        privacy="shared",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo


def _write_snap(snap_dir: Path) -> None:
    write_snapshot_atomic(
        snap_dir,
        [
            NotebookRecord(
                name="notebooks/abc123",
                display_name=NB_TITLE,
                create_time="2026-01-01T00:00:00Z",
                sources=(
                    SourceRecord(
                        name="notebooks/abc123/sources/s1",
                        display_name="Intro to qubits (synthetic)",
                        mime_type="text/plain",
                        state="ACTIVE",
                    ),
                ),
            )
        ],
        synced_at="2026-12-03T05:00:00Z",
        truncated=False,
    )


def _configure(repo: Repository, entries: list[dict[str, Any]]) -> None:
    path = repo.root / "vault.yaml"
    body = path.read_text(encoding="utf-8")
    body += "runtime:\n  recall:\n    adapters: " + json.dumps(entries) + "\n"
    path.write_text(body, encoding="utf-8")


def _recall(repo: Repository) -> dict[str, Any]:
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        Gateway(repo.root, fleet_compat=True).handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "recall", "arguments": {"query": QUERY, "limit": 10}},
            }
        )
    resp = json.loads(buf.getvalue())
    result = resp["result"]
    assert result["isError"] is False, result
    payload = json.loads(result["content"][0]["text"])
    assert payload.get("ok") is True, payload
    return payload


def _titles(payload: dict[str, Any]) -> list[tuple[Any, Any]]:
    return [
        (row.get("source"), row.get("title"))
        for row in payload["results"]
        if row.get("title") == NB_TITLE
    ]


@pytest.mark.parametrize("renamed", ["catalog", "nb2", "manual"])
def test_renamed_source_does_not_bypass_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renamed: str
) -> None:
    monkeypatch.setenv("MEMFW_ALLOWED_SOURCES", "manual")
    repo = _vault(tmp_path)
    snap = tmp_path / "snap"
    _write_snap(snap)
    _configure(
        repo,
        [
            {
                "factory": "memfw_adapter_notebook_catalog:factory",
                "source": renamed,
                "options": {"snapshot_dir": str(snap), "privacy": "shared"},
            }
        ],
    )
    payload = _recall(repo)
    assert _titles(payload) == [], payload
    assert any(row.get("source") == "memory" for row in payload["results"]), payload
    assert renamed not in {row.get("source") for row in payload["results"]}


def test_omitted_source_is_not_notebooks(tmp_path: Path) -> None:
    repo = _vault(tmp_path)
    snap = tmp_path / "snap"
    _write_snap(snap)
    _configure(
        repo,
        [
            {
                "factory": "memfw_adapter_notebook_catalog:factory",
                "options": {"snapshot_dir": str(snap), "privacy": "shared"},
            }
        ],
    )
    payload = _recall(repo)
    assert _titles(payload) == [], payload
    assert "notebooks" not in payload["degraded"]
    reasons = payload["retrieval_health"]["reasons"]
    assert not any("notebooks" in str(reason) for reason in reasons), payload
    assert any(row.get("source") == "memory" for row in payload["results"]), payload


def test_missing_module_without_source_returns_memory_rows(tmp_path: Path) -> None:
    repo = _vault(tmp_path)
    _configure(repo, [{"factory": "nonexistent_notebooks_mod_xyz:factory"}])
    payload = _recall(repo)
    assert any(row.get("source") == "memory" for row in payload["results"]), payload
    assert payload["degraded"].get("memory") != "config_error"
    assert "adapter_0" in payload["degraded"]
    blob = json.dumps(payload)
    assert "nonexistent_notebooks_mod_xyz" not in blob
    assert "not_importable" not in blob


def test_excluded_missing_module_is_not_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _vault(tmp_path)
    _configure(
        repo,
        [
            {
                "factory": "memfw_adapter_notebook_catalog.missing_mod:factory",
                "source": "notebooks",
            }
        ],
    )
    open_payload = _recall(repo)
    assert "source_unavailable:notebooks" in open_payload["retrieval_health"]["reasons"]

    monkeypatch.setenv("MEMFW_ALLOWED_SOURCES", "manual")
    hidden = _recall(repo)
    assert "notebooks" not in hidden["degraded"], hidden
    assert "source_unavailable:notebooks" not in hidden["retrieval_health"]["reasons"]
    assert any(row.get("source") == "memory" for row in hidden["results"]), hidden


def test_source_mismatch_is_item_config_error(tmp_path: Path) -> None:
    repo = _vault(tmp_path)
    snap = tmp_path / "snap"
    _write_snap(snap)
    _configure(
        repo,
        [
            {
                "factory": "memfw_adapter_notebook_catalog:factory",
                "source": "catalog",
                "options": {"snapshot_dir": str(snap), "privacy": "shared"},
            }
        ],
    )
    payload = _recall(repo)
    assert _titles(payload) == [], payload
    assert any(row.get("source") == "memory" for row in payload["results"]), payload
    assert payload["degraded"].get("adapter_0") == "config_error"
    assert "catalog" not in payload["degraded"]
