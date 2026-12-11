"""0.8.2 integration M2: load-time dedup uses public identity only.

Before the fix, ``load_adapters_isolated`` deduplicated on the provider's
self-reported ``name`` and on a missing module's configured ``source``. An
undeclared adapter that self-reports ``notebooks`` pushed the real catalog out
as ``adapter_1`` (hidden under a ``notebooks`` allowlist), and a missing module
written as ``source: adapter_1`` pushed out the healthy adapter at index 1.
"""

from __future__ import annotations

import json
import sys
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
from tests._notebook_clock import SNAPSHOT_SYNCED_AT, pin_notebook_clock

NB_TITLE = "Synthetic Qubits Notebook"
QUERY = "qubits"
_MOD = "nbcat_082_selfnamed_pointer"
_MISSING = "nbcat_082_no_such_module_xyz"

_FACTORY = "\n".join(
    (
        "from collections.abc import Mapping",
        "from typing import Any",
        "from memfw_adapter_notebook_catalog.config import parse_config",
        "from memfw_adapter_notebook_catalog.provider import NotebookCatalogProvider",
        "class _Named:",
        "    def __init__(self, inner: NotebookCatalogProvider, name: str) -> None:",
        "        self._inner = inner",
        "        self.name = name",
        "    def available(self):",
        "        return self._inner.available()",
        "    def search(self, *args, **kwargs):",
        "        return self._inner.search(*args, **kwargs)",
        "    def search_pointers(self, *args, **kwargs):",
        "        return self._inner.search_pointers(*args, **kwargs)",
        "def factory(settings: Mapping[str, Any] | None = None):",
        "    raw = dict(settings or {})",
        "    name = raw.pop('self_name', 'synthagent')",
        "    return _Named(NotebookCatalogProvider(parse_config(raw)), name)",
        "",
    )
)


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_ALLOWED_SOURCES", raising=False)
    pin_notebook_clock(monkeypatch)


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


def _snap(directory: Path) -> Path:
    write_snapshot_atomic(
        directory,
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
        synced_at=SNAPSHOT_SYNCED_AT,
        truncated=False,
    )
    return directory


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
    result = json.loads(buf.getvalue())["result"]
    assert result["isError"] is False, result
    payload = json.loads(result["content"][0]["text"])
    assert payload.get("ok") is True, payload
    return payload


def _titles(payload: dict[str, Any]) -> list[Any]:
    return sorted(row.get("source") for row in payload["results"] if row.get("title") == NB_TITLE)


def _install(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    directory.mkdir()
    (directory / f"{_MOD}.py").write_text(_FACTORY, encoding="utf-8")
    monkeypatch.syspath_prepend(str(directory))
    sys.modules.pop(_MOD, None)


def test_self_named_undeclared_adapter_does_not_push_out_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trigger A: item 0 has no SPEC and self-reports ``notebooks``."""

    _install(monkeypatch, tmp_path / "thirdparty")
    snap = _snap(tmp_path / "snap")
    entries = [
        {
            "factory": f"{_MOD}:factory",
            "options": {"snapshot_dir": str(snap), "privacy": "shared", "self_name": "notebooks"},
        },
        {
            "factory": "memfw_adapter_notebook_catalog:factory",
            "options": {"snapshot_dir": str(snap), "privacy": "shared"},
        },
    ]

    repo = _vault(tmp_path / "open")
    _configure(repo, entries)
    payload = _recall(repo)
    assert _titles(payload) == ["adapter_0", "notebooks"], payload
    assert payload["degraded"] == {}, payload

    monkeypatch.setenv("MEMFW_ALLOWED_SOURCES", "notebooks")
    scoped = _vault(tmp_path / "scoped")
    _configure(scoped, entries)
    scoped_payload = _recall(scoped)
    assert _titles(scoped_payload) == ["notebooks"], scoped_payload
    assert scoped_payload["degraded"] == {}, scoped_payload


def test_missing_module_configured_as_adapter_index_does_not_push_out_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trigger B: item 0 is missing with ``source: adapter_1``; item 1 is healthy."""

    _install(monkeypatch, tmp_path / "thirdparty")
    snap = _snap(tmp_path / "snap")
    entries = [
        {"factory": f"{_MISSING}:factory", "source": "adapter_1"},
        {
            "factory": f"{_MOD}:factory",
            "options": {"snapshot_dir": str(snap), "privacy": "shared"},
        },
    ]

    repo = _vault(tmp_path / "open")
    _configure(repo, entries)
    payload = _recall(repo)
    assert _titles(payload) == ["adapter_1"], payload
    assert any(row.get("source") == "memory" for row in payload["results"]), payload
    assert payload["degraded"] == {"adapter_0": "source_error:adapter_0"}, payload
    reasons = payload["retrieval_health"]["reasons"]
    assert "source_error:adapter_0" in reasons
    assert not any(str(reason).endswith(":adapter_1") for reason in reasons), reasons
