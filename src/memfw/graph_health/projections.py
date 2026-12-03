"""Strictly read-only SQLite projection loaders for graph health reporting."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from memfw.core.catalog_admit import admit_document_privacy
from memfw.core.errors import MemfwError
from memfw.core.local_data import vault_identity
from memfw.core.models import MemoryDocument
from memfw.core.repository import Repository
from memfw.edges import SCHEMA_VERSION, collect_edges, projection_path
from memfw.graph_health.metrics import MemoryNode, ProjectionStatus, build_health_report
from memfw.history.sources.base import open_sqlite_readonly
from memfw.ontology.model import OntologyError
from memfw.ports.projection_store import edge_set_version

DEFAULT_RELATED_DB: Final[Path] = Path(".memfw-related.sqlite")
_SQLITE_SIDECARS: Final[tuple[str, ...]] = ("-wal", "-shm", "-journal")

__all__ = [
    "DEFAULT_RELATED_DB",
    "load_related_projection",
    "load_scoped_memory_nodes",
    "load_typed_projection",
    "open_projection_sqlite_readonly",
    "run_graph_health",
]


def open_projection_sqlite_readonly(path: Path) -> sqlite3.Connection | None:
    """Open a projection SQLite file strictly read-only without creating sidecars.

    Rejects symlinks and non-regular files. Always enforces ``immutable=1`` and
    ``PRAGMA query_only=ON`` (even when ``-wal``/``-shm``/``-journal`` sidecars
    already exist next to the database) so SQLite never creates ``-shm`` or any
    other file on disk.
    """
    try:
        if path.is_symlink() or not path.is_file():
            return None
        resolved = path.resolve()
        has_sidecar = any(os.path.lexists(f"{resolved}{suffix}") for suffix in _SQLITE_SIDECARS)
    except OSError:
        return None

    if not has_sidecar:
        conn = open_sqlite_readonly(path)
        if conn is None:
            return None
        try:
            conn.execute("PRAGMA query_only=ON")
        except sqlite3.Error:
            conn.close()
            return None
        return conn

    conn = None
    try:
        conn = sqlite3.connect(
            f"{resolved.as_uri()}?mode=ro&immutable=1",
            uri=True,
            timeout=5,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
    except (sqlite3.Error, OSError):
        if conn is not None:
            conn.close()
        return None
    return conn


def _mtime_utc_iso(st: os.stat_result) -> str:
    return datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat().replace("+00:00", "Z")


def _memories_newer_than(memories_dir: Path, projection_mtime_ns: int) -> bool:
    try:
        if memories_dir.stat().st_mtime_ns > projection_mtime_ns:
            return True
        for path in memories_dir.glob("*.md"):
            try:
                if path.stat().st_mtime_ns > projection_mtime_ns:
                    return True
            except OSError:
                continue
    except OSError:
        return False
    return False


def load_scoped_memory_nodes(
    repository: Repository,
    *,
    tenant: str,
    clearance: frozenset[str] | None,
) -> tuple[list[MemoryDocument], list[MemoryNode]]:
    """Load all vault memories and filter the active scope's visible non-stub nodes."""
    all_docs = repository.list()
    legacy_default = repository.legacy_privacy_default()
    scoped = [
        MemoryNode(id=doc.id, memory_type=doc.type)
        for doc in all_docs
        if not doc.is_stub
        and doc.tenant == tenant
        and admit_document_privacy(
            doc,
            clearance=clearance,
            legacy_privacy=legacy_default,
        )
    ]
    return all_docs, scoped


def load_related_projection(
    path: Path,
    all_docs: Sequence[MemoryDocument],
) -> tuple[ProjectionStatus, set[tuple[str, str]] | None]:
    """Read memory-to-memory edges and freshness from the related SQLite projection."""
    if not os.path.lexists(path):
        return ProjectionStatus("unavailable", None, "related_projection_missing"), None
    try:
        if path.is_symlink() or not path.is_file():
            return ProjectionStatus("unavailable", None, "related_projection_unreadable"), None
        st = path.stat()
    except OSError:
        return ProjectionStatus("unavailable", None, "related_projection_unreadable"), None

    conn = open_projection_sqlite_readonly(path)
    if conn is None:
        return ProjectionStatus("unavailable", None, "related_projection_unreadable"), None

    try:
        item_rows = conn.execute(
            "SELECT id, hash FROM related_items WHERE source = 'memory'"
        ).fetchall()
        edge_rows = conn.execute(
            "SELECT src_id, dst_id FROM related_edges "
            "WHERE src_source = 'memory' AND dst_source = 'memory'"
        ).fetchall()
    except sqlite3.Error:
        return ProjectionStatus("unavailable", None, "related_projection_unreadable"), None
    finally:
        conn.close()

    proj_items = {(str(row["id"]), str(row["hash"])) for row in item_rows}
    vault_items = {(doc.id, str(doc.updated_at)) for doc in all_docs if doc.valid_to is None}
    status: Literal["ok", "stale"] = "stale" if proj_items != vault_items else "ok"
    edges = {(str(row["src_id"]), str(row["dst_id"])) for row in edge_rows}
    return ProjectionStatus(status, _mtime_utc_iso(st), None), edges


def load_typed_projection(
    repository: Repository,
    *,
    home: Path | None = None,
) -> tuple[ProjectionStatus, set[tuple[str, str]] | None]:
    """Read memory-to-memory edges and freshness from the typed-edge SQLite projection."""
    path = projection_path(repository.root, home=home)
    if not os.path.lexists(path):
        return ProjectionStatus("unavailable", None, "typed_projection_missing"), None
    try:
        if path.is_symlink() or not path.is_file():
            return ProjectionStatus("unavailable", None, "typed_projection_unreadable"), None
        st = path.stat()
    except OSError:
        return ProjectionStatus("unavailable", None, "typed_projection_unreadable"), None

    conn = open_projection_sqlite_readonly(path)
    if conn is None:
        return ProjectionStatus("unavailable", None, "typed_projection_unreadable"), None

    try:
        meta = {
            str(row["key"]): str(row["value"])
            for row in conn.execute("SELECT key, value FROM meta").fetchall()
        }
        if meta.get("schema_version") != str(SCHEMA_VERSION) or not meta.get("version"):
            return ProjectionStatus("unavailable", None, "typed_projection_unreadable"), None
        if vault_identity(repository).mismatch(meta) is not None:
            return ProjectionStatus("unavailable", None, "typed_projection_unreadable"), None
        edge_rows = conn.execute(
            "SELECT source, target FROM edges "
            "WHERE source_kind = 'memory' AND target_kind = 'memory'"
        ).fetchall()
    except (sqlite3.Error, MemfwError, OSError, ValueError):
        return ProjectionStatus("unavailable", None, "typed_projection_unreadable"), None
    finally:
        conn.close()

    try:
        version_stale = edge_set_version(collect_edges(repository)) != meta["version"]
    except (OntologyError, MemfwError, OSError, ValueError):
        version_stale = True

    mtime_stale = _memories_newer_than(repository.memories_dir, st.st_mtime_ns)
    status: Literal["ok", "stale"] = "stale" if (version_stale or mtime_stale) else "ok"
    edges = {(str(row["source"]), str(row["target"])) for row in edge_rows}
    return ProjectionStatus(status, _mtime_utc_iso(st), None), edges


def run_graph_health(
    repository: Repository,
    *,
    tenant: str = "",
    clearance: frozenset[str] | None = None,
    related_db: Path = DEFAULT_RELATED_DB,
    top: int = 10,
    home: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run read-only graph health analysis over the vault's projections."""
    all_docs, nodes = load_scoped_memory_nodes(
        repository,
        tenant=tenant,
        clearance=clearance,
    )
    related_status, related_edges = load_related_projection(related_db, all_docs)
    typed_status, typed_edges = load_typed_projection(repository, home=home)
    return build_health_report(
        tenant=tenant,
        clearance=clearance,
        nodes=nodes,
        related_status=related_status,
        related_edges=related_edges,
        typed_status=typed_status,
        typed_edges=typed_edges,
        top=top,
    )
