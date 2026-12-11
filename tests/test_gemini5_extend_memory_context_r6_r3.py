"""TDD tests for rev6 D19-R3: response returns on time without blocking on slow SQLite COMMIT."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from memfw import usage as usage_mod
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.runtime import build_runtime
from memfw.usage import projection_path

NOW = datetime(2026, 12, 3, 12, 30, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("MEMFW_TESTING", raising=False)
    monkeypatch.delenv("MEMFW_TEST_HOLD_METERING_COMMIT", raising=False)


def _make_vault(tmp_path: Path, *, metering: bool = True) -> Repository:
    repo = Repository(tmp_path / "vault", clock=lambda: NOW)
    repo.init()
    repo.add("Shared One", "body 1", memory_id="m-0001", privacy="shared", layer=Layer.ANCHOR)
    cfg = repo.read_config()
    cfg["runtime"] = {
        "record_access": False,
        "usage": {"enabled": True},
        "context": {
            "extended": True,
            "metering": metering,
        },
    }
    repo.configure(cfg)
    return repo


class _SlowCommitConnection:
    """Proxy wrapping a real sqlite3.Connection that stalls ONLY on COMMIT."""

    def __init__(
        self,
        inner: sqlite3.Connection,
        *,
        delay_s: float,
        commit_started: threading.Event,
        commit_finished: threading.Event,
    ) -> None:
        self._inner = inner
        self._delay_s = delay_s
        self._commit_started = commit_started
        self._commit_finished = commit_finished

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        if sql.strip().upper() == "COMMIT":
            self._commit_started.set()
            try:
                time.sleep(self._delay_s)
                return self._inner.execute(sql, *args, **kwargs)
            finally:
                self._commit_finished.set()
        return self._inner.execute(sql, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def __enter__(self) -> _SlowCommitConnection:
        self._inner.__enter__()
        return self

    def __exit__(self, *args: Any) -> Any:
        return self._inner.__exit__(*args)

    def close(self) -> None:
        self._inner.close()


def _patch_slow_commit(
    monkeypatch: pytest.MonkeyPatch, *, delay_s: float
) -> tuple[threading.Event, threading.Event]:
    commit_started = threading.Event()
    commit_finished = threading.Event()
    real_connect = sqlite3.connect

    def _wrapped_connect(*args: Any, **kwargs: Any) -> Any:
        conn = real_connect(*args, **kwargs)
        return _SlowCommitConnection(
            conn,
            delay_s=delay_s,
            commit_started=commit_started,
            commit_finished=commit_finished,
        )

    monkeypatch.setattr(usage_mod.sqlite3, "connect", _wrapped_connect)
    return commit_started, commit_finished


def test_r3_slow_commit_does_not_block_start_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Codex R3 repro: slow SQLite COMMIT (300 ms) must not delay start response past 50 ms cap."""

    repo_base = _make_vault(tmp_path / "base", metering=False)
    rt_base = build_runtime(repo_base.root, record_access=False)
    expected = rt_base.memory_context(
        v=2, phase="start", slots=["core"], session_ref="r3-start", app="alpha", now=NOW
    )

    repo = _make_vault(tmp_path / "live", metering=True)
    rt = build_runtime(repo.root, record_access=False)
    rt.usage_clock = lambda: NOW

    commit_started, commit_finished = _patch_slow_commit(monkeypatch, delay_s=0.30)

    t0 = time.monotonic()
    actual = rt.memory_context(
        v=2, phase="start", slots=["core"], session_ref="r3-start", app="alpha", now=NOW
    )
    elapsed = time.monotonic() - t0

    assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)
    # Must return well before the 300 ms COMMIT completes (strictly not blocked by COMMIT).
    assert elapsed < 0.20, f"start response blocked on slow COMMIT: {elapsed:.3f}s"
    assert commit_started.is_set()
    captured = capsys.readouterr()
    assert "context_metering_dropped" not in captured.err
    assert rt.context_metering_dropped == 0

    # Let the already-started COMMIT finish cleanly and verify the row landed.
    assert commit_finished.wait(2.0), "background COMMIT did not complete"
    # Give worker thread a moment to close connection cleanly.
    time.sleep(0.05)
    store = projection_path(repo.root)
    with sqlite3.connect(store) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM context_assemblies WHERE session_ref = 'r3-start'"
        ).fetchone()[0]
    assert count == 1


def test_r3_slow_commit_does_not_block_closing_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Codex R3 repro: slow SQLite COMMIT (300 ms) must not delay closing response."""

    repo = _make_vault(tmp_path, metering=True)
    rt = build_runtime(repo.root, record_access=False)
    rt.usage_clock = lambda: NOW

    # Warm up schema & store with a normal start call first.
    rt.memory_context(
        v=2, phase="start", slots=["core"], session_ref="r3-close", app="alpha", now=NOW
    )
    capsys.readouterr()

    commit_started, commit_finished = _patch_slow_commit(monkeypatch, delay_s=0.30)

    t0 = time.monotonic()
    closing = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="r3-close",
        app="alpha",
        now=NOW + timedelta(seconds=10),
    )
    elapsed = time.monotonic() - t0

    assert closing["writeback"]["advisory"] is True
    assert elapsed < 0.20, f"closing response blocked on slow COMMIT: {elapsed:.3f}s"
    assert commit_started.is_set()
    captured = capsys.readouterr()
    assert "context_metering_dropped" not in captured.err
    assert rt.context_metering_dropped == 0

    assert commit_finished.wait(2.0), "background closing COMMIT did not complete"
    time.sleep(0.05)
    store = projection_path(repo.root)
    with sqlite3.connect(store) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM context_assemblies WHERE slot = 'closing'"
        ).fetchone()[0]
    assert count == 1


def test_r3_pre_commit_timeout_still_rolls_back_and_emits_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Timeout BEFORE COMMIT starts still rolls back, drops row, and logs dropped."""

    repo = _make_vault(tmp_path, metering=True)
    rt = build_runtime(repo.root, record_access=False)
    rt.usage_clock = lambda: NOW

    monkeypatch.setenv("MEMFW_TESTING", "1")
    monkeypatch.setenv("MEMFW_TEST_HOLD_METERING_COMMIT", "400")

    t0 = time.monotonic()
    rt.memory_context(
        v=2, phase="start", slots=["core"], session_ref="r3-pre", app="alpha", now=NOW
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 0.20
    captured = capsys.readouterr()
    assert captured.err.splitlines().count("context_metering_dropped") == 1
    assert rt.context_metering_dropped == 1

    # Wait past the 400 ms hold and verify NO late commit landed.
    time.sleep(0.55)
    store = projection_path(repo.root)
    if store.exists():
        with sqlite3.connect(store) as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='context_assemblies'"
            ).fetchone()
            if has_table is not None:
                count = conn.execute(
                    "SELECT COUNT(*) FROM context_assemblies WHERE session_ref = 'r3-pre'"
                ).fetchone()[0]
                assert count == 0


def test_r3_run_context_metering_does_not_hold_state_lock_across_commit(tmp_path: Path) -> None:
    """Direct protocol test: commit_tx must not block main thread while do_commit stalls."""

    repo = _make_vault(tmp_path, metering=True)
    rt = build_runtime(repo.root, record_access=False)

    entered = threading.Event()
    release = threading.Event()
    committed = threading.Event()

    def _op(cancel: threading.Event, commit_tx: Any) -> None:
        del cancel

        def _slow_commit() -> None:
            entered.set()
            release.wait(2.0)
            committed.set()

        assert commit_tx(_slow_commit) is True

    t0 = time.monotonic()
    rt._run_context_metering(_op, timeout_s=0.05)
    elapsed = time.monotonic() - t0

    assert entered.is_set()
    assert elapsed < 0.20, f"_run_context_metering blocked on do_commit: {elapsed:.3f}s"
    assert rt.context_metering_dropped == 0

    release.set()
    assert committed.wait(1.0)
