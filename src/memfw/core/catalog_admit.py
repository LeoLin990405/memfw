"""Thin mappings from MemFW documents to catalog-v1 records and profiles."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from contextlib import AbstractContextManager, closing
from datetime import datetime
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ..ports.privacy import (
    LEGACY_PRIVACY_FALLBACK,
    PrivacyLevel,
    legacy_default,
    missing_like,
    sensitivity_key_levels,
    strictest,
    unified_read_level,
)
from .models import MemoryDocument
from .privacy_snapshot import privacy_inputs

if TYPE_CHECKING:
    from memfw_catalog_contract import AdmissionProfile, ObjectRecord, Tombstone

try:
    _contract = import_module("memfw_catalog_contract")
except ModuleNotFoundError as exc:
    if exc.name != "memfw_catalog_contract":
        raise
    # Wheels include the same contract sources in a private namespace.
    _contract = import_module("memfw._catalog_contract")

if not TYPE_CHECKING:
    AdmissionProfile = _contract.AdmissionProfile
    ObjectRecord = _contract.ObjectRecord
    Tombstone = _contract.Tombstone

catalog_normalize_privacy = _contract.normalize_privacy


def object_record_from_document(
    document: MemoryDocument,
    *,
    legacy_privacy: str = "",
    tombstone: Tombstone | None = None,
    join_status: str = "ok",
) -> ObjectRecord:
    """Map every admission field without applying a rule of our own."""

    privacy = document.privacy if document.privacy is not None else legacy_privacy
    return ObjectRecord(
        ref=f"mem:{document.id}",
        kind="memory",
        tenant=document.tenant,
        source=document.source,
        privacy=privacy,
        sensitivity_private=False,
        status=document.status,
        lifecycle=getattr(document, "lifecycle", None),
        superseded_by=document.superseded_by,
        valid_from=document.valid_from,
        valid_to=document.valid_to,
        valid_until=getattr(document, "valid_until", None),
        created_at=document.created_at,
        tier=document.tier.value,
        is_stub=document.is_stub,
        layer=document.layer.value,
        version=document.version,
        lifecycle_join="",
        meta_valid_to=None,
        join_status=join_status,
        tags=tuple(document.tags),
        type=document.type,
        epistemic=document.epistemic,
        causal=document.causal,
        tombstone=tombstone,
    )


def object_record_from_metadata(
    memory_id: str,
    metadata: dict[str, Any],
    *,
    legacy_privacy: str = "",
    effective_privacy: str | None = None,
    tags_left_to_contract: bool = False,
    tombstone: Tombstone | None = None,
    join_status: str = "ok",
) -> ObjectRecord:
    """Map readonly metadata, using its resolved MM0 privacy when supplied.

    ``tags_left_to_contract=True`` (fix070r3 C1, catalog-v1 §4 "Tag class
    matching", Leo 2026-11-26): ``effective_privacy`` was resolved without any
    ``privacy:``/``sensitivity:`` tag, so every tag stays for the contract and
    the tag verdict is the contract's alone (strictest still wins).

    ``effective_privacy`` already includes missing/empty ``privacy`` handling,
    the vault legacy default and every privacy/sensitivity label. In that mode
    the raw labels must not be interpreted a second time by the contract.
    """

    raw_tags = metadata.get("tags")
    tags = tuple(raw_tags) if isinstance(raw_tags, list) else ()
    resolved = effective_privacy is not None
    if resolved:
        tags = tuple(
            tag
            for tag in tags
            if tags_left_to_contract
            or not isinstance(tag, str)
            # Drop exactly the tags MM0 already counted (read_path tag_levels:
            # no trimming). Others stay for the contract (catalog-v1 §4,
            # 070-N45), which can only make the result stricter.
            or not str(tag).lower().startswith(("privacy:", "sensitivity:"))
        )
    return ObjectRecord(
        ref=f"mem:{memory_id}",
        kind="memory",
        tenant=str(metadata.get("tenant") or ""),
        source=str(metadata.get("source") or ""),
        privacy=(
            effective_privacy
            if resolved
            else (
                metadata.get("privacy") if metadata.get("privacy") is not None else legacy_privacy
            )
        ),
        sensitivity_private=(
            False if resolved else bool(metadata.get("sensitivity_private", False))
        ),
        sensitivity_class=None if resolved else metadata.get("sensitivity_class"),
        status=metadata.get("status", "unconfirmed"),
        lifecycle=metadata.get("lifecycle"),
        superseded_by=metadata.get("superseded_by"),
        valid_from=metadata.get("valid_from"),
        valid_to=metadata.get("valid_to"),
        valid_until=metadata.get("valid_until"),
        created_at=metadata.get("created_at"),
        tier=str(metadata.get("tier") or "hot"),
        is_stub=bool(metadata.get("is_stub", False)),
        layer=str(metadata.get("layer") or "current"),
        version=metadata.get("version"),
        lifecycle_join=metadata.get("lifecycle_join", ""),
        meta_valid_to=metadata.get("meta_valid_to"),
        join_status=join_status,
        tags=tags,
        type=metadata.get("type"),
        epistemic=metadata.get("epistemic"),
        causal=metadata.get("causal"),
        tombstone=tombstone,
    )


def catalog_database_path(database: str | Path) -> Path:
    """The catalog file a configured ``MEMFW_CATALOG_DB`` value names.

    ``~`` is expanded, a relative value is taken against the current directory
    and symlinks are resolved. Every reader of the catalog's tombstones and
    every cache keyed on that catalog (``memfw.cjk_joint_admission``) goes
    through this one resolver, so the file a cache watches is the file the
    admission opens.
    """

    return Path(database).expanduser().resolve()


def _has_active_sqlite_sidecar(path: Path) -> bool:
    for suffix in ("-wal", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        try:
            if sidecar.is_symlink() or (sidecar.exists() and sidecar.stat().st_size > 0):
                return True
        except OSError:
            return True
    return False


def active_tombstones(
    database: str | Path,
    *,
    strict_readonly: bool = False,
    diagnostic: bool = False,
) -> dict[str, Tombstone]:
    """Read the catalog's active tombstones without opening a writable database.

    The catalog stores only active markers in ``tombstones``. Multiple historical
    rows for one ref collapse to the newest valid marker; any read or validation
    error is propagated so the caller can fail closed.
    """

    raw_path = Path(database).expanduser()
    reader: AbstractContextManager[sqlite3.Connection]
    if diagnostic:
        # The status overview's guarded opener (status add-status-overview).
        from memfw.core.status_sqlite import open_status_database

        reader = open_status_database(raw_path)
    else:
        if strict_readonly:
            try:
                if (
                    raw_path.is_symlink()
                    or not raw_path.is_file()
                    or _has_active_sqlite_sidecar(raw_path)
                ):
                    raise sqlite3.OperationalError("strict_readonly_refused_catalog")
                db_path = catalog_database_path(database)
                if _has_active_sqlite_sidecar(db_path):
                    raise sqlite3.OperationalError("strict_readonly_refused_catalog")
            except OSError as exc:
                raise sqlite3.OperationalError("strict_readonly_refused_catalog") from exc
            uri = f"{db_path.as_uri()}?mode=ro&immutable=1"
        else:
            # fix-cjk r4: the one resolver the joint-admission cache also signs.
            db_path = catalog_database_path(database)
            suffix = (
                "?mode=ro&immutable=1" if not _has_active_sqlite_sidecar(db_path) else "?mode=ro"
            )
            uri = f"{db_path.as_uri()}{suffix}"
        reader = closing(sqlite3.connect(uri, uri=True, timeout=5))
    with reader as connection:
        connection.execute("PRAGMA query_only=ON")
        rows = connection.execute("SELECT ref, reason, time FROM tombstones").fetchall()
    latest: dict[str, Tombstone] = {}
    for ref, reason, stamp in rows:
        marker = Tombstone(ref=ref, reason=reason, time=stamp)
        key = str(marker.ref)
        previous = latest.get(key)
        if previous is None or (
            isinstance(marker.time, datetime)
            and isinstance(previous.time, datetime)
            and marker.time >= previous.time
        ):
            latest[key] = marker
    return latest


def _resolved_privacy(
    document: MemoryDocument,
    privacy: Any,
    present: bool | None,
    *,
    unified: bool = False,
) -> tuple[Any, bool | None]:
    """Explicit ``present`` wins. Otherwise the bound raw snapshot when unified.

    ``present is None`` and ``unified=True`` prefer ``privacy_inputs`` so
    absent/null vs empty/non-string fields keep exact YAML presence. With
    ``unified=False``, fall back to ``(document.privacy, None)`` (baseline).
    """

    if present is not None:
        return privacy, present
    if unified:
        raw, bound = privacy_inputs(document)
        if bound is not None and (privacy is None or privacy == document.privacy):
            return raw, bound
    if privacy is None:
        return document.privacy, None
    return privacy, None


def _privacy_object_record(
    document: MemoryDocument,
    *,
    legacy: str = LEGACY_PRIVACY_FALLBACK,
    extra_level: str | None = None,
    unified: bool = False,
    privacy: Any = None,
    present: bool | None = None,
) -> ObjectRecord | None:
    """Build a minimal ``ObjectRecord`` carrying all privacy inputs for ``admit()``.

    MM0 compatibility bridge: top-level ``sensitivity: private`` is pre-mapped
    via ``sensitivity_key_levels`` to ``local-private`` so local-only exports
    with ``clearance="public,shared,local-private"`` keep MM0 round-trip
    compatibility while still strictly rejecting it under ``public``,
    ``public,shared``, and ``off_host=True``. All ``privacy:``/``sensitivity:``
    tags pass through raw for ``catalog-v1`` §4 literal matching inside ``admit()``.
    """

    raw, present_flag = _resolved_privacy(document, privacy, present, unified=unified)
    classified: str
    # Empty, whitespace, and non-string values become ``local-private``
    # even when the legacy default is public. Absent and YAML null take
    # that default. Present strings, including ``none`` and ``null``, stay
    # raw so ``admit()`` keeps the catalogue spelling. Tags still tighten.
    if unified and missing_like(raw, present=present_flag):
        classified = unified_read_level(
            raw,
            (),
            present=present_flag,
            legacy=legacy,
            unified=True,
        )
    elif present_flag is False or raw is None:
        classified = legacy_default(legacy)
    elif isinstance(raw, str):
        classified = raw
    elif isinstance(document.privacy, str):
        classified = document.privacy
    else:
        classified = legacy_default(legacy)
    extra_levels: list[str] = list(sensitivity_key_levels(document.top_level_sensitivity))
    if extra_level is not None and extra_level != "none":
        extra_levels.append(extra_level)
    sensitivity_class: str | None = strictest(extra_levels) if extra_levels else None
    try:
        return ObjectRecord(
            ref=f"mem:{document.id}",
            kind="memory",
            tenant=document.tenant,
            source=document.source,
            privacy=classified,
            sensitivity_private=False,
            sensitivity_class=sensitivity_class,
            join_status="ok",
            tags=tuple(document.tags),
        )
    except (TypeError, ValueError):
        return None


def _admit_privacy_clearance(obj: ObjectRecord, clearance: frozenset[str]) -> bool:
    skip_privacy = tuple(
        level
        for level in ("public", "shared", "local-private", "unknown")
        if level not in clearance
    )
    profile = AdmissionProfile(
        name="projection",
        stage="build",
        kind_set=("memory", "event"),
        include_change_events=True,
        exclude_stubbed=False,
        exclude_tiers=(),
        exclude_lifecycle=(),
        skip_privacy=skip_privacy,
        off_host=False,
    )
    return _contract.admit(obj, profile).reason is None


def admit_document_for_clearance(
    document: MemoryDocument,
    clearance: frozenset[str],
    *,
    legacy: str = LEGACY_PRIVACY_FALLBACK,
    extra_level: str | None = None,
    unified: bool = False,
) -> bool:
    """Decide clearance admission strictly through ``memfw_catalog_contract.admit()``."""

    obj = _privacy_object_record(document, legacy=legacy, extra_level=extra_level, unified=unified)
    if obj is None:
        return False
    return _admit_privacy_clearance(obj, clearance)


def document_privacy_class(
    document: MemoryDocument,
    *,
    legacy: str = LEGACY_PRIVACY_FALLBACK,
    extra_level: str | None = None,
    unified: bool = False,
    privacy: Any = None,
    present: bool | None = None,
) -> PrivacyLevel:
    """Resolve a document's canonical privacy class via ``memfw_catalog_contract.admit()``."""

    obj = _privacy_object_record(
        document,
        legacy=legacy,
        extra_level=extra_level,
        unified=unified,
        privacy=privacy,
        present=present,
    )
    if obj is None:
        return "unknown"
    for level in ("public", "shared", "local-private"):
        if _admit_privacy_clearance(obj, frozenset({level})):
            return level
    return "unknown"


def compat_profile(
    *,
    tenant: str,
    clearance: frozenset[str] | None,
    as_of: datetime | None = None,
    include_history: bool = False,
    check_privacy: bool = False,
) -> AdmissionProfile:
    """Compat settings only; no new lifecycle rule is introduced by this helper."""

    return AdmissionProfile(
        name="compat",
        tenant=tenant,
        clearance=clearance,
        as_of=as_of,
        include_history=include_history,
        check_privacy=check_privacy,
        check_status=False,
        drop_archived=False,
        temporal_mode="index",
        disputed_weight=1.0,
    )


_PUBLIC_ONLY = frozenset({"public"})
_PUBLIC_OR_SHARED = frozenset({"public", "shared"})
_ALL_LOCAL = frozenset({"public", "shared", "local-private"})


def admit_privacy_values(
    privacy: Any,
    tags: Any,
    *,
    clearance: frozenset[str] | None,
    legacy_privacy: str,
    sensitivity: Any = None,
    present: bool | None = None,
    unified: bool = False,
) -> bool:
    """Judge privacy through ``memfw_catalog_contract.admit()`` (catalog-v1 §4).

    Field-level privacy (including vault ``legacy_privacy_default`` for an
    absent ``privacy`` field and any top-level ``sensitivity`` key) is resolved
    without counting tags; every ``privacy:`` / ``sensitivity:`` tag is left to
    ``catalog-v1`` ``admit()`` so literal tag matching and strictest-wins live
    in the single contract implementation.  Note: MM0 ``field_level`` treats
    present ``""`` / ``"none"`` / ``"null"`` privacy fields as ``unknown``
    (stricter than the §4 field table, matching ``readonly._catalog_admit_document``).
    """

    if clearance is None:
        return True
    if tags is None or isinstance(tags, (str, bytes, bytearray, Mapping)):
        return False
    try:
        frozen_tags = tuple(tags)
    except TypeError:
        return False
    from memfw.ports.privacy import unified_read_level

    field_privacy = unified_read_level(
        privacy,
        (),
        present=present,
        legacy=legacy_privacy,
        sensitivity=sensitivity,
        unified=unified,
    )
    try:
        record = ObjectRecord(
            ref="mem:privacy-check",
            kind="memory",
            tenant="",
            privacy=field_privacy,
            tags=frozen_tags,
        )
        profile = AdmissionProfile(
            name="compat",
            tenant="",
            clearance=clearance,
            include_history=True,
            include_change_events=True,
            check_privacy=True,
            check_status=False,
            drop_archived=False,
            temporal_mode="index",
            disputed_weight=1.0,
        )
        verdict = _contract.admit(record, profile)
    except (TypeError, ValueError, UnicodeError, OverflowError):
        return False
    return bool(verdict.kept)


def admit_document_privacy(
    document: MemoryDocument,
    *,
    clearance: frozenset[str] | None,
    legacy_privacy: str,
    unified: bool = False,
    privacy: Any = None,
    present: bool | None = None,
) -> bool:
    """Judge one memory document's privacy through ``memfw_catalog_contract.admit()``."""

    raw, present_flag = _resolved_privacy(document, privacy, present, unified=unified)
    return admit_privacy_values(
        raw,
        document.tags,
        clearance=clearance,
        legacy_privacy=legacy_privacy,
        sensitivity=document.top_level_sensitivity,
        present=present_flag,
        unified=unified,
    )


def contract_privacy_band(
    privacy: Any,
    tags: Any,
    *,
    legacy_privacy: str,
    sensitivity: Any = None,
    present: bool | None = None,
    unified: bool = False,
) -> Literal["public", "shared", "local-private", "unknown"]:
    """Derive ``public`` / ``shared`` / ``local-private`` / ``unknown`` solely via ``admit()``."""

    if tags is None or isinstance(tags, (str, bytes, bytearray, Mapping)):
        return "unknown"
    try:
        frozen_tags = tuple(tags)
    except TypeError:
        return "unknown"
    if admit_privacy_values(
        privacy,
        frozen_tags,
        clearance=_PUBLIC_ONLY,
        legacy_privacy=legacy_privacy,
        sensitivity=sensitivity,
        present=present,
        unified=unified,
    ):
        return "public"
    if admit_privacy_values(
        privacy,
        frozen_tags,
        clearance=_PUBLIC_OR_SHARED,
        legacy_privacy=legacy_privacy,
        sensitivity=sensitivity,
        present=present,
        unified=unified,
    ):
        return "shared"
    if admit_privacy_values(
        privacy,
        frozen_tags,
        clearance=_ALL_LOCAL,
        legacy_privacy=legacy_privacy,
        sensitivity=sensitivity,
        present=present,
        unified=unified,
    ):
        return "local-private"
    return "unknown"


def vault_content_head(root: Path) -> str:
    """QMD's content-head algorithm over vault memory bytes, without lifecycle metadata."""

    files = [
        (path.stem, path.read_bytes())
        for path in sorted((root / "memories").glob("*.md"))
        if path.is_file()
    ]
    return str(_contract.authority_content_head(files, "unavailable"))


def registered_projection_health(
    database: str | Path, *, strict_readonly: bool = False
) -> list[dict[str, Any]]:
    """Load registered projection health without coupling the runtime to the catalog package."""

    registration = import_module("memfw_catalog.registration")
    if strict_readonly:
        return list(
            registration.retrieval_health(database, include_placement=False, strict_readonly=True)
        )
    return list(registration.retrieval_health(database, include_placement=False))
