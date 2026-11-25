"""M17: the single ``admit()`` rule and its three profiles.

Contract: ``catalog-v1`` section 5 (change events and kind) and section 6
(admission profiles).

The rules are ordered, and the order is part of the contract: the tombstone
rule comes first, then kind admission, then the profile's own chain.  A test
that only checks the final verdict would not notice a reordering, so the
ordering is pinned here too.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from conftest import NOW, PAST, profile, record, temporal_record


def verdict_of(catalog, obj, prof):
    return catalog.admit(obj, prof)


# ---------------------------------------------------------------------------
# section 6: the shape of the call
# ---------------------------------------------------------------------------


def test_a_plain_memory_object_is_admitted(catalog) -> None:
    """catalog-v1 section 6: reason None means admitted."""
    verdict = verdict_of(catalog, record(), profile(name="compat"))
    assert verdict.reason is None
    assert verdict.weight == 1.0


def test_a_mapping_and_a_record_are_both_accepted(catalog) -> None:
    """catalog-v1 section 6: "accepts an ObjectRecord (or its mapping equivalent)"."""
    as_record = catalog.ObjectRecord(ref="mem:alpha", kind="memory", tenant="")
    from_mapping = verdict_of(catalog, record(), profile(name="compat"))
    from_object = verdict_of(catalog, as_record, profile(name="compat"))
    assert from_mapping.reason == from_object.reason
    assert tuple(from_mapping.labels) == tuple(from_object.labels)
    assert from_mapping.weight == from_object.weight


@pytest.mark.parametrize("name", ["compat", "strict", "projection"])
def test_the_three_named_profiles_exist(catalog, name: str) -> None:
    """catalog-v1 section 6: one of compat, strict, projection."""
    verdict = verdict_of(catalog, record(), name)
    assert verdict.reason is None


def test_an_unknown_profile_name_is_rejected(catalog) -> None:
    """catalog-v1 section 6: "names/stages must be known"."""
    with pytest.raises(ValueError):
        verdict_of(catalog, record(), "lenient")


def test_an_unknown_profile_key_is_rejected(catalog) -> None:
    """catalog-v1 section 6: "Unknown keys are rejected"."""
    with pytest.raises(ValueError):
        verdict_of(catalog, record(), {"name": "compat", "check_everything": True})


def test_a_string_is_not_a_sequence_of_strings(catalog) -> None:
    """catalog-v1 section 6: "String sequences must be real sequences, not strings"."""
    with pytest.raises(ValueError):
        verdict_of(catalog, record(), {"name": "compat", "allowed_sources": "memory"})


def test_a_non_boolean_is_not_a_boolean(catalog) -> None:
    """catalog-v1 section 6: "booleans must be booleans"."""
    with pytest.raises(ValueError):
        verdict_of(catalog, record(), {"name": "compat", "check_privacy": "yes"})


def test_a_naive_timestamp_is_rejected(catalog) -> None:
    """catalog-v1 section 6: "now and as_of must be timezone-aware"."""
    naive = datetime(2026, 11, 23, 12, 0, 0)
    with pytest.raises(ValueError):
        verdict_of(catalog, record(), {"name": "compat", "now": naive})
    with pytest.raises(ValueError):
        verdict_of(catalog, record(), {"name": "compat", "as_of": naive})


def test_off_host_is_only_valid_for_the_projection_profile(catalog) -> None:
    """catalog-v1 section 6: "off_host is valid only for projection"."""
    with pytest.raises(ValueError):
        verdict_of(catalog, record(), {"name": "compat", "off_host": True})
    with pytest.raises(ValueError):
        verdict_of(catalog, record(), {"name": "strict", "off_host": True})
    verdict_of(catalog, record(), {"name": "projection", "stage": "build", "off_host": True})


def test_an_unknown_stage_is_rejected(catalog) -> None:
    """catalog-v1 section 6: "names/stages must be known"."""
    with pytest.raises(ValueError):
        verdict_of(catalog, record(), {"name": "projection", "stage": "publish"})


def test_invalid_metadata_fails_closed_instead_of_raising(catalog) -> None:
    """catalog-v1 section 6: "Invalid metadata fails closed rather than raising".

    An anchor reference without its target is incomplete metadata; the
    admission must refuse it with a reason instead of raising.
    """
    verdict = verdict_of(
        catalog,
        record(anchor="some-target"),
        {"name": "projection", "stage": "resolve"},
    )
    assert verdict.reason == "missing_meta"


# ---------------------------------------------------------------------------
# section 3: the tombstone rule comes first
# ---------------------------------------------------------------------------


def test_an_active_tombstone_wins_over_every_other_rule(catalog) -> None:
    """catalog-v1 section 3: "An active tombstone makes admit return tombstone"."""
    tombstoned = record(
        ref="mem:alpha",
        kind="memory",
        tier="cold",
        is_stub=True,
        privacy="local-private",
        tombstone=catalog.Tombstone(ref="mem:alpha", reason="deleted", time=NOW),
    )
    verdict = verdict_of(catalog, tombstoned, {"name": "projection", "stage": "build"})
    assert verdict.reason == "tombstone"


def test_a_tombstone_outranks_the_kind_rule(catalog) -> None:
    """catalog-v1 section 5: kind admission is "the first non-tombstone rule"."""
    tombstoned = record(
        ref="note:catalog/n.md#H",
        kind="note",
        tombstone=catalog.Tombstone(ref="note:catalog/n.md#H", reason="gone", time=NOW),
    )
    verdict = verdict_of(catalog, tombstoned, {"name": "projection", "stage": "build"})
    assert verdict.reason == "tombstone"


# ---------------------------------------------------------------------------
# section 5: kind admission
# ---------------------------------------------------------------------------


def test_a_kind_outside_the_profile_is_refused(catalog) -> None:
    """catalog-v1 section 5: "any other kind outside kind_set returns kind"."""
    verdict = verdict_of(
        catalog, record(ref="kh:catalog/n.md#H", kind="note"), profile(name="compat")
    )
    assert verdict.reason == "kind"


def test_the_profile_kind_set_is_honoured(catalog) -> None:
    """catalog-v1 section 5: "A profile declares kind_set (default memory)"."""
    verdict = verdict_of(
        catalog,
        record(ref="kh:catalog/n.md#H", kind="note"),
        {"name": "projection", "stage": "build", "kind_set": ("memory", "note")},
    )
    assert verdict.reason != "kind"


def test_a_marker_tagged_memory_is_treated_as_an_event(catalog) -> None:
    """catalog-v1 section 5: "A marker-tagged memory is treated as event"."""
    marker = catalog.DEFAULT_CHANGE_EVENT_PREFIX + "something"
    verdict = verdict_of(
        catalog,
        record(tags=(marker,)),
        {"name": "projection", "stage": "build", "include_change_events": False},
    )
    assert verdict.reason == "change_event"


def test_a_change_event_is_admitted_when_events_are_enabled(catalog) -> None:
    """catalog-v1 section 5: an excluded change event returns change_event."""
    marker = catalog.DEFAULT_CHANGE_EVENT_PREFIX + "something"
    verdict = verdict_of(
        catalog,
        record(tags=(marker,)),
        {"name": "projection", "stage": "build", "include_change_events": True},
    )
    assert verdict.reason != "change_event"


def test_the_change_event_prefix_is_case_sensitive(catalog) -> None:
    """catalog-v1 section 5: "case-sensitive fleet_path:feedback-change-event- prefix"."""
    marker = catalog.DEFAULT_CHANGE_EVENT_PREFIX.upper() + "x"
    verdict = verdict_of(
        catalog,
        record(tags=(marker,)),
        {"name": "projection", "stage": "build", "include_change_events": False},
    )
    assert verdict.reason != "change_event"


def test_a_mid_string_prefix_does_not_qualify(catalog) -> None:
    """catalog-v1 section 5: "a mid-string prefix ... does not qualify"."""
    marker = "x" + catalog.DEFAULT_CHANGE_EVENT_PREFIX + "y"
    verdict = verdict_of(
        catalog,
        record(tags=(marker,)),
        {"name": "projection", "stage": "build", "include_change_events": False},
    )
    assert verdict.reason != "change_event"


def test_a_leading_whitespace_does_not_qualify(catalog) -> None:
    """catalog-v1 section 5: "leading whitespace ... does not qualify"."""
    marker = " " + catalog.DEFAULT_CHANGE_EVENT_PREFIX + "x"
    verdict = verdict_of(
        catalog,
        record(tags=(marker,)),
        {"name": "projection", "stage": "build", "include_change_events": False},
    )
    assert verdict.reason != "change_event"


def test_a_title_does_not_make_an_event(catalog) -> None:
    """catalog-v1 section 5: "A title ... does not qualify"."""
    marker = catalog.DEFAULT_CHANGE_EVENT_PREFIX + "x"
    verdict = verdict_of(
        catalog,
        record(title=marker),
        {"name": "projection", "stage": "build", "include_change_events": False},
    )
    assert verdict.reason != "change_event"


def test_a_custom_change_event_prefix_is_accepted(catalog) -> None:
    """catalog-v1 section 5: "A custom prefix may be supplied explicitly"."""
    verdict = verdict_of(
        catalog,
        record(tags=("custom:change-1",)),
        {
            "name": "projection",
            "stage": "build",
            "include_change_events": False,
            "change_event_prefix": "custom:change-",
        },
    )
    assert verdict.reason == "change_event"


# ---------------------------------------------------------------------------
# section 6.3: the build stage
# ---------------------------------------------------------------------------


def test_the_build_stage_excludes_stub_by_default(catalog) -> None:
    """catalog-v1 section 6.3: "Default build settings exclude stub, cold and retired"."""
    verdict = verdict_of(
        catalog,
        record(is_stub=True),
        {"name": "projection", "stage": "build"},
    )
    assert verdict.reason is not None


def test_the_build_stage_excludes_the_cold_tier(catalog) -> None:
    """catalog-v1 section 6.3: "cold reason for tier cold"."""
    verdict = verdict_of(
        catalog, record(tier="cold"), {"name": "projection", "stage": "build"}
    )
    assert verdict.reason == "cold"


def test_the_build_stage_excludes_retired(catalog) -> None:
    """catalog-v1 section 6.3: the excluded lifecycle is returned as the reason."""
    verdict = verdict_of(
        catalog, record(lifecycle="retired"), {"name": "projection", "stage": "build"}
    )
    assert verdict.reason == "retired"


def test_the_build_stage_reports_the_skipped_privacy_class(catalog) -> None:
    """catalog-v1 section 6.3: "skipped privacy class" is the last rule.

    The contract does not give the reason *string* for this step; the product
    uses the generic ``privacy``.  The oracle comparison against the QMD
    ``_skip_reason`` chain is in test_catalog_equivalence.py.
    """
    verdict = verdict_of(
        catalog,
        record(privacy="local-private"),
        {"name": "projection", "stage": "build", "skip_privacy": ("local-private",)},
    )
    assert verdict.reason == "privacy"


def test_the_build_stage_emits_no_labels_and_weight_one(catalog) -> None:
    """catalog-v1 section 6.3: "emits no labels, weight 1.0"."""
    verdict = verdict_of(
        catalog,
        record(status="disputed", epistemic="fact"),
        {"name": "projection", "stage": "build"},
    )
    assert verdict.weight == 1.0
    assert tuple(verdict.labels) == ()


def test_off_host_admission_permits_only_public_and_shared(catalog) -> None:
    """catalog-v1 section 6.3: off-host rejects local-private and unknown.

    The safeguard cannot be overridden by skip_privacy or clearance.
    """
    for privacy in ("local-private", "unknown"):
        verdict = verdict_of(
            catalog,
            record(privacy=privacy),
            {"name": "projection", "stage": "build", "off_host": True},
        )
        assert verdict.reason is not None, privacy
        verdict_with_clearance = verdict_of(
            catalog,
            record(privacy=privacy),
            {
                "name": "projection",
                "stage": "build",
                "off_host": True,
                "clearance": ("local-private", "unknown"),
            },
        )
        assert verdict_with_clearance.reason is not None, privacy


def test_off_host_admission_permits_public_and_shared(catalog) -> None:
    """catalog-v1 section 6.3: "off-host admission permits only public and shared"."""
    for privacy in ("public", "shared"):
        verdict = verdict_of(
            catalog,
            record(privacy=privacy),
            {"name": "projection", "stage": "build", "off_host": True},
        )
        assert verdict.reason is None, privacy


# ---------------------------------------------------------------------------
# section 6.4: the resolve stage
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"join_status": "unjoined", "lifecycle_join": "unjoined"}, "filtered_unjoined"),
        ({"is_stub": True}, "filtered_archived"),
        ({"tier": "cold"}, "filtered_archived"),
        ({"privacy": "local-private"}, "filtered_privacy"),
        ({"tenant": "other"}, "filtered_tenant"),
        ({"lifecycle": "mystery"}, "filtered_lifecycle_unknown"),
        ({"lifecycle": "retired"}, "filtered_retired"),
        ({"lifecycle": "superseded"}, "filtered_superseded"),
    ],
)
def test_the_resolve_stage_reason_codes(catalog, overrides: dict, reason: str) -> None:
    """catalog-v1 section 6.4: the reason code of every resolve rule."""
    verdict = verdict_of(
        catalog, record(**overrides), {"name": "projection", "stage": "resolve"}
    )
    assert verdict.reason == reason


def test_the_resolve_stage_reports_an_expired_object(catalog) -> None:
    """catalog-v1 section 6.4: "expiry (strictly older than now) -> filtered_expired"."""
    verdict = verdict_of(
        catalog,
        temporal_record(valid_to=PAST),
        {"name": "projection", "stage": "resolve", "now": NOW},
    )
    assert verdict.reason == "filtered_expired"


def test_the_resolve_stage_reports_an_unparsable_expiry(catalog) -> None:
    """catalog-v1 section 6.4: "unparsable valid_to/valid_until -> filtered_expiry_unparsable"."""
    verdict = verdict_of(
        catalog,
        record(valid_to="not-a-timestamp"),
        {"name": "projection", "stage": "resolve", "now": NOW},
    )
    assert verdict.reason == "filtered_expiry_unparsable"


def test_include_retired_keeps_the_object_with_its_labels(catalog) -> None:
    """catalog-v1 section 6.4: include_retired keeps retired objects."""
    kept = verdict_of(
        catalog,
        record(lifecycle="retired"),
        {"name": "projection", "stage": "resolve", "include_retired": True},
    )
    assert kept.reason is None
    assert "retired" in tuple(kept.labels)
    dropped = verdict_of(
        catalog,
        record(lifecycle="retired"),
        {"name": "projection", "stage": "resolve", "include_retired": False},
    )
    assert dropped.reason == "filtered_retired"


# ---------------------------------------------------------------------------
# section 4: the privacy vocabulary
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "public"),
        ("", "public"),
        ("none", "public"),
        ("null", "public"),
        ("public", "public"),
        ("fleet", "shared"),
        ("shared", "shared"),
        ("local-private", "local-private"),
        ("something-else", "unknown"),
    ],
)
def test_the_privacy_vocabulary(catalog, raw, expected: str) -> None:
    """catalog-v1 section 4: the legacy input table."""
    assert catalog.normalize_privacy(raw) == expected


def test_unknown_privacy_fails_closed(catalog) -> None:
    """catalog-v1 section 4: "Unknown always fails closed when privacy is checked"."""
    verdict = verdict_of(
        catalog,
        record(privacy="mystery"),
        {"name": "projection", "stage": "resolve"},
    )
    assert verdict.reason == "filtered_privacy"


def test_legacy_labels_are_not_emitted_except_for_local_private(catalog) -> None:
    """catalog-v1 section 4: public/shared produce no privacy label."""
    public = verdict_of(
        catalog, record(privacy="public"), {"name": "projection", "stage": "resolve"}
    )
    assert "privacy:public" not in public.labels
    shared = verdict_of(
        catalog, record(privacy="shared"), {"name": "projection", "stage": "resolve"}
    )
    assert "privacy:shared" not in shared.labels


def test_local_private_produces_a_privacy_label(catalog) -> None:
    """catalog-v1 section 4: "local-private produces privacy:local-private".

    Historical note: this used to be a **product defect**.  In the resolve
    stage an object whose privacy class is ``local-private`` was *admitted*
    (``reason=None``) but came back with no ``privacy:local-private`` label
    (``labels=()``).  Rev 26 reported it
    (``/Users/leo/conductor-wt/inbox/reports/minimax-rev26-20261123.md``
    section 3.2, measured on ``kimi/catalog-contract@7e7ab31f``), and the
    developer fixed it in the same commit as the unknown-privacy fix,
    ``8bc762ba`` ("fix: close catalog admission privacy gaps"), which is an
    ancestor of ``kimi/admit-everywhere`` @ ``eaf3fe7a``.  The fix is read
    from that commit's diff -- the resolve stage gained
    ``if privacy == "local-private": labels.append("privacy:local-private")``
    -- not from a runtime experiment at that commit.

    (Re-measured at ``7e7ab31f`` while writing this note: the compat and
    strict profiles *do* emit the label when their privacy check is on, so
    the resolve stage was the one that dropped it.)

    On ``eaf3fe7a`` this test XPASSed -- that was measured in rev 32
    (2026-11-23) by running this suite at that ref; the ``xfail`` marker was
    therefore removed on that date and the assertion became a hard one: a
    regression is now a failure, not an expected outcome.

    (On a ref older than ``8bc762ba`` this one **fails** instead of xfail --
    that is the state before the defect was fixed, and it is expected.)
    """
    verdict = verdict_of(
        catalog,
        record(privacy="local-private"),
        {"name": "projection", "stage": "resolve", "clearance": ("local-private",)},
    )
    assert verdict.reason is None
    assert "privacy:local-private" in tuple(verdict.labels)


def test_legacy_clearance_none_expands_to_public_and_shared(catalog) -> None:
    """catalog-v1 section 4: "Legacy clearance none expands to {public, shared}"."""
    rejected = verdict_of(
        catalog,
        record(privacy="local-private"),
        {"name": "projection", "stage": "resolve", "clearance": ("none",)},
    )
    assert rejected.reason == "filtered_privacy"
    admitted = verdict_of(
        catalog,
        record(privacy="public"),
        {"name": "projection", "stage": "resolve", "clearance": ("none",)},
    )
    assert admitted.reason is None
