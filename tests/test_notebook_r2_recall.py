"""r2 regressions for allowlist, identity, numeric degrade, raw score, and CLI exclusion."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from memfw_adapter_notebook_catalog.provider import NotebookCatalogProvider
from memfw_adapter_notebook_catalog.snapshot import (
    NotebookRecord,
    SourceRecord,
    write_snapshot_atomic,
)
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.runtime import build_runtime
from memfw.runtime.fleet_compat import FleetCompatEngine
from memfw.runtime.notes_gateway_loader import PendingGatewayCall
from memfw.runtime.runtime import _PointerAdapterHandle, _PointerAdapterResult
from memfw.runtime.settings import resolve_settings
from tests._notebook_clock import SNAPSHOT_SYNCED_AT, pin_notebook_clock


@pytest.fixture(autouse=True)
def _pinned_notebook_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_notebook_clock(monkeypatch)


class _Gateway:
    def __init__(
        self,
        root: Path,
        runtime: Any,
        allowed_sources: tuple[str, ...] | None = None,
    ) -> None:
        self.root = root
        self.runtime = runtime
        self.allowed_sources = allowed_sources
        self.app = ""
        self._notes_gateway = None
        self._locked_caller_app = ""
        self._initialize_seen = False
        self._operator_init_rejected = False


def _vault(root: Path) -> Repository:
    root.mkdir(parents=True, exist_ok=True)
    repo = Repository(root)
    repo.init()
    repo.add(
        "Synthetic Qubits Reading",
        "A synthetic qubits marker for notebook recall.",
        memory_id="mem-r2-01",
        privacy="public",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo


def _write_adapters(repo: Repository, entries: list[dict[str, Any]]) -> None:
    path = repo.root / "vault.yaml"
    text = path.read_text(encoding="utf-8")
    if not text.endswith("\n"):
        text += "\n"
    path.write_text(
        text + "runtime:\n  recall:\n    adapters: " + json.dumps(entries) + "\n",
        encoding="utf-8",
    )


def _snap(directory: Path) -> None:
    write_snapshot_atomic(
        directory,
        [
            NotebookRecord(
                name="notebooks/abc123",
                display_name="Synthetic Qubits Reading",
                sources=(
                    SourceRecord(
                        name="notebooks/abc123/sources/s1",
                        display_name="qubits source",
                    ),
                ),
            )
        ],
        synced_at=SNAPSHOT_SYNCED_AT,
        truncated=False,
    )


def _recall(repo: Repository, allowed: tuple[str, ...] | None = None) -> dict[str, Any]:
    runtime = build_runtime(repo.root, record_access=False, allowed_sources=allowed or ())
    engine = FleetCompatEngine(
        _Gateway(repo.root, runtime, allowed),
        client_message=lambda msg, _root: msg,
    )
    return engine.handlers()["recall"]({"query": "qubits", "limit": 10})


def _entry(**extra: Any) -> dict[str, Any]:
    item = {
        "factory": "memfw_adapter_notebook_catalog:factory",
        "source": "notebooks",
        "options": extra.pop("options"),
        "weight": extra.pop("weight", 1.0),
    }
    item.update(extra)
    return item


def test_allowlist_skips_notebooks_without_calling_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}
    original = NotebookCatalogProvider.available

    def _count(self: NotebookCatalogProvider) -> Any:
        calls["n"] += 1
        return original(self)

    monkeypatch.setattr(NotebookCatalogProvider, "available", _count)
    snap = tmp_path / "empty-snap"
    snap.mkdir()
    repo = _vault(tmp_path / "vault")
    _write_adapters(repo, [_entry(options={"snapshot_dir": str(snap), "privacy": "shared"})])
    denied = _recall(repo, ("memory",))
    assert calls["n"] == 0
    assert "notebooks" not in denied["degraded"]
    assert all(row.get("source") != "notebooks" for row in denied["results"])
    assert "source_unavailable:notebooks" not in denied["retrieval_health"]["reasons"]

    calls["n"] = 0
    _recall(repo, ("notebooks",))
    assert calls["n"] == 1

    calls["n"] = 0
    _recall(repo, ())
    assert calls["n"] == 1

    parsed = resolve_settings(environ={"MEMFW_ALLOWED_SOURCES": " notebooks "})
    assert parsed.allowed_sources == ("notebooks",)
    calls["n"] = 0
    _recall(repo, parsed.allowed_sources)
    assert calls["n"] == 1


def test_import_failure_uses_configured_source_not_package_name(tmp_path: Path) -> None:
    repo = _vault(tmp_path / "vault")
    _write_adapters(
        repo,
        [
            {"factory": "no_such_notebooks_mod_r2:factory", "source": "notebooks"},
            {"factory": "no_such_other_mod_r2:factory"},
        ],
    )
    payload = _recall(repo)
    assert payload["ok"] is True
    assert any(row.get("source") == "memory" for row in payload["results"])
    assert payload["degraded"]["notebooks"] == "source_error:notebooks"
    assert "source_unavailable:notebooks" in payload["retrieval_health"]["reasons"]
    assert "source_error:notebooks" in payload["retrieval_health"]["reasons"]
    assert "adapter_1" in payload["degraded"]
    assert "no_such_notebooks_mod_r2" not in json.dumps(payload)
    blob = json.dumps(payload)
    assert "memfw_adapter_notebook_catalog" not in blob


def test_omitted_source_uses_declared_source_name(tmp_path: Path) -> None:
    """A healthy catalog adapter with no config ``source`` runs as ``SPEC.source_name``."""

    repo = _vault(tmp_path / "vault")
    snap = tmp_path / "snap"
    _snap(snap)
    _write_adapters(
        repo,
        [
            {
                "factory": "memfw_adapter_notebook_catalog:factory",
                "options": {"snapshot_dir": str(snap), "privacy": "shared"},
            }
        ],
    )
    payload = _recall(repo)
    assert any(row.get("source") == "notebooks" for row in payload["results"]), payload
    assert "adapter_0" not in payload["degraded"]


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("weight", 10**400, "bad_weight"),
        ("weight", float("inf"), "bad_weight"),
        ("weight", float("nan"), "bad_weight"),
        ("weight", "not-a-number", "bad_weight"),
        ("timeout_s", 10**400, "bad_timeout"),
        ("timeout_s", float("inf"), "bad_timeout"),
        ("timeout_s", float("nan"), "bad_timeout"),
        ("timeout_s", "not-a-number", "bad_timeout"),
    ],
)
def test_bad_number_degrades_only_that_item(
    tmp_path: Path,
    field: str,
    value: Any,
    code: str,
) -> None:
    snap = tmp_path / "snap"
    _snap(snap)
    repo = _vault(tmp_path / "vault")
    healthy = _entry(options={"snapshot_dir": str(snap), "privacy": "shared"})
    bad = {
        "factory": "memfw_adapter_notebook_catalog:factory",
        "source": "sidebad",
        "options": {"snapshot_dir": str(snap), "privacy": "shared"},
        field: value,
    }
    _write_adapters(repo, [healthy, bad])
    payload = _recall(repo)
    blob = json.dumps(payload)
    assert payload["ok"] is True
    assert any(row.get("source") == "notebooks" for row in payload["results"])
    assert any(row.get("source") == "memory" for row in payload["results"])
    assert payload["degraded"]["sidebad"] == code
    assert "10" + "0" * 20 not in blob
    assert "not-a-number" not in blob


def test_public_score_is_provider_raw_value(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snap = tmp_path / "snap"
    _snap(snap)
    original = NotebookCatalogProvider.search_pointers

    def _fixed(self: NotebookCatalogProvider, *args: Any, **kwargs: Any) -> Any:
        rows = list(original(self, *args, **kwargs))
        for row in rows:
            row["score"] = 0.42
        return tuple(rows)

    monkeypatch.setattr(NotebookCatalogProvider, "search_pointers", _fixed)
    repo = _vault(tmp_path / "vault")
    _write_adapters(repo, [_entry(options={"snapshot_dir": str(snap), "privacy": "shared"})])
    payload = _recall(repo)
    rows = [row for row in payload["results"] if row.get("source") == "notebooks"]
    assert len(rows) == 1
    assert rows[0]["score"] == 0.42
    assert "rrf_score" not in rows[0]
    assert set(rows[0]) == {
        "source",
        "title",
        "matched_sources",
        "synced_at",
        "stale",
        "score",
        "okf",
    }


def test_pointer_wait_uses_absolute_deadline() -> None:
    early = PendingGatewayCall()
    early._finish_ok(_PointerAdapterResult(status="ok", code="", rows=({"score": 1},)))
    early._done.set()
    early._finished_monotonic = 100.0
    assert _PointerAdapterHandle(90.0, 110.0, early).wait().status == "ok"

    late = PendingGatewayCall()
    late._finish_ok(_PointerAdapterResult(status="ok", code="", rows=()))
    late._done.set()
    late._finished_monotonic = 120.0
    assert _PointerAdapterHandle(90.0, 110.0, late).wait().status == "timeout"


def test_cli_two_stage_and_native_ignore_notebooks_rows(tmp_path: Path) -> None:
    snap = tmp_path / "snap"
    _snap(snap)
    plain = _vault(tmp_path / "plain")
    with_nb = _vault(tmp_path / "with")
    _write_adapters(with_nb, [_entry(options={"snapshot_dir": str(snap), "privacy": "shared"})])
    runner = CliRunner()
    for mode in ("two_stage", "fts"):
        left = runner.invoke(
            app,
            ["search", "qubits", "--root", str(plain.root), "--mode", mode],
        )
        right = runner.invoke(
            app,
            ["search", "qubits", "--root", str(with_nb.root), "--mode", mode],
        )
        assert left.exit_code == 0
        assert right.exit_code == 0
        assert left.stdout == right.stdout
        assert "notebooks" not in right.stdout


def test_notebook_clock_is_pinned_not_the_wall_clock() -> None:
    # The snapshots above carry a fixed synced_at; on the wall clock they
    # expire 168 h later and every notebook row disappears (2026-12-10).
    from datetime import UTC, datetime

    from memfw_adapter_notebook_catalog.provider import _default_clock

    assert SNAPSHOT_SYNCED_AT == "2026-12-03T05:00:00Z"
    assert _default_clock() == datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
