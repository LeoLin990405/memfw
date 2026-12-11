"""Unit tests for memfw.tiers.table.parse_tier_table and TierTable.resolve."""

from __future__ import annotations

import math
import re
from types import SimpleNamespace

import pytest

from memfw.core.errors import IntegrityError
from memfw.tiers.table import TierParams, parse_tier_table

# "inf" is a letter sequence inside the constraint word "finite".
_INF_TOKEN = re.compile(r"(?<![A-Za-z])inf(?![A-Za-z])", re.IGNORECASE)

_IDLE = "tier_decay.by_type.preference.idle_days must be a non-negative finite number"
_HALF = "tier_decay.by_type.preference.half_life_days must be a positive finite number"
_SCORE = "tier_decay.by_type.preference.score_threshold must be a non-negative finite number"
_STRENGTH = (
    "tier_decay.by_type.preference.strength_threshold must be a finite number between 0 and 1"
)


def _assert_rejected(raw: object, expected: str, *hidden: str) -> None:
    with pytest.raises(IntegrityError) as caught:
        parse_tier_table(raw)
    message = str(caught.value)
    assert message == expected
    for token in hidden:
        if token == "":
            continue
        if token.lower() in {"inf", "+inf", "infinity"}:
            assert _INF_TOKEN.search(message) is None
            continue
        assert token not in message


def test_non_string_top_level_key_is_rejected_without_echoing_it() -> None:
    raw = {12345: {"idle_days": 1}, "default": {}}
    _assert_rejected(raw, "tier_decay key must be a string", "12345")


def _typed_table() -> object:
    return parse_tier_table(
        {
            "enabled": True,
            "by_type": {"preference": {"half_life_days": 180, "idle_days": 90}},
            "by_epistemic": {"fact": {"half_life_days": 30, "score_threshold": 0.2}},
        }
    )


class _Doc:
    def __init__(
        self,
        *,
        memory_type: str | None = None,
        type_name: str | None = None,
        epistemic: str | None = None,
        anchor: bool | None = None,
    ) -> None:
        if memory_type is not None:
            self.memory_type = memory_type
        if type_name is not None:
            self.type = type_name
        if epistemic is not None:
            self.epistemic = epistemic
        if anchor is not None:
            self.anchor = anchor


def test_non_mapping_rejected() -> None:
    _assert_rejected(["preference"], "tier_decay must be a mapping", "preference")


def test_enabled_string_rejected() -> None:
    _assert_rejected({"enabled": "true"}, "tier_decay.enabled must be a boolean", "true")


def test_enabled_int_rejected() -> None:
    _assert_rejected({"enabled": 1}, "tier_decay.enabled must be a boolean", "1")


def test_enabled_none_rejected() -> None:
    _assert_rejected({"enabled": None}, "tier_decay.enabled must be a boolean", "None")


def test_by_type_not_mapping_rejected() -> None:
    _assert_rejected(
        {"by_type": ["preference"]},
        "tier_decay.by_type must be a mapping",
        "preference",
    )


def test_by_epistemic_not_mapping_rejected() -> None:
    _assert_rejected(
        {"by_epistemic": "fact"},
        "tier_decay.by_epistemic must be a mapping",
        "fact",
    )


def test_by_type_empty_key_rejected() -> None:
    _assert_rejected(
        {"by_type": {"": {"idle_days": 5}}},
        "tier_decay.by_type key must be a non-empty string",
    )


def test_by_type_blank_key_rejected() -> None:
    _assert_rejected(
        {"by_type": {"  ": {"idle_days": 5}}},
        "tier_decay.by_type key must be a non-empty string",
        "  ",
    )


def test_by_type_integer_key_rejected() -> None:
    _assert_rejected(
        {"by_type": {1: {"idle_days": 5}}},
        "tier_decay.by_type key must be a non-empty string",
        "1",
    )


def test_by_type_params_not_mapping_rejected() -> None:
    _assert_rejected(
        {"by_type": {"preference": "30"}},
        "tier_decay.by_type.preference must be a mapping",
        "30",
    )


def test_unknown_param_field_rejected() -> None:
    _assert_rejected(
        {"by_type": {"preference": {"half_life_day": 30}}},
        "tier_decay.by_type.preference.half_life_day is not a tier_decay field",
        "30",
    )


def test_unknown_top_field_rejected() -> None:
    _assert_rejected(
        {"default": "SENTINEL"},
        "tier_decay.default is not a tier_decay field",
        "SENTINEL",
    )


def test_unknown_epistemic_rejected() -> None:
    _assert_rejected(
        {"by_epistemic": {"opinion": {"idle_days": 12}}},
        "tier_decay.by_epistemic.opinion is not a tier_decay field",
        "12",
    )


def test_idle_days_negative_rejected() -> None:
    _assert_rejected({"by_type": {"preference": {"idle_days": -1}}}, _IDLE, "-1")


def test_idle_days_string_rejected() -> None:
    _assert_rejected({"by_type": {"preference": {"idle_days": "30"}}}, _IDLE, "30")


def test_idle_days_bool_rejected() -> None:
    _assert_rejected({"by_type": {"preference": {"idle_days": True}}}, _IDLE, "True")


def test_idle_days_none_rejected() -> None:
    _assert_rejected({"by_type": {"preference": {"idle_days": None}}}, _IDLE, "None")


def test_idle_days_nan_rejected() -> None:
    _assert_rejected(
        {"by_type": {"preference": {"idle_days": float("nan")}}},
        _IDLE,
        "nan",
    )


def test_idle_days_inf_rejected() -> None:
    _assert_rejected(
        {"by_type": {"preference": {"idle_days": float("inf")}}},
        _IDLE,
        "inf",
    )


def test_half_life_days_zero_rejected() -> None:
    _assert_rejected({"by_type": {"preference": {"half_life_days": 0}}}, _HALF, "0")


def test_half_life_days_negative_rejected() -> None:
    _assert_rejected({"by_type": {"preference": {"half_life_days": -1}}}, _HALF, "-1")


def test_score_threshold_negative_rejected() -> None:
    _assert_rejected(
        {"by_type": {"preference": {"score_threshold": -0.1}}},
        _SCORE,
        "-0.1",
    )


def test_strength_threshold_above_one_rejected() -> None:
    _assert_rejected(
        {"by_type": {"preference": {"strength_threshold": 1.5}}},
        _STRENGTH,
        "1.5",
    )


def test_strength_threshold_negative_rejected() -> None:
    _assert_rejected(
        {"by_type": {"preference": {"strength_threshold": -0.1}}},
        _STRENGTH,
        "-0.1",
    )


def test_enabled_false_still_rejects_bad_idle_days() -> None:
    _assert_rejected(
        {"enabled": False, "by_type": {"preference": {"idle_days": -1}}},
        _IDLE,
        "-1",
    )


def test_strength_threshold_zero_and_one_accepted() -> None:
    zero = parse_tier_table({"by_type": {"preference": {"strength_threshold": 0}}})
    one = parse_tier_table({"by_type": {"preference": {"strength_threshold": 1}}})
    assert zero.by_type["preference"].strength_threshold == 0.0
    assert one.by_type["preference"].strength_threshold == 1.0
    assert isinstance(zero.by_type["preference"].strength_threshold, float)
    assert isinstance(one.by_type["preference"].strength_threshold, float)


def test_idle_days_zero_accepted() -> None:
    table = parse_tier_table({"by_type": {"preference": {"idle_days": 0}}})
    assert table.by_type["preference"].idle_days == 0.0
    assert isinstance(table.by_type["preference"].idle_days, float)


def test_missing_fields_stay_none() -> None:
    table = parse_tier_table({"by_type": {"preference": {"half_life_days": 14}}})
    params = table.by_type["preference"]
    assert params == TierParams(half_life_days=14.0)
    assert params.idle_days is None
    assert params.score_threshold is None
    assert params.strength_threshold is None


def test_enabled_missing_defaults_false() -> None:
    table = parse_tier_table({})
    assert table.enabled is False
    assert dict(table.by_type) == {}
    assert dict(table.by_epistemic) == {}


def test_integers_accepted_as_floats() -> None:
    table = parse_tier_table(
        {
            "by_type": {
                "preference": {
                    "half_life_days": 180,
                    "idle_days": 180,
                    "score_threshold": 2,
                    "strength_threshold": 1,
                }
            }
        }
    )
    params = table.by_type["preference"]
    assert params.half_life_days == 180.0
    assert params.idle_days == 180.0
    assert params.score_threshold == 2.0
    assert params.strength_threshold == 1.0
    assert all(isinstance(value, float) for value in (
        params.half_life_days,
        params.idle_days,
        params.score_threshold,
        params.strength_threshold,
    ))


def test_resolve_type_before_epistemic() -> None:
    table = _typed_table()
    bucket, params = table.resolve(
        SimpleNamespace(memory_type="preference", epistemic="fact")
    )
    assert bucket == "type:preference"
    assert params == table.by_type["preference"]
    assert params.half_life_days == 180.0
    assert params.idle_days == 90.0
    assert params.score_threshold is None


def test_resolve_unknown_type_uses_epistemic() -> None:
    table = _typed_table()
    bucket, params = table.resolve(_Doc(memory_type="question", epistemic="fact"))
    assert bucket == "epistemic:fact"
    assert params == table.by_epistemic["fact"]
    assert params.half_life_days == 30.0
    assert params.score_threshold == 0.2


def test_resolve_missing_type_and_epistemic_is_global() -> None:
    table = _typed_table()
    bucket, params = table.resolve(SimpleNamespace())
    assert bucket == "global"
    assert params == TierParams()
    assert params.half_life_days is None
    assert params.idle_days is None
    assert params.score_threshold is None
    assert params.strength_threshold is None


def test_resolve_type_match_is_case_sensitive() -> None:
    table = _typed_table()
    bucket, params = table.resolve(
        SimpleNamespace(memory_type="Preference", epistemic="fact")
    )
    assert bucket == "epistemic:fact"
    assert bucket != "type:preference"
    assert params.half_life_days == 30.0

    bare, bare_params = table.resolve(_Doc(type_name="Preference"))
    assert bare == "global"
    assert bare_params == TierParams()


def test_resolve_namespace_and_attribute_docs() -> None:
    table = _typed_table()
    from_namespace = table.resolve(
        SimpleNamespace(type="preference", epistemic="fact")
    )
    from_object = table.resolve(_Doc(type_name="preference", epistemic="fact"))
    assert from_namespace == from_object
    assert from_object[0] == "type:preference"
    assert from_object[1].half_life_days == 180.0


def test_resolve_does_not_special_case_anchors() -> None:
    table = _typed_table()
    bucket, params = table.resolve(
        SimpleNamespace(anchor=True, memory_type="preference", epistemic="fact")
    )
    assert bucket == "type:preference"
    assert params.half_life_days == 180.0

    named, named_params = table.resolve(
        _Doc(anchor=True, memory_type="anchor", epistemic="fact")
    )
    assert named == "epistemic:fact"
    assert named_params == table.by_epistemic["fact"]
    assert math.isfinite(named_params.half_life_days or 0.0)
