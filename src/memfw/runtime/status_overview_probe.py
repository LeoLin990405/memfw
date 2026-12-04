"""Health-only projection of one explicitly requested public recall."""

from __future__ import annotations

import math
import re
import sqlite3
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..core.status_sqlite import StatusDatabaseUnavailable
from ..retrieval.health import HEALTH_KEY, MODES, REASON_CODES, source_category
from . import build_runtime, resolve_settings

PROBE_QUERY = "memfw-status-probe-synthetic"

_REASON_CLASSES = {
    code.partition(":")[0]: reason.affects_mode for code, reason in REASON_CODES.items()
}
_UNHEALTHY_EMPTY = {"all_sources_failed", "empty_degraded"}
_PROVIDER_FAILURES = {
    "busy": "source_busy",
    "error": "source_error",
    "invalid": "source_error",
    "skipped": "source_skipped",
    "timeout": "source_timeout",
    "unavailable": "source_unavailable",
}
_PUBLIC_SOURCES = frozenset({"fts", "hybrid", "bm25s", "pageindex", "qdrant", "qmd", "qmd-notes"})
_HOST_NAME = re.compile(r"(?:[a-z0-9-]+\.)+[a-z0-9-]+(?::[0-9]+)?", re.IGNORECASE)
_SOURCE_FAILURE_CODES = frozenset(_PROVIDER_FAILURES.values()) | {"source_fallback"}


def _public_source(name: str) -> str:
    if name in _PUBLIC_SOURCES:
        return name
    if "://" in name or _HOST_NAME.fullmatch(name):
        return "<host>"
    if name.startswith(("/", "\\")) or re.match(r"[a-zA-Z]:[/\\]", name):
        return "<root>"
    return source_category(name)


def _degraded_sources(metrics: object, reasons: list[str]) -> list[str]:
    names = set()
    for code in reasons:
        if isinstance(code, str):
            head, _, name = code.partition(":")
            if name and head in _SOURCE_FAILURE_CODES:
                names.add(_public_source(name))
    if isinstance(metrics, Mapping) and isinstance(metrics.get("providers"), list):
        for row in metrics["providers"]:
            if isinstance(row, Mapping) and isinstance(row.get("name"), str):
                status = row.get("status")
                if isinstance(status, str) and status in _PROVIDER_FAILURES:
                    names.add(_public_source(row["name"]))
    return sorted(f"source_degraded:{name}" for name in names)


def _reason_heads(reasons: list[str]) -> list[str]:
    return sorted({
        code.partition(":")[0] for code in reasons
        if isinstance(code, str) and code.partition(":")[0] in _REASON_CLASSES
    })


def _elapsed_ms(value: object) -> float:
    if not isinstance(value, (float, int)) or isinstance(value, bool):
        return 0.0
    try:
        return round(float(value), 3) if math.isfinite(value) and value >= 0 else 0.0
    except OverflowError:
        return 0.0


def _by_source(metrics: object, reasons: list[str]) -> dict[str, Any]:
    groups: dict[str, dict[str, Any]] = {}
    if not isinstance(metrics, Mapping) or not isinstance(metrics.get("providers"), list):
        return groups

    for row in metrics["providers"]:
        if not isinstance(row, Mapping):
            continue
        name, status = row.get("name"), row.get("status")
        if not isinstance(name, str) or not isinstance(status, str):
            continue
        group = groups.setdefault(
            source_category(name),
            {"elapsed_ms": 0.0, "reasons": set(), "answered": False, "matched": False},
        )
        group["elapsed_ms"] = max(group["elapsed_ms"], _elapsed_ms(row.get("latency_ms")))
        group["answered"] |= status == "ok"
        kept = row.get("kept")
        group["matched"] |= status == "ok" and type(kept) is int and kept > 0
        if status != "ok":
            group["reasons"].add(_PROVIDER_FAILURES.get(status, "source_error"))
        for code in reasons:
            if isinstance(code, str) and code.partition(":")[2] == name:
                group["reasons"].update(_reason_heads([code]))

    projected = {}
    for category, group in sorted(groups.items()):
        codes = group["reasons"]
        if not group["matched"]:
            mode = "empty"
            if not group["answered"]:
                codes.add("all_sources_failed")
            else:
                codes.add("empty_degraded" if codes else "no_match")
        elif "source_fallback" in codes:
            mode = "fallback"
        else:
            mode = "degraded" if codes else "full"
        projected[category] = {
            "mode": mode,
            "reasons": sorted(codes),
            "elapsed_ms": group["elapsed_ms"],
        }
    return projected


def collect_retrieval(root: Path) -> dict[str, Any]:
    """Run one opt-in diagnostic recall and discard its hits and identifying details."""

    started = time.monotonic()
    try:
        settings = resolve_settings(usage_signal=False, record_access=False)
        runtime = build_runtime(
            root,
            tenant=settings.tenant,
            allowed_sources=settings.allowed_sources,
            embedder=settings.embedder,
            entity_enabled=settings.entity_enabled,
            usage_signal=False,
            record_access=False,
            clearance=settings.clearance,
            embedding_allow_remote=settings.embedding_allow_remote,
            fts_term_fallback=settings.fts_term_fallback,
            diagnostic_recall=True,
        )
        payload = runtime.recall_query(PROBE_QUERY, limit=1, app=settings.app or None)
        health = payload.get(HEALTH_KEY)
        if not isinstance(health, Mapping):
            raise ValueError("missing health")
        mode, raw = health.get("mode"), health.get("reasons")
        if mode not in MODES or not isinstance(raw, list):
            raise ValueError("invalid health")
        reasons = _reason_heads(raw)
        metrics = payload.get("recall_metrics")
        by_source = _by_source(metrics, raw)
        source_reasons = _degraded_sources(metrics, raw)
        unhealthy = bool(source_reasons) or mode in ("fallback", "degraded") or any(
            reason in _UNHEALTHY_EMPTY or _REASON_CLASSES[reason] in ("yes", "fallback")
            for reason in reasons
        )
    except (StatusDatabaseUnavailable, OSError, sqlite3.Error):
        mode, reasons, by_source, unhealthy = "empty", ["source_unavailable"], {}, True
        source_reasons = []
    except Exception:  # A diagnostic never publishes backend or config errors.
        mode, reasons, by_source, unhealthy = "empty", ["probe_failed"], {}, True
        source_reasons = []
    return {
        "state": "degraded" if unhealthy else "ok",
        "mode": mode,
        "reasons": source_reasons or (["probe_failed"] if unhealthy else []),
        "health_reasons": reasons,
        "elapsed_ms": _elapsed_ms((time.monotonic() - started) * 1000),
        "by_source": by_source,
    }
