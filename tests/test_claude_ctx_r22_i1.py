"""r22 I1: thread start time counts against the one 50 ms metering budget.

Codex re-audit #3 I1: ``_run_context_metering`` started the worker thread and
then waited a *fresh* ``max_wait``, so a slow thread start (30 ms in the audit
fixture) plus an already-started slow COMMIT made the response wait ~80 ms.
Planner ruling: the metering entry sets one monotonic deadline; start, wait and
pre-commit cancel share what is left. A COMMIT that already started still lands
(D19).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.runtime import build_runtime
from memfw.runtime import runtime as runtime_module

START_DELAY_S = 0.03
COMMIT_DELAY_S = 0.25
BUDGET_S = 0.05


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))


class _SlowCommitSink:
    """A sink whose COMMIT is already in flight (claimed) and takes 250 ms."""

    def __init__(self) -> None:
        self.committed = threading.Event()

    def record_context_assembly(
        self,
        *,
        cancel: threading.Event | None = None,
        commit_tx: Callable[[Callable[[], None]], bool] | None = None,
        **_: Any,
    ) -> None:
        assert commit_tx is not None

        def _commit() -> None:
            time.sleep(COMMIT_DELAY_S)
            self.committed.set()

        commit_tx(_commit)


class _RecordingEvent(threading.Event):
    waits: list[float | None] = []

    def wait(self, timeout: float | None = None) -> bool:
        _RecordingEvent.waits.append(timeout)
        return super().wait(timeout)


def _runtime(tmp_path: Path, sink: Any) -> Any:
    repo = Repository(tmp_path / "vault")
    repo.init()
    cfg = repo.read_config()
    cfg["runtime"] = {"context": {"extended": True, "metering": True}}
    repo.configure(cfg)
    rt = build_runtime(repo.root, usage_sink=sink, record_access=False)
    rt.context_metering_timeout_s = BUDGET_S
    return rt


def test_i1_slow_thread_start_shares_the_metering_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = _SlowCommitSink()
    rt = _runtime(tmp_path, sink)
    real_start = threading.Thread.start

    def _slow_start(self: threading.Thread) -> None:
        if self.name == "memfw-context-metering":
            time.sleep(START_DELAY_S)
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", _slow_start)
    _RecordingEvent.waits = []
    monkeypatch.setattr(runtime_module.threading, "Event", _RecordingEvent)

    def _write_op(cancel: threading.Event, commit_tx: Callable[..., bool]) -> None:
        sink.record_context_assembly(cancel=cancel, commit_tx=commit_tx)

    began = time.monotonic()
    rt._run_context_metering(_write_op, timeout_s=BUDGET_S)
    elapsed = time.monotonic() - began

    # Deterministic: the post-start wait gets only what the slow start left over.
    finite = [w for w in _RecordingEvent.waits if w is not None]
    assert finite, "metering never waited on its completion event"
    assert max(finite) <= BUDGET_S - START_DELAY_S + 0.005, finite
    # Wall clock (loose, scheduling noise): well under start + a fresh full budget.
    assert elapsed < START_DELAY_S + BUDGET_S, elapsed
    # The response returned before the in-flight COMMIT ended; D19: it still lands.
    assert not sink.committed.is_set()
    assert sink.committed.wait(2.0)
    assert rt.context_metering_dropped == 0


def test_i1_budget_spent_before_start_returns_without_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deadline already spent by the time the thread starts cancels a not-yet-committed write."""

    calls: list[str] = []

    class _LateSink:
        def record_context_assembly(
            self,
            *,
            cancel: threading.Event | None = None,
            commit_tx: Callable[[Callable[[], None]], bool] | None = None,
            **_: Any,
        ) -> None:
            assert cancel is not None and commit_tx is not None
            time.sleep(0.02)
            if commit_tx(lambda: calls.append("commit")):
                calls.append("claimed")

    sink = _LateSink()
    rt = _runtime(tmp_path, sink)
    real_start = threading.Thread.start

    def _very_slow_start(self: threading.Thread) -> None:
        if self.name == "memfw-context-metering":
            time.sleep(BUDGET_S + 0.02)
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", _very_slow_start)
    _RecordingEvent.waits = []
    monkeypatch.setattr(runtime_module.threading, "Event", _RecordingEvent)

    def _write_op(cancel: threading.Event, commit_tx: Callable[..., bool]) -> None:
        sink.record_context_assembly(cancel=cancel, commit_tx=commit_tx)

    began = time.monotonic()
    rt._run_context_metering(_write_op, timeout_s=BUDGET_S)
    elapsed = time.monotonic() - began
    # Only the (patched) start itself was paid: no further wait after it.
    finite = [w for w in _RecordingEvent.waits if w is not None]
    assert all(w <= 0.001 for w in finite), finite
    assert elapsed < 2 * BUDGET_S + 0.02, elapsed
    time.sleep(0.1)
    assert calls == []
    assert rt.context_metering_dropped == 1
