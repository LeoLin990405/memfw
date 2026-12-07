"""0.8.1 step 17 I5: a finished on-mode Fleet log handle is dropped before drain."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from memfw.runtime.notes_gateway_loader import BoundedGatewayRunner
from memfw.runtime.runtime import Runtime


def test_completed_on_mode_handles_are_gone_before_drain(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    runtime = Runtime(
        vault, tenant="probe", allowed_sources=(), embedder=None, entity_enabled=False,
        context_cache=False,
    )
    runner = BoundedGatewayRunner(max_inflight=1)
    started = threading.Event()
    release = threading.Event()

    def blocked() -> bool:
        started.set()
        assert release.wait(5)
        return True

    inflight = runner.submit(blocked, key="probe")
    deadline = time.monotonic() + 10
    runtime._track_on_mode_log(inflight, deadline)
    assert started.wait(2)
    assert len(runtime._on_mode_logs) == 1
    release.set()
    assert inflight.wait(deadline) == ("ok", True)
    assert len(runtime._on_mode_logs) == 0

    observed: list[tuple[int, int]] = []
    for index in range(1, 1001):
        pending = runner.submit(lambda: True, key="probe")
        slot_deadline = time.monotonic() + 10
        runtime._track_on_mode_log(pending, slot_deadline)
        assert pending.wait(slot_deadline) == ("ok", True)
        if index in (1, 10, 100, 500, 1000):
            observed.append((index, len(runtime._on_mode_logs)))
    assert observed == [(1, 0), (10, 0), (100, 0), (500, 0), (1000, 0)]
    assert len(runtime._on_mode_logs) == 0
    runtime._drain_on_mode_logs(None)
    assert len(runtime._on_mode_logs) == 0
