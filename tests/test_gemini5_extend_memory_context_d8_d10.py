"""TDD unit tests for extend-memory-context D8 (closing/writeback), D9 (metering), D10 (CLI)."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.context import TASK_SLOT
from memfw.context.writeback import WRITEBACK_GENERATORS, WritebackContext
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.ports.testing import tree_digest
from memfw.runtime import build_runtime
from memfw.usage import SqliteUsageSink, projection_path

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))


def _make_vault(
    tmp_path: Path,
    *,
    extended: bool = True,
    recall: bool = False,
    metering: bool = False,
    usage_enabled: bool = False,
    task_file: Path | None = None,
) -> Repository:
    vault = tmp_path / "vault"
    repo = Repository(vault, clock=lambda: NOW)
    repo.init()
    repo.add(
        "Anchor 1", "Synthetic rule 1", memory_id="m-0001", layer=Layer.ANCHOR, privacy="shared"
    )
    repo.add(
        "Anchor 2", "Synthetic rule 2", memory_id="m-0002", layer=Layer.ANCHOR, privacy="shared"
    )
    repo.add(
        "Proc 1", "Synthetic proc 1", memory_id="p-0001", memory_type="procedural", privacy="shared"
    )
    cfg = repo.read_config()
    ctx: dict[str, Any] = {}
    if extended:
        ctx["extended"] = True
    if recall:
        ctx["recall"] = True
    if metering:
        ctx["metering"] = True
    if task_file is not None:
        ctx["task"] = {"view_file": str(task_file), "privacy": "shared"}
    runtime_cfg: dict[str, Any] = {}
    if ctx:
        runtime_cfg["context"] = ctx
    if usage_enabled:
        runtime_cfg["usage"] = {"enabled": True}
    if runtime_cfg:
        cfg["runtime"] = runtime_cfg
    repo.configure(cfg)
    return repo


def _write_tasks(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "schema": "memfw-task-view/1",
                "generated_at": "2026-11-20T12:00:00+00:00",
                "tasks": [
                    {
                        "id": "t-1",
                        "title": "Synthetic Task 1",
                        "status": "in_progress",
                        "next_step": "Verify synthetic closing",
                        "updated_at": "2026-11-20T11:00:00+00:00",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


# --- D8: phase closing & WRITEBACK_GENERATORS ---------------------------------


def test_d8_closing_advisory_and_writes_nothing_to_vault(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path, extended=True, metering=False)
    before_vault = tree_digest(repo.root)
    events_path = repo.root / "events.jsonl"
    before_events_mtime = os.stat(events_path).st_mtime_ns
    cand_dir = repo.root / "_candidates"
    cand_existed = cand_dir.exists()

    rt = build_runtime(repo.root)
    res = rt.memory_context(
        v=2, phase="closing", session_ref="synthetic-session-1", app="alpha", now=NOW
    )
    assert res["v"] == 2
    assert res["phase"] == "closing"
    assert res["generated_at"] == NOW.isoformat()
    assert "slots" not in res
    assert "pack_version" not in res
    assert "retrieval_health" not in res

    wb = res["writeback"]
    assert wb["schema"] == "memfw-writeback/1"
    assert wb["advisory"] is True
    assert wb["generator"] == "free"
    assert wb["cited_ids"] == []
    assert wb["cited_basis"] == "unavailable"
    suggestions = wb["suggestions"]
    assert [s["kind"] for s in suggestions] == ["fact", "experience", "decision"]
    for s in suggestions:
        assert "text" not in s
        assert isinstance(s["hint"], str) and s["hint"]
        assert s["evidence"] == []
        assert s["tool"] == "memory_remember"

    assert tree_digest(repo.root) == before_vault
    assert os.stat(events_path).st_mtime_ns == before_events_mtime
    assert cand_dir.exists() == cand_existed


def test_d8_closing_with_metering_cited_ids_and_evidence_excludes_task(tmp_path: Path) -> None:
    task_file = tmp_path / "tasks.json"
    _write_tasks(task_file)
    repo = _make_vault(
        tmp_path, extended=True, metering=True, usage_enabled=True, task_file=task_file
    )
    rt = build_runtime(repo.root)
    rt.usage_clock = lambda: NOW

    start = rt.memory_context(
        v=2,
        phase="start",
        slots=["core", TASK_SLOT],
        session_ref="synthetic-session-1",
        app="alpha",
        now=NOW,
    )
    returned_ids = [e["id"] for s in start["slots"] for e in s["entries"]]
    assert returned_ids == ["m-0001", "m-0002", "p-0001", "task:t-1"]

    # Report two memory ids and one task id.
    rt.memory_used(["m-0001", "m-0002", "task:t-1"], "synthetic-session-1", app="alpha")

    closing = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="synthetic-session-1",
        app="alpha",
        now=NOW + timedelta(minutes=1),
    )
    wb = closing["writeback"]
    assert wb["cited_basis"] == "metering"
    assert wb["cited_ids"] == ["m-0001", "m-0002", "p-0001", "task:t-1"]
    for s in wb["suggestions"]:
        assert "text" not in s
        # task:t-1 is excluded from evidence; memory ids are rewritten as mem:<id>.
        assert s["evidence"] == ["mem:m-0001", "mem:m-0002"]


def test_d8_writeback_generator_registry_extensibility(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path, extended=True)

    class ProbeGenerator:
        def applicable(self, ctx: WritebackContext) -> bool:
            return ctx.session_ref == "probe-1"

        def generate(self, ctx: WritebackContext) -> Sequence[Mapping[str, Any]]:
            del ctx
            return [
                {
                    "kind": "fact",
                    "text": "合成结论",
                    "evidence": ["mem:m-0001"],
                    "tool": "memory_remember",
                }
            ]

    generators = {"probe": ProbeGenerator(), **WRITEBACK_GENERATORS}
    rt = build_runtime(repo.root, writeback_generators=generators)

    r1 = rt.memory_context(v=2, phase="closing", session_ref="probe-1", app="alpha", now=NOW)
    assert r1["writeback"]["schema"] == "memfw-writeback/1"
    assert r1["writeback"]["advisory"] is True
    assert r1["writeback"]["generator"] == "probe"
    assert r1["writeback"]["suggestions"] == [
        {
            "kind": "fact",
            "text": "合成结论",
            "evidence": ["mem:m-0001"],
            "tool": "memory_remember",
        }
    ]

    r2 = rt.memory_context(v=2, phase="closing", session_ref="other-1", app="alpha", now=NOW)
    assert r2["writeback"]["generator"] == "free"
    assert [s["kind"] for s in r2["writeback"]["suggestions"]] == [
        "fact",
        "experience",
        "decision",
    ]


# --- D9: metering privacy, retention, swallow errors, memory_used items -------


def test_d9_metering_stores_no_text_and_respects_off_and_v1(tmp_path: Path) -> None:
    marker = "ZQX-synthetic-marker"
    repo = _make_vault(tmp_path, extended=True, recall=True, metering=True, usage_enabled=True)
    repo.add(f"Title {marker}", f"Body with {marker} content", memory_id="m-mark", privacy="shared")
    rt = build_runtime(repo.root, record_access=False)
    rt.usage_clock = lambda: NOW

    # v=1 must not create or write usage store.
    store_path = projection_path(repo.root)
    rt.memory_context(v=1, app="alpha", now=NOW)
    assert not store_path.exists()

    # v=2 phase=query writes ids only, never query/title/body.
    rt.memory_context(
        v=2,
        phase="query",
        query=marker,
        session_ref="sess-q",
        app="alpha",
        now=NOW,
    )
    assert store_path.is_file()
    raw_bytes = store_path.read_bytes()
    assert marker.encode() not in raw_bytes
    assert b"m-mark" in raw_bytes


def test_d9_metering_retention_and_permissions(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path, extended=True, metering=True, usage_enabled=True)
    store_path = projection_path(repo.root)
    sink = SqliteUsageSink(store_path)
    old_time = NOW - timedelta(days=91)
    sink.record_context_assembly(
        at=old_time,
        app="alpha",
        session_ref="old-sess",
        phase="start",
        pack_version="0" * 64,
        call_id="old-call",
        slots=[("core", 10, 0, "", 2000, ("m-0001",))],
    )
    rt = build_runtime(repo.root)
    rt.usage_clock = lambda: NOW
    rt.memory_context(v=2, slots=["core"], session_ref="new-sess", app="alpha", now=NOW)

    with sqlite3.connect(store_path) as conn:
        sessions = [
            r[0] for r in conn.execute("SELECT session_ref FROM context_assemblies").fetchall()
        ]
    assert "old-sess" not in sessions
    assert "new-sess" in sessions
    assert stat.S_IMODE(os.lstat(store_path).st_mode) == 0o600
    assert stat.S_IMODE(os.lstat(store_path.parent).st_mode) == 0o700


def test_d9_metering_write_failure_swallowed_byte_identical(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path, extended=True, metering=True, usage_enabled=True)
    rt = build_runtime(repo.root)
    rt.usage_clock = lambda: NOW
    good = rt.memory_context(v=2, slots=["core"], session_ref="s1", app="alpha", now=NOW)

    # Replace usage store path with a directory so writing fails.
    store_path = projection_path(repo.root)
    store_path.unlink()
    store_path.mkdir()

    res = rt.memory_context(v=2, slots=["core"], session_ref="s1", app="alpha", now=NOW)
    assert json.dumps(res, ensure_ascii=False) == json.dumps(good, ensure_ascii=False)


def test_d9_memory_used_accepts_returned_non_memory_item_ids_scoped_by_session_and_app(
    tmp_path: Path,
) -> None:
    task_file = tmp_path / "tasks.json"
    _write_tasks(task_file)
    repo = _make_vault(
        tmp_path, extended=True, metering=True, usage_enabled=True, task_file=task_file
    )
    rt = build_runtime(repo.root)
    rt.usage_clock = lambda: NOW

    rt.memory_context(
        v=2,
        phase="start",
        slots=[TASK_SLOT],
        session_ref="synthetic-session-2",
        app="alpha",
        now=NOW,
    )

    out1 = rt.memory_used(["task:t-1", "task:t-9"], "synthetic-session-2", app="alpha")
    assert out1 == {"ok": True}
    store_path = projection_path(repo.root)
    with sqlite3.connect(store_path) as conn:
        rows1 = conn.execute("SELECT item_id, session_ref, app FROM used_items").fetchall()
    assert rows1 == [("task:t-1", "synthetic-session-2", "alpha")]

    # Different session must not record.
    out2 = rt.memory_used(["task:t-1"], "synthetic-session-3", app="alpha")
    assert out2 == {"ok": True}
    # Different app must not record.
    out3 = rt.memory_used(["task:t-1"], "synthetic-session-2", app="beta")
    assert out3 == {"ok": True}
    with sqlite3.connect(store_path) as conn:
        rows2 = conn.execute("SELECT item_id, session_ref, app FROM used_items").fetchall()
    assert rows2 == [("task:t-1", "synthetic-session-2", "alpha")]


# --- D10: memfw eval context-usage CLI ----------------------------------------


def test_d10_cli_context_usage_summary_privacy_and_mtime_unchanged(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path, extended=True, metering=True, usage_enabled=True)
    store_path = projection_path(repo.root)
    sink = SqliteUsageSink(store_path)
    recent = datetime.now(UTC) - timedelta(hours=1)

    # Session 1: 6 returned ids, 2 reported (1 memory + 1 item).
    sink.record_context_assembly(
        at=recent,
        app="secretapp-alpha",
        session_ref="secret-sess-one",
        phase="start",
        pack_version="a" * 64,
        call_id="c1",
        slots=[
            ("core", 100, 0, "", 2000, ("m-id-1", "m-id-2", "m-id-3")),
            ("task", 40, 0, "", 1000, ("task:t-1", "task:t-2", "task:t-3")),
        ],
    )
    # Session 2: 4 returned ids, 2 reported.
    sink.record_context_assembly(
        at=recent,
        app="secretapp-beta",
        session_ref="secret-sess-two",
        phase="query",
        pack_version="b" * 64,
        call_id="c2",
        slots=[("recall", 80, 0, "", 2000, ("m-id-4", "m-id-5", "m-id-6", "m-id-7"))],
    )
    sink.record_context_closing(
        at=recent,
        app="secretapp-alpha",
        session_ref="secret-sess-one",
        call_id="c3",
        cited_count=6,
        suggestion_count=3,
    )
    from memfw.ports.usage import UsageSignal

    sink.record(UsageSignal(("m-id-1",), "secret-sess-one", "secretapp-alpha", recent))
    sink.record_used_items(
        ("task:t-1",), session_ref="secret-sess-one", app="secretapp-alpha", at=recent
    )
    sink.record(UsageSignal(("m-id-4", "m-id-5"), "secret-sess-two", "secretapp-beta", recent))

    before_mtime = os.stat(store_path).st_mtime_ns
    runner = CliRunner()
    result = runner.invoke(
        cli_app, ["eval", "context-usage", "--vault", str(repo.root), "--days", "7", "--json"]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["exists"] is True
    assert data["returned_items"] == 10
    assert data["reported_items"] == 4
    assert data["use_rate"] == pytest.approx(0.4)
    assert data["calls_by_phase"]["start"] == 1
    assert data["calls_by_phase"]["query"] == 1
    assert data["calls_by_phase"]["closing"] == 1
    assert data["closing"] == {"calls": 1, "suggestions": 3}
    assert data["slots"]["core"]["used_tokens_p50"] == 100
    assert data["slots"]["core"]["used_tokens_p95"] == 100

    # Zero leakage of ids, session_ref, or app names.
    for secret in (
        "m-id-1",
        "m-id-4",
        "task:t-1",
        "secret-sess-one",
        "secret-sess-two",
        "secretapp-alpha",
        "secretapp-beta",
    ):
        assert secret not in result.stdout

    assert os.stat(store_path).st_mtime_ns == before_mtime


@pytest.mark.parametrize("bad_days", ["0", "91", "abc"])
def test_d10_cli_context_usage_invalid_days_exit_2(tmp_path: Path, bad_days: str) -> None:
    repo = _make_vault(tmp_path)
    runner = CliRunner()
    result = runner.invoke(
        cli_app, ["eval", "context-usage", "--vault", str(repo.root), "--days", bad_days, "--json"]
    )
    assert result.exit_code == 2


def test_d10_cli_context_usage_missing_store_exit_3(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    store_path = projection_path(repo.root)
    assert not store_path.exists()
    runner = CliRunner()
    result = runner.invoke(cli_app, ["eval", "context-usage", "--vault", str(repo.root), "--json"])
    assert result.exit_code == 3
    assert json.loads(result.stdout) == {"exists": False}
    assert not store_path.exists()
