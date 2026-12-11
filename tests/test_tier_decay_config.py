"""``Repository._validate_config_mapping`` keeps or rejects ``tier_decay``."""

from __future__ import annotations

import pytest

from memfw.core.errors import IntegrityError
from memfw.core.repository import Repository


def test_config_without_tier_decay_is_returned_unchanged() -> None:
    raw = {"schema_version": 1}
    result = Repository._validate_config_mapping(raw)
    assert result is raw
    assert result == {"schema_version": 1}


def test_disabled_negative_idle_days_names_path_and_hides_value() -> None:
    raw = {
        "schema_version": 1,
        "tier_decay": {
            "enabled": False,
            "by_type": {"preference": {"idle_days": -1}},
        },
    }
    with pytest.raises(IntegrityError) as exc:
        Repository._validate_config_mapping(raw)
    message = str(exc.value)
    assert "tier_decay.by_type.preference.idle_days" in message
    assert "-1" not in message


def test_enabled_table_is_accepted_and_not_stripped() -> None:
    tier_decay = {
        "enabled": True,
        "by_type": {
            "preference": {
                "half_life_days": 14,
                "idle_days": 30,
                "score_threshold": 0.2,
                "strength_threshold": 0.4,
            }
        },
        "by_epistemic": {"fact": {"idle_days": 90}},
    }
    raw = {"schema_version": 1, "tier_decay": tier_decay}
    result = Repository._validate_config_mapping(raw)
    assert result is raw
    assert result["tier_decay"] is tier_decay


def test_by_epistemic_opinion_is_rejected() -> None:
    raw = {
        "schema_version": 1,
        "tier_decay": {
            "enabled": True,
            "by_epistemic": {"opinion": {"idle_days": 30}},
        },
    }
    with pytest.raises(IntegrityError) as exc:
        Repository._validate_config_mapping(raw)
    assert "tier_decay.by_epistemic.opinion" in str(exc.value)


def test_tier_decay_list_must_be_a_mapping_without_echoing_it() -> None:
    raw = {"schema_version": 1, "tier_decay": []}
    with pytest.raises(IntegrityError) as exc:
        Repository._validate_config_mapping(raw)
    message = str(exc.value)
    assert "tier_decay must be a mapping" in message
    assert "[]" not in message
