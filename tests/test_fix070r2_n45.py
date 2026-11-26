"""fix070r2 070-N45 (+ 070-N46 whitespace half), catalog-v1 §4 (synthetic data only).

N45: the privacy field, the sensitivity field and every ``privacy:<class>`` /
``sensitivity:<class>`` tag take part in classification; the strictest wins.
Tags are trimmed, prefixes compared case-insensitively, ``<class>`` maps through
the §4 table. Other prefixes such as ``x-sensitivity:`` do not qualify.
N46: a whitespace-only value is not empty and maps to ``unknown``; C1 (§6.4)
is unchanged (absent/null/"" ObjectRecord privacy is ``public``).
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
for _pkg in ("memfw-catalog-contract",):
    _src = str(_ROOT / "packages" / _pkg / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from memfw_catalog_contract import admit  # noqa: E402
from memfw_catalog_contract.admission import (  # noqa: E402
    _privacy,
    classify_privacy,
    normalize_privacy,
)
from memfw_catalog_contract.models import ObjectRecord  # noqa: E402

NOW = datetime(2026, 1, 1, tzinfo=UTC)
MISSING = object()
RESOLVE = {"name": "projection", "stage": "resolve", "now": NOW}
RESOLVE_ALL = {**RESOLVE, "clearance": frozenset({"none", "local-private"})}


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    for key in ("MEMFW_CATALOG_ADMIT_QMD", "MEMFW_CATALOG_DB", "MEMFW_CATALOG_ADMIT_FTS"):
        monkeypatch.delenv(key, raising=False)


def _record(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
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
    for key, value in overrides.items():
        if value is MISSING:
            base.pop(key, None)
        else:
            base[key] = value
    return base


def _cls(**overrides: Any) -> str:
    return _privacy(ObjectRecord(**_record(**overrides)))


# ------------------------------------------------------------------ counter-examples


def test_public_field_loses_to_privacy_local_private_tag() -> None:
    assert _cls(privacy="public", tags=("privacy:local-private",)) == "local-private"
    assert admit(_record(tags=("privacy:local-private",)), RESOLVE).reason == "filtered_privacy"
    verdict = admit(_record(tags=("privacy:local-private",)), RESOLVE_ALL)
    assert verdict.reason is None and "privacy:local-private" in verdict.labels


@pytest.mark.parametrize(
    "tag",
    [" Sensitivity:Local-Private ", "SENSITIVITY:local-private", "\tprivacy:LOCAL-PRIVATE\n"],
)
def test_trimmed_case_insensitive_tag_is_local_private(tag: str) -> None:
    assert _cls(privacy="public", tags=(tag,)) == "local-private"


@pytest.mark.parametrize("value", ["   ", "\t", " \n "])
def test_whitespace_only_field_is_unknown(value: str) -> None:
    assert normalize_privacy(value) == "unknown"
    assert classify_privacy(value) == "unknown"
    assert _cls(privacy=value) == "unknown"
    assert admit(_record(privacy=value), RESOLVE_ALL).reason == "filtered_privacy"


@pytest.mark.parametrize("tag", ["privacy:   ", "sensitivity:\t", " privacy: \n"])
def test_whitespace_only_tag_class_is_unknown(tag: str) -> None:
    assert _cls(privacy="public", tags=(tag,)) == "unknown"


def test_whitespace_only_sensitivity_field_is_unknown() -> None:
    assert _cls(privacy="public", sensitivity_class="  ") == "unknown"


def test_sensitivity_field_and_tags_all_take_part() -> None:
    # The sensitivity field no longer hides the tags (strictest wins).
    assert (
        _cls(privacy="public", sensitivity_class="public", tags=("privacy:local-private",))
        == "local-private"
    )
    assert _cls(privacy="public", sensitivity_class="local-private") == "local-private"
    assert (
        _cls(privacy="public", tags=("privacy:local-private", "sensitivity:mystery"))
        == "unknown"
    )


def test_unknown_tag_class_is_unknown() -> None:
    assert _cls(privacy="public", tags=("privacy:not-a-level",)) == "unknown"


# ------------------------------------------------------------------ positive cases


def test_sensitivity_public_tag_is_public_not_unknown() -> None:
    assert _cls(privacy="public", tags=("sensitivity:public",)) == "public"
    assert _cls(privacy="public", tags=("privacy:none", "privacy:public")) == "public"
    assert admit(_record(tags=("sensitivity:public",)), RESOLVE).reason is None


def test_shared_tag_and_field() -> None:
    assert _cls(privacy="fleet") == "shared"
    # public and shared have equal strictness; the declared field keeps the tie.
    assert _cls(privacy="shared", tags=("sensitivity:public",)) == "shared"
    assert _cls(privacy="fleet", tags=("privacy:public",)) == "shared"
    assert admit(_record(privacy="fleet", tags=("privacy:fleet",)), RESOLVE).reason is None


@pytest.mark.parametrize(
    "tag", ["x-sensitivity:local-private", "xprivacy:local-private", "my-privacy:secret", "privacy"]
)
def test_other_prefixes_do_not_count(tag: str) -> None:
    assert _cls(privacy="public", tags=(tag,)) == "public"
    assert admit(_record(tags=(tag,)), RESOLVE).reason is None


@pytest.mark.parametrize("value", [MISSING, None, ""], ids=["missing", "null", "empty"])
def test_c1_absent_null_empty_still_public(value: Any) -> None:
    assert _cls(privacy=value) == "public"
    assert admit(_record(privacy=value), RESOLVE).reason is None


def test_no_tags_no_field_is_public() -> None:
    assert normalize_privacy(None) == "public"
    assert normalize_privacy("") == "public"
    assert _cls(privacy=MISSING, tags=()) == "public"


def test_padded_known_values_still_normalise() -> None:
    assert normalize_privacy(" Public ") == "public"
    assert normalize_privacy(" fleet ") == "shared"
    assert normalize_privacy(" Local-Private ") == "local-private"


def test_legacy_sensitivity_private_tag_unchanged() -> None:
    # Existing legacy behaviour (many callers/tests): sensitivity:private is local-private.
    assert _cls(privacy=MISSING, tags=("sensitivity:private",)) == "local-private"
    assert _cls(privacy="public", tags=("sensitivity:Private",)) == "local-private"
    assert _cls(tags=("sensitivity:private", "sensitivity:secret")) == "unknown"
    assert _cls(privacy="public", sensitivity_private=True) == "local-private"


@pytest.mark.parametrize("tag", ["sensitivity:", "privacy:", " Privacy: ", "SENSITIVITY:\t"])
def test_tag_without_class_fails_closed(tag: str) -> None:
    """A privacy/sensitivity tag naming no class stays unknown (no relaxation)."""

    assert _cls(privacy="public", tags=(tag,)) == "unknown"
