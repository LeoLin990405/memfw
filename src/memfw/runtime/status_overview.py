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


class ProbeGuard:
    """One ``--watch`` loop's view of its retrieval probe (ruling M6).

    The probe of a previous frame may still run after its deadline (a daemon
    thread cannot be cancelled). While it runs, a later frame of the same loop
    skips the probe instead of piling a second one on top of it, and reports
    the plain deadline section. ``skipped`` counts those frames for
    diagnostics only. Each watch loop owns one guard, so a stuck probe never
    affects another caller in the same process.

    The probe also counts as running while an adapter search it started is
    still running: the recall coordinator stops waiting for a hung source at
    its deadline but cannot stop the source's thread, so without this every
    frame would add one more hung search (audit r5 M-5).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._done: threading.Event | None = None
        self._sources: tuple[threading.Thread, ...] = ()
        self.skipped = 0

    def in_flight(self) -> bool:
        with self._lock:
            if self._done is not None and not self._done.is_set():
                return True
            self._sources = tuple(thread for thread in self._sources if thread.is_alive())
            return bool(self._sources)

    def track(self, done: threading.Event) -> None:
        with self._lock:
            self._done = done
            self._sources = ()

    def track_sources(self, threads: tuple[threading.Thread, ...]) -> None:
        with self._lock:
            self._sources = threads


#: Thread name prefix of the recall coordinator's source workers.
_RECALL_WORKER_PREFIX = "memfw-recall-"


def _recall_workers() -> set[threading.Thread]:
    return {
        thread for thread in threading.enumerate()
        if thread.name.startswith(_RECALL_WORKER_PREFIX)
    }


def _collect_before(
    root: Path, collector: Collector, until: float, delay_ms: int, *,
    guard: ProbeGuard | None = None,
) -> Section:
    timed_out = {"state": "degraded", "reasons": ["deadline"]}
    if time.monotonic() >= until:
        return timed_out
    completed: SimpleQueue[tuple[float, Section]] = SimpleQueue()
    done = threading.Event()

    def collect() -> None:
        # ``done`` is set before the result is published, so whoever receives
        # the result never sees this probe as still in flight.
        earlier = _recall_workers() if guard is not None else set()
        try:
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
        finally:
            if guard is not None:
                guard.track_sources(tuple(
                    thread for thread in _recall_workers() - earlier if thread.is_alive()
                ))
            done.set()
        completed.put((time.monotonic(), section))

    # A timed-out I/O call may finish later. It owns this queue and cannot
    # delay later sections, publish its late result, or keep the process alive.
    worker = threading.Thread(target=collect, daemon=True)
    if guard is not None:
        # Before the start, so the worker's own source report cannot be lost.
        guard.track(done)
    try:
        worker.start()
    except RuntimeError:
        done.set()
        return {"state": "error", "reasons": ["unreadable"]}
    try:
        finished, section = completed.get(timeout=max(0, until - time.monotonic()))
    except Empty:
        return timed_out
    return section if finished <= until else timed_out


def collect_overview(
    root: Path, *, probe: bool, deadline_ms: int = 5_000, runs: int = 20,
    now: datetime | None = None, probe_guard: ProbeGuard | None = None,
) -> tuple[dict[str, Any], int]:
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    collectors = _section_collectors(runs=runs, now=moment)
    slow_name, delay_ms = _slow_segment()
    sections: dict[str, Section] = {}
    # Each collected segment gets an equal base share of the deadline, but the
    # boundaries are cumulative: segment ``i`` must finish by ``(i + 1)`` shares
    # after the start, so time an earlier segment did not use carries over to
    # the next one instead of being split again (ruling M1). The last boundary
    # is the overall deadline itself. An unprobed retrieval takes no share.
    active = [name for name in collectors if probe or name != "retrieval"]
    start = time.monotonic()
    deadline = start + deadline_ms / 1000
    share = (deadline - start) / max(1, len(active))
    for name, collector in collectors.items():
        if name not in active:
            sections[name] = {"state": "not_probed", "reasons": [], "data": {}}
            continue
        position = active.index(name) + 1
        until = deadline if position == len(active) else min(deadline, start + position * share)
        delay = delay_ms if name == slow_name else 0
        guard = probe_guard if name == "retrieval" else None
        if guard is not None and guard.in_flight():
            guard.skipped += 1
            section: Section = {"state": "degraded", "reasons": ["deadline"]}
        else:
            section = _collect_before(root, collector, until, delay, guard=guard)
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
    # Segment collection order, then each segment's own reason order (ruling I-2).
    reasons = list(dict.fromkeys(
        f"{name}:{code}" for name, item in problems.items() for code in item["reasons"]
    ))
    payload = {
        "schema": "status-overview/1",
        "generated_at": moment.isoformat(),
        "overall": {"state": overall, "reasons": reasons},
        "segments": sections,
    }
    return payload, {"ok": 0, "degraded": 1, "error": 2}[overall]
