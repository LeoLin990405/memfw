"""Read side of the vault: query rules, ``as_of`` and the FTS search path.

``search_vault`` is the one FTS read path behind HTTP ``/search``
(``scripts/memfw_readonly_service.py``), MCP ``memory_search`` ``mode=fts``
and the recall ``FtsProvider``. The input rules other entry points share
(``check_query_text``, ``normalise_as_of``, ``MAX_QUERY_CHARS``) and the
document helpers MCP uses (``read_metadata``, ``iso_string``,
``optional_text``, ``recorded_at_text``) live here too.

The module needs only the standard library and PyYAML at import time, so
the HTTP service can still run it from a copy beside the script, without
``memfw`` installed. ``memfw`` is imported lazily, only for a unicode61
index, for CJK runs on a trigram index (shared query terms), and for ontology
alias expansion; all degrade visibly when unavailable. Non-CJK queries on a
trigram index stay purely on the stdlib path. Errors are ``ServiceError`` with
an HTTP status and a stable contract code.
"""

from __future__ import annotations

import hashlib
import importlib.util
import math
import os
import re
import sqlite3
import stat
import sys
import unicodedata
from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, closing
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import quote

import yaml

if TYPE_CHECKING:
    from memfw.core.vault_yaml import VaultYamlSnapshot

#: The ``read_path.READ_PATH_VERSION`` this file needs.
REQUIRED_READ_PATH_VERSION = 4


def _check_read_path(module: Any, origin: str) -> Any:
    """Refuse a ``read_path`` older than this file (fail closed on a partial deploy)."""

    version = getattr(module, "READ_PATH_VERSION", 1)
    if not isinstance(version, int) or version < REQUIRED_READ_PATH_VERSION:
        raise ImportError(
            f"read_path.py at {origin} is version {version}, older than the "
            f"{REQUIRED_READ_PATH_VERSION} readonly.py needs (deploy the three files "
            "together); see docs/READONLY-SERVICE-UPGRADE.md"
        )
    return module


def _load_read_path() -> Any:
    """``memfw.index.read_path``, or the ``read_path.py`` beside this file.

    Imported as ``memfw.index.readonly`` the package module is used. Loaded by
    file (the HTTP script does this) the sibling file is loaded the same way,
    so neither ``memfw`` nor ``memfw.index`` is imported.
    """

    if __name__ == "memfw.index.readonly":
        from memfw.index import read_path as module

        return _check_read_path(module, str(module.__file__))
    path = Path(__file__).with_name("read_path.py")
    if not path.is_file():
        raise ImportError(
            f"read_path.py is missing: expected {path} beside {Path(__file__).name}; "
            "see docs/READONLY-SERVICE-UPGRADE.md"
        )
    spec = importlib.util.spec_from_file_location("memfw_read_path", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"read_path.py cannot be loaded from {path}")
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return _check_read_path(loaded, str(path))


read_path = _load_read_path()

_SEARCHABLE_DOC_SCOPES = frozenset({"memories", "events", "all"})
_FileSignature = tuple[int, int, int, int, int, int]
_IndexGeneration = tuple[_FileSignature | None, _FileSignature | None]
CjkShortDocumentKey = tuple[_IndexGeneration, _FileSignature, tuple[Hashable, ...]]
CjkShortAdmission = Callable[[str, bool, CjkShortDocumentKey | None], bool]
_CJK_CACHEABLE_FILE_BYTES = 64 * 1024


def _load_searchable() -> tuple[str, str, Callable[[Any], bool]]:
    """Load the change-event predicate without importing ``memfw`` in standalone mode."""

    if __name__ == "memfw.index.readonly":
        from memfw.ports import searchable as port_searchable

        return (
            port_searchable.CHANGE_EVENT_KIND,
            port_searchable.CHANGE_EVENT_TAG_PREFIX,
            port_searchable.is_change_event,
        )

    fallback_kind = str(getattr(read_path, "CHANGE_EVENT_KIND", "change-event"))
    fallback_prefix = str(
        getattr(read_path, "CHANGE_EVENT_TAG_PREFIX", "fleet_path:feedback-change-event-")
    )

    def fallback_predicate(memory: Any) -> bool:
        norm_prefix = unicodedata.normalize("NFC", fallback_prefix)
        if memory is None:
            return False
        if isinstance(memory, Mapping):
            raw_tags = memory.get("tags")
        else:
            attr = getattr(memory, "tags", None)
            raw_tags = attr() if callable(attr) else attr
        if (
            raw_tags is None
            or isinstance(raw_tags, (str, bytes, bytearray, Mapping))
            or not isinstance(raw_tags, Iterable)
        ):
            return False
        for tag in raw_tags:
            if not isinstance(tag, str):
                continue
            norm_tag = unicodedata.normalize("NFC", tag)
            if not norm_tag.startswith(norm_prefix):
                continue
            if ".." in norm_tag or "\\" in norm_tag or "\x00" in norm_tag:
                continue
            return True
        return False

    resolved_predicate: Callable[[Any], bool] = getattr(
        read_path, "is_change_event", fallback_predicate
    )
    return fallback_kind, fallback_prefix, resolved_predicate


CHANGE_EVENT_KIND, CHANGE_EVENT_TAG_PREFIX, is_change_event = _load_searchable()


CONTRACT = "memfw-http/2"
MAX_QUERY_CHARS = 512
MAX_LIMIT = 50
MAX_TERMS = 16
_TERM = re.compile(r"\w+", re.UNICODE)
_CJK_CHAR = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_CJK_SPLIT = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+)")
MAX_SUMMARY_CHARS = 500
INTERNAL_MESSAGE = "internal error"
ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    413: "too_large",
    500: "internal",
}


class ServiceError(Exception):
    """An error with an HTTP status and a stable contract error code."""

    def __init__(self, status: int, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code or ERROR_CODES.get(status, ERROR_CODES[500])
        self.message = message


def bad_request(message: str) -> ServiceError:
    return ServiceError(400, message)


def internal_error() -> ServiceError:
    return ServiceError(500, INTERNAL_MESSAGE)


# ---------------------------------------------------------------------------
# SQLite helpers
# ---------------------------------------------------------------------------


def _has_active_sqlite_sidecar(path: Path) -> bool:
    for suffix in ("-wal", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        try:
            if sidecar.is_symlink() or (sidecar.exists() and sidecar.stat().st_size > 0):
                return True
        except OSError:
            return True
    return False


def _connect_index(root: Path, *, immutable: bool = False) -> sqlite3.Connection:
    path = root / "index.sqlite3"
    if immutable:
        if path.is_symlink() or not path.is_file() or _has_active_sqlite_sidecar(path):
            raise FileNotFoundError(path)
        uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
    else:
        uri = f"file:{quote(str(path), safe='/')}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


#: Stdlib mirror of ``memfw.index._INDEX_SCHEMA_VERSION`` and ``_INDEX_TABLES``.
#: ``tests/test_fix_service_index_stale.py`` checks the two stay equal.
INDEX_SCHEMA_VERSION = 2
INDEX_TABLES = frozenset({"memory_rows", "memory_temporal", "memory_access", "memory_fts"})
INDEX_STALE = "index_stale"


def _index_is_current(connection: sqlite3.Connection) -> bool:
    """Read-only twin of ``MemoryIndex.schema_is_current``.

    An index from an earlier schema generation lacks the temporal or tenant
    projection; reading it would silently drop filtering or return nothing.
    The service never rebuilds it. Any SQLite error reads as stale.
    """

    try:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        names = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
            )
        }
    except (sqlite3.Error, TypeError, ValueError):
        return False
    return version == INDEX_SCHEMA_VERSION and INDEX_TABLES <= names


def has_table(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


# ---------------------------------------------------------------------------
# Vault document helpers
# ---------------------------------------------------------------------------


def _metadata_from_text(raw: str) -> dict[str, Any]:
    if not raw.startswith("---\n"):
        return {}
    try:
        _, header, _ = raw.split("---\n", 2)
        parsed = yaml.safe_load(header)
    except (ValueError, yaml.YAMLError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


class _DuplicateKey(ValueError):
    pass


class _UniqueKeyLoader(yaml.SafeLoader):
    """``SafeLoader`` that refuses a duplicate key at any depth, as core does."""


def _unique_mapping(
    loader: yaml.SafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise _DuplicateKey(f"duplicate frontmatter key: {key}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


def header_is_mapping(raw: str) -> bool:
    """True when ``raw`` opens with a frontmatter block that parses to a mapping.

    Anything else (no frontmatter, CRLF line ends, a YAML error, a duplicate
    key, a list or a scalar) means the privacy of the file cannot be read: an
    exit with a clearance treats it as ``unknown`` and never returns it (MM0).
    A duplicate ``privacy:`` or ``sensitivity:`` would otherwise be read
    last-wins by plain ``safe_load``; core refuses such a file outright.
    """

    if not raw.startswith("---\n"):
        return False
    try:
        _, header, _ = raw.split("---\n", 2)
        parsed = yaml.load(header, Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
    except (ValueError, yaml.YAMLError):
        return False
    return isinstance(parsed, dict)


def _legacy_metadata_privacy(raw: str, metadata: dict[str, Any], legacy: str) -> str:
    """The level of one memory file's text, ``unknown`` when its header is unreadable."""

    if not header_is_mapping(raw):
        return "unknown"
    return str(read_path.metadata_level(metadata, legacy))


metadata_privacy = _legacy_metadata_privacy


def _open_regular_markdown(path: str, flags: int) -> int:
    """Open an authoritative file without following links or blocking on a FIFO."""

    candidate = Path(path)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    flags |= nofollow | nonblock
    expected: os.stat_result | None = None
    if nofollow and os.open in os.supports_dir_fd:
        parent = os.open(
            candidate.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow | nonblock
        )
        try:
            descriptor = os.open(candidate.name, flags, dir_fd=parent)
        finally:
            os.close(parent)
    else:
        expected = candidate.lstat()
        if not stat.S_ISREG(expected.st_mode) or candidate.parent.is_symlink():
            raise OSError("not an authoritative Markdown file")
        descriptor = os.open(candidate, flags)

    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or (
            expected is not None and not os.path.samestat(expected, opened)
        ):
            raise OSError("not an authoritative Markdown file")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def read_metadata(path: Path) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8", opener=_open_regular_markdown) as stream:
            return _metadata_from_text(stream.read())
    except (OSError, UnicodeDecodeError):
        return {}


def iso_string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def optional_text(value: Any) -> str | None:
    text = iso_string(value)
    return text or None


def recorded_at_text(metadata: dict[str, Any]) -> str | None:
    """When memfw wrote the record (server clock), for the result payload.

    Files from before ``recorded_at`` existed report ``created_at``: memfw
    stamped that from the same clock at write time. Neither present is None.
    An aware instant is reported in UTC as ``isoformat`` writes it, the same
    text MCP gives for the parsed document.
    """
    text = optional_text(metadata.get("recorded_at")) or optional_text(metadata.get("created_at"))
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return text
    return parsed.astimezone(UTC).isoformat()


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def _tags_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _collapsed(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit]


def _same_instant(left: Any, right: Any) -> bool:
    """Reader-side instant compare. Supersession ids are not parsed as times."""
    if left == right:
        return True
    if left in (None, "") or right in (None, ""):
        return False
    try:
        left_stamp = (
            left
            if isinstance(left, datetime)
            else datetime.fromisoformat(str(left).replace("Z", "+00:00"))
        )
        right_stamp = (
            right
            if isinstance(right, datetime)
            else datetime.fromisoformat(str(right).replace("Z", "+00:00"))
        )
    except (TypeError, ValueError):
        return False
    return left_stamp == right_stamp


def fold_temporal_aliases(data: dict[str, Any], *, strict: bool = True) -> dict[str, Any]:
    """Stdlib copy of the alias fold. This module does not import memfw for it."""
    folded = dict(data)
    specs = (
        ("valid_until", "valid_to", "instant"),
        ("superseded", "superseded_by", "exact"),
    )
    for alias, canonical, kind in specs:
        if alias not in folded:
            continue
        alias_value = folded.pop(alias)
        if canonical not in folded:
            folded[canonical] = alias_value
            continue
        current = folded[canonical]
        same = _same_instant(current, alias_value) if kind == "instant" else current == alias_value
        if same:
            continue
        if strict:
            raise ValueError(f"{alias} conflicts with {canonical}")
    return folded


class _StandaloneVaultLoader(yaml.SafeLoader):
    """The vault's duplicate-key policy for standalone deployments."""

    def construct_mapping(
        self,
        node: yaml.nodes.MappingNode,
        deep: bool = False,
    ) -> dict[Any, Any]:
        return _standalone_unique_mapping(self, node, deep)


def _standalone_unique_mapping(
    loader: yaml.SafeLoader,
    node: yaml.nodes.MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    if not isinstance(node, yaml.nodes.MappingNode):
        raise ValueError("expected a YAML mapping")
    # Match the wheel reader: construct a merge source from its mapping pairs
    # independently of the value PyYAML constructs for its tag.
    cache: dict[Any, dict[Any, Any] | None] = vars(loader).setdefault("_vault_mapping_cache", {})
    if node in cache:
        result = cache[node]
        if result is None:
            raise ValueError("recursive YAML merge")
        return result
    cache[node] = None
    defaults: dict[Any, Any] | None = None
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        if key_node.tag == "tag:yaml.org,2002:merge":
            if defaults is not None:
                raise ValueError("duplicate YAML key")
            defaults = {}
            bases = (
                value_node.value
                if isinstance(value_node, yaml.nodes.SequenceNode)
                else [value_node]
            )
            for base in reversed(bases):
                if not isinstance(base, yaml.nodes.MappingNode):
                    raise ValueError("expected a YAML mapping to merge")
                defaults.update(loader.construct_mapping(base, deep=deep))
            continue
        # PyYAML treats the YAML 1.1 value key (=) as a string in mappings.
        key = (
            key_node.value
            if key_node.tag == "tag:yaml.org,2002:value"
            else loader.construct_object(key_node, deep=deep)
        )
        if key in mapping:
            raise ValueError("duplicate YAML key")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    result = mapping if defaults is None else defaults | mapping
    cache[node] = result
    return result


_StandaloneVaultLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _standalone_unique_mapping,
)


def _standalone_replaced_away(after: os.stat_result, path: Path, opened: os.stat_result) -> bool:
    """True only when ``path`` was replaced out from under this open fd.

    The same rule as ``memfw.ports.vault_yaml_io._replaced_away``. This module
    cannot import that package: the HTTP service runs from a copied file.
    """

    if after.st_nlink != 0:
        return False
    try:
        current = os.lstat(path)
    except OSError:
        return False
    return (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)


def _standalone_vault_config(root: Path) -> Mapping[str, Any] | None:
    """Read configuration in the three-file HTTP deployment without importing memfw."""

    # The standalone deployment has no core package. Keep its byte limit and
    # no-follow policy aligned with memfw.core.vault_yaml.
    limit = 1_048_576
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    error = ServiceError(500, "config_error", code="config_error")
    try:
        fd = os.open(root / "vault.yaml", flags)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        raise error from None
    with os.fdopen(fd, "rb") as stream:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise error
            raw = stream.read(limit + 1)
            after = os.fstat(fd)
            # os.replace drops nlink to 0 and updates ctime. A same-inode
            # rewrite, including one that restores mtime, stays a mismatch.
            same_snapshot = (
                after.st_dev == info.st_dev
                and after.st_ino == info.st_ino
                and after.st_mode == info.st_mode
                and after.st_size == info.st_size
                and after.st_mtime_ns == info.st_mtime_ns
                and len(raw) == info.st_size
            )
            if same_snapshot and after.st_ctime_ns != info.st_ctime_ns:
                same_snapshot = _standalone_replaced_away(after, root / "vault.yaml", info)
            if len(raw) > limit or not same_snapshot:
                raise error
        except OSError:
            raise error from None
    try:
        parsed = yaml.load(raw.decode("utf-8"), Loader=_StandaloneVaultLoader)
    except Exception:
        # Safe constructors can raise e.g. KeyError for malformed explicit tags.
        raise error from None
    if parsed is not None and not isinstance(parsed, dict):
        raise error
    return parsed or {}


def _read_vault_config(root: Path) -> Mapping[str, Any] | None:
    try:
        from memfw.core.vault_yaml import VaultYamlReadError, read_vault_yaml
    except ModuleNotFoundError as exc:
        reader_modules = {"memfw", "memfw.core", "memfw.core.vault_yaml"}
        if exc.name is None:
            # Source-only finders can report the absent module only in the message.
            missing = str(exc) in reader_modules | {
                f"No module named '{name}'" for name in reader_modules
            }
        else:
            missing = exc.name in reader_modules
        if not missing:
            raise
        return _standalone_vault_config(root)

    try:
        snapshot = read_vault_yaml(root)
        config = snapshot.checked_config()
        return None if snapshot.generation is None else (config or {})
    except VaultYamlReadError:
        raise ServiceError(500, "config_error", code="config_error") from None


def _legacy_vault_legacy_privacy(root: Path) -> str:
    """``legacy_privacy_default`` from the current bounded vault configuration."""

    return str(read_path.legacy_default_from_config(_read_vault_config(root)))


vault_legacy_privacy = _legacy_vault_legacy_privacy


def checked_clearance(clearance: Any) -> frozenset[str] | None:
    """A clearance argument: ``None`` (no filtering), a parsed set, or text to parse."""

    if clearance is None or isinstance(clearance, frozenset):
        return clearance
    parsed: frozenset[str] | None = read_path.parse_clearance(clearance)
    return parsed


def _search_unified(config: Mapping[str, Any] | None) -> bool:
    """Vault privacy switch. A standalone HTTP copy without ``memfw`` stays off."""

    try:
        from memfw.ports.privacy import ConfigFlagError, config_flag
    except ImportError:
        return False
    try:
        return config_flag(config, "privacy", "missing_default_unified", default=True)
    except ConfigFlagError as exc:
        raise ServiceError(500, "config_error", code="config_error") from exc


def _fts_privacy(text: str, metadata: dict[str, Any], legacy: str, *, unified: bool) -> str:
    """MM0 level, with malformed privacy read as ``local-private`` when unified."""

    classified = metadata_privacy(text, metadata, legacy)
    if not unified:
        return classified
    try:
        from memfw.ports.privacy import malformed_privacy, unified_read_level
    except ImportError:
        return classified
    present = "privacy" in metadata
    raw = metadata.get("privacy") if present else None
    if not malformed_privacy(raw, present=present):
        return classified
    tags = metadata.get("tags")
    return str(
        unified_read_level(
            raw,
            tags if isinstance(tags, list) else (),
            present=True,
            legacy=legacy,
            sensitivity=metadata.get("sensitivity"),
            unified=True,
        )
    )


def document_payload(
    root: Path, identifier: str, *, legacy_privacy: str | None = None, unified: bool = False
) -> dict[str, Any] | None:
    """Read one memory document's authoritative Markdown for the result payload.

    ``privacy`` is the level an exit filters on (MM0): the strictest of the
    ``privacy`` field (missing → ``legacy_privacy``, else the vault's
    ``legacy_privacy_default``) and the ``privacy:``/``sensitivity:`` tags.
    It is for filtering only; no result carries it.
    """
    if not identifier or "/" in identifier or ".." in identifier or "\\" in identifier:
        return None
    path = root / "memories" / f"{identifier}.md"
    try:
        with open(path, "rb", opener=_open_regular_markdown) as stream:
            raw = stream.read()
    except OSError:
        return None
    text = raw.decode("utf-8", errors="replace")
    metadata = fold_temporal_aliases(_metadata_from_text(text), strict=False)
    return _document_payload_from_metadata(
        raw,
        metadata,
        _fts_privacy(
            text,
            metadata,
            legacy_privacy if legacy_privacy is not None else vault_legacy_privacy(root),
            unified=unified,
        ),
    )


def _document_payload_from_metadata(
    raw: bytes,
    metadata: dict[str, Any],
    privacy: str,
) -> dict[str, Any]:
    return {
        "tenant": str(metadata.get("tenant") or ""),
        "related": _string_list(metadata.get("related")),
        "tags": _tags_list(metadata.get("tags")),
        "valid_from": iso_string(metadata.get("valid_from")),
        "valid_to": iso_string(metadata.get("valid_to")),
        "superseded_by": iso_string(metadata.get("superseded_by")),
        # Read by MCP. HTTP ``/search`` gains it with memfw-http/3 (roadmap R6);
        # ``memfw-http/2`` result keys are fixed by the contract fixtures.
        "recorded_at": recorded_at_text(metadata),
        "content_hash": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "provenance": str(metadata.get("provenance") or ""),
        "version": metadata.get("version"),
        "privacy": privacy,
    }


def _file_signature(info: os.stat_result) -> _FileSignature:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _index_generation(base: Path) -> _IndexGeneration:
    def signature(name: str) -> _FileSignature | None:
        try:
            return _file_signature((base / name).stat())
        except OSError:
            return None

    return signature("index.sqlite3"), signature("index.sqlite3-wal")


def cjk_file_signature(
    base: Path,
    identifier: str,
    *,
    directory_fd: int | None = None,
) -> _FileSignature | None:
    """Check readability and pin a regular Markdown revision without parsing it."""
    if not identifier or "/" in identifier or ".." in identifier or "\\" in identifier:
        return None
    name = f"{identifier}.md"
    try:
        if directory_fd is None:
            fd = _open_regular_markdown(str(base / "memories" / name), os.O_RDONLY)
        else:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        try:
            info = os.fstat(fd)
            return _file_signature(info) if stat.S_ISREG(info.st_mode) else None
        finally:
            os.close(fd)
    except OSError:
        return None


def _open_cjk_directory(base: Path) -> int | None:
    if not getattr(os, "O_NOFOLLOW", 0) or os.open not in os.supports_dir_fd:
        return None  # The regular Markdown opener supplies the portable fallback.
    return os.open(base / "memories", os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY | os.O_NONBLOCK)


# LibYAML is optional. Both loaders use the same SafeLoader constructors and
# reject duplicate keys before reading a document's privacy.
try:
    from yaml import CSafeLoader as _CjkSafeLoader
except ImportError:
    from yaml import SafeLoader as _CjkSafeLoader  # type: ignore[assignment]


class _CjkUniqueKeyLoader(_CjkSafeLoader):
    pass


_CjkUniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


@lru_cache(maxsize=4096)
def _cached_cjk_document_payload(
    base: Path,
    identifier: str,
    legacy_privacy: str,
    key: CjkShortDocumentKey,
    unified: bool = False,
) -> dict[str, Any]:
    path = base / "memories" / f"{identifier}.md"
    with open(path, "rb", opener=_open_regular_markdown) as stream:
        raw = stream.read(_CJK_CACHEABLE_FILE_BYTES + 1)
        if _file_signature(os.fstat(stream.fileno())) != key[1]:
            raise OSError("Markdown revision changed while reading")
    text = raw.decode("utf-8", errors="replace")
    metadata = None
    if text.startswith("---\n"):
        try:
            _, header, _ = text.split("---\n", 2)
            metadata = yaml.load(header, Loader=_CjkUniqueKeyLoader)  # noqa: S506 - SafeLoader
        except (TypeError, ValueError, yaml.YAMLError):
            pass
    if isinstance(metadata, dict):
        metadata = fold_temporal_aliases(metadata, strict=False)
        privacy = _fts_privacy(text, metadata, legacy_privacy, unified=unified)
    else:
        # Preserve the legacy payload for a caller that has no clearance filter.
        metadata = fold_temporal_aliases(_metadata_from_text(text), strict=False)
        privacy = "unknown"
    return _document_payload_from_metadata(raw, metadata, privacy)


def _catalog_admission_enabled() -> bool:
    return os.environ.get("MEMFW_CATALOG_ADMIT_FTS") == "1"


def _load_catalog_tombstones(
    *,
    strict_readonly: bool = False,
    diagnostic: bool = False,
) -> dict[str, Any]:
    database = os.environ.get("MEMFW_CATALOG_DB")
    if not database:
        return {}
    from ..core.catalog_admit import active_tombstones

    if diagnostic:
        return active_tombstones(database, diagnostic=True)
    return (
        active_tombstones(database, strict_readonly=True)
        if strict_readonly
        else active_tombstones(database)
    )


def catalog_tombstoned_refs(*, strict_readonly: bool = True) -> frozenset[str] | None:
    """Refs FTS catalog admission rejects as tombstoned; ``None`` when admission is off.

    The same switch (``MEMFW_CATALOG_ADMIT_FTS``) and the same tombstone read as
    ``search_vault`` (r22 I2), so the CLI usage summary reaches the verdict
    search reaches. Any read or validation error propagates: the caller cannot
    confirm visibility and must omit memory ids (fail closed).
    """

    if not _catalog_admission_enabled():
        return None
    return frozenset(_load_catalog_tombstones(strict_readonly=strict_readonly))


def _catalog_admit_document(
    root: Path,
    identifier: str,
    *,
    tenant: str,
    clearance: frozenset[str] | None,
    legacy_privacy: str,
    tombstones: dict[str, Any],
) -> bool:
    """Admit one authoritative Markdown document through catalog-v1.

    The opt-in path never turns a missing or malformed file into empty metadata:
    absence, decoding failures and unreadable frontmatter are all rejected. The
    effective MM0 privacy is resolved before constructing the contract record so
    legacy defaults and strict ``privacy:*`` labels retain their old meaning.
    """

    if not identifier or "/" in identifier or ".." in identifier or "\\" in identifier:
        return False
    try:
        with open(
            root / "memories" / f"{identifier}.md", encoding="utf-8", opener=_open_regular_markdown
        ) as stream:
            text = stream.read()
    except (OSError, UnicodeDecodeError):
        return False
    if not header_is_mapping(text):
        return False
    try:
        metadata = fold_temporal_aliases(_metadata_from_text(text), strict=False)
        from memfw_catalog_contract import admit

        from ..core.catalog_admit import compat_profile, object_record_from_metadata

        # fix070r3 C1 (catalog-v1 §4, Leo 2026-11-26 "Tag class matching"):
        # MM0 resolves only the fields and the legacy default; every
        # privacy:/sensitivity: tag is classified by the contract alone.
        raw_tags = metadata.get("tags")
        mm0_metadata = (
            {
                **metadata,
                "tags": [
                    tag
                    for tag in raw_tags
                    if not str(tag).lower().startswith(("privacy:", "sensitivity:"))
                ],
            }
            if isinstance(raw_tags, list)
            else metadata
        )
        privacy = _fts_privacy(
            text,
            mm0_metadata,
            legacy_privacy,
            unified=_search_unified(_read_vault_config(root)),
        )

        verdict = admit(
            object_record_from_metadata(
                identifier,
                metadata,
                legacy_privacy=legacy_privacy,
                effective_privacy=privacy,
                tags_left_to_contract=True,
                tombstone=tombstones.get(f"mem:{identifier}"),
            ),
            compat_profile(
                tenant=tenant,
                clearance=clearance,
                include_history=True,
                check_privacy=clearance is not None,
            ),
        )
    except (ImportError, TypeError, ValueError, UnicodeError, OverflowError):
        return False
    kept = verdict.kept
    return kept if isinstance(kept, bool) else False


def _legacy_visible_related(
    root: Path,
    related: list[str],
    *,
    tenant: str,
    clearance: frozenset[str] | None,
    legacy_privacy: str,
    cache: dict[str, bool] | None = None,
    tombstones: dict[str, Any] | None = None,
) -> list[str]:
    """``related`` ids a caller with ``clearance`` may learn about (MM0).

    The default is the unchanged legacy path. With catalog admission enabled,
    every target must be readable and admitted, even when no privacy clearance
    was requested; a configured catalog read failure withholds the whole list.
    """

    catalog_enabled = _catalog_admission_enabled()
    if not catalog_enabled and clearance is None:
        return related
    if catalog_enabled and tombstones is None:
        try:
            tombstones = _load_catalog_tombstones()
        except (
            ImportError,
            OSError,
            RuntimeError,
            sqlite3.Error,
            TypeError,
            ValueError,
            UnicodeError,
        ):
            return []
    seen = cache if cache is not None else {}
    kept: list[str] = []
    for identifier in related:
        if identifier not in seen:
            if catalog_enabled:
                seen[identifier] = _catalog_admit_document(
                    root,
                    identifier,
                    tenant=tenant,
                    clearance=clearance,
                    legacy_privacy=legacy_privacy,
                    tombstones=tombstones or {},
                )
            else:
                payload = document_payload(root, identifier, legacy_privacy=legacy_privacy)
                seen[identifier] = (
                    payload is not None
                    and payload["tenant"] == tenant
                    and bool(read_path.admits(clearance, payload["privacy"]))
                )
        if seen[identifier]:
            kept.append(identifier)
    return kept


visible_related = _legacy_visible_related


# ---------------------------------------------------------------------------
# /search
# ---------------------------------------------------------------------------


def _choose_terms(tokens: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for token in tokens:
        key = token.casefold()
        if len(token) < 2 or key in seen:
            continue
        seen.add(key)
        out.append(token)
        if len(out) == MAX_TERMS:
            break
    return out


def _fts_terms(query: str) -> list[str]:
    """Stdlib copy of the trigram rules in ``memfw.index.fts_terms.query_terms``."""

    return _choose_terms(_TERM.findall(query))


def has_cjk(text: str) -> bool:
    """Return whether the query contains a CJK run."""

    return _CJK_CHAR.search(text) is not None


def cjk_id_admission(
    query: str,
    admission: CjkShortAdmission | None,
) -> Callable[[str], bool] | None:
    """Adapt caller admission for CJK providers with their own tokenizer."""
    if admission is None or not has_cjk(query):
        return None

    def keep(identifier: str) -> bool:
        return admission(identifier, False, None)

    return keep


def _needs_shared_terms(query: str, tokenizer: str) -> bool:
    return tokenizer == "unicode61" or (tokenizer == "trigram" and has_cjk(query))


def _shared_query_terms(tokenizer: str = "unicode61") -> tuple[Any, str | None]:
    """The shared term builder, or ``None`` and why it is unavailable."""

    prefix = (
        "unicode61 query terms unavailable"
        if tokenizer == "unicode61"
        else "trigram CJK query terms unavailable"
    )
    try:
        from memfw.index.fts_terms import jieba_segmenter, query_terms
    except ImportError:
        return None, f"{prefix}: memfw is not importable; regex terms used"
    try:
        jieba_segmenter()
    except (ImportError, RuntimeError):
        return None, f"{prefix}: jieba is not installed; regex terms used"
    return query_terms, None


def _resolve_query_terms(query: str, tokenizer: str = "trigram") -> tuple[list[str], str | None]:
    """Resolve terms once and report degradation if the shared segmenter is unavailable."""

    if _needs_shared_terms(query, tokenizer):
        builder, note = _shared_query_terms(tokenizer)
        if builder is not None:
            try:
                if tokenizer == "unicode61":
                    terms: list[str] = builder(query, tokenizer)
                    return terms, None
                from memfw.index.fts_terms import stock_trigram_cjk_terms

                pieces = _CJK_SPLIT.split(query)
                runs = tuple(piece for piece in pieces if has_cjk(piece))
                cold_terms = stock_trigram_cjk_terms(runs)
                segmented = iter(cold_terms) if cold_terms is not None else None
                tokens: list[str] = []
                for piece in pieces:
                    if not piece:
                        continue
                    if has_cjk(piece):
                        terms = (
                            next(segmented)
                            if segmented is not None
                            else builder(piece, "unicode61")
                        )
                        tokens.extend(terms)
                    else:
                        tokens.extend(_TERM.findall(piece))
                return _choose_terms(tokens), None
            except (ImportError, RuntimeError):
                prefix = (
                    "unicode61 query terms unavailable"
                    if tokenizer == "unicode61"
                    else "trigram CJK query terms unavailable"
                )
                return _fts_terms(query), f"{prefix}: jieba is not installed; regex terms used"
        return _fts_terms(query), note
    return _fts_terms(query), None


def fts_query_terms(query: str, tokenizer: str = "trigram") -> list[str]:
    """Terms for an index built with ``tokenizer``.

    A non-CJK query on a trigram index keeps the stdlib path and needs no
    ``memfw`` or ``jieba`` import. A unicode61 index, or a trigram query that
    contains CJK characters, delegates to ``memfw.index.fts_terms.query_terms``,
    the same function the library search uses. When that is unavailable the
    regex terms are used and ``search_vault`` reports it in ``errors`` with
    ``degraded`` true.
    """

    terms, _note = _resolve_query_terms(query, tokenizer)
    return terms


def fts_query(query: str, tokenizer: str = "trigram") -> str | None:
    """Quote each term and join them with OR. ``None`` means there is no term."""

    return quoted_or(fts_query_terms(query, tokenizer))


def quoted_or(terms: list[str]) -> str | None:
    if not terms:
        return None
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)


def _split_short_terms(terms: list[str], tokenizer: str = "trigram") -> tuple[list[str], list[str]]:
    """Stdlib copy of ``memfw.index.fts_terms.split_short_terms``.

    A trigram index cannot match a term shorter than three code points, so
    such terms go to the short list. A unicode61 index keeps every term.
    """

    if tokenizer != "trigram":
        return list(terms), []
    return [term for term in terms if len(term) >= 3], [
        term for term in terms if len(term) < 3 and _useful_short_term(term)
    ]


#: Stdlib copy of ``memfw.index.fts_terms.SHORT_STOPWORDS``: common English
#: two-letter words, skipped as short terms when lowercase.
_SHORT_STOPWORDS = frozenset(
    {
        "am",
        "an",
        "as",
        "at",
        "be",
        "by",
        "do",
        "he",
        "if",
        "in",
        "is",
        "it",
        "me",
        "my",
        "no",
        "of",
        "on",
        "or",
        "so",
        "to",
        "up",
        "us",
        "we",
    }
)


def _useful_short_term(term: str) -> bool:
    """Keep CJK and other non-ASCII terms, acronyms (``AI``, ``Q3``) and any
    ASCII term that is not a lowercase English stopword."""

    if not term.isascii():
        return True
    if term.isupper() or any(character.isdigit() for character in term):
        return True
    return term.casefold() not in _SHORT_STOPWORDS


def _short_terms_clause(columns: list[str], terms: list[str]) -> tuple[str, list[str]]:
    """Stdlib copy of ``memfw.index.fts_terms.short_terms_clause``.

    ``columns`` are trusted identifiers chosen here, never user input.
    """

    parts: list[str] = []
    params: list[str] = []
    for term in terms:
        for column in columns:
            parts.append(f"instr(lower({column}), lower(?)) > 0")
            params.append(term)
    if not parts:
        return "0", []
    return "(" + " OR ".join(parts) + ")", params


def _index_tokenizer(connection: sqlite3.Connection) -> str:
    """``trigram`` or ``unicode61``, read from the ``memory_fts`` schema."""

    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_fts'"
    ).fetchone()
    if row is None or row[0] is None:
        return "trigram"
    return "trigram" if "trigram" in str(row[0]).lower() else "unicode61"


def unsupported_query(text: str) -> bool:
    """True for NUL or a lone surrogate, both of which used to become 500."""
    if "\x00" in text:
        return True
    return any(0xD800 <= ord(character) <= 0xDFFF for character in text)


def normalise_as_of(value: Any) -> str:
    if not isinstance(value, str):
        raise bad_request("as_of must be an ISO-8601 timestamp")
    raw = value.strip()
    if not raw:
        raise bad_request("as_of must be an ISO-8601 timestamp")
    text = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise bad_request("as_of must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def _temporal_clause(
    connection: sqlite3.Connection, include_history: bool, as_of: str | None
) -> tuple[str, list[Any]]:
    if include_history or not has_table(connection, "memory_temporal"):
        return "", []
    if as_of is not None:
        return (
            "EXISTS (SELECT 1 FROM memory_temporal t WHERE t.id = r.id "
            "AND (CASE WHEN t.valid_from != '' THEN t.valid_from ELSE r.created_at END) <= ? "
            "AND (t.valid_to = '' OR t.valid_to > ?))",
            [as_of, as_of],
        )
    return (
        "NOT EXISTS (SELECT 1 FROM memory_temporal t WHERE t.id = r.id "
        "AND (t.valid_to != '' OR t.superseded_by != ''))",
        [],
    )


_ROW_COLUMNS = (
    "r.id AS id, r.title AS title, r.summary AS summary, "
    "r.search_body AS search_body, r.source AS source, r.tier AS tier, "
    "r.layer AS layer, r.provenance AS provenance, r.version AS version"
)
_SUBSTRING_COLUMNS = ["r.title", "r.search_body", "r.summary", "r.tags"]
_SHORT_BM25_K1 = 1.2
_SHORT_BM25_B = 0.75


def _rank_short_rows(
    rows: list[sqlite3.Row],
    short_terms: list[str],
    corpus_size: int,
    corpus_avg_length: float = 0.0,
) -> list[dict[str, Any]]:
    """Rank short-term substring hits with IDF-weighted bounded BM25.

    Each matched short term contributes ``idf(t) * (1 + tf / (tf + dl_norm))``
    (in ``(idf(t), 2 * idf(t))``) with ``k1 = 1.2`` and ``b = 0.75`` (matching
    ``BM25Scorer``). In a two-term query the ``+ 1`` presence floor ensures a
    match on both terms ranks above a match on one when the additional term's
    IDF is at least the shared term's. TF and length normalization still
    differentiate rows that match the same term set.
    Ordering is descending by score with ``id`` ascending as tie-breaker.
    """

    if not rows:
        return []
    lowered_terms = [term.lower() for term in short_terms]
    lengths: list[int] = []
    all_tfs: list[list[int]] = []
    for row in rows:
        fields = (
            str(row["title"] or "").lower(),
            str(row["search_body"] or "").lower(),
            str(row["summary"] or "").lower(),
            str(row["tags"] or "").lower(),
        )
        lengths.append(max(1, sum(len(field) for field in fields)))
        all_tfs.append([sum(field.count(term) for field in fields) for term in lowered_terms])

    n_docs = max(corpus_size, len(rows))
    avg_length = corpus_avg_length if corpus_avg_length >= 1.0 else sum(lengths) / len(lengths)
    dfs = [sum(1 for tfs in all_tfs if tfs[idx] > 0) for idx in range(len(lowered_terms))]
    idfs = [math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5)) if df > 0 else 0.0 for df in dfs]

    scored: list[tuple[float, str, dict[str, Any]]] = []
    for row, length, tfs in zip(rows, lengths, all_tfs, strict=True):
        dl_norm = _SHORT_BM25_K1 * (1.0 - _SHORT_BM25_B + _SHORT_BM25_B * (length / avg_length))
        bm25 = 0.0
        for tf, idf in zip(tfs, idfs, strict=True):
            if tf > 0 and idf > 0.0:
                bm25 += idf * (1.0 + tf / (tf + dl_norm))
        item = dict(row)
        item["short_score"] = bm25
        scored.append((bm25, str(row["id"]), item))

    scored.sort(key=lambda entry: (-entry[0], entry[1]))
    return [entry[2] for entry in scored]


def _admitted_fts_hits(
    connection: sqlite3.Connection,
    match: str,
    admitted: dict[str, sqlite3.Row],
    tokenizer: str,
) -> list[dict[str, Any]]:
    # FTS5 uses table-wide statistics. Reuse the real table only when its
    # entire corpus is admitted. Otherwise score against a filtered copy.
    sql = (
        "SELECT id, bm25(memory_fts) AS raw_score FROM memory_fts "
        "WHERE memory_fts MATCH ? ORDER BY raw_score, id"
    )

    def ranked(corpus: sqlite3.Connection) -> list[dict[str, Any]]:
        cursor = _fts_cursor(corpus, sql, match, lambda expression: [expression])
        return [
            {**admitted[identifier], "raw_score": raw_score}
            for identifier, raw_score in cursor.fetchall()
        ]

    indexed_ids = {row[0] for row in connection.execute("SELECT id FROM memory_fts")}
    if indexed_ids <= admitted.keys():
        return ranked(connection)

    projections = connection.execute("SELECT id, title, body, summary, tags FROM memory_fts")
    corpus = sqlite3.connect(":memory:")
    try:
        corpus.execute(
            "CREATE VIRTUAL TABLE memory_fts USING fts5("
            f"id UNINDEXED, title, body, summary, tags, tokenize='{tokenizer}')"
        )
        corpus.executemany(
            "INSERT INTO memory_fts (id, title, body, summary, tags) VALUES (?, ?, ?, ?, ?)",
            (row for row in projections if row["id"] in admitted),
        )
        return ranked(corpus)
    finally:
        corpus.close()


def _search_cjk_short(
    connection: sqlite3.Connection,
    *,
    long_terms: list[str],
    short_terms: list[str],
    filters: list[str],
    filter_params: list[Any],
    admit_payload: Callable[[str, bool], dict[str, Any] | None],
    track_matches: bool,
    tokenizer: str,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    clause, clause_params = _short_terms_clause(_SUBSTRING_COLUMNS, short_terms)
    sql = (
        f"SELECT {_ROW_COLUMNS}, r.tags AS tags, NULL AS raw_score, {clause} AS short_match, "
        "LENGTH(COALESCE(r.title, '')) + LENGTH(COALESCE(r.search_body, '')) "
        "+ LENGTH(COALESCE(r.summary, '')) + LENGTH(COALESCE(r.tags, '')) AS char_length "
        "FROM memory_rows r JOIN memory_access a ON a.id = r.id WHERE " + " AND ".join(filters)
    )
    match = quoted_or(long_terms)
    long_match_ids: set[str] = set()
    if match and track_matches:
        cursor = _fts_cursor(
            connection,
            "SELECT id FROM memory_fts WHERE memory_fts MATCH ?",
            match,
            lambda expression: [expression],
        )
        long_match_ids.update(str(row["id"]) for row in cursor.fetchall())

    admitted: dict[str, sqlite3.Row] = {}
    payloads: dict[str, dict[str, Any]] = {}
    short_rows: list[sqlite3.Row] = []
    total_length = 0
    corpus_size = 0
    for row in connection.execute(sql, [*clause_params, *filter_params]):
        identifier = str(row["id"])
        matches = bool(row["short_match"]) or identifier in long_match_ids
        payload = admit_payload(identifier, matches)
        if payload is None:
            continue
        corpus_size += 1
        total_length += row["char_length"]
        if long_terms:
            admitted[identifier] = row
        if row["short_match"]:
            short_rows.append(row)
        if long_terms or row["short_match"]:
            payloads[identifier] = payload
    if not corpus_size:
        return [], payloads

    fts_rows = _admitted_fts_hits(connection, match, admitted, tokenizer) if match else []
    fts_ids = {row["id"] for row in fts_rows}
    # FTS hits still count toward a short term's document frequency.
    ranked_short = _rank_short_rows(
        short_rows, short_terms, corpus_size, total_length / corpus_size
    )
    return [*fts_rows, *(row for row in ranked_short if row["id"] not in fts_ids)], payloads


def _row_filters(
    *, source: str, tenant: str, temporal_sql: str, temporal_params: list[Any]
) -> tuple[list[str], list[Any]]:
    where = ["a.tenant = ?"]
    params: list[Any] = [tenant]
    if source:
        where.append("r.source = ?")
        params.append(source)
    if temporal_sql:
        where.append(temporal_sql)
        params.extend(temporal_params)
    return where, params


def _search_batch(
    connection: sqlite3.Connection,
    *,
    needle: str,
    source: str,
    tenant: str,
    temporal_sql: str,
    temporal_params: list[Any],
    limit: int,
    offset: int,
    tokenizer: str = "trigram",
    resolved_terms: list[str] | None = None,
) -> list[Any]:
    filters, filter_params = _row_filters(
        source=source, tenant=tenant, temporal_sql=temporal_sql, temporal_params=temporal_params
    )
    if len(needle) <= 2:
        # FTS drops tokens this short. Match every field, and fold ASCII case
        # so "AL" hits the same rows as "al". SQLite lower() covers that range.
        folded = needle.lower()
        where = [
            "(instr(lower(r.title), ?) > 0 OR instr(lower(r.search_body), ?) > 0 "
            "OR instr(lower(r.summary), ?) > 0 OR instr(lower(r.tags), ?) > 0)",
            *filters,
        ]
        params: list[Any] = [folded, folded, folded, folded, *filter_params]
        select = (
            f"SELECT {_ROW_COLUMNS}, NULL AS raw_score FROM memory_rows r "
            "JOIN memory_access a ON a.id = r.id"
        )
        sql = f"{select} WHERE " + " AND ".join(where) + " ORDER BY r.id LIMIT ? OFFSET ?"
        return list(connection.execute(sql, [*params, limit, offset]).fetchall())
    terms = resolved_terms if resolved_terms is not None else fts_query_terms(needle, tokenizer)
    long_terms, short_terms = _split_short_terms(terms, tokenizer)
    match = quoted_or(long_terms)
    fts_select = (
        f"SELECT {_ROW_COLUMNS}, bm25(memory_fts) AS raw_score, 0 AS branch "
        "FROM memory_fts JOIN memory_rows r ON r.id = memory_fts.id "
        "JOIN memory_access a ON a.id = r.id WHERE "
        + " AND ".join(["memory_fts MATCH ?", *filters])
    )
    if not short_terms:
        if match is None:
            return []
        sql = fts_select + " ORDER BY raw_score, r.id LIMIT ? OFFSET ?"
        cursor = _fts_cursor(
            connection,
            sql,
            match,
            lambda expr: [expr, *filter_params, limit, offset],
        )
        if cursor is None:
            return []
        return list(cursor.fetchall())
    # A trigram index cannot match a term under three characters.
    clause, clause_params = _short_terms_clause(_SUBSTRING_COLUMNS, short_terms)
    substring_where = [clause, *filters]
    substring_params: list[Any] = [*clause_params, *filter_params]
    if match is not None:
        substring_where.append(
            "r.id NOT IN (SELECT memory_fts.id FROM memory_fts WHERE memory_fts MATCH ?)"
        )
        substring_params.append(match)
    substring_select = (
        f"SELECT {_ROW_COLUMNS}, NULL AS raw_score, 1 AS branch FROM memory_rows r "
        "JOIN memory_access a ON a.id = r.id WHERE " + " AND ".join(substring_where)
    )
    if match is None:
        sql = substring_select + " ORDER BY id LIMIT ? OFFSET ?"
        params = [*substring_params, limit, offset]
        return list(connection.execute(sql, params).fetchall())
    else:
        sql = (
            f"{fts_select} UNION ALL {substring_select} "
            "ORDER BY branch, raw_score, id LIMIT ? OFFSET ?"
        )

        def _bind(expr: str) -> list[Any]:
            replaced = [expr if item == match else item for item in substring_params]
            return [expr, *filter_params, *replaced, limit, offset]

        cursor = _fts_cursor(connection, sql, match, _bind)
        if cursor is None:
            return []
        return list(cursor.fetchall())


class _FtsRowsCursor(Protocol):
    def fetchall(self) -> list[sqlite3.Row]: ...


def _fts_cursor_exec(
    connection: sqlite3.Connection,
    match: str,
    run: Callable[[str], sqlite3.Cursor],
) -> _FtsRowsCursor | None:
    """Run one FTS statement via ``run_fts_match`` when ``memfw`` is importable."""

    _ = connection
    try:
        from memfw.ports.fts import run_fts_match
    except ModuleNotFoundError:
        return run(match)
    return run_fts_match(match, run)


def _fts_cursor(
    connection: sqlite3.Connection,
    sql: str,
    match: str,
    bind: Callable[[str], Sequence[object]],
) -> _FtsRowsCursor:
    """Run one FTS statement. A standalone copy has no ``memfw`` and executes once."""

    cursor = _fts_cursor_exec(connection, match, lambda expr: connection.execute(sql, bind(expr)))
    if cursor is not None:
        return cursor

    class _NoRows:
        def fetchall(self) -> list[Any]:
            return []

    return _NoRows()


def _score_from_raw(raw_score: Any, rank: int) -> tuple[float, float | None, bool]:
    """Return (score, raw_score, used_bm25) for one result."""
    if raw_score is None:
        return 1.0 / (1.0 + rank), None, False
    raw = float(raw_score)
    x = max(0.0, -raw)
    return x / (1.0 + x), raw, True


def _resolve_concepts_dir(base: Path, config: Mapping[str, Any] | None) -> Path:
    """Resolve ontology from the same mapping as the search clearance defaults."""
    try:
        from memfw.core.ops_config import parse_ontology_config
    except ImportError:
        return base / "concepts"
    configured = parse_ontology_config(config, root=base).concepts_dir
    return configured if configured is not None else base / "concepts"


def _alias_expansion(
    base: Path,
    query: str,
    tenant: str,
    source: str,
    results: list[dict[str, Any]],
    limit: int,
    *,
    config: Mapping[str, Any] | None,
    include_history: bool,
    as_of: str | None,
    scope: str = "",
    clearance: frozenset[str] | None = None,
    legacy_privacy: str | None = None,
    related_cache: dict[str, bool] | None = None,
    tombstones: dict[str, Any] | None = None,
    doc_scope: str = "memories",
    include_change_events: bool = False,
    events: list[dict[str, Any]] | None = None,
    extra_admission: CjkShortAdmission | None = None,
    unified: bool = False,
) -> tuple[list[dict[str, Any]], str | None]:
    """Fuse alias hits into ``results``. No ``concepts/`` directory costs one stat.

    ``scope`` only selects scoped alias labels; it does not filter lexical hits.
    ``clearance`` drops alias hits the same way as lexical ones.
    """

    try:
        directory = _resolve_concepts_dir(base, config)
    except ValueError as exc:
        sys.stderr.write(f"memfw alias expansion failed: {exc}\n")
        del results[limit:]
        if events is not None:
            del events[limit:]
        return [], "alias expansion unavailable: invalid ontology configuration"
    if directory.is_symlink() or not directory.is_dir():
        del results[limit:]
        if events is not None:
            del events[limit:]
        return [], None
    try:
        from memfw.ontology.expand import fuse_rows, matching_memories
        from memfw.ontology.model import OntologyError
    except ImportError:
        del results[limit:]
        if events is not None:
            del events[limit:]
        return [], "alias expansion unavailable"
    try:
        hits, ambiguities = matching_memories(
            base,
            query,
            tenant=tenant,
            source=source,
            include_history=include_history,
            as_of=as_of,
            scope=scope,
            concepts_dir=directory,
        )
    except (OntologyError, ValueError) as exc:
        # The detail can name a vault file; it goes to the operator log only.
        sys.stderr.write(f"memfw alias expansion failed: {exc}\n")
        del results[limit:]
        if events is not None:
            del events[limit:]
        return [], "alias expansion unavailable: a concept file is invalid"
    catalog_enabled = _catalog_admission_enabled()
    alias_rows: list[dict[str, Any]] = []
    alias_event_rows: list[dict[str, Any]] = []
    for memory_id, why in hits:
        payload = document_payload(base, memory_id, legacy_privacy=legacy_privacy, unified=unified)
        if payload is None:
            continue
        if catalog_enabled:
            if not _catalog_admit_document(
                base,
                memory_id,
                tenant=tenant,
                clearance=clearance,
                legacy_privacy=legacy_privacy or vault_legacy_privacy(base),
                tombstones=tombstones or {},
            ):
                continue
        else:
            if payload["tenant"] != tenant:
                continue
            if not read_path.admits(clearance, payload["privacy"]):
                continue
        if extra_admission is not None and not extra_admission(memory_id, False, None):
            continue
        meta = read_metadata(base / "memories" / f"{memory_id}.md")
        if source and str(meta.get("source") or "") != source:
            continue
        event = is_change_event(payload)
        if doc_scope == "memories" and not include_change_events and event:
            continue
        if doc_scope == "events" and not event:
            continue
        item: dict[str, Any] = {
            "id": memory_id,
            "title": str(meta.get("title") or ""),
            "summary": _collapsed(str(meta.get("summary") or ""), MAX_SUMMARY_CHARS),
            "source": str(meta.get("source") or ""),
            "tier": str(meta.get("tier") or ""),
            "layer": str(meta.get("layer") or ""),
            "tenant": payload["tenant"],
            "related": visible_related(
                base,
                payload["related"],
                tenant=tenant,
                clearance=clearance,
                legacy_privacy=legacy_privacy or vault_legacy_privacy(base),
                cache=related_cache,
                tombstones=tombstones,
            ),
            "valid_from": optional_text(payload["valid_from"]),
            "valid_to": optional_text(payload["valid_to"]),
            "superseded_by": optional_text(payload["superseded_by"]),
            "score": 1.0,
            "raw_score": None,
            "content_hash": payload["content_hash"],
            # Present so MCP fts keeps this hit without parsing extra frontmatter
            # through MemoryDocument, which forbids unknown keys.
            "updated_at": iso_string(meta.get("updated_at")),
            "memory_type": meta.get("type"),
            "provenance": str(meta.get("provenance") or ""),
            "why": why,
        }
        if event and (include_change_events or doc_scope in ("events", "all")):
            item["kind"] = CHANGE_EVENT_KIND
        read_path.annotate(
            item,
            provenance=str(payload.get("provenance") or ""),
            source=str(meta.get("source") or ""),
            index_version=payload.get("version"),
            sot_version=payload.get("version"),
            why=why,
        )
        if doc_scope == "all" and event:
            alias_event_rows.append(item)
        else:
            alias_rows.append(item)
    results[:] = fuse_rows(results, alias_rows, limit=limit)
    if doc_scope == "all" and events is not None:
        events[:] = fuse_rows(events, alias_event_rows, limit=limit)
    return ambiguities, None


def _build_search_results(
    matched: Sequence[Any],
    payloads: list[dict[str, Any]],
    *,
    base: Path,
    tenant: str,
    cleared: frozenset[str] | None,
    legacy_privacy: str,
    related_cache: dict[str, bool],
    mark_change_events: bool,
    tombstones: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    previous_score: float | None = None
    fts_floor: float | None = None
    for rank, (row, payload) in enumerate(zip(matched, payloads, strict=True)):
        short_score = row["short_score"] if "short_score" in row.keys() else None
        if row["raw_score"] is not None:
            score, raw_score, _used_bm25 = _score_from_raw(row["raw_score"], rank)
            fts_floor = score
        elif short_score is not None:
            rel = max(0.0, float(short_score))
            norm = rel / (1.0 + rel)
            score = fts_floor * norm if fts_floor is not None else norm
            if previous_score is not None:
                score = min(score, previous_score)
            raw_score = -rel  # Match SQLite BM25's lower-is-better convention.
        else:
            score, raw_score, _used_bm25 = _score_from_raw(None, rank)
            if previous_score is not None:
                # A substring hit ranked after bm25 hits never outscores them.
                score = min(score, previous_score)
        previous_score = score
        summary = _collapsed(
            str(row["summary"] or "") or str(row["search_body"] or ""), MAX_SUMMARY_CHARS
        )
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "title": str(row["title"]),
            "summary": summary,
            "source": str(row["source"]),
            "tier": str(row["tier"]),
            "layer": str(row["layer"]),
            "tenant": payload["tenant"],
            "related": visible_related(
                base,
                list(payload["related"]),
                tenant=tenant,
                clearance=cleared,
                legacy_privacy=legacy_privacy,
                cache=related_cache,
                tombstones=tombstones,
            ),
            "valid_from": optional_text(payload["valid_from"]),
            "valid_to": optional_text(payload["valid_to"]),
            "superseded_by": optional_text(payload["superseded_by"]),
            "score": score,
            "raw_score": raw_score,
            "content_hash": payload["content_hash"],
        }
        if mark_change_events and is_change_event(payload):
            item["kind"] = CHANGE_EVENT_KIND
        read_path.annotate(
            item,
            provenance=str(payload.get("provenance") or row["provenance"] or ""),
            source=str(row["source"]),
            index_version=row["version"],
            sot_version=payload.get("version"),
            why="lexical",
        )
        items.append(item)
    return items


def search_vault(
    root: Path | str,
    query: str,
    *,
    limit: int = 10,
    source: str = "",
    tenant: str = "",
    include_history: bool = False,
    as_of: str | None = None,
    scope: str = "",
    clearance: frozenset[str] | str | None = None,
    cjk_short_clearance: frozenset[str] | None = None,
    cjk_short_admission: CjkShortAdmission | None = None,
    cjk_short_include_history: bool | None = None,
    include_change_events: bool = False,
    vault_yaml: VaultYamlSnapshot | Mapping[str, Any] | None = None,
    immutable: bool = False,
    diagnostic: bool = False,
) -> dict[str, Any]:
    """FTS search over the vault index; Markdown decides tenant and privacy.

    ``clearance`` (MM0) is the set of privacy levels the caller may see.
    ``None`` (the default) filters nothing, as before MM0. Otherwise a hit
    whose level (see ``document_payload``) is not in it is skipped before it
    is ranked into the page, like a hit of another tenant; a malformed text
    clearance becomes ``{"public"}``.

    ``cjk_short_clearance`` lets recall apply caller admission before scoring
    queries that use trigram substring matching for CJK. It can only narrow
    the clearance for that query branch. ``cjk_short_admission`` applies
    additional caller admission to the same query branch before scoring.
    A caller probing history for other queries may set
    ``cjk_short_include_history`` to reuse the primary short-CJK time window.
    """

    base = Path(root).expanduser().resolve()
    if not isinstance(query, str):
        raise bad_request("query must be 1..512 characters")
    needle = query.strip()
    if not needle or len(needle) > MAX_QUERY_CHARS:
        raise bad_request("query must be 1..512 characters")
    if unsupported_query(needle):
        raise bad_request("query contains an unsupported character")
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise bad_request("limit must be an integer")
    limit = max(1, min(limit, MAX_LIMIT))
    if not isinstance(source, str):
        raise bad_request("source must be a string")
    if not isinstance(tenant, str):
        raise bad_request("tenant must be a string")
    if scope is None:
        scope = ""
    if not isinstance(scope, str):
        raise bad_request("scope must be a string")
    if len(scope) > MAX_QUERY_CHARS:
        raise bad_request("scope too long")
    as_of_normalised = normalise_as_of(as_of) if as_of is not None else None
    if not isinstance(include_history, bool):
        raise bad_request("include_history must be a boolean")
    if not isinstance(include_change_events, bool):
        raise bad_request("include_change_events must be a boolean")
    cleaned_scope = scope.strip()
    if cleaned_scope in _SEARCHABLE_DOC_SCOPES:
        doc_scope = cleaned_scope
        ontology_scope = ""
    else:
        doc_scope = "memories"
        ontology_scope = cleaned_scope
    cleared = checked_clearance(clearance)
    extra_admission: CjkShortAdmission | None = None
    generation: _IndexGeneration | None = None
    visibility_key: tuple[Hashable, ...] = ()
    directory_fd: int | None = None
    if isinstance(vault_yaml, Mapping):
        # Source-only HTTP deployments pass the mapping from their bounded reader.
        config: Mapping[str, Any] | None = vault_yaml
        has_vault = True
    elif vault_yaml is None:
        config = _read_vault_config(base)
        has_vault = config is not None
    else:
        if vault_yaml.error_code:
            raise ServiceError(500, "config_error", code="config_error")
        config = vault_yaml.config
        has_vault = vault_yaml.generation is not None
    index_path = base / "index.sqlite3"
    if not has_vault:
        raise internal_error()
    if immutable:
        if (
            index_path.is_symlink()
            or not index_path.is_file()
            or _has_active_sqlite_sidecar(index_path)
        ):
            raise FileNotFoundError(index_path)
    elif not index_path.is_file():
        raise internal_error()
    legacy_privacy = str(read_path.legacy_default_from_config(config))
    unified = _search_unified(config)
    catalog_enabled = _catalog_admission_enabled()
    tombstones: dict[str, Any] = {}
    if catalog_enabled:
        try:
            tombstones = _load_catalog_tombstones(
                strict_readonly=immutable,
                diagnostic=diagnostic,
            )
        except (
            ImportError,
            OSError,
            RuntimeError,
            sqlite3.Error,
            TypeError,
            ValueError,
            UnicodeError,
        ):
            return {
                "contract": CONTRACT,
                "mode": "fts",
                "degraded": True,
                "errors": ["catalog_admission_unavailable"],
                "results": [],
                **({"events": []} if doc_scope == "all" else {}),
            }

    def admit_payload(identifier: str, matches: bool = False) -> dict[str, Any] | None:
        key: CjkShortDocumentKey | None = None
        if generation is not None:
            file_signature = cjk_file_signature(base, identifier, directory_fd=directory_fd)
            if file_signature is None:
                return None
            if not catalog_enabled:
                key = (generation, file_signature, visibility_key)
        payload: dict[str, Any] | None
        if key is not None and key[1][3] <= _CJK_CACHEABLE_FILE_BYTES:
            try:
                payload = _cached_cjk_document_payload(
                    base, identifier, legacy_privacy, key, unified
                )
            except OSError:
                return None
        else:
            payload = document_payload(
                base, identifier, legacy_privacy=legacy_privacy, unified=unified
            )
        if payload is None:
            return None
        if catalog_enabled:
            if not _catalog_admit_document(
                base,
                identifier,
                tenant=tenant,
                clearance=cleared,
                legacy_privacy=legacy_privacy,
                tombstones=tombstones,
            ):
                return None
        elif payload["tenant"] != tenant or not read_path.admits(cleared, payload["privacy"]):
            return None
        event = is_change_event(payload)
        if doc_scope == "memories" and not include_change_events and event:
            return None
        if doc_scope == "events" and not event:
            return None
        if extra_admission is not None and not extra_admission(identifier, matches, key):
            return None
        return payload

    index_connection: AbstractContextManager[sqlite3.Connection]
    if diagnostic:
        from memfw.core.status_sqlite import open_status_database

        index_connection = open_status_database(base / "index.sqlite3")
    else:
        # Keep the 1-argument call shape when not immutable (0.8.1 callers and
        # tests wrap ``_connect_index(base)``).
        index_connection = closing(
            _connect_index(base, immutable=True) if immutable else _connect_index(base)
        )
    with index_connection as connection:
        if diagnostic:
            connection.row_factory = sqlite3.Row
        if not _index_is_current(connection):
            # Never an empty page that looks like "no match": the caller must
            # rebuild the disposable index (``memfw index rebuild``).
            stale_response: dict[str, Any] = {
                "contract": CONTRACT,
                "mode": "fts",
                "degraded": True,
                "errors": [INDEX_STALE],
                "results": [],
            }
            if doc_scope == "all":
                stale_response["events"] = []
            return stale_response
        temporal_sql, temporal_params = _temporal_clause(
            connection, include_history, as_of_normalised
        )
        tokenizer = _index_tokenizer(connection)
        resolved_terms: list[str] | None = None
        term_note = None
        if diagnostic and needle.isascii():
            resolved_terms = _fts_terms(needle)
        elif len(needle) > 2:
            resolved_terms, term_note = _resolve_query_terms(needle, tokenizer)
        elif has_cjk(needle):
            # This branch matches the literal needle. Keep the segmenter
            # degradation signal without loading its dictionary to discard the terms.
            _, term_note = _shared_query_terms(tokenizer)
        ranked_cjk: list[dict[str, Any]] | None = None
        admitted_payloads: dict[str, dict[str, Any]] = {}
        scoped_unicode = tokenizer == "unicode61" and cjk_short_admission is not None
        if has_cjk(needle) and (tokenizer == "trigram" or scoped_unicode):
            long_terms: list[str]
            if len(needle) <= 2:
                long_terms, short_terms = [], [needle.lower()]
            else:
                long_terms, short_terms = _split_short_terms(resolved_terms or [], tokenizer)
            if short_terms or (scoped_unicode and long_terms):
                extra_admission = cjk_short_admission
                generation = _index_generation(base)
                if cjk_short_include_history is not None:
                    include_history = cjk_short_include_history
                    temporal_sql, temporal_params = _temporal_clause(
                        connection, include_history, as_of_normalised
                    )
                if cjk_short_clearance is not None:
                    cleared = (
                        cjk_short_clearance if cleared is None else cleared & cjk_short_clearance
                    )
                callback_key: Hashable = None
                if extra_admission is not None:
                    callback_key = getattr(extra_admission, "visibility_key", None)
                    try:
                        hash(callback_key)
                    except TypeError:
                        callback_key = None
                    if callback_key is None:
                        callback_key = object()
                visibility_key = (
                    tenant,
                    cleared,
                    source,
                    as_of_normalised,
                    include_history,
                    doc_scope,
                    include_change_events,
                    callback_key,
                )
                filters, filter_params = _row_filters(
                    source=source,
                    tenant=tenant,
                    temporal_sql=temporal_sql,
                    temporal_params=temporal_params,
                )
                # The corpus and its FTS projection must come from the same
                # SQLite snapshot, including under an in-place index update.
                connection.execute("BEGIN")
                try:
                    directory_fd = _open_cjk_directory(base)
                    ranked_cjk, admitted_payloads = _search_cjk_short(
                        connection,
                        long_terms=long_terms,
                        short_terms=short_terms,
                        filters=filters,
                        filter_params=filter_params,
                        admit_payload=admit_payload,
                        track_matches=extra_admission is not None,
                        tokenizer=tokenizer,
                    )
                    if directory_fd is not None and not os.path.samestat(
                        os.fstat(directory_fd),
                        (base / "memories").lstat(),
                    ):
                        ranked_cjk, admitted_payloads = [], {}
                except OSError:
                    ranked_cjk, admitted_payloads = [], {}
                finally:
                    if directory_fd is not None:
                        os.close(directory_fd)
                        directory_fd = None
        try:
            concepts = _resolve_concepts_dir(base, config)
            has_concepts = concepts.is_dir() and not concepts.is_symlink()
        except ValueError:
            has_concepts = False
        pool = MAX_LIMIT if has_concepts else limit
        batch = max(pool, MAX_LIMIT)
        offset = 0
        matched_memories: list[Any] = []
        memory_payloads: list[dict[str, Any]] = []
        matched_events: list[Any] = []
        event_payloads: list[dict[str, Any]] = []
        while True:
            if ranked_cjk is not None:
                rows = ranked_cjk[offset : offset + batch]
            else:
                rows = _search_batch(
                    connection,
                    needle=needle,
                    source=source,
                    tenant=tenant,
                    temporal_sql=temporal_sql,
                    temporal_params=temporal_params,
                    limit=batch,
                    offset=offset,
                    tokenizer=tokenizer,
                    resolved_terms=resolved_terms,
                )
            if not rows:
                break
            offset += len(rows)
            for row in rows:
                identifier = str(row["id"])
                payload = (
                    admitted_payloads[identifier]
                    if ranked_cjk is not None
                    else admit_payload(identifier)
                )
                if payload is None:
                    continue
                if doc_scope == "memories":
                    matched_memories.append(row)
                    memory_payloads.append(payload)
                    if len(matched_memories) >= pool:
                        break
                elif doc_scope == "events":
                    matched_events.append(row)
                    event_payloads.append(payload)
                    if len(matched_events) >= pool:
                        break
                else:
                    if is_change_event(payload):
                        if len(matched_events) < pool:
                            matched_events.append(row)
                            event_payloads.append(payload)
                    else:
                        if len(matched_memories) < pool:
                            matched_memories.append(row)
                            memory_payloads.append(payload)
                    if len(matched_memories) >= pool and len(matched_events) >= pool:
                        break
            if len(rows) < batch:
                break
            if doc_scope == "memories" and len(matched_memories) >= pool:
                break
            if doc_scope == "events" and len(matched_events) >= pool:
                break
            if doc_scope == "all" and len(matched_memories) >= pool and len(matched_events) >= pool:
                break

    related_cache: dict[str, bool] = {}
    events_list: list[dict[str, Any]] = []
    if doc_scope == "events":
        results = _build_search_results(
            matched_events,
            event_payloads,
            base=base,
            tenant=tenant,
            cleared=cleared,
            legacy_privacy=legacy_privacy,
            related_cache=related_cache,
            mark_change_events=True,
            tombstones=tombstones,
        )
    elif doc_scope == "all":
        results = _build_search_results(
            matched_memories,
            memory_payloads,
            base=base,
            tenant=tenant,
            cleared=cleared,
            legacy_privacy=legacy_privacy,
            related_cache=related_cache,
            mark_change_events=False,
            tombstones=tombstones,
        )
        events_list = _build_search_results(
            matched_events,
            event_payloads,
            base=base,
            tenant=tenant,
            cleared=cleared,
            legacy_privacy=legacy_privacy,
            related_cache=related_cache,
            mark_change_events=True,
            tombstones=tombstones,
        )
    else:
        results = _build_search_results(
            matched_memories,
            memory_payloads,
            base=base,
            tenant=tenant,
            cleared=cleared,
            legacy_privacy=legacy_privacy,
            related_cache=related_cache,
            mark_change_events=include_change_events,
            tombstones=tombstones,
        )
    ambiguities, alias_error = _alias_expansion(
        base,
        needle,
        tenant,
        source,
        results,
        limit,
        config=config,
        include_history=include_history,
        as_of=as_of_normalised,
        scope=ontology_scope,
        clearance=cleared,
        legacy_privacy=legacy_privacy,
        related_cache=related_cache,
        tombstones=tombstones,
        doc_scope=doc_scope,
        include_change_events=include_change_events,
        events=events_list if doc_scope == "all" else None,
        extra_admission=extra_admission,
        unified=unified,
    )
    errors: list[str] = []
    if term_note:
        errors.append(term_note)
    if alias_error:
        errors.append(alias_error)
    response: dict[str, Any] = {
        "contract": CONTRACT,
        "mode": "fts",
        "degraded": term_note is not None,
        "errors": errors,
        "results": results,
    }
    if doc_scope == "all":
        response["events"] = events_list
    if ambiguities:
        response["ambiguity"] = ambiguities
    return response


def check_query_text(needle: str) -> None:
    """Raise the ``search_vault`` errors for a too-long or unsupported query.

    ``needle`` is the stripped query. Callers that do not go through
    ``search_vault`` (MCP ``mode=two_stage``) use this so both paths reject
    the same input with the same ``ServiceError``.
    """

    if len(needle) > MAX_QUERY_CHARS:
        raise bad_request(f"query must be 1..{MAX_QUERY_CHARS} characters")
    if unsupported_query(needle):
        raise bad_request("query contains an unsupported character")


def shared_readonly() -> ModuleType:
    """This module. Kept for callers of ``memfw.memory_hybrid.shared_readonly``."""

    return sys.modules[__name__]


# Deprecated: the names this code had in ``scripts/memfw_readonly_service.py``
# (``shared_readonly()`` returned that module). Kept for one release so
# callers of the old private names keep working; use the public names.
_bad_request = bad_request
_internal = internal_error
_unsupported_query = unsupported_query
_normalise_as_of = normalise_as_of
_metadata = read_metadata
_iso_string = iso_string
_optional = optional_text
_recorded_at = recorded_at_text
_document_payload = document_payload
_has_table = has_table
_query_terms = fts_query_terms
_quoted_or = quoted_or
_fts_query = fts_query
