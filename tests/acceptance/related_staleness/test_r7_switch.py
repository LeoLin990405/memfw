"""Requirement: 回滚开关 privacy.related_from_vault (3 scenarios + closed-state samples)."""

from __future__ import annotations

import _tamper as tamper
import pytest
from _support import (
    ENTRIES,
    TITLE_SH,
    TITLE_SH_NEW,
    CliRun,
    Request,
    assert_cli_error,
    assert_mcp_error,
    assert_same_as_reference,
    assert_same_cli,
    db_state,
    mcp_session,
    observe,
    parse_related,
    related_cli,
    related_rows_any,
    strip_ansi,
    under_test,
)

SWITCH_OFF = "privacy:\n  related_from_vault: false\n"

#: Scenario 关闭与 v0.8.2 一致: the renamed-without-rebuild vault on three databases.
OFF_SCENES = ["stale", "stale_old_schema", "stale_disordered"]


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("scene_name", OFF_SCENES)
def test_r7_s1_switch_off_equals_v082(scenes, refs, scene_name: str, entry: str) -> None:
    """Requirement: 回滚开关 privacy.related_from_vault
    Scenario: 关闭与 v0.8.2 一致

    m-sh renamed without a rebuild, with the fresh, the old-schema and the
    out-of-order-evidence database (派生库例外 for the last two).  Output and
    the database bytes after the run are compared with v0.8.2.
    """

    scene = getattr(scenes, scene_name)()
    outcomes = assert_same_as_reference(
        scene, entry, [Request("m-pub")], refs.v082(), yaml=SWITCH_OFF
    )
    if scene_name == "stale":
        rows = {row["id"]: row for row in related_rows_any(outcomes[0])}
        assert rows["m-sh"]["title"] == TITLE_SH, f"[{entry}] closed state keeps the derived title"


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("scene_name", ["standard", "not_sqlite", "locked"])
def test_r7_closed_state_samples_equal_v082(scenes, refs, scene_name: str, entry: str) -> None:
    """Requirement: 回滚开关 privacy.related_from_vault
    Closed-state samples (card 测试要求): fresh, damaged and locked databases
    with the switch off behave exactly as on v0.8.2, database bytes included.
    """

    reference = refs.v082()
    if scene_name != "locked":
        scene = getattr(scenes, scene_name)()
        assert_same_as_reference(scene, entry, [Request("m-pub")], reference, yaml=SWITCH_OFF)
        return
    scene = scenes.standard()
    results = []
    for install in (reference, None):
        scene.reset(SWITCH_OFF)
        with tamper.exclusive_lock(scene.db):
            outcomes, state = _observe_locked(scene, entry, install)
        results.append((outcomes, state))
    (ref_out, ref_state), (cur_out, cur_state) = results
    if entry == "cli":
        assert_same_cli(ref_out, reference, cur_out)
    else:
        assert cur_out.normalized == ref_out.normalized, (ref_out.raw, cur_out.raw)
    assert cur_state == ref_state


def _observe_locked(scene, entry: str, install) -> tuple[object, dict]:
    """One query while the lock is held, without restoring the scene first."""

    install = install or under_test()
    if entry == "cli":
        outcome: object = related_cli("m-pub", vault=scene.vault, install=install)
    else:
        with mcp_session(scene.vault, fleet=(entry == "fleet"), install=install) as session:
            outcome = session.related("m-pub")
    return outcome, {"side_files": db_state(scene.db)["side_files"]}


NON_BOOL = {
    "quoted-false": 'privacy:\n  related_from_vault: "false"\n',
    "zero": "privacy:\n  related_from_vault: 0\n",
}


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("spelling", sorted(NON_BOOL))
def test_r7_s2_non_boolean_switch_is_config_error(scenes, spelling: str, entry: str) -> None:
    """Requirement: 回滚开关 privacy.related_from_vault
    Scenario: 开关值不是布尔

    The scenario names the CLI and the native MCP; the Fleet MCP is on the
    judged path too and is checked as well.
    """

    scene = scenes.standard()
    outcomes, _ = observe(scene, entry, [Request("m-pub")], yaml=NON_BOOL[spelling])
    if entry == "cli":
        assert_cli_error(outcomes[0], "error: config_error", paths=[scene.vault])
    else:
        assert_mcp_error(outcomes[0], "config_error", paths=[scene.vault])


def test_r7_s3_undecided_path_does_not_read_switch(scenes, refs) -> None:
    """Requirement: 回滚开关 privacy.related_from_vault
    Scenario: 未判定路径不读开关
    """

    reference = refs.v081()
    scene = scenes.standard()
    yaml = 'privacy:\n  related_from_vault: "bogus"\n'
    outcomes = assert_same_as_reference(
        scene, "cli", [Request("m-pub")], reference, yaml=yaml, clearance=None
    )
    assert isinstance(outcomes[0], CliRun)
    assert outcomes[0].returncode == 0, outcomes[0].describe()
    assert "config_error" not in strip_ansi(outcomes[0].stderr)


ON_SPELLINGS = {
    "true": "privacy:\n  related_from_vault: true\n",
    "key-absent": "privacy:\n  related_clearance: true\n",
    "empty-mapping": "privacy: {}\n",
    "not-a-mapping": "privacy: 5\n",
    "privacy-absent": None,
}


@pytest.mark.parametrize("spelling", sorted(ON_SPELLINGS))
def test_r7_extra_switch_on_spellings(scenes, spelling: str) -> None:
    """Requirement: 回滚开关 privacy.related_from_vault
    Clause: true、缺键、privacy: {}、privacy 不是映射按开 (CLI judged path).
    """

    scene = scenes.stale()
    vault = scene.reset(ON_SPELLINGS[spelling])
    run = related_cli("m-pub", vault=vault)
    rows = {row["id"]: row for row in parse_related(run)["related"]}
    assert rows["m-sh"]["title"] == TITLE_SH_NEW, f"[{spelling}] switch must read as on: {rows}"
