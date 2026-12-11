"""Index staleness check for the interfaces (moved from the MCP server, A3a)."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

from memfw.core.repository import Repository
from memfw.index import MemoryIndex


def _has_active_sqlite_sidecar(path: Path) -> bool:
    for suffix in ("-wal", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        try:
            if sidecar.is_symlink() or (sidecar.exists() and sidecar.stat().st_size > 0):
                return True
        except OSError:
            return True
    return False


def _indexed_ids(path: Path, *, strict_readonly: bool = False) -> set[str] | None:
    """Memory ids in the index, or None when it cannot be read."""

    if strict_readonly:
        if path.is_symlink() or not path.is_file() or _has_active_sqlite_sidecar(path):
            return None
        uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
    else:
        if not path.is_file():
            return None
        uri = f"{path.resolve().as_uri()}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("PRAGMA query_only = ON")
            return {str(row[0]) for row in db.execute("SELECT id FROM memory_rows")}
    except (OSError, sqlite3.Error):
        return None


def is_search_index_fresh(repository: Repository, *, strict_readonly: bool = False) -> bool:
    """Return True when the disposable search index exists and matches memories/."""

    path = repository.index_path
    if strict_readonly:
        if path.is_symlink() or not path.is_file() or _has_active_sqlite_sidecar(path):
            return False
    elif not path.is_file():
        return False
    if not MemoryIndex(path).schema_is_current(strict_readonly=strict_readonly):
        return False
    if repository.memories_dir.is_dir():
        indexed_at = path.stat().st_mtime
        stems: set[str] = set()
        with os.scandir(repository.memories_dir) as entries:
            for item in entries:
                if not item.name.endswith(".md"):
                    continue
                stems.add(item.name[: -len(".md")])
                if item.stat(follow_symlinks=False).st_mtime > indexed_at:
                    return False
        if repository.memories_dir.stat().st_mtime > indexed_at:
            return _indexed_ids(path, strict_readonly=strict_readonly) == stems
    return True


def ensure_search_index(repository: Repository, *, initialize_vault: bool = True) -> None:
    """Rebuild the disposable memory index when it is stale.

    Stale means: missing, built by an earlier schema generation (an index
    written by memfw 0.1.x has no ``memory_temporal`` projection and would
    answer every FTS query with nothing), older than a Markdown file, or
    holding a different set of memories than ``memories/`` once that directory
    changed after the index was built. The last check catches a file copied
    in with its old mtime kept (``rsync -a``, Syncthing, ``cp -p``) and a file
    deleted outside memfw: neither leaves a surviving file newer than the
    index. A file that cannot be parsed is skipped by the rebuild, so it only
    triggers one rebuild per directory change, never one per search.
    """

    if not is_search_index_fresh(repository):
        if initialize_vault:
            repository.init()
        else:
            # A request that already accepted the config can still encounter
            # a Markdown-only vault. Keep init's journal checks before rebuilding
            # the index, without reopening or recreating its configuration.
            with repository._locked():
                repository.ensure_legacy_search_layout()
                repository.events()
        MemoryIndex(repository.index_path).rebuild(repository)


__all__ = ["ensure_search_index", "is_search_index_fresh"]
