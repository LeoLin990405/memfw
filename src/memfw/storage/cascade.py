"""Delete cascade into derived stores (fix-delete-derived-cascade, gap G3).

A hard delete erases the memory from the vault (``Repository.delete``) and
drops the FTS index file. This module carries the same delete into the other
local derived stores, *after* the DELETE event is committed, so a failure here
never undoes or blocks the delete itself:

* the related projection (``related_items``, ``related_edges`` and the
  ``related_vectors`` sqlite-vec rows): the memory's rows are deleted and the
  file is ``VACUUM``-ed so the text does not stay in free pages. When the
  vector table exists but sqlite-vec cannot be loaded, the whole file is
  removed instead (it is derived; ``memfw memory-related-build`` rebuilds it);
* the catalog (``objects``, ``links``, ``legacy_ids`` for ``mem:<id>``), then
  ``VACUUM``. No catalog tombstone is written here: the next
  ``memfw catalog build`` replays the DELETE event into ``tombstones``;
* the bm25s adapter's builds under ``~/.local/share/memfw/adapters/bm25s/
  <vault key>/``: every ``idx-*`` build whose ``docs.json`` lists the id (or
  cannot be read) is removed; the next search rebuilds;
* the corroboration and usage projections (ids, counts and times only);
* pending staged candidates under ``_candidates/`` that reference the id:
  they are marked ``status: target-deleted`` with ``target_deleted: [<id>]``;
  the body and ``content_hash`` are left untouched.

Which related and catalog files exist is not knowable from the vault alone:
``memfw memory-related-build`` writes where ``--related-db`` says (relative to
the working directory) and ``memfw catalog build --db`` anywhere. So those two
commands record the file they wrote in a small registry outside the vault,
``<cache root>/derived/<vault key>.json`` (:func:`register_derived_store`).
The cascade and ``memfw forget residue`` handle the default locations plus
every registered path that is still a regular file with the expected tables.

The vault switch ``delete: {cascade_derived: false}`` turns all of this off
(only the boolean ``false`` does; a missing, malformed or unreadable setting
leaves it on). Nothing here writes inside the vault except the candidate
marks, which follow the candidate-expiry precedent
(``memfw.capture.lifecycle``): frontmatter only, atomic replace.

No function here logs or returns memory text or host paths; reports carry
store names and counts only.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import stat
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

import yaml

from ..core import local_data
from ..core.vault_yaml import read_vault_yaml
from .candidate_files import parse_candidate_bytes, validate_candidate_hash

_LOG = logging.getLogger(__name__)

#: ``vault.yaml`` switch: ``delete: {cascade_derived: false}`` turns the cascade off.
SWITCH_SECTION: Final = "delete"
SWITCH_KEY: Final = "cascade_derived"
#: Registry of derived-store files written outside their default location.
REGISTRY_KIND: Final = "derived"
REGISTRY_FORMAT: Final = "memfw-derived-stores/1"
REGISTRY_KINDS: Final = ("related", "catalog")
#: Default locations, relative to the vault root.
RELATED_DEFAULT: Final = ".memfw-related.sqlite"
CATALOG_DEFAULT: Final = "catalog.sqlite3"
#: The bm25s adapter's data directory under the home directory (its README).
BM25S_DATA_DIR: Final = Path(".local") / "share" / "memfw" / "adapters" / "bm25s"
#: Candidate status written on a pending candidate that references a deleted memory.
TARGET_DELETED: Final = "target-deleted"
TARGET_DELETED_KEY: Final = "target_deleted"
#: Explicit ``status`` values that settle a candidate (anything else stays pending,
#: so an unknown status is still marked and counted: fail closed).
SETTLED_STATUSES: Final = frozenset(
    {"approved", "rejected", "quarantined", "applied", "expired", "deployed", TARGET_DELETED}
)
#: ``_candidates`` subdirectories that are not pending candidates for a memory:
#: deletion requests, dream rejections, and settled review outcomes
#: (``meta.review_batch`` approved/rejected, ``meta.staging`` quarantine).
CANDIDATE_SKIP_DIRS: Final = frozenset(
    {"forget", "dream-rejections", "approved", "rejected", "quarantine"}
)

_DIR_FLAGS: Final = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_O_NOFOLLOW: Final = getattr(os, "O_NOFOLLOW", 0)
_SIDECARS: Final = ("-wal", "-shm", "-journal")

#: Test hook: called with the step name before each step (lets a test fail one).
_STEP_HOOK: Callable[[str], None] | None = None
#: Store names whose cascade step failed in this process since the last
#: :func:`take_failures` (the CLI prints one stderr line and clears it).
_FAILED: set[str] = set()


def note_failure(name: str) -> None:
    """Record that the cascade step (or the whole cascade) ``name`` failed."""

    _FAILED.add(name)


def take_failures() -> set[str]:
    """The failed step names recorded so far, and clear them."""

    failed = set(_FAILED)
    _FAILED.clear()
    return failed


# --- switch -------------------------------------------------------------------


def cascade_enabled(config: Mapping[str, Any] | None) -> bool:
    """False only when ``config`` sets ``delete.cascade_derived`` to the boolean ``false``."""

    if not isinstance(config, Mapping):
        return True
    section = config.get(SWITCH_SECTION)
    if not isinstance(section, Mapping):
        return True
    return section.get(SWITCH_KEY) is not False


def cascade_enabled_for_root(root: Path | str) -> bool:
    """:func:`cascade_enabled` for the vault at ``root``; an unreadable config leaves it on."""

    try:
        config = read_vault_yaml(Path(root)).checked_config()
    except Exception:  # noqa: BLE001 - fail closed: the cascade stays on
        return True
    return cascade_enabled(config if isinstance(config, Mapping) else None)


# --- id matching --------------------------------------------------------------


def token_pattern(memory_id: str) -> re.Pattern[str]:
    """The id as a whole token: not preceded or followed by ``[A-Za-z0-9_-]``."""

    return re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(memory_id)}(?![A-Za-z0-9_-])")


def references(value: object, memory_id: str) -> bool:
    """True when ``value`` (nested mappings and lists) holds ``<id>`` or ``mem:<id>`` exactly."""

    targets = {memory_id, f"mem:{memory_id}"}
    stack: list[object] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if item in targets:
                return True
        elif isinstance(item, Mapping):
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return False


# --- registry -----------------------------------------------------------------


def registry_path(root: Path | str, *, home: Path | None = None) -> Path:
    """``<cache root>/derived/<vault key>.json`` (outside the vault), checked for writing.

    The cache-root checks open the directories; readers use :func:`_registry_read_path`,
    which only computes the path, so a delete in a vault that never registered
    anything touches nothing under the home directory beyond ``stat``.
    """

    base = local_data.cache_root(home=home, vault_root=Path(root))
    return base / REGISTRY_KIND / f"{local_data.vault_key(root)}.json"


def _registry_read_path(root: Path | str, *, home: Path | None = None) -> Path:
    base = local_data.cache_root(home=home)
    return base / REGISTRY_KIND / f"{local_data.vault_key(root)}.json"


def _read_registry(path: Path) -> dict[str, list[str]]:
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("format") != REGISTRY_FORMAT:
        return {}
    stores = payload.get("stores")
    if not isinstance(stores, dict):
        return {}
    out: dict[str, list[str]] = {}
    for kind in REGISTRY_KINDS:
        values = stores.get(kind)
        if isinstance(values, list):
            out[kind] = [value for value in values if isinstance(value, str) and value]
    return out


def registered_stores(root: Path | str, kind: str, *, home: Path | None = None) -> list[Path]:
    """Absolute paths registered for ``kind`` (``related`` or ``catalog``); [] when none."""

    try:
        path = _registry_read_path(root, home=home)
    except (OSError, ValueError):
        return []
    out: list[Path] = []
    for value in _read_registry(path).get(kind, []):
        candidate = Path(value)
        try:
            # Only a plain absolute path with no symlink anywhere along it.
            if not candidate.is_absolute() or candidate.resolve(strict=False) != candidate:
                continue
        except (OSError, RuntimeError):
            continue
        out.append(candidate)
    return out


def register_derived_store(
    root: Path | str, kind: str, store: Path | str, *, home: Path | None = None
) -> bool:
    """Record ``store`` (made absolute) for ``kind``; True when the registry was written.

    Read-modify-write under an exclusive ``flock`` on ``<registry>.lock``;
    the file is replaced atomically (0600, directory 0700). Never raises: a
    registry that cannot be written only means the cascade falls back to the
    default locations (and ``forget residue`` still checks explicit paths).
    """

    if kind not in REGISTRY_KINDS:
        raise ValueError("unknown derived-store kind")
    try:
        import fcntl

        target = registry_path(root, home=home)
        local_data.ensure_private_dir(target.parent, vault_root=Path(root))
        absolute = str(Path(store).expanduser().resolve(strict=False))
        lock_path = target.with_name(target.name + ".lock")
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | _O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            current = _read_registry(target)
            values = current.setdefault(kind, [])
            if absolute in values:
                return True
            values.append(absolute)
            payload = {
                "format": REGISTRY_FORMAT,
                "stores": {name: current.get(name, []) for name in REGISTRY_KINDS},
            }
            temporary = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
            handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as stream:
                    json.dump(payload, stream, sort_keys=True)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, target)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temporary)
        finally:
            os.close(descriptor)
    except Exception:  # noqa: BLE001 - registration is best effort by design
        _LOG.debug("could not register a derived %s store", kind)
        return False
    return True


# --- locations ----------------------------------------------------------------


def _unique(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    out: list[Path] = []
    for path in paths:
        try:
            key = str(path.resolve(strict=False))
        except (OSError, RuntimeError):
            key = str(path.absolute())
        if key not in seen:
            seen.add(key)
            out.append(path)
    return out


def related_paths(root: Path | str, *, home: Path | None = None) -> list[Path]:
    """Default ``<vault>/.memfw-related.sqlite`` plus registered related files."""

    return _unique([Path(root) / RELATED_DEFAULT, *registered_stores(root, "related", home=home)])


def catalog_paths(root: Path | str, *, home: Path | None = None) -> list[Path]:
    """Default ``<vault>/catalog.sqlite3`` plus registered catalog files."""

    return _unique([Path(root) / CATALOG_DEFAULT, *registered_stores(root, "catalog", home=home)])


def bm25s_index_dir(root: Path | str, *, home: Path | None = None) -> Path:
    """The bm25s adapter's default index directory for this vault."""

    base = home if home is not None else Path.home()
    return base / BM25S_DATA_DIR / local_data.vault_key(root)


def bm25s_builds(root: Path | str, *, home: Path | None = None) -> list[Path]:
    """Every ``idx-*`` build directory (not a symlink) of this vault's default index."""

    directory = bm25s_index_dir(root, home=home)
    try:
        if directory.is_symlink() or not directory.is_dir():
            return []
        return sorted(
            child
            for child in directory.iterdir()
            if child.name.startswith("idx-") and child.is_dir() and not child.is_symlink()
        )
    except OSError:
        return []


def _regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def candidate_files(root: Path | str) -> Iterator[Path]:
    """Markdown and JSON files under ``_candidates/`` that may be memory candidates.

    Skips ``forget/`` (deletion requests) and ``dream-rejections/``, symlinked
    directories and files, and anything that resolves outside the vault.
    """

    vault = Path(root).expanduser().resolve()
    base = vault / "_candidates"
    if base.is_symlink() or not base.is_dir():
        return

    def unreadable(error: OSError) -> None:
        raise error

    for directory, subdirs, files in os.walk(base, followlinks=False, onerror=unreadable):
        current = Path(directory)
        if current == base:
            subdirs[:] = [name for name in subdirs if name not in CANDIDATE_SKIP_DIRS]
        subdirs[:] = sorted(name for name in subdirs if not (current / name).is_symlink())
        for name in sorted(files):
            if not name.endswith((".md", ".json")) or name.startswith("."):
                continue
            path = current / name
            if not _regular_file(path):
                continue
            try:
                path.resolve().relative_to(vault)
            except (OSError, RuntimeError, ValueError):
                continue
            yield path


# --- SQLite helpers -----------------------------------------------------------


def _connect_rw(path: Path) -> sqlite3.Connection:
    """A read-write connection that never creates ``path``."""

    uri = f"file:{quote(str(path), safe='/')}?mode=rw"
    return sqlite3.connect(uri, uri=True, timeout=5)


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }


def _has_columns(connection: sqlite3.Connection, table: str, wanted: set[str]) -> bool:
    """Whether ``table`` exists with at least the ``wanted`` columns (a store we recognise)."""

    columns = {str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table}")')}
    return wanted <= columns


def _compact(connection: sqlite3.Connection) -> None:
    """Rewrite the file so deleted rows leave nothing in free pages or the WAL."""

    connection.execute("VACUUM")
    with contextlib.suppress(sqlite3.Error):
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _remove_store_file(path: Path) -> None:
    path.unlink(missing_ok=True)
    for suffix in _SIDECARS:
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def _load_vec(connection: sqlite3.Connection) -> bool:
    try:
        import sqlite_vec  # type: ignore[import-untyped]

        connection.enable_load_extension(True)
        sqlite_vec.load(connection)
        connection.enable_load_extension(False)
    except Exception:  # noqa: BLE001 - any failure means the vectors cannot be edited
        return False
    return True


def purge_related(path: Path, memory_id: str) -> int:
    """Delete ``memory_id`` from one related projection; the number of rows (or files) removed."""

    if not _regular_file(path):
        return 0
    drop_file = False
    removed = 0
    with closing(_connect_rw(path)) as connection:
        tables = _tables(connection)
        if not _has_columns(connection, "related_items", {"source", "id", "title", "path"}):
            return 0
        connection.execute("PRAGMA secure_delete=ON")
        rowids: list[int] = []
        if "related_items" in tables:
            rowids = [
                int(row[0])
                for row in connection.execute(
                    "SELECT rowid FROM related_items WHERE source = 'memory' AND id = ?",
                    (memory_id,),
                )
            ]
        if rowids and "related_vectors" in tables:
            if _load_vec(connection):
                for rowid in rowids:
                    removed += connection.execute(
                        "DELETE FROM related_vectors WHERE rowid = ?", (rowid,)
                    ).rowcount
            else:
                drop_file = True
        if not drop_file:
            if "related_edges" in tables:
                removed += connection.execute(
                    "DELETE FROM related_edges WHERE (src_source = 'memory' AND src_id = ?) "
                    "OR (dst_source = 'memory' AND dst_id = ?)",
                    (memory_id, memory_id),
                ).rowcount
            if "related_items" in tables:
                removed += connection.execute(
                    "DELETE FROM related_items WHERE source = 'memory' AND id = ?", (memory_id,)
                ).rowcount
            connection.commit()
            if removed:
                _compact(connection)
    if drop_file:
        _remove_store_file(path)
        return 1
    return removed


def purge_catalog(path: Path, memory_id: str) -> int:
    """Delete ``mem:<id>`` objects, links and legacy ids from one catalog; rows removed."""

    if not _regular_file(path):
        return 0
    ref = f"mem:{memory_id}"
    removed = 0
    with closing(_connect_rw(path)) as connection:
        tables = _tables(connection)
        if "meta" not in tables or not _has_columns(
            connection, "objects", {"ref", "kind", "tenant", "privacy", "content_hash"}
        ):
            return 0
        connection.execute("PRAGMA secure_delete=ON")
        removed += connection.execute("DELETE FROM objects WHERE ref = ?", (ref,)).rowcount
        if "links" in tables:
            removed += connection.execute(
                "DELETE FROM links WHERE src = ? OR dst = ?", (ref, ref)
            ).rowcount
        if "legacy_ids" in tables:
            removed += connection.execute("DELETE FROM legacy_ids WHERE ref = ?", (ref,)).rowcount
        connection.commit()
        if removed:
            _compact(connection)
    return removed


def _purge_column(path: Path, table: str, memory_id: str) -> int:
    if not _regular_file(path):
        return 0
    with closing(_connect_rw(path)) as connection:
        if table not in _tables(connection):
            return 0
        connection.execute("PRAGMA secure_delete=ON")
        removed = connection.execute(
            f'DELETE FROM "{table}" WHERE memory_id = ?', (memory_id,)
        ).rowcount
        connection.commit()
    return int(removed)


def _purge_projection(vault: Path, kind: str, table: str, memory_id: str, home: Path | None) -> int:
    """Delete ``memory_id`` rows from the vault's ``kind`` projection (corroboration, usage)."""

    plain = local_data.cache_root(home=home) / kind / f"{local_data.vault_key(vault)}.sqlite3"
    if not _regular_file(plain):
        return 0
    return _purge_column(local_data.projection_file(vault, kind, home=home), table, memory_id)


def bm25s_build_lists(build: Path, memory_id: str) -> bool | None:
    """Whether one bm25s build's ``docs.json`` lists ``memory_id``; None when unreadable."""

    docs = build / "docs.json"
    try:
        if docs.is_symlink() or not docs.is_file():
            return None
        payload = json.loads(docs.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("ids"), list):
        return None
    return memory_id in {str(item) for item in payload["ids"]}


def purge_bm25s(root: Path | str, memory_id: str, *, home: Path | None = None) -> int:
    """Remove every build that lists ``memory_id`` (or cannot be read); builds removed."""

    removed = 0
    for build in bm25s_builds(root, home=home):
        if bm25s_build_lists(build, memory_id) is False:
            continue
        shutil.rmtree(build)
        removed += 1
    return removed


# --- candidates ---------------------------------------------------------------


def candidate_references(raw: bytes, memory_id: str) -> tuple[bool, str] | None:
    """``(references, status)`` for one Markdown candidate, or None when it does not parse."""

    try:
        candidate = parse_candidate_bytes(Path("candidate.md"), raw)
    except Exception:  # noqa: BLE001 - an unparseable file is not a candidate here
        return None
    referenced = references(candidate.frontmatter, memory_id) or bool(
        re.search(rf"(?<![A-Za-z0-9_-])mem:{re.escape(memory_id)}(?![A-Za-z0-9_-])", candidate.body)
    )
    return referenced, effective_status(candidate.frontmatter, candidate.status)


def effective_status(frontmatter: Mapping[str, Any], parsed: str) -> str:
    """The parsed status, unless an explicit ``status`` (top level or ``metadata``) settles it.

    The candidate parser derives ``pending``/``applied``/``expired`` and ignores
    a ``status`` key, but review tooling records ``approved``, ``rejected`` or
    ``quarantined`` there; such a candidate is not pending.
    """

    if parsed != "pending":
        return parsed
    metadata = frontmatter.get("metadata")
    for source in (frontmatter, metadata if isinstance(metadata, Mapping) else {}):
        value = source.get("status")
        if isinstance(value, str) and value.strip().lower() in SETTLED_STATUSES:
            return value.strip().lower()
    return parsed


def _replace_frontmatter(path: Path, raw: bytes, frontmatter: dict[str, Any]) -> None:
    """Atomically rewrite ``path`` with new frontmatter and the original body bytes."""

    text = raw.decode("utf-8")
    raw_body = text.split("---\n", 2)[2]
    header = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False)
    updated = f"---\n{header}---\n{raw_body}".encode()
    dir_fd = os.open(path.parent, _DIR_FLAGS)
    temporary = f".{path.name}.{secrets.token_hex(6)}.tmp"
    try:
        before = os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode):
            raise OSError("candidate is not a regular file")
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, 0o600, dir_fd=dir_fd
        )
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(updated)
                stream.flush()
                os.fsync(stream.fileno())
            # A concurrent writer replaced or rewrote the file since ``raw`` was
            # read: leave its version alone (narrows the window, as
            # ``candidates-expire`` does; candidate writers take no lock).
            current = os.open(path.name, os.O_RDONLY | _O_NOFOLLOW, dir_fd=dir_fd)
            with os.fdopen(current, "rb") as stream:
                unchanged = stream.read() == raw
            if not unchanged:
                raise OSError("candidate changed while it was marked")
            os.replace(temporary, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)


def mark_candidates(root: Path | str, memory_id: str) -> int:
    """Mark pending Markdown candidates that reference ``memory_id``; candidates marked."""

    marked = 0
    for path in candidate_files(root):
        if path.suffix != ".md":
            continue
        try:
            raw = path.read_bytes()
            found = candidate_references(raw, memory_id)
            if found is None or not found[0] or found[1] != "pending":
                continue
            candidate = parse_candidate_bytes(path, raw)
            validate_candidate_hash(candidate)
            frontmatter = dict(candidate.frontmatter)
            previous = frontmatter.get(TARGET_DELETED_KEY)
            ids = [str(item) for item in previous] if isinstance(previous, list) else []
            if memory_id not in ids:
                ids.append(memory_id)
            frontmatter[TARGET_DELETED_KEY] = ids
            frontmatter["status"] = TARGET_DELETED
            _replace_frontmatter(path, raw, frontmatter)
        except Exception:  # noqa: BLE001 - one bad candidate must not stop the others
            _LOG.debug("could not mark a candidate that references a deleted memory")
            continue
        marked += 1
    return marked


# --- the cascade --------------------------------------------------------------


@dataclass
class CascadeReport:
    """Per-store counts of what was removed, and the stores whose step failed."""

    enabled: bool = True
    removed: dict[str, int] = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)


def _step(report: CascadeReport, name: str, action: Callable[[], int]) -> None:
    try:
        if _STEP_HOOK is not None:
            _STEP_HOOK(name)
        report.removed[name] = report.removed.get(name, 0) + int(action())
    except Exception:  # noqa: BLE001 - the delete is committed; report and go on
        if name not in report.failed:
            report.failed.append(name)
        note_failure(name)
        _LOG.debug("delete cascade step %s failed", name)


def cascade_delete(
    root: Path | str,
    memory_id: str,
    *,
    config: Mapping[str, Any] | None = None,
    home: Path | None = None,
) -> CascadeReport:
    """Carry a committed delete of ``memory_id`` into the derived stores (module docstring).

    ``config`` is the vault configuration when the caller already has it;
    otherwise ``vault.yaml`` is read (unreadable: the cascade runs).
    """

    enabled = cascade_enabled(config) if config is not None else cascade_enabled_for_root(root)
    report = CascadeReport(enabled=enabled)
    if not enabled:
        return report
    vault = Path(root)
    for path in related_paths(vault, home=home):
        _step(report, "related", partial(purge_related, path, memory_id))
    for path in catalog_paths(vault, home=home):
        _step(report, "catalog", partial(purge_catalog, path, memory_id))
    _step(report, "bm25s", partial(purge_bm25s, vault, memory_id, home=home))
    for kind, table in (("corroboration", "mentions"), ("usage", "used")):
        _step(report, kind, partial(_purge_projection, vault, kind, table, memory_id, home))
    _step(report, "candidates", partial(mark_candidates, vault, memory_id))
    return report


__all__ = [
    "BM25S_DATA_DIR",
    "CANDIDATE_SKIP_DIRS",
    "CATALOG_DEFAULT",
    "REGISTRY_FORMAT",
    "RELATED_DEFAULT",
    "SETTLED_STATUSES",
    "SWITCH_KEY",
    "SWITCH_SECTION",
    "TARGET_DELETED",
    "TARGET_DELETED_KEY",
    "CascadeReport",
    "bm25s_build_lists",
    "bm25s_builds",
    "bm25s_index_dir",
    "candidate_files",
    "candidate_references",
    "effective_status",
    "cascade_delete",
    "cascade_enabled",
    "cascade_enabled_for_root",
    "catalog_paths",
    "mark_candidates",
    "note_failure",
    "take_failures",
    "purge_bm25s",
    "purge_catalog",
    "purge_related",
    "references",
    "register_derived_store",
    "registered_stores",
    "registry_path",
    "related_paths",
    "token_pattern",
]
