"""The single catalog-v1 admission rule. Standard library only."""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields
from datetime import UTC, date, datetime
from typing import Literal

from .models import ObjectRecord

PrivacyClass = Literal["public", "shared", "local-private", "unknown"]
ProfileName = Literal["compat", "strict", "projection"]
TemporalValue = datetime | date | str | None

DEFAULT_CHANGE_EVENT_PREFIX = "fleet_path:feedback-change-event-"
KNOWN_STATUSES = frozenset({"confirmed", "unconfirmed", "disputed"})
ACTIVE_LIFECYCLES = frozenset({"", "active"})
KNOWN_LIFECYCLES = frozenset({"active", "retired", "superseded"})
_PRIVACY_ORDER = {"public": 0, "shared": 0, "local-private": 1, "unknown": 2}


def normalize_privacy(raw: object) -> PrivacyClass:
    """The one catalogue privacy vocabulary, including all legacy spellings."""

    if raw is None:
        return "public"
    if not isinstance(raw, str):
        return "unknown"
    if raw == "":
        return "public"
    # catalog-v1 §4 (Leo 2026-11-25, 070-N46): "empty" is the zero-length
    # string only; a whitespace-only value is not empty and maps to unknown.
    value = raw.strip().lower()
    if not value:
        return "unknown"
    if value in {"none", "null", "public"}:
        return "public"
    if value in {"fleet", "shared"}:
        return "shared"
    if value == "local-private":
        return "local-private"
    return "unknown"


def classify_privacy(raw: object) -> PrivacyClass:
    """Alias kept explicit for callers migrating from the two old classifiers."""

    return normalize_privacy(raw)


@dataclass(frozen=True, slots=True)
class Verdict:
    reason: str | None
    labels: tuple[str, ...] = ()
    weight: float = 1.0

    @property
    def kept(self) -> bool:
        return self.reason is None


@dataclass(frozen=True, slots=True)
class AdmissionProfile:
    """Configuration for one admission call; strings select conservative defaults."""

    name: ProfileName
    stage: Literal["build", "resolve"] = "build"
    kind_set: tuple[str, ...] = ("memory",)
    tenant: str = ""
    tenants: frozenset[str] | None = None
    clearance: frozenset[str] | None = None
    allowed_sources: tuple[str, ...] = ()
    source: str = ""
    as_of: datetime | None = None
    now: datetime | None = None
    include_history: bool = False
    include_retired: bool = False
    excluded_statuses: frozenset[str] = frozenset()
    drop_archived: bool | None = None
    check_privacy: bool | None = None
    check_status: bool | None = None
    temporal_mode: Literal["strict", "index"] | None = None
    disputed_weight: float | None = None
    status_weights: Mapping[str, float] = field(default_factory=dict)
    include_change_events: bool = False
    change_event_prefix: str = DEFAULT_CHANGE_EVENT_PREFIX
    exclude_stubbed: bool = True
    exclude_tiers: tuple[str, ...] = ("cold",)
    exclude_lifecycle: tuple[str, ...] = ("retired",)
    skip_privacy: tuple[str, ...] = ()
    off_host: bool = False

    def __post_init__(self) -> None:
        if self.name not in {"compat", "strict", "projection"}:
            raise ValueError("unknown admission profile")
        if self.stage not in {"build", "resolve"}:
            raise ValueError("unknown projection stage")
        if self.name != "projection" and (self.stage != "build" or self.off_host):
            raise ValueError("stage/off_host apply only to the projection profile")
        if self.temporal_mode not in (None, "strict", "index"):
            raise ValueError("unknown temporal mode")
        # catalog-v1 §6: a tenant key the selected stage would ignore is invalid
        # configuration, never a silently disabled tenant filter.
        if self.name in {"compat", "strict"} and self.tenants is not None:
            raise ValueError("tenants applies only to the projection resolve stage; use tenant")
        if self.name == "projection" and self.stage == "build" and self.tenants is not None:
            # §6.3: the build chain has no tenant step, so tenants would be ignored.
            raise ValueError("tenants does not apply to the projection build stage")
        if (
            self.name == "projection"
            and self.stage == "resolve"
            and isinstance(self.tenant, str)
            and self.tenant != ""
        ):
            raise ValueError("tenant does not apply to the projection resolve stage; use tenants")

        def strings(value: object, name: str) -> tuple[str, ...]:
            if isinstance(value, (str, bytes, bytearray)):
                raise ValueError(f"{name} must be a sequence of strings")
            try:
                result: tuple[str, ...] = tuple(value)  # type: ignore[arg-type]
            except TypeError as exc:
                raise ValueError(f"{name} must be a sequence of strings") from exc
            if any(not isinstance(item, str) for item in result):
                raise ValueError(f"{name} must contain only strings")
            return result

        for name in (
            "include_history",
            "include_retired",
            "include_change_events",
            "exclude_stubbed",
            "off_host",
        ):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} must be a boolean")
        for name in ("drop_archived", "check_privacy", "check_status"):
            value = getattr(self, name)
            if value is not None and type(value) is not bool:
                raise ValueError(f"{name} must be a boolean or None")
        for name in ("tenant", "source", "change_event_prefix"):
            if not isinstance(getattr(self, name), str):
                raise ValueError(f"{name} must be a string")
        for name in ("as_of", "now"):
            value = getattr(self, name)
            if value is not None and (
                not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None
            ):
                raise ValueError(f"{name} must be an aware datetime or None")
        if not isinstance(self.status_weights, Mapping):
            raise ValueError("status_weights must be a mapping")
        if any(
            not isinstance(key, str)
            or isinstance(weight, bool)
            or not isinstance(weight, (int, float))
            for key, weight in self.status_weights.items()
        ):
            raise ValueError("status_weights must map strings to numbers")

        object.__setattr__(self, "kind_set", strings(self.kind_set, "kind_set"))
        object.__setattr__(
            self, "allowed_sources", strings(self.allowed_sources, "allowed_sources")
        )
        object.__setattr__(
            self,
            "excluded_statuses",
            frozenset(strings(self.excluded_statuses, "excluded_statuses")),
        )
        object.__setattr__(self, "status_weights", dict(self.status_weights))
        object.__setattr__(self, "exclude_tiers", strings(self.exclude_tiers, "exclude_tiers"))
        object.__setattr__(
            self, "exclude_lifecycle", strings(self.exclude_lifecycle, "exclude_lifecycle")
        )
        object.__setattr__(self, "skip_privacy", strings(self.skip_privacy, "skip_privacy"))
        if self.clearance is not None:
            object.__setattr__(self, "clearance", frozenset(strings(self.clearance, "clearance")))
        if self.tenants is not None:
            object.__setattr__(self, "tenants", frozenset(strings(self.tenants, "tenants")))
        if self.disputed_weight is not None and (
            isinstance(self.disputed_weight, bool)
            or not isinstance(self.disputed_weight, (int, float))
            or not 0.0 <= self.disputed_weight <= 1.0
        ):
            raise ValueError("disputed_weight must be within [0, 1]")


def _profile(value: AdmissionProfile | ProfileName | Mapping[str, object]) -> AdmissionProfile:
    if isinstance(value, AdmissionProfile):
        return value
    if isinstance(value, str):
        if value not in {"compat", "strict", "projection"}:
            raise ValueError("unknown admission profile")
        return AdmissionProfile(name=value)
    if not isinstance(value, Mapping):
        raise ValueError("profile must be a name, mapping or AdmissionProfile")
    raw = dict(value)
    if "profile" in raw:
        if "name" in raw:
            raise ValueError("profile and name are aliases, not separate settings")
        raw["name"] = raw.pop("profile")
    if "privacy_clearance" in raw:
        if "clearance" in raw:
            raise ValueError("privacy_clearance and clearance are aliases")
        raw["clearance"] = raw.pop("privacy_clearance")
    known = {item.name for item in fields(AdmissionProfile)}
    if set(raw) - known:
        raise ValueError("unknown admission profile keys")
    return AdmissionProfile(**raw)  # type: ignore[arg-type]


def _object(value: ObjectRecord | Mapping[str, object]) -> ObjectRecord | None:
    if isinstance(value, ObjectRecord):
        return value
    if not isinstance(value, Mapping):
        return None
    try:
        return ObjectRecord(**dict(value))  # type: ignore[arg-type]
    except (TypeError, ValueError, UnicodeError, OverflowError):
        return None


def is_change_event(obj: object, *, prefix: str = DEFAULT_CHANGE_EVENT_PREFIX) -> bool:
    """searchable-memory-v1: one case-sensitive, NFC-normalized tag prefix."""

    if isinstance(obj, Mapping):
        tags = obj.get("tags", ())
    else:
        tags = getattr(obj, "tags", ())
    if not isinstance(tags, (list, tuple, frozenset, set)):
        return False
    normalized_prefix = unicodedata.normalize("NFC", prefix)
    return any(
        isinstance(tag, str) and unicodedata.normalize("NFC", tag).startswith(normalized_prefix)
        for tag in tags
    )


def _kind(obj: ObjectRecord, profile: AdmissionProfile) -> str:
    kind = "event" if obj.kind == "change-event" else obj.kind
    if is_change_event(obj, prefix=profile.change_event_prefix):
        return "event"
    return kind


def _clearance(values: frozenset[str] | None, profile: AdmissionProfile) -> frozenset[str]:
    if values is None:
        values = (
            frozenset({"none", "local-private"})
            if profile.name == "compat"
            else frozenset({"none"})
        )
    result: set[str] = set()
    for value in values:
        if value == "none":
            result.update(("public", "shared"))
        else:
            result.add(normalize_privacy(value))
    return frozenset(result)


_PRIVACY_TAG_PREFIXES = ("privacy:", "sensitivity:")


# Comparison-only order: public and shared stay equally strict for clearance
# and off-host rules (_PRIVACY_ORDER), but on a tie the narrower audience wins
# so a public field never hides a shared tag (or vice versa).
_STRICTEST_RANK = {"public": 0, "shared": 1, "local-private": 2, "unknown": 3}


def _strictest(classes: Iterable[PrivacyClass]) -> PrivacyClass:
    """Strictest class; between public and shared, shared wins."""

    result: PrivacyClass = "public"
    for value in classes:
        if _STRICTEST_RANK[value] > _STRICTEST_RANK[result]:
            result = value
    return result


def _privacy_tag_class(tag: object) -> PrivacyClass | None:
    """Class of one ``privacy:<class>`` / ``sensitivity:<class>`` tag, else None.

    catalog-v1 §4 (Leo 2026-11-25, 070-N45): the tag is recognised after
    trimming surrounding whitespace, the prefix compared case-insensitively.
    Tag class matching (Leo 2026-11-26): ``<class>`` is compared literally
    against the §4 table, not case-folded and not trimmed, so
    ``privacy:PUBLIC`` and ``privacy: public`` are unknown. An empty class is
    unknown (the empty-is-public row is a field rule only). ``private`` maps to
    ``local-private`` in a ``sensitivity:`` tag only.
    """

    if not isinstance(tag, str):
        return None
    text = tag.strip()
    lowered = text.lower()
    for prefix in _PRIVACY_TAG_PREFIXES:
        if lowered.startswith(prefix):
            value = text[len(prefix) :]
            if prefix == "sensitivity:" and value == "private":
                return "local-private"
            return _TAG_CLASS_TABLE.get(value, "unknown")
    return None


# catalog-v1 §4 table, literal classes a tag may name. "" is absent on purpose:
# a tag with an empty class is unknown (Leo 2026-11-26).
_TAG_CLASS_TABLE: dict[str, PrivacyClass] = {
    "none": "public",
    "null": "public",
    "public": "public",
    "fleet": "shared",
    "shared": "shared",
    "local-private": "local-private",
}


def _sensitivity_field_absent(value: object) -> bool:
    """catalog-v1 §4 Empty sensitivity field: the field adds no class.

    Empty, whitespace-only, YAML null, and ``none`` / ``null`` (trimmed,
    case-insensitive) are absent. ``normalize_privacy`` is not used here:
    a whitespace privacy field stays ``unknown``, and this exception is the
    sensitivity field only.
    """

    if value is None:
        return True
    return isinstance(value, str) and value.strip().lower() in {"", "none", "null"}


def _tag_class(obj: ObjectRecord) -> PrivacyClass:
    classes: list[PrivacyClass] = []
    if not _sensitivity_field_absent(obj.sensitivity_class):
        classes.append(normalize_privacy(obj.sensitivity_class))
    for tag in obj.tags:
        tagged = _privacy_tag_class(tag)
        if tagged is not None:
            classes.append(tagged)
    if obj.sensitivity_private:
        classes.append("local-private")
    return _strictest(classes)


def _privacy(obj: ObjectRecord) -> PrivacyClass:
    """Strictest of the privacy field, the sensitivity field and every tag (§4)."""

    return _strictest((normalize_privacy(obj.privacy), _tag_class(obj)))


class _Unparsable(ValueError):
    pass


def _as_datetime(value: TemporalValue) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime(value.year, value.month, value.day, tzinfo=UTC)
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise _Unparsable(value) from exc
    else:
        raise _Unparsable(repr(value))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _lenient(value: TemporalValue) -> datetime | None:
    try:
        return _as_datetime(value)
    except _Unparsable:
        return None


def _index_temporal(obj: ObjectRecord, profile: AdmissionProfile) -> str | None:
    if profile.include_history:
        return None
    if profile.as_of is None:
        if obj.superseded_by:
            return "superseded"
        if obj.valid_to not in (None, ""):
            return "expired"
        return None
    start = _lenient(obj.valid_from) or _lenient(obj.created_at)
    if start is not None and start > profile.as_of:
        return "not_yet_valid"
    try:
        valid_to = _as_datetime(obj.valid_to)
    except _Unparsable:
        return "expiry_unparsable"
    if valid_to is not None and valid_to <= profile.as_of:
        return "expired"
    return None


def _strict_lifecycle(
    obj: ObjectRecord, profile: AdmissionProfile, now: datetime, labels: list[str]
) -> str | None:
    if obj.lifecycle_join == "unjoined":
        return "unjoined"
    try:
        valid_from = _as_datetime(obj.valid_from)
        created_at = _as_datetime(obj.created_at)
        valid_to = _as_datetime(obj.valid_to)
        valid_until = _as_datetime(obj.valid_until)
        meta_valid_to = _as_datetime(obj.meta_valid_to)
    except _Unparsable:
        return "expiry_unparsable"
    keep_old = profile.include_retired or profile.include_history
    lifecycle = str(obj.lifecycle or "").strip().lower()
    if lifecycle == "retired":
        if not keep_old:
            return "retired"
        labels.append("retired")
    elif lifecycle == "superseded" or obj.superseded_by:
        if profile.as_of is None and not keep_old:
            return "superseded"
        labels.append("superseded")
    elif lifecycle not in ACTIVE_LIFECYCLES:
        return "lifecycle"
    if profile.include_history:
        return None
    ends = [item for item in (valid_to, valid_until, meta_valid_to) if item is not None]
    end = min(ends) if ends else None
    if profile.as_of is not None:
        start = valid_from or created_at
        if start is not None and start > profile.as_of:
            return "not_yet_valid"
        if end is not None and end <= profile.as_of:
            return "expired"
        return None
    if valid_from is not None and valid_from > now:
        return "not_yet_valid"
    if end is not None and end <= now:
        if not profile.include_retired:
            return "expired"
        labels.append("expired")
    return None


def _recall(obj: ObjectRecord, profile: AdmissionProfile) -> Verdict:
    if not isinstance(obj.tenant, str) or obj.tenant != profile.tenant:
        return Verdict("tenant")
    labels: list[str] = []
    check_privacy = profile.check_privacy
    if check_privacy is None:
        check_privacy = profile.name == "strict"
    if check_privacy:
        privacy = _privacy(obj)
        if privacy == "unknown" or privacy not in _clearance(profile.clearance, profile):
            return Verdict("privacy")
        if privacy == "local-private":
            labels.append("privacy:local-private")
    if profile.source and obj.source != profile.source:
        return Verdict("source")
    if profile.allowed_sources and obj.source not in profile.allowed_sources:
        return Verdict("source")
    weight = 1.0
    check_status = profile.check_status
    if check_status is None:
        check_status = profile.name == "strict"
    if check_status or profile.excluded_statuses:
        if obj.status is None or obj.status not in KNOWN_STATUSES:
            return Verdict("status")
        if obj.status in profile.excluded_statuses:
            return Verdict("status")
    disputed_weight = profile.disputed_weight
    if disputed_weight is None:
        disputed_weight = 0.5 if profile.name == "strict" else 1.0
    if obj.status == "disputed":
        labels.append("disputed")
        weight *= disputed_weight
    if obj.status is not None and obj.status in profile.status_weights:
        weight *= max(0.0, min(1.0, float(profile.status_weights[obj.status])))
    mode = profile.temporal_mode or ("strict" if profile.name == "strict" else "index")
    now = profile.now or datetime.now(UTC)
    reason = (
        _index_temporal(obj, profile)
        if mode == "index"
        else _strict_lifecycle(obj, profile, now, labels)
    )
    if reason is not None:
        return Verdict(reason)
    drop_archived = profile.drop_archived
    if drop_archived is None:
        drop_archived = profile.name == "strict"
    if drop_archived and (obj.is_stub or obj.tier == "cold"):
        return Verdict("archived")
    if obj.layer == "anchor":
        labels.append("anchor")
    return Verdict(None, tuple(labels), weight)


def _projection_build(obj: ObjectRecord, profile: AdmissionProfile) -> Verdict:
    if profile.exclude_stubbed and obj.is_stub:
        return Verdict("stub")
    if obj.tier in profile.exclude_tiers:
        return Verdict("cold")
    if obj.join_status != "ok":
        # admit-everywhere-v1 §2: a blank join state has the fixed reason code.
        return Verdict(obj.join_status if obj.join_status.strip() else "unjoined")
    if isinstance(obj.lifecycle, str) and obj.lifecycle in profile.exclude_lifecycle:
        return Verdict(obj.lifecycle if obj.lifecycle.strip() else "lifecycle")
    privacy = _privacy(obj)
    skipped = _clearance(frozenset(profile.skip_privacy), profile)
    if privacy in skipped or (profile.off_host and privacy not in {"public", "shared"}):
        return Verdict("privacy")
    return Verdict(None)


def _parse_instant(value: TemporalValue) -> datetime | None:
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, date):
        stamp = datetime(value.year, value.month, value.day)
    elif isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            stamp = datetime.fromisoformat(text)
        except ValueError:
            try:
                parsed = date.fromisoformat(text)
            except ValueError:
                return None
            stamp = datetime(parsed.year, parsed.month, parsed.day)
    else:
        return None
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp.astimezone(UTC)


def _projection_expiry(obj: ObjectRecord) -> tuple[datetime | None, bool]:
    stamps: list[datetime] = []
    for value in (obj.valid_to, obj.valid_until):
        if value in (None, ""):
            continue
        stamp = _parse_instant(value)
        if stamp is None:
            return None, True
        stamps.append(stamp)
    return (min(stamps) if stamps else None), False


def _projection_resolve(obj: ObjectRecord, profile: AdmissionProfile) -> Verdict:
    labels: list[str] = []
    if obj.join_status != "ok":
        return Verdict("filtered_unjoined")
    if obj.is_stub or obj.tier == "cold":
        return Verdict("filtered_archived")
    # catalog-v1 §4 + §6.4 legacy-value mapping: absent/null/empty privacy is
    # public here too; a legacy privacy_class=None arrives as "unknown".
    privacy = _privacy(obj)
    if privacy == "unknown" or privacy not in _clearance(profile.clearance, profile) or (
        profile.off_host and privacy not in {"public", "shared"}
    ):
        return Verdict("filtered_privacy")
    # catalog-store-v1 §5 (Q10): canonical vault tenant is "" only; callers
    # wanting additional tenants such as "fleet" pass ``tenants`` explicitly.
    tenants = profile.tenants if profile.tenants is not None else frozenset({""})
    if obj.tenant not in tenants:
        return Verdict("filtered_tenant")
    if obj.lifecycle not in KNOWN_LIFECYCLES:
        return Verdict("filtered_lifecycle_unknown")
    expires, unparsable = _projection_expiry(obj)
    if unparsable:
        return Verdict("filtered_expiry_unparsable")
    if obj.lifecycle == "retired":
        if not profile.include_retired:
            return Verdict("filtered_retired")
        labels.append("retired")
    if obj.lifecycle == "superseded" or obj.superseded_by:
        if not profile.include_retired:
            return Verdict("filtered_superseded")
        labels.append("superseded")
    now = (profile.now or datetime.now(UTC)).astimezone(UTC)
    if expires is not None and now > expires:
        if not profile.include_retired:
            return Verdict("filtered_expired")
        labels.append("expired")
    if privacy == "local-private":
        labels.append("privacy:local-private")
    if obj.status == "disputed":
        labels.append("disputed")
    if obj.layer in {"anchor", "consolidated"}:
        labels.append(str(obj.layer))
    if obj.epistemic:
        labels.append(f"epistemic:{obj.epistemic}")
    if obj.causal not in (None, "none"):
        labels.append(f"causal:{obj.causal}")
    return Verdict(None, tuple(labels))


def admit(
    obj: ObjectRecord | Mapping[str, object],
    profile: AdmissionProfile | ProfileName | Mapping[str, object],
) -> Verdict:
    """The only catalog-v1 admission implementation; fail closed on bad metadata."""

    selected = _profile(profile)
    record = _object(obj)
    if record is None:
        return Verdict("missing_meta")
    if record.tombstone is not None:
        return Verdict("tombstone")
    kind = _kind(record, selected)
    allowed = set(selected.kind_set)
    if selected.include_change_events:
        allowed.add("event")
    if kind == "event" and kind not in allowed:
        return Verdict("change_event")
    if kind not in allowed:
        return Verdict("kind")
    if selected.name in {"compat", "strict"}:
        return _recall(record, selected)
    if selected.stage == "build":
        return _projection_build(record, selected)
    return _projection_resolve(record, selected)
