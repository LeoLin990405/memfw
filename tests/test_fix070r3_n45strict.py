"""fix070r3 070-N45 strict tag class (Leo 2026-11-26), catalog-v1 §4; synthetic only.

catalog-v1 §4 "Tag class matching (Leo 2026-11-26)": a privacy/sensitivity tag
is recognised after trimming surrounding whitespace with the prefix compared
case-insensitively, but the ``<class>`` after the colon is compared literally
against the §4 table (no case-fold, no trim). An empty class is ``unknown``.
The new table row maps ``private`` in a ``sensitivity:`` tag only to
``local-private``.

admit-everywhere-v1 §2 "Documented differences (Leo 2026-11-26, 070-N45)": the
differential test against the legacy projection path lists every expected
difference explicitly instead of requiring identity.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
for _src in (_ROOT / "packages" / "memfw-catalog-contract" / "src", _ROOT / "src"):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

from memfw_catalog_contract import admit  # noqa: E402
from memfw_catalog_contract.admission import (  # noqa: E402
    _privacy,
    _privacy_tag_class,
)
from memfw_catalog_contract.models import ObjectRecord  # noqa: E402

NOW = datetime(2026, 1, 1, tzinfo=UTC)
MISSING = object()
RESOLVE_ALL = {
    "name": "projection",
    "stage": "resolve",
    "now": NOW,
    "clearance": frozenset({"none", "local-private"}),
}
BUILD_OFF_HOST = {"name": "projection", "stage": "build", "now": NOW, "off_host": True}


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


@pytest.mark.parametrize(
    "tag",
    [
        "privacy:PUBLIC",
        "privacy:Shared",
        "privacy: public",  # space after the colon: not trimmed
        "privacy:public x",  # trailing junk after the class
        "privacy:Local-Private",
        "privacy:LOCAL-PRIVATE",
        "privacy:FLEET",
        "privacy:None",
        "privacy:NULL",
        "sensitivity:PUBLIC",
        "sensitivity:Private",
        "sensitivity:PRIVATE",
        "sensitivity: private",
        "sensitivity: local-private",
        " Sensitivity:Local-Private ",
        "\tprivacy:LOCAL-PRIVATE\n",
    ],
)
def test_case_or_space_variant_class_is_unknown(tag: str) -> None:
    assert _privacy_tag_class(tag) == "unknown"
    assert _cls(privacy="public", tags=(tag,)) == "unknown"
    # unknown fails closed everywhere, even with full local clearance.
    assert admit(_record(tags=(tag,)), RESOLVE_ALL).reason == "filtered_privacy"
    assert admit(_record(tags=(tag,)), BUILD_OFF_HOST).reason == "privacy"


def test_privacy_private_is_unknown_sensitivity_only_row() -> None:
    # The new §4 row applies to a sensitivity: tag only.
    assert _privacy_tag_class("privacy:private") == "unknown"
    assert _privacy_tag_class("PRIVACY:private") == "unknown"
    assert _cls(privacy="public", tags=("privacy:private",)) == "unknown"


@pytest.mark.parametrize(
    "tag", ["privacy:", "sensitivity:", " privacy: ", "SENSITIVITY:\t", "privacy:   "]
)
def test_empty_or_whitespace_class_is_unknown(tag: str) -> None:
    # The empty-is-public row is a field rule, never a tag rule.
    assert _privacy_tag_class(tag) == "unknown"
    assert _cls(privacy="public", tags=(tag,)) == "unknown"


# ------------------------------------------------------------------ positive cases


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("privacy:public", "public"),
        ("privacy:none", "public"),
        ("privacy:null", "public"),
        ("privacy:shared", "shared"),
        ("privacy:fleet", "shared"),
        ("privacy:local-private", "local-private"),
        ("sensitivity:public", "public"),
        ("sensitivity:none", "public"),
        ("sensitivity:null", "public"),
        ("sensitivity:shared", "shared"),
        ("sensitivity:fleet", "shared"),
        ("sensitivity:local-private", "local-private"),
        ("sensitivity:private", "local-private"),
        # Surrounding whitespace on the whole tag is trimmed; the prefix is
        # case-insensitive. Only the class is literal.
        ("  privacy:local-private\n", "local-private"),
        ("PRIVACY:shared", "shared"),
        ("Sensitivity:private", "local-private"),
        ("\tSENSITIVITY:public ", "public"),
    ],
)
def test_literal_table_classes_map(tag: str, expected: str) -> None:
    assert _privacy_tag_class(tag) == expected
    assert _cls(privacy="public", tags=(tag,)) == expected


@pytest.mark.parametrize(
    "tag", ["topic:x", "x-sensitivity:PUBLIC", "privacy", "my-privacy:secret", "", 7]
)
def test_non_privacy_tags_are_not_classified(tag: object) -> None:
    assert _privacy_tag_class(tag) is None


def test_local_private_tag_admitted_locally_with_label_not_off_host() -> None:
    tags = ("sensitivity:private",)
    verdict = admit(_record(tags=tags), RESOLVE_ALL)
    assert verdict.reason is None and "privacy:local-private" in verdict.labels
    assert admit(_record(tags=tags), BUILD_OFF_HOST).reason == "privacy"


def test_field_layer_unchanged_c1() -> None:
    assert _cls(privacy=MISSING) == "public"
    assert _cls(privacy=None) == "public"
    assert _cls(privacy="") == "public"
    assert _cls(privacy="   ") == "unknown"


# ------------------------------------------------------------------ differential
#
# fix070r3 I2: the differential runs the real QMD projection build chain on
# both sides, not the classifiers in isolation:
#   legacy = joined_record + _skip_reason with MEMFW_CATALOG_ADMIT_QMD unset
#            (the retained _legacy_skip_reason);
#   new    = joined_record + _skip_reason with MEMFW_CATALOG_ADMIT_QMD=1
#            (_catalog_object_record + admit()).
# Each case is built twice, with skip_privacy=("unknown",) and
# ("local-private", "unknown"), which gives three buckets: "open" (public or
# shared: kept by both), "local-private" (kept only by the first), "unknown"
# (skipped by both). The field is the lifecycle item's privacy (privacy_raw).

# Field values the legacy projection path and the contract already agree on.
_FIELDS: tuple[object, ...] = (
    MISSING,
    None,
    "",
    "public",
    "none",
    "fleet",
    "shared",
    "local-private",
    "secret",
)
_TAG_SETS: tuple[tuple[str, ...], ...] = (
    (),
    ("topic:x",),
    ("sensitivity:public",),
    ("sensitivity:private",),
    ("sensitivity:Private",),
    ("sensitivity:secret",),
    ("privacy:public",),
    ("privacy:shared",),
    ("privacy:local-private",),
    ("privacy:PUBLIC",),
    ("privacy:",),
    (" sensitivity:private",),
    ("sensitivity:private", "privacy:local-private"),
)

_N45 = "catalog-v1 §4 N45 (Leo 2026-11-25): every privacy:/sensitivity: tag takes part"
_N45_TRIM = "catalog-v1 §4 N45: a tag is recognised after trimming surrounding whitespace"
_LITERAL = "catalog-v1 §4 Tag class matching (Leo 2026-11-26): literal class"
_EMPTY = "catalog-v1 §4 Tag class matching (Leo 2026-11-26): empty tag class is unknown"
_OPEN_FIELDS = (MISSING, None, "", "public", "none", "fleet", "shared")


def _expected_differences() -> dict[tuple[object, tuple[str, ...]], tuple[str, str, str]]:
    """Frozen (legacy bucket, new bucket, source) per (field, tags), real chain."""

    diffs: dict[tuple[object, tuple[str, ...]], tuple[str, str, str]] = {}
    for field in _OPEN_FIELDS:
        # Legacy tag_privacy_class reads sensitivity:public as unknown.
        diffs[(field, ("sensitivity:public",))] = ("unknown", "open", _N45)
        # Legacy ignores privacy: tags.
        diffs[(field, ("privacy:local-private",))] = ("open", "local-private", _N45)
        # Legacy does not trim, so it never saw the tag.
        diffs[(field, (" sensitivity:private",))] = ("open", "local-private", _N45_TRIM)
        diffs[(field, ("privacy:PUBLIC",))] = ("open", "unknown", _LITERAL)
        diffs[(field, ("privacy:",))] = ("open", "unknown", _EMPTY)
    for field in (*_OPEN_FIELDS, "local-private"):
        # Legacy case-folds sensitivity:Private to private.
        diffs[(field, ("sensitivity:Private",))] = ("local-private", "unknown", _LITERAL)
    diffs[("local-private", ("sensitivity:public",))] = ("unknown", "local-private", _N45)
    diffs[("local-private", ("privacy:PUBLIC",))] = ("local-private", "unknown", _LITERAL)
    diffs[("local-private", ("privacy:",))] = ("local-private", "unknown", _EMPTY)
    return diffs


def _build_bucket(
    monkeypatch: pytest.MonkeyPatch, field: object, tags: tuple[str, ...], *, enabled: bool
) -> str:
    from memfw import projection as qmd
    from memfw.core.models import MemoryDocument
    from memfw.projection import JoinResult, ProjectionPolicy

    if enabled:
        monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    else:
        monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QMD", raising=False)
    document = MemoryDocument(
        id="alpha",
        title="alpha",
        created_at=NOW,
        updated_at=NOW,
        body="synthetic body",
        source="synthetic-source",
        tags=["fleet_path:synthetic.md", *tags],
    )
    item: dict[str, Any] = {"lifecycle": "active"}
    if field is not MISSING:
        item["privacy"] = field
    reasons = []
    for skip in (("unknown",), ("local-private", "unknown")):
        policy = ProjectionPolicy(skip_privacy=skip)
        record = qmd.joined_record(
            document, JoinResult("ok", "synthetic.md", item, "ok"), policy
        )
        reasons.append(qmd._skip_reason(document, record, policy, tombstones={}))
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QMD", raising=False)
    buckets = {
        (None, None): "open",
        (None, "privacy"): "local-private",
        ("privacy", "privacy"): "unknown",
    }
    return buckets[tuple(reasons)]


def test_differential_against_legacy_projection_lists_every_difference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    diffs = _expected_differences()
    seen: set[tuple[object, tuple[str, ...]]] = set()
    for field in _FIELDS:
        for tags in _TAG_SETS:
            key = (field, tags)
            legacy = _build_bucket(monkeypatch, field, tags, enabled=False)
            new = _build_bucket(monkeypatch, field, tags, enabled=True)
            if key in diffs:
                seen.add(key)
                assert (legacy, new) == diffs[key][:2], key
                assert legacy != new, key
            else:
                assert legacy == new, (key, legacy, new)
    # Every listed difference was exercised (no stale rows).
    assert seen == set(diffs)


def test_only_documented_n45_rows_relax() -> None:
    # The one relaxing direction is N45's sensitivity:public (admit-everywhere-v1
    # §2 Documented differences); every other row is stricter on the new path.
    order = {"open": 0, "local-private": 1, "unknown": 2}
    for (_field, tags), (legacy, new, source) in _expected_differences().items():
        if order[new] < order[legacy]:
            assert tags == ("sensitivity:public",) and source == _N45
