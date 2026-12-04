"""Unit tests for CLI orchestration. All collectors can be replaced independently."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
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
    assert payload["overall"] == {"state": "ok", "reasons": []}
    assert set(payload) == {"schema", "generated_at", "overall", "segments"}
    assert datetime.fromisoformat(payload["generated_at"]).utcoffset().total_seconds() == 0
    assert tuple(payload["segments"]) == SECTIONS
    assert [section["state"] for section in payload["segments"].values()] == [
        "ok", "absent", "absent", "ok", "absent", "ok", "not_probed", "unknown",
    ]
    for section in payload["segments"].values():
        assert set(section) == {"state", "reasons", "data"}


def test_status_full_deadline_and_error_isolate_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.runtime import status_overview

    release = threading.Event()
    order: list[str] = []

    def slow(_root: Path) -> dict[str, Any]:
        order.append("memories")
        release.wait(10)
        return {"state": "ok", "reasons": []}

    def broken(_root: Path) -> dict[str, Any]:
        order.append("conversations")
        raise ValueError("synthetic exception body must never reach the caller")

    def healthy(_root: Path) -> dict[str, Any]:
        order.append("healthy")
        return {"state": "ok", "reasons": [], "notes": 3}

    def forbidden(_root: Path) -> dict[str, Any]:
        pytest.fail("retrieval collector called without --probe")

    collectors = dict.fromkeys(SECTIONS, healthy)
    collectors.update(memories=slow, conversations=broken, retrieval=forbidden)
    monkeypatch.setattr(status_overview, "_section_collectors", lambda **_: collectors)
    started = time.monotonic()
    try:
        result = CliRunner().invoke(app, [
            "status", "--full", "--json", "--deadline-ms", "200", "--root", str(tmp_path),
        ])
        elapsed = time.monotonic() - started
        assert order == ["memories", "conversations", *["healthy"] * 5]
        assert elapsed < 1.5
        assert result.exit_code == 2, result.output
        assert "synthetic exception body" not in result.output
        payload = json.loads(result.stdout)
        assert payload["overall"] == {
            "state": "error", "reasons": ["conversations:corrupt", "memories:deadline"],
        }
        sections = payload["segments"]
        assert sections["memories"] == {"state": "degraded", "reasons": ["deadline"]}
        assert sections["conversations"] == {
            "state": "error", "reasons": ["corrupt"], "data": {},
        }
        assert sections["notes"]["data"]["notes"] == 3
        assert sections["retrieval"]["state"] == "not_probed"
    finally:
        release.set()


def test_status_full_probe_exit_and_view_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.runtime import status_overview

    calls: list[Path] = []

    def healthy(_root: Path) -> dict[str, Any]:
        return {"state": "ok", "reasons": []}

    def probe(root: Path) -> dict[str, Any]:
        calls.append(root)
        return {"state": "degraded", "reasons": ["source_degraded:notes"]}

    collectors = dict.fromkeys(SECTIONS, healthy)
    collectors["retrieval"] = probe
    monkeypatch.setattr(status_overview, "_section_collectors", lambda **_: collectors)
    result = CliRunner().invoke(app, ["status", "--full", "--probe", "--root", str(tmp_path)])
    assert result.exit_code == 1, result.output
    assert calls == [tmp_path]
    assert result.stdout.splitlines()[0] == "总体：degraded retrieval:source_degraded:notes"
    machine = CliRunner().invoke(app, [
        "status", "--full", "--probe", "--root", str(tmp_path), "--json",
    ])
    payload = json.loads(machine.stdout)
    assert payload["overall"] == {
        "state": "degraded", "reasons": ["retrieval:source_degraded:notes"],
    }


def test_status_shares_remaining_time_in_order_after_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.runtime import status_overview

    clock = 0.0
    calls: list[tuple[str, float]] = []

    def prepare(*, runs: int, now: datetime):
        nonlocal clock
        assert runs == 23
        clock += 20
        return {name: name for name in SECTIONS}

    def collect(_root: Path, name: str, until: float, delay_ms: int):
        nonlocal clock
        calls.append((name, until - clock))
        assert delay_ms == 0
        clock += 0.5 if name == "memories" else 0
        return {"state": "ok", "reasons": []}

    monkeypatch.setattr(status_overview, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(status_overview, "_section_collectors", prepare)
    monkeypatch.setattr(status_overview, "_collect_before", collect)
    result = CliRunner().invoke(app, ["status", "--full", "--probe", "--runs", "23"])
    assert result.exit_code == 0, result.output
    assert [name for name, _ in calls] == list(SECTIONS)
    assert [budget for _, budget in calls] == pytest.approx(
        [5 / 8, *(4.5 / sections for sections in range(7, 0, -1))]
    )


@pytest.mark.parametrize(
    ("options", "code"),
    [
        (["--full", "--deadline-ms", "0"], "invalid_deadline_ms"),
        (["--full", "--deadline-ms", "60001"], "invalid_deadline_ms"),
        (["--full", "--deadline-ms", "/private/status.deadline.test"], "invalid_deadline_ms"),
        (["--full", "--deadline-ms"], "invalid_status_arguments"),
        (["--full", "--runs", "0"], "invalid_runs"),
        (["--full", "--runs", "101"], "invalid_runs"),
        (["--full", "--runs", "1.5"], "invalid_runs"),
        (["--full", "--unknown=private.status.host"], "invalid_status_arguments"),
        (["--probe"], "requires_full"),
        (["--deadline-ms", "5000"], "requires_full"),
        (["--runs", "20"], "requires_full"),
        (["--watch"], "requires_full"),
    ],
)
def test_status_argument_errors_are_one_line(options: list[str], code: str) -> None:
    result = CliRunner().invoke(app, ["status", *options], env={"FORCE_COLOR": "1"})
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == f"error: {code}\n"


def test_invalid_overview_clock_has_one_safe_error_line() -> None:
    result = CliRunner().invoke(
        app, ["--now", "/synthetic/private-clock", "status", "--full"],
        env={"NO_COLOR": None, "FORCE_COLOR": "1", "TERM": "xterm-256color"},
    )
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == "error: invalid_now\n"


@pytest.mark.parametrize("testing", ["0", "1"])
def test_status_deadline_is_a_process_exit(tmp_path: Path, testing: str) -> None:
    root = tmp_path / "synthetic-vault"
    Repository(root).init()
    started = time.monotonic()
    result = subprocess.run(
        [
            sys.executable, "-c", "from memfw.cli import app; app(prog_name='memfw')",
            "status", "--full", "--json",
            "--root", str(root), "--deadline-ms", "1000",
        ],
        env={
            "HOME": str(tmp_path / "home"),
            "TMPDIR": str(tmp_path),
            "MEMFW_TESTING": testing,
            "MEMFW_STATUS_SLOW_SEGMENT": "memories:10000",
        },
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    assert time.monotonic() - started < 3
    assert result.returncode == int(testing), result.stderr
    assert result.stderr == ""
    sections = json.loads(result.stdout)["segments"]
    if testing == "1":
        assert sections["memories"] == {"state": "degraded", "reasons": ["deadline"]}
    else:
        assert sections["memories"]["state"] == "ok"
    assert sections["tiers"]["state"] == "ok"
    assert sections["cost"]["state"] == "unknown"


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
    retrieval = json.loads(probed.stdout)["segments"]["retrieval"]
    assert retrieval["state"] == "degraded"
    assert retrieval["reasons"] == ["source_degraded:<host>"]
