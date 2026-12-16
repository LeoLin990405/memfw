"""Delete cascade into derived stores (fix-delete-derived-cascade, gap G3).

A hard delete erases the memory from the vault (``Repository.delete``) and
drops the FTS index file. This module carries the same delete into the other
local derived stores, *after* the DELETE event is committed, so a failure here
never undoes or blocks the delete itself:

* the related projection (``related_items``, ``related_edges`` and the
  ``related_vectors`` sqlite-vec rows): the memory's rows are deleted and the
  file is ``VACUUM``-ed so the text does not stay in free pages. Vectors are
  keyed by rowid only, and a lexical-only rebuild renumbers the items without
  touching the vectors, so the memory's vector is found through the owner
  rows written with the vectors (:func:`record_vector_owners`). When that is
  not provable (sqlite-vec cannot be loaded, no owner table, or owner rows
  that no longer match the stored vectors), the whole file is removed
  instead (it is derived; ``memfw memory-related-build`` rebuilds it);
* the catalog (``objects``, ``links``, ``legacy_ids`` for ``mem:<id>`` and the
  ``meta`` row ``input:mem:<id>`` that records the memory's source input), then
  ``VACUUM``. No catalog tombstone is written here: the next
  ``memfw catalog build`` replays the DELETE event into ``tombstones``;
* the bm25s adapter's builds under ``~/.local/share/memfw/adapters/bm25s/
  <vault key>/``: every ``idx-*`` build whose ``docs.json`` lists the id (or
  cannot be read) is removed; the next search rebuilds. A directory that
  exists but cannot be listed fails the step (it cannot be told clean), and
  so does a ``.tmp-*`` directory a killed build left that lists the id or
  cannot be read (it is never removed: a build may still be writing it);
* the corroboration and usage projections (ids, counts and times only);
* pending staged candidates under ``_candidates/`` that reference the id:
  Markdown candidates (frontmatter) and JSON candidate records (a JSON object
  with a ``status``, as ``memfw.ports.staging`` writes) are marked
  ``status: target-deleted`` with ``target_deleted: [<id>]``; the body,
  ``content_hash`` and ``content_sha256`` are left untouched. A candidate
  that cannot be marked (hash mismatch, a JSON pack without ``status``, an
  unknown format, or a file that cannot be scanned within bounds) fails the
  step and stays pending, so ``memfw forget residue`` still reports it.

Candidate files are untrusted input (agents and sync tools write them):
parsed values are walked iteratively with a node budget that counts shared
(YAML alias) nodes as expanded, so cycles and alias bombs read as
unreadable instead of hanging a delete that is already committed.

Which related and catalog files exist is not knowable from the vault alone:
``memfw memory-related-build`` writes where ``--related-db`` says (relative to
the working directory) and ``memfw catalog build --db`` anywhere. So those two
commands record the file they wrote in a small registry outside the vault,
``<cache root>/derived/<vault key>.json`` (:func:`register_derived_store`).
The cascade and ``memfw forget residue`` handle the default locations plus
every registered path that is still a regular file with the expected tables.
Every file-system read goes through :mod:`memfw.storage.derived_read`, which
maps each failure to a fixed reason (``permission_denied``, ``os_error``,
``parse_error``): a location that cannot be inspected (an error other than
``ENOENT``), one that is a symlink or not a regular file (never followed,
never cleaned; :func:`location_states`), and a registry that cannot be read
or parsed fail the step (``forget residue`` reports ``unverified``). A
registry that cannot be read is never overwritten: the next registration
keeps it as ``<registry>.corrupt-<time>``, which still counts. With the
switch on the vault key is the vault's canonical spelling
(``local_data.vault_key``); stores under the key of the spelling used now
are cleaned too (:func:`vault_keys`), and stores under any other key that
list the id are cleaned when they record this vault's path, else fail the
step (:func:`other_key_stores`).

The vault switch ``delete: {cascade_derived: false}`` turns all of this off
(only the boolean ``false`` does; a missing, malformed or unreadable setting
leaves it on). Nothing here writes inside the vault except the candidate
marks, which follow the candidate-expiry precedent
(``memfw.capture.lifecycle``): frontmatter only, atomic replace.

No function here logs or returns memory text or host paths; reports carry
store names and counts only. Failed steps are reported in the returned
:class:`CascadeReport` and to the innermost :func:`collect_failures` block of
the calling context (the CLI prints one stderr line); nothing is kept
process-wide.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import stat
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Final, NamedTuple
from urllib.parse import quote

import yaml

from ..core import local_data
from ..core.vault_yaml import read_vault_yaml
from . import derived_read
from .candidate_files import parse_candidate_bytes, validate_candidate_hash

_LOG = logging.getLogger(__name__)

#: ``vault.yaml`` switch: ``delete: {cascade_derived: false}`` turns the cascade off.
SWITCH_SECTION: Final = "delete"
SWITCH_KEY: Final = "cascade_derived"
#: Registry of derived-store files written outside their default location.
REGISTRY_KIND: Final = "derived"
REGISTRY_FORMAT: Final = "memfw-derived-stores/1"
REGISTRY_KINDS: Final = ("related", "catalog")
#: Table in a related projection recording which item each vector was embedded for.
VECTOR_OWNERS: Final = "memfw_vector_owners"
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

#: Most nodes one candidate's parsed value may expand to (mappings, lists and
#: scalars; a node shared through YAML aliases counts once per use). Cycles
#: and alias bombs exceed it and the file reads as unreadable.
CANDIDATE_NODE_LIMIT: Final = 100_000
#: Largest candidate file scanned; a bigger one reads as unreadable (staged
#: candidates are written at most 64 KiB; this leaves room for other writers).
CANDIDATE_MAX_BYTES: Final = 4 * 1024 * 1024

#: Test hook: called with the step name before each step (lets a test fail one).
_STEP_HOOK: Callable[[str], None] | None = None
#: The failure set of the innermost :func:`collect_failures` block of this
#: context (None outside one: failures then live only in the report).
_COLLECTOR: ContextVar[set[str] | None] = ContextVar("memfw_cascade_failures", default=None)


@contextmanager
def collect_failures() -> Iterator[set[str]]:
    """Collect the names of cascade steps that fail inside this block.

    Scoped to the calling context (thread or task), so a long-running MCP or
    HTTP process never carries one request's failures into another.
    """

    failed: set[str] = set()
    token = _COLLECTOR.set(failed)
    try:
        yield failed
    finally:
        _COLLECTOR.reset(token)


def failure_warning(failed: set[str]) -> str | None:
    """The one stderr line for failed cascade steps (store names only), or None."""

    if not failed:
        return None
    return (
        "warning: some derived stores may still carry the deleted memory "
        f"({', '.join(sorted(failed))}); run `memfw forget residue <id>`"
    )


def note_failure(name: str) -> None:
    """Record that the cascade step (or the whole cascade) ``name`` failed."""

    current = _COLLECTOR.get()
    if current is not None:
        current.add(name)


class CandidateUnreadable(ValueError):
    """A candidate that cannot be scanned within bounds (cycle, alias bomb, too deep).

    A ``ValueError``, so the read helper reports it as ``parse_error``.
    """


class _CandidateLoader(yaml.SafeLoader):
    """``yaml.SafeLoader`` that refuses merge keys (``<<``).

    Merges are the one YAML construct the safe constructor *copies*, so a
    chain of ``<<: [*a, *a]`` grows exponentially while it is built, before
    any node budget can look at it. Candidate writers never use them.
    """

    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        for key_node, _value in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise CandidateUnreadable("merge keys are not read in candidates")
        super().flatten_mapping(node)


class StepIncomplete(Exception):
    """A step that did part of its work: ``count`` items done, the rest failed."""

    def __init__(self, count: int) -> None:
        super().__init__("step incomplete")
        self.count = count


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

    return local_data.canonical_keys(root)


# --- id matching --------------------------------------------------------------


def token_pattern(memory_id: str) -> re.Pattern[str]:
    """The id as a whole token: not preceded or followed by ``[A-Za-z0-9_-]``."""

    return re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(memory_id)}(?![A-Za-z0-9_-])")


def _children(item: object) -> list[object] | None:
    if isinstance(item, Mapping):
        return list(item.values())
    if isinstance(item, (list, tuple)):
        return list(item)
    return None


def check_bounded(value: object, limit: int = CANDIDATE_NODE_LIMIT) -> int:
    """The expanded node count of ``value``; :class:`CandidateUnreadable` past ``limit``.

    Iterative, memoised by object identity (linear in the distinct nodes even
    for an alias bomb); a container that contains itself is a cycle and is
    refused outright.
    """

    sizes: dict[int, int] = {}
    on_path: set[int] = set()
    stack: list[tuple[object, bool]] = [(value, False)]
    while stack:
        item, done = stack.pop()
        children = _children(item)
        if children is None:
            continue
        key = id(item)
        if done:
            on_path.discard(key)
            total = 1
            for child in children:
                total += sizes.get(id(child), 1) if _children(child) is not None else 1
                if total > limit:
                    raise CandidateUnreadable("candidate is too large to scan")
            sizes[key] = total
            continue
        if key in sizes:
            continue
        if key in on_path:
            raise CandidateUnreadable("candidate contains a cycle")
        on_path.add(key)
        stack.append((item, True))
        stack.extend((child, False) for child in children if _children(child) is not None)
    total = sizes.get(id(value), 1)
    if total > limit:
        raise CandidateUnreadable("candidate is too large to scan")
    return total


def _strings(value: object) -> Iterator[str]:
    """Every string in ``value`` (nested; mapping keys too), each container visited once."""

    seen: set[int] = set()
    stack: list[object] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
            continue
        children = _children(item)
        if children is None or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, Mapping):
            stack.extend(key for key in item if isinstance(key, str))
        stack.extend(children)


def references(value: object, memory_id: str) -> bool:
    """True when ``value`` (nested; values and keys) holds ``<id>`` or ``mem:<id>`` exactly."""

    targets = {memory_id, f"mem:{memory_id}"}
    return any(item in targets for item in _strings(value))


def mentions_ref(value: object, memory_id: str) -> bool:
    """True when a string in ``value`` (nested) contains ``mem:<id>`` as a whole token."""

    pattern = ref_pattern(memory_id)
    return any(pattern.search(item) for item in _strings(value))


def ref_pattern(memory_id: str) -> re.Pattern[str]:
    """``mem:<id>`` as a whole token (the Markdown candidate body rule)."""

    return re.compile(rf"(?<![A-Za-z0-9_-])mem:{re.escape(memory_id)}(?![A-Za-z0-9_-])")


# --- registry -----------------------------------------------------------------


canonical_path = local_data.canonical_path


def vault_keys(root: Path | str) -> list[str]:
    """The vault keys a derived store of this vault may sit under, current first.

    :func:`memfw.core.local_data.vault_key` (canonical spelling; what the
    bm25s adapter, the registry and the projections write under now) and
    :func:`~memfw.core.local_data.legacy_vault_key` (the spelling as given;
    what earlier releases wrote under). They differ only when the vault was
    named in another letter case than its stored spelling.
    """

    return list(dict.fromkeys((local_data.vault_key(root), local_data.legacy_vault_key(root))))


#: :func:`probe` results. The two error results are also the ``reason`` codes
#: ``forget residue`` reports with ``error: "unverified"``.
PROBE_FILE: Final = "file"
PROBE_MISSING: Final = "missing"
PROBE_OTHER: Final = "other"
REASON_PERMISSION_DENIED: Final = derived_read.REASON_PERMISSION_DENIED
REASON_OS_ERROR: Final = derived_read.REASON_OS_ERROR
REASON_PARSE_ERROR: Final = derived_read.REASON_PARSE_ERROR
#: Every ``reason`` code (fixed).
REASONS: Final = derived_read.REASONS
_INACCESSIBLE: Final = frozenset(REASONS)


def os_reason(error: BaseException) -> str:
    """The fixed reason code for ``error`` (:func:`memfw.storage.derived_read.reason_for`)."""

    return derived_read.reason_for(error)


def probe(path: Path | str) -> str:
    """What is at ``path`` (not following a final symlink), without raising.

    ``file``, ``other`` (a symlink, a directory, ...), ``missing`` (only
    ``ENOENT``/``ENOTDIR``: nothing there), or, for any other error (a
    directory on the way that cannot be searched, ``EIO``, a stale mount, a
    NUL byte in the path), its reason code (:func:`inaccessible`): the
    location exists or may exist but cannot be inspected, so it cannot be
    told clean. The same on every Python version (``Path.exists`` swallows
    ``EACCES`` on 3.14 and raises it on 3.11).
    """

    try:
        info = derived_read.lstat(path)
    except derived_read.Unverified as exc:
        return exc.reason
    if info is None:
        return PROBE_MISSING
    return PROBE_FILE if stat.S_ISREG(info.st_mode) else PROBE_OTHER


def inaccessible(state: str) -> bool:
    """True for a :func:`probe` result that is an error (``permission_denied``, ``os_error``)."""

    return state in _INACCESSIBLE


def registry_path(root: Path | str, *, home: Path | None = None) -> Path:
    """``<cache root>/derived/<canonical vault key>.json`` (outside the vault), checked for writing.

    The cache-root checks open the directories; readers use
    :func:`_registry_read_paths`, which only compute paths, so a delete in a
    vault that never registered anything touches nothing under the home
    directory beyond ``stat``.
    """

    base = local_data.cache_root(home=home, vault_root=Path(root))
    return base / REGISTRY_KIND / f"{vault_keys(root)[0]}.json"


def _registry_read_paths(root: Path | str, *, home: Path | None = None) -> list[Path]:
    base = local_data.cache_root(home=home)
    return [base / REGISTRY_KIND / f"{key}.json" for key in vault_keys(root)]


class RegistryUnreadable(Exception):
    """A registry file is there but cannot be read (``reason`` ``permission_denied``,
    ``os_error``) or is not a registry (``parse_error``)."""

    def __init__(self, reason: str) -> None:
        super().__init__("derived-store registry cannot be used")
        self.reason = reason


#: Suffix of a registry that could not be read, kept aside by
#: :func:`register_derived_store` instead of being overwritten.
REGISTRY_CORRUPT_INFIX: Final = ".corrupt-"


def _registry_entry_ok(value: object) -> bool:
    """A registry entry as the writer writes it: a non-empty, absolute, normalised path."""

    return (
        isinstance(value, str)
        and bool(value)
        and "\0" not in value
        and os.path.isabs(value)
        and os.path.normpath(value) == value
    )


def _read_registry(path: Path, *, strict: bool = False) -> dict[str, list[str]]:
    """The registry at ``path``; {} when there is none.

    With ``strict`` a file that is there but cannot be read or is not a
    regular file (``os_error``; ``permission_denied``), or that is not what
    the writer writes (``parse_error``: not UTF-8 JSON, another format, a
    ``stores.<kind>`` that is not a list, an entry that is not a non-empty
    absolute path), raises :class:`RegistryUnreadable`: callers must not take
    it as empty. A missing ``stores.<kind>`` key means nothing is registered
    for that kind.
    """

    try:
        try:
            payload = derived_read.read_json(path)
        except derived_read.Unverified as exc:
            raise RegistryUnreadable(exc.reason) from None
        if payload is None:
            return {}
        if not isinstance(payload, dict) or payload.get("format") != REGISTRY_FORMAT:
            raise RegistryUnreadable(REASON_PARSE_ERROR)
        stores = payload.get("stores")
        if not isinstance(stores, dict):
            raise RegistryUnreadable(REASON_PARSE_ERROR)
        out: dict[str, list[str]] = {}
        for kind in REGISTRY_KINDS:
            if kind not in stores:
                continue
            values = stores[kind]
            if not isinstance(values, list) or not all(map(_registry_entry_ok, values)):
                raise RegistryUnreadable(REASON_PARSE_ERROR)
            out[kind] = list(values)
    except RegistryUnreadable:
        if strict:
            raise
        return {}
    return out


def _corrupt_registries(registry: Path) -> list[Path]:
    """Registries kept aside as ``<registry>.corrupt-<time>`` (sorted); raises Unverified."""

    prefix = registry.name + REGISTRY_CORRUPT_INFIX
    listing = derived_read.entries(registry.parent) or []
    return [registry.parent / entry.name for entry in listing if entry.name.startswith(prefix)]


class RegistryScan(NamedTuple):
    """What :func:`registry_scan` found for one kind."""

    #: Absolute paths registered for the kind (deduplicated, in order).
    paths: list[Path]
    #: Reason code when a registry file (or entry) could not be used; the
    #: list may then be incomplete. None when every registry was read.
    reason: str | None
    #: File names (no directory) of the registries kept aside as
    #: ``<registry>.corrupt-*`` that could not be read, when they are the only
    #: thing that could not be used (``reason`` is then the code of the
    #: first); else None.
    backup: str | None


def registry_scan(root: Path | str, kind: str, *, home: Path | None = None) -> RegistryScan:
    """:func:`registered_scan`, also naming an unreadable kept-aside registry."""

    try:
        registries = derived_read.attempt(
            lambda: _registry_read_paths(root, home=home), location=True
        )
    except derived_read.Unverified as exc:
        return RegistryScan([], exc.reason, None)
    out: list[Path] = []
    reason: str | None = None
    backups: list[str] = []
    other_failure = False
    for registry in registries:
        sources = [registry]
        try:
            # A registry kept aside because it could not be read still counts:
            # its stores were never cleaned, so until it reads (repaired) or is
            # removed, it keeps the step unverified.
            sources += _corrupt_registries(registry)
        except derived_read.Unverified as exc:
            reason = reason or exc.reason
            other_failure = True
        values: list[str] = []
        for source in sources:
            try:
                values += _read_registry(source, strict=True).get(kind, [])
            except RegistryUnreadable as exc:
                if source is registry:
                    other_failure = True
                else:
                    backups.append(source.name)
                reason = reason or exc.reason
        for value in values:
            try:
                # Only a plain absolute path with no symlink anywhere along it;
                # anything else is not what the registry writer wrote.
                candidate = derived_read.plain_absolute(value)
            except derived_read.Unverified as exc:
                reason = reason or exc.reason
                other_failure = True
                continue
            if candidate not in out:
                out.append(candidate)
    backup = ", ".join(backups) if backups and not other_failure else None
    return RegistryScan(out, reason, backup)


def registered_scan(
    root: Path | str, kind: str, *, home: Path | None = None
) -> tuple[list[Path], str | None]:
    """``(paths, reason)``: absolute paths registered for ``kind``, and the
    ``reason`` code when a registry file exists but could not be used (then
    the list may be incomplete); ``None`` when every registry was read."""

    scan = registry_scan(root, kind, home=home)
    return scan.paths, scan.reason


def registered_stores(root: Path | str, kind: str, *, home: Path | None = None) -> list[Path]:
    """Absolute paths registered for ``kind`` (``related`` or ``catalog``); [] when none."""

    return registered_scan(root, kind, home=home)[0]


def register_derived_store(
    root: Path | str, kind: str, store: Path | str, *, home: Path | None = None
) -> bool:
    """Record ``store`` (made absolute) for ``kind``; True when the registry was written.

    See :func:`register_derived_store_notice` (this drops the notice).
    """

    return register_derived_store_notice(root, kind, store, home=home)[0]


def register_derived_store_notice(
    root: Path | str, kind: str, store: Path | str, *, home: Path | None = None
) -> tuple[bool, str | None]:
    """Record ``store`` for ``kind``: ``(written, notice)``.

    Read-modify-write under an exclusive ``flock`` on ``<registry>.lock``;
    the file is replaced atomically (0600, directory 0700). A registry that is
    there but cannot be read (:func:`_read_registry` strict) is never
    overwritten: it is renamed to ``<registry>.corrupt-<UTC time>`` first
    (still read by the cascade and ``forget residue``, which stay unverified
    until it is repaired or removed) and ``notice`` is the one stderr line to
    print (no path). When it cannot be renamed, nothing is written. Never
    raises: a registry that cannot be written only means the cascade falls
    back to the default locations (and ``forget residue`` still checks
    explicit paths).
    """

    if kind not in REGISTRY_KINDS:
        raise ValueError("unknown derived-store kind")
    notice: str | None = None
    try:
        import fcntl

        target = registry_path(root, home=home)
        local_data.ensure_private_dir(target.parent, vault_root=Path(root))
        absolute = canonical_path(store)
        lock_path = target.with_name(target.name + ".lock")
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | _O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            try:
                current = _read_registry(target, strict=True)
            except RegistryUnreadable as exc:
                try:
                    kept = _keep_aside(target, _utc_stamp())
                except OSError:
                    return False, _registry_notice(exc.reason, None)
                notice = _registry_notice(exc.reason, kept.name)
                current = {}
            values = current.setdefault(kind, [])
            if absolute in values:
                return True, notice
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
        return False, notice
    return True, notice


#: Suffixes tried after ``<registry>.corrupt-<time>`` when that name is taken.
_KEEP_ASIDE_TRIES: Final = 1000


def _keep_aside(target: Path, stamp: str) -> Path:
    """Move ``target`` to a new ``<target>.corrupt-<stamp>[-<n>]``; the path it got.

    Never replaces an earlier backup (audit g3-r4 M-6: ``os.rename`` onto a
    name taken by a backup of the same timestamp replaced it silently). The
    new name is claimed with ``os.link``, which fails on a name that exists,
    then ``target`` is unlinked. Where hard links are not supported, the name
    is checked free (``lstat``) and ``target`` renamed. Raises ``OSError``
    when ``target`` could not be moved (it is then left as it is).
    """

    base = f"{target.name}{REGISTRY_CORRUPT_INFIX}{stamp}"
    for attempt in range(_KEEP_ASIDE_TRIES):
        kept = target.with_name(base if attempt == 0 else f"{base}-{attempt}")
        try:
            try:
                os.link(target, kept, follow_symlinks=False)
            except NotImplementedError:
                raise OSError(errno.ENOTSUP, "hard links not supported") from None
        except FileExistsError:
            continue
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV):
                raise
            if os.path.lexists(kept):
                continue
            os.rename(target, kept)
            return kept
        try:
            os.unlink(target)
        except OSError:
            # Two names for the bad registry: drop the new one, keep the original.
            with contextlib.suppress(OSError):
                os.unlink(kept)
            raise
        return kept
    raise FileExistsError(errno.EEXIST, "no free name to keep the registry aside")


def _utc_stamp() -> str:
    import datetime as _dt

    now = _dt.datetime.now(_dt.UTC)
    return now.strftime("%Y%m%dT%H%M%S") + f"{now.microsecond:06d}Z"


def _registry_notice(reason: str, kept: str | None) -> str:
    """One stderr line about a registry that could not be read (names and codes only)."""

    if kept is None:
        return (
            f"warning: the derived-store registry could not be read ({reason}) and was left "
            "as it is; this store was not registered; run `memfw forget residue <id>` after deletes"
        )
    return (
        f"warning: the derived-store registry could not be read ({reason}); it was kept as "
        f"derived/{kept} and a new one was started; check the stores it lists, then remove it"
    )


# --- locations ----------------------------------------------------------------


def _identity(path: Path) -> object:
    """Same-file key: ``(st_dev, st_ino)`` when it can be read, else the canonical path."""

    identity = derived_read.file_identity(path)
    if identity is not None:
        return identity
    try:
        return canonical_path(path)
    except (OSError, ValueError, RuntimeError):
        return str(path.absolute())


def _unique(paths: list[Path]) -> list[Path]:
    """``paths`` without repeats of the same file (by device and inode: a path
    spelled in another letter case on a case-insensitive volume is the same file)."""

    seen: set[object] = set()
    out: list[Path] = []
    for path in paths:
        key = _identity(path)
        if key not in seen:
            seen.add(key)
            out.append(path)
    return out


def related_paths(root: Path | str, *, home: Path | None = None) -> list[Path]:
    """Default ``<vault>/.memfw-related.sqlite`` plus registered related files (may repeat)."""

    return [Path(root) / RELATED_DEFAULT, *registered_stores(root, "related", home=home)]


def catalog_paths(root: Path | str, *, home: Path | None = None) -> list[Path]:
    """Default ``<vault>/catalog.sqlite3`` plus registered catalog files (may repeat)."""

    return [Path(root) / CATALOG_DEFAULT, *registered_stores(root, "catalog", home=home)]


def _cascade_targets(paths: list[Path]) -> tuple[list[Path], bool]:
    """``(files, unverified)``: the regular files among ``paths``, one per real
    file, and whether any location could not be handled (:func:`location_states`).
    """

    states = location_states(paths)
    files = _unique([path for path, state in states if state == PROBE_FILE])
    return files, any(inaccessible(state) for _path, state in states)


def location_states(paths: list[Path]) -> list[tuple[Path, str]]:
    """``(path, state)`` for each default or registered location (:func:`probe`).

    A location that is not a regular file (a symlink, a directory, a FIFO) is
    ``os_error``: it is not followed and not cleaned, so it cannot be told
    clean. The one exception is a symlink to a regular file that is itself
    one of ``paths`` (a default path linked to a registered file): that file
    is handled under its own path, and the link is left out (``missing``).
    """

    probed = [(path, probe(path)) for path in paths]
    handled = {
        derived_read.file_identity(path) for path, state in probed if state == PROBE_FILE
    }
    handled.discard(None)
    out: list[tuple[Path, str]] = []
    for path, state in probed:
        if state == PROBE_OTHER:
            linked = os.path.islink(path) and derived_read.file_identity(path) in handled
            state = PROBE_MISSING if linked else REASON_OS_ERROR
        out.append((path, state))
    return out


def bm25s_index_dir(root: Path | str, *, home: Path | None = None) -> Path:
    """The bm25s adapter's index directory for this vault (canonical vault key)."""

    return bm25s_index_dirs(root, home=home)[0]


def bm25s_index_dirs(root: Path | str, *, home: Path | None = None) -> list[Path]:
    """Every bm25s index directory this vault's builds may sit in (:func:`vault_keys`)."""

    base = (home if home is not None else Path.home()) / BM25S_DATA_DIR
    return [base / key for key in vault_keys(root)]


#: Prefix of the directory the bm25s adapter writes a build into before it
#: renames it to ``idx-*`` (left behind when a build is killed).
BM25S_TEMPORARY_PREFIX: Final = ".tmp-"


@dataclass(frozen=True)
class Bm25sSurvey:
    """What the vault's bm25s index directories hold.

    ``builds``: ``idx-*`` directories; ``temporary``: ``.tmp-*`` directories a
    killed build left behind (never removed here: a build may still be
    writing one); ``unreadable``: an index directory exists but could not be
    inspected or listed, or something other than a directory (a symlink, a
    file) is in its place; ``reason``: the code of the first such failure.
    """

    builds: list[Path]
    temporary: list[Path]
    unreadable: bool
    reason: str | None = None


def bm25s_survey(root: Path | str, *, home: Path | None = None) -> Bm25sSurvey:
    """Survey every index directory of :func:`bm25s_index_dirs` (symlinks are not followed)."""

    builds: list[Path] = []
    temporary: list[Path] = []
    reason: str | None = None
    try:
        directories = derived_read.attempt(
            lambda: bm25s_index_dirs(root, home=home), location=True
        )
    except derived_read.Unverified as exc:
        return Bm25sSurvey([], [], True, exc.reason)
    for directory in directories:
        try:
            listing = derived_read.entries(directory)
            for entry in listing or ():
                if not derived_read.is_dir_entry(entry):
                    continue
                if entry.name.startswith("idx-"):
                    builds.append(directory / entry.name)
                elif entry.name.startswith(BM25S_TEMPORARY_PREFIX):
                    temporary.append(directory / entry.name)
        except derived_read.Unverified as exc:
            reason = reason or exc.reason
    return Bm25sSurvey(sorted(builds), sorted(temporary), reason is not None, reason)


def bm25s_scan(root: Path | str, *, home: Path | None = None) -> tuple[list[Path], bool]:
    """``(builds, unreadable)`` of :func:`bm25s_survey`.

    A missing directory is ``([], False)``; one that exists but cannot be
    inspected or listed, or a symlink or file in its place (not followed), is
    ``(builds listed so far, True)``: it cannot be told clean.
    """

    survey = bm25s_survey(root, home=home)
    return survey.builds, survey.unreadable


def bm25s_builds(root: Path | str, *, home: Path | None = None) -> list[Path]:
    """Every ``idx-*`` build directory (not a symlink) of this vault's index directories."""

    return bm25s_scan(root, home=home)[0]


def _regular_file(path: Path) -> bool:
    """True for a regular file, False when missing; :class:`derived_read.Unverified` otherwise."""

    return derived_read.regular_file(path)


def _candidate_name(name: str) -> bool:
    return name.endswith((".md", ".json")) and not name.startswith(".")


def candidates_base(root: Path | str) -> Path:
    """``<vault>/_candidates`` of the resolved vault."""

    return derived_read.attempt(lambda: Path(root).expanduser().resolve()) / "_candidates"


_OCR_LEDGER_NAME: Final = "ledger.jsonl"
_TRASH_DIR_NAME: Final = "_trash"


def _skip_candidate_dir(directory: Path, listing: list[os.DirEntry[str]] | None) -> bool:
    """Skip ``_trash`` at any depth and subdirectories directly holding ``ledger.jsonl``.

    Relies solely on ``directory.name`` and ``os.scandir`` entry names so
    ``ledger.jsonl`` is never opened or stated (regardless of entry type).
    Only directories below ``_candidates/`` are asked: the scan root itself is
    always scanned (``derived_read.walk_files``), even when it holds
    ``ledger.jsonl``.
    """

    if directory.name == _TRASH_DIR_NAME:
        return True
    if listing is None:
        return False
    return any(entry.name == _OCR_LEDGER_NAME for entry in listing)


def candidate_files(root: Path | str) -> Iterator[Path]:
    """Markdown and JSON files under ``_candidates/`` that may be memory candidates.

    Skips ``forget/``, ``dream-rejections/``, the settled-outcome directories,
    ``_trash/`` at any depth, any subdirectory directly containing an entry
    named ``ledger.jsonl`` (``_candidates/`` itself is scanned even when it
    holds one), and symlinked directories and files inside the tree (never
    followed, so nothing outside the vault is read). ``_candidates`` itself
    missing yields nothing; a symlink or a file in its place, or a directory
    that cannot be listed, raises :class:`derived_read.Unverified`.
    """

    yield from derived_read.walk_files(
        candidates_base(root),
        keep=_candidate_name,
        skip_top=CANDIDATE_SKIP_DIRS,
        skip_dir=_skip_candidate_dir,
    )


# --- SQLite helpers -----------------------------------------------------------


def _connect_rw(path: Path) -> sqlite3.Connection:
    """A read-write connection that never creates ``path`` (checked by the read helper)."""

    derived_read.sqlite_check(path)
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
    """Rewrite the file so deleted rows leave nothing in free pages or the WAL.

    ``wal_checkpoint`` reports ``busy`` instead of failing when a reader holds
    the WAL; then the deleted rows may still be in the ``-wal`` file, so the
    step fails (the CLI warns; ``forget residue`` reads the WAL too). Outside
    WAL mode the pragma is a no-op that reports ``(0, -1, -1)``.
    """

    connection.execute("VACUUM")
    row = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if row is not None and int(row[0]) != 0:
        raise sqlite3.OperationalError("WAL checkpoint was blocked by a reader")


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


def record_vector_owners(connection: sqlite3.Connection) -> int:
    """Record which item each ``related_vectors`` row was embedded for; rows recorded.

    Called by ``RelatedIndex.build_semantic`` right after it wrote the vectors
    (same connection, sqlite-vec loaded), when the delete-cascade switch is on.
    ``VECTOR_OWNERS`` holds ``(rowid, source, id, digest)``; ``digest`` is the
    sha256 of the stored embedding, so a later rebuild that rewrote the vectors
    without updating this table is detected (:func:`_vector_owners_valid`).
    """

    connection.execute(f'DROP TABLE IF EXISTS "{VECTOR_OWNERS}"')
    connection.execute(
        f'CREATE TABLE "{VECTOR_OWNERS}" (rowid INTEGER PRIMARY KEY, source TEXT NOT NULL, '
        "id TEXT NOT NULL, digest TEXT NOT NULL)"
    )
    rows = connection.execute(
        "SELECT v.rowid, i.source, i.id, v.embedding FROM related_vectors AS v "
        "JOIN related_items AS i ON i.rowid = v.rowid"
    ).fetchall()
    connection.executemany(
        f'INSERT INTO "{VECTOR_OWNERS}" (rowid, source, id, digest) VALUES (?, ?, ?, ?)',
        [
            (int(rowid), str(source), str(item_id), _vector_digest(embedding))
            for rowid, source, item_id, embedding in rows
        ],
    )
    return len(rows)


def _vector_digest(embedding: object) -> str:
    raw = embedding if isinstance(embedding, bytes) else str(embedding).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _vector_owners_valid(connection: sqlite3.Connection) -> bool:
    """Whether every stored vector has an owner row whose digest matches it.

    ``related_items`` rowids say nothing about the vectors: a lexical-only
    ``memory-related-build`` renumbers the items and leaves the vectors as
    they were. The owner rows written with the vectors do; a vector with no
    owner row, or whose bytes changed since (another semantic build without
    the switch), makes the whole table unprovable.
    """

    owners = {
        int(rowid): str(digest)
        for rowid, digest in connection.execute(f'SELECT rowid, digest FROM "{VECTOR_OWNERS}"')
    }
    for rowid, embedding in connection.execute("SELECT rowid, embedding FROM related_vectors"):
        if owners.get(int(rowid)) != _vector_digest(embedding):
            return False
    return True


def purge_related(path: Path, memory_id: str) -> int:
    """Delete ``memory_id`` from one related projection; the number of rows (or files) removed.

    Vectors are removed by their owner rows (:func:`record_vector_owners`).
    When the memory may have a vector but which one cannot be proven (no
    sqlite-vec, no owner table, or owner rows that no longer match the
    vectors), the whole file is removed instead: it is derived.
    """

    if not _regular_file(path):
        return 0
    drop_file = False
    removed = 0
    with closing(_connect_rw(path)) as connection:
        tables = _tables(connection)
        if not _has_columns(connection, "related_items", {"source", "id", "title", "path"}):
            return 0
        connection.execute("PRAGMA secure_delete=ON")
        has_item = (
            connection.execute(
                "SELECT 1 FROM related_items WHERE source = 'memory' AND id = ? LIMIT 1",
                (memory_id,),
            ).fetchone()
            is not None
        )
        owners = VECTOR_OWNERS in tables
        owned: list[int] = []
        if owners:
            owned = [
                int(row[0])
                for row in connection.execute(
                    f"SELECT rowid FROM \"{VECTOR_OWNERS}\" WHERE source = 'memory' AND id = ?",
                    (memory_id,),
                )
            ]
        if "related_vectors" in tables and (has_item or owned):
            if owners and _load_vec(connection) and _vector_owners_valid(connection):
                for rowid in owned:
                    removed += connection.execute(
                        "DELETE FROM related_vectors WHERE rowid = ?", (rowid,)
                    ).rowcount
            else:
                drop_file = True
        if not drop_file:
            if owned:
                removed += connection.execute(
                    f"DELETE FROM \"{VECTOR_OWNERS}\" WHERE source = 'memory' AND id = ?",
                    (memory_id,),
                ).rowcount
            if "related_edges" in tables:
                removed += connection.execute(
                    "DELETE FROM related_edges WHERE (src_source = 'memory' AND src_id = ?) "
                    "OR (dst_source = 'memory' AND dst_id = ?)",
                    (memory_id, memory_id),
                ).rowcount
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
    """Delete ``mem:<id>`` objects, links, legacy ids and its input ``meta`` row; rows removed."""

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
        # The builder keeps each object's source input (tags, tenant, privacy,
        # evidence refs) under ``input:<ref>``.
        removed += connection.execute("DELETE FROM meta WHERE key = ?", (f"input:{ref}",)).rowcount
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


#: Typed-edge projection (K3) cache kind and schema metadata.
EDGES_KIND: Final = "edges"
EDGES_SCHEMA_VERSION: Final = "2"
_EDGES_META_REQUIRED: Final = frozenset({"key", "value"})
_EDGES_COLUMNS_REQUIRED: Final = frozenset(
    {"relation", "source", "target", "source_kind", "target_kind"}
)


class _VaultIdentityHost:
    """Minimal ``local_data.VaultHost`` for checking ``edges`` meta without upward imports."""

    def __init__(self, vault: Path) -> None:
        self.root = vault.expanduser().resolve()
        self.config_path = self.root / "vault.yaml"
        self.events_path = self.root / "events.jsonl"
        self.log_catalog_path = self.root / ".log" / "catalog.json"

    def read_config(self) -> dict[str, Any]:
        return read_vault_yaml(self.root).checked_config() or {}

    def events(self) -> list[Any]:
        raise ValueError("cannot verify typed-edge projection genesis without catalog/events")


def _delete_edges_rows(
    connection: sqlite3.Connection, memory_id: str, identity: local_data.VaultIdentity
) -> int:
    tables = _tables(connection)
    if not {"meta", "edges"} <= tables:
        raise ValueError("edge projection is missing required tables")
    if not (
        _has_columns(connection, "meta", set(_EDGES_META_REQUIRED))
        and _has_columns(connection, "edges", set(_EDGES_COLUMNS_REQUIRED))
    ):
        raise ValueError("edge projection schema is invalid")
    meta = {str(row[0]): str(row[1]) for row in connection.execute("SELECT key, value FROM meta")}
    if meta.get("schema_version") != EDGES_SCHEMA_VERSION:
        raise ValueError("edge projection has another schema version")
    reason = identity.mismatch(meta)
    if reason is not None:
        raise ValueError(reason)
    present = connection.execute(
        "SELECT 1 FROM edges WHERE (source_kind = 'memory' AND source = ?) "
        "OR (target_kind = 'memory' AND target = ?) LIMIT 1",
        (memory_id, memory_id),
    ).fetchone()
    if present is None:
        return 0
    connection.execute("PRAGMA secure_delete=ON")
    cursor = connection.execute(
        "DELETE FROM edges WHERE (source_kind = 'memory' AND source = ?) "
        "OR (target_kind = 'memory' AND target = ?)",
        (memory_id, memory_id),
    )
    removed = int(cursor.rowcount)
    if removed:
        connection.commit()
    return removed


def _purge_edges(
    vault: Path,
    memory_id: str,
    *,
    config: Mapping[str, Any] | None = None,
    home: Path | None = None,
) -> int:
    """Delete ``memory_id`` endpoint rows from the vault's typed-edge projections."""

    removed = 0
    unverified = False
    identity: local_data.VaultIdentity | None = None
    for plain in derived_read.attempt(
        lambda: projection_paths(vault, EDGES_KIND, home), location=True
    ):
        try:
            if not derived_read.regular_file(plain):
                continue
            current = derived_read.attempt(
                lambda: local_data.projection_file(vault, EDGES_KIND, home=home), location=True
            )
            if identity is None:
                identity = local_data.vault_identity(_VaultIdentityHost(vault), config=config)
            target = current.with_name(plain.name)
            with closing(_connect_rw(target)) as connection:
                removed += _delete_edges_rows(connection, memory_id, identity)
        except Exception:  # noqa: BLE001 - fail closed per file without touching others
            unverified = True
            continue
    if unverified:
        raise OSError("a typed-edge projection cannot be verified")
    return removed


def projection_paths(vault: Path | str, kind: str, home: Path | None = None) -> list[Path]:
    """The plain paths the vault's ``kind`` projection may have, one per :func:`vault_keys` key."""

    base = local_data.cache_root(home=home) / kind
    return [base / f"{key}.sqlite3" for key in vault_keys(vault)]


def _purge_projection(vault: Path, kind: str, table: str, memory_id: str, home: Path | None) -> int:
    """Delete ``memory_id`` rows from the vault's ``kind`` projections (corroboration, usage).

    The current path is checked through ``local_data.projection_file`` (it
    refuses a path inside the vault); a legacy-key file sits next to it.
    Raises ``OSError`` (after purging what it could) when a projection
    location cannot be inspected.
    """

    removed = 0
    unverified = False
    for plain in derived_read.attempt(lambda: projection_paths(vault, kind, home), location=True):
        try:
            if not derived_read.regular_file(plain):
                continue
            current = derived_read.attempt(
                lambda: local_data.projection_file(vault, kind, home=home), location=True
            )
        except derived_read.Unverified:
            unverified = True
            continue
        removed += _purge_column(current.with_name(plain.name), table, memory_id)
    if unverified:
        raise OSError("a projection location cannot be inspected")
    return removed


def bm25s_build_lists(build: Path, memory_id: str) -> bool | None:
    """Whether one bm25s build's ``docs.json`` lists ``memory_id``; None when unreadable."""

    try:
        return bm25s_build_listing(build, memory_id)
    except derived_read.Unverified:
        return None


def bm25s_build_listing(build: Path, memory_id: str) -> bool:
    """Whether one build's ``docs.json`` lists ``memory_id``.

    Raises :class:`derived_read.Unverified`: ``parse_error`` when the file is
    missing or is not ``{"ids": [...]}`` (every build writes one), else the
    read's own reason.
    """

    payload = derived_read.read_json(build / "docs.json")
    if not isinstance(payload, dict) or not isinstance(payload.get("ids"), list):
        raise derived_read.Unverified(REASON_PARSE_ERROR)
    return memory_id in {item for item in payload["ids"] if isinstance(item, str)}


def purge_bm25s(root: Path | str, memory_id: str, *, home: Path | None = None) -> int:
    """Remove every build that lists ``memory_id`` (or cannot be read); builds removed.

    Raises ``OSError`` (after removing what it could) when an index directory
    exists but cannot be listed, or when a ``.tmp-*`` directory left by a
    killed build lists the id or cannot be read: the step must not pass as
    clean. ``.tmp-*`` directories are never removed (a build may still be
    writing one); ``memfw forget residue`` reports them.
    """

    survey = bm25s_survey(root, home=home)
    removed = 0
    failed = 0
    for build in survey.builds:
        if bm25s_build_lists(build, memory_id) is False:
            continue
        try:
            shutil.rmtree(build)
        except OSError:
            # One build that cannot be removed does not stop the others.
            failed += 1
            continue
        removed += 1
    if failed:
        raise StepIncomplete(removed)
    if survey.unreadable:
        raise OSError("a bm25s index directory cannot be listed")
    if any(bm25s_build_lists(temp, memory_id) is not False for temp in survey.temporary):
        raise OSError("a temporary bm25s build may still carry the memory")
    return removed


# --- stores under another vault key (upgrade path) ----------------------------

#: ``origin`` of a store found under a vault key other than :func:`vault_keys`.
OTHER_KEY_ORIGIN: Final = "other_key"
_KEY_NAME: Final = re.compile(r"^[0-9a-f]{24}$")
#: Per store kind: the table and the condition naming the memory (``?`` is bound
#: to the id, or to ``mem:<id>`` for the catalog).
_NAMING: Final = {
    "related": ("related_items", "source = 'memory' AND id = ?"),
    "catalog": ("objects", "ref = ?"),
    "corroboration": ("mentions", "memory_id = ?"),
    "usage": ("used", "memory_id = ?"),
    "edges": (
        "edges",
        "(source_kind = 'memory' AND source = ?) OR (target_kind = 'memory' AND target = ?)",
    ),
}


@dataclass(frozen=True)
class OtherKeyStore:
    """A store of ``kind`` under a vault key not in :func:`vault_keys` that lists
    the id, or that could not be read (``reason`` set).

    Before r4 a vault named in another letter case than its stored spelling
    wrote its stores under the key of that spelling, and nothing records
    which spelling it was. ``claimed`` is True only when the store records
    this vault's path (corroboration ``meta.vault_path``, compared after
    Unicode and case folding): then it is this vault's and is cleaned. An
    unclaimed one may be another vault's (a copy of this vault), so it is
    reported and the step fails, but it is never changed.

    ``reason`` (one of :data:`REASONS`) marks a store under another key that
    could not be read, or whose owner could not be read after it was seen to
    list the id: it is not known not to hold the id, so it is reported
    ``unverified`` (never claimed, never changed). ``path`` and ``key`` are
    None when the failure was above any one key (a directory that could not
    be listed).
    """

    kind: str
    path: Path | None
    key: str | None
    claimed: bool
    reason: str | None = None


def _ro_count(path: Path, kind: str, memory_id: str) -> int:
    """Rows naming the id in one store of ``kind`` (read-only, creates nothing).

    Nothing at ``path`` (``ENOENT``, ``ENOTDIR``: a registered store whose
    file was removed since) is no store: 0, as for this vault's own key
    (:func:`location_states`). Anything else that cannot be read raises.
    """

    table, where = _NAMING[kind]
    value = f"mem:{memory_id}" if kind == "catalog" else memory_id
    params: tuple[str, ...] = (value, value) if kind == "edges" else (value,)
    if not derived_read.regular_file(path):
        return 0
    derived_read.sqlite_check(path)
    uri = f"file:{quote(str(path), safe='/')}?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
        if table not in _tables(connection):
            return 0
        row = connection.execute(f'SELECT COUNT(*) FROM "{table}" WHERE {where}', params)
        return int(row.fetchone()[0])


def _recorded_path(path: Path) -> str | None:
    """``meta.vault_path`` of a corroboration store (read-only); None when it has none.

    Raises (any read failure): the caller maps it with
    :func:`derived_read.reason_for`. The location was checked by
    :func:`_ro_count` just before (``regular_file`` and ``sqlite_check``);
    it is checked again here so this read stands on its own.
    """

    derived_read.regular_file(path)
    derived_read.sqlite_check(path)
    uri = f"file:{quote(str(path), safe='/')}?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
        if "meta" not in _tables(connection):
            return None
        row = connection.execute("SELECT value FROM meta WHERE key = 'vault_path'").fetchone()
    return str(row[0]) if row else None


def _other_keys(
    directory: Path, keys: set[str], *, files: bool
) -> list[tuple[str, Path, bool]]:
    """``(key, path, ok)`` of the key-named entries in ``directory`` that are not ``keys``.

    ``ok`` is False when the entry is not what the writer makes there (a
    regular file with ``files``, else a directory): a symlink, a FIFO, a
    directory in place of a file. Callers report those ``os_error``, as for
    this vault's own key. Raises :class:`derived_read.Unverified` when
    ``directory`` (or the type of one of its key-named entries) cannot be read.
    """

    out: list[tuple[str, Path, bool]] = []
    for entry in derived_read.entries(directory) or []:
        name = entry.name
        stem = name.removesuffix(".sqlite3").removesuffix(".json") if files else name
        if not _KEY_NAME.fullmatch(stem) or stem in keys:
            continue
        if files and name not in (f"{stem}.sqlite3", f"{stem}.json"):
            continue
        ok = derived_read.is_file_entry(entry) if files else derived_read.is_dir_entry(entry)
        out.append((stem, directory / name, ok))
    return out


def _other_key_backups(directory: Path, keys: set[str]) -> list[tuple[str, Path, bool]]:
    """``(key, path, ok)`` of registries of keys not in ``keys`` kept aside as
    ``<key>.json.corrupt-*`` (sorted by name).

    As :func:`_corrupt_registries` does for this vault's keys: their stores
    were never cleaned, so they are read like the live registry. ``ok`` as in
    :func:`_other_keys`. Raises :class:`derived_read.Unverified` when
    ``directory`` cannot be listed.
    """

    out: list[tuple[str, Path, bool]] = []
    for entry in sorted(derived_read.entries(directory) or [], key=lambda item: item.name):
        stem, infix, _ = entry.name.partition(".json" + REGISTRY_CORRUPT_INFIX)
        if not infix or not _KEY_NAME.fullmatch(stem) or stem in keys:
            continue
        out.append((stem, directory / entry.name, derived_read.is_file_entry(entry)))
    return out


def _scan_reason(error: BaseException) -> str:
    """The fixed reason code of a failed read in the other-key scan."""

    if isinstance(error, RegistryUnreadable):
        return error.reason
    return derived_read.reason_for(error)


def other_key_stores(
    root: Path | str, memory_id: str, *, home: Path | None = None
) -> list[OtherKeyStore]:
    """Stores under another vault key that list ``memory_id`` (:class:`OtherKeyStore`).

    Looked at: the corroboration and usage projections, the bm25s builds
    (``idx-*`` and ``.tmp-*``) and the related/catalog files named by the
    registries of other keys (and their ``.corrupt-*`` backups). A registered
    file that is not there is no store (as for this vault's own key). Every read goes through
    :mod:`memfw.storage.derived_read`; anything there that cannot be read
    (a directory that cannot be listed, a store that cannot be opened or
    parsed, a registry that is not a registry, an owner that cannot be read
    after the store was seen to list the id) is returned with its ``reason``
    (``unverified``): it is not known not to hold the id. Never raises.
    """

    try:
        keys = set(vault_keys(root))
    except Exception as exc:  # noqa: BLE001 - which keys are this vault's is unknown
        reason = _scan_reason(exc)
        return [
            OtherKeyStore(kind, None, None, False, reason)
            for kind in ("corroboration", "usage", "edges", "bm25s", *REGISTRY_KINDS)
        ]
    try:
        mine = _fold(canonical_path(root))
    except (OSError, ValueError, RuntimeError):
        mine = None
    out: list[OtherKeyStore] = []

    def guarded(
        kinds: tuple[str, ...], key: str | None, path: Path | None, action: Callable[[], None]
    ) -> None:
        try:
            action()
        except Exception as exc:  # noqa: BLE001 - every failure maps to a fixed reason
            reason = _scan_reason(exc)
            for kind in kinds:
                out.append(OtherKeyStore(kind, path, key, False, reason))

    base: Path | None = None
    try:
        base = derived_read.attempt(lambda: local_data.cache_root(home=home), location=True)
    except derived_read.Unverified:
        # The cache root cannot be used: the corroboration, usage, related and
        # catalog checks of this vault's own key already fail on it
        # (``unverified``); the bm25s builds live elsewhere and are still read.
        base = None

    if base is not None:
        for kind in ("corroboration", "usage", "edges"):

            def projections(kind: str = kind, base: Path = base) -> None:
                for key, path, ok in _other_keys(base / kind, keys, files=True):

                    def one(key: str = key, path: Path = path, ok: bool = ok) -> None:
                        if not ok:
                            raise derived_read.Unverified(REASON_OS_ERROR)
                        if not _ro_count(path, kind, memory_id):
                            return
                        claimed = False
                        if kind == "corroboration":
                            # The store lists the id: whatever goes wrong from
                            # here on, it is reported (unverified), never dropped.
                            recorded = _recorded_path(path)
                            claimed = recorded is not None and mine is not None
                            claimed = claimed and _fold(str(recorded)) == mine
                        out.append(OtherKeyStore(kind, path, key, claimed))

                    guarded((kind,), key, path, one)

            guarded((kind,), None, None, projections)

    def bm25s() -> None:
        data = (home if home is not None else Path.home()) / BM25S_DATA_DIR
        for key, directory, ok in _other_keys(data, keys, files=False):

            def builds(key: str = key, directory: Path = directory, ok: bool = ok) -> None:
                if not ok:
                    raise derived_read.Unverified(REASON_OS_ERROR)
                for entry in derived_read.entries(directory) or []:
                    name = entry.name
                    if not name.startswith(("idx-", BM25S_TEMPORARY_PREFIX)):
                        continue
                    if not derived_read.is_dir_entry(entry):
                        continue

                    def one(build: Path = directory / name) -> None:
                        if bm25s_build_listing(build, memory_id):
                            out.append(OtherKeyStore("bm25s", build, key, False))

                    guarded(("bm25s",), key, directory / name, one)

            guarded(("bm25s",), key, directory, builds)

    guarded(("bm25s",), None, None, bm25s)

    if base is not None:

        def registries(base: Path = base) -> None:
            directory = base / REGISTRY_KIND
            found = _other_keys(directory, keys, files=True)
            # Registries kept aside under another key are read too (audit g3-r5
            # M-3): what they list was never cleaned.
            found += _other_key_backups(directory, keys)
            for key, registry, ok in found:

                def stores(key: str = key, registry: Path = registry, ok: bool = ok) -> None:
                    if not ok:
                        raise derived_read.Unverified(REASON_OS_ERROR)
                    listed = _read_registry(registry, strict=True)
                    for kind in REGISTRY_KINDS:
                        for value in listed.get(kind, []):

                            def one(kind: str = kind, value: str = value) -> None:
                                path = derived_read.plain_absolute(value)
                                if _ro_count(path, kind, memory_id):
                                    out.append(OtherKeyStore(kind, path, key, False))

                            guarded((kind,), key, None, one)

                guarded(REGISTRY_KINDS, key, registry, stores)

        guarded(REGISTRY_KINDS, None, None, registries)
    return out


def _fold(text: str) -> str:
    import unicodedata

    return unicodedata.normalize("NFC", text).casefold()


def _purge_other_keys(root: Path, memory_id: str, kind: str, home: Path | None) -> int:
    """Clean the claimed stores of ``kind`` under other keys; fail on unclaimed ones."""

    removed = 0
    unclaimed = False
    for store in other_key_stores(root, memory_id, home=home):
        if store.kind != kind:
            continue
        if store.claimed:
            # Only a store read from a file can be claimed (its recorded vault path).
            assert store.path is not None
            removed += _purge_column(store.path, _NAMING[kind][0], memory_id)
        else:
            unclaimed = True
    if unclaimed:
        raise OSError("a store under another vault key lists the memory or cannot be read")
    return removed


# --- candidates ---------------------------------------------------------------

#: Forms a file under ``_candidates/`` is read as (see :func:`scan_candidate`).
FORM_MARKDOWN: Final = "markdown"
FORM_JSON_RECORD: Final = "json-record"
FORM_JSON_PACK: Final = "json-pack"
FORM_UNKNOWN: Final = "unknown"


@dataclass(frozen=True)
class CandidateScan:
    """What one candidate file says about one memory id.

    ``form`` is ``markdown`` (frontmatter candidate), ``json-record`` (a JSON
    object with a ``status``, top level or under ``metadata``), ``json-pack``
    (other JSON, e.g. a consolidation packet) or ``unknown``. ``status`` is
    ``pending``, ``target-deleted`` or a settled status (``SETTLED_STATUSES``).
    """

    form: str
    referenced: bool
    status: str
    payload: Any = None


def _status_word(value: object) -> str | None:
    return value.strip().lower() if isinstance(value, str) else None


def marked_for(payload: Mapping[str, Any], memory_id: str) -> bool:
    """True when ``target_deleted`` is a list that names ``memory_id``."""

    value = payload.get(TARGET_DELETED_KEY)
    return isinstance(value, list) and any(
        isinstance(item, str) and item == memory_id for item in value
    )


def effective_status(frontmatter: Mapping[str, Any], parsed: str, memory_id: str) -> str:
    """The candidate's status for ``memory_id``: pending, target-deleted or a settled status.

    One rule for Markdown frontmatter and JSON candidates:

    * ``target-deleted`` only when ``target_deleted`` lists this id (a mark
      for another memory, or a bare ``status: target-deleted``, does not
      settle the candidate for this one);
    * otherwise a parsed state (``applied``, ``expired``) settles it;
    * otherwise an explicit ``status`` in ``SETTLED_STATUSES`` does. The
      top-level ``status`` is the writer's own and decides; ``metadata.status``
      (which the staging writer copies from untrusted input) is read only when
      there is no top-level ``status``; when both are there and disagree the
      candidate is pending.

    Any other value (``staged``, ``pending``, an unknown word, a non-string)
    is pending: fail closed.
    """

    if marked_for(frontmatter, memory_id):
        return TARGET_DELETED
    if parsed not in ("pending", TARGET_DELETED):
        return parsed
    metadata = frontmatter.get("metadata")
    nested = metadata if isinstance(metadata, Mapping) else {}
    if "status" in frontmatter:
        explicit = _status_word(frontmatter.get("status"))
        if "status" in nested and _status_word(nested.get("status")) != explicit:
            return "pending"
    else:
        explicit = _status_word(nested.get("status"))
    if explicit is not None and explicit in SETTLED_STATUSES and explicit != TARGET_DELETED:
        return explicit
    return "pending"


def _has_status(payload: Mapping[str, Any]) -> bool:
    metadata = payload.get("metadata")
    return "status" in payload or (isinstance(metadata, Mapping) and "status" in metadata)


def _scan_markdown(raw: bytes, memory_id: str) -> CandidateScan | None:
    """A frontmatter candidate's scan; None when the file is not one."""

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    pieces = text.split("---\n", 2) if text.startswith("---\n") else []
    if len(pieces) != 3:
        return None
    try:
        header = yaml.load(pieces[1], Loader=_CandidateLoader)  # noqa: S506 - a SafeLoader
    except yaml.YAMLError:
        return None
    except RecursionError as exc:
        raise CandidateUnreadable("candidate frontmatter is nested too deeply") from exc
    if not isinstance(header, dict):
        return None
    # Bound the value before the candidate parser stringifies list fields.
    check_bounded(header)
    try:
        candidate = parse_candidate_bytes(Path("candidate.md"), raw)
    except Exception:  # noqa: BLE001 - not a well-formed candidate: unknown format
        return None
    # ``mem:<id>`` inside a frontmatter string (a title, a comma-separated
    # list, ``{ref: "mem:<id>#L3"}``) counts, as it does in JSON candidates.
    referenced = (
        references(candidate.frontmatter, memory_id)
        or mentions_ref(candidate.frontmatter, memory_id)
        or bool(ref_pattern(memory_id).search(candidate.body))
    )
    return CandidateScan(
        FORM_MARKDOWN,
        referenced,
        effective_status(candidate.frontmatter, candidate.status, memory_id),
    )


def _scan_json(raw: bytes, memory_id: str) -> CandidateScan | None:
    """A JSON candidate's scan; None when the file is not JSON."""

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    except RecursionError as exc:
        raise CandidateUnreadable("candidate JSON is nested too deeply") from exc
    check_bounded(payload)
    referenced = references(payload, memory_id) or mentions_ref(payload, memory_id)
    if not isinstance(payload, dict):
        return CandidateScan(FORM_JSON_PACK, referenced, "pending")
    form = FORM_JSON_RECORD if _has_status(payload) else FORM_JSON_PACK
    return CandidateScan(form, referenced, effective_status(payload, "pending", memory_id), payload)


def scan_candidate(path: Path, raw: bytes, memory_id: str) -> CandidateScan:
    """Read one file under ``_candidates/`` against ``memory_id`` (shared by cascade and residue).

    A file in no known form counts as pending when the id appears in it as a
    whole token (it cannot be told apart from a live reference: fail closed).
    Raises :class:`CandidateUnreadable` when the file cannot be scanned within
    bounds (larger than ``CANDIDATE_MAX_BYTES``, too deep, a cycle, an alias
    bomb, a YAML merge key).
    """

    if len(raw) > CANDIDATE_MAX_BYTES:
        raise CandidateUnreadable("candidate is too large to scan")
    scan: CandidateScan | None = None
    if path.suffix == ".md":
        scan = _scan_markdown(raw, memory_id)
    elif path.suffix == ".json":
        scan = _scan_json(raw, memory_id)
    if scan is not None:
        return scan
    mentioned = bool(token_pattern(memory_id).search(raw.decode("utf-8", errors="replace")))
    return CandidateScan(FORM_UNKNOWN, mentioned, "pending")


def read_candidate_file(path: Path) -> bytes:
    """The file's bytes, read at most one byte past ``CANDIDATE_MAX_BYTES``."""

    raw = derived_read.read_bytes(path, limit=CANDIDATE_MAX_BYTES)
    if raw is None:
        raise derived_read.Unverified(REASON_OS_ERROR)
    return raw


def candidate_references(raw: bytes, memory_id: str) -> tuple[bool, str] | None:
    """``(references, status)`` for one Markdown candidate, or None when it does not parse."""

    try:
        scan = _scan_markdown(raw, memory_id)
    except CandidateUnreadable:
        return None
    return None if scan is None else (scan.referenced, scan.status)


def staged_record_digest(payload: Mapping[str, Any]) -> str | None:
    """``content_sha256`` as ``memfw.ports.staging`` computes it (title, body, metadata)."""

    metadata = payload.get("metadata")
    if not isinstance(metadata, Mapping) or "title" not in payload or "body" not in payload:
        return None
    try:
        encoded = json.dumps(
            {
                "title": payload["title"],
                "body": payload["body"],
                "metadata": dict(sorted(metadata.items())),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _atomic_replace(path: Path, raw: bytes, updated: bytes) -> None:
    """Atomically replace ``path`` (still exactly ``raw``) with ``updated``."""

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


def _with_target(record: Mapping[str, Any], memory_id: str) -> dict[str, Any]:
    updated = dict(record)
    previous = updated.get(TARGET_DELETED_KEY)
    ids = [str(item) for item in previous] if isinstance(previous, list) else []
    if memory_id not in ids:
        ids.append(memory_id)
    updated[TARGET_DELETED_KEY] = ids
    updated["status"] = TARGET_DELETED
    return updated


def _mark_markdown(path: Path, raw: bytes, memory_id: str) -> None:
    candidate = parse_candidate_bytes(path, raw)
    validate_candidate_hash(candidate)
    frontmatter = _with_target(candidate.frontmatter, memory_id)
    raw_body = raw.decode("utf-8").split("---\n", 2)[2]
    header = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False)
    _atomic_replace(path, raw, f"---\n{header}---\n{raw_body}".encode())


def _mark_json(path: Path, raw: bytes, payload: Mapping[str, Any], memory_id: str) -> None:
    recorded = payload.get("content_sha256")
    if recorded is not None and recorded != staged_record_digest(payload):
        raise ValueError("candidate content_sha256 does not match")
    updated = _with_target(payload, memory_id)
    encoded = json.dumps(updated, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
    _atomic_replace(path, raw, (encoded + "\n").encode("utf-8"))


def mark_candidates(root: Path | str, memory_id: str) -> int:
    """Mark pending candidates that reference ``memory_id``; candidates marked.

    Raises :class:`StepIncomplete` (carrying the count) when a referencing
    pending candidate could not be marked or a file could not be scanned, so
    the cascade reports the ``candidates`` step as failed.
    """

    marked = failed = 0
    for path in candidate_files(root):
        try:
            raw = read_candidate_file(path)
            scan = scan_candidate(path, raw, memory_id)
            if not scan.referenced or scan.status != "pending":
                continue
            if scan.form == FORM_MARKDOWN:
                _mark_markdown(path, raw, memory_id)
            elif scan.form == FORM_JSON_RECORD:
                _mark_json(path, raw, scan.payload, memory_id)
            else:
                # A JSON pack or an unknown format is not rewritten; it stays
                # residue for ``forget residue`` to report.
                failed += 1
                continue
        except Exception:  # noqa: BLE001 - one bad candidate must not stop the others
            _LOG.debug("could not mark a candidate that references a deleted memory")
            failed += 1
            continue
        marked += 1
    if failed:
        raise StepIncomplete(marked)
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
    except Exception as exc:  # noqa: BLE001 - the delete is committed; report and go on
        if isinstance(exc, StepIncomplete):
            report.removed[name] = report.removed.get(name, 0) + exc.count
        if name not in report.failed:
            report.failed.append(name)
        note_failure(name)
        _LOG.debug("delete cascade step %s failed", name)


def _unverified() -> int:
    raise OSError("a derived store location cannot be inspected")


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
    for kind, purge in (("related", purge_related), ("catalog", purge_catalog)):
        registered, registry_reason = registered_scan(vault, kind, home=home)
        default = vault / (RELATED_DEFAULT if kind == "related" else CATALOG_DEFAULT)
        files, unverified = _cascade_targets([default, *registered])
        for path in files:
            _step(report, kind, partial(purge, path, memory_id))
        if registry_reason is not None or unverified:
            # A registry or a store location that cannot be read: the step
            # cannot be told complete (residue reports it ``unverified``).
            _step(report, kind, _unverified)
    _step(report, "bm25s", partial(purge_bm25s, vault, memory_id, home=home))
    for kind, table in (("corroboration", "mentions"), ("usage", "used")):
        _step(report, kind, partial(_purge_projection, vault, kind, table, memory_id, home))
    _step(report, "candidates", partial(mark_candidates, vault, memory_id))
    _step(report, "edges", partial(_purge_edges, vault, memory_id, config=config, home=home))
    # Stores left under another vault key by an earlier release (the vault
    # named in another letter case): claimed ones are cleaned, the others fail
    # their step so the delete does not read as complete.
    try:
        others = {store.kind for store in other_key_stores(vault, memory_id, home=home)}
    except Exception:  # noqa: BLE001 - it never raises; kept so a delete never stops here
        others = set()
    for kind in sorted(others):
        _step(report, kind, partial(_purge_other_keys, vault, memory_id, kind, home))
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
    "CANDIDATE_MAX_BYTES",
    "CANDIDATE_NODE_LIMIT",
    "VECTOR_OWNERS",
    "CandidateScan",
    "CandidateUnreadable",
    "CascadeReport",
    "StepIncomplete",
    "BM25S_TEMPORARY_PREFIX",
    "PROBE_FILE",
    "PROBE_MISSING",
    "PROBE_OTHER",
    "REASONS",
    "REASON_OS_ERROR",
    "REASON_PARSE_ERROR",
    "REASON_PERMISSION_DENIED",
    "Bm25sSurvey",
    "RegistryUnreadable",
    "bm25s_build_lists",
    "bm25s_index_dirs",
    "bm25s_survey",
    "canonical_path",
    "inaccessible",
    "marked_for",
    "os_reason",
    "probe",
    "projection_paths",
    "registered_scan",
    "registry_scan",
    "RegistryScan",
    "vault_keys",
    "bm25s_builds",
    "bm25s_scan",
    "check_bounded",
    "collect_failures",
    "failure_warning",
    "mentions_ref",
    "read_candidate_file",
    "record_vector_owners",
    "ref_pattern",
    "scan_candidate",
    "staged_record_digest",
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
