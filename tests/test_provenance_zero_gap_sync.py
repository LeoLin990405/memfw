"""Tests for Stream 3: Zero-Gap ``stale`` Grace Window & Zero-LLM Pointer Migration."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from memfw.curation.provenance_sync import (
    detect_multi_source_conflicts,
    make_derived_record,
    reconcile_source_update,
    replace_stale_atomically,
    sweep_expired_stale,
)


def test_zero_llm_quote_migration_and_zero_gap_stale_grace_window() -> None:
    t0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
    unchanged = make_derived_record(
        "card-auth",
        source_path="docs/architecture.md",
        source_version=1,
        quote="All tokens expire after 15 minutes and require refresh rotation.",
        claim_key="auth.token_ttl",
        claim_value="15m",
    )
    edited = make_derived_record(
        "card-refund",
        source_path="docs/architecture.md",
        source_version=1,
        quote="Refunds are unconditional within 30 days.",
        claim_key="billing.refund_window",
        claim_value="30d",
    )
    other_file = make_derived_record(
        "card-other",
        source_path="docs/other.md",
        source_version=1,
        quote="Unrelated service fact.",
    )

    # Whitespace-reformatted quote for card-auth stays valid; card-refund was changed.
    new_text = (
        "# Architecture v2\n\n"
        "All tokens expire after   15 minutes\n"
        "and require refresh rotation.\n\n"
        "Refunds require unused status within 7 days.\n"
    )
    result = reconcile_source_update(
        [unchanged, edited, other_file],
        source_path="docs/architecture.md",
        old_version=1,
        new_version=2,
        new_text=new_text,
        now=t0,
        grace_window=timedelta(hours=6),
    )

    assert result.llm_calls == 0
    assert result.migrated_ids == ("card-auth",)
    assert result.staled_ids == ("card-refund",)
    assert result.untouched_ids == ("card-other",)

    by_id = {rec.id: rec for rec in result.records}
    assert by_id["card-auth"].status == "active"
    assert by_id["card-auth"].source_version == 2
    assert by_id["card-auth"].is_recallable(now=t0) is True

    # Edited record enters stale grace window: still recallable at t0 + 3h (zero gap!)
    assert by_id["card-refund"].status == "stale"
    assert by_id["card-refund"].source_version == 1
    assert by_id["card-refund"].stale_since == t0.isoformat()
    assert by_id["card-refund"].stale_grace_until == (t0 + timedelta(hours=6)).isoformat()
    assert by_id["card-refund"].is_recallable(now=t0 + timedelta(hours=3)) is True
    assert by_id["card-refund"].is_recallable(now=t0 + timedelta(hours=6)) is False

    # Repeated edit during grace window must NOT push grace_until further out
    result2 = reconcile_source_update(
        result.records,
        source_path="docs/architecture.md",
        old_version=2,
        new_version=3,
        new_text=new_text + "\nExtra note.",
        now=t0 + timedelta(hours=2),
        grace_window=timedelta(hours=6),
    )
    by_id2 = {rec.id: rec for rec in result2.records}
    assert by_id2["card-refund"].stale_grace_until == (t0 + timedelta(hours=6)).isoformat()

    # Sweep before expiry retires nothing; sweep at t0 + 6h retires stale record cleanly.
    before_sweep, retired_before = sweep_expired_stale(
        result2.records, now=t0 + timedelta(hours=5, minutes=59)
    )
    assert retired_before == ()
    assert {r.id: r.status for r in before_sweep}["card-refund"] == "stale"

    after_sweep, retired_after = sweep_expired_stale(result2.records, now=t0 + timedelta(hours=6))
    assert retired_after == ("card-refund",)
    assert {r.id: r.status for r in after_sweep}["card-refund"] == "retired"
    assert {r.id: r.is_recallable(now=t0 + timedelta(hours=6)) for r in after_sweep}[
        "card-refund"
    ] is False


def test_atomic_replacement_eliminates_recall_gap() -> None:
    t0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
    stale_card = make_derived_record(
        "card-refund-v1",
        source_path="docs/policy.md",
        source_version=1,
        quote="Refund within 30 days.",
    )
    reconciled = reconcile_source_update(
        [stale_card],
        source_path="docs/policy.md",
        old_version=1,
        new_version=2,
        new_text="Refund within 7 days if unused.",
        now=t0,
    )
    replacement = make_derived_record(
        "card-refund-v2",
        source_path="docs/policy.md",
        source_version=2,
        quote="Refund within 7 days if unused.",
    )
    swapped = replace_stale_atomically(
        reconciled.records,
        stale_id="card-refund-v1",
        replacement=replacement,
    )
    by_id = {r.id: r for r in swapped}
    assert by_id["card-refund-v1"].status == "replaced"
    assert by_id["card-refund-v1"].replaced_by == "card-refund-v2"
    assert by_id["card-refund-v1"].is_recallable(now=t0) is False
    assert by_id["card-refund-v2"].status == "active"
    assert by_id["card-refund-v2"].is_recallable(now=t0) is True


def test_multi_source_conflict_preserved_not_overwritten() -> None:
    t0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
    rec_a = make_derived_record(
        "m-billing",
        source_path="docs/billing.md",
        source_version=2,
        quote="Refund window is 7 days.",
        claim_key="refund.window",
        claim_value="7 days",
    )
    rec_b = make_derived_record(
        "m-support",
        source_path="notes/support.md",
        source_version=1,
        quote="Support FAQ says 30 days.",
        claim_key="refund.window",
        claim_value="30 days",
    )
    rec_agree = make_derived_record(
        "m-auth-1",
        source_path="docs/auth.md",
        source_version=1,
        quote="JWT TTL is 15m.",
        claim_key="auth.ttl",
        claim_value="15m",
    )
    rec_agree_2 = make_derived_record(
        "m-auth-2",
        source_path="notes/ops.md",
        source_version=1,
        quote="Ops confirms JWT TTL is 15m.",
        claim_key="auth.ttl",
        claim_value="15m",
    )

    annotated, groups = detect_multi_source_conflicts(
        [rec_a, rec_b, rec_agree, rec_agree_2], now=t0
    )
    assert len(groups) == 1
    assert groups[0].claim_key == "refund.window"
    assert groups[0].sources == ("docs/billing.md", "notes/support.md")
    assert set(groups[0].record_ids) == {"m-billing", "m-support"}

    by_id = {r.id: r for r in annotated}
    assert by_id["m-billing"].conflict_sources == ("docs/billing.md", "notes/support.md")
    assert by_id["m-support"].conflict_sources == ("docs/billing.md", "notes/support.md")
    # Agreeing multi-source claims are NOT marked as conflicts
    assert by_id["m-auth-1"].conflict_sources == ()
    assert by_id["m-auth-2"].conflict_sources == ()


def test_version_regression_fails_closed() -> None:
    rec = make_derived_record("m-1", source_path="docs/a.md", source_version=3, quote="hello")
    with pytest.raises(ValueError, match="version regression"):
        reconcile_source_update(
            [rec],
            source_path="docs/a.md",
            old_version=3,
            new_version=2,
            new_text="hello",
        )
