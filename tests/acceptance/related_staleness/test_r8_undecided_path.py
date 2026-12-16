"""Requirement: 未判定路径与 0.8.1 逐字节一致 (2 scenarios + closed-state samples)."""

from __future__ import annotations

import _tamper as tamper
import pytest
from _support import (
    REMOTE,
    TITLE_SH,
    Request,
    assert_same_as_reference,
    assert_same_cli,
    db_state,
    parse_related,
    related_cli,
    strip_ansi,
)

RELATED_CLEARANCE_OFF = "privacy:\n  related_clearance: false\n"


def test_r8_s1_plain_output_unchanged(scenes, refs) -> None:
    """Requirement: 未判定路径与 0.8.1 逐字节一致
    Scenario: 没设 clearance 的正常输出不变

    m-sh renamed without a rebuild; MEMFW_MCP_CLEARANCE unset; the switch
    absent, true and false.
    """

    reference = refs.v081()
    scene = scenes.stale()
    outputs = []
    for yaml in (
        None,
        "privacy:\n  related_from_vault: true\n",
        "privacy:\n  related_from_vault: false\n",
    ):
        outcome = assert_same_as_reference(
            scene, "cli", [Request("m-pub")], reference, yaml=yaml, clearance=None
        )[0]
        outputs.append((outcome.returncode, outcome.stdout_bytes, outcome.stderr_bytes))
        rows = {row["id"]: row for row in parse_related(outcome)["related"]}
        assert rows["m-sh"]["title"] == TITLE_SH, f"derived title expected: {rows['m-sh']}"
        assert "m-priv" in rows, f"the undecided path lists every neighbour: {sorted(rows)}"
    assert outputs[0] == outputs[1] == outputs[2], "the switch changed the undecided path"


def test_r8_s2_damaged_database_fails_as_on_v081(scenes, refs) -> None:
    """Requirement: 未判定路径与 0.8.1 逐字节一致
    Scenario: 没设 clearance 时派生库损坏仍按 0.8.1 失败

    Tracebacks are compared after the M-9 normalisation (install prefix and
    frame line numbers, see README).
    """

    reference = refs.v081()
    scene = scenes.not_sqlite()
    for yaml, clearance in ((None, None), (RELATED_CLEARANCE_OFF, REMOTE)):
        outcome = assert_same_as_reference(
            scene, "cli", [Request("m-pub")], reference, yaml=yaml, clearance=clearance
        )[0]
        assert outcome.returncode == 1, outcome.describe()
        assert "Traceback" in strip_ansi(outcome.stderr), outcome.describe()
        visible = strip_ansi(outcome.stdout + outcome.stderr)
        assert "related_unavailable" not in visible, outcome.describe()


UNDECIDED = {
    "unset": (None, None),
    "empty": ("", None),
    "blank": ("   ", None),
    "related-clearance-false": (REMOTE, RELATED_CLEARANCE_OFF),
}
DATABASES = ["standard", "stale", "old_schema", "disordered", "not_sqlite", "locked"]


@pytest.mark.parametrize("database", DATABASES)
@pytest.mark.parametrize("variant", sorted(UNDECIDED))
def test_r8_closed_state_samples_equal_v081(scenes, refs, variant: str, database: str) -> None:
    """Requirement: 未判定路径与 0.8.1 逐字节一致
    Closed-state samples (card 测试要求): every spelling of the undecided path
    on every database of the closed-state list equals v0.8.1, the database
    bytes after the run included (the old ALTER TABLE stays, proposal Q2).
    """

    reference = refs.v081()
    clearance, yaml = UNDECIDED[variant]
    if database != "locked":
        assert_same_as_reference(
            getattr(scenes, database)(),
            "cli",
            [Request("m-pub")],
            reference,
            yaml=yaml,
            clearance=clearance,
        )
        return
    scene = scenes.standard()
    runs = []
    for install in (reference, None):
        vault = scene.reset(yaml)
        with tamper.exclusive_lock(scene.db):
            run = related_cli("m-pub", vault=vault, install=install, clearance=clearance)
        runs.append((run, db_state(scene.db)))
    (ref_run, ref_state), (cur_run, cur_state) = runs
    assert_same_cli(ref_run, reference, cur_run)
    assert cur_state == ref_state, (cur_state, ref_state)
