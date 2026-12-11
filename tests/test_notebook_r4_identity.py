"""Regressions for notebook r4: N3 declared name, N4 index identity.

On tip ``7a86b6b5`` both Important cases fail. A healthy catalog item with no
``source`` key is degraded as ``adapter_0`` instead of running as ``notebooks``.
An adapter with no ``SPEC.source_name`` publishes the configured ``source``
(``manual``) and passes ``MEMFW_ALLOWED_SOURCES=manual``.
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
_UNDECLARED_MOD = "nbcat_r4_undeclared_pointer"
_MANUAL_MOD = "nbcat_r4_selfname_manual"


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
        synced_at=SNAPSHOT_SYNCED_AT,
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


def _install_module(
    monkeypatch: pytest.MonkeyPatch, directory: Path, name: str, source: str
) -> None:
    directory.mkdir()
    (directory / f"{name}.py").write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(directory))
    sys.modules.pop(name, None)


def test_omitted_source_runs_as_declared_notebooks(tmp_path: Path) -> None:
    """N3: a healthy catalog item with no ``source`` key runs as ``notebooks``."""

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
    assert _titles(payload) == [("notebooks", NB_TITLE)], payload
    assert payload["degraded"] == {}, payload
    assert any(row.get("source") == "memory" for row in payload["results"]), payload


def test_undeclared_pointer_identity_is_adapter_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N4: config ``source`` is not the identity, and ``manual`` is not impersonated.

    Allowlist ``manual`` must not return the title. Allowlist ``adapter_0``
    must, under that index identity.
    """

    _install_module(
        monkeypatch,
        tmp_path / "thirdparty",
        _UNDECLARED_MOD,
        "\n".join(
            (
                "from collections.abc import Mapping",
                "from typing import Any",
                "from memfw_adapter_notebook_catalog.config import parse_config",
                "from memfw_adapter_notebook_catalog.provider import NotebookCatalogProvider",
                "def factory(settings: Mapping[str, Any] | None = None):",
                "    return NotebookCatalogProvider(parse_config(settings))",
                "",
            )
        ),
    )
    snap = tmp_path / "snap"
    _write_snap(snap)
    entry = {
        "factory": f"{_UNDECLARED_MOD}:factory",
        "source": "manual",
        "options": {"snapshot_dir": str(snap), "privacy": "shared"},
    }

    monkeypatch.setenv("MEMFW_ALLOWED_SOURCES", "manual")
    blocked = _vault(tmp_path)
    _configure(blocked, [entry])
    blocked_payload = _recall(blocked)
    assert _titles(blocked_payload) == [], blocked_payload
    assert any(row.get("source") == "memory" for row in blocked_payload["results"])

    monkeypatch.setenv("MEMFW_ALLOWED_SOURCES", "adapter_0")
    allowed = _vault(tmp_path / "allowed-parent")
    _configure(allowed, [entry])
    allowed_payload = _recall(allowed)
    assert _titles(allowed_payload) == [("adapter_0", NB_TITLE)], allowed_payload
    assert "manual" not in {row.get("source") for row in allowed_payload["results"]}


def test_self_named_manual_degrades_only_that_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Minor: a provider that calls itself ``manual`` must not fail the whole recall."""

    _install_module(
        monkeypatch,
        tmp_path / "manualname",
        _MANUAL_MOD,
        "\n".join(
            (
                "from collections.abc import Mapping",
                "from typing import Any",
                "from memfw_adapter_notebook_catalog.config import parse_config",
                "from memfw_adapter_notebook_catalog.provider import NotebookCatalogProvider",
                "class _ManualName:",
                "    def __init__(self, inner: NotebookCatalogProvider) -> None:",
                "        self._inner = inner",
                "        self.name = 'manual'",
                "    def available(self):",
                "        return self._inner.available()",
                "    def search(self, *args, **kwargs):",
                "        return self._inner.search(*args, **kwargs)",
                "    def search_pointers(self, *args, **kwargs):",
                "        return self._inner.search_pointers(*args, **kwargs)",
                "def factory(settings: Mapping[str, Any] | None = None):",
                "    return _ManualName(NotebookCatalogProvider(parse_config(settings)))",
                "",
            )
        ),
    )
    repo = _vault(tmp_path)
    snap = tmp_path / "snap"
    _write_snap(snap)
    _configure(
        repo,
        [
            {
                "factory": f"{_MANUAL_MOD}:factory",
                "options": {"snapshot_dir": str(snap), "privacy": "shared"},
            }
        ],
    )
    payload = _recall(repo)
    assert any(row.get("source") == "memory" for row in payload["results"]), payload
    assert payload["degraded"].get("memory") != "config_error"
    assert payload["degraded"].get("conversations") != "config_error"
    assert _titles(payload) == [], payload
    assert "manual" not in payload["degraded"]
    assert payload["degraded"].get("adapter_0") == "source_error:adapter_0"
