"""Immutable, metadata-only records for the catalogue contract."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from math import isfinite
from types import MappingProxyType
from typing import Literal, TypeAlias

from .refs import ObjectRef

TemporalValue: TypeAlias = datetime | date | str | None
ProjectionStatus: TypeAlias = Literal["ok", "stale", "failed"]
LinkOrigin: TypeAlias = Literal["authored", "derived", "candidate"]


def _string(value: object, name: str, *, empty: bool = False) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    if not empty and not value:
        raise ValueError(f"{name} must not be empty")
    return value


def _optional_string(value: object, name: str) -> str | None:
    if value is None:
        return None
    # Empty legacy metadata is preserved for admission (notably privacy="",
    # which the contract normalizes to public), rather than normalized here.
    return _string(value, name, empty=True)


def _sha256(value: object, name: str) -> str:
    text = _string(value, name)
    if len(text) != 64 or any(char not in "0123456789abcdef" for char in text):
        raise ValueError(f"{name} must be 64 lowercase SHA-256 hex characters")
    return text


def _temporal(value: object, name: str) -> TemporalValue:
    # Raw strings are intentional: admission distinguishes an absent temporal
    # field from one that is present but unparsable.
    if value is not None and not isinstance(value, (datetime, date, str)):
        raise TypeError(f"{name} must be a datetime, date, ISO string, or None")
    return value


def _aware_datetime(value: datetime | str, name: str) -> datetime:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{name} must not be empty")
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            value = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"{name} must be an ISO-8601 datetime") from exc
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be an aware datetime or ISO string")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must include a timezone")
    return value.astimezone(UTC)


def _object_ref(value: ObjectRef | str, name: str) -> ObjectRef:
    if not isinstance(value, (ObjectRef, str)):
        raise TypeError(f"{name} must be an object reference string")
    return value if isinstance(value, ObjectRef) else ObjectRef(value)


def _string_tuple(value: Sequence[str], name: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise TypeError(f"{name} must be a sequence of strings")
    result = tuple(value)
    for item in result:
        _string(item, name, empty=True)
    return result


def _alt_labels(value: Sequence[object]) -> tuple[str | Mapping[str, str], ...]:
    """Persist only the label/scope shape understood by the ontology projection."""

    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise TypeError("alt_labels must be a sequence of strings or scoped labels")
    result: list[str | Mapping[str, str]] = []
    for item in value:
        if isinstance(item, str):
            _string(item, "alt_labels", empty=True)
            result.append(item)
            continue
        if not isinstance(item, Mapping) or set(item) - {"label", "scope"}:
            raise TypeError("alt_labels entries must be strings or label/scope mappings")
        label = _string(item.get("label"), "alt_labels.label", empty=True)
        scope = item.get("scope", "")
        scope = _string(scope, "alt_labels.scope", empty=True)
        result.append(MappingProxyType({"label": label, "scope": scope}))
    return tuple(result)


@dataclass(frozen=True, slots=True)
class Tombstone:
    """A metadata-only active tombstone for one canonical object reference."""

    ref: ObjectRef | str
    reason: str
    time: datetime | str

    def __post_init__(self) -> None:
        object.__setattr__(self, "ref", _object_ref(self.ref, "ref"))
        _string(self.reason, "reason")
        object.__setattr__(self, "time", _aware_datetime(self.time, "time"))


@dataclass(frozen=True, slots=True)
class ObjectRecord:
    """All metadata read by admission, with no object body or text storage."""

    ref: ObjectRef | str
    kind: str
    content_hash: str | None = None
    tenant: str = ""
    source: str = ""
    privacy: str | None = None
    sensitivity_private: bool = False
    sensitivity_class: str | None = None
    status: str | None = "unconfirmed"
    lifecycle: str | None = None
    superseded_by: str | None = None
    valid_from: TemporalValue = None
    valid_to: TemporalValue = None
    valid_until: TemporalValue = None
    created_at: TemporalValue = None
    tier: str = "hot"
    is_stub: bool = False
    layer: str = "current"
    version: int | None = None
    lifecycle_join: Literal["", "ok", "unjoined"] = ""
    meta_valid_to: TemporalValue = None
    join_status: str = ""
    tags: tuple[str, ...] = ()
    type: str | None = None
    epistemic: str | None = None
    causal: str | None = None
    tombstone: Tombstone | None = None
    pref_label: str = ""
    alt_labels: tuple[str | Mapping[str, str], ...] = ()
    same_as: tuple[str, ...] = ()
    merged_into: str | None = None

    def __post_init__(self) -> None:
        ref = _object_ref(self.ref, "ref")
        object.__setattr__(self, "ref", ref)
        _string(self.kind, "kind")
        ref_kind = ref.kind
        if self.kind != ref_kind and not (ref_kind == "memory" and self.kind == "event"):
            raise ValueError("kind must agree with the ObjectRef prefix")
        if self.content_hash is not None:
            _sha256(self.content_hash, "content_hash")
        _string(self.tenant, "tenant", empty=True)
        _string(self.source, "source", empty=True)
        _optional_string(self.privacy, "privacy")
        if not isinstance(self.sensitivity_private, bool):
            raise TypeError("sensitivity_private must be a bool")
        _optional_string(self.sensitivity_class, "sensitivity_class")
        _optional_string(self.status, "status")
        _optional_string(self.lifecycle, "lifecycle")
        _optional_string(self.superseded_by, "superseded_by")
        for name in ("valid_from", "valid_to", "valid_until", "created_at", "meta_valid_to"):
            _temporal(getattr(self, name), name)
        _string(self.tier, "tier")
        if not isinstance(self.is_stub, bool):
            raise TypeError("is_stub must be a bool")
        _string(self.layer, "layer")
        if self.version is not None and (
            isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1
        ):
            raise ValueError("version must be a positive integer or None")
        if self.lifecycle_join not in ("", "ok", "unjoined"):
            raise ValueError("lifecycle_join must be '', 'ok', or 'unjoined'")
        _string(self.join_status, "join_status", empty=True)
        object.__setattr__(self, "tags", _string_tuple(self.tags, "tags"))
        _optional_string(self.type, "type")
        _optional_string(self.epistemic, "epistemic")
        _optional_string(self.causal, "causal")
        if isinstance(self.tombstone, Mapping):
            object.__setattr__(self, "tombstone", Tombstone(**dict(self.tombstone)))
        if self.tombstone is not None and not isinstance(self.tombstone, Tombstone):
            raise TypeError("tombstone must be a Tombstone, mapping, or None")
        _string(self.pref_label, "pref_label", empty=True)
        object.__setattr__(self, "alt_labels", _alt_labels(self.alt_labels))
        object.__setattr__(self, "same_as", _string_tuple(self.same_as, "same_as"))
        merged = _optional_string(self.merged_into, "merged_into")
        object.__setattr__(self, "merged_into", merged or None)


@dataclass(frozen=True, slots=True)
class Link:
    """A directed metadata relation with canonical source and evidence refs."""

    relation: str
    src: ObjectRef | str
    dst: ObjectRef | str
    src_kind: str
    dst_kind: str
    origin: LinkOrigin
    weight: float = 1.0
    evidence: tuple[ObjectRef | str, ...] = ()
    valid_from: TemporalValue = None
    valid_to: TemporalValue = None
    epistemic_max: str | None = None

    def __post_init__(self) -> None:
        _string(self.relation, "relation")
        object.__setattr__(self, "src", _object_ref(self.src, "src"))
        object.__setattr__(self, "dst", _object_ref(self.dst, "dst"))
        _string(self.src_kind, "src_kind")
        _string(self.dst_kind, "dst_kind")
        if self.origin not in ("authored", "derived", "candidate"):
            raise ValueError("origin must be 'authored', 'derived', or 'candidate'")
        if isinstance(self.weight, bool) or not isinstance(self.weight, (int, float)):
            raise TypeError("weight must be a finite number")
        if not isfinite(self.weight):
            raise ValueError("weight must be a finite number")
        object.__setattr__(self, "weight", float(self.weight))
        if isinstance(self.evidence, (str, bytes, bytearray)) or not isinstance(
            self.evidence, Sequence
        ):
            raise TypeError("evidence must be a sequence of object references")
        object.__setattr__(
            self,
            "evidence",
            tuple(_object_ref(item, "evidence") for item in self.evidence),
        )
        _temporal(self.valid_from, "valid_from")
        _temporal(self.valid_to, "valid_to")
        _optional_string(self.epistemic_max, "epistemic_max")


@dataclass(frozen=True, slots=True)
class ProjectionRecord:
    """The accounting and fingerprint metadata for one projection generation."""

    name: str
    kind_set: tuple[str, ...]
    generation: int
    built_at: datetime | str
    authority_head: str
    embedder_fingerprint: str
    counts: Mapping[str, object]
    status: ProjectionStatus

    def __post_init__(self) -> None:
        _string(self.name, "name")
        object.__setattr__(self, "kind_set", _string_tuple(self.kind_set, "kind_set"))
        if isinstance(self.generation, bool) or not isinstance(self.generation, int):
            raise TypeError("generation must be a non-negative integer")
        if self.generation < 0:
            raise ValueError("generation must be a non-negative integer")
        object.__setattr__(self, "built_at", _aware_datetime(self.built_at, "built_at"))
        _sha256(self.authority_head, "authority_head")
        _sha256(self.embedder_fingerprint, "embedder_fingerprint")
        object.__setattr__(self, "counts", _freeze_counts(self.counts))
        if self.status not in ("ok", "stale", "failed"):
            raise ValueError("status must be 'ok', 'stale', or 'failed'")

    def validate(self, projected_objects: int) -> None:
        """Enforce admitted plus all skip reasons equals the input population."""

        if (
            isinstance(projected_objects, bool)
            or not isinstance(projected_objects, int)
            or projected_objects < 0
        ):
            raise ValueError("projection_accounting_mismatch")
        admitted = self.counts["admitted"]
        skipped = self.counts["skipped"]
        assert isinstance(admitted, int) and isinstance(skipped, Mapping)
        if admitted + sum(skipped.values()) != projected_objects:
            raise ValueError("projection_accounting_mismatch")


def _freeze_counts(value: Mapping[str, object]) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise TypeError("counts must be a mapping")
    if set(value) != {"admitted", "skipped"}:
        raise ValueError("counts must contain exactly admitted and skipped")
    admitted = value["admitted"]
    if isinstance(admitted, bool) or not isinstance(admitted, int) or admitted < 0:
        raise ValueError("counts.admitted must be a non-negative integer")
    skipped_value = value["skipped"]
    if not isinstance(skipped_value, Mapping):
        raise TypeError("counts.skipped must be a mapping")
    skipped: dict[str, int] = {}
    for reason, count in skipped_value.items():
        _string(reason, "counts.skipped reason")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("counts.skipped values must be non-negative integers")
        skipped[reason] = count
    return MappingProxyType({"admitted": admitted, "skipped": MappingProxyType(skipped)})


__all__ = ["Link", "ObjectRecord", "ProjectionRecord", "Tombstone"]
