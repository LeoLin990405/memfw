"""0.8.1 step 17 M2: a short-write rollback cannot delete another append."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

from memfw.runtime import recall_shadow
from memfw.runtime.recall_adapters import RecallAdapterError


def _row(vault: Path, token: str) -> dict[str, object]:
    return dict(
        vault=vault, query_sha256="a" * 64, mode="on", adapter="", source="memory",
        ids=[token], elapsed_ms=1.0, degraded=False, reason="",
    )


def test_short_write_rollback_keeps_the_other_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve()
    vault = root / "vault"
    vault.mkdir()
    log = root / "trace.jsonl"
    recall_shadow.append_recall_shadow(log, **_row(vault, "seed"))
    real_write = os.write
    a_in_write = threading.Event()
    b_finished = threading.Event()
    results: dict[str, object] = {}

    def interleaved(descriptor: int, payload: bytes) -> int:
        if threading.current_thread().name == "A-short" and len(payload) > 12:
            # Size was captured before this write. Let the other append run if
            # the two writers are not sharing one lock.
            a_in_write.set()
            b_finished.wait(2.0)
            written = real_write(descriptor, payload[:12])
            results["a_bytes"] = written
            return written
        written = real_write(descriptor, payload)
        if threading.current_thread().name == "B-full":
            results["b_bytes"] = written
            b_finished.set()
        return written

    def append_a() -> None:
        try:
            recall_shadow.append_recall_shadow(log, **_row(vault, "a-line"))
        except RecallAdapterError as exc:
            results["a_error"] = str(exc)

    def append_b() -> None:
        if not a_in_write.wait(5):
            results["b_error"] = "A did not reach write"
            return
        try:
            recall_shadow.append_recall_shadow(log, **_row(vault, "b-line"))
        except RecallAdapterError as exc:
            results["b_error"] = str(exc)
        else:
            results["b_ok"] = True

    monkeypatch.setattr(os, "write", interleaved)
    thread_a = threading.Thread(target=append_a, name="A-short")
    thread_b = threading.Thread(target=append_b, name="B-full")
    thread_a.start()
    thread_b.start()
    thread_a.join(10)
    thread_b.join(10)
    assert not thread_a.is_alive() and not thread_b.is_alive()
    assert results.get("a_error") == "recall adapter: shadow_log_failed"
    assert results.get("b_ok") is True
    rows = [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line
    ]
    assert [row["ids"] for row in rows] == [["seed"], ["b-line"]]


def test_failed_rollback_isolates_the_partial_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve()
    vault = root / "vault"
    vault.mkdir()
    log = root / "trace.jsonl"
    real_write = os.write
    state = {"short": False}

    def short_once(descriptor: int, payload: bytes) -> int:
        if not state["short"] and len(payload) > 12:
            state["short"] = True
            real_write(descriptor, payload[:12])
            return 12
        return real_write(descriptor, payload)

    def refuse_truncate(descriptor: int, length: int) -> None:
        del descriptor, length
        raise OSError("truncate failed")

    monkeypatch.setattr(os, "write", short_once)
    monkeypatch.setattr(os, "ftruncate", refuse_truncate)
    with pytest.raises(RecallAdapterError, match="shadow_log_failed"):
        recall_shadow.append_recall_shadow(log, **_row(vault, "partial"))
    monkeypatch.setattr(os, "write", real_write)
    monkeypatch.setattr(os, "ftruncate", os.ftruncate)
    recall_shadow.append_recall_shadow(log, **_row(vault, "kept"))
    lines = log.read_bytes().splitlines()
    assert len(lines) == 2
    with pytest.raises(json.JSONDecodeError):
        json.loads(lines[0])
    assert json.loads(lines[1])["ids"] == ["kept"]
