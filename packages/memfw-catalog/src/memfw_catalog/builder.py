"""Rebuild the metadata-only catalogue from read-only L0 authority."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
import time
import unicodedata
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields
from datetime import UTC, date, datetime
from pathlib import Path
from types import ModuleType
from typing import Final, cast

from memfw_catalog_contract import (
    DEFAULT_CHANGE_EVENT_PREFIX,
    AdmissionProfile,
    ObjectRecord,
    ProjectionRecord,
    Tombstone,
    admit,
    authority_content_head,
    is_change_event,
    normalize_privacy,
    parse_object_ref,
)

from .store import create_schema

_yaml: ModuleType | None
try:  # PyYAML is optional; the fallback deliberately accepts only simple YAML.
    import yaml as _yaml
except ImportError:  # pragma: no cover - depends on the installation
    _yaml = None


_SHADOW_NAME: Final = "shadow"
_DEFAULT_LOCK_TIMEOUT_SECONDS: Final[float] = 30.0
_LOCK_POLL_INTERVAL_SECONDS: Final[float] = 0.02
_PROJECTION_KINDS: Final = (
    "attachment",
    "card",
    "concept",
    "event",
    "memory",
    "note",
)
_METADATA_FIELDS: Final = frozenset(
    {
        "source",
        "sensitivity_private",
        "sensitivity_class",
        "status",
        "lifecycle",
        "superseded_by",
        "valid_from",
        "valid_to",
        "valid_until",
        "created_at",
        "tier",
        "is_stub",
        "layer",
        "version",
        "lifecycle_join",
        "meta_valid_to",
        "join_status",
        "tags",
        "type",
        "epistemic",
        "causal",
        # Concept names and merge metadata used by the read-only ontology query.
        "pref_label",
        "alt_labels",
        "same_as",
        "merged_into",
    }
)
_RELATIONS: Final = frozenset(
    {
        "about",
        "applies_to",
        "supersedes",
        "superseded_by",
        "evidence",
        "cites",
        "observed_in",
        "treatment_of",
        "outcome_of",
        "experience_of",
        "conflicts",
        "resolved_by",
        "related",
        "broader",
        "narrower",
        "decided_by",
        "authored_by",
        "contradicts",
        "derived_from",
        "part_of",
        "runs_on",
        # memory-knowledge-links-v1 / relation registry v2 additions.
        "promoted_from",
        "answered_by",
        # Candidate producers already use this relation in catalog-v1 sidecars.
        "explains",
    }
)
_CANDIDATE_REQUIRED: Final = frozenset({"relation", "src", "dst", "origin", "weight", "evidence"})
_CANDIDATE_FIELDS: Final = _CANDIDATE_REQUIRED | {
    "valid_from",
    "valid_to",
    "epistemic_max",
}
_PROVENANCE_KEYS: Final = frozenset(
    {
        "producer",
        "method",
        "link",
        "entity",
        "tag",
        "score",
        "reason",
        "source",
        "field",
        "model",
        "version",
        "algorithm",
        "confidence",
        "generated_at",
        "kind",
        "origin",
        "relation",
        "path",
    }
)
_RELATION_NAME = re.compile(r"^[a-z][a-z0-9_]{0,127}$")


_PRIVACY_STRICTNESS_RANK: Final[dict[str, int]] = {
    "public": 0,
    "shared": 1,
    "local-private": 2,
    "unknown": 3,
}


def _strictest_sensitivity(values: Sequence[str]) -> str:
    best = "public"
    for item in values:
        level = normalize_privacy(item)
        if _PRIVACY_STRICTNESS_RANK[level] > _PRIVACY_STRICTNESS_RANK[best]:
            best = level
    return best


def _sensitivity_scalar_class(raw: object) -> str | None:
    """Classify one scalar ``sensitivity`` item per ``catalog-v1`` §4."""

    if raw is None:
        return None
    if isinstance(raw, str):
        if raw.strip().lower() in {"", "none", "null"}:
            return None
        return normalize_privacy(raw)
    return "unknown"


def _sensitivity_field_class(raw: object) -> str | None:
    """Map a top-level ``sensitivity`` frontmatter field per ``catalog-v1`` §4.

    Empty string, whitespace-only, YAML null, ``none``/``null`` (trimmed,
    case-insensitive), or an empty list/mapping have no effect (``None``).
    Non-empty strings are classified via ``normalize_privacy`` (so field value
    ``private`` maps to ``unknown``, matching §4); non-strings (including nested
    containers inside a list) fail closed to ``unknown``; flat lists take the
    strictest non-absent item.
    """

    if raw is None:
        return None
    if isinstance(raw, str):
        return _sensitivity_scalar_class(raw)
    if isinstance(raw, list):
        levels = [
            level for item in raw if (level := _sensitivity_scalar_class(item)) is not None
        ]
        return _strictest_sensitivity(levels) if levels else None
    if isinstance(raw, dict) and len(raw) == 0:
        return None
    return "unknown"


class CatalogError(Exception):
    """A build failed without changing the previous catalogue."""


class LegacyConflictError(CatalogError):
    """One or more ``fleet_path:`` mappings are not one-to-one."""

    def __init__(self, conflicts: list[dict[str, object]]) -> None:
        self.conflicts = conflicts
        super().__init__("legacy_id_conflict")


@dataclass(frozen=True, slots=True)
class BuildResult:
    objects: int
    inserted: int
    links: int
    generation: int
    authority_head: str
    database: str
    elapsed_seconds: float


@dataclass(frozen=True, slots=True)
class _Object:
    ref: str
    kind: str
    content_hash: str
    tenant: str
    privacy: str
    source_path: str
    source_mtime: float
    metadata: dict[str, object]
    input_hash: str = ""
    source_input: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class _Link:
    relation: str
    src: str
    dst: str
    src_kind: str
    dst_kind: str
    origin: str
    weight: float
    evidence: object
    valid_from: object = None
    valid_to: object = None
    epistemic_max: str | None = None

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.relation, self.src, self.dst, self.origin)


@dataclass(slots=True)
class _OldState:
    objects: dict[str, sqlite3.Row]
    tombstones: set[tuple[str, str, str]]
    projections: list[sqlite3.Row]
    generation: int
    legacy_ids: dict[str, str]
    source_inputs: dict[str, dict[str, object]]


def _canonical_json(value: object) -> str:
    return json.dumps(
        _json_value(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _json_value(value: object) -> object:
    if isinstance(value, datetime):
        stamp = value
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        return stamp.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, frozenset, set)):
        return [_json_value(item) for item in value]
    return value


def _split_inline_list(text: str) -> list[str]:
    """Split the conservative fallback's inline list, honoring simple quotes."""

    items: list[str] = []
    start = 0
    quote: str | None = None
    escaped = False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if quote == '"' and char == "\\":
            escaped = True
            continue
        if quote is not None:
            if char == quote:
                quote = None
            continue
        if char in {'"', "'"}:
            quote = char
        elif char == ",":
            items.append(text[start:index].strip())
            start = index + 1
    if quote is not None:
        raise CatalogError("invalid_frontmatter")
    items.append(text[start:].strip())
    return items


def _fallback_scalar(text: str) -> object:
    value = text.strip()
    if not value:
        return None
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        return [] if not inner else [_fallback_scalar(item) for item in _split_inline_list(inner)]
    if value.startswith('"') and value.endswith('"'):
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            raise CatalogError("invalid_frontmatter") from exc
        if not isinstance(parsed, str):
            raise CatalogError("invalid_frontmatter")
        return parsed
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    lowered = value.lower()
    if lowered in {"null", "~"}:
        return None
    if lowered in {"true", "false"}:
        return lowered == "true"
    if re.fullmatch(r"[-+]?[0-9]+", value):
        try:
            return int(value)
        except ValueError:
            pass
    if re.fullmatch(r"[-+]?(?:[0-9]+\.[0-9]*|[0-9]*\.[0-9]+)", value):
        try:
            number = float(value)
        except ValueError:
            pass
        else:
            if math.isfinite(number):
                return number
    if value.startswith(("{", "[", "&", "*", "!", "|", ">")):
        raise CatalogError("invalid_frontmatter")
    return value


def _fallback_frontmatter(text: str) -> dict[str, object]:
    result: dict[str, object] = {}
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[:1].isspace() or ":" not in line:
            raise CatalogError("invalid_frontmatter")
        key, raw_value = line.split(":", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", key) or key in result:
            raise CatalogError("invalid_frontmatter")
        if raw_value.strip():
            result[key] = _fallback_scalar(raw_value)
            continue
        values: list[object] = []
        while index < len(lines):
            child = lines[index]
            if not child.strip() or child.lstrip().startswith("#"):
                index += 1
                continue
            if not child.startswith((" ", "\t")):
                break
            stripped = child.strip()
            if not stripped.startswith("- ") or child.startswith("\t"):
                raise CatalogError("invalid_frontmatter")
            values.append(_fallback_scalar(stripped[2:]))
            index += 1
        result[key] = values
    return result


def _frontmatter(raw: bytes, *, required: bool = True) -> dict[str, object]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CatalogError("invalid_utf8") from exc
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        if required:
            raise CatalogError("missing_frontmatter")
        return {}
    first_end = text.find("\n", 0)
    assert first_end >= 0
    closing = re.search(r"(?m)^---[ \t]*\r?$", text[first_end + 1 :])
    if closing is None:
        raise CatalogError("invalid_frontmatter")
    block = text[first_end + 1 : first_end + 1 + closing.start()]
    if _yaml is not None:
        try:
            loaded = _yaml.safe_load(block)
        except Exception as exc:  # PyYAML's exception hierarchy is optional.
            raise CatalogError("invalid_frontmatter") from exc
        if loaded is None:
            return {}
        if not isinstance(loaded, dict) or any(not isinstance(key, str) for key in loaded):
            raise CatalogError("invalid_frontmatter")
        return dict(loaded)
    return _fallback_frontmatter(block)


def _string_list(value: object, field: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise CatalogError(f"invalid_{field}")
    if any(not isinstance(item, str) for item in value):
        raise CatalogError(f"invalid_{field}")
    return list(value)


def _normalize_ref(value: object, *, bare_memory: bool = False) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CatalogError("invalid_object_ref")
    text = value.strip()
    parsed = parse_object_ref(text, context="memory" if bare_memory else "auto")
    if parsed is None or parsed.kind in {"conversation", "history", "unknown"}:
        raise CatalogError("invalid_object_ref")
    return str(parsed)


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CatalogError("invalid_link_weight")
    result = float(value)
    if not math.isfinite(result):
        raise CatalogError("invalid_link_weight")
    return result


def _sqlite_inputs(path: Path) -> list[Path]:
    paths = [path]
    for suffix in ("-wal",):
        candidate = path.with_name(path.name + suffix)
        if candidate.exists():
            paths.append(candidate)
    return paths


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _mtime_utc(value: object) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), UTC).isoformat().replace("+00:00", "Z")
        except (OverflowError, OSError, ValueError):
            pass
    return _utc_now()


def _readonly_connection(path: Path) -> sqlite3.Connection:
    uri = f"{path.absolute().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _validate_accounting(connection: sqlite3.Connection, object_count: int) -> None:
    """Validate the shadow projection using the contract's single rule."""

    row = connection.execute(
        """
        SELECT name, kind_set, generation, built_at, authority_head,
               embedder_fingerprint, counts, status
        FROM projections WHERE name = ?
        """,
        (_SHADOW_NAME,),
    ).fetchone()
    try:
        if row is None:
            raise ValueError("projection_accounting_mismatch")
        record = ProjectionRecord(
            name=str(row[0]),
            kind_set=tuple(json.loads(row[1])),
            generation=int(row[2]),
            built_at=str(row[3]),
            authority_head=str(row[4]),
            embedder_fingerprint=str(row[5]),
            counts=json.loads(row[6]),
            status="ok",
        )
        record.validate(object_count)
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise CatalogError("projection_accounting_mismatch") from exc


class CatalogBuilder:
    """Construct a complete temporary catalogue and atomically install it."""

    def __init__(
        self, root: str | os.PathLike[str], notes_root: str | os.PathLike[str] | None = None
    ) -> None:
        self.root = Path(root)
        self.notes_root = Path(notes_root) if notes_root is not None else self.root / "notes"
        forbidden = {"conversation", "conversations", "transcript", "transcripts"}
        if self.notes_root.name.lower() in forbidden or any(
            part.lower() in forbidden for part in self.notes_root.absolute().parts
        ):
            raise CatalogError("conversation_not_rebuildable")
        self._snapshot: dict[str, tuple[int, int, int, int, int, str]] = {}
        self._stat_snapshot: dict[str, tuple[int, int, int, int, int]] = {}
        self._preflight_keys: set[str] = set()

    def _preflight(
        self,
        edges_db: str | os.PathLike[str] | None,
        related_db: str | os.PathLike[str] | None,
        entities_db: str | os.PathLike[str] | None,
        meta_index: object,
    ) -> None:
        specifications = (
            (self.root / "memories", "*.md", False),
            (self.root / "concepts", "*.md", True),
            (self.root / "knowledge" / "cards", "*.md", False),
            (self.root / "attachments", "*.md", False),
            (self.notes_root, "*.md", True),
            (self.root / "note-meta", "*.md", False),
            (self.root / "_candidates" / "links", "*.jsonl", False),
        )
        paths: list[Path] = []
        for base, pattern, recursive in specifications:
            paths.extend(self._files(base, pattern, recursive=recursive))
        for path in (
            self.root / "ontology" / "relations.yaml",
            self.root / "relations.yaml",
            self.root / "events.jsonl",
        ):
            if path.exists() and not path.is_symlink():
                paths.append(path)
        for value in (edges_db, related_db, entities_db):
            if value is not None:
                paths.extend(_sqlite_inputs(Path(value)))
        if isinstance(meta_index, (str, os.PathLike)) and not (
            isinstance(meta_index, str) and re.fullmatch(r"[0-9a-f]{64}", meta_index)
        ):
            paths.append(Path(meta_index))
        for path in paths:
            info = path.stat(follow_symlinks=False)
            if path.is_symlink():
                raise CatalogError("symlink_source")
            self._stat_snapshot[os.fspath(path.absolute())] = (
                info.st_dev,
                info.st_ino,
                info.st_mtime_ns,
                info.st_size,
                info.st_ctime_ns,
            )
        self._preflight_keys = set(self._stat_snapshot)
        for path in paths:
            self._read(path)

    @staticmethod
    def _lock_timeout_seconds() -> float:
        raw = os.environ.get("MEMFW_CATALOG_LOCK_TIMEOUT")
        if raw is None or raw == "":
            return _DEFAULT_LOCK_TIMEOUT_SECONDS
        try:
            value = int(raw, 10)
        except ValueError as exc:
            raise CatalogError("invalid_lock_timeout") from exc
        if value < 0:
            raise CatalogError("invalid_lock_timeout")
        return float(value)

    @contextmanager
    def _exclusive(self, destination: Path) -> Iterator[None]:
        """Exclusive ``<db>.lock`` with the same timeout rules as ``record_projection`` (§7)."""
        lock_path = destination.with_name(destination.name + ".lock")
        timeout_seconds = self._lock_timeout_seconds()
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        acquired = False
        try:
            deadline = time.monotonic() + timeout_seconds
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        raise CatalogError("catalog_lock_timeout") from exc
                    time.sleep(min(_LOCK_POLL_INTERVAL_SECONDS, remaining))
            yield
        finally:
            if acquired:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                finally:
                    os.close(descriptor)
            else:
                os.close(descriptor)

    def build(
        self,
        database: str | os.PathLike[str],
        edges_db: str | os.PathLike[str] | None = None,
        related_db: str | os.PathLike[str] | None = None,
        entities_db: str | os.PathLike[str] | None = None,
        meta_index: object = None,
    ) -> BuildResult:
        started = time.perf_counter()
        destination = Path(database).absolute()
        if destination.is_symlink():
            raise CatalogError("catalog_database_symlink")
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            # Phase A (locked): snapshot the live catalogue for incremental reuse.
            # Hold the lock only while reading state we will write back later —
            # not across the long L0 scan — so a concurrent record_projection can
            # finish on the live DB before atomic replacement (catalog-store-v1 §7
            # + "registration during build must not be swallowed / must not error").
            with self._exclusive(destination):
                self._snapshot.clear()
                self._stat_snapshot.clear()
                old = self._read_old(destination)
                baseline_generation = old.generation

            # Phase B (unlocked): read L0, build the temporary database.
            self._preflight(edges_db, related_db, entities_db, meta_index)
            objects, files, links, legacy_ids = self._scan_authority(old)
            self._load_candidates(files, links)
            self._load_k3(files, edges_db, related_db, entities_db, objects, links)
            relations = self._relations(files)
            for link in links.values():
                if link.relation not in relations:
                    raise CatalogError("unknown_relation")
            self._check_legacy_conflicts(legacy_ids, old.legacy_ids)
            meta_items_sha256 = self._meta_items_sha256(meta_index)
            head = authority_content_head(
                sorted(files, key=lambda item: item[0]), meta_items_sha256
            )
            inserted = sum(
                ref not in old.objects
                or (old.objects[ref]["input_hash"] or old.objects[ref]["content_hash"])
                != item.input_hash
                for ref, item in objects.items()
            )
            generation = old.generation + 1
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=destination.name + ".", suffix=".tmp", dir=destination.parent
            )
            os.close(descriptor)
            temporary = Path(temporary_name)
            self._write_database(
                temporary=temporary,
                objects=objects,
                links=links,
                legacy_ids=legacy_ids,
                old=old,
                generation=generation,
                authority_head=head,
                memory_meta_items_sha256=meta_items_sha256 or "unavailable",
            )
            self._validate_snapshot()

            # Phase C (locked): re-read live projections (picks up mid-build
            # registrations), refuse if another build already replaced us, then
            # install atomically.
            with self._exclusive(destination):
                if destination.is_symlink():
                    raise CatalogError("catalog_database_symlink")
                live = self._read_old(destination)
                if live.generation != baseline_generation:
                    raise CatalogError("catalog_build_conflict")
                self._refresh_preserved_projections(temporary, live.projections)
                os.replace(temporary, destination)
                temporary = None
        except BaseException:
            if temporary is not None:
                self._remove_temporary(temporary)
            raise
        return BuildResult(
            objects=len(objects),
            inserted=inserted,
            links=len(links),
            generation=generation,
            authority_head=head,
            database=os.fspath(destination),
            elapsed_seconds=time.perf_counter() - started,
        )

    @staticmethod
    def _refresh_preserved_projections(
        temporary: Path, projections: Sequence[sqlite3.Row]
    ) -> None:
        """Replace non-shadow projection rows with the latest live snapshot."""

        connection = sqlite3.connect(temporary)
        try:
            with connection:
                connection.execute(
                    "DELETE FROM projections WHERE name != ?",
                    (_SHADOW_NAME,),
                )
                for row in projections:
                    if str(row["name"]) == _SHADOW_NAME:
                        continue
                    connection.execute(
                        """
                        INSERT INTO projections(
                            name, kind_set, generation, built_at, authority_head,
                            embedder_fingerprint, counts, status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            row["name"],
                            row["kind_set"],
                            row["generation"],
                            row["built_at"],
                            row["authority_head"],
                            row["embedder_fingerprint"],
                            row["counts"],
                            row["status"],
                        ),
                    )
        finally:
            connection.close()

    def _read_old(self, database: Path) -> _OldState:
        empty = _OldState({}, set(), [], 0, {}, {})
        if not database.exists():
            return empty
        connection = _readonly_connection(database)
        try:
            objects = {
                str(row["ref"]): row
                for row in connection.execute(
                    "SELECT ref, kind, tenant, privacy, content_hash, input_hash, "
                    "source_path, source_mtime, metadata FROM objects"
                )
            }
            legacy_ids = dict(connection.execute("SELECT legacy_id, ref FROM legacy_ids"))
            source_inputs = {
                str(row[0])[6:]: json.loads(row[1])
                for row in connection.execute(
                    "SELECT key, value FROM meta WHERE key LIKE 'input:%'"
                )
            }
            tombstones = {
                (str(row["ref"]), str(row["reason"]), str(row["time"]))
                for row in connection.execute("SELECT ref, reason, time FROM tombstones")
            }
            projections = list(
                connection.execute(
                    """
                    SELECT name, kind_set, generation, built_at, authority_head,
                           embedder_fingerprint, counts, status
                    FROM projections ORDER BY name
                    """
                )
            )
            shadow = connection.execute(
                "SELECT generation FROM projections WHERE name = ?", (_SHADOW_NAME,)
            ).fetchone()
            generation = int(shadow[0]) if shadow is not None else 0
            return _OldState(
                objects, tombstones, projections, generation, legacy_ids, source_inputs
            )
        except sqlite3.Error as exc:
            raise CatalogError("invalid_existing_catalog") from exc
        finally:
            connection.close()

    def _files(self, base: Path, pattern: str, *, recursive: bool) -> list[Path]:
        if not base.exists() or base.is_symlink() or not base.is_dir():
            return []
        paths = base.rglob(pattern) if recursive else base.glob(pattern)
        result: list[Path] = []
        for path in paths:
            try:
                relative = path.relative_to(base)
            except ValueError:
                continue
            forbidden = {"conversation", "conversations", "transcript", "transcripts"}
            if forbidden & {part.lower() for part in relative.parts}:
                continue
            if path.is_symlink() or not path.is_file():
                continue
            result.append(path)
        return sorted(result, key=lambda path: path.relative_to(base).as_posix())

    def _read(self, path: Path) -> tuple[bytes, float]:
        if path.is_symlink():
            raise CatalogError("symlink_source")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        try:
            with os.fdopen(descriptor, "rb", closefd=True) as stream:
                before = os.fstat(stream.fileno())
                raw = stream.read()
                after = os.fstat(stream.fileno())
        except BaseException:
            try:
                os.close(descriptor)
            except OSError:
                pass
            raise
        identity = (before.st_dev, before.st_ino)
        if identity != (after.st_dev, after.st_ino) or (
            before.st_mtime_ns,
            before.st_size,
        ) != (after.st_mtime_ns, after.st_size):
            raise CatalogError("source_changed_during_build")
        digest = hashlib.sha256(raw).hexdigest()
        state = (
            after.st_dev,
            after.st_ino,
            after.st_mtime_ns,
            after.st_size,
            after.st_ctime_ns,
            digest,
        )
        key = os.fspath(path.absolute())
        stat_state = (
            after.st_dev,
            after.st_ino,
            after.st_mtime_ns,
            after.st_size,
            after.st_ctime_ns,
        )
        if self._stat_snapshot.get(key, stat_state) != stat_state:
            raise CatalogError("source_changed_during_build")
        if self._snapshot.get(key, state) != state:
            raise CatalogError("source_changed_during_build")
        self._snapshot[key] = state
        return raw, before.st_mtime

    def _validate_snapshot(self) -> None:
        if set(self._snapshot) != self._preflight_keys:
            raise CatalogError("source_changed_during_build")
        for name in sorted(self._snapshot):
            self._read(Path(name))

    def _input_metadata(self, metadata: dict[str, object]) -> dict[str, object]:
        allowed = {
            "id",
            "oid",
            "about",
            "evidence",
            "related",
            "superseded_by",
            "source_refs",
            "tenant",
            "privacy",
            "sensitivity",
        } | set(_METADATA_FIELDS)
        return {key: _json_value(value) for key, value in metadata.items() if key in allowed}

    def _object(
        self,
        *,
        ref: str,
        raw: bytes,
        source_path: str,
        source_mtime: float,
        frontmatter: dict[str, object],
        kind: str,
        tenant: object = None,
        privacy: object = None,
    ) -> _Object:
        canonical = _normalize_ref(ref)
        parsed = parse_object_ref(canonical)
        assert parsed is not None
        expected_kind = parsed.kind
        if kind != expected_kind and not (expected_kind == "memory" and kind == "event"):
            raise CatalogError("object_kind_mismatch")
        tags = _string_list(frontmatter.get("tags"), "tags")
        superseded = frontmatter.get("superseded_by")
        if superseded not in (None, ""):
            superseded = _normalize_ref(superseded, bare_memory=True)
        values: dict[str, object] = {
            "ref": canonical,
            "kind": kind,
            "content_hash": hashlib.sha256(raw).hexdigest(),
            "tenant": "" if tenant is None else tenant,
            "privacy": normalize_privacy(privacy),
            "tags": tags,
            "superseded_by": superseded,
        }
        for name in _METADATA_FIELDS - {"tags", "superseded_by"}:
            if name in frontmatter:
                values[name] = frontmatter[name]
        if "sensitivity" in frontmatter:
            sens_from_field = _sensitivity_field_class(frontmatter.get("sensitivity"))
            if sens_from_field is not None:
                existing_sens = values.get("sensitivity_class")
                if existing_sens is None:
                    values["sensitivity_class"] = sens_from_field
                elif isinstance(existing_sens, str):
                    values["sensitivity_class"] = _strictest_sensitivity(
                        (existing_sens, sens_from_field)
                    )
                # Leave non-string existing_sens untouched so ObjectRecord fails closed.
        merged = values.get("merged_into")
        if merged not in (None, ""):
            normalized_merged = _normalize_ref(merged)
            if not normalized_merged.startswith("concept:"):
                raise CatalogError("invalid_object_metadata")
            values["merged_into"] = normalized_merged
        try:
            record = ObjectRecord(**values)  # type: ignore[arg-type]
            metadata = {
                field.name: _json_value(getattr(record, field.name))
                for field in fields(ObjectRecord)
                if field.name in _METADATA_FIELDS
            }
            encoded = _canonical_json(metadata)
            # Validate early so sqlite is never asked to persist unsupported values.
            json.loads(encoded)
        except (TypeError, ValueError, OverflowError) as exc:
            raise CatalogError("invalid_object_metadata") from exc
        source_input = self._input_metadata(frontmatter)
        # Explicit key presence marks the rev-47 input shape across all authority
        # kinds so pre-rev-47 catalogues re-read once and never drop `sensitivity`.
        source_input.setdefault("sensitivity", None)
        if kind == "concept":
            # A complete key set marks the rev36 input shape. Older catalogs
            # re-read once; unchanged sparse concepts still reuse afterwards.
            defaults: dict[str, object] = {
                "pref_label": "",
                "alt_labels": [],
                "same_as": [],
                "merged_into": None,
            }
            for name, default in defaults.items():
                source_input.setdefault(name, default)
        return _Object(
            ref=canonical,
            kind=kind,
            content_hash=hashlib.sha256(raw).hexdigest(),
            tenant=record.tenant,
            privacy=normalize_privacy(record.privacy),
            source_path=source_path,
            source_mtime=source_mtime,
            metadata=metadata,
            input_hash=hashlib.sha256(raw).hexdigest(),
            source_input=source_input,
        )

    def _add_object(self, objects: dict[str, _Object], item: _Object) -> None:
        if item.ref in objects:
            raise CatalogError("duplicate_object_ref")
        objects[item.ref] = item

    def _scan_authority(
        self, old: _OldState
    ) -> tuple[
        dict[str, _Object],
        list[tuple[str, bytes]],
        dict[tuple[str, str, str, str], _Link],
        dict[str, str],
    ]:
        objects: dict[str, _Object] = {}
        files: list[tuple[str, bytes]] = []
        links: dict[tuple[str, str, str, str], _Link] = {}
        legacy_ids: dict[str, str] = {}
        note_paths: dict[str, str] = {}
        previous_by_path = {str(row["source_path"]): row for row in old.objects.values()}

        specifications = (
            (self.root / "memories", "*.md", False, "memory"),
            (self.root / "concepts", "*.md", True, "concept"),
            (self.root / "knowledge" / "cards", "*.md", False, "card"),
            (self.root / "attachments", "*.md", False, "attachment"),
        )
        for base, pattern, recursive, category in specifications:
            for path in self._files(base, pattern, recursive=recursive):
                raw, mtime = self._read(path)
                source_path = path.relative_to(self.root).as_posix()
                previous = previous_by_path.get(source_path)
                digest = hashlib.sha256(raw).hexdigest()
                reused = (
                    previous is not None
                    and previous["content_hash"] == digest
                    and previous["ref"] in old.source_inputs
                    and (
                        category != "concept"
                        or {"pref_label", "alt_labels", "same_as", "merged_into"}
                        <= old.source_inputs[str(previous["ref"])].keys()
                    )
                    and "sensitivity" in old.source_inputs[str(previous["ref"])]
                )
                if reused:
                    assert previous is not None
                    metadata = old.source_inputs[str(previous["ref"])]
                    ref = str(previous["ref"])
                    kind = str(previous["kind"])
                else:
                    metadata = _frontmatter(raw)
                    if category == "memory":
                        identifier = metadata.get("id")
                        if not isinstance(identifier, str):
                            raise CatalogError("missing_memory_id")
                        ref = _normalize_ref(identifier, bare_memory=True)
                        kind = "event" if is_change_event(metadata) else "memory"
                    elif category == "concept":
                        ref = _normalize_ref(metadata.get("oid"))
                        kind = "concept"
                    elif category == "card":
                        identifier = metadata.get("id")
                        ref = _normalize_ref(
                            f"card:{identifier}" if isinstance(identifier, str) else None
                        )
                        kind = "card"
                    else:
                        identifier = metadata.get("id")
                        ref = _normalize_ref(
                            f"att:{identifier}" if isinstance(identifier, str) else None
                        )
                        kind = "attachment"
                source_path = path.relative_to(self.root).as_posix()
                item = self._object(
                    ref=ref,
                    raw=raw,
                    source_path=source_path,
                    source_mtime=mtime,
                    frontmatter=metadata,
                    kind=kind,
                    tenant=metadata.get("tenant"),
                    privacy=metadata.get("privacy"),
                )
                self._add_object(objects, item)
                files.append((item.ref, raw))
                if category == "memory":
                    self._memory_links(item, metadata, objects, links)
                    self._legacy_ids(item.ref, metadata, legacy_ids)
                elif category == "card":
                    for source in _string_list(metadata.get("source_refs"), "source_refs"):
                        self._put_link(
                            links,
                            _Link(
                                relation="cites",
                                src=item.ref,
                                dst=_normalize_ref(source, bare_memory=True),
                                src_kind=item.kind,
                                dst_kind="memory",
                                origin="authored",
                                weight=1.0,
                                evidence=[],
                            ),
                        )

        for path in self._files(self.notes_root, "*.md", recursive=True):
            raw, mtime = self._read(path)
            relative = unicodedata.normalize("NFC", path.relative_to(self.notes_root).as_posix())
            if relative.startswith("./") or any(
                part in {"", ".", ".."} for part in relative.split("/")
            ):
                raise CatalogError("invalid_note_path")
            ref = _normalize_ref("kh:" + relative)
            item = self._object(
                ref=ref,
                raw=raw,
                source_path=relative,
                source_mtime=mtime,
                frontmatter={},
                kind="note",
                tenant="",
                privacy="local-private",
            )
            self._add_object(objects, item)
            files.append((item.ref, raw))
            note_paths[relative] = item.ref

        self._load_note_sidecars(objects, files, links, note_paths)
        events_path = self.root / "events.jsonl"
        if events_path.exists():
            raw, _mtime = self._read(events_path)
            files.append(("events.jsonl", raw))
        return objects, files, links, legacy_ids

    def _memory_links(
        self,
        item: _Object,
        metadata: dict[str, object],
        objects: dict[str, _Object],
        links: dict[tuple[str, str, str, str], _Link],
    ) -> None:
        for relation in ("about", "evidence", "related"):
            for target in _string_list(metadata.get(relation), relation):
                self._put_link(
                    links,
                    _Link(
                        relation=relation,
                        src=item.ref,
                        dst=_normalize_ref(target, bare_memory=relation in {"evidence", "related"}),
                        src_kind=item.kind,
                        dst_kind="unknown",
                        origin="authored",
                        weight=1.0,
                        evidence=[],
                    ),
                )
        superseded = metadata.get("superseded_by")
        if superseded not in (None, ""):
            self._put_link(
                links,
                _Link(
                    relation="superseded_by",
                    src=item.ref,
                    dst=_normalize_ref(superseded, bare_memory=True),
                    src_kind=item.kind,
                    dst_kind="memory",
                    origin="authored",
                    weight=1.0,
                    evidence=[],
                ),
            )

    def _legacy_ids(self, ref: str, metadata: dict[str, object], output: dict[str, str]) -> None:
        for tag in _string_list(metadata.get("tags"), "tags"):
            if not tag.startswith("fleet_path:") or tag.startswith(DEFAULT_CHANGE_EVENT_PREFIX):
                continue
            legacy_id = tag[len("fleet_path:") :]
            if not legacy_id:
                raise CatalogError("invalid_legacy_id")
            previous = output.setdefault(legacy_id, ref)
            # A second value is retained as a sentinel until all conflicts are sorted.
            if previous != ref:
                output[legacy_id] = previous + "\0" + ref

    def _check_legacy_conflicts(
        self, legacy_ids: dict[str, str], previous_ids: dict[str, str]
    ) -> None:
        claims: dict[str, set[str]] = {}
        for legacy_id, raw_refs in legacy_ids.items():
            refs = set(raw_refs.split("\0"))
            if legacy_id in previous_ids:
                refs.add(previous_ids[legacy_id])
            claims[legacy_id] = refs
        conflicts: list[dict[str, object]] = [
            {"legacy_id": legacy_id, "refs": sorted(refs)}
            for legacy_id, refs in sorted(claims.items())
            if len(refs) > 1
        ]
        by_ref: dict[str, set[str]] = defaultdict(set)
        for legacy_id, refs in claims.items():
            for ref in refs:
                by_ref[ref].add(legacy_id)
        for _ref, identifiers in sorted(by_ref.items()):
            if len(identifiers) > 1:
                for legacy_id in sorted(identifiers):
                    ordered_refs = sorted(claims[legacy_id])
                    if not any(item["legacy_id"] == legacy_id for item in conflicts):
                        conflicts.append({"legacy_id": legacy_id, "refs": ordered_refs})
        if conflicts:
            unique: dict[tuple[str, tuple[str, ...]], dict[str, object]] = {
                (str(item["legacy_id"]), tuple(cast(list[str], item["refs"]))): item
                for item in conflicts
            }
            ordered = sorted(
                unique.values(),
                key=lambda item: (
                    str(item["legacy_id"]),
                    cast(list[str], item["refs"]),
                ),
            )
            raise LegacyConflictError(ordered)
        # The sentinel is never allowed to escape into persistence.
        for legacy_id, ref in list(legacy_ids.items()):
            legacy_ids[legacy_id] = ref.split("\0", 1)[0]

    def _load_note_sidecars(
        self,
        objects: dict[str, _Object],
        files: list[tuple[str, bytes]],
        links: dict[tuple[str, str, str, str], _Link],
        note_paths: dict[str, str],
    ) -> None:
        expected_names = {
            hashlib.sha256(path.encode("utf-8")).hexdigest(): path for path in note_paths
        }
        for path in self._files(self.root / "note-meta", "*.md", recursive=False):
            raw, _mtime = self._read(path)
            digest = path.stem.lower()
            relative = expected_names.get(digest)
            if relative is None or path.name != digest + ".md":
                raise CatalogError("unknown_note_sidecar")
            metadata = _frontmatter(raw)
            declared = metadata.get("path")
            if declared != relative or "tenant" not in metadata or "privacy" not in metadata:
                raise CatalogError("invalid_note_sidecar")
            # catalog-store-v1 §5 (Leo 2026-11-25, 070-N47; Leo 2026-11-26 ruling):
            # a confirmed sidecar's tenant is required and must equal the vault's
            # canonical tenant value "". "default" is not an alias of "" and is a
            # tenant mismatch; this release reads no vault configuration key for it.
            raw_tenant = metadata.get("tenant")
            if not isinstance(raw_tenant, str) or raw_tenant != "":
                raise CatalogError("invalid_note_sidecar")
            tenant = ""
            # catalog-store-v1 §5 (Leo 2026-11-25, 070-N46): a confirmed sidecar's
            # privacy is required. Null, empty or whitespace-only is a missing
            # field; catalog-v1 §4 "empty -> public" does not apply here.
            raw_privacy = metadata.get("privacy")
            if raw_privacy is None or (isinstance(raw_privacy, str) and not raw_privacy.strip()):
                raise CatalogError("invalid_note_sidecar")
            privacy = normalize_privacy(raw_privacy)
            if privacy == "unknown":
                raise CatalogError("invalid_note_sidecar")
            ref = note_paths[relative]
            old = objects[ref]
            item = _Object(
                ref=old.ref,
                kind=old.kind,
                content_hash=old.content_hash,
                tenant=tenant,
                privacy=privacy,
                source_path=old.source_path,
                source_mtime=old.source_mtime,
                metadata=old.metadata,
                input_hash=hashlib.sha256(old.input_hash.encode("ascii") + raw).hexdigest(),
            )
            objects[ref] = item
            files.append((path.relative_to(self.root).as_posix(), raw))
            for target in _string_list(metadata.get("about"), "about"):
                normalized = _normalize_ref(target)
                if not normalized.startswith("concept:"):
                    raise CatalogError("invalid_note_sidecar")
                self._put_link(
                    links,
                    _Link(
                        relation="about",
                        src=ref,
                        dst=normalized,
                        src_kind="note",
                        dst_kind="concept",
                        origin="authored",
                        weight=1.0,
                        evidence=[],
                    ),
                )

    def _load_candidates(
        self,
        files: list[tuple[str, bytes]],
        links: dict[tuple[str, str, str, str], _Link],
    ) -> None:
        for path in self._files(self.root / "_candidates" / "links", "*.jsonl", recursive=False):
            raw, _mtime = self._read(path)
            files.append((path.relative_to(self.root).as_posix(), raw))
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise CatalogError("invalid_candidate") from exc
            for line in text.splitlines():
                if not line.strip():
                    continue
                try:
                    item = json.loads(
                        line,
                        parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)),
                    )
                except (ValueError, json.JSONDecodeError) as exc:
                    raise CatalogError("invalid_candidate") from exc
                if not isinstance(item, dict) or set(item) - _CANDIDATE_FIELDS:
                    raise CatalogError("invalid_candidate")
                if not _CANDIDATE_FIELDS.issuperset(item) or not _CANDIDATE_REQUIRED <= set(item):
                    raise CatalogError("invalid_candidate")
                if item.get("origin") != "candidate":
                    raise CatalogError("invalid_candidate_origin")
                relation = item.get("relation")
                if not isinstance(relation, str) or not _RELATION_NAME.fullmatch(relation):
                    raise CatalogError("invalid_candidate_relation")
                if any(
                    item.get(name) is not None and not isinstance(item.get(name), str)
                    for name in ("valid_from", "valid_to", "epistemic_max")
                ):
                    raise CatalogError("invalid_candidate_metadata")
                # catalog-store-v1 §6: sidecar evidence must be a JSON object;
                # array evidence is allowed only for the K3 imports (§3.2).
                if not isinstance(item.get("evidence"), dict):
                    raise CatalogError("invalid_candidate_evidence")
                evidence = self._candidate_evidence(item.get("evidence"))
                self._put_link(
                    links,
                    _Link(
                        relation=relation,
                        src=_normalize_ref(item.get("src")),
                        dst=_normalize_ref(item.get("dst")),
                        src_kind="unknown",
                        dst_kind="unknown",
                        origin="candidate",
                        weight=_number(item.get("weight")),
                        evidence=evidence,
                        valid_from=_json_value(item.get("valid_from")),
                        valid_to=_json_value(item.get("valid_to")),
                        epistemic_max=item.get("epistemic_max"),
                    ),
                )

    def _candidate_evidence(self, value: object) -> object:
        if isinstance(value, list):
            return [_normalize_ref(item) for item in value]
        if not isinstance(value, dict):
            raise CatalogError("invalid_candidate_evidence")

        def check(item: object) -> None:
            if isinstance(item, dict):
                for key, child in item.items():
                    if not isinstance(key, str) or key not in _PROVENANCE_KEYS:
                        raise CatalogError("invalid_candidate_evidence")
                    check(child)
            elif isinstance(item, list):
                for child in item:
                    check(child)

        check(value)
        try:
            _canonical_json(value)
        except (TypeError, ValueError) as exc:
            raise CatalogError("invalid_candidate_evidence") from exc
        return value

    def _load_k3(
        self,
        files: list[tuple[str, bytes]],
        edges_db: str | os.PathLike[str] | None,
        related_db: str | os.PathLike[str] | None,
        entities_db: str | os.PathLike[str] | None,
        objects: dict[str, _Object],
        links: dict[tuple[str, str, str, str], _Link],
    ) -> None:
        if edges_db is not None:
            for input_path in _sqlite_inputs(Path(edges_db)):
                raw, _mtime = self._read(input_path)
                files.append((f"k3/{input_path.name}", raw))
            connection = _readonly_connection(Path(edges_db))
            try:
                rows = connection.execute(
                    """
                    SELECT relation, source, target, source_kind, target_kind,
                           valid_from, valid_to, epistemic_max FROM edges
                    """
                )
                for row in rows:
                    self._put_link(
                        links,
                        _Link(
                            relation=str(row["relation"]),
                            src=self._edge_ref(row["source"], row["source_kind"]),
                            dst=self._edge_ref(row["target"], row["target_kind"]),
                            src_kind=str(row["source_kind"]),
                            dst_kind=str(row["target_kind"]),
                            origin="authored",
                            weight=1.0,
                            evidence=[],
                            valid_from=row["valid_from"],
                            valid_to=row["valid_to"],
                            epistemic_max=row["epistemic_max"],
                        ),
                    )
            except sqlite3.Error as exc:
                raise CatalogError("invalid_edges_database") from exc
            finally:
                connection.close()
        if related_db is not None:
            for input_path in _sqlite_inputs(Path(related_db)):
                raw, _mtime = self._read(input_path)
                files.append((f"k3/{input_path.name}", raw))
            connection = _readonly_connection(Path(related_db))
            try:
                for row in connection.execute(
                    """
                    SELECT src_source, src_id, dst_source, dst_id, method, score, evidence
                    FROM related_edges
                    """
                ):
                    try:
                        evidence = json.loads(row["evidence"])
                    except (TypeError, ValueError) as exc:
                        raise CatalogError("invalid_related_database") from exc
                    if not isinstance(evidence, dict):
                        raise CatalogError("invalid_related_database")
                    evidence.setdefault("method", str(row["method"]))
                    self._candidate_evidence(evidence)
                    self._put_link(
                        links,
                        _Link(
                            relation="related",
                            src=self._related_ref(row["src_source"], row["src_id"]),
                            dst=self._related_ref(row["dst_source"], row["dst_id"]),
                            src_kind="unknown",
                            dst_kind="unknown",
                            origin="derived",
                            weight=_number(row["score"]),
                            evidence=evidence,
                        ),
                    )
            except sqlite3.Error as exc:
                raise CatalogError("invalid_related_database") from exc
            finally:
                connection.close()
        if entities_db is not None:
            for input_path in _sqlite_inputs(Path(entities_db)):
                raw, _mtime = self._read(input_path)
                files.append((f"k3/{input_path.name}", raw))
            connection = _readonly_connection(Path(entities_db))
            try:
                for row in connection.execute("SELECT entity, memory_id FROM entities"):
                    entity = str(row["entity"])
                    destination = entity if entity.startswith("concept:") else "concept:" + entity
                    self._put_link(
                        links,
                        _Link(
                            relation="about",
                            src=_normalize_ref(row["memory_id"], bare_memory=True),
                            dst=_normalize_ref(destination),
                            src_kind="memory",
                            dst_kind="concept",
                            origin="derived",
                            weight=1.0,
                            evidence={"entity": entity},
                        ),
                    )
            except sqlite3.Error as exc:
                raise CatalogError("invalid_entities_database") from exc
            finally:
                connection.close()
        # Resolve kinds only after every source object is known.
        for key, link in list(links.items()):
            links[key] = self._resolve_link_kinds(link, objects)

    def _edge_ref(self, value: object, kind: object) -> str:
        if kind == "memory":
            return _normalize_ref(value, bare_memory=True)
        if kind == "note" and isinstance(value, str) and not value.startswith("kh:"):
            return _normalize_ref("kh:" + value)
        if kind == "concept" and isinstance(value, str) and not value.startswith("concept:"):
            return _normalize_ref("concept:" + value)
        if kind == "attachment" and isinstance(value, str) and not value.startswith("att:"):
            return _normalize_ref("att:" + value)
        return _normalize_ref(value)

    def _related_ref(self, source: object, identifier: object) -> str:
        if not isinstance(identifier, str):
            raise CatalogError("invalid_related_ref")
        if source in {"memory", "memories"}:
            return _normalize_ref(identifier, bare_memory=True)
        if source in {"note", "notes", "notes_sections"}:
            return _normalize_ref(
                identifier if identifier.startswith("kh:") else "kh:" + identifier
            )
        if source in {"concept", "concepts"}:
            return _normalize_ref(
                identifier if identifier.startswith("concept:") else "concept:" + identifier
            )
        return _normalize_ref(identifier)

    def _resolve_link_kinds(self, link: _Link, objects: dict[str, _Object]) -> _Link:
        def kind(ref: str, current: str) -> str:
            parsed = parse_object_ref(ref)
            if parsed is None:
                raise CatalogError("invalid_object_ref")
            actual = objects[ref].kind if ref in objects else parsed.kind
            if (
                current != "unknown"
                and current != actual
                and not (current == "memory" and actual == "event")
            ):
                raise CatalogError("object_kind_mismatch")
            return actual

        return _Link(
            relation=link.relation,
            src=link.src,
            dst=link.dst,
            src_kind=kind(link.src, link.src_kind),
            dst_kind=kind(link.dst, link.dst_kind),
            origin=link.origin,
            weight=link.weight,
            evidence=link.evidence,
            valid_from=link.valid_from,
            valid_to=link.valid_to,
            epistemic_max=link.epistemic_max,
        )

    def _put_link(self, links: dict[tuple[str, str, str, str], _Link], link: _Link) -> None:
        if link.origin not in {"authored", "derived", "candidate"}:
            raise CatalogError("invalid_link_origin")
        if not _RELATION_NAME.fullmatch(link.relation):
            raise CatalogError("invalid_relation")
        # Validate endpoint syntax even for links loaded before source objects.
        if _normalize_ref(link.src) != link.src or _normalize_ref(link.dst) != link.dst:
            raise CatalogError("invalid_object_ref")
        _number(link.weight)
        try:
            _canonical_json(link.evidence)
            _canonical_json(_json_value(link.valid_from))
            _canonical_json(_json_value(link.valid_to))
        except (TypeError, ValueError) as exc:
            raise CatalogError("invalid_link_metadata") from exc
        previous = links.get(link.key)
        if previous is not None and previous != link:
            raise CatalogError("duplicate_link_conflict")
        links[link.key] = link

    def _relations(self, files: list[tuple[str, bytes]]) -> frozenset[str]:
        names = set(_RELATIONS)
        candidates = (self.root / "ontology" / "relations.yaml", self.root / "relations.yaml")
        for path in candidates:
            if not path.exists() or path.is_symlink():
                continue
            raw, _mtime = self._read(path)
            files.append((path.relative_to(self.root).as_posix(), raw))
            names = set()
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise CatalogError("invalid_relation_registry") from exc
            # Only relation names are needed; nested registry YAML is not persisted.
            found = re.findall(r"(?m)^\s*-\s+name:\s*([a-z][a-z0-9_]{0,127})\s*$", text)
            if not found:
                raise CatalogError("invalid_relation_registry")
            names.update(found)
        return frozenset(names)

    def _meta_items_sha256(self, meta_index: object) -> str | None:
        if meta_index is None:
            return None
        value = getattr(meta_index, "items_sha256", None)
        if isinstance(value, str):
            if not re.fullmatch(r"[0-9a-f]{64}", value):
                raise CatalogError("invalid_meta_index")
            return value
        if isinstance(meta_index, (str, os.PathLike)):
            if isinstance(meta_index, str) and re.fullmatch(r"[0-9a-f]{64}", meta_index):
                return meta_index
            try:
                raw, _mtime = self._read(Path(meta_index))
                meta_index = json.loads(raw)
            except (OSError, ValueError) as exc:
                raise CatalogError("invalid_meta_index") from exc
        if not isinstance(meta_index, Mapping):
            raise CatalogError("invalid_meta_index")
        direct = meta_index.get("items_sha256")
        if isinstance(direct, str):
            if not re.fullmatch(r"[0-9a-f]{64}", direct):
                raise CatalogError("invalid_meta_index")
            return direct
        items = meta_index.get("items")
        if not isinstance(items, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("path"), str) for item in items
        ):
            raise CatalogError("invalid_meta_index")
        ordered = sorted(items, key=lambda item: (item["path"], _canonical_json(item)))
        return hashlib.sha256(_canonical_json(ordered).encode("utf-8")).hexdigest()

    def _event_tombstones(self, old: _OldState) -> set[tuple[str, str, str]]:
        tombstones = set(old.tombstones)
        markers: list[tuple[Tombstone, str, bool]] = []
        for ref, reason, stamp in sorted(tombstones):
            markers.append((Tombstone(ref=ref, reason=reason, time=stamp), stamp, False))

        path = self.root / "events.jsonl"
        if not path.exists():
            return tombstones
        raw, _mtime = self._read(path)
        privacy_profile = AdmissionProfile(
            name="projection",
            stage="build",
            kind_set=_PROJECTION_KINDS,
            exclude_stubbed=False,
            exclude_tiers=(),
            exclude_lifecycle=(),
            skip_privacy=frozenset({"local-private", "unknown"}),
        )
        for line in raw.decode("utf-8").splitlines():
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise CatalogError("invalid_event_log") from exc
            if not isinstance(event, dict):
                raise CatalogError("invalid_event_log")
            kind = event.get("kind")
            ref = _normalize_ref(event.get("memory_id"), bare_memory=True)
            stamp = str(event.get("timestamp") or "1970-01-01T00:00:00Z")
            if kind in {"delete", "external_delete", "forget"}:
                markers.append((Tombstone(ref=ref, reason="deleted", time=stamp), stamp, False))
            elif kind == "supersede":
                markers.append((Tombstone(ref=ref, reason="retired", time=stamp), stamp, False))
            elif kind in {"update", "external_edit"}:
                details = event.get("details")
                after_hash = event.get("after_hash")
                required = ("privacy", "lifecycle", "superseded_by", "valid_to")
                if (
                    not isinstance(details, dict)
                    or type(details.get("admission_snapshot")) is not int
                    or details.get("admission_snapshot") != 1
                    or any(not isinstance(details.get(field), str) for field in required)
                    or not isinstance(after_hash, str)
                    or re.fullmatch(r"[0-9a-f]{64}", after_hash) is None
                ):
                    continue
                parsed = parse_object_ref(ref)
                assert parsed is not None
                event_time = Tombstone(ref=ref, reason="snapshot", time=stamp).time
                resolve_profile = AdmissionProfile(
                    name="projection",
                    stage="resolve",
                    kind_set=_PROJECTION_KINDS,
                    now=event_time,
                )
                privacy_record = ObjectRecord(
                    ref=ref,
                    kind=parsed.kind,
                    content_hash=after_hash,
                    privacy=details["privacy"],
                    join_status="ok",
                )
                lifecycle_record = ObjectRecord(
                    ref=ref,
                    kind=parsed.kind,
                    content_hash=after_hash,
                    privacy="public",
                    lifecycle=details["lifecycle"] or "active",
                    superseded_by=details["superseded_by"],
                    valid_to="",
                    join_status="ok",
                )
                expiry_record = ObjectRecord(
                    ref=ref,
                    kind=parsed.kind,
                    content_hash=after_hash,
                    privacy="public",
                    lifecycle="active",
                    superseded_by="",
                    valid_to=details["valid_to"],
                    join_status="ok",
                )
                verdicts = (
                    admit(privacy_record, privacy_profile),
                    admit(lifecycle_record, resolve_profile),
                    admit(expiry_record, resolve_profile),
                )
                reasons = {
                    verdict.reason.removeprefix("filtered_")
                    for verdict in verdicts
                    if verdict.reason is not None
                }
                if reasons:
                    for reason in sorted(reasons):
                        markers.append(
                            (Tombstone(ref=ref, reason=reason, time=stamp), stamp, False)
                        )
                else:
                    markers.append((Tombstone(ref=ref, reason="restored", time=stamp), stamp, True))
            elif kind in {"create", "memory_restore"}:
                markers.append((Tombstone(ref=ref, reason="restored", time=stamp), stamp, True))

        # Fold by event time, not log order. Restores win ties and clear all older history.
        tombstones.clear()
        for marker, stamp, restored in sorted(
            markers,
            key=lambda item: (item[0].time, item[2], str(item[0].ref), item[0].reason, item[1]),
        ):
            ref = str(marker.ref)
            if restored:
                tombstones = {row for row in tombstones if row[0] != ref}
            else:
                tombstones.add((ref, marker.reason, stamp))
        return tombstones

    def _admission_counts(self, objects: dict[str, _Object]) -> dict[str, object]:
        admitted = 0
        skipped: dict[str, int] = {}
        profile = AdmissionProfile(
            name="projection",
            stage="build",
            kind_set=tuple(kind for kind in _PROJECTION_KINDS if kind != "event"),
        )
        for item in sorted(objects.values(), key=lambda value: value.ref):
            values = dict(item.metadata)
            values.update(
                ref=item.ref,
                kind=item.kind,
                content_hash=item.content_hash,
                tenant=item.tenant,
                privacy=item.privacy,
            )
            record = ObjectRecord(**values)  # type: ignore[arg-type]
            verdict = admit(record, profile)
            if verdict.kept:
                admitted += 1
            else:
                reason = verdict.reason or "unknown"
                skipped[reason] = skipped.get(reason, 0) + 1
        return {"admitted": admitted, "skipped": dict(sorted(skipped.items()))}

    def _write_database(
        self,
        *,
        temporary: Path,
        objects: dict[str, _Object],
        links: dict[tuple[str, str, str, str], _Link],
        legacy_ids: dict[str, str],
        old: _OldState,
        generation: int,
        authority_head: str,
        memory_meta_items_sha256: str,
    ) -> None:
        self._remove_temporary(temporary)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(temporary, flags, 0o600)
        os.close(descriptor)
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(temporary)
            connection.execute("PRAGMA journal_mode=DELETE")
            create_schema(connection)
            connection.execute("BEGIN")
            connection.executemany(
                """
                INSERT INTO objects(
                    ref, kind, tenant, privacy, content_hash, input_hash,
                    source_path, source_mtime, metadata
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        item.ref,
                        item.kind,
                        item.tenant,
                        item.privacy,
                        item.content_hash,
                        item.input_hash,
                        item.source_path,
                        item.source_mtime,
                        _canonical_json(item.metadata),
                    )
                    for item in sorted(objects.values(), key=lambda value: value.ref)
                ],
            )
            connection.executemany(
                "INSERT INTO meta(key, value) VALUES (?, ?)",
                [
                    (
                        "input:" + item.ref,
                        _canonical_json(item.source_input or {}),
                    )
                    for item in sorted(objects.values(), key=lambda value: value.ref)
                ],
            )
            connection.executemany(
                """
                INSERT INTO links(
                    relation, src, dst, src_kind, dst_kind, origin, weight, evidence,
                    valid_from, valid_to, epistemic_max
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        link.relation,
                        link.src,
                        link.dst,
                        link.src_kind,
                        link.dst_kind,
                        link.origin,
                        link.weight,
                        _canonical_json(link.evidence),
                        _json_value(link.valid_from),
                        _json_value(link.valid_to),
                        link.epistemic_max,
                    )
                    for link in sorted(links.values(), key=lambda value: value.key)
                ],
            )
            connection.executemany(
                "INSERT INTO legacy_ids(legacy_id, ref) VALUES (?, ?)",
                sorted(legacy_ids.items()),
            )

            # Preserve producer history and replay lifecycle events over it.
            tombstones = self._event_tombstones(old)
            connection.executemany(
                "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
                sorted(tombstones),
            )

            for row in old.projections:
                if row["name"] != _SHADOW_NAME:
                    connection.execute(
                        """
                        INSERT INTO projections(
                            name, kind_set, generation, built_at, authority_head,
                            embedder_fingerprint, counts, status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        tuple(row),
                    )
            counts = self._admission_counts(objects)
            connection.execute(
                """
                INSERT INTO projections(
                    name, kind_set, generation, built_at, authority_head,
                    embedder_fingerprint, counts, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'ok')
                """,
                (
                    _SHADOW_NAME,
                    _canonical_json(_PROJECTION_KINDS),
                    generation,
                    _utc_now(),
                    authority_head,
                    "0" * 64,
                    _canonical_json(counts),
                ),
            )
            connection.executemany(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                [
                    ("authority_head", authority_head),
                    ("memory_meta_items_sha256", memory_meta_items_sha256),
                ],
            )
            _validate_accounting(connection, len(objects))
            connection.commit()
            connection.close()
            connection = None
            with temporary.open("rb") as stream:
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
        except BaseException:
            if connection is not None:
                try:
                    connection.rollback()
                finally:
                    connection.close()
            self._remove_temporary(temporary)
            raise

    @staticmethod
    def _remove_temporary(path: Path) -> None:
        for candidate in (
            path,
            path.with_name(path.name + "-wal"),
            path.with_name(path.name + "-shm"),
        ):
            try:
                candidate.unlink()
            except FileNotFoundError:
                pass


__all__ = [
    "BuildResult",
    "CatalogBuilder",
    "CatalogError",
    "LegacyConflictError",
    "_validate_accounting",
]
