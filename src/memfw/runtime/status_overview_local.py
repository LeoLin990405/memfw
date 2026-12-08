"""Read-only collectors for vault metadata and SQLite projections."""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from typing import Any

from memfw.core.errors import IntegrityError, MemfwError
from memfw.core.models import Layer, Tier
from memfw.core.repository import Repository, open_vault
from memfw.core.status_sqlite import (
    StatusDatabaseUnavailable,
    open_status_database,
    status_file_signature,
)
from memfw.meta import list_batch_candidates
from memfw.notes.index import FTS_TOKENIZERS, NotesIndex
from memfw.ports.privacy import parse_clearance
from memfw.runtime import build_runtime
from memfw.stats import tier_status_metrics

_MEMORY_COUNTS = (
    "memories",
    "memory_documents",
    "change_event_documents",
    "vault_documents_considered",
)
_CATALOG_TABLES = ("objects", "links", "legacy_ids", "projections", "tombstones")
_PROJECTION_NAMES = ("bm25s", "fts", "hybrid", "obsidian", "qdrant", "qmd", "shadow")
_PROJECTION_STATUSES = ("ok", "stale", "failed")


def _collect(reader: Callable[[], dict[str, Any] | None]) -> dict[str, Any]:
    try:
        fields = reader()
    except (ImportError, StatusDatabaseUnavailable):
        return {"state": "degraded", "reasons": ["unreadable"]}
    except OSError:
        return {"state": "error", "reasons": ["unreadable"]}
    except (MemfwError, ValueError, sqlite3.Error):
        return {"state": "error", "reasons": ["corrupt"]}
    if fields is None:
        return {"state": "absent", "reasons": []}
    return {"state": "ok", "reasons": [], **fields}


@contextmanager
def _guard_files(paths: Callable[[], Iterable[Path]]) -> Iterator[None]:
    before = {path: status_file_signature(path) for path in paths()}
    yield
    if {path: status_file_signature(path) for path in paths()} != before:
        raise StatusDatabaseUnavailable("Vault source changed during status read")


def _log_paths(repository: Repository) -> Iterable[Path]:
    return (
        repository.events_path,
        repository.event_state_path,
        repository.log_catalog_path,
        repository.log_segments_dir,
        repository.pending_path,
        repository.root / "events.head",
        repository.root / ".event-append.pending.json",
        *repository.log_segments_dir.rglob("*"),
    )


def _check_markdown(repository: Repository) -> None:
    if any(
        ": invalid Markdown (" in warning or "committed file missing; run fsck" in warning
        for warning in repository.list_warnings()
    ):
        raise IntegrityError("Vault contains unreadable memory Markdown")


def _read_memories(root: Path, now: datetime) -> dict[str, Any]:
    repository = open_vault(root)
    runtime = build_runtime(
        repository.root,
        tenant=os.environ.get("MEMFW_TENANT", ""),
        allowed_sources=tuple(
            source.strip()
            for source in os.environ.get("MEMFW_ALLOWED_SOURCES", "").split(",")
            if source.strip()
        ),
        clearance=parse_clearance(os.environ.get("MEMFW_MCP_CLEARANCE")),
        context_cache=False,
        usage_signal=False,
        record_access=False,
    )

    def source_paths() -> Iterable[Path]:
        return (
            *_log_paths(repository),
            repository.config_path,
            repository.index_path,
            repository.memories_dir,
            *repository.memories_dir.glob("*.md"),
        )

    with _guard_files(source_paths):
        status = runtime.status(repository, overview_at=now)
        _check_markdown(repository)
    return {
        **{key: status[key] for key in _MEMORY_COUNTS},
        "layers": {layer.value: status["layers"][layer.value] for layer in Layer},
        "tiers": {tier.value: status["tiers"][tier.value] for tier in Tier},
        "index_exists": status["index_exists"],
        "changed_7d": status["changed_7d"],
        "conflicts_open": status["conflicts_open"],
        "log": {
            "event_count": status["log"]["event_count"],
            "head": _digest_or_none(status["log"]["head"]),
        },
    }


def collect_memories(root: Path, *, now: datetime | None = None) -> dict[str, Any]:
    return _collect(lambda: _read_memories(root, now or datetime.now(UTC)))


def _read_notes(root: Path) -> dict[str, Any] | None:
    path = root.expanduser() / ".memfw-notes.sqlite"
    if status_file_signature(path, regular_only=True) is None:
        return None
    with open_status_database(path) as connection:
        indexed_at = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
        status = NotesIndex(path).read_status(connection, overview=True)
    output = {
        key: status[key]
        for key in ("exists", "notes", "sections", "vectors", "vec_enabled")
    }
    output["index"] = {
        "notes": status["notes"],
        "sections": status["sections"],
        "last_indexed_at": indexed_at,
        "pending_embeddings": status["pending_embeddings"],
    }
    tokenizer = status.get("fts_tokenizer")
    if tokenizer in FTS_TOKENIZERS:
        output["fts_tokenizer"] = tokenizer
    dimension = status.get("dimension")
    if isinstance(dimension, str) and re.fullmatch(r"[0-9]{1,10}", dimension):
        output["dimension"] = int(dimension)
    return output


def collect_notes(root: Path) -> dict[str, Any]:
    try:
        fields = _read_notes(root)
    except (StatusDatabaseUnavailable, ImportError):
        # Pending -wal/-journal state, a source changing mid-read or a
        # missing sqlite-vec reader is reduced availability, not corruption.
        return {"state": "degraded", "reasons": ["unreadable"]}
    except (OSError, ValueError, sqlite3.Error):
        return {"state": "error", "reasons": ["corrupt"]}
    return (
        {"state": "absent", "reasons": []}
        if fields is None
        else {"state": "ok", "reasons": [], **fields}
    )


def _read_tiers(root: Path) -> dict[str, Any]:
    repository = open_vault(root)
    with _guard_files(lambda: repository.root.rglob("*")):
        tiers = tier_status_metrics(repository)
        _check_markdown(repository)
    return dict(tiers)


def collect_tiers(root: Path) -> dict[str, Any]:
    return _collect(lambda: _read_tiers(root))


def _nonnegative_counts(source: object, keys: tuple[str, ...]) -> dict[str, int]:
    if not isinstance(source, Mapping):
        return {}
    return {key: value for key in keys if type(value := source.get(key)) is int and value >= 0}


def _format_timestamp(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        timestamp = datetime.fromisoformat(value)
        if timestamp.tzinfo is not None:
            return timestamp.astimezone(UTC).isoformat()
    except (OverflowError, ValueError):
        pass
    return None


def _digest_or_none(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value):
        return value
    return None


def _public_projection(row: Mapping[str, object]) -> dict[str, Any]:
    output: dict[str, Any] = {"name": row["name"]}
    output.update(_nonnegative_counts(row, ("generation",)))
    status = row.get("status")
    if status in _PROJECTION_STATUSES:
        output["status"] = status
    stamp = _format_timestamp(row.get("built_at"))
    if stamp is not None:
        output["built_at"] = stamp
    output["authority_head"] = _digest_or_none(row.get("authority_head"))
    counts = _nonnegative_counts(row.get("counts"), ("admitted",))
    if counts:
        output["counts"] = counts
    return output


def _read_catalog(root: Path) -> dict[str, Any] | None:
    path = root.expanduser() / "catalog.sqlite3"
    if status_file_signature(path, regular_only=True) is None:
        return None
    try:
        reader = import_module("memfw.core._catalog_status_reader")
    except ModuleNotFoundError as exc:
        if exc.name != "memfw.core._catalog_status_reader":
            raise
        # Editable installs use the workspace package.
        reader = import_module("memfw_catalog.status_reader")

    with open_status_database(path) as connection:
        status = reader.read_catalog_status(connection)
    projections = status.get("projections")
    return {
        "exists": True,
        "schema_version": _nonnegative_counts(status, ("schema_version",)).get("schema_version"),
        "authority_head": _digest_or_none(status.get("authority_head")),
        **_nonnegative_counts(status, ("generation",)),
        "counts": _nonnegative_counts(status.get("counts"), _CATALOG_TABLES),
        "projections": [
            _public_projection(row)
            for row in projections
            if isinstance(row, Mapping) and row.get("name") in _PROJECTION_NAMES
        ]
        if isinstance(projections, list)
        else [],
    }


def collect_catalog(root: Path) -> dict[str, Any]:
    return _collect(lambda: _read_catalog(root))


def _read_candidates(root: Path, now: datetime) -> dict[str, Any]:
    from memfw.runtime.fleet_compat import FleetCompatEngine

    repository = open_vault(root)
    with _guard_files(lambda: (*_log_paths(repository), repository.root / "_candidates")):
        status, _ = FleetCompatEngine._candidates_stats_with_age(repository, strict=True)
        records = list_batch_candidates(repository.root, now=now)
    ages = []
    for record in records:
        try:
            created_at = datetime.fromisoformat(record.created_at)
        except ValueError:
            continue
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        ages.append((now - created_at).days)
    return {
        **_nonnegative_counts(status, ("pending_total", "approved", "rejected")),
        "oldest_pending_days": _nonnegative_counts(status, ("oldest_pending_days",)).get(
            "oldest_pending_days"
        ),
        "pending_count": len(records),
        "oldest_age_days": max(ages, default=None),
    }


def collect_candidates(root: Path, *, now: datetime | None = None) -> dict[str, Any]:
    return _collect(lambda: _read_candidates(root, now or datetime.now(UTC)))
