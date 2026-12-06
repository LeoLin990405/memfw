"""0.8.1 step 13 I1: Fleet returns before the log write, and an expired budget does not append."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.runtime import recall_shadow
from tests.test_wire_fleet_notes_gateway import _call_tool


def _vault(
    tmp_path: Path, *, mode: str, total: float, shadow: float, cap: int | None,
) -> tuple[Gateway, Path]:
    area = tmp_path.resolve()
    repo = Repository(area / "vault")
    repo.init()
    repo.add("Calibration", "Calibration procedure", memory_id="public-hit", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    log = area / "outside" / "trace.jsonl"
    options: dict[str, Any] = {
        "adapter_mode": mode,
        "shadow_log": str(log),
        "total_timeout_seconds": total,
        "source_timeouts": {"shadow": shadow},
    }
    if cap is not None:
        options["max_inflight"] = cap
    config = repo.read_config()
    config["runtime"] = {"recall": options}
    repo.configure(config)
    gateway = Gateway(repo.root, app="codex", fleet_compat=True, clearance="public")
    return gateway, log


def _rows(log: Path) -> int:
    return len(log.read_text().splitlines()) if log.is_file() else 0


def test_both_fleet_entries_return_while_the_append_is_held(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, log = _vault(tmp_path, mode="on", total=2.5, shadow=1.5, cap=1)
    real = recall_shadow.append_recall_shadow
    entered = threading.Event()
    release = threading.Event()

    def held(*args: Any, **kwargs: Any) -> None:
        entered.set()
        assert release.wait(3)
        real(*args, **kwargs)

    monkeypatch.setattr(recall_shadow, "_warned_reasons", set())
    monkeypatch.setattr(recall_shadow, "append_recall_shadow", held)
    box: dict[str, Any] = {}

    def run(tool: str, req_id: int) -> None:
        arguments: dict[str, Any] = {"query": "Calibration", "limit": 2}
        if tool == "memory_search":
            arguments["mode"] = "two_stage"
        started = time.monotonic()
        box[tool] = _call_tool(gateway, tool, arguments, capsys=capsys, req_id=req_id)
        box[tool + ":elapsed"] = time.monotonic() - started

    search = threading.Thread(target=run, args=("memory_search", 1))
    search.start()
    try:
        assert entered.wait(2)
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline and "memory_search:elapsed" not in box:
            time.sleep(0.01)
        assert "memory_search:elapsed" in box
        assert box["memory_search:elapsed"] < 0.75, box["memory_search:elapsed"]
        page, error = box["memory_search"]
        assert not error, page
        assert [row["id"] for row in page["results"]] == ["public-hit"]
        assert _rows(log) == 0
        recall_started = time.monotonic()
        recall_page, recall_error = _call_tool(
            gateway, "recall", {"query": "Calibration", "limit": 2}, capsys=capsys, req_id=2,
        )
        recall_elapsed = time.monotonic() - recall_started
        assert not recall_error, recall_page
        assert [row["id"] for row in recall_page["results"]] == ["public-hit"]
        assert recall_elapsed < 0.75, recall_elapsed
        assert _rows(log) == 0
    finally:
        release.set()
        search.join(3)


def test_long_running_shadow_does_not_append_after_the_log_budget(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, log = _vault(tmp_path, mode="shadow", total=0.8, shadow=0.3, cap=None)
    real = recall_shadow.append_recall_shadow
    monkeypatch.setattr(recall_shadow, "_warned_reasons", set())

    def late(*args: Any, **kwargs: Any) -> None:
        time.sleep(0.8)
        real(*args, **kwargs)

    for tool, req_id in (("memory_search", 1), ("recall", 2)):
        monkeypatch.setattr(recall_shadow, "append_recall_shadow", late)
        arguments: dict[str, Any] = {"query": "Calibration", "limit": 2}
        if tool == "memory_search":
            arguments["mode"] = "two_stage"
        before = _rows(log)
        started = time.monotonic()
        page, error = _call_tool(gateway, tool, arguments, capsys=capsys, req_id=req_id)
        elapsed = time.monotonic() - started
        assert not error, page
        assert [row["id"] for row in page["results"]] == ["public-hit"]
        assert elapsed < 0.55, elapsed
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and "timeout" not in recall_shadow._warned_reasons:
            time.sleep(0.02)
        assert "timeout" in recall_shadow._warned_reasons
        assert _rows(log) == before


def test_late_publisher_does_not_write_after_the_log_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A publisher that wakes after the budget discards the line and warns.

    The hung factory is not waited on, and the deadline is not extended so a
    timeout line can land late.
    """

    from memfw.runtime import build_runtime, recall_shadow
    from memfw.runtime.runtime import Runtime
    from tests.test_cursor_081_shadowlog_hold import (
        QUERY,
        TITLE,
        _base_vault,
        _write_recall,
    )

    root = tmp_path.resolve()
    repo = _base_vault(root)
    repo.add(TITLE, QUERY, memory_id="m-primary")
    log = root / "shadow.jsonl"
    _write_recall(repo, {
        "adapter_mode": "shadow", "shadow_log": str(log), "total_timeout_seconds": 0.05,
    })
    entered = threading.Event()
    release = threading.Event()

    def blocked_factory(*_args: Any, **_kwargs: Any) -> list[Any]:
        entered.set()
        assert release.wait(4)
        return []

    real_start = threading.Thread.start

    def delayed_start(thread: threading.Thread) -> None:
        if thread.name == "memfw-recall-shadow":
            time.sleep(0.4)
        real_start(thread)

    monkeypatch.setattr(Runtime, "recall_adapters", blocked_factory)
    monkeypatch.setattr(recall_shadow, "_warned_reasons", set())
    runtime = build_runtime(repo.root, record_access=False)
    monkeypatch.setattr(threading.Thread, "start", delayed_start)
    try:
        payload = runtime.search(QUERY, limit=2, mode="two_stage")
        assert [row["id"] for row in payload["results"]] == ["m-primary"]
        assert entered.wait(2)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and "timeout" not in recall_shadow._warned_reasons:
            time.sleep(0.02)
        assert "timeout" in recall_shadow._warned_reasons
        assert not log.exists() or log.read_text(encoding="utf-8").strip() == ""
    finally:
        release.set()


def test_scope_all_does_not_add_the_two_log_waits(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, _log = _vault(tmp_path, mode="on", total=2.5, shadow=1.5, cap=2)
    real = recall_shadow.append_recall_shadow
    release = threading.Event()
    entered = threading.Semaphore(0)

    def held(*args: Any, **kwargs: Any) -> None:
        entered.release()
        assert release.wait(3)
        real(*args, **kwargs)

    monkeypatch.setattr(recall_shadow, "_warned_reasons", set())
    monkeypatch.setattr(recall_shadow, "append_recall_shadow", held)
    try:
        started = time.monotonic()
        page, error = _call_tool(gateway, "memory_search", {
            "query": "Calibration", "limit": 2, "mode": "two_stage", "search_scope": "all",
        }, capsys=capsys)
        elapsed = time.monotonic() - started
        assert not error, page
        assert [row["id"] for row in page["results"]] == ["public-hit"]
        assert elapsed < 0.75, elapsed
        assert entered.acquire(timeout=2)
        assert entered.acquire(timeout=2)
    finally:
        release.set()
