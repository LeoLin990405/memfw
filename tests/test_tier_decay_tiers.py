from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from memfw.core.models import EventKind, Layer
from memfw.core.repository import Repository
from memfw.tiers import BudgetAwareTierPolicy
from memfw.tiers.table import TierTable, parse_tier_table

NOW = datetime(2026, 6, 1, tzinfo=UTC)


def sample_raw() -> dict:
    return {
        "enabled": True,
        "by_type": {
            "preference": {"idle_days": 150},
            "open-question": {"idle_days": 14},
            "lesson": {"idle_days": 90},
        },
        "by_epistemic": {"judgment": {"idle_days": 10}},
    }


def sample_table() -> TierTable:
    return parse_tier_table(sample_raw())


def make_repo(root: Path, moment: list[datetime]) -> Repository:
    counter = iter(f"event-{index}" for index in range(1000))
    repo = Repository(root, clock=lambda: moment[0], id_factory=lambda: next(counter))
    repo.init()
    return repo


def add_idle(repo: Repository, moment: list[datetime], days: int, /, **kwargs) -> None:
    moment[0] = NOW - timedelta(days=days)
    repo.add(**kwargs)


def test_use_table_false_matches_policy_without_a_table(tmp_path: Path) -> None:
    moment = [NOW]
    repo = make_repo(tmp_path / "use-table-off", moment)
    add_idle(
        repo,
        moment,
        100,
        title="Preference",
        body="kept by the table only when the table is on",
        memory_id="pref",
        memory_type="preference",
    )
    with_table = BudgetAwareTierPolicy(
        idle_days=30,
        strength_threshold=0.25,
        table=sample_table(),
        use_table=False,
    )
    without_table = BudgetAwareTierPolicy(idle_days=30, strength_threshold=0.25)

    cooled = with_table.plan(repo, now=NOW).cooled_ids

    assert cooled == ("pref",)
    assert cooled == without_table.plan(repo, now=NOW).cooled_ids


def test_type_row_keeps_preference_and_cools_untyped_idle(tmp_path: Path) -> None:
    moment = [NOW]
    repo = make_repo(tmp_path / "type-hit", moment)
    add_idle(
        repo,
        moment,
        100,
        title="Preference",
        body="type row",
        memory_id="pref",
        memory_type="preference",
    )
    add_idle(
        repo,
        moment,
        100,
        title="Untyped",
        body="global row",
        memory_id="plain",
    )
    policy = BudgetAwareTierPolicy(
        idle_days=30,
        strength_threshold=0.25,
        table=sample_table(),
        use_table=True,
    )

    assert policy.plan(repo, now=NOW).cooled_ids == ("plain",)


def test_type_row_beats_epistemic_fact_idle(tmp_path: Path) -> None:
    moment = [NOW]
    repo = make_repo(tmp_path / "type-beats-epistemic", moment)
    raw = sample_raw()
    raw["by_epistemic"]["fact"] = {"idle_days": 10}
    add_idle(
        repo,
        moment,
        40,
        title="Preference fact",
        body="type wins",
        memory_id="pref-fact",
        memory_type="preference",
        epistemic="fact",
    )
    add_idle(
        repo,
        moment,
        40,
        title="Fact only",
        body="epistemic would cool this",
        memory_id="fact-only",
        epistemic="fact",
    )
    policy = BudgetAwareTierPolicy(
        idle_days=30,
        strength_threshold=0.25,
        table=parse_tier_table(raw),
        use_table=True,
    )

    assert policy.plan(repo, now=NOW).cooled_ids == ("fact-only",)


def test_epistemic_row_applies_when_type_misses(tmp_path: Path) -> None:
    moment = [NOW]
    repo = make_repo(tmp_path / "epistemic-fallback", moment)
    add_idle(
        repo,
        moment,
        20,
        title="Custom judgment",
        body="no type row",
        memory_id="custom-x",
        memory_type="custom-x",
        epistemic="judgment",
    )
    policy = BudgetAwareTierPolicy(
        idle_days=30,
        strength_threshold=0.25,
        table=sample_table(),
        use_table=True,
    )

    assert policy.plan(repo, now=NOW).cooled_ids == ("custom-x",)


def test_missing_rows_use_policy_idle_days(tmp_path: Path) -> None:
    moment = [NOW]
    repo = make_repo(tmp_path / "global", moment)
    add_idle(
        repo,
        moment,
        29,
        title="Fact",
        body="fact is not in by_epistemic",
        memory_id="fact",
        epistemic="fact",
    )
    add_idle(
        repo,
        moment,
        31,
        title="Unknown type",
        body="type miss falls through to global",
        memory_id="unknown-y",
        memory_type="unknown-y",
    )
    policy = BudgetAwareTierPolicy(
        idle_days=30,
        strength_threshold=0.25,
        table=sample_table(),
        use_table=True,
    )

    assert policy.plan(repo, now=NOW).cooled_ids == ("unknown-y",)


def test_open_question_idle_follows_use_table(tmp_path: Path) -> None:
    moment = [NOW]
    repo = make_repo(tmp_path / "open-question", moment)
    add_idle(
        repo,
        moment,
        20,
        title="Open",
        body="faster tier",
        memory_id="oq",
        memory_type="open-question",
        open_question={"question": "synthetic?"},
    )
    policy = BudgetAwareTierPolicy(
        idle_days=30,
        strength_threshold=0.25,
        table=sample_table(),
        use_table=True,
    )

    cooled = policy.plan(repo, now=NOW)
    assert cooled.cooled_ids == ("oq",)
    assert cooled.decisions[0].reason == "idle_threshold"

    policy.use_table = False
    assert policy.plan(repo, now=NOW).cooled_ids == ()


def test_anchors_stay_hot_when_their_type_row_would_cool(tmp_path: Path) -> None:
    moment = [NOW]
    repo = make_repo(tmp_path / "anchors", moment)
    table = parse_tier_table(
        {
            "enabled": True,
            "by_type": {
                "anchor-test": {"idle_days": 0, "strength_threshold": 1},
            },
        }
    )
    add_idle(
        repo,
        moment,
        400,
        title="Layer anchor",
        body="layer pin",
        memory_id="layer-anchor",
        memory_type="anchor-test",
        layer=Layer.ANCHOR,
    )
    add_idle(
        repo,
        moment,
        400,
        title="Legacy anchor",
        body="field pin",
        memory_id="legacy-anchor",
        memory_type="anchor-test",
        anchor="legacy-pin",
    )
    add_idle(
        repo,
        moment,
        400,
        title="Ordinary",
        body="not pinned",
        memory_id="plain",
    )
    policy = BudgetAwareTierPolicy(
        idle_days=30,
        strength_threshold=0.25,
        table=table,
        use_table=True,
    )

    assert policy.plan(repo, now=NOW).cooled_ids == ("plain",)


def test_policy_idle_days_does_not_override_a_table_item(tmp_path: Path) -> None:
    moment = [NOW]
    repo = make_repo(tmp_path / "idle-days-flag", moment)
    add_idle(
        repo,
        moment,
        100,
        title="Preference",
        body="table idle is 150",
        memory_id="pref",
        memory_type="preference",
    )
    add_idle(
        repo,
        moment,
        50,
        title="Young",
        body="under the policy idle",
        memory_id="young",
    )
    add_idle(
        repo,
        moment,
        60,
        title="Boundary",
        body="at the policy idle",
        memory_id="boundary",
    )
    policy = BudgetAwareTierPolicy(
        idle_days=60,
        strength_threshold=0.25,
        table=sample_table(),
        use_table=True,
    )

    assert policy.plan(repo, now=NOW).cooled_ids == ("boundary",)


def test_item_strength_threshold_cools_a_recent_default_strength(tmp_path: Path) -> None:
    moment = [NOW]
    repo = make_repo(tmp_path / "strength", moment)
    add_idle(
        repo,
        moment,
        100,
        title="Weak type",
        body="default strength",
        memory_id="weak",
        memory_type="weak",
    )
    moment[0] = NOW
    repo.capture_event(
        EventKind.MEMORY_ACCESS,
        actor="human",
        details={"memory_id": "weak"},
    )
    table = parse_tier_table(
        {
            "enabled": True,
            "by_type": {"weak": {"strength_threshold": 0.9}},
        }
    )
    policy = BudgetAwareTierPolicy(
        idle_days=30,
        strength_threshold=0.25,
        table=table,
        use_table=True,
    )

    plan = policy.plan(repo, now=NOW)
    assert plan.cooled_ids == ("weak",)
    assert plan.decisions[0].reason == "low_strength"
    assert plan.decisions[0].strength == 0.5

    ignored = BudgetAwareTierPolicy(
        idle_days=30,
        strength_threshold=0.25,
        table=table,
        use_table=False,
    )
    assert ignored.plan(repo, now=NOW).cooled_ids == ()
