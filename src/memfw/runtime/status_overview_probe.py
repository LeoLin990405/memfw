"""Health-only projection of one explicitly requested public recall."""

from __future__ import annotations

import math
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ..core.status_privacy import status_location_marker, status_secret_prefix
from ..core.status_sqlite import StatusDatabaseUnavailable
from ..history.redact import has_secret
from ..ports.types import check_name
from ..retrieval.health import HEALTH_KEY, MODES, REASON_CODES, source_category
from . import build_runtime, resolve_settings
from .recall_adapters import RecallAdapterError, public_config_token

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
_SOURCE_FAILURE_CODES = frozenset(_PROVIDER_FAILURES.values()) | {"source_fallback"}


def _public_source(name: str, configured: frozenset[str]) -> str:
    if name in _PUBLIC_SOURCES:
        return name
    location = status_location_marker(name)
    if location is not None:
        return location
    if name in configured and not status_secret_prefix(name) and not has_secret(name):
        try:
            return check_name(name, what="provider")
        except ValueError:
            pass
    return source_category(name)


def _degraded_sources(
    metrics: object, reasons: list[str], public_name: Callable[[str], str],
) -> list[str]:
    names = set()
    for code in reasons:
        if isinstance(code, str):
            head, _, name = code.partition(":")
            if name and head in _SOURCE_FAILURE_CODES:
                names.add(public_name(name))
    if isinstance(metrics, Mapping) and isinstance(metrics.get("providers"), list):
        for row in metrics["providers"]:
            if isinstance(row, Mapping) and isinstance(row.get("name"), str):
                status = row.get("status")
                if isinstance(status, str) and status in _PROVIDER_FAILURES:
                    names.add(public_name(row["name"]))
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


def _by_source(
    metrics: object, reasons: list[str], label: Callable[[str], str],
) -> dict[str, Any]:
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
            label(name),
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


def _without_semantic_source(mode: str, raw: list[Any]) -> tuple[str, list[Any]]:
    """Drop ``semantic_unavailable`` when no semantic source is configured.

    Without it, an empty FTS reply is an ordinary ``no_match`` and a reply with
    hits is ``full`` unless another reason still degrades it.
    """

    kept = [code for code in raw if code != "semantic_unavailable"]
    degrading = any(
        isinstance(code, str)
        and _REASON_CLASSES.get(code.partition(":")[0]) in ("yes", "fallback")
        for code in kept
    )
    if degrading:
        return mode, kept
    kept = ["no_match" if code == "empty_degraded" else code for code in kept]
    return ("full" if mode == "degraded" else mode), list(dict.fromkeys(kept))


def collect_retrieval(root: Path) -> dict[str, Any]:
    """Run one opt-in diagnostic recall and discard its hits and identifying details."""

    started = time.monotonic()
    config_error: str | None = None
    semantic: str | None = None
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
        metrics = payload.get("recall_metrics")
        configured = runtime.diagnostic_provider_names
        if runtime.embedder is None and not configured:
            # Ruling Q-probe-healthy: no semantic source is configured, so
            # its absence is information (``semantic: none``), not a fault.
            semantic = "none"
            mode, raw = _without_semantic_source(mode, raw)
        reasons = _reason_heads(raw)

        def public_name(name: str) -> str:
            return _public_source(name, configured)

        by_source = _by_source(metrics, raw, source_category)
        by_provider = _by_source(metrics, raw, public_name)
        source_reasons = _degraded_sources(metrics, raw, public_name)
        unhealthy = bool(source_reasons) or mode in ("fallback", "degraded") or any(
            reason in _UNHEALTHY_EMPTY or _REASON_CLASSES[reason] in ("yes", "fallback")
            for reason in reasons
        )
    except RecallAdapterError as exc:
        # The same load-time codes that make ``two_stage`` fail closed with
        # ``config_error``; a configuration fault is never a source label.
        config_error = public_config_token(exc)
        mode, reasons, by_source, unhealthy = "empty", ["probe_failed"], {}, True
        by_provider = {}
        source_reasons = []
    except (StatusDatabaseUnavailable, OSError, sqlite3.Error):
        mode, reasons, by_source, unhealthy = "empty", ["source_unavailable"], {}, True
        by_provider = {}
        source_reasons = []
    except KeyboardInterrupt:
        # The probe runs in a collector thread, so this is adapter code, not the
        # operator's Ctrl-C: report it like SystemExit instead of letting the
        # thread die with a traceback that names source paths (int082b M-5).
        if threading.current_thread() is threading.main_thread():
            raise
        mode, reasons, by_source, unhealthy = "empty", ["probe_failed"], {}, True
        by_provider = {}
        source_reasons = []
    except BaseException:  # A diagnostic never publishes backend or config errors.
        # Includes SystemExit from adapter code, which would otherwise end the
        # collection thread silently and read as a deadline.
        mode, reasons, by_source, unhealthy = "empty", ["probe_failed"], {}, True
        by_provider = {}
        source_reasons = []
    report: dict[str, Any] = {
        "state": "degraded" if unhealthy else "ok",
        "mode": mode,
        "reasons": source_reasons or (["probe_failed"] if unhealthy else []),
        "health_reasons": reasons,
        "elapsed_ms": _elapsed_ms((time.monotonic() - started) * 1000),
        "by_source": by_source,
        "by_provider": by_provider,
    }
    if semantic is not None:
        report["semantic"] = semantic
    if config_error is not None:
        report["error"] = config_error
    return report
