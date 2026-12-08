"""Where rebuildable per-vault projections live: outside the vault. Stdlib only.

A projection that is derived from (or merely keyed by) a vault but is not
part of it must not sit inside the vault directory: everything there counts
toward the physical-size budget (``memfw.stats.measure_physical_disk_bytes``,
which drives total-mode budget enforcement, where a hard forget deletes
memories) and the transaction fingerprint. So such a file lives in memfw's
local data directory under the home directory, keyed by the vault::

    ~/.local/share/memfw/<kind>/<key>.sqlite3

``<key>`` is :func:`vault_key`: the first 24 hex digits of the sha256 of the
vault's resolved path, in the file system's stored letter case
(:func:`canonical_path`). The home directory is ``Path.home()`` (the ``HOME``
environment variable on POSIX) unless a caller passes ``home``. The usage
projection (``memfw.usage``, kind ``usage``), the typed-edge projection
(``memfw.edges``, kind ``edges``) and the corroboration projection
(``memfw.corroboration``, kind ``corroboration``) use this rule.

Consequences of keying by the resolved path: a vault reached through a
symlink shares the projection of its target; a moved vault starts without a
projection (the old file stays, orphaned, until deleted); and a vault rooted
at the home directory itself cannot have one, because the file would land
inside the vault (writers refuse that).

**Vault identity.** The path alone does not say *which* vault a projection
was built from: delete a vault and ``memfw init`` a new one at the same path,
and the old projection would answer for the new vault. So a projection
derived from the vault records :func:`vault_identity` in its meta table and
its reader refuses a file whose identity does not match
(:meth:`VaultIdentity.matches`; the message asks for a rebuild). The identity
is the resolved path plus

* ``vault_id``: ``vault.yaml``'s ``vault_id`` when the vault has one (written
  on the first attachment, MM1a; never changed afterwards), and
* ``genesis``: the hash of the vault's first event (from the segment catalog
  once the log has been compacted, else the first line of ``events.jsonl``).
  The hash covers the event's random id and its timestamp, so two vaults
  created separately differ; ``""`` while the log is empty.

Two identities match when the paths are equal and, if both carry a
``vault_id``, the ids are equal; otherwise the genesis hashes must be equal.
(A vault that gets its ``vault_id`` after a build keeps matching through its
genesis.) A vault whose log was still empty at build time no longer matches
once its first event is written: rebuild then, as after any write.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import time
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol, TypeVar

from .errors import IntegrityError, MemfwError
from .ops_config import directory_identity, open_directory_outside_vault, resolve_cache_dir

_T = TypeVar("_T")

#: Under the home directory: memfw's local data directory.
DATA_ROOT: Final = Path(".local") / "share" / "memfw"
_KIND: Final = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def canonical_path(path: Path | str) -> str:
    """``path`` resolved, in the file system's own spelling where that can be read.

    ``Path.resolve`` keeps the caller's letter case, so on a case-insensitive
    file system (APFS, HFS+) ``/Vault`` and ``/vault`` resolve to different
    strings for the same directory. Where ``fcntl.F_GETPATH`` exists (macOS)
    the stored spelling is read from an open descriptor and used, but only
    when it differs from the resolved path by letter case or Unicode
    normalisation alone; anything else (no such call, the path cannot be
    opened, any other difference) keeps the resolved path. A path already in
    its stored spelling is returned unchanged, so keys derived from it do not
    move.
    """

    resolved = str(Path(path).expanduser().resolve())
    try:
        import fcntl
    except ImportError:  # pragma: no cover - not POSIX
        return resolved
    getpath = getattr(fcntl, "F_GETPATH", None)
    if getpath is None:
        return resolved
    try:
        descriptor = os.open(resolved, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        try:
            raw = fcntl.fcntl(descriptor, getpath, bytes(1024))
        finally:
            os.close(descriptor)
    except (OSError, ValueError):
        return resolved
    stored = os.fsdecode(raw.split(b"\0", 1)[0])
    if stored != resolved and _fold(stored) == _fold(resolved):
        return stored
    return resolved


def _fold(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def canonical_keys(root: Path | str) -> bool:
    """Whether the vault's keys use :func:`canonical_path`: its delete-cascade switch is on.

    ``delete: {cascade_derived: false}`` (only the boolean ``false``) keeps the
    baseline key, the resolved path as the caller spelled it, so the switch
    off is the earlier behaviour byte for byte. A config that cannot be read
    leaves the switch on (as :func:`memfw.storage.cascade.cascade_enabled_for_root`).
    """

    from .vault_yaml import read_vault_yaml

    try:
        config = read_vault_yaml(Path(root)).checked_config()
    except Exception:  # noqa: BLE001 - fail closed: the switch stays on
        return True
    section = config.get("delete") if isinstance(config, Mapping) else None
    return not (isinstance(section, Mapping) and section.get("cascade_derived") is False)


def vault_path(root: Path | str) -> str:
    """The path a vault key is derived from: canonical with the switch on, else as spelled."""

    if canonical_keys(root):
        return canonical_path(root)
    return str(Path(root).expanduser().resolve())


def vault_key(root: Path | str) -> str:
    """The first 24 hex digits of sha256 of :func:`vault_path`.

    The same as :func:`legacy_vault_key` unless the delete-cascade switch is
    on and the vault was named in another letter case than its stored
    spelling.
    """

    return hashlib.sha256(vault_path(root).encode("utf-8")).hexdigest()[:24]


def legacy_vault_key(root: Path | str) -> str:
    """The key of releases up to 0.8.2: sha256 of the resolved path as spelled by the caller."""

    resolved = str(Path(root).expanduser().resolve())
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:24]


def cache_root(
    *,
    home: Path | None = None,
    cache_dir: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    vault_root: Path | None = None,
) -> Path:
    """Root directory for rebuildable derived caches/projections.

    Explicit ``cache_dir`` wins; else explicit ``home`` keeps ``<home>/.local/share/memfw``;
    otherwise ``MEMFW_CACHE_DIR`` overrides ``Path.home() / ".local/share/memfw"``.
    """

    if cache_dir is not None:
        resolved = resolve_cache_dir(cache_dir, environ={}, vault_root=vault_root)
        if resolved is not None:
            return resolved
    if home is None:
        env_cache = resolve_cache_dir(environ=environ, vault_root=vault_root)
        if env_cache is not None:
            return env_cache
        home = Path.home()
    # HOME may already refer to the same directory through a system alias. The
    # default layout also allows installations to relocate the cache by symlink.
    default_cache = (home.expanduser().resolve() / DATA_ROOT).resolve()
    if vault_root is not None:
        resolve_cache_dir(default_cache, environ={}, vault_root=vault_root)
    return default_cache


def projection_dir(
    kind: str,
    *,
    home: Path | None = None,
    cache_dir: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """``<cache_root>/<kind>``: the directory one kind of projection uses."""

    if not isinstance(kind, str) or not _KIND.fullmatch(kind):
        raise ValueError("projection kind must be a short lower-case name")
    return cache_root(home=home, cache_dir=cache_dir, environ=environ) / kind


def projection_file(
    root: Path | str,
    kind: str,
    *,
    home: Path | None = None,
    cache_dir: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Where the vault's ``kind`` projection lives: outside it, under cache root."""

    if not isinstance(kind, str) or not _KIND.fullmatch(kind):
        raise ValueError("projection kind must be a short lower-case name")
    base = cache_root(
        home=home, cache_dir=cache_dir, environ=environ, vault_root=Path(root)
    )
    directory = base / kind
    # Appending a kind can enter the vault even when the cache root itself is
    # outside it. Check each opened component, including case-insensitive names.
    resolve_cache_dir(directory, environ={}, vault_root=Path(root))
    return directory / f"{vault_key(root)}.sqlite3"


def ensure_private_dir(
    path: Path, *, vault_root: Path | None = None, tighten: bool = True
) -> None:
    """Create ``path`` (and parents) with mode 0700; refuse a symlink or a non-directory.

    With ``vault_root``, reject its directory identity before creating any child.
    An existing directory the current user owns is tightened to 0700 unless
    ``tighten`` is false. Existing ancestors and directories owned by someone
    else are left alone.
    Raises ``NotADirectoryError``.
    """

    if vault_root is not None:
        with open_private_projection_directory(path, vault_root, tighten=tighten):
            pass
        return

    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise NotADirectoryError("projection directory is not a directory")
    info = os.lstat(path)
    if tighten and _needs_private_mode(info):
        os.chmod(path, 0o700)


def _needs_private_mode(info: os.stat_result) -> bool:
    getuid = getattr(os, "getuid", None)
    return stat.S_IMODE(info.st_mode) != 0o700 and (getuid is None or info.st_uid == getuid())


@contextmanager
def open_private_projection_directory(
    path: Path, vault_root: Path, *, tighten: bool = True
) -> Iterator[int]:
    """Open the checked projection directory for descriptor-relative file operations."""

    with open_directory_outside_vault(
        path.absolute(), directory_identity(vault_root), create_missing=True
    ) as directory_fd:
        assert directory_fd is not None
        if tighten and _needs_private_mode(os.fstat(directory_fd)):
            os.fchmod(directory_fd, 0o700)
        yield directory_fd


#: The meta-table keys a projection stores its vault identity under.
IDENTITY_KEYS: Final = ("vault_path", "vault_id", "vault_genesis")
#: The message (and ``rebuild`` hint) for a projection built from another vault.
OTHER_VAULT: Final = "projection belongs to another vault: rebuild"
#: The message for a file built while the vault's event log was still empty
#: (an empty vault deleted and re-created looks the same, so both are named).
BEFORE_FIRST_EVENT: Final = (
    "projection was built from another vault, or before this vault's first event: rebuild"
)


class VaultHost(Protocol):
    """What :func:`vault_identity` reads from a vault (``Repository`` has it)."""

    @property
    def root(self) -> Path: ...

    @property
    def config_path(self) -> Path: ...

    @property
    def events_path(self) -> Path: ...

    @property
    def log_catalog_path(self) -> Path: ...

    def read_config(self) -> dict[str, Any]: ...

    def events(self) -> Sequence[Any]: ...


@dataclass(frozen=True)
class VaultIdentity:
    """Which vault a projection was built from (see the module docstring)."""

    path: str
    vault_id: str = ""
    genesis: str = ""

    def meta(self) -> dict[str, str]:
        """The rows to store in a projection's meta table (``IDENTITY_KEYS``)."""

        return {"vault_path": self.path, "vault_id": self.vault_id, "vault_genesis": self.genesis}

    def matches(self, meta: Mapping[str, str]) -> bool:
        """Whether a projection whose meta is ``meta`` was built from this vault."""

        return self.mismatch(meta) is None

    def mismatch(self, meta: Mapping[str, str]) -> str | None:
        """``None`` when ``meta`` matches, else the message to show (``rebuild``)."""

        if meta.get("vault_path") != self.path:
            return OTHER_VAULT
        stored_id = meta.get("vault_id") or ""
        if stored_id and self.vault_id:
            return None if stored_id == self.vault_id else OTHER_VAULT
        stored = meta.get("vault_genesis")
        if stored == self.genesis:
            return None
        return BEFORE_FIRST_EVENT if stored == "" else OTHER_VAULT


def _first_line_hash(path: Path) -> str | None:
    """``event_hash`` of the first line of ``events.jsonl``; ``""`` when empty, else ``None``."""

    try:
        with path.open("rb") as stream:
            line = stream.readline()
    except FileNotFoundError:
        return ""
    if not line.strip():
        return ""
    try:
        value = json.loads(line).get("event_hash")
    except (ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and value else None


def _catalog_first_hash(path: Path) -> str | None:
    """The first archived event's hash from the segment catalog, else ``None``."""

    try:
        catalog = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    segments = catalog.get("segments") if isinstance(catalog, dict) else None
    if not isinstance(segments, list) or not segments or not isinstance(segments[0], dict):
        return None
    value = segments[0].get("first_hash")
    return value if isinstance(value, str) and value else None


class LockingHost(Protocol):
    """What :func:`read_vault` needs from a vault (``Repository`` has it)."""

    def _locked(self) -> AbstractContextManager[None]: ...

    def _tree_fingerprint(self) -> str: ...


class VaultBusyError(MemfwError):
    """An unlocked read kept seeing the vault change (message is safe to show)."""


#: Lock-open errors that mean "may not write the lock file", not "broken".
_LOCK_DENIED: Final = frozenset({errno.EACCES, errno.EPERM, errno.EROFS})
#: Unlocked reads tried before giving up (each between two fingerprints).
UNLOCKED_ATTEMPTS: Final = 3


def read_vault(
    host: LockingHost, read: Callable[[], _T], *, attempts: int = UNLOCKED_ATTEMPTS
) -> _T:
    """Run ``read`` (read-only on the vault) on a consistent view of the vault.

    Normally under the vault lock, the one writers hold. When the lock file
    cannot be opened for permission reasons (a read-only vault directory or
    file system, a lock file owned by another user), ``read`` runs unlocked
    between two transaction fingerprints, and is retried (up to ``attempts``
    times, with a short back-off) when they differ or a write was pending;
    then :class:`VaultBusyError`. Other lock errors propagate.
    """

    stack = ExitStack()
    try:
        stack.enter_context(host._locked())
    except OSError as exc:
        stack.close()
        if exc.errno not in _LOCK_DENIED:
            raise
    else:
        with stack:
            return read()
    for attempt in range(attempts):
        before = host._tree_fingerprint()
        try:
            result = read()
        except IntegrityError:
            result = None
            changed = True  # e.g. a write was pending: try again
        else:
            changed = host._tree_fingerprint() != before
        if not changed:
            return result  # type: ignore[return-value]
        time.sleep(0.05 * 2**attempt)
    raise VaultBusyError(
        "the vault changed during every unlocked read (its lock file is not writable): try again"
    )


#: ``(catalog path, device, inode, size, mtime_ns) -> first event hash``, for
#: catalogs whose first segment does not name its first event (schema 1).
#: Archived events never change, so one full read per catalog version suffices.
_GENESIS_CACHE: dict[tuple[str, int, int, int, int], str] = {}
_GENESIS_CACHE_MAX: Final = 64


def _genesis_from_log(host: VaultHost) -> str:
    """The first event's hash from the verified log, cached per catalog version."""

    try:
        info = host.log_catalog_path.stat()
    except OSError:
        info = None
    key = (
        (str(host.log_catalog_path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        if info is not None
        else None
    )
    if key is not None and key in _GENESIS_CACHE:
        return _GENESIS_CACHE[key]
    events = host.events()
    genesis = str(events[0].event_hash) if events else ""
    if key is not None and genesis:
        if len(_GENESIS_CACHE) >= _GENESIS_CACHE_MAX:
            _GENESIS_CACHE.clear()
        _GENESIS_CACHE[key] = genesis
    return genesis


def vault_identity(host: VaultHost, *, config: Mapping[str, Any] | None = None) -> VaultIdentity:
    """The identity of the vault ``host`` opens (see the module docstring).

    Uses the supplied config (or reads ``vault.yaml``) and the event log. When neither the
    catalog nor the first line names the first event (an old catalog, a torn
    line), the verified log is read instead, and its errors propagate.
    """

    if config is None:
        config = host.read_config() if host.config_path.exists() else {}
    raw_id = config.get("vault_id")
    vault_id = raw_id if isinstance(raw_id, str) else ""
    genesis: str | None = None
    if host.log_catalog_path.is_file():
        genesis = _catalog_first_hash(host.log_catalog_path)
    else:
        genesis = _first_line_hash(host.events_path)
    if genesis is None:
        genesis = _genesis_from_log(host)
    return VaultIdentity(vault_path(host.root), vault_id, genesis)


__all__ = [
    "DATA_ROOT",
    "BEFORE_FIRST_EVENT",
    "IDENTITY_KEYS",
    "OTHER_VAULT",
    "UNLOCKED_ATTEMPTS",
    "LockingHost",
    "VaultBusyError",
    "read_vault",
    "VaultHost",
    "VaultIdentity",
    "vault_identity",
    "ensure_private_dir",
    "open_private_projection_directory",
    "cache_root",
    "projection_dir",
    "projection_file",
    "vault_key",
]
