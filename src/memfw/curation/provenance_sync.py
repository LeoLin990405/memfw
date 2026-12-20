"""Source-Edit Zero-Gap ``stale`` Grace Window & Zero-LLM Pointer Migration.

Inspired by Mirabase's zero-gap provenance reconciliation:

1. **Zero-LLM Quote-Hash Pointer Migration**: when a source document advances
   from ``old_version`` to ``new_version``, any derived memory/card whose
   normalized verbatim quote still appears in ``new_text`` is deterministically
   re-pointed to ``new_version`` with zero LLM calls.
2. **Zero-Gap ``stale`` Grace Window**: derived items whose quote was altered
   or removed transition to ``status="stale"`` with ``stale_since`` and
   ``stale_grace_until`` (default 6h). They remain recall-eligible during the
   grace window so live agents never experience a recall vacuum while
   re-extraction runs, and are retired once the grace window expires or
   atomically replaced via :func:`replace_stale_atomically`.
3. **Multi-Source Conflict Preservation**: conflicting claims for the same
   ``claim_key`` across distinct ``source_path``s are preserved side-by-side
   with explicit ``conflict_sources`` instead of silently overwriting.

Stdlib only (L3 capability purity).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final

DEFAULT_STALE_GRACE_HOURS: Final[int] = 6
VALID_RECORD_STATUSES: Final[frozenset[str]] = frozenset(
    {"active", "stale", "replaced", "retired"}
)

_WHITESPACE_RE = re.compile(r"\s+")


def normalize_quote(text: str) -> str:
    """Collapse consecutive whitespace so formatting edits don't falsely stale quotes."""

    return _WHITESPACE_RE.sub(" ", text).strip()


def quote_hash(text: str) -> str:
    """Return ``sha256:<hex>`` of the normalized quote."""

    normalized = normalize_quote(text)
    return "sha256:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _parse_iso(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith(("Z", "z")):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _utc_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class DerivedRecord:
    """A derived memory or knowledge card anchored to a source quote & version."""

    id: str
    source_path: str
    source_version: int
    quote: str
    quote_hash: str
    claim_key: str | None = None
    claim_value: str | None = None
    status: str = "active"
    stale_since: str | None = None
    stale_grace_until: str | None = None
    replaced_by: str | None = None
    conflict_sources: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.status not in VALID_RECORD_STATUSES:
            raise ValueError(f"invalid record status: {self.status!r}")
        if self.source_version < 0:
            raise ValueError("source_version must be >= 0")

    def is_recallable(self, *, now: datetime | None = None) -> bool:
        """True if this record should still be served to recall."""

        if self.status == "active":
            return True
        if self.status == "stale":
            if self.stale_grace_until is None:
                return False
            return _utc_now(now) < _parse_iso(self.stale_grace_until)
        return False

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "source_path": self.source_path,
            "source_version": self.source_version,
            "quote": self.quote,
            "quote_hash": self.quote_hash,
            "status": self.status,
        }
        if self.claim_key is not None:
            payload["claim_key"] = self.claim_key
        if self.claim_value is not None:
            payload["claim_value"] = self.claim_value
        if self.stale_since is not None:
            payload["stale_since"] = self.stale_since
        if self.stale_grace_until is not None:
            payload["stale_grace_until"] = self.stale_grace_until
        if self.replaced_by is not None:
            payload["replaced_by"] = self.replaced_by
        if self.conflict_sources:
            payload["conflict_sources"] = list(self.conflict_sources)
        return payload


def make_derived_record(
    record_id: str,
    *,
    source_path: str,
    source_version: int,
    quote: str,
    claim_key: str | None = None,
    claim_value: str | None = None,
) -> DerivedRecord:
    """Construct an active :class:`DerivedRecord` with a computed ``quote_hash``."""

    return DerivedRecord(
        id=record_id,
        source_path=source_path,
        source_version=source_version,
        quote=quote,
        quote_hash=quote_hash(quote),
        claim_key=claim_key,
        claim_value=claim_value,
        status="active",
    )


@dataclass(frozen=True, slots=True)
class SourceUpdateResult:
    """Outcome of reconciling derived records after a source edit."""

    source_path: str
    old_version: int
    new_version: int
    records: tuple[DerivedRecord, ...]
    migrated_ids: tuple[str, ...]
    staled_ids: tuple[str, ...]
    untouched_ids: tuple[str, ...]
    llm_calls: int = 0


@dataclass(frozen=True, slots=True)
class ConflictGroup:
    """Preserved cross-source contradiction on a shared ``claim_key``."""

    claim_key: str
    sources: tuple[str, ...]
    record_ids: tuple[str, ...]
    values_by_source: dict[str, tuple[str, ...]]


def reconcile_source_update(
    records: Sequence[DerivedRecord],
    *,
    source_path: str,
    old_version: int,
    new_version: int,
    new_text: str,
    now: datetime | None = None,
    grace_window: timedelta = timedelta(hours=DEFAULT_STALE_GRACE_HOURS),
) -> SourceUpdateResult:
    """Deterministically migrate unchanged quotes and grace-stale changed quotes."""

    if new_version < old_version:
        raise ValueError(
            f"source version regression for {source_path!r}: {new_version} < {old_version}"
        )
    if grace_window.total_seconds() <= 0:
        raise ValueError("grace_window must be positive")

    moment = _utc_now(now)
    moment_iso = moment.isoformat()
    grace_iso = (moment + grace_window).isoformat()
    normalized_body = normalize_quote(new_text)

    updated: list[DerivedRecord] = []
    migrated: list[str] = []
    staled: list[str] = []
    untouched: list[str] = []

    for rec in records:
        if rec.source_path != source_path or rec.status in {"replaced", "retired"}:
            updated.append(rec)
            untouched.append(rec.id)
            continue

        norm_quote = normalize_quote(rec.quote)
        if norm_quote and norm_quote in normalized_body:
            updated.append(
                replace(
                    rec,
                    source_version=new_version,
                    quote_hash=quote_hash(rec.quote),
                    status="active",
                    stale_since=None,
                    stale_grace_until=None,
                )
            )
            migrated.append(rec.id)
        else:
            # Keep initial stale_since/grace_until so repeated edits cannot extend grace forever.
            stale_since = (
                rec.stale_since if rec.status == "stale" and rec.stale_since else moment_iso
            )
            grace_until = (
                rec.stale_grace_until
                if rec.status == "stale" and rec.stale_grace_until
                else grace_iso
            )
            updated.append(
                replace(
                    rec,
                    status="stale",
                    stale_since=stale_since,
                    stale_grace_until=grace_until,
                )
            )
            staled.append(rec.id)

    return SourceUpdateResult(
        source_path=source_path,
        old_version=old_version,
        new_version=new_version,
        records=tuple(updated),
        migrated_ids=tuple(migrated),
        staled_ids=tuple(staled),
        untouched_ids=tuple(untouched),
        llm_calls=0,
    )


def replace_stale_atomically(
    records: Sequence[DerivedRecord],
    *,
    stale_id: str,
    replacement: DerivedRecord,
) -> tuple[DerivedRecord, ...]:
    """Atomically swap a ``stale`` record with a freshly extracted ``active`` replacement."""

    if replacement.status != "active":
        raise ValueError("replacement record must have status='active'")
    if replacement.id == stale_id:
        raise ValueError("replacement.id must differ from stale_id")

    found = False
    out: list[DerivedRecord] = []
    for rec in records:
        if rec.id == replacement.id:
            raise ValueError(f"replacement id already exists: {replacement.id!r}")
        if rec.id == stale_id:
            found = True
            out.append(
                replace(
                    rec,
                    status="replaced",
                    replaced_by=replacement.id,
                )
            )
        else:
            out.append(rec)

    if not found:
        raise KeyError(f"stale record not found: {stale_id!r}")

    out.append(replacement)
    return tuple(out)


def sweep_expired_stale(
    records: Sequence[DerivedRecord],
    *,
    now: datetime | None = None,
) -> tuple[tuple[DerivedRecord, ...], tuple[str, ...]]:
    """Retire ``stale`` records whose ``stale_grace_until`` has passed."""

    moment = _utc_now(now)
    out: list[DerivedRecord] = []
    retired_ids: list[str] = []

    for rec in records:
        if rec.status == "stale":
            if rec.stale_grace_until is None or moment >= _parse_iso(rec.stale_grace_until):
                out.append(replace(rec, status="retired"))
                retired_ids.append(rec.id)
                continue
        out.append(rec)

    return tuple(out), tuple(retired_ids)


def detect_multi_source_conflicts(
    records: Sequence[DerivedRecord],
    *,
    now: datetime | None = None,
) -> tuple[tuple[DerivedRecord, ...], tuple[ConflictGroup, ...]]:
    """Detect and annotate multi-source conflicts without overwriting either side."""

    by_key: dict[str, list[DerivedRecord]] = {}
    for rec in records:
        if rec.claim_key and rec.claim_value is not None and rec.is_recallable(now=now):
            by_key.setdefault(rec.claim_key, []).append(rec)

    conflict_sources_by_id: dict[str, tuple[str, ...]] = {}
    groups: list[ConflictGroup] = []

    for key, group in sorted(by_key.items()):
        values_by_source: dict[str, list[str]] = {}
        distinct_values: set[str] = set()
        for rec in group:
            norm_val = normalize_quote(rec.claim_value or "").lower()
            distinct_values.add(norm_val)
            values_by_source.setdefault(rec.source_path, [])
            if rec.claim_value not in values_by_source[rec.source_path]:
                values_by_source[rec.source_path].append(rec.claim_value or "")

        if len(values_by_source) >= 2 and len(distinct_values) >= 2:
            sources = tuple(sorted(values_by_source.keys()))
            rec_ids = tuple(rec.id for rec in group)
            for rec in group:
                conflict_sources_by_id[rec.id] = sources
            groups.append(
                ConflictGroup(
                    claim_key=key,
                    sources=sources,
                    record_ids=rec_ids,
                    values_by_source={
                        src: tuple(vals) for src, vals in sorted(values_by_source.items())
                    },
                )
            )

    annotated = tuple(
        replace(rec, conflict_sources=conflict_sources_by_id[rec.id])
        if rec.id in conflict_sources_by_id
        else rec
        for rec in records
    )
    return annotated, tuple(groups)


__all__ = [
    "DEFAULT_STALE_GRACE_HOURS",
    "VALID_RECORD_STATUSES",
    "ConflictGroup",
    "DerivedRecord",
    "SourceUpdateResult",
    "detect_multi_source_conflicts",
    "make_derived_record",
    "normalize_quote",
    "quote_hash",
    "reconcile_source_update",
    "replace_stale_atomically",
    "sweep_expired_stale",
]
