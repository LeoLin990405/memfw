"""0.8.1 step 13 Minor 7: a short shadow-log write does not corrupt the next line."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from memfw.runtime import recall_shadow
from memfw.runtime.recall_adapters import RecallAdapterError


def test_short_write_is_rolled_back_and_warned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    log = tmp_path / "trace.jsonl"
    vault = tmp_path / "vault"
    vault.mkdir()
    real_write = os.write
    state = {"short": False}

    def short_once(descriptor: int, payload: bytes) -> int:
        if not state["short"] and len(payload) > 12:
            state["short"] = True
            real_write(descriptor, payload[:12])
            return 12
        return real_write(descriptor, payload)

    monkeypatch.setattr(os, "write", short_once)
    monkeypatch.setattr(recall_shadow, "_warned_reasons", set())
    row = dict(
        vault=vault, query_sha256="a" * 64, mode="on", adapter="", source="memory",
        ids=["public-hit"], elapsed_ms=1.0, degraded=False, reason="",
    )
    with pytest.raises(RecallAdapterError):
        recall_shadow.append_recall_shadow(log, **row)
    monkeypatch.setattr(os, "write", real_write)
    recall_shadow.append_recall_shadow(log, **row)
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["ids"] == ["public-hit"]
    assert any(record.message == "shadow_log_failed" for record in caplog.records)
