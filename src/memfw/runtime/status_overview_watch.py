"""Repeat a status frame and stop between frames on SIGINT or SIGTERM."""

from __future__ import annotations

import os
import signal
import time
from collections.abc import Callable
from types import FrameType


def _test_frame_limit() -> int | None:
    if os.environ.get("MEMFW_TESTING") == "1":
        try:
            value = int(os.environ.get("MEMFW_STATUS_WATCH_FRAMES", ""))
        except ValueError:
            return None
        if value > 0:
            return value
    return None


def watch_overview(interval: int, draw: Callable[[], int]) -> None:
    limit = _test_frame_limit()
    stopped = False
    frames = 0

    def stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal stopped
        stopped = True

    previous: dict[signal.Signals, Callable[[int, FrameType | None], object] | int] = {}
    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            handler = signal.signal(signum, stop)
            previous[signum] = signal.SIG_DFL if handler is None else handler
        while not stopped:
            started = time.monotonic()
            draw()
            frames += 1
            if limit is not None and frames >= limit:
                return
            # The handler only sets a flag, even if the signal arrives while
            # a library used by the current frame holds an internal lock.
            while not stopped:
                elapsed = time.monotonic() - started
                if elapsed >= interval:
                    break
                time.sleep(0.1 if elapsed + 0.1 < interval else interval - elapsed)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
