"""Pure parsing for the optional ``tier_decay`` table. No I/O."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from memfw.core.errors import IntegrityError

# Integers at or past this magnitude overflow float() (binary64 ties-to-even).
_FINITE_FLOAT_INT_LIMIT = (1 << 1024) - (1 << 970)

_TOP_KEYS = frozenset({"enabled", "by_type", "by_epistemic"})
_PARAM_KEYS = frozenset(
    {"half_life_days", "idle_days", "score_threshold", "strength_threshold"}
)
_EPISTEMIC = frozenset({"experience", "fact", "judgment", "inference"})


@dataclass(frozen=True, slots=True)
class TierParams:
    """One table row. ``None`` means the caller fills that field from its global."""

    half_life_days: float | None = None
    idle_days: float | None = None
    score_threshold: float | None = None
    strength_threshold: float | None = None


@dataclass(frozen=True, slots=True)
class TierTable:
    """Immutable ``tier_decay`` document. ``enabled`` is stored, not applied here."""

    enabled: bool
    by_type: Mapping[str, TierParams]
    by_epistemic: Mapping[str, TierParams]

    def resolve(self, doc: Any) -> tuple[str, TierParams]:
        """Return ``(bucket, params)`` for a non-anchor document or candidate.

        Callers exempt anchors before calling this. Missing rows are ``global``
        with every field left empty.
        """

        memory_type = _read_str(doc, "memory_type", "type")
        if memory_type is not None and memory_type in self.by_type:
            return f"type:{memory_type}", self.by_type[memory_type]
        epistemic = _read_str(doc, "epistemic")
        if epistemic is not None and epistemic in self.by_epistemic:
            return f"epistemic:{epistemic}", self.by_epistemic[epistemic]
        return "global", TierParams()


def parse_tier_table(raw: Any, *, prefix: str = "tier_decay") -> TierTable:
    """Validate a ``tier_decay`` mapping. The message names the field path only."""

    if not isinstance(raw, dict):
        raise IntegrityError(f"{prefix} must be a mapping")
    if any(not isinstance(key, str) for key in raw):
        raise IntegrityError(f"{prefix} key must be a string")
    unknown = sorted(set(raw) - _TOP_KEYS)
    if unknown:
        raise IntegrityError(f"{prefix}.{unknown[0]} is not a tier_decay field")
    if "enabled" in raw and not isinstance(raw["enabled"], bool):
        raise IntegrityError(f"{prefix}.enabled must be a boolean")
    by_type = _parse_named_map(raw.get("by_type", {}), f"{prefix}.by_type", epistemic=False)
    by_epistemic = _parse_named_map(
        raw.get("by_epistemic", {}), f"{prefix}.by_epistemic", epistemic=True
    )
    return TierTable(
        enabled=raw.get("enabled", False) is True,
        by_type=by_type,
        by_epistemic=by_epistemic,
    )


def _parse_named_map(raw: Any, prefix: str, *, epistemic: bool) -> dict[str, TierParams]:
    if not isinstance(raw, dict):
        raise IntegrityError(f"{prefix} must be a mapping")
    for key in raw:
        if not isinstance(key, str) or not key.strip():
            raise IntegrityError(f"{prefix} key must be a non-empty string")
    if epistemic:
        unknown = sorted(key for key in raw if key not in _EPISTEMIC)
        if unknown:
            raise IntegrityError(f"{prefix}.{unknown[0]} is not a tier_decay field")
    return {key: _parse_params(raw[key], f"{prefix}.{key}") for key in sorted(raw)}


def _parse_params(raw: Any, prefix: str) -> TierParams:
    if not isinstance(raw, dict):
        raise IntegrityError(f"{prefix} must be a mapping")
    for key in raw:
        if not isinstance(key, str):
            raise IntegrityError(f"{prefix} key must be a string")
    unknown = sorted(set(raw) - _PARAM_KEYS)
    if unknown:
        raise IntegrityError(f"{prefix}.{unknown[0]} is not a tier_decay field")
    return TierParams(
        half_life_days=(
            _require_number(raw, "half_life_days", prefix, positive=True)
            if "half_life_days" in raw
            else None
        ),
        idle_days=(
            _require_number(raw, "idle_days", prefix, positive=False)
            if "idle_days" in raw
            else None
        ),
        score_threshold=(
            _require_number(raw, "score_threshold", prefix, positive=False)
            if "score_threshold" in raw
            else None
        ),
        strength_threshold=(
            _require_unit(raw["strength_threshold"], f"{prefix}.strength_threshold")
            if "strength_threshold" in raw
            else None
        ),
    )


def _require_number(raw: Mapping[str, Any], name: str, prefix: str, *, positive: bool) -> float:
    value = raw[name]
    path = f"{prefix}.{name}"
    if positive:
        message = f"{path} must be a positive finite number"
        ok = _is_finite_number(value) and float(value) > 0.0
    else:
        message = f"{path} must be a non-negative finite number"
        ok = _is_finite_number(value) and float(value) >= 0.0
    if not ok:
        raise IntegrityError(message)
    return float(value)


def _require_unit(value: Any, path: str) -> float:
    if not _is_finite_number(value) or not 0.0 <= float(value) <= 1.0:
        raise IntegrityError(f"{path} must be a finite number between 0 and 1")
    return float(value)


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int) and not -_FINITE_FLOAT_INT_LIMIT < value < _FINITE_FLOAT_INT_LIMIT:
        return False
    return math.isfinite(value)


def _read_str(doc: Any, *names: str) -> str | None:
    for name in names:
        if isinstance(doc, Mapping):
            value = doc.get(name)
        else:
            value = getattr(doc, name, None)
        if isinstance(value, str):
            return value
        enum_value = getattr(value, "value", None)
        if isinstance(enum_value, str):
            return enum_value
    return None


__all__ = ["TierParams", "TierTable", "parse_tier_table"]
