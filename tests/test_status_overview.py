"""Unit tests for CLI orchestration. All collectors can be replaced independently."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository

SECTIONS = (
    "memories", "conversations", "notes", "tiers",
    "catalog", "candidates", "retrieval", "cost",
)


def test_status_full_init(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "vault"
    Repository(root).init()
    result = CliRunner().invoke(app, ["status", "--root", str(root), "--full", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["schema"] == "status-overview/1"
    assert payload["overall"] == "ok"
    assert payload["reasons"] == []
    assert set(payload) == {"schema", "overall", "reasons", *SECTIONS}
    for name in SECTIONS:
        assert isinstance(payload[name]["reasons"], list)
    assert payload["conversations"]["state"] == payload["notes"]["state"] == "absent"
    assert payload["cost"]["state"] == "unknown"
    assert payload["retrieval"] == {"state": "not_probed", "reasons": []}


def test_status_full_deadline_and_error_isolate_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.runtime import status_overview

    release = threading.Event()
    slow_started = threading.Event()

    def slow(_root: Path) -> dict[str, Any]:
        slow_started.set()
        release.wait(10)
        return {"state": "ok", "reasons": []}

    def broken(_root: Path) -> dict[str, Any]:
        raise ValueError("synthetic exception body must never reach the caller")

    def healthy(_root: Path) -> dict[str, Any]:
        return {"state": "ok", "reasons": [], "notes": 3}

    def forbidden(_root: Path) -> dict[str, Any]:
        pytest.fail("retrieval collector called without --probe")

    collectors = dict.fromkeys(SECTIONS, healthy)
    collectors.update(memories=slow, conversations=broken, retrieval=forbidden)
    monkeypatch.setattr(status_overview, "_section_collectors", lambda: collectors)
    started = time.monotonic()
    try:
        result = CliRunner().invoke(app, [
            "status", "--full", "--json", "--deadline-ms", "200", "--root", str(tmp_path),
        ])
        elapsed = time.monotonic() - started
        assert slow_started.is_set()
        assert elapsed < 1.5
        assert result.exit_code == 2, result.output
        assert "synthetic exception body" not in result.output
        payload = json.loads(result.stdout)
        assert payload["overall"] == "error"
        assert payload["reasons"] == ["collection_failed", "deadline"]
        assert payload["memories"] == {"state": "degraded", "reasons": ["deadline"]}
        assert payload["conversations"] == {"state": "error", "reasons": ["collection_failed"]}
        assert payload["notes"]["notes"] == 3
        assert payload["retrieval"]["state"] == "not_probed"
    finally:
        release.set()


def test_status_full_probe_exit_and_indented_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.runtime import status_overview

    calls: list[Path] = []

    def healthy(_root: Path) -> dict[str, Any]:
        return {"state": "ok", "reasons": []}

    def probe(root: Path) -> dict[str, Any]:
        calls.append(root)
        return {"state": "degraded", "reasons": ["source_timeout"]}

    collectors = dict.fromkeys(SECTIONS, healthy)
    collectors["retrieval"] = probe
    monkeypatch.setattr(status_overview, "_section_collectors", lambda: collectors)
    result = CliRunner().invoke(app, ["status", "--full", "--probe", "--root", str(tmp_path)])
    assert result.exit_code == 1, result.output
    assert calls == [tmp_path]
    assert '\n  "schema"' in result.stdout
    payload = json.loads(result.stdout)
    assert payload["overall"] == "degraded"
    assert payload["reasons"] == ["source_timeout"]


@pytest.mark.parametrize("value", ["0", "60001"])
def test_status_full_rejects_out_of_range_deadline(value: str) -> None:
    result = CliRunner().invoke(app, ["status", "--full", "--json", "--deadline-ms", value])
    assert result.exit_code == 2
    assert "Invalid value for" in result.output
    assert "range" in result.output


def test_status_full_canary_and_vault_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import sqlite3
    from contextlib import closing

    from memfw.notes.index import NotesIndex
    from memfw.runtime.runtime import Runtime

    canaries = (
        "synthetic-private-memory-and-summary",
        "/fake/private/status-probe.md",
        "status-canary.internal.example",
        "-".join(("sk", "synthetic-status-test-0123456789abcdef")),
    )
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "vault"
    repository = Repository(root)
    repository.init()
    repository.add("Synthetic diagnostic", canaries[0])
    candidate = root / "_candidates" / canaries[2] / "pending.md"
    candidate.parent.mkdir(parents=True)
    candidate.write_text(canaries[0], encoding="utf-8")
    notes_path = root / ".memfw-notes.sqlite"
    NotesIndex(notes_path).initialize()
    with closing(sqlite3.connect(notes_path)) as connection, connection:
        connection.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [(canary, canary) for canary in canaries],
        )

    calls: list[str] = []

    def probe(_runtime: Runtime, query: str, **_kwargs: Any) -> dict[str, Any]:
        calls.append(query)
        return {
            "query": query,
            "results": [{"body": " ".join(canaries)}],
            "retrieval_health": {
                "mode": "empty",
                "reasons": [f"source_error:{canaries[2]}", "empty_degraded"],
            },
        }

    def snapshot() -> dict[Path, tuple[str | None, int]]:
        return {
            path.relative_to(root): (
                hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None,
                path.stat().st_mtime_ns,
            )
            for path in [root, *root.rglob("*")]
        }

    monkeypatch.setattr(Runtime, "recall_query", probe)
    before = snapshot()
    runner = CliRunner()
    args = ["status", "--full", "--json", "--root", str(root)]
    offline = runner.invoke(app, args)
    assert offline.exit_code == 0, offline.output
    assert not calls

    probed = runner.invoke(app, [*args, "--probe"])
    assert probed.exit_code == 1, probed.output
    assert len(calls) == 1
    assert snapshot() == before
    for text in (*canaries, calls[0]):
        assert text not in offline.output + probed.output
    assert json.loads(probed.stdout)["retrieval"]["state"] == "degraded"
