"""Regressions for notebook r5: N5 self-name is not identity, and M-d keys.

On tip ``22767ed9`` these fail. An adapter with no ``SPEC.source_name``
publishes its provider name, including a name taken from ``options.label``,
and an allowlist of that name returns rows. A factory that raises while
``source`` is ``synthagent`` records ``degraded`` under ``synthagent``.
"""

from __future__ import annotations

import json
import sys
import types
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
from memfw.runtime.recall_adapters import AdapterEntry, _isolated_failure_name
from tests._notebook_clock import SNAPSHOT_SYNCED_AT, pin_notebook_clock

NB_TITLE = "Synthetic Qubits Notebook"
QUERY = "qubits"
_MOD = "nbcat_r5_undeclared_pointer"
_BOOM = "nbcat_r5_undeclared_boom"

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
        "    label = raw.pop('label', None)",
        "    if isinstance(label, str) and label.strip():",
        "        name = label.strip()",
        "    else:",
        "        name = 'synthagent'",
        "    return _Named(NotebookCatalogProvider(parse_config(raw)), name)",
        "",
    )
)

_BOOM_FACTORY = "\n".join(
    (
        "from collections.abc import Mapping",
        "from typing import Any",
        "def factory(settings: Mapping[str, Any] | None = None):",
        "    raise RuntimeError('synthetic factory failure')",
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


def _entry(tmp_path: Path, *, label: str | None) -> dict[str, Any]:
    snap = tmp_path / "snap"
    _write_snap(snap)
    options: dict[str, Any] = {"snapshot_dir": str(snap), "privacy": "shared"}
    if label is not None:
        options["label"] = label
    return {
        "factory": f"{_MOD}:factory",
        "options": options,
    }


@pytest.mark.parametrize("label", [None, "synthagent"])
def test_undeclared_self_reported_name_is_not_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str | None,
) -> None:
    """N5: provider name and options.label are not the public identity."""

    _install_module(monkeypatch, tmp_path / "thirdparty", _MOD, _FACTORY)
    entry = _entry(tmp_path, label=label)

    open_repo = _vault(tmp_path / "open")
    _configure(open_repo, [entry])
    open_payload = _recall(open_repo)
    assert _titles(open_payload) == [("adapter_0", NB_TITLE)], open_payload
    assert "synthagent" not in {row.get("source") for row in open_payload["results"]}
    assert any(row.get("source") == "memory" for row in open_payload["results"])

    monkeypatch.setenv("MEMFW_ALLOWED_SOURCES", "synthagent")
    blocked = _vault(tmp_path / "blocked")
    _configure(blocked, [entry])
    blocked_payload = _recall(blocked)
    assert _titles(blocked_payload) == [], blocked_payload
    assert blocked_payload["degraded"] == {}, blocked_payload
    assert "synthagent" not in {row.get("source") for row in blocked_payload["results"]}
    assert not any(
        "synthagent" in str(reason) for reason in blocked_payload["retrieval_health"]["reasons"]
    )

    monkeypatch.setenv("MEMFW_ALLOWED_SOURCES", "adapter_0")
    allowed = _vault(tmp_path / "allowed")
    _configure(allowed, [entry])
    allowed_payload = _recall(allowed)
    assert _titles(allowed_payload) == [("adapter_0", NB_TITLE)], allowed_payload


def test_undeclared_load_failure_key_is_adapter_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M-d: a factory error on an undeclared adapter is keyed by index."""

    _install_module(monkeypatch, tmp_path / "boom", _BOOM, _BOOM_FACTORY)
    entry = {"factory": f"{_BOOM}:factory", "source": "synthagent"}

    repo = _vault(tmp_path / "open")
    _configure(repo, [entry])
    payload = _recall(repo)
    assert any(row.get("source") == "memory" for row in payload["results"]), payload
    assert "synthagent" not in payload["degraded"]
    assert payload["degraded"].get("adapter_0") == "source_error:adapter_0"

    monkeypatch.setenv("MEMFW_ALLOWED_SOURCES", "synthagent")
    hidden = _vault(tmp_path / "hidden")
    _configure(hidden, [entry])
    hidden_payload = _recall(hidden)
    assert hidden_payload["degraded"] == {}, hidden_payload
    assert "synthagent" not in json.dumps(hidden_payload["degraded"])
    assert not any(
        "synthagent" in str(reason) for reason in hidden_payload["retrieval_health"]["reasons"]
    )


def test_isolated_failure_name_ignores_config_and_spec_name_when_undeclared() -> None:
    """M-d at the loader: config source and SPEC.name are not the degraded key."""

    entry = AdapterEntry(factory="pkg:factory", source="synthagent")
    module = types.SimpleNamespace(SPEC=types.SimpleNamespace(name="catalog_ext"))
    assert _isolated_failure_name(entry, 0, (), module) == "adapter_0"

    declared = types.SimpleNamespace(
        SPEC=types.SimpleNamespace(name="catalog_ext", source_name="notebooks")
    )
    matching = AdapterEntry(factory="pkg:factory", source="notebooks")
    assert _isolated_failure_name(matching, 3, (), declared) == "notebooks"
