"""Audit Minor 4: a callback BaseException must not block handle completion.

``_fire_callbacks`` swallows ``BaseException`` so a later callback in the same
batch still runs and ``_done`` is set. This test stays on the calling thread
and does not submit work or start a process.
"""

from __future__ import annotations

import time

from memfw.runtime.notes_gateway_loader import PendingGatewayCall


def test_keyboard_interrupt_callback_still_completes_handle() -> None:
    """The second callback runs, the handle is done, and wait returns the body."""

    pending: PendingGatewayCall[str] = PendingGatewayCall()
    ran: list[bool] = []

    def raise_interrupt() -> None:
        raise KeyboardInterrupt

    def mark_ran() -> None:
        ran.append(True)

    pending.add_done_callback(raise_interrupt)
    pending.add_done_callback(mark_ran)
    pending._finish_ok("body")
    pending._fire_callbacks()

    assert ran == [True]
    assert pending._done.is_set() is True
    assert pending.wait(time.monotonic() + 1) == ("ok", "body")
