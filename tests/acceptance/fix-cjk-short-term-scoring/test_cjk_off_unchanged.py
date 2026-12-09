# ruff: noqa: E501
"""Acceptance tests -- Requirement: 关闭态逐字节不变 (the Fleet compatibility arm).

Spec (`specs/notes-fts-cjk-ranking/spec.md`, r5 revision, quoted):

    设置为 off 或未配置时，memfw SHALL NOT 执行联合打分，且响应 SHALL 与对应基线
    逐字节相同。基线按入口分开：原生入口（原生模式的 memory_search、memory_explore、
    recall）对 v0.8.0；Fleet 兼容面（Fleet 兼容模式的 memory_search、memory_explore、
    recall）对 v0.8.1，因为 0.8.1 的 Fleet 兼容面本身已与 v0.8.0 不同（`path`、
    `withheld_total`、`candidate_count`/`hit_count` 等）。

Scenarios: off 态 Fleet 兼容面对 v0.8.1 金样.

This module is the Fleet half; the native half (against v0.8.0) is
`test_off_v080.py`.  Design「minimax r3 验收 REJECT 的裁定」Q5 fixed the split:
the r3 round found that "off equals v0.8.0" cannot hold on the Fleet
compatibility surfaces because 0.8.1 itself already differs there, so the
Fleet surface is compared against the 0.8.1 baseline and the native entry
against v0.8.0.

The golden is recorded by `record_golden.py` on the 0.8.1 baseline
(`16160df2`) and on the v0.8.0 tag, per `sqlite<version>+py<major.minor>`
environment, and stored in `_cjk_golden.py`.  The only normalisation is
`recall.elapsed_ms`, which differs between two runs of the *same* commit;
every other byte is compared as-is.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import _cjk_env as cjk_env
import _cjk_golden
import _cjk_matrix as cjk_matrix
import _cjk_surface as surface
import _cjk_vault as cjk_vault

QUERY = "备份迁移 scheduler"


def _arms() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """`(baseline, v0.8.0)` golden matrices recorded for this environment."""
    environment = cjk_matrix.env_key()
    arms = _cjk_golden.ARMS.get(environment)
    assert arms is not None, (
        f"本环境 {environment} 没有录制金样（已录制: {sorted(_cjk_golden.ARMS)}）；"
        f"用 record_golden.py 在基线上补录"
    )
    missing = {"baseline", "v0.8.0"} - set(arms)
    assert not missing, f"本环境 {environment} 缺少 {sorted(missing)} 臂的金样（已有: {sorted(arms)}）"
    return arms["baseline"], arms["v0.8.0"]


def fleet_requests(recorded: dict[str, dict[str, Any]]) -> list[str]:
    """The Fleet compatibility requests of a recorded matrix."""
    return sorted(rid for rid in recorded if ":fleet." in rid)


def _assert_fleet_matches_v081(actual: dict[str, dict[str, Any]], what: str) -> None:
    """Every Fleet request equals the 0.8.1 baseline golden, byte for byte."""
    baseline, _ = _arms()
    fleet = fleet_requests(baseline)
    assert fleet, "0.8.1 基线金样里没有 Fleet 兼容面的请求"
    problems = [
        f"{rid}: 与 0.8.1 基线金样不同（记录 ids={baseline[rid]['ids']} 实际 ids={actual[rid]['ids']}）"
        for rid in fleet
        if actual[rid]["sha256"] != baseline[rid]["sha256"]
    ]
    assert not problems, f"{what}: Fleet 兼容面与 v0.8.1 基线不一致:\n" + "\n".join(problems[:20])


def test_fleet_surface_matches_v081_when_unset(golden_vault: Path) -> None:
    """Requirement: 关闭态逐字节不变
    Scenario: off 态 Fleet 兼容面对 v0.8.1 金样

    GIVEN 在 v0.8.1 上用同一合成 vault、Fleet 兼容模式录制的金样
    AND 未配置该设置
    WHEN 在交付提交上以 Fleet 兼容模式发出相同请求
    THEN 每个响应与 v0.8.1 金样逐字节相同
    AND 本场景 SHALL NOT 拿 Fleet 兼容面的响应去比 v0.8.0
    """
    baseline, _ = _arms()
    actual = cjk_matrix.run_matrix(golden_vault)
    _assert_fleet_matches_v081(actual, what="未配置")
    assert len(actual) == len(baseline), f"请求数不同: {len(actual)} / {len(baseline)}"


def test_fleet_surface_matches_v081_with_explicit_off(golden_vault: Path, monkeypatch) -> None:
    """Requirement: 关闭态逐字节不变
    Scenario: off 态 Fleet 兼容面对 v0.8.1 金样 (环境变量 off)
    """
    monkeypatch.setenv(cjk_env.SETTING_ENV, "off")
    actual = cjk_matrix.run_matrix(golden_vault)
    _assert_fleet_matches_v081(actual, what="MEMFW_SEARCH_CJK_SHORT_SCORING=off")


def test_fleet_surface_matches_v081_with_vault_yaml_off(golden_vault: Path) -> None:
    """Requirement: 关闭态逐字节不变
    Scenario: off 态 Fleet 兼容面对 v0.8.1 金样 (vault.yaml "off")
    """
    cjk_vault.set_setting(golden_vault, '"off"')
    try:
        actual = cjk_matrix.run_matrix(golden_vault)
    finally:
        cjk_vault.clear_search_block(golden_vault)
    _assert_fleet_matches_v081(actual, what='vault.yaml cjk_short_scoring: "off"')


def test_fleet_surface_matches_v081_with_a_section_cap(golden_vault: Path, monkeypatch) -> None:
    """Requirement: 关闭态逐字节不变
    Scenario: off 态 Fleet 兼容面对 v0.8.1 金样 (off + 上限 1)

    A configured section cap must not reach the joint scoring while the setting
    is off: no `cjk_short_scoring_skipped:size` may appear, and the answers stay
    what the baseline answered.
    """
    monkeypatch.setenv(cjk_env.SETTING_ENV, "off")
    monkeypatch.setenv(cjk_env.MAX_SECTIONS_ENV, "1")
    cjk_vault.set_setting_and_cap(golden_vault, '"off"', "1")
    try:
        actual = cjk_matrix.run_matrix(golden_vault)
    finally:
        cjk_vault.clear_search_block(golden_vault)
    codes = {
        rid: [code for code in row["errors"] if code.startswith("cjk_short_scoring")]
        for rid, row in actual.items()
    }
    offending = {rid: value for rid, value in codes.items() if value}
    assert not offending, f"off 状态下出现了联合打分的码: {offending}"
    _assert_fleet_matches_v081(actual, what="off + 上限 1")


def test_the_two_arms_were_recorded_on_the_same_request_set() -> None:
    """Requirement: 关闭态逐字节不变 (the premise of the split, golden-only)

    The two recorded arms must describe the same requests, otherwise "native
    against v0.8.0, Fleet against v0.8.1" compares different things.
    """
    baseline, v080 = _arms()
    assert set(baseline) == set(v080), (
        "两臂金样的请求集合不同: "
        f"{sorted(set(baseline) ^ set(v080))[:10]}"
    )
    assert fleet_requests(baseline), "金样里没有 Fleet 兼容面的请求"
    assert [rid for rid in baseline if ":native." in rid], "金样里没有原生入口的请求"


def test_off_state_does_not_run_joint_scoring(golden_vault: Path) -> None:
    """Requirement: 关闭态逐字节不变
    Scenario: off 态金样 ("SHALL NOT 执行联合打分")

    With the joint candidate query armed to raise, an off search must never
    reach it: nothing fires, no `cjk_short_scoring_failed` appears, and the
    answer is a normal result list.
    """
    with surface.sqlite_fault(surface.joint_candidate_predicate) as fired:
        call = cjk_matrix.search_text(golden_vault, QUERY, setting="off")
    assert fired == [], f"off 状态下执行了联合打分语句: {fired[:3]}"
    assert cjk_env.CODE_FAILED not in call.errors, f"off 状态报了联合打分失败: {call.errors}"
    assert call.ids, "off 状态下探针查询没有命中"


def test_off_state_is_stable_across_two_runs(golden_vault: Path) -> None:
    """Requirement: 关闭态逐字节不变 (supplementary: determinism of the off path)

    Two runs of the whole matrix in one process must be byte-identical, so the
    golden comparison above cannot be satisfied by a lucky single run.
    """
    first = cjk_matrix.run_matrix(golden_vault)
    second = cjk_matrix.run_matrix(golden_vault)
    problems = cjk_matrix.compare(first, second)
    assert not problems, "同一提交上两次矩阵运行不一致:\n" + "\n".join(problems[:20])
