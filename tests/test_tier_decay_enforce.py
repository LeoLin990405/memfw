"""tier_decay changes decay forget scores only while the table is enabled."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from memfw.budget import BudgetLimits
from memfw.core.repository import Repository
from memfw.curation.engine import enforce_budget, plan_forget

NOW = datetime(2026, 10, 18, tzinfo=UTC)
PAST = NOW - timedelta(days=60)
PLAIN_SCORE = 0.125
PREF_SCORE = 0.5 * 2 ** (-60 / 180)
TIER_ON = {"enabled": True, "by_type": {"preference": {"half_life_days": 180}}}
TIER_OFF = {"enabled": False, "by_type": {"preference": {"half_life_days": 180}}}


def make_repo(root: Path) -> tuple[Repository, list[datetime]]:
    clock = [PAST]
    counter = iter(f"event-{index}" for index in range(1000))
    repo = Repository(root, clock=lambda: clock[0], id_factory=lambda: next(counter))
    repo.init()
    return repo, clock


def add_same_age(repo: Repository) -> None:
    repo.add("Preference", "preference body", memory_id="pref", memory_type="preference")
    repo.add("Plain", "plain body", memory_id="plain")


def decision_scores(plan) -> dict[str, float | None]:
    return {row.memory_id: row.score for row in plan.decisions}


def test_enabled_decay_keeps_preference_over_plain(tmp_path: Path) -> None:
    repo, _clock = make_repo(tmp_path / "decay-on")
    add_same_age(repo)
    repo.configure(
        {
            **repo.read_config(),
            "forget_policy": "decay",
            "max_count": 1,
            "tier_decay": TIER_ON,
        }
    )

    plan = plan_forget(repo, "decay", BudgetLimits(max_count=1), now=NOW)
    # Retained decisions store no score, so a zero count records both.
    ranked = plan_forget(repo, "decay", BudgetLimits(max_count=0), now=NOW)
    result = enforce_budget(repo, now=NOW, dry_run=True)

    assert plan.forgotten_ids == ("plain",)
    assert "pref" not in plan.forgotten_ids
    assert ranked.forgotten_ids == ("plain", "pref")
    assert decision_scores(plan)["plain"] == pytest.approx(PLAIN_SCORE)
    assert decision_scores(ranked)["plain"] == pytest.approx(PLAIN_SCORE)
    assert decision_scores(ranked)["pref"] == pytest.approx(PREF_SCORE)
    assert result.plan.forgotten_ids == ("plain",)
    assert "pref" not in result.plan.forgotten_ids
    assert {doc.id for doc in repo.list()} == {"pref", "plain"}


def test_disabled_decay_table_matches_absent_table(tmp_path: Path) -> None:
    disabled, _disabled_clock = make_repo(tmp_path / "decay-off")
    absent, _absent_clock = make_repo(tmp_path / "decay-absent")
    add_same_age(disabled)
    add_same_age(absent)
    disabled.configure(
        {
            **disabled.read_config(),
            "forget_policy": "decay",
            "max_count": 1,
            "tier_decay": TIER_OFF,
        }
    )
    absent.configure({**absent.read_config(), "forget_policy": "decay", "max_count": 1})

    disabled_plan = plan_forget(disabled, "decay", BudgetLimits(max_count=1), now=NOW)
    absent_plan = plan_forget(absent, "decay", BudgetLimits(max_count=1), now=NOW)
    disabled_scores = decision_scores(
        plan_forget(disabled, "decay", BudgetLimits(max_count=0), now=NOW)
    )
    absent_scores = decision_scores(
        plan_forget(absent, "decay", BudgetLimits(max_count=0), now=NOW)
    )
    disabled_run = enforce_budget(disabled, now=NOW, dry_run=True)
    absent_run = enforce_budget(absent, now=NOW, dry_run=True)

    assert disabled_plan.forgotten_ids == absent_plan.forgotten_ids
    assert disabled_scores == absent_scores
    assert set(disabled_scores) == {"pref", "plain"}
    assert all(score == pytest.approx(PLAIN_SCORE) for score in disabled_scores.values())
    assert disabled_run.plan.forgotten_ids == absent_run.plan.forgotten_ids


def test_fifo_ignores_enabled_tier_table(tmp_path: Path) -> None:
    def build(root: Path, *, tier: dict | None) -> Repository:
        repo, clock = make_repo(root)
        # Older created_at is the preference row, which enabled decay would keep.
        clock[0] = NOW - timedelta(days=61)
        repo.add("Preference", "preference body", memory_id="pref", memory_type="preference")
        clock[0] = NOW - timedelta(days=60)
        repo.add("Plain", "plain body", memory_id="plain")
        config = {**repo.read_config(), "forget_policy": "fifo", "max_count": 1}
        if tier is not None:
            config["tier_decay"] = tier
        repo.configure(config)
        return repo

    with_table = build(tmp_path / "fifo-on", tier=TIER_ON)
    without = build(tmp_path / "fifo-off", tier=None)
    with_plan = plan_forget(with_table, "fifo", BudgetLimits(max_count=1), now=NOW)
    without_plan = plan_forget(without, "fifo", BudgetLimits(max_count=1), now=NOW)
    with_run = enforce_budget(with_table, now=NOW, dry_run=True)
    without_run = enforce_budget(without, now=NOW, dry_run=True)

    assert with_plan.forgotten_ids == without_plan.forgotten_ids
    assert with_run.plan.forgotten_ids == without_run.plan.forgotten_ids == with_plan.forgotten_ids
    assert len(with_plan.forgotten_ids) == 1
    forgotten_at = with_table.get(with_plan.forgotten_ids[0]).created_at
    for memory_id in with_plan.retained_ids:
        assert forgotten_at < with_table.get(memory_id).created_at
