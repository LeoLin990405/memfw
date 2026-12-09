"""Repeat a status frame and stop between frames on SIGINT or SIGTERM."""

from __future__ import annotations

import os
import signal
import time
from collections.abc import Callable
from pathlib import Path
from types import FrameType

_Handler = Callable[[int, FrameType | None], object] | int

#: Upper bound of the gated test pause, so a broken test cannot hang a run.
_TEST_PAUSE_SECONDS = 10.0


def _test_frame_limit() -> int | None:
    if os.environ.get("MEMFW_TESTING") == "1":
        try:
            value = int(os.environ.get("MEMFW_STATUS_WATCH_FRAMES", ""))
        except ValueError:
            return None
        if value > 0:
            return value
    return None


class WatchSignals:
    """SIGINT/SIGTERM handlers that only set a flag, installed at entry.

    The command installs them as soon as it knows it is watching, before the
    overview modules are imported, and ``watch_overview`` reads the same flag.
    A signal before the first frame therefore ends the watch with exit 0 and
    no output instead of a ``KeyboardInterrupt`` traceback or a -2/-15 exit.
    """

    def __init__(self) -> None:
        self.stopped = False
        self._previous: dict[signal.Signals, _Handler] = {}

    def _stop(self, _signum: int, _frame: FrameType | None) -> None:
        # Only a flag, even if the signal arrives while a library used by the
        # current frame holds an internal lock.
        self.stopped = True

    def install(self) -> None:
        for signum in (signal.SIGINT, signal.SIGTERM):
            handler = signal.signal(signum, self._stop)
            self._previous[signum] = signal.SIG_DFL if handler is None else handler

    def restore(self) -> None:
        for signum, handler in self._previous.items():
            signal.signal(signum, handler)
        self._previous.clear()

    def hold_for_tests(self) -> None:
        """Tests only (MEMFW_TESTING=1): hold right after ``install``.

        Touches ``MEMFW_STATUS_WATCH_READY_FILE`` to announce that the
        handlers are in place, then waits before any overview import or frame
        until a signal arrives or 10 s pass. Without the gate it does nothing.
        """
        if os.environ.get("MEMFW_TESTING") != "1":
            return
        ready = os.environ.get("MEMFW_STATUS_WATCH_READY_FILE")
        if not ready:
            return
        Path(ready).touch()
        until = time.monotonic() + _TEST_PAUSE_SECONDS
        while not self.stopped and time.monotonic() < until:
            time.sleep(0.01)


def watch_overview(
    interval: int, draw: Callable[[], int], signals: WatchSignals | None = None,
) -> None:
    owned = signals is None
    active = WatchSignals() if signals is None else signals
    if owned:
        active.install()
    limit = _test_frame_limit()
    frames = 0
    try:
        while not active.stopped:
            started = time.monotonic()
            draw()
            frames += 1
            if limit is not None and frames >= limit:
                return
            while not active.stopped:
                elapsed = time.monotonic() - started
                if elapsed >= interval:
                    break
                time.sleep(0.1 if elapsed + 0.1 < interval else interval - elapsed)
    finally:
        if owned:
            active.restore()
