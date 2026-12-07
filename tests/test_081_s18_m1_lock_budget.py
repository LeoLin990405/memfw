"""0.8.1 step 18 M1: a budgeted shadow append does not wait out a held lock."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from memfw.runtime import recall_shadow
from memfw.runtime.recall_adapters import RecallAdapterError


def _row(vault: Path, token: str) -> dict[str, object]:
    return dict(
        vault=vault, query_sha256="a" * 64, mode="on", adapter="", source="memory",
        ids=[token], elapsed_ms=1.0, degraded=False, reason="",
    )


def test_budgeted_lock_wait_raises_without_dropping_slow_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve()
    vault = root / "vault"
    vault.mkdir()
    log = root / "trace.jsonl"
    real_write = os.write
    slow_in_write = threading.Event()

    def slow_hold(descriptor: int, payload: bytes) -> int:
        if threading.current_thread().name == "slow":
            slow_in_write.set()
            time.sleep(2.0)
        return real_write(descriptor, payload)

    def append_slow() -> None:
        recall_shadow.append_recall_shadow(log, **_row(vault, "slow-line"))

    monkeypatch.setattr(os, "write", slow_hold)
    thread = threading.Thread(target=append_slow, name="slow")
    thread.start()
    assert slow_in_write.wait(5)
    deadline = time.monotonic() + 0.3
    started = time.monotonic()
    with pytest.raises(RecallAdapterError, match="shadow_log_failed"):
        recall_shadow.append_recall_shadow(
            log, **_row(vault, "fast-line"),
            may_append=lambda: time.monotonic() < deadline,
        )
    assert time.monotonic() - started < 1.5
    thread.join(10)
    assert not thread.is_alive()
    rows = [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line
    ]
    assert [row["ids"] for row in rows] == [["slow-line"]]
