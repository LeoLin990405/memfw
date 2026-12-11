"""TDD regression tests for rev5 Codex re-audit N3 (metering rollback, hook & closing read cap)."""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from memfw.context import CLOSING_READ_TIMEOUT_S as CONTEXT_CLOSING_READ_TIMEOUT_S
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.ports.context import CLOSING_READ_TIMEOUT_S
from memfw.runtime import build_runtime
from memfw.usage import SqliteUsageSink, UsageStoreTimeoutError, projection_path

NOW = datetime(2026, 12, 3, 7, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("MEMFW_TESTING", raising=False)
    monkeypatch.delenv("MEMFW_TEST_HOLD_METERING_COMMIT", raising=False)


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


def test_n3_closing_read_timeout_constant_exported() -> None:
    """CLOSING_READ_TIMEOUT_S == 1.0 is centralized in ports.context and re-exported in context."""

    assert CLOSING_READ_TIMEOUT_S == 1.0
    assert CONTEXT_CLOSING_READ_TIMEOUT_S == CLOSING_READ_TIMEOUT_S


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


def test_n3_test_hook_hold_metering_commit_rolls_back_when_testing_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """MEMFW_TESTING=1 + MEMFW_TEST_HOLD_METERING_COMMIT=500 drops & rolls back start + closing."""

    repo = _make_vault(tmp_path)
    rt = build_runtime(repo.root, record_access=False)
    rt.usage_clock = lambda: NOW

    monkeypatch.setenv("MEMFW_TESTING", "1")
    monkeypatch.setenv("MEMFW_TEST_HOLD_METERING_COMMIT", "500")

    capsys.readouterr()
    t0 = time.monotonic()
    start_res = rt.memory_context(
        v=2,
        phase="start",
        slots=["core"],
        session_ref="sess-n3-hook",
        app="alpha",
        now=NOW,
    )
    start_elapsed = time.monotonic() - t0
    assert start_res["v"] == 2
    assert start_elapsed < 0.25
    assert capsys.readouterr().err.count("context_metering_dropped") == 1
    assert rt.context_metering_dropped == 1

    t1 = time.monotonic()
    closing_res = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-n3-hook",
        app="alpha",
        now=NOW + timedelta(seconds=5),
    )
    closing_elapsed = time.monotonic() - t1
    assert closing_res["phase"] == "closing"
    assert closing_elapsed < 0.25
    assert capsys.readouterr().err.count("context_metering_dropped") == 1
    assert rt.context_metering_dropped == 2

    # Wait 1.0s (well past the 500ms hold) and confirm neither transaction committed late.
    time.sleep(1.0)
    store = projection_path(repo.root)
    assert _count_rows(store, "SELECT COUNT(*) FROM context_assemblies") == 0


@pytest.mark.parametrize(
    ("testing_env", "hold_env"),
    [
        (None, "500"),
        ("0", "500"),
        ("1", "0"),
        ("1", "5001"),
        ("1", "-1"),
        ("1", "abc"),
        ("1", " 500"),
    ],
)
def test_n3_test_hook_ignored_without_testing_or_with_invalid_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    testing_env: str | None,
    hold_env: str,
) -> None:
    """Hold hook does not activate unless MEMFW_TESTING=1 and hold is decimal 1..5000."""

    repo = _make_vault(tmp_path)
    rt = build_runtime(repo.root, record_access=False)
    rt.usage_clock = lambda: NOW

    if testing_env is None:
        monkeypatch.delenv("MEMFW_TESTING", raising=False)
    else:
        monkeypatch.setenv("MEMFW_TESTING", testing_env)
    monkeypatch.setenv("MEMFW_TEST_HOLD_METERING_COMMIT", hold_env)

    capsys.readouterr()
    rt.memory_context(
        v=2,
        phase="start",
        slots=["core"],
        session_ref="sess-n3-nohook",
        app="alpha",
        now=NOW,
    )
    rt.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-n3-nohook",
        app="alpha",
        now=NOW + timedelta(seconds=5),
    )

    assert capsys.readouterr().err == ""
    assert rt.context_metering_dropped == 0
    store = projection_path(repo.root)
    assert _count_rows(store, "SELECT COUNT(*) FROM context_assemblies WHERE slot = 'core'") == 1
    assert _count_rows(store, "SELECT COUNT(*) FROM context_assemblies WHERE slot = 'closing'") == 1


def test_n3_closing_under_exclusive_sqlite_lock_degrades_within_budget_without_committing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Under BEGIN EXCLUSIVE, closing returns within CLOSING_READ_TIMEOUT_S + 50ms + margin."""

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

    # Read budget is CLOSING_READ_TIMEOUT_S (1.0s) + independent 50ms write budget + margin (<< 5s).
    assert elapsed < CLOSING_READ_TIMEOUT_S + 0.05 + 1.0, (
        f"closing waited {elapsed:.3f}s under BEGIN EXCLUSIVE"
    )
    assert elapsed >= 0.8, f"expected ~1.0s closing read budget, got {elapsed:.3f}s"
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


def test_n3_closing_read_timeout_uses_min_with_closing_slot_timeout(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Closing history read uses min(CLOSING_READ_TIMEOUT_S, context_slot_timeouts['closing'])."""

    repo = _make_vault(tmp_path)
    rt = build_runtime(repo.root, record_access=False)
    rt.usage_clock = lambda: NOW

    rt.memory_context(
        v=2,
        phase="start",
        slots=["core"],
        session_ref="sess-n3-cap",
        app="alpha",
        now=NOW,
    )
    store = projection_path(repo.root)

    # Tighter closing slot timeout (120ms < 1.0s) wins.
    rt.context_slot_timeouts["closing"] = 0.12
    locker = sqlite3.connect(store, isolation_level=None)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        capsys.readouterr()
        t0 = time.monotonic()
        res = rt.memory_context(
            v=2,
            phase="closing",
            session_ref="sess-n3-cap",
            app="alpha",
            now=NOW + timedelta(seconds=5),
        )
        elapsed = time.monotonic() - t0
    finally:
        locker.execute("ROLLBACK")
        locker.close()

    assert elapsed < 0.45, f"expected ~0.17s with closing slot timeout 0.12s, got {elapsed:.3f}s"
    assert res["writeback"]["cited_basis"] == "unavailable"
    assert res["writeback"]["cited_ids"] == []
    assert capsys.readouterr().err.count("context_metering_dropped") == 1


def test_n3_closing_slow_reverify_does_not_starve_write_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Vault re-verification > 50ms must NOT diminish closing's independent 50ms write budget."""

    repo = _make_vault(tmp_path)
    rt = build_runtime(repo.root, record_access=False)
    rt.usage_clock = lambda: NOW

    rt.memory_context(
        v=2,
        phase="start",
        slots=["core"],
        session_ref="sess-n3-reverify",
        app="alpha",
        now=NOW,
    )
    rt.memory_used(["m-n3-1"], "sess-n3-reverify", app="alpha")

    orig_reverify = rt._reverify_history_ids

    def slow_reverify(*args: Any, **kwargs: Any) -> tuple[str, ...]:
        time.sleep(0.08)
        return orig_reverify(*args, **kwargs)

    monkeypatch.setattr(rt, "_reverify_history_ids", slow_reverify)

    capsys.readouterr()
    closing_res = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-n3-reverify",
        app="alpha",
        now=NOW + timedelta(seconds=10),
    )

    wb = closing_res["writeback"]
    assert wb["cited_basis"] == "metering"
    assert wb["cited_ids"] == ["m-n3-1"]
    assert capsys.readouterr().err == ""
    assert rt.context_metering_dropped == 0

    store = projection_path(repo.root)
    assert _count_rows(store, "SELECT COUNT(*) FROM context_assemblies WHERE slot = 'closing'") == 1


def test_n3_closing_slow_read_timeout_still_gives_write_independent_budget(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When history read times out, closing write still runs with its own independent 50ms cap."""

    repo = _make_vault(tmp_path)
    release = threading.Event()
    write_called = threading.Event()

    class SlowReadFastWriteSink:
        name = "slow-read-fast-write"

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

    rt = build_runtime(repo.root, record_access=False, usage_sink=SlowReadFastWriteSink())
    rt.usage_clock = lambda: NOW
    rt.closing_read_timeout_s = 0.08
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

    assert elapsed < 0.35
    assert write_called.is_set()
    wb = closing_res["writeback"]
    assert wb["cited_basis"] == "unavailable"
    assert wb["cited_ids"] == []
    for suggestion in wb["suggestions"]:
        assert suggestion["evidence"] == []
    assert capsys.readouterr().err == ""
    assert rt.context_metering_dropped == 0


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
