"""TDD unit tests for extend-memory-context D8 (closing/writeback), D9 (metering), D10 (CLI)."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.context import TASK_SLOT
from memfw.context.writeback import WRITEBACK_GENERATORS, WritebackContext
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.ports.context import ContextItem, item_content_hash
from memfw.ports.testing import tree_digest
from memfw.ports.usage import UsageSignal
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
    # Round 21 Supp. Ruling Batch 2 #1: task:t-1 stays in cited_ids when task.privacy is visible,
    # while still excluded from suggestions[].evidence under the free generator rule.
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
    rt.ensure_index()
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


def test_context_item_default_attrs_is_immutable_and_matches_build() -> None:
    digest = item_content_hash("task", "task:t-1", "Label", "Body", None, ())
    direct = ContextItem(
        kind="task",
        id="task:t-1",
        label="Label",
        text="Body",
        count=None,
        refs=(),
        content_hash=digest,
    )
    built = ContextItem.build("task", "task:t-1", label="Label", text="Body")
    assert direct == built
    assert isinstance(direct.attrs, MappingProxyType)
    assert dict(direct.attrs) == {}
    with pytest.raises(TypeError):
        direct.attrs["x"] = 1  # type: ignore[index]


def test_d9_metering_retention_prunes_context_assemblies_and_used_items_by_age_and_at_text(
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "usage.sqlite3"
    sink = SqliteUsageSink(store_path, max_age_days=90)
    recent_time = NOW - timedelta(days=1)
    old_time = NOW - timedelta(days=91)
    keep_89d = NOW - timedelta(days=89)

    # Seed recent rows in both context_assemblies and used_items.
    sink.record_context_assembly(
        at=recent_time,
        app="alpha",
        session_ref="seed-sess",
        phase="start",
        pack_version="0" * 64,
        call_id="seed-call",
        slots=[("core", 10, 0, "", 2000, ("m-0001",))],
    )
    sink.record_used_items(["task:seed"], session_ref="seed-sess", app="alpha", at=recent_time)

    # Insert edge-case rows directly to simulate both natural aging and at-column backdating
    # across ISO-8601 offsets (+00:00, Z, space-separated, +09:00, -06:00, +14:00, -12:00).
    old_epoch = old_time.timestamp()
    recent_epoch = recent_time.timestamp()
    keep_89d_minus12 = keep_89d.astimezone(timezone(timedelta(hours=-12))).isoformat()
    old_boundary_p14_dt = NOW - timedelta(days=90, minutes=1)
    old_boundary_p14 = old_boundary_p14_dt.astimezone(timezone(timedelta(hours=14))).isoformat()
    keep_boundary_m12_dt = NOW - timedelta(days=89, hours=23, minutes=59)
    keep_boundary_m12 = keep_boundary_m12_dt.astimezone(timezone(timedelta(hours=-12))).isoformat()
    old_plus14 = old_time.astimezone(timezone(timedelta(hours=14))).isoformat()
    old_plus09 = old_time.astimezone(timezone(timedelta(hours=9))).isoformat()
    old_minus06 = old_time.astimezone(timezone(timedelta(hours=-6))).isoformat()
    old_z = old_time.strftime("%Y-%m-%dT%H:%M:%SZ")
    old_space = old_time.strftime("%Y-%m-%d %H:%M:%S")

    with sqlite3.connect(store_path) as conn:
        for sess, at_text, at_ep in [
            ("old-both", old_time.isoformat(), old_epoch),
            ("old-at-utc", old_time.isoformat(), recent_epoch),
            ("old-at-z", old_z, recent_epoch),
            ("old-at-space", old_space, recent_epoch),
            ("old-at-p09", old_plus09, recent_epoch),
            ("old-at-m06", old_minus06, recent_epoch),
            ("old-at-p14", old_plus14, recent_epoch),
            ("old-boundary-p14", old_boundary_p14, recent_epoch),
            ("old-epoch-only", recent_time.isoformat(), old_epoch),
            ("keep-89d-m12", keep_89d_minus12, keep_89d.timestamp()),
            ("keep-boundary-m12", keep_boundary_m12, keep_boundary_m12_dt.timestamp()),
        ]:
            conn.execute(
                "INSERT INTO context_assemblies ("
                " at, at_epoch, app, session_ref, phase, pack_version, slot,"
                " used_tokens_est, overflow, degraded, budget_tokens, item_ids_json,"
                " cited_count, suggestion_count, call_id"
                ") VALUES (?, ?, 'alpha', ?, 'start', ?, 'core', 10, 0, '', 2000, '[]', 0, 0, 'c')",
                (at_text, at_ep, sess, "0" * 64),
            )
            conn.execute(
                "INSERT INTO used_items (item_id, session_ref, app, at, at_epoch)"
                " VALUES (?, ?, 'alpha', ?, ?)",
                (f"task:{sess}", sess, at_text, at_ep),
            )
        conn.commit()

    # Trigger retention via record_context_assembly at NOW.
    sink.record_context_assembly(
        at=NOW,
        app="alpha",
        session_ref="fresh-sess",
        phase="start",
        pack_version="0" * 64,
        call_id="fresh-call",
        slots=[("core", 10, 0, "", 2000, ("m-0001",))],
    )

    with sqlite3.connect(store_path) as conn:
        ca_sessions = {
            r[0] for r in conn.execute("SELECT session_ref FROM context_assemblies").fetchall()
        }
        ui_sessions = {r[0] for r in conn.execute("SELECT session_ref FROM used_items").fetchall()}

    expected_kept = {"seed-sess", "keep-89d-m12", "keep-boundary-m12", "fresh-sess"}
    assert ca_sessions == expected_kept
    assert ui_sessions == {"seed-sess", "keep-89d-m12", "keep-boundary-m12"}


def test_d9_metering_retention_row_cap_and_cross_table_record_pruning(tmp_path: Path) -> None:
    store_path = tmp_path / "usage.sqlite3"
    sink = SqliteUsageSink(store_path, max_rows=5, max_age_days=90)

    # Exceed max_rows on both context_assemblies and used_items.
    for i in range(8):
        ts = NOW - timedelta(minutes=8 - i)
        sink.record_context_assembly(
            at=ts,
            app="alpha",
            session_ref=f"ca-{i}",
            phase="start",
            pack_version="0" * 64,
            call_id=f"call-{i}",
            slots=[("core", 10, 0, "", 2000, ("m-0001",))],
        )
        sink.record_used_items([f"task:ui-{i}"], session_ref=f"ui-{i}", app="alpha", at=ts)

    with sqlite3.connect(store_path) as conn:
        ca_rows = [
            r[0]
            for r in conn.execute(
                "SELECT session_ref FROM context_assemblies ORDER BY rowid"
            ).fetchall()
        ]
        ui_rows = [
            r[0] for r in conn.execute("SELECT item_id FROM used_items ORDER BY rowid").fetchall()
        ]
    assert ca_rows == ["ca-3", "ca-4", "ca-5", "ca-6", "ca-7"]
    assert ui_rows == ["task:ui-3", "task:ui-4", "task:ui-5", "task:ui-6", "task:ui-7"]

    # Insert an aged row and an excess row, then verify plain record() prunes both tables too.
    old_time = NOW - timedelta(days=91)
    with sqlite3.connect(store_path) as conn:
        conn.execute(
            "INSERT INTO context_assemblies ("
            " at, at_epoch, app, session_ref, phase, pack_version, slot,"
            " used_tokens_est, overflow, degraded, budget_tokens, item_ids_json,"
            " cited_count, suggestion_count, call_id"
            ") VALUES ("
            "?, ?, 'alpha', 'ca-aged', 'start', ?, 'core', 10, 0, '', 2000, '[]', 0, 0, 'c'"
            ")",
            (old_time.isoformat(), NOW.timestamp(), "0" * 64),
        )
        conn.execute(
            "INSERT INTO used_items (item_id, session_ref, app, at, at_epoch)"
            " VALUES ('task:ui-aged', 'ui-aged', 'alpha', ?, ?)",
            (old_time.isoformat(), NOW.timestamp()),
        )
        conn.commit()

    # Also test max_rows pruning triggered by record() alone with a tighter cap.
    tight = SqliteUsageSink(store_path, max_rows=3, max_age_days=90)
    tight.record(UsageSignal(memory_ids=("m-0001",), session_ref="s-u", app="alpha", at=NOW))

    with sqlite3.connect(store_path) as conn:
        ca_after = [
            r[0]
            for r in conn.execute(
                "SELECT session_ref FROM context_assemblies ORDER BY rowid"
            ).fetchall()
        ]
        ui_after = [
            r[0] for r in conn.execute("SELECT item_id FROM used_items ORDER BY rowid").fetchall()
        ]
    assert ca_after == ["ca-5", "ca-6", "ca-7"]
    assert ui_after == ["task:ui-5", "task:ui-6", "task:ui-7"]


def test_d9_metering_retention_query_plan_legacy_upgrade_and_used_only_isolation(
    tmp_path: Path,
) -> None:
    # 1) A used-only DB must not create context_assemblies or used_items on record().
    used_only_path = tmp_path / "used_only.sqlite3"
    used_sink = SqliteUsageSink(used_only_path)
    used_sink.record(UsageSignal(memory_ids=("m-0001",), session_ref="s1", app="alpha", at=NOW))
    with sqlite3.connect(used_only_path) as conn:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
    assert "used" in tables
    assert "context_assemblies" not in tables
    assert "used_items" not in tables

    # 2) Legacy DB created without *_at_text indexes gets upgraded and pruned on record().
    legacy_path = tmp_path / "legacy.sqlite3"
    legacy_sink = SqliteUsageSink(legacy_path)
    legacy_sink.record_context_assembly(
        at=NOW,
        app="alpha",
        session_ref="keep-sess",
        phase="start",
        pack_version="0" * 64,
        call_id="c1",
        slots=[("core", 10, 0, "", 2000, ("m-0001",))],
    )
    old_iso = (NOW - timedelta(days=91)).isoformat()
    with sqlite3.connect(legacy_path) as conn:
        conn.execute("DROP INDEX context_assemblies_at_text")
        conn.execute("DROP INDEX used_items_at_text")
        conn.execute(
            "INSERT INTO context_assemblies ("
            " at, at_epoch, app, session_ref, phase, pack_version, slot,"
            " used_tokens_est, overflow, degraded, budget_tokens, item_ids_json,"
            " cited_count, suggestion_count, call_id"
            ") VALUES ("
            "?, ?, 'alpha', 'legacy-old', 'start', ?, 'core', 10, 0, '', 2000, '[]', 0, 0, 'c'"
            ")",
            (old_iso, NOW.timestamp(), "0" * 64),
        )
        conn.commit()

    legacy_sink.record(UsageSignal(memory_ids=("m-0001",), session_ref="s2", app="alpha", at=NOW))

    with sqlite3.connect(legacy_path) as conn:
        indexes = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
        }
        sessions = {
            r[0] for r in conn.execute("SELECT session_ref FROM context_assemblies").fetchall()
        }
        ca_plan = " ".join(
            row[3]
            for row in conn.execute(
                "EXPLAIN QUERY PLAN DELETE FROM context_assemblies"
                " WHERE at < ? AND julianday(at) < julianday(?)",
                (NOW.isoformat(), NOW.isoformat()),
            ).fetchall()
        )
        ui_plan = " ".join(
            row[3]
            for row in conn.execute(
                "EXPLAIN QUERY PLAN DELETE FROM used_items"
                " WHERE at < ? AND julianday(at) < julianday(?)",
                (NOW.isoformat(), NOW.isoformat()),
            ).fetchall()
        )
    assert "context_assemblies_at_text" in indexes
    assert "used_items_at_text" in indexes
    assert sessions == {"keep-sess"}
    assert "USING INDEX context_assemblies_at_text" in ca_plan
    assert "SCAN" not in ca_plan and "TEMP B-TREE" not in ca_plan
    assert "USING INDEX used_items_at_text" in ui_plan
    assert "SCAN" not in ui_plan and "TEMP B-TREE" not in ui_plan


def test_d9_metering_retention_closing_used_items_naive_dst_and_read_consistency(
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "usage.sqlite3"
    sink = SqliteUsageSink(store_path, max_rows=3, max_age_days=90)

    # 1) Naive datetime rejected on all context write & read methods.
    naive = datetime(2026, 11, 20, 12, 0)
    with pytest.raises(ValueError, match="timezone-aware"):
        sink.record_context_assembly(
            at=naive,
            app="alpha",
            session_ref="s",
            phase="start",
            pack_version="0" * 64,
            call_id="c",
            slots=[("core", 10, 0, "", 2000, ("m-1",))],
        )
    with pytest.raises(ValueError, match="timezone-aware"):
        sink.record_context_closing(
            at=naive, app="alpha", session_ref="s", call_id="c", cited_count=1, suggestion_count=0
        )
    with pytest.raises(ValueError, match="timezone-aware"):
        sink.record_used_items(["task:1"], session_ref="s", app="alpha", at=naive)
    with pytest.raises(ValueError, match="timezone-aware"):
        sink.returned_item_ids(session_ref="s", app="alpha", now=naive)
    with pytest.raises(ValueError, match="timezone-aware"):
        sink.session_used_ids(session_ref="s", app="alpha", now=naive)
    with pytest.raises(ValueError, match="timezone-aware"):
        sink.summarize_context_usage(days=7, now=naive)

    # 2) record_context_closing prunes aged + excess rows on context_assemblies directly.
    old_at = NOW - timedelta(days=91)
    sink.record_context_closing(
        at=old_at,
        app="alpha",
        session_ref="close-old",
        call_id="c0",
        cited_count=1,
        suggestion_count=0,
    )
    for i in range(4):
        sink.record_context_closing(
            at=NOW - timedelta(minutes=4 - i),
            app="alpha",
            session_ref=f"close-{i}",
            call_id=f"c{i + 1}",
            cited_count=1,
            suggestion_count=0,
        )
    with sqlite3.connect(store_path) as conn:
        ca_sessions = [
            r[0]
            for r in conn.execute(
                "SELECT session_ref FROM context_assemblies ORDER BY rowid"
            ).fetchall()
        ]
    assert ca_sessions == ["close-1", "close-2", "close-3"]

    # 3) record_used_items prunes aged + excess rows on used_items directly.
    sink.record_used_items(["task:old"], session_ref="u-old", app="alpha", at=old_at)
    for i in range(4):
        sink.record_used_items(
            [f"task:u-{i}"],
            session_ref=f"u-{i}",
            app="alpha",
            at=NOW - timedelta(minutes=4 - i),
        )
    with sqlite3.connect(store_path) as conn:
        ui_items = [
            r[0] for r in conn.execute("SELECT item_id FROM used_items ORDER BY rowid").fetchall()
        ]
    assert ui_items == ["task:u-1", "task:u-2", "task:u-3"]

    # 4) DST crossing (America/New_York EDT -> EST): cutoff is strictly 90 * 86400s in UTC.
    dst_path = tmp_path / "dst.sqlite3"
    dst_sink = SqliteUsageSink(dst_path, max_age_days=90)
    dst_now = datetime(2026, 6, 1, 12, 0, tzinfo=ZoneInfo("America/New_York"))
    # dst_now in UTC is 2026-06-01T16:00:00+00:00 -> 90d cutoff is 2026-03-03T16:00:00+00:00.
    keep_dst = datetime(2026, 3, 3, 16, 30, tzinfo=UTC)
    drop_dst = datetime(2026, 3, 3, 15, 30, tzinfo=UTC)
    for sess, ts in (("dst-keep", keep_dst), ("dst-drop", drop_dst)):
        dst_sink.record_context_assembly(
            at=ts,
            app="alpha",
            session_ref=sess,
            phase="start",
            pack_version="0" * 64,
            call_id=sess,
            slots=[("core", 10, 0, "", 2000, ("m-1",))],
        )
    dst_sink.record_context_assembly(
        at=dst_now,
        app="alpha",
        session_ref="dst-now",
        phase="start",
        pack_version="0" * 64,
        call_id="dst-now",
        slots=[("core", 10, 0, "", 2000, ("m-1",))],
    )
    with sqlite3.connect(dst_path) as conn:
        dst_sessions = {
            r[0] for r in conn.execute("SELECT session_ref FROM context_assemblies").fetchall()
        }
    assert dst_sessions == {"dst-keep", "dst-now"}

    # 5) Read-side consistency: backdating `at` text alone hides rows BEFORE any pruning write.
    read_path = tmp_path / "read_consistency.sqlite3"
    read_sink = SqliteUsageSink(read_path, max_age_days=90)
    read_sink.record_context_assembly(
        at=NOW - timedelta(hours=1),
        app="alpha",
        session_ref="rs-1",
        phase="start",
        pack_version="0" * 64,
        call_id="rc-1",
        slots=[("core", 10, 0, "", 2000, ("task:backdated",))],
    )
    read_sink.record_used_items(
        ["task:backdated"], session_ref="rs-1", app="alpha", at=NOW - timedelta(hours=1)
    )
    # Backdate ONLY `at` text past the 90-day retention window (leaving at_epoch recent).
    stale_iso = (NOW - timedelta(days=91)).isoformat()
    with sqlite3.connect(read_path) as conn:
        conn.execute("UPDATE context_assemblies SET at = ?", (stale_iso,))
        conn.execute("UPDATE used_items SET at = ?", (stale_iso,))
        conn.commit()
    assert read_sink.returned_item_ids(session_ref="rs-1", app="alpha", now=NOW) == ()
    assert read_sink.session_used_ids(session_ref="rs-1", app="alpha", now=NOW) == ()
    summary = read_sink.summarize_context_usage(days=7, now=NOW)
    assert summary["returned_items"] == 0
    assert summary["reported_items"] == 0
    assert summary["calls_by_phase"] == {}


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
    for i in range(1, 11):
        repo.add(f"Synthetic {i}", f"synthetic body {i}", memory_id=f"m-id-{i}", privacy="shared")
    store_path = projection_path(repo.root)
    sink = SqliteUsageSink(store_path)
    recent = datetime.now(UTC) - timedelta(hours=1)

    # Session 1: 6 returned vault memories + 1 unverifiable task item, 2 memories reported.
    sink.record_context_assembly(
        at=recent,
        app="secretapp-alpha",
        session_ref="secret-sess-one",
        phase="start",
        pack_version="a" * 64,
        call_id="c1",
        slots=[
            (
                "core",
                100,
                0,
                "",
                2000,
                ("m-id-1", "m-id-2", "m-id-3", "m-id-8", "m-id-9", "m-id-10"),
            ),
            ("task", 40, 0, "", 1000, ("task:t-1",)),
        ],
    )
    # Session 2: 4 returned vault memories, 2 reported.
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
    sink.record(UsageSignal(("m-id-1", "m-id-2"), "secret-sess-one", "secretapp-alpha", recent))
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
