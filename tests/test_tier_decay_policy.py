from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from memfw.budget import BudgetLimits
from memfw.policies import DecayPolicy, DecisionAction, PolicyCandidate, PolicyName, make_policy

NOW = datetime(2026, 6, 1, tzinfo=UTC)
SLOW_SCORE = 0.5 * 2 ** (-60 / 180)


def six_significant_digits(value: float) -> str:
    """Six significant digits, keeping trailing zeros that general format drops."""

    return f"{value:.5e}"


def aged(
    identifier: str,
    *,
    memory_type: str | None = None,
    layer: str = "current",
    created_days_ago: int = 90,
) -> PolicyCandidate:
    return PolicyCandidate(
        id=identifier,
        body="x",
        created_at=NOW - timedelta(days=created_days_ago),
        last_accessed_at=NOW - timedelta(days=60),
        strength=0.5,
        access_count=0,
        reference_count=0,
        keyness=0.0,
        layer=layer,
        memory_type=memory_type,
    )


def test_from_document_copies_memory_type_and_epistemic() -> None:
    bare = PolicyCandidate(id="bare", body="x", created_at=NOW)
    assert bare.memory_type is None
    assert bare.epistemic is None

    class Document:
        id = "doc"
        body = "note"
        created_at = NOW
        type = "preference"
        epistemic = "judgment"

    copied = PolicyCandidate.from_document(Document())
    assert copied.memory_type == "preference"
    assert copied.epistemic == "judgment"

    mapped = PolicyCandidate.from_document(
        {
            "id": "mapped",
            "body": "note",
            "created_at": NOW,
            "type": "experience",
            "epistemic": "fact",
        }
    )
    assert mapped.memory_type == "experience"
    assert mapped.epistemic == "fact"


def test_decay_lookup_none_matches_default_score() -> None:
    item = aged("same")
    assert DecayPolicy(decay_lookup=None).score(item, NOW) == DecayPolicy().score(item, NOW)


def test_make_policy_decay_without_lookup_matches_default() -> None:
    item = aged("same")
    made = make_policy(PolicyName.DECAY)
    assert isinstance(made, DecayPolicy)
    assert made.score(item, NOW) == DecayPolicy().score(item, NOW)


def test_make_policy_decay_lookup_changes_decay_only() -> None:
    def lookup(candidate: PolicyCandidate) -> tuple[float | None, float | None]:
        del candidate
        return (180.0, None)

    item = aged("same")
    wired = make_policy(PolicyName.DECAY, decay_lookup=lookup)
    assert isinstance(wired, DecayPolicy)
    assert wired.score(item, NOW) == pytest.approx(SLOW_SCORE)
    assert wired.score(item, NOW) != pytest.approx(DecayPolicy().score(item, NOW))


def test_fifo_ignores_decay_lookup_and_keeps_creation_order() -> None:
    calls: list[str] = []

    def lookup(candidate: PolicyCandidate) -> tuple[float | None, float | None]:
        calls.append(candidate.id)
        return (1e-6, 0.0)

    older = PolicyCandidate(
        id="older",
        body="x",
        created_at=NOW - timedelta(days=10),
        memory_type="preference",
    )
    newer = PolicyCandidate(id="newer", body="x", created_at=NOW - timedelta(days=1))
    plan = make_policy(PolicyName.FIFO, decay_lookup=lookup).plan(
        [newer, older], BudgetLimits(max_count=0), now=NOW
    )

    assert calls == []
    assert plan.forgotten_ids == ("older", "newer")


def test_default_and_lookup_half_life_scores() -> None:
    item = aged("aged")
    default_score = DecayPolicy().score(item, NOW)
    looked_up = DecayPolicy(decay_lookup=lambda _candidate: (180.0, None)).score(item, NOW)

    assert default_score == pytest.approx(0.125)
    assert six_significant_digits(default_score) == "1.25000e-01"
    assert looked_up == pytest.approx(SLOW_SCORE)
    assert six_significant_digits(looked_up) == six_significant_digits(SLOW_SCORE) == "3.96850e-01"


def test_preference_half_life_outranks_default_under_count_budget() -> None:
    def lookup(candidate: PolicyCandidate) -> tuple[float | None, float | None]:
        if candidate.memory_type == "preference":
            return (180.0, None)
        return (30.0, None)

    neutral = aged("N")
    preference = aged("P", memory_type="preference")
    policy = DecayPolicy(decay_lookup=lookup)
    plan = policy.plan([preference, neutral], BudgetLimits(max_count=1), now=NOW)
    forgotten = next(row for row in plan.decisions if row.memory_id == "N")

    assert plan.forgotten_ids == ("N",)
    assert "P" not in plan.forgotten_ids
    assert forgotten.action == DecisionAction.FORGET
    assert forgotten.score == pytest.approx(0.125)
    assert forgotten.score is not None
    assert six_significant_digits(forgotten.score) == "1.25000e-01"
    assert policy.score(preference, NOW) == pytest.approx(SLOW_SCORE)
    assert six_significant_digits(policy.score(preference, NOW)) == six_significant_digits(
        SLOW_SCORE
    )


def test_anchor_is_not_forgotten_when_lookup_half_life_is_tiny() -> None:
    def lookup(_candidate: PolicyCandidate) -> tuple[float | None, float | None]:
        return (1e-3, None)

    anchor = aged("anchor", layer="anchor")
    ordinary = aged("ordinary")
    policy = DecayPolicy(decay_lookup=lookup)
    plan = policy.plan([anchor, ordinary], BudgetLimits(max_count=1), now=NOW)
    alone = policy.plan([anchor], BudgetLimits(max_count=0), now=NOW)

    assert plan.forgotten_ids == ("ordinary",)
    assert "anchor" not in plan.forgotten_ids
    assert next(row for row in plan.decisions if row.memory_id == "anchor").reason == (
        "protected_anchor"
    )
    assert alone.forgotten_ids == ()
    assert not alone.satisfied


def test_zero_threshold_is_forgotten_after_default_threshold() -> None:
    def lookup(candidate: PolicyCandidate) -> tuple[float | None, float | None]:
        if candidate.id == "P":
            return (30.0, 0.0)
        return (30.0, None)

    neutral = aged("N")
    preference = aged("P", memory_type="preference")
    policy = DecayPolicy(decay_lookup=lookup)
    plan = policy.plan([preference, neutral], BudgetLimits(max_count=1), now=NOW)
    pressed = policy.plan([preference, neutral], BudgetLimits(max_count=0), now=NOW)

    assert policy.score(neutral, NOW) == pytest.approx(0.125)
    assert policy.score(preference, NOW) == pytest.approx(0.125)
    assert not policy.score(preference, NOW) <= 0.0
    assert plan.forgotten_ids == ("N",)
    assert "P" not in plan.forgotten_ids
    assert pressed.forgotten_ids == ("N", "P")
