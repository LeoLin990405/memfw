"""TDD regression tests for rev5 Codex re-audit N3 (metering rollback & bounded closing read)."""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.runtime import build_runtime
from memfw.usage import SqliteUsageSink, UsageStoreTimeoutError, projection_path

NOW = datetime(2026, 12, 3, 7, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))


def _make_vault(tmp_path: Path) -> Repository:
    root = tmp_path / "vault"
    repo = Repository(root, clock=lambda: NOW)
    repo.init()
    repo.add(
        "Anchor One",
        "Synthetic anchor rule for N3 metering test.",
        memory_id="m-n3-1",
        layer=Layer.ANCHOR,
        privacy="shared",
    )
    cfg = repo.read_config()
    cfg["runtime"] = {
        "record_access": False,
        "usage": {"enabled": True},
        "context": {
            "extended": True,
            "metering": True,
        },
    }
    repo.configure(cfg)
    return repo


def _count_rows(store: Path, sql: str, params: tuple[Any, ...] = ()) -> int:
    if not store.is_file():
        return 0
    with sqlite3.connect(store) as conn:
        try:
            row = conn.execute(sql, params).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return 0
            raise
    return int(row[0]) if row is not None else 0


def test_n3_start_metering_paused_after_insert_rolls_back_and_never_commits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Start metering timed out after INSERT before COMMIT must roll back and commit 0 rows."""

    repo = _make_vault(tmp_path)
    rt = build_runtime(repo.root, record_access=False)
    rt.usage_clock = lambda: NOW

    entered = threading.Event()
    release = threading.Event()
    worker_done = threading.Event()
    orig_prune = SqliteUsageSink._prune_locked
    orig_record = SqliteUsageSink.record_context_assembly

    def paused_prune(self: SqliteUsageSink, *args: Any, **kwargs: Any) -> None:
        entered.set()
        release.wait(timeout=5.0)
        orig_prune(self, *args, **kwargs)

    def tracked_record(self: SqliteUsageSink, *args: Any, **kwargs: Any) -> None:
        try:
            orig_record(self, *args, **kwargs)
        finally:
            worker_done.set()

    monkeypatch.setattr(SqliteUsageSink, "_prune_locked", paused_prune)
    monkeypatch.setattr(SqliteUsageSink, "record_context_assembly", tracked_record)

    capsys.readouterr()
    try:
        t0 = time.monotonic()
        res = rt.memory_context(
            v=2,
            phase="start",
            slots=["core"],
            session_ref="sess-n3-start",
            app="alpha",
            now=NOW,
        )
        elapsed = time.monotonic() - t0

        assert res["v"] == 2
        assert elapsed < 0.25
        assert entered.wait(timeout=2.0)
        err = capsys.readouterr().err
        assert err.count("context_metering_dropped") == 1
        assert rt.context_metering_dropped == 1
    finally:
        release.set()

    assert worker_done.wait(timeout=2.0)

    store = projection_path(repo.root)
    assert _count_rows(store, "SELECT COUNT(*) FROM context_assemblies") == 0


def test_n3_closing_metering_paused_after_insert_rolls_back_and_never_commits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When closing metering times out after INSERT before COMMIT, 0 closing rows are committed."""

    repo = _make_vault(tmp_path)
    rt = build_runtime(repo.root, record_access=False)
    rt.usage_clock = lambda: NOW

    # Seed one unlocked start row so the DB and schema already exist.
    rt.memory_context(
        v=2,
        phase="start",
        slots=["core"],
        session_ref="sess-n3-close",
        app="alpha",
        now=NOW,
    )
    store = projection_path(repo.root)
    assert _count_rows(store, "SELECT COUNT(*) FROM context_assemblies WHERE slot = 'closing'") == 0

    entered = threading.Event()
    release = threading.Event()
    worker_done = threading.Event()
    orig_prune = SqliteUsageSink._prune_locked
    orig_record_closing = SqliteUsageSink.record_context_closing

    def paused_prune(self: SqliteUsageSink, *args: Any, **kwargs: Any) -> None:
        entered.set()
        release.wait(timeout=5.0)
        orig_prune(self, *args, **kwargs)

    def tracked_record_closing(self: SqliteUsageSink, *args: Any, **kwargs: Any) -> None:
        try:
            orig_record_closing(self, *args, **kwargs)
        finally:
            worker_done.set()

    monkeypatch.setattr(SqliteUsageSink, "_prune_locked", paused_prune)
    monkeypatch.setattr(SqliteUsageSink, "record_context_closing", tracked_record_closing)

    capsys.readouterr()
    try:
        t0 = time.monotonic()
        closing_res = rt.memory_context(
            v=2,
            phase="closing",
            session_ref="sess-n3-close",
            app="alpha",
            now=NOW + timedelta(seconds=10),
        )
        elapsed = time.monotonic() - t0

        assert closing_res["phase"] == "closing"
        assert elapsed < 0.25
        assert entered.wait(timeout=2.0)
        err = capsys.readouterr().err
        assert err.count("context_metering_dropped") == 1
        assert rt.context_metering_dropped == 1
    finally:
        release.set()

    assert worker_done.wait(timeout=2.0)

    assert _count_rows(store, "SELECT COUNT(*) FROM context_assemblies WHERE slot = 'closing'") == 0


def test_n3_closing_under_exclusive_sqlite_lock_degrades_within_budget_without_committing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Under BEGIN EXCLUSIVE, closing returns < 0.25s, degrades cleanly, drops once, writes 0."""

    repo = _make_vault(tmp_path)
    rt = build_runtime(repo.root, record_access=False)
    rt.usage_clock = lambda: NOW

    rt.memory_context(
        v=2,
        phase="start",
        slots=["core"],
        session_ref="sess-n3-locked",
        app="alpha",
        now=NOW,
    )
    rt.memory_used(["m-n3-1"], "sess-n3-locked", app="alpha")

    store = projection_path(repo.root)
    assert store.is_file()

    locker = sqlite3.connect(store, isolation_level=None)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        capsys.readouterr()
        t0 = time.monotonic()
        closing_res = rt.memory_context(
            v=2,
            phase="closing",
            session_ref="sess-n3-locked",
            app="alpha",
            now=NOW + timedelta(seconds=15),
        )
        elapsed = time.monotonic() - t0
    finally:
        locker.execute("ROLLBACK")
        locker.close()

    assert elapsed < 0.25, f"closing waited {elapsed:.3f}s under BEGIN EXCLUSIVE"
    wb = closing_res["writeback"]
    assert wb["cited_basis"] == "unavailable"
    assert wb["cited_ids"] == []
    assert wb["suggestions"]
    for suggestion in wb["suggestions"]:
        assert suggestion["evidence"] == []

    err = capsys.readouterr().err
    assert err.count("context_metering_dropped") == 1
    assert rt.context_metering_dropped == 1

    # Give any background daemon thread a brief moment to settle, then confirm 0 closing rows.
    time.sleep(0.08)
    assert _count_rows(store, "SELECT COUNT(*) FROM context_assemblies WHERE slot = 'closing'") == 0


def test_n3_closing_slow_custom_read_sink_drops_immediately_when_budget_exhausted(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """If history read exhausts the 50ms budget, closing drops immediately without waiting again."""

    repo = _make_vault(tmp_path)
    release = threading.Event()
    write_called = threading.Event()

    class SlowReadSink:
        def record(self, signal: Any) -> None:
            del signal

        def returned_item_ids(self, **kwargs: Any) -> tuple[str, ...]:
            del kwargs
            release.wait(timeout=2.0)
            return ("m-n3-1",)

        def session_used_ids(self, **kwargs: Any) -> tuple[str, ...]:
            del kwargs
            return ("m-n3-1",)

        def record_context_closing(self, **kwargs: Any) -> None:
            del kwargs
            write_called.set()
            release.wait(timeout=2.0)

    rt = build_runtime(repo.root, record_access=False, usage_sink=SlowReadSink())
    rt.usage_clock = lambda: NOW
    capsys.readouterr()
    t0 = time.monotonic()
    closing_res = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-n3-slow-read",
        app="alpha",
        now=NOW,
    )
    elapsed = time.monotonic() - t0
    release.set()

    assert elapsed < 0.15
    assert not write_called.is_set()
    wb = closing_res["writeback"]
    assert wb["cited_basis"] == "unavailable"
    assert wb["cited_ids"] == []
    for suggestion in wb["suggestions"]:
        assert suggestion["evidence"] == []
    assert capsys.readouterr().err.count("context_metering_dropped") == 1
    assert rt.context_metering_dropped == 1


def test_n3_normal_unlocked_start_used_closing_commits_synchronously(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Unlocked start -> memory_used -> closing commits synchronously and returns metering data."""

    repo = _make_vault(tmp_path)
    rt = build_runtime(repo.root, record_access=False)
    rt.usage_clock = lambda: NOW

    capsys.readouterr()
    start_res = rt.memory_context(
        v=2,
        phase="start",
        slots=["core"],
        session_ref="sess-n3-ok",
        app="alpha",
        now=NOW,
    )
    assert [e["id"] for s in start_res["slots"] for e in s["entries"]] == ["m-n3-1"]

    rt.memory_used(["m-n3-1"], "sess-n3-ok", app="alpha")

    closing_res = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-n3-ok",
        app="alpha",
        now=NOW + timedelta(seconds=30),
    )
    wb = closing_res["writeback"]
    assert wb["cited_basis"] == "metering"
    assert wb["cited_ids"] == ["m-n3-1"]
    assert wb["suggestions"]
    for suggestion in wb["suggestions"]:
        assert suggestion["evidence"] == ["mem:m-n3-1"]

    assert capsys.readouterr().err == ""
    assert rt.context_metering_dropped == 0

    store = projection_path(repo.root)
    assert _count_rows(store, "SELECT COUNT(*) FROM context_assemblies WHERE slot = 'core'") == 1
    assert _count_rows(store, "SELECT COUNT(*) FROM context_assemblies WHERE slot = 'closing'") == 1


def test_n3_direct_sink_timeout_rolls_back_on_new_and_existing_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct context metering writes roll back when prune exceeds the timeout."""

    orig_prune = SqliteUsageSink._prune_locked

    def slow_prune(self: SqliteUsageSink, *args: Any, **kwargs: Any) -> None:
        time.sleep(0.06)
        orig_prune(self, *args, **kwargs)

    # 1) Brand-new DB: record_context_assembly times out and commits 0 rows.
    fresh_path = tmp_path / "fresh.sqlite3"
    fresh_sink = SqliteUsageSink(fresh_path)
    monkeypatch.setattr(SqliteUsageSink, "_prune_locked", slow_prune)
    with pytest.raises(UsageStoreTimeoutError):
        fresh_sink.record_context_assembly(
            at=NOW,
            app="alpha",
            session_ref="s-fresh",
            phase="start",
            pack_version="0" * 64,
            call_id="c-fresh",
            slots=[("core", 10, 0, "", 2000, ("m-n3-1",))],
            timeout=0.02,
        )
    assert _count_rows(fresh_path, "SELECT COUNT(*) FROM context_assemblies") == 0

    # 2) Existing DB: seed one row unlocked, then timeout both assembly and closing writes.
    existing_path = tmp_path / "existing.sqlite3"
    existing_sink = SqliteUsageSink(existing_path)
    monkeypatch.setattr(SqliteUsageSink, "_prune_locked", orig_prune)
    existing_sink.record_context_assembly(
        at=NOW,
        app="alpha",
        session_ref="s-seed",
        phase="start",
        pack_version="0" * 64,
        call_id="c-seed",
        slots=[("core", 10, 0, "", 2000, ("m-n3-1",))],
        timeout=0.2,
    )
    assert _count_rows(existing_path, "SELECT COUNT(*) FROM context_assemblies") == 1

    monkeypatch.setattr(SqliteUsageSink, "_prune_locked", slow_prune)
    with pytest.raises(UsageStoreTimeoutError):
        existing_sink.record_context_assembly(
            at=NOW + timedelta(seconds=1),
            app="alpha",
            session_ref="s-late-assembly",
            phase="start",
            pack_version="0" * 64,
            call_id="c-late-assembly",
            slots=[("core", 10, 0, "", 2000, ("m-n3-1",))],
            timeout=0.02,
        )
    with pytest.raises(UsageStoreTimeoutError):
        existing_sink.record_context_closing(
            at=NOW + timedelta(seconds=2),
            app="alpha",
            session_ref="s-late-closing",
            call_id="c-late-closing",
            cited_count=1,
            suggestion_count=3,
            timeout=0.02,
        )

    assert _count_rows(existing_path, "SELECT COUNT(*) FROM context_assemblies") == 1
    with sqlite3.connect(existing_path) as conn:
        sessions = [
            r[0] for r in conn.execute("SELECT session_ref FROM context_assemblies").fetchall()
        ]
    assert sessions == ["s-seed"]
