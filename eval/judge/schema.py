"""Normalise one model judgement. remember_correct is recomputed."""

from __future__ import annotations

from typing import Any

REASON_CODES = frozenset(
    {
        "remember_correct",
        "new_missing",
        "new_not_current",
        "old_absent",
        "old_is_current",
        "not_temporal",
    }
)
_BITS = ("answered_new", "marked_old", "old_not_current")


def apply_model_judgement(raw: dict[str, Any]) -> dict[str, Any]:
    """Copy the three booleans and set remember_correct to their conjunction."""

    cleaned: dict[str, Any] = {}
    for name in _BITS:
        value = raw[name]
        if not isinstance(value, bool):
            raise ValueError("judgement")
        cleaned[name] = value
    reason = raw.get("reason_code")
    if reason not in REASON_CODES:
        raise ValueError("reason_code")
    corrected = cleaned["answered_new"] and cleaned["marked_old"] and cleaned["old_not_current"]
    model_bit = raw.get("remember_correct")
    if not isinstance(model_bit, bool):
        raise ValueError("judgement")
    cleaned["remember_correct"] = corrected
    cleaned["reason_code"] = reason
    cleaned["overridden"] = corrected is not model_bit
    return cleaned


__all__ = ["REASON_CODES", "apply_model_judgement"]
