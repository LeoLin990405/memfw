"""Forget residue check (roadmap R5) and the deletion-request listing.

``projection_residue`` answers one question for one memory id: after the
memory was forgotten, does any derived store still carry it? It is read-only:
nothing is rebuilt, deleted or written, not even a SQLite sidecar, and the
output carries ids, table names and counts, never text or host paths.

SQLite files are opened without creating ``-wal``/``-shm``/``-journal``
files, so a store in a read-only directory is read, not reported as
unreadable residue. A file with no ``-wal`` or ``-journal`` beside it is
opened ``immutable=1``; one with a pending ``-wal`` or ``-journal`` is
copied (with that sidecar) into a private temporary directory and the copy
is read, so committed rows still in the WAL are counted. Caveat: either way
the check reads a snapshot and assumes no writer is changing the store at
that moment; run it after a rebuild finishes, not during one. The store
and its sidecars are stat-ed before and after each read; if they changed
the read runs once more, and a second change, like any torn read, fails
closed (``error: "unreadable"``, counted as residue).

The memory's *state* decides what counts as residue:

* ``deleted`` (no ``memories/<id>.md``, and a ``delete`` event for it) and
  ``absent`` (no file and no such event): any row naming the id in any store
  is residue, and so is a leftover ``.history/<id>`` directory;
* ``closed`` (the file is there with ``valid_to`` or ``superseded_by`` set):
  the FTS index may keep its rows (``as_of`` and ``include_history`` read
  them) but must not list it as current (rows whose current state cannot
  be told, with no ``memory_temporal`` row, count as residue); the related projection is
  current-only, so any item or edge is residue. Corroboration and usage
  rows of a closed memory are reported as ``retained``, not residue: the
  memory still exists and those rows hold ids, counts and times only;
* ``live``: nothing was forgotten. The checks still run and are reported, but
  ``clean`` is ``None``.

Stores checked: the FTS index (``index.sqlite3``: ``memory_rows``,
``memory_temporal``, ``memory_access``, ``memory_fts``), the related
projection (``related_items``, ``related_edges`` as source or target), the
corroboration projection (``~/.local/share/memfw/corroboration/<key>.sqlite3``
``mentions``; a vault-root ``corroboration.sqlite3`` from an earlier release,
which memfw no longer reads, is checked too when it exists, as
``corroboration_legacy``), the usage
projection (``~/.local/share/memfw/usage/<key>.sqlite3`` ``used``) and,
when a path is given, the entity projection (``entities``). A store whose file
is missing has nothing to carry and is clean; a file that cannot be read
fails closed (residue, ``error: "unreadable"``).

With the delete-cascade switch on (``delete: {cascade_derived: ...}``, default
on; :mod:`memfw.storage.cascade`) the check also covers the default and
registered related and catalog files (each check carries ``origin``:
``flag``, ``default`` or ``registered``; a default or registered location with
no file is not listed, but every store keeps at least one check), every bm25s
build of the vault's default index (an index directory that cannot be listed
is ``unreadable``), and the staged candidates under ``_candidates/``
(``candidates``: pending ones that still reference the id are residue,
``target-deleted`` ones are counted as ``marked``, files that cannot be
scanned within bounds as ``unreadable``). For a forgotten memory the related
check also counts vectors that may still be its own (``related_vectors``: owner
rows naming it, plus vectors with no owner row), and the catalog check the
memory's ``meta`` input row and ``legacy_ids``. A default or registered
related or catalog location that cannot be inspected (an error other than
``ENOENT``), one that is a symlink or not a regular file, and a registry
(or a registry kept aside as ``.corrupt-*``) that cannot be read or parsed,
give a check with ``error: "unverified"`` and a fixed ``reason``
(``permission_denied``, ``os_error``, ``parse_error``): never clean. With
the switch on every read goes through :mod:`memfw.storage.derived_read`; an
explicit path or content that cannot be read keeps ``error: "unreadable"``
and carries the ``reason`` too, and the CLI prints one stderr line naming
the stores and reasons (no path). ``.tmp-*`` directories a killed bm25s
build left are checked like builds and never removed (``detail`` names the
directory and its age). Stores keyed by the vault are looked up under its
canonical key and the key of the spelling used now
(:func:`memfw.storage.cascade.vault_keys`); for a forgotten memory, a store
under any other key that lists it is reported with ``origin: "other_key"``
(:func:`memfw.storage.cascade.other_key_stores`). Explicit options add a conversation worker state
(``summaries``: reported as ``retained``, never residue), a handoff directory
(``handoff``) and OKF export directories (``okf_export``); those match the id
as a whole token. With the switch off the report has the earlier shape and
checks, and those options are refused.

``list_forget_requests`` reads the ``memfw-http/3`` ``POST /forget``
candidates under ``<vault>/_candidates/forget/``; it never applies one.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Final, TypeVar
from urllib.parse import quote

import yaml

from ..core.models import EventKind
from ..core.repository import Repository
from ..corroboration import legacy_path as corroboration_legacy_path
from ..corroboration import projection_path as corroboration_path
from ..storage import cascade as derived
from ..storage import derived_read
from ..usage import projection_path as usage_path

_T = TypeVar("_T")

_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
#: Where ``memfw memory-related-build`` writes by default, relative to the vault.
DEFAULT_RELATED_NAME: Final = ".memfw-related.sqlite"
FORGET_DIRECTORY: Final = ("_candidates", "forget")

#: ``error`` of a check whose location exists (or may) but could not be
#: inspected at all (cascade switch on); ``reason`` then says why.
UNVERIFIED: Final = "unverified"
#: Fixed ``reason`` codes: ``permission_denied``, ``os_error``, ``parse_error``.
REASONS: Final = derived.REASONS
#: Remedy of a ``.tmp-*`` directory a killed bm25s build left behind.
TEMPORARY_BUILD_REMEDY: Final = "remove the leftover bm25s temporary directory, then rebuild"
#: Remedy of a store under another vault key that lists the memory.
OTHER_KEY_REMEDY: Final = (
    "a store under the vault key in detail lists the memory: if it is this vault's "
    "(written before the upgrade under another spelling of the vault path), remove or "
    "rebuild it; if it belongs to another vault (a copy), delete the memory there"
)

#: Stable remedy codes; the CLI prints them, it never runs them.
REMEDIES: Final = {
    "index": "memfw index rebuild",
    "related": "memfw memory-related-build",
    "corroboration": "memfw corroboration rebuild",
    "corroboration_legacy": "delete corroboration.sqlite3 at the vault root (no longer used)",
    "usage": "reset the usage projection (it holds signals only)",
    "entities": "rebuild the entity projection",
    "catalog": "memfw catalog build",
    "bm25s": "rebuild the bm25s projection",
    "qdrant": "run the Qdrant tombstone sync",
    "qmd": "rebuild the QMD projection",
    "vault": "memfw fsck",
    # fix-delete-derived-cascade (switch ``delete.cascade_derived``, default on).
    "candidates": "review or reject the candidates that reference the memory",
    "summaries": "check the conversation worker state (it could not be read)",
    "handoff": "delete the handoff packs that carry the memory",
    "okf_export": "re-run memfw okf export to a fresh directory",
}


@dataclass
class StoreCheck:
    store: str
    present: bool
    rows: dict[str, int] = field(default_factory=dict)
    residue: bool = False
    retained: bool = False
    error: str | None = None
    detail: str | None = None
    #: Where the checked location came from (cascade switch on only):
    #: ``flag``, ``default`` or ``registered``.
    origin: str | None = None
    #: A fixed code from ``REASONS`` (with ``error: "unverified"``; switch on only).
    reason: str | None = None
    #: Overrides ``REMEDIES[store]`` (a bm25s ``.tmp-*`` directory).
    remedy: str | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "store": self.store,
            "present": self.present,
            "rows": dict(self.rows),
            "residue": self.residue,
            "retained": self.retained,
        }
        if self.origin is not None:
            out["origin"] = self.origin
        if self.error is not None:
            out["error"] = self.error
        if self.detail is not None:
            out["detail"] = self.detail
        if self.reason is not None:
            out["reason"] = self.reason
        if self.residue:
            out["remedy"] = self.remedy or REMEDIES[self.store]
        return out


def _uri_connect(path: Path, query: str) -> sqlite3.Connection:
    uri = f"file:{quote(str(path), safe='/')}?{query}"
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    connection.execute("PRAGMA query_only=ON")
    return connection


@contextmanager
def _open_ro(path: Path) -> Iterator[sqlite3.Connection]:
    """A read-only connection that creates no file beside ``path`` (module docstring)."""

    sidecars = [
        path.with_name(path.name + suffix)
        for suffix in ("-wal", "-journal")
        if path.with_name(path.name + suffix).is_file()
    ]
    if not sidecars:
        with closing(_uri_connect(path, "mode=ro&immutable=1")) as connection:
            yield connection
        return
    with tempfile.TemporaryDirectory(prefix="memfw-residue-") as scratch:
        copy = Path(scratch) / "store.sqlite3"
        shutil.copyfile(path, copy)
        for sidecar in sidecars:
            shutil.copyfile(sidecar, copy.with_name(copy.name + sidecar.name[len(path.name) :]))
        # The private copy may replay its WAL or hot journal; the original is untouched.
        with closing(sqlite3.connect(copy, timeout=5)) as connection:
            connection.execute("PRAGMA query_only=ON")
            yield connection


def _signature(path: Path) -> tuple[tuple[int, int] | None, ...]:
    """``(mtime_ns, size)`` of the store and each sidecar (``None`` when absent)."""

    out: list[tuple[int, int] | None] = []
    for candidate in (path, *(path.with_name(path.name + s) for s in ("-wal", "-journal"))):
        try:
            stat = candidate.stat()
        except FileNotFoundError:
            out.append(None)
        else:
            out.append((stat.st_mtime_ns, stat.st_size))
    return tuple(out)


def _read_stable(path: Path, read: Callable[[sqlite3.Connection], _T]) -> _T:
    """``read`` on a snapshot of ``path``; retried once if the store changed meanwhile.

    An ``immutable=1`` read assumes no writer, so the store and its sidecars
    are checked before and after; a change (a writer, a new ``-wal``) means
    the read may be torn and it runs once more. A second change raises
    ``OSError``, which callers report as ``unreadable`` (fail closed).
    """

    for _attempt in range(2):
        before = _signature(path)
        with _open_ro(path) as connection:
            result = read(connection)
        if _signature(path) == before:
            return result
    raise OSError("store changed while it was read")


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type IN ('table')")
    }


def _count_rows(path: Path, queries: dict[str, tuple[str, str, tuple[Any, ...]]]) -> StoreCheck:
    """Count rows per ``label -> (table, where, params)``; missing tables count 0."""

    check = StoreCheck(store="", present=path.is_file())
    if not check.present:
        return check

    def read(connection: sqlite3.Connection) -> dict[str, int]:
        rows: dict[str, int] = {}
        tables = _tables(connection)
        for label, (table, where, params) in queries.items():
            if table not in tables:
                rows[label] = 0
                continue
            row = connection.execute(
                f'SELECT COUNT(*) FROM "{table}" WHERE {where}', params
            ).fetchone()
            rows[label] = int(row[0]) if row else 0
        return rows

    try:
        check.rows = _read_stable(path, read)
    except (sqlite3.Error, OSError):
        check.error = "unreadable"
    return check


def _index_current(path: Path, memory_id: str) -> bool | None:
    """Whether the index lists ``memory_id`` as current (no ``valid_to``/``superseded_by``).

    ``None`` when that cannot be told: the store is unreadable, or it has no
    ``memory_temporal`` row for the id. Callers that found rows for the id
    treat ``None`` as residue (fail closed).
    """

    def read(connection: sqlite3.Connection) -> tuple[Any, ...] | None:
        if "memory_temporal" not in _tables(connection):
            return None
        row = connection.execute(
            "SELECT valid_to, superseded_by FROM memory_temporal WHERE id = ?", (memory_id,)
        ).fetchone()
        return tuple(row) if row is not None else None

    try:
        row = _read_stable(path, read)
    except (sqlite3.Error, OSError):
        return None
    if row is None:
        return None
    return not (str(row[0] or "") or str(row[1] or ""))


def memory_state(repository: Repository, memory_id: str) -> str:
    """``live``, ``closed``, ``deleted`` or ``absent`` (see the module docstring)."""

    path = repository.memories_dir / f"{memory_id}.md"
    if path.is_file():
        document = repository.get(memory_id)
        if document.valid_to is not None or document.superseded_by:
            return "closed"
        return "live"
    deleted = any(
        event.kind == EventKind.DELETE and event.memory_id == memory_id
        for event in repository.events()
    )
    return "deleted" if deleted else "absent"


def _catalog_check(
    path: Path,
    memory_id: str,
    gone: bool,
    *,
    extended: bool = False,
    raise_errors: bool = False,
) -> StoreCheck:
    """``extended`` (cascade switch on) also counts the ``meta`` input row and ``legacy_ids``.

    ``raise_errors``: the caller (:func:`_strict_catalog`) has checked the
    location and maps a read failure itself.
    """

    check = StoreCheck(store="catalog", present=True if raise_errors else path.is_file())
    if not check.present:
        return check
    ref = f"mem:{memory_id}"
    extra = ("meta", "legacy_ids") if extended else ()

    def read(connection: sqlite3.Connection) -> dict[str, int]:
        objects = _tables(connection)
        rows = {"objects": 0, "links": 0, "tombstones": 0}
        if extended:
            rows.update(meta=0, legacy_ids=0)
            if "meta" in objects:
                rows["meta"] = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM meta WHERE key = ?", (f"input:{ref}",)
                    ).fetchone()[0]
                )
            if "legacy_ids" in objects:
                rows["legacy_ids"] = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM legacy_ids WHERE ref = ?", (ref,)
                    ).fetchone()[0]
                )
        if "objects" in objects:
            rows["objects"] = int(
                connection.execute(
                    "SELECT COUNT(*) FROM objects WHERE ref = ?", (ref,)
                ).fetchone()[0]
            )
        if "links" in objects:
            rows["links"] = int(
                connection.execute(
                    "SELECT COUNT(*) FROM links WHERE src = ? OR dst = ?", (ref, ref)
                ).fetchone()[0]
            )
        if "tombstones" in objects:
            rows["tombstones"] = int(
                connection.execute(
                    "SELECT COUNT(*) FROM tombstones WHERE ref = ?", (ref,)
                ).fetchone()[0]
            )
        return rows

    if raise_errors:
        check.rows = _read_stable(path, read)
    else:
        try:
            check.rows = _read_stable(path, read)
        except (sqlite3.Error, OSError):
            check.error = "unreadable"
    if check.error is None and gone:
        # A tombstone records the withdrawal event; it does not prove that the
        # exported object or its links were removed from the catalogue.
        check.residue = any(check.rows.get(name, 0) for name in ("objects", "links", *extra))
    return check


def _json_check(path: Path, memory_id: str, store: str, gone: bool) -> StoreCheck:
    check = StoreCheck(store=store, present=path.is_file())
    if not check.present:
        return check
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        check.error = "unreadable"
        return check
    return _json_rows(check, payload, memory_id, gone)


def _json_rows(check: StoreCheck, payload: object, memory_id: str, gone: bool) -> StoreCheck:
    found = 0

    def visit(value: object) -> None:
        nonlocal found
        if isinstance(value, str) and value in {memory_id, f"mem:{memory_id}"}:
            found += 1
        elif isinstance(value, dict):
            for key, child in value.items():
                if key in {"memory_id", "id", "ref"} and child in {memory_id, f"mem:{memory_id}"}:
                    found += 1
                else:
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(payload)
    check.rows = {"memory_id": found}
    if gone:
        check.residue = found > 0
    return check


def _vector_residue(path: Path, memory_id: str) -> int:
    """Vectors that may still be the memory's (read without sqlite-vec).

    Owner rows naming it (``memfw_vector_owners``, written with the vectors)
    plus every vector with no owner row: a vector whose owner is unknown
    cannot be told apart from the memory's (fail closed). Vector rowids come
    from the vec0 shadow table ``related_vectors_rowids``.
    """

    owners = derived.VECTOR_OWNERS

    def read(connection: sqlite3.Connection) -> int:
        tables = _tables(connection)
        count = 0
        if owners in tables:
            count += int(
                connection.execute(
                    f"SELECT COUNT(*) FROM \"{owners}\" WHERE source = 'memory' AND id = ?",
                    (memory_id,),
                ).fetchone()[0]
            )
        if "related_vectors_rowids" in tables:
            unowned = "SELECT COUNT(*) FROM related_vectors_rowids"
            if owners in tables:
                unowned += f' WHERE rowid NOT IN (SELECT rowid FROM "{owners}")'
            count += int(connection.execute(unowned).fetchone()[0])
        return count

    return _read_stable(path, read)


def _bm25s_build_check(build: Path, memory_id: str, gone: bool) -> StoreCheck:
    """One default bm25s build: its ``docs.json`` must be ``{"ids": [...]}`` or it is unreadable."""

    check = StoreCheck(store="bm25s", present=True, origin="default")
    listed = derived.bm25s_build_lists(build, memory_id)
    if listed is None:
        check.error = "unreadable"
        return check
    check.rows = {"memory_id": 1 if listed else 0}
    if gone:
        check.residue = listed
    return check


def _bm25s_temporary_check(directory: Path, memory_id: str, gone: bool) -> StoreCheck:
    """A ``.tmp-*`` directory a killed bm25s build left behind (never removed here).

    Same rule as a build: residue when its ``docs.json`` lists the id,
    ``unreadable`` (residue) when that is missing or cannot be read (a build
    may also still be writing it: re-run after builds finish). Its remedy is
    :data:`TEMPORARY_BUILD_REMEDY`.
    """

    check = StoreCheck(
        store="bm25s", present=True, origin="default", remedy=TEMPORARY_BUILD_REMEDY
    )
    listed = derived.bm25s_build_lists(directory, memory_id)
    if listed is None:
        check.error = "unreadable"
        return check
    check.rows = {"memory_id": 1 if listed else 0}
    if gone:
        check.residue = listed
    return check


def _related_check(path: Path, memory_id: str, state: str, *, vectors: bool = False) -> StoreCheck:
    """``vectors`` (cascade switch on) also counts, for a forgotten memory, vectors that
    may still be its own (:func:`_vector_residue`)."""

    check = _count_rows(
        path,
        {
            "related_items": ("related_items", "source = 'memory' AND id = ?", (memory_id,)),
            "related_edges": (
                "related_edges",
                "(src_source = 'memory' AND src_id = ?) OR (dst_source = 'memory' AND dst_id = ?)",
                (memory_id, memory_id),
            ),
        },
    )
    check.store = "related"
    if vectors and check.present and check.error is None and state in ("deleted", "absent"):
        try:
            check.rows["related_vectors"] = _vector_residue(path, memory_id)
        except (sqlite3.Error, OSError):
            check.error = "unreadable"
    if check.error is None and state != "live":
        check.residue = any(check.rows.values())
    return check


def _unverified(store: str, origin: str | None, reason: str) -> StoreCheck:
    """A location that exists (or may) but could not be inspected: not clean."""

    return StoreCheck(store=store, present=True, error=UNVERIFIED, origin=origin, reason=reason)


def _located(
    flag: Path | str | None, located: list[Path], defaults: set[str]
) -> list[tuple[Path, str, str]]:
    """``(path, origin, probe)``: the explicit flag, then default and registered
    locations that are not missing (:func:`memfw.storage.cascade.probe`).

    Deduplicated by device and inode (or canonical path when that cannot be
    read), so a path spelled in another letter case on a case-insensitive
    volume is checked once. A default or registered location with nothing
    there is left out (nothing to carry); the caller adds one placeholder
    check when the list comes back empty, so every store is still reported.
    A location that cannot be inspected is kept, as ``inaccessible``.
    """

    out: list[tuple[Path, str, str]] = []
    seen: set[object] = set()
    candidates: list[tuple[Path, str, str]] = []
    if flag is not None:
        flagged = Path(flag).expanduser()
        candidates.append((Path(flag), "flag", derived.probe(flagged)))
    for path in located:
        state = derived.probe(path)
        if state == derived.PROBE_MISSING:
            continue
        candidates.append((path, "default" if str(path) in defaults else "registered", state))
    for path, origin, state in candidates:
        key = derived._identity(path.expanduser())
        if key in seen:
            continue
        seen.add(key)
        out.append((path, origin, state))
    return out


def _located_checks(
    store: str,
    flag: Path | str | None,
    default: Path,
    registered: tuple[list[Path], str | None],
    check: Callable[[Path], StoreCheck],
) -> list[StoreCheck]:
    """The checks of one store with a default and registered files (related, catalog)."""

    paths, registry_reason = registered
    out: list[StoreCheck] = []
    located = _located(flag, [default, *paths], {str(default)})
    for path, origin, state in located or [(default, "default", derived.PROBE_MISSING)]:
        if derived.inaccessible(state) and origin == "flag":
            # An explicit path keeps the earlier rule: it cannot be read.
            result = StoreCheck(store=store, present=True, error="unreadable", origin=origin)
        elif derived.inaccessible(state):
            result = _unverified(store, origin, state)
        else:
            result = check(path)
            result.origin = origin
        out.append(result)
    if registry_reason is not None:
        out.append(_unverified(store, "registered", registry_reason))
    return out


def _text_files(directory: Path, suffixes: tuple[str, ...]) -> Iterator[Path]:
    """Regular files with ``suffixes`` under ``directory`` (no symlinks followed)."""

    def unreadable(error: OSError) -> None:
        raise error

    for current, subdirs, files in os.walk(directory, followlinks=False, onerror=unreadable):
        base = Path(current)
        subdirs[:] = sorted(name for name in subdirs if not (base / name).is_symlink())
        for name in sorted(files):
            path = base / name
            if name.endswith(suffixes) and not path.is_symlink() and path.is_file():
                yield path


def _token_files_check(
    store: str, directory: Path, memory_id: str, gone: bool, suffixes: tuple[str, ...]
) -> StoreCheck:
    check = StoreCheck(store=store, present=directory.is_dir() and not directory.is_symlink())
    if not check.present:
        if directory.exists() or directory.is_symlink():
            check.present = True
            check.error = "unreadable"
        return check
    pattern = derived.token_pattern(memory_id)
    found = 0
    try:
        for path in _text_files(directory, suffixes):
            if pattern.search(path.read_bytes().decode("utf-8", errors="replace")):
                found += 1
    except OSError:
        check.error = "unreadable"
        return check
    check.rows = {"files": found}
    if gone:
        check.residue = found > 0
    return check


def _candidates_check(root: Path, memory_id: str, gone: bool) -> StoreCheck:
    """Candidates under ``_candidates/`` that still reference the memory (module docstring)."""

    base = root / "_candidates"
    check = StoreCheck(store="candidates", present=base.is_dir())
    if not check.present:
        return check
    pending = marked = unreadable = 0
    try:
        for path in derived.candidate_files(root):
            try:
                scan = derived.scan_candidate(path, derived.read_candidate_file(path), memory_id)
            except Exception:  # noqa: BLE001 - untrusted file: fail closed, never crash
                # Unreadable, too deep, a cycle or an alias bomb: it cannot be
                # told clean (and no traceback or path may reach the output).
                unreadable += 1
                continue
            if not scan.referenced:
                continue
            if scan.status == "pending":
                pending += 1
            elif scan.status == derived.TARGET_DELETED:
                marked += 1
    except OSError:
        check.error = "unreadable"
        return check
    check.rows = {"pending": pending, "marked": marked, "unreadable": unreadable}
    if unreadable:
        check.error = "unreadable"
    if gone:
        check.residue = pending > 0
    return check


def _summaries_check(path: Path, memory_id: str) -> StoreCheck:
    """Worker summaries mentioning the id: reported as retained, never residue."""

    check = StoreCheck(store="summaries", present=path.is_file())
    if not check.present:
        if path.exists() or path.is_symlink():
            # A directory (or another non-file) where the state should be.
            check.present = True
            check.error = "unreadable"
        return check
    pattern = derived.token_pattern(memory_id)

    def read(connection: sqlite3.Connection) -> int:
        if "summaries" not in _tables(connection):
            return 0
        found = 0
        for row in connection.execute("SELECT summary, intent, outcome FROM summaries"):
            if any(pattern.search(str(value or "")) for value in row):
                found += 1
        return found

    try:
        found = _read_stable(path, read)
    except (sqlite3.Error, OSError):
        check.error = "unreadable"
        return check
    check.rows = {"summaries": found}
    check.retained = found > 0
    return check


# --- cascade switch on: every read through ``memfw.storage.derived_read`` -------


def _failed(
    store: str, origin: str | None, error: BaseException, *, label: str = UNVERIFIED
) -> StoreCheck:
    """A check for a failed read: ``label`` (``unverified``/``unreadable``) and its reason."""

    reason = derived_read.reason_for(error)
    derived_read.note(store, reason)
    return StoreCheck(store=store, present=True, error=label, origin=origin, reason=reason)


def _content_failed(check: StoreCheck, error: BaseException) -> StoreCheck:
    """Mark ``check`` unreadable: the location is there but its content could not be read."""

    check.error = "unreadable"
    check.reason = derived_read.reason_for(error)
    derived_read.note(check.store, check.reason)
    return check


def _strict(
    store: str,
    origin: str | None,
    action: Callable[[], StoreCheck],
    *,
    flag: bool = False,
) -> StoreCheck:
    """``action()`` with every failure mapped to a check (never raises).

    A location that cannot be inspected (or is not a regular file) is
    ``unverified`` with its reason; with ``flag`` (a path the caller named)
    the baseline label ``unreadable`` is kept, with the reason too.
    """

    try:
        check = action()
    except Exception as exc:  # noqa: BLE001 - every failure maps to a fixed reason
        return _failed(store, origin, exc, label="unreadable" if flag else UNVERIFIED)
    check.store = store
    if origin is not None:
        check.origin = origin
    return check


def _strict_rows(
    path: Path,
    queries: dict[str, tuple[str, str, tuple[Any, ...]]],
    *,
    store: str,
    follow: bool = False,
) -> StoreCheck:
    """:func:`_count_rows` through the read helper (raises :class:`derived_read.Unverified`
    when the location cannot be inspected or is not a regular file)."""

    check = StoreCheck(store=store, present=derived_read.regular_file(path, follow=follow))
    if not check.present:
        return check
    derived_read.sqlite_check(path, follow=follow)

    def read(connection: sqlite3.Connection) -> dict[str, int]:
        rows: dict[str, int] = {}
        tables = _tables(connection)
        for label, (table, where, params) in queries.items():
            if table not in tables:
                rows[label] = 0
                continue
            row = connection.execute(
                f'SELECT COUNT(*) FROM "{table}" WHERE {where}', params
            ).fetchone()
            rows[label] = int(row[0]) if row else 0
        return rows

    try:
        check.rows = _read_stable(path, read)
    except Exception as exc:  # noqa: BLE001 - content that cannot be read: fail closed
        return _content_failed(check, exc)
    return check


def _strict_related(
    path: Path, memory_id: str, state: str, *, follow: bool = False
) -> StoreCheck:
    check = _strict_rows(
        path,
        {
            "related_items": ("related_items", "source = 'memory' AND id = ?", (memory_id,)),
            "related_edges": (
                "related_edges",
                "(src_source = 'memory' AND src_id = ?) OR (dst_source = 'memory' AND dst_id = ?)",
                (memory_id, memory_id),
            ),
        },
        store="related",
        follow=follow,
    )
    if check.present and check.error is None and state in ("deleted", "absent"):
        try:
            check.rows["related_vectors"] = _vector_residue(path, memory_id)
        except Exception as exc:  # noqa: BLE001
            return _content_failed(check, exc)
    if check.error is None and state != "live":
        check.residue = any(check.rows.values())
    return check


def _strict_catalog(path: Path, memory_id: str, gone: bool, *, follow: bool = False) -> StoreCheck:
    present = derived_read.regular_file(path, follow=follow)
    if present:
        derived_read.sqlite_check(path, follow=follow)
    check = StoreCheck(store="catalog", present=present)
    if not present:
        return check
    try:
        result = _catalog_check(path, memory_id, gone, extended=True, raise_errors=True)
    except Exception as exc:  # noqa: BLE001
        return _content_failed(check, exc)
    return result


def _strict_located(
    store: str,
    flag: Path | str | None,
    default: Path,
    registered: tuple[list[Path], str | None],
    check: Callable[..., StoreCheck],
) -> list[StoreCheck]:
    """The checks of one store with a default and registered files (related, catalog).

    The explicit path comes first and keeps the baseline label ``unreadable``
    (it is followed: the caller named it). Default and registered locations
    are classified by :func:`memfw.storage.cascade.location_states`: a
    missing one is left out, one that is not a regular file or cannot be
    inspected is ``unverified`` with its reason. Each real file is checked
    once (device and inode).
    """

    paths, registry_reason = registered
    out: list[StoreCheck] = []
    seen: set[object] = set()
    if flag is not None:
        flagged = Path(flag).expanduser()
        out.append(_strict(store, "flag", lambda: check(flagged, follow=True), flag=True))
        seen.add(derived._identity(flagged))
    for path, state in derived.location_states([default, *paths]):
        if state == derived.PROBE_MISSING:
            continue
        origin = "default" if path == default else "registered"
        key = derived._identity(path)
        if derived.inaccessible(state):
            if state == derived.REASON_OS_ERROR and os.path.islink(path) and key in seen:
                # A default path linked to the file named by the flag.
                continue
            derived_read.note(store, state)
            out.append(_unverified(store, origin, state))
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(_strict(store, origin, partial(check, path)))
    if not out:
        out.append(StoreCheck(store=store, present=False, origin="default"))
    if registry_reason is not None:
        derived_read.note(store, registry_reason)
        out.append(_unverified(store, "registered", registry_reason))
    return out


def _strict_json(path: Path, memory_id: str, store: str, gone: bool) -> StoreCheck:
    """An explicit manifest (``--bm25s-manifest`` etc.): followed; ``unreadable`` if not read."""

    def action() -> StoreCheck:
        check = StoreCheck(store=store, present=derived_read.regular_file(path, follow=True))
        if not check.present:
            return check
        try:
            payload = derived_read.read_json(path, follow=True)
        except Exception as exc:  # noqa: BLE001
            return _content_failed(check, exc)
        return _json_rows(check, payload, memory_id, gone)

    return _strict(store, "flag" if store == "bm25s" else None, action, flag=True)


def _temporary_detail(directory: Path) -> str:
    """Which ``.tmp-*`` directory (its name and vault key, no host path) and how old it is."""

    try:
        info = derived_read.lstat(directory)
        age = f", {max(0, int(time.time() - info.st_mtime))} s old" if info is not None else ""
    except derived_read.Unverified:
        age = ""
    return (
        f"{directory.name} under bm25s vault key {directory.parent.name}{age}; "
        "make sure no bm25s build is running before removing it"
    )


def _strict_bm25s_build(build: Path, memory_id: str, gone: bool, *, temporary: bool) -> StoreCheck:
    check = StoreCheck(
        store="bm25s",
        present=True,
        origin="default",
        remedy=TEMPORARY_BUILD_REMEDY if temporary else None,
        detail=_temporary_detail(build) if temporary else None,
    )
    try:
        listed = derived.bm25s_build_listing(build, memory_id)
    except Exception as exc:  # noqa: BLE001
        return _content_failed(check, exc)
    check.rows = {"memory_id": 1 if listed else 0}
    if gone:
        check.residue = listed
    return check


def _strict_token_files(
    store: str, directory: Path, memory_id: str, gone: bool, suffixes: tuple[str, ...]
) -> StoreCheck:
    """``--handoff-dir`` / ``--okf-export``: files naming the id as a whole token.

    The directory itself is not followed when it is a symlink (``unreadable``,
    ``os_error``); symlinks inside it are skipped.
    """

    def action() -> StoreCheck:
        check = StoreCheck(store=store, present=derived_read.directory(directory))
        if not check.present:
            return check
        pattern = derived.token_pattern(memory_id)
        found = 0
        try:
            for path in derived_read.walk_files(
                directory, keep=lambda name: name.endswith(suffixes)
            ):
                raw = derived_read.read_bytes(path)
                if raw is not None and pattern.search(raw.decode("utf-8", errors="replace")):
                    found += 1
        except Exception as exc:  # noqa: BLE001
            return _content_failed(check, exc)
        check.rows = {"files": found}
        if gone:
            check.residue = found > 0
        return check

    return _strict(store, None, action, flag=True)


def _strict_summaries(path: Path, memory_id: str) -> StoreCheck:
    """``--worker-state``: followed (the caller named it); a directory is ``unreadable``."""

    def action() -> StoreCheck:
        check = StoreCheck(
            store="summaries", present=derived_read.regular_file(path, follow=True)
        )
        if not check.present:
            return check
        derived_read.sqlite_check(path, follow=True)
        pattern = derived.token_pattern(memory_id)

        def read(connection: sqlite3.Connection) -> int:
            if "summaries" not in _tables(connection):
                return 0
            found = 0
            for row in connection.execute("SELECT summary, intent, outcome FROM summaries"):
                if any(pattern.search(str(value or "")) for value in row):
                    found += 1
            return found

        try:
            found = _read_stable(path, read)
        except Exception as exc:  # noqa: BLE001
            return _content_failed(check, exc)
        check.rows = {"summaries": found}
        check.retained = found > 0
        return check

    return _strict("summaries", None, action, flag=True)


def _strict_candidates(root: Path, memory_id: str, gone: bool) -> StoreCheck:
    """Candidates under ``_candidates/`` (module docstring); ``rows`` always has all three keys."""

    check = StoreCheck(store="candidates", present=False)
    pending = marked = unreadable = 0
    reason: str | None = None
    try:
        check.present = derived_read.directory(derived.candidates_base(root))
        if not check.present:
            return check
        for path in derived.candidate_files(root):
            try:
                scan = derived.scan_candidate(path, derived.read_candidate_file(path), memory_id)
            except Exception as exc:  # noqa: BLE001 - untrusted file: fail closed, never crash
                # Unreadable, too deep, a cycle or an alias bomb: it cannot be
                # told clean (and no traceback or path may reach the output).
                unreadable += 1
                reason = reason or derived_read.reason_for(exc)
                continue
            if not scan.referenced:
                continue
            if scan.status == "pending":
                pending += 1
            elif scan.status == derived.TARGET_DELETED:
                marked += 1
    except Exception as exc:  # noqa: BLE001 - a directory that cannot be listed
        check.present = True
        unreadable += 1
        check.rows = {"pending": pending, "marked": marked, "unreadable": unreadable}
        if gone:
            check.residue = pending > 0
        return _content_failed(check, exc)
    check.rows = {"pending": pending, "marked": marked, "unreadable": unreadable}
    if unreadable:
        check.error = "unreadable"
        check.reason = reason or derived_read.REASON_PARSE_ERROR
        derived_read.note("candidates", check.reason)
    if gone:
        check.residue = pending > 0
    return check


def _baseline_checks(
    repository: Repository,
    memory_id: str,
    state: str,
    *,
    related_db: Path | str | None,
    entities_db: Path | str | None,
    home: Path | None,
    catalog_db: Path | str | None,
    bm25s_manifest: Path | str | None,
    qdrant_manifest: Path | str | None,
    qmd_manifest: Path | str | None,
) -> list[StoreCheck]:
    """The checks with the cascade switch off: the baseline reads, unchanged."""

    gone = state in ("deleted", "absent")
    checks: list[StoreCheck] = []

    index = _count_rows(
        repository.index_path,
        _INDEX_QUERIES(memory_id),
    )
    index.store = "index"
    _index_verdict(index, repository, memory_id, state)
    checks.append(index)

    related_path = (
        Path(related_db) if related_db is not None else repository.root / DEFAULT_RELATED_NAME
    )
    checks.append(_related_check(related_path, memory_id, state))

    mentions = {"mentions": ("mentions", "memory_id = ?", (memory_id,))}
    used = {"used": ("used", "memory_id = ?", (memory_id,))}
    corroboration = corroboration_path(repository.root, home=home)
    usage = usage_path(repository.root, home=home)
    stores: list[tuple[str, Path, dict[str, tuple[str, str, tuple[Any, ...]]]]] = [
        ("corroboration", corroboration, mentions)
    ]
    legacy = corroboration_legacy_path(repository.root)
    if legacy.is_file() or legacy.is_symlink():
        stores.append(("corroboration_legacy", legacy, mentions))
    stores.append(("usage", usage, used))
    for store, path, queries in stores:
        check = _count_rows(path, queries)
        check.store = store
        _projection_verdict(check, state)
        checks.append(check)

    if entities_db is not None:
        entities = _count_rows(
            Path(entities_db), {"entities": ("entities", "memory_id = ?", (memory_id,))}
        )
        entities.store = "entities"
        _projection_verdict(entities, state)
        checks.append(entities)

    if catalog_db is not None:
        checks.append(_catalog_check(Path(catalog_db), memory_id, gone))
    for store, manifest in (
        ("bm25s", bm25s_manifest),
        ("qdrant", qdrant_manifest),
        ("qmd", qmd_manifest),
    ):
        if manifest is not None:
            checks.append(_json_check(Path(manifest), memory_id, store, gone))

    vault = StoreCheck(store="vault", present=True)
    history = repository.history_dir / memory_id
    vault.rows = {"history": 1 if history.exists() else 0}
    vault.residue = gone and history.exists()
    checks.append(vault)
    return checks


def _cascade_checks(
    repository: Repository,
    memory_id: str,
    state: str,
    *,
    related_db: Path | str | None,
    entities_db: Path | str | None,
    home: Path | None,
    catalog_db: Path | str | None,
    bm25s_manifest: Path | str | None,
    qdrant_manifest: Path | str | None,
    qmd_manifest: Path | str | None,
    worker_state: Path | str | None,
    handoff_dir: Path | str | None,
    okf_exports: tuple[Path | str, ...] | list[Path | str],
) -> list[StoreCheck]:
    """The checks with the cascade switch on: every read through ``derived_read``."""

    gone = state in ("deleted", "absent")
    root = repository.root
    checks: list[StoreCheck] = []

    index = _strict(
        "index",
        None,
        lambda: _strict_rows(repository.index_path, _INDEX_QUERIES(memory_id), store="index"),
    )
    if index.error is None:
        _index_verdict(index, repository, memory_id, state)
    checks.append(index)

    checks.extend(
        _strict_located(
            "related",
            related_db,
            root / DEFAULT_RELATED_NAME,
            derived.registered_scan(root, "related", home=home),
            lambda path, follow=False: _strict_related(path, memory_id, state, follow=follow),
        )
    )

    mentions = {"mentions": ("mentions", "memory_id = ?", (memory_id,))}
    used = {"used": ("used", "memory_id = ?", (memory_id,))}
    for kind, queries, locate in (
        ("corroboration", mentions, corroboration_path),
        ("usage", used, usage_path),
    ):
        try:
            current = derived_read.attempt(partial(locate, root, home=home), location=True)
            plain = derived_read.attempt(
                partial(derived.projection_paths, root, kind, home), location=True
            )
        except derived_read.Unverified as exc:
            checks.append(_failed(kind, None, exc))
            continue
        # With the switch on, a projection left under the legacy (as-spelled)
        # vault key is checked too when that key differs.
        paths = [current, *(current.with_name(path.name) for path in plain[1:])]
        for path in paths:
            check = _strict(
                kind,
                None,
                partial(_strict_rows, path, queries, store=kind),
            )
            if check.error is None:
                _projection_verdict(check, state)
            checks.append(check)
        if kind == "corroboration":
            legacy = corroboration_legacy_path(root)
            try:
                there = derived_read.lstat(legacy) is not None
            except derived_read.Unverified as exc:
                checks.append(_failed("corroboration_legacy", None, exc))
                there = False
            if there:
                check = _strict(
                    "corroboration_legacy",
                    None,
                    partial(_strict_rows, legacy, mentions, store="corroboration_legacy"),
                )
                if check.error is None:
                    _projection_verdict(check, state)
                checks.append(check)

    if entities_db is not None:
        entities_path = Path(entities_db)
        entities = _strict(
            "entities",
            None,
            lambda: _strict_rows(
                entities_path,
                {"entities": ("entities", "memory_id = ?", (memory_id,))},
                store="entities",
                follow=True,
            ),
            flag=True,
        )
        if entities.error is None:
            _projection_verdict(entities, state)
        checks.append(entities)

    checks.extend(
        _strict_located(
            "catalog",
            catalog_db,
            root / derived.CATALOG_DEFAULT,
            derived.registered_scan(root, "catalog", home=home),
            lambda path, follow=False: _strict_catalog(path, memory_id, gone, follow=follow),
        )
    )
    if bm25s_manifest is not None:
        checks.append(_strict_json(Path(bm25s_manifest), memory_id, "bm25s", gone))
    survey = derived.bm25s_survey(root, home=home)
    if survey.unreadable:
        # An index directory exists but cannot be listed: fail closed.
        reason = survey.reason or derived_read.REASON_OS_ERROR
        derived_read.note("bm25s", reason)
        checks.append(
            StoreCheck(
                store="bm25s", present=True, error="unreadable", origin="default", reason=reason
            )
        )
    elif bm25s_manifest is None and not survey.builds and not survey.temporary:
        checks.append(StoreCheck(store="bm25s", present=False, origin="default"))
    for build in survey.builds:
        checks.append(_strict_bm25s_build(build, memory_id, gone, temporary=False))
    for temporary in survey.temporary:
        checks.append(_strict_bm25s_build(temporary, memory_id, gone, temporary=True))
    for store, manifest in (("qdrant", qdrant_manifest), ("qmd", qmd_manifest)):
        if manifest is not None:
            checks.append(_strict_json(Path(manifest), memory_id, store, gone))

    if gone:
        try:
            others = derived.other_key_stores(root, memory_id, home=home)
        except Exception:  # noqa: BLE001 - the cache root cannot be used: the
            # corroboration and usage checks above already report it unverified.
            others = []
        for other in others:
            checks.append(
                StoreCheck(
                    store=other.kind,
                    present=True,
                    rows={"memory_id": 1},
                    residue=True,
                    origin=derived.OTHER_KEY_ORIGIN,
                    detail=f"vault key {other.key}",
                    remedy=OTHER_KEY_REMEDY,
                )
            )

    checks.append(_strict_candidates(root, memory_id, gone))
    if worker_state is not None:
        checks.append(_strict_summaries(Path(worker_state), memory_id))
    if handoff_dir is not None:
        checks.append(
            _strict_token_files("handoff", Path(handoff_dir), memory_id, gone, (".md", ".json"))
        )
    for directory in okf_exports:
        checks.append(
            _strict_token_files(
                "okf_export", Path(directory), memory_id, gone, (".md", ".json", ".yaml", ".yml")
            )
        )

    vault = StoreCheck(store="vault", present=True)
    try:
        history = derived_read.lstat(repository.history_dir / memory_id) is not None
    except derived_read.Unverified as exc:
        checks.append(_failed("vault", None, exc, label="unreadable"))
        return checks
    vault.rows = {"history": 1 if history else 0}
    vault.residue = gone and history
    checks.append(vault)
    return checks


def _INDEX_QUERIES(memory_id: str) -> dict[str, tuple[str, str, tuple[Any, ...]]]:  # noqa: N802
    return {
        "memory_rows": ("memory_rows", "id = ?", (memory_id,)),
        "memory_temporal": ("memory_temporal", "id = ?", (memory_id,)),
        "memory_access": ("memory_access", "id = ?", (memory_id,)),
        "memory_fts": ("memory_fts", "id = ?", (memory_id,)),
    }


def _index_verdict(index: StoreCheck, repository: Repository, memory_id: str, state: str) -> None:
    if not (index.present and index.error is None):
        return
    if state in ("deleted", "absent"):
        index.residue = any(index.rows.values())
    elif state == "closed" and any(index.rows.values()):
        current = _index_current(repository.index_path, memory_id)
        if current is None:
            # Rows name the id but whether they list it as current cannot
            # be told: fail closed.
            index.residue = True
            index.detail = "index state of the memory is unknown"
        elif current:
            index.residue = True
            index.detail = "index lists the memory as current"


def _projection_verdict(check: StoreCheck, state: str) -> None:
    if check.error is None:
        if state in ("deleted", "absent"):
            check.residue = any(check.rows.values())
        elif state == "closed":
            check.retained = any(check.rows.values())


def projection_residue(
    root: Path | str,
    memory_id: str,
    *,
    related_db: Path | str | None = None,
    entities_db: Path | str | None = None,
    home: Path | None = None,
    catalog_db: Path | str | None = None,
    bm25s_manifest: Path | str | None = None,
    qdrant_manifest: Path | str | None = None,
    qmd_manifest: Path | str | None = None,
    worker_state: Path | str | None = None,
    handoff_dir: Path | str | None = None,
    okf_exports: tuple[Path | str, ...] | list[Path | str] = (),
) -> dict[str, Any]:
    """The residue report for ``memory_id`` (read-only; see the module docstring).

    ``related_db`` defaults to ``<root>/.memfw-related.sqlite``; ``home`` is
    where the usage projection lives (default the user's home directory).
    With the cascade switch on (``delete.cascade_derived``, default), the
    default and registered related/catalog files, the vault's bm25s builds and
    the staged candidates are checked as well, and ``worker_state``,
    ``handoff_dir`` and ``okf_exports`` are honoured.
    """

    if not isinstance(memory_id, str) or not _ID_RE.fullmatch(memory_id):
        raise ValueError("memory id is invalid")
    repository = Repository(root)
    if not repository.config_path.is_file():
        raise ValueError("vault root does not exist")
    enabled = derived.cascade_enabled_for_root(repository.root)
    if not enabled and (worker_state is not None or handoff_dir is not None or okf_exports):
        raise ValueError(
            "--worker-state, --handoff-dir and --okf-export need delete.cascade_derived on"
        )
    state = memory_state(repository, memory_id)
    if enabled:
        checks = _cascade_checks(
            repository,
            memory_id,
            state,
            related_db=related_db,
            entities_db=entities_db,
            home=home,
            catalog_db=catalog_db,
            bm25s_manifest=bm25s_manifest,
            qdrant_manifest=qdrant_manifest,
            qmd_manifest=qmd_manifest,
            worker_state=worker_state,
            handoff_dir=handoff_dir,
            okf_exports=okf_exports,
        )
    else:
        checks = _baseline_checks(
            repository,
            memory_id,
            state,
            related_db=related_db,
            entities_db=entities_db,
            home=home,
            catalog_db=catalog_db,
            bm25s_manifest=bm25s_manifest,
            qdrant_manifest=qdrant_manifest,
            qmd_manifest=qmd_manifest,
        )

    for check in checks:
        if check.error is not None:
            # Fail closed: a store that cannot be read is not known to be clean.
            check.residue = True
    residue = [check.store for check in checks if check.residue]
    if enabled:
        residue = list(dict.fromkeys(residue))
    return {
        "memory_id": memory_id,
        "state": state,
        "clean": None if state == "live" else not residue,
        "residue": residue,
        "checks": [check.as_dict() for check in checks],
    }


def _inside(path: Path, vault: Path) -> bool:
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        return False
    return resolved == vault or vault in resolved.parents


def list_forget_requests(root: Path | str) -> list[dict[str, Any]]:
    """Deletion requests staged by ``POST /forget``, oldest first. Never applies one.

    A file that is a symlink, resolves outside the vault, or has no readable
    ``forget-request`` header is skipped. ``target_privacy`` is the memory's
    privacy level recorded with the request (``None`` for a request staged
    before it was recorded). ``target_present`` says whether the
    named memory file still exists; ``target_changed`` whether its bytes
    differ from the hash recorded with the request.
    """

    vault = Path(root).expanduser().resolve()
    directory = vault.joinpath(*FORGET_DIRECTORY)
    current = vault
    for part in FORGET_DIRECTORY:
        current = current / part
        if current.is_symlink():
            return []
    if not directory.is_dir() or not _inside(directory, vault):
        return []
    rows: list[dict[str, Any]] = []
    for path in sorted(directory.glob("forget-*.md")):
        if path.is_symlink() or not path.is_file() or not _inside(path, vault):
            continue
        try:
            text = path.read_bytes().decode("utf-8")
            _, header, _body = text.split("---\n", 2)
            metadata = yaml.safe_load(header)
        except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
            continue
        if not isinstance(metadata, dict) or metadata.get("type") != "forget-request":
            continue
        memory_id = str(metadata.get("memory_id") or "")
        target = vault / "memories" / f"{memory_id}.md"
        present = bool(_ID_RE.fullmatch(memory_id)) and target.is_file()
        changed: bool | None = None
        if present:
            digest = "sha256:" + hashlib.sha256(target.read_bytes()).hexdigest()
            changed = digest != str(metadata.get("target_content_hash") or "")
        rows.append(
            {
                "request_id": str(metadata.get("request_id") or ""),
                "memory_id": memory_id,
                "tenant": str(metadata.get("tenant") or ""),
                "source": str(metadata.get("source") or ""),
                "reason": str(metadata.get("reason") or ""),
                "status": str(metadata.get("status") or ""),
                "recorded_at": str(metadata.get("recorded_at") or ""),
                # ``None`` for a request staged before the field existed.
                "target_privacy": (
                    str(metadata["target_privacy"]) if metadata.get("target_privacy") else None
                ),
                "path": "/".join((*FORGET_DIRECTORY, path.name)),
                "target_present": present,
                "target_changed": changed,
            }
        )
    rows.sort(key=lambda row: (row["recorded_at"], row["request_id"]))
    return rows


__all__ = [
    "DEFAULT_RELATED_NAME",
    "FORGET_DIRECTORY",
    "REMEDIES",
    "list_forget_requests",
    "memory_state",
    "projection_residue",
]
