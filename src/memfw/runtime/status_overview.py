"""Collect independent read-only status sections within a shared deadline."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import Any

Section = dict[str, Any]
Collector = Callable[[Path], Section]


def _section_collectors(*, runs: int, now: datetime) -> dict[str, Collector]:
    from .status_overview_local import (
        collect_candidates,
        collect_catalog,
        collect_memories,
        collect_notes,
        collect_tiers,
    )
    from .status_overview_probe import collect_retrieval
    from .status_overview_worker import collect_conversations, collect_cost

    return {
        "memories": partial(collect_memories, now=now),
        "conversations": partial(collect_conversations, runs=runs, now=now),
        "notes": collect_notes,
        "tiers": collect_tiers,
        "catalog": collect_catalog,
        "candidates": partial(collect_candidates, now=now),
        "retrieval": collect_retrieval,
        "cost": partial(collect_cost, now=now),
    }


def _slow_segment() -> tuple[str, int]:
    if os.environ.get("MEMFW_TESTING") == "1":
        name, _, raw = os.environ.get("MEMFW_STATUS_SLOW_SEGMENT", "").partition(":")
        if raw.isascii() and raw.isdecimal() and len(raw) <= 12:
            return name, int(raw)
    return "", 0


def _collect_before(
    root: Path, collector: Collector, until: float, delay_ms: int,
) -> Section:
    timed_out = {"state": "degraded", "reasons": ["deadline"]}
    if time.monotonic() >= until:
        return timed_out
    completed: SimpleQueue[tuple[float, Section]] = SimpleQueue()

    def collect() -> None:
        if delay_ms:
            time.sleep(delay_ms / 1000)
        if time.monotonic() >= until:
            return
        try:
            section = collector(root)
        except TimeoutError:
            section = timed_out
        except (TypeError, ValueError):
            section = {"state": "error", "reasons": ["corrupt"]}
        except Exception:
            section = {"state": "error", "reasons": ["unreadable"]}
        completed.put((time.monotonic(), section))

    # A timed-out I/O call may finish later. It owns this queue and cannot
    # delay later sections, publish its late result, or keep the process alive.
    worker = threading.Thread(target=collect, daemon=True)
    try:
        worker.start()
    except RuntimeError:
        return {"state": "error", "reasons": ["unreadable"]}
    try:
        finished, section = completed.get(timeout=max(0, until - time.monotonic()))
    except Empty:
        return timed_out
    return section if finished <= until else timed_out


def collect_overview(
    root: Path, *, probe: bool, deadline_ms: int = 5_000, runs: int = 20,
    now: datetime | None = None,
) -> tuple[dict[str, Any], int]:
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    collectors = _section_collectors(runs=runs, now=moment)
    slow_name, delay_ms = _slow_segment()
    sections: dict[str, Section] = {}
    deadline = time.monotonic() + deadline_ms / 1000
    for index, (name, collector) in enumerate(collectors.items()):
        if name == "retrieval" and not probe:
            sections[name] = {"state": "not_probed", "reasons": [], "data": {}}
            continue
        started = time.monotonic()
        remaining = max(0, deadline - started)
        until = started + remaining / (len(collectors) - index)
        section = _collect_before(root, collector, until, delay_ms if name == slow_name else 0)
        state, reasons = section["state"], section["reasons"]
        sections[name] = {"state": state, "reasons": reasons}
        if reasons != ["deadline"]:
            sections[name]["data"] = {
                key: value for key, value in section.items() if key not in {"state", "reasons"}
            }

    problems = {
        name: item for name, item in sections.items() if item["state"] in {"error", "degraded"}
    }
    overall = "error" if any(item["state"] == "error" for item in problems.values()) else (
        "degraded" if problems else "ok"
    )
    reasons = sorted({
        f"{name}:{code}" for name, item in problems.items() for code in item["reasons"]
    })
    payload = {
        "schema": "status-overview/1",
        "generated_at": moment.isoformat(),
        "overall": {"state": overall, "reasons": reasons},
        "segments": sections,
    }
    return payload, {"ok": 0, "degraded": 1, "error": 2}[overall]
