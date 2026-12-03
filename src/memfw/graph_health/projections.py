"""Strictly read-only SQLite projection loaders for graph health reporting."""

from __future__ import annotations

import os
import sqlite3
import stat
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
from memfw.ontology.model import OntologyError
from memfw.ports.projection_store import edge_set_version

DEFAULT_RELATED_DB: Final[Path] = Path(".memfw-related.sqlite")
_OPEN_FLAGS: Final[int] = (
    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
)

__all__ = [
    "DEFAULT_RELATED_DB",
    "load_related_projection",
    "load_scoped_memory_nodes",
    "load_typed_projection",
    "open_projection_sqlite_readonly",
    "run_graph_health",
]


def _open_verified_sqlite_readonly(
    path: Path,
) -> tuple[sqlite3.Connection, os.stat_result] | None:
    """Verify ``path`` is a regular non-symlink file via O_NOFOLLOW and open immutable."""
    try:
        linfo = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(linfo.st_mode):
        return None

    try:
        fd = os.open(path, _OPEN_FLAGS)
    except OSError:
        return None

    conn: sqlite3.Connection | None = None
    try:
        finfo = os.fstat(fd)
        if not stat.S_ISREG(finfo.st_mode):
            return None
        if (finfo.st_dev, finfo.st_ino) != (linfo.st_dev, linfo.st_ino):
            return None
        resolved = path.resolve()
        conn = sqlite3.connect(
            f"{resolved.as_uri()}?mode=ro&immutable=1",
            uri=True,
            timeout=5,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        post_linfo = os.lstat(path)
        if not stat.S_ISREG(post_linfo.st_mode) or (
            post_linfo.st_dev,
            post_linfo.st_ino,
        ) != (finfo.st_dev, finfo.st_ino):
            conn.close()
            return None
    except (sqlite3.Error, OSError):
        if conn is not None:
            conn.close()
        return None
    finally:
        os.close(fd)
    return conn, finfo


def open_projection_sqlite_readonly(path: Path) -> sqlite3.Connection | None:
    """Open a projection SQLite file strictly read-only without creating sidecars.

    Rejects symlinks and non-regular files via ``O_NOFOLLOW`` + ``fstat`` inode
    verification, and always enforces ``?mode=ro&immutable=1`` with
    ``PRAGMA query_only=ON`` so SQLite never creates ``-shm`` or any other file
    on disk (even when ``-wal``/``-shm``/``-journal`` sidecars already exist).
    """
    opened = _open_verified_sqlite_readonly(path)
    if opened is None:
        return None
    return opened[0]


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
    allowed_sources: tuple[str, ...] = (),
) -> tuple[list[MemoryDocument], list[MemoryNode]]:
    """Load all vault memories and filter the active scope's visible non-stub nodes."""
    all_docs = repository.list()
    legacy_default = repository.legacy_privacy_default()
    scoped = [
        MemoryNode(id=doc.id, memory_type=doc.type)
        for doc in all_docs
        if not doc.is_stub
        and doc.tenant == tenant
        and (not allowed_sources or doc.source in allowed_sources)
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

    opened = _open_verified_sqlite_readonly(path)
    if opened is None:
        return ProjectionStatus("unavailable", None, "related_projection_unreadable"), None
    conn, st = opened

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

    proj_items: set[tuple[str, str]] = set()
    for row in item_rows:
        item_id, item_hash = row["id"], row["hash"]
        if not isinstance(item_id, str) or not isinstance(item_hash, str):
            return ProjectionStatus("unavailable", None, "related_projection_unreadable"), None
        proj_items.add((item_id, item_hash))

    edges: set[tuple[str, str]] = set()
    for row in edge_rows:
        src_id, dst_id = row["src_id"], row["dst_id"]
        if not isinstance(src_id, str) or not isinstance(dst_id, str):
            return ProjectionStatus("unavailable", None, "related_projection_unreadable"), None
        edges.add((src_id, dst_id))

    vault_items = {(doc.id, str(doc.updated_at)) for doc in all_docs if doc.valid_to is None}
    status: Literal["ok", "stale"] = "stale" if proj_items != vault_items else "ok"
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

    opened = _open_verified_sqlite_readonly(path)
    if opened is None:
        return ProjectionStatus("unavailable", None, "typed_projection_unreadable"), None
    conn, st = opened

    try:
        meta_rows = conn.execute("SELECT key, value FROM meta").fetchall()
        meta: dict[str, str] = {}
        for row in meta_rows:
            key, val = row["key"], row["value"]
            if not isinstance(key, str) or not isinstance(val, str):
                return ProjectionStatus("unavailable", None, "typed_projection_unreadable"), None
            meta[key] = val
        if meta.get("schema_version") != str(SCHEMA_VERSION) or not meta.get("version"):
            return ProjectionStatus("unavailable", None, "typed_projection_unreadable"), None
        identity_mismatch = vault_identity(repository).mismatch(meta) is not None
        edge_rows = conn.execute(
            "SELECT source, target FROM edges "
            "WHERE source_kind = 'memory' AND target_kind = 'memory'"
        ).fetchall()
    except (sqlite3.Error, MemfwError, OSError, ValueError):
        return ProjectionStatus("unavailable", None, "typed_projection_unreadable"), None
    finally:
        conn.close()

    edges: set[tuple[str, str]] = set()
    for row in edge_rows:
        src, dst = row["source"], row["target"]
        if not isinstance(src, str) or not isinstance(dst, str):
            return ProjectionStatus("unavailable", None, "typed_projection_unreadable"), None
        edges.add((src, dst))

    if identity_mismatch:
        # A readable projection can predate the first event or belong to a
        # replaced vault. Its IDs cannot be associated with the current vault.
        return ProjectionStatus("stale", _mtime_utc_iso(st), None), set()

    try:
        version_stale = edge_set_version(collect_edges(repository)) != meta["version"]
    except (OntologyError, MemfwError, OSError, ValueError):
        version_stale = True

    mtime_stale = _memories_newer_than(repository.memories_dir, st.st_mtime_ns)
    status: Literal["ok", "stale"] = "stale" if (version_stale or mtime_stale) else "ok"
    return ProjectionStatus(status, _mtime_utc_iso(st), None), edges


def run_graph_health(
    repository: Repository,
    *,
    tenant: str = "",
    clearance: frozenset[str] | None = None,
    allowed_sources: tuple[str, ...] = (),
    related_db: Path = DEFAULT_RELATED_DB,
    top: int = 10,
    home: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run read-only graph health analysis over the vault's projections."""
    all_docs, nodes = load_scoped_memory_nodes(
        repository,
        tenant=tenant,
        clearance=clearance,
        allowed_sources=allowed_sources,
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
