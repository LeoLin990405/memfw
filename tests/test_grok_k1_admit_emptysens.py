"""Admit-layer empty sensitivity field (catalog-v1 §4).

A top-level ``sensitivity_class`` that is empty, whitespace, YAML null, or
``none`` / ``null`` (trimmed, case-insensitive) adds no class. The privacy
field and the tags still decide. A whitespace privacy field stays unknown,
and a tag class stays literal.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from memfw_catalog_contract.admission import admit

NOW = datetime(2026, 1, 1, tzinfo=UTC)
_ONLY_PUBLIC = {"name": "projection", "stage": "resolve", "clearance": frozenset({"public"})}


def _record(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "ref": "mem:alpha",
        "kind": "memory",
        "tenant": "",
        "source": "",
        "privacy": "public",
        "status": "unconfirmed",
        "lifecycle": "active",
        "tier": "hot",
        "is_stub": False,
        "layer": "current",
        "lifecycle_join": "ok",
        "join_status": "ok",
        "tags": (),
    }
    base.update(overrides)
    return base


_PROFILES = {
    "compat": {"name": "compat", "now": NOW},
    "compat+privacy": {"name": "compat", "now": NOW, "check_privacy": True},
    "strict": {"name": "strict", "now": NOW},
    "resolve": {"name": "projection", "stage": "resolve", "now": NOW},
    "build": {"name": "projection", "stage": "build"},
    "build+off_host": {"name": "projection", "stage": "build", "off_host": True},
}


def _verdicts(obj: dict[str, object]) -> dict[str, tuple[str | None, tuple[str, ...]]]:
    return {
        name: (admit(obj, profile).reason, tuple(admit(obj, profile).labels))
        for name, profile in _PROFILES.items()
    }


@pytest.mark.parametrize(
    "value",
    [None, "", "   ", "\t", "none", "NULL", " null ", "public", " PUBLIC "],
)
def test_empty_sensitivity_field_matches_a_missing_field(value: object) -> None:
    assert _verdicts(_record(sensitivity_class=value)) == _verdicts(_record())


def test_a_real_sensitivity_class_still_tightens() -> None:
    shared = admit(_record(sensitivity_class=" shared "), _ONLY_PUBLIC)
    secret = admit(_record(sensitivity_class="secret"), _ONLY_PUBLIC)
    blank = admit(_record(sensitivity_class="   "), _ONLY_PUBLIC)
    assert shared.reason == "filtered_privacy"
    assert secret.reason == "filtered_privacy"
    assert blank.reason is None


def test_a_whitespace_privacy_field_stays_unknown() -> None:
    verdict = admit(_record(privacy="   "), _ONLY_PUBLIC)
    assert verdict.reason == "filtered_privacy"


@pytest.mark.parametrize("tag", ["sensitivity:", "sensitivity:NONE", "sensitivity: none"])
def test_sensitivity_tag_class_stays_literal(tag: str) -> None:
    verdict = admit(_record(tags=(tag,)), _ONLY_PUBLIC)
    assert verdict.reason == "filtered_privacy"
