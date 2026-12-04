"""Collect independent read-only status sections within a shared deadline."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from queue import Empty, Queue
from typing import Any

Section = dict[str, Any]
Collector = Callable[[Path], Section]


def _section_collectors() -> dict[str, Collector]:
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
        "memories": collect_memories,
        "conversations": collect_conversations,
        "notes": collect_notes,
        "tiers": collect_tiers,
        "catalog": collect_catalog,
        "candidates": collect_candidates,
        "retrieval": collect_retrieval,
        "cost": collect_cost,
    }


def collect_overview(
    root: Path, *, probe: bool, deadline_ms: int,
) -> tuple[dict[str, Any], int]:
    deadline = time.monotonic() + deadline_ms / 1000
    collectors = _section_collectors()
    completed: Queue[tuple[str, float, Section]] = Queue()
    sections: dict[str, Section] = {}
    pending: set[str] = set()

    def collect(name: str, collector: Collector) -> None:
        if time.monotonic() >= deadline:
            return
        try:
            section = collector(root)
        except TimeoutError:
            section = {"state": "degraded", "reasons": ["deadline"]}
        except Exception:
            section = {"state": "error", "reasons": ["collection_failed"]}
        completed.put((name, time.monotonic(), section))

    for name, collector in collectors.items():
        if name == "retrieval" and not probe:
            sections[name] = {"state": "not_probed", "reasons": []}
            continue
        pending.add(name)
        # A stuck source must not delay healthy sections or block CLI shutdown.
        worker = threading.Thread(target=collect, args=(name, collector), daemon=True)
        try:
            worker.start()
        except RuntimeError:
            pending.remove(name)
            sections[name] = {"state": "error", "reasons": ["collection_failed"]}

    while pending:
        try:
            name, finished, section = completed.get(timeout=max(0, deadline - time.monotonic()))
        except Empty:
            break
        if finished <= deadline:
            sections[name] = section
        else:
            sections[name] = {"state": "degraded", "reasons": ["deadline"]}
        pending.remove(name)

    for name in pending:
        sections[name] = {"state": "degraded", "reasons": ["deadline"]}

    problems = [item for item in sections.values() if item["state"] in {"error", "degraded"}]
    overall = "error" if any(item["state"] == "error" for item in problems) else (
        "degraded" if problems else "ok"
    )
    reasons = sorted({code for item in problems for code in item["reasons"]})
    payload = {
        "schema": "status-overview/1",
        "overall": overall,
        "reasons": reasons,
        **{name: sections[name] for name in collectors},
    }
    return payload, {"ok": 0, "degraded": 1, "error": 2}[overall]
