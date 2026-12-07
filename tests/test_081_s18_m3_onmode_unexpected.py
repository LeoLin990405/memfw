"""Audit Minor 3: an unexpected on-mode log error still warns after the handle drops."""

from __future__ import annotations

import threading
import time

from memfw.runtime import recall_shadow
from memfw.runtime.notes_gateway_loader import BoundedGatewayRunner
from memfw.runtime.runtime import Runtime


def _bare_runtime() -> Runtime:
    runtime = Runtime.__new__(Runtime)
    runtime._on_mode_logs = []
    runtime._on_mode_logs_lock = threading.Lock()
    return runtime


def test_keyerror_on_mode_log_warns_after_the_handle_drops() -> None:
    """A KeyError is removed before EOF and drain still reports shadow_log_failed."""

    recall_shadow._warned_reasons.clear()
    runtime = _bare_runtime()
    warned: list[str] = []

    def job() -> bool:
        raise KeyError("missing")

    pending = BoundedGatewayRunner().submit(job, key="search:shadow_log")
    runtime._track_on_mode_log(pending, time.monotonic() + 5)
    time.sleep(0.3)
    ok = runtime._drain_on_mode_logs(warned.append)

    assert ok is False
    assert warned == ["shadow_log_failed"]
    assert runtime._on_mode_logs == []


def test_successful_on_mode_log_drains_without_a_warning() -> None:
    """A job that returns True is dropped and drain stays successful."""

    recall_shadow._warned_reasons.clear()
    runtime = _bare_runtime()
    warned: list[str] = []

    pending = BoundedGatewayRunner().submit(lambda: True, key="search:shadow_log")
    runtime._track_on_mode_log(pending, time.monotonic() + 5)
    time.sleep(0.3)
    ok = runtime._drain_on_mode_logs(warned.append)

    assert ok is True
    assert warned == []
    assert runtime._on_mode_logs == []
