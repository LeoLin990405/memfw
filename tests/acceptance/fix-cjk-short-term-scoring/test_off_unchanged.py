# ruff: noqa: E501
"""Acceptance tests -- Requirement: 关闭态逐字节不变.

Spec (`specs/notes-fts-cjk-ranking/spec.md`, quoted):

    设置为 off 或未配置时，memfw SHALL 让 memory_search、memory_explore、recall
    （原生与 Fleet 兼容两种模式）的响应与 0.8.1 基线逐字节相同，SHALL NOT 执行
    联合打分。

Scenario: off 态金样.

The golden is recorded by `record_golden.py` on the 0.8.1 baseline
(`16160df2`) and on the v0.8.0 tag, per `sqlite<version>+py<major.minor>`
environment, and stored in `_cjk_golden.py`.  The only normalisation is
`recall.elapsed_ms`, which differs between two runs of the *same* commit; every
other byte is compared as-is.

The task also asks for "off 时对 v0.8.0 逐字节".  The two recorded arms show that
0.8.1 itself already differs from v0.8.0 on the Fleet compatibility surfaces
(`path` / `withheld_total` fields in Fleet memory_search and memory_explore, and
a different candidate count in Fleet recall), while every native `memory_search`
request is byte-identical between the two.  A delivered commit therefore cannot
be byte-identical to v0.8.0 on the Fleet surfaces without also being different
from the 0.8.1 baseline the spec names.  This suite asserts the achievable
claim -- off equals v0.8.0 on every request on which 0.8.1 already equalled
v0.8.0, and equals the 0.8.1 baseline on the rest -- and pins the pre-existing
delta with a golden-only test.  See README "未决问题" and the report.
"""

from __future__ import annotations

from pathlib import Path

import _cjk_env as cjk_env
import _cjk_golden
import _cjk_matrix as cjk_matrix
import _cjk_surface as surface

QUERY = "备份迁移 scheduler"


def _arms() -> tuple[dict[str, dict[str, object]], dict[str, dict[str, object]]]:
    """`(baseline, v0.8.0)` golden matrices recorded for this environment."""
    environment = cjk_matrix.env_key()
    arms = _cjk_golden.ARMS.get(environment)
    assert arms is not None, (
        f"本环境 {environment} 没有录制金样（已录制: {sorted(_cjk_golden.ARMS)}）；"
        f"用 record_golden.py 在基线上补录"
    )
    missing = {"baseline", "v0.8.0"} - set(arms)
    assert not missing, (
        f"本环境 {environment} 缺少 {sorted(missing)} 臂的金样（已有: {sorted(arms)}）"
    )
    return arms["baseline"], arms["v0.8.0"]


def _recorded(arm: str) -> dict[str, dict[str, object]]:
    return _arms()[0 if arm == "baseline" else 1]


def test_unset_matches_the_baseline_golden(golden_vault: Path) -> None:
    """Requirement: 关闭态逐字节不变
    Scenario: off 态金样

    GIVEN 在 0.8.1 基线上用合成 trigram vault 录制的金样
    AND 未配置该设置
    WHEN 在交付提交上以相同请求调用
    THEN 每个响应与金样逐字节相同
    """
    recorded = _recorded("baseline")
    actual = cjk_matrix.run_matrix(golden_vault)
    problems = cjk_matrix.compare(recorded, actual)
    assert not problems, "未配置时与基线金样不一致:\n" + "\n".join(problems[:20])
    assert len(actual) == len(recorded), f"请求数不同: {len(actual)} / {len(recorded)}"


def test_explicit_off_matches_the_baseline_golden(golden_vault: Path, monkeypatch) -> None:
    """Requirement: 关闭态逐字节不变
    Scenario: off 态金样

    The same golden with `cjk_short_scoring: "off"` set explicitly.
    """
    monkeypatch.setenv(cjk_env.SETTING_ENV, "off")
    recorded = _recorded("baseline")
    actual = cjk_matrix.run_matrix(golden_vault)
    problems = cjk_matrix.compare(recorded, actual)
    assert not problems, "显式 off 时与基线金样不一致:\n" + "\n".join(problems[:20])


def test_v080_delta_is_confined_to_the_fleet_surfaces() -> None:
    """Requirement: 关闭态逐字节不变
    Scenario: off 态金样 (the v0.8.0 arm, golden-only)

    The recorded v0.8.0 and 0.8.1 matrices may only differ on the Fleet
    compatibility surfaces.  This pins the finding that makes "off equals
    v0.8.0" unreachable there, without running the ref under test.
    """
    baseline, v080 = _arms()
    assert set(baseline) == set(v080), "两臂金样的请求集合不同"
    differ = sorted(rid for rid in baseline if baseline[rid]["sha256"] != v080[rid]["sha256"])
    assert differ, "两臂金样完全一致：v0.8.0 臂没有提供独立信息"
    native = [rid for rid in differ if ":native." in rid]
    assert not native, (
        "0.8.1 基线与 v0.8.0 在 native memory_search 上已经不同: "
        + ", ".join(native[:10])
    )
    assert all(":fleet." in rid for rid in differ), (
        "0.8.0 与 0.8.1 的差异出现在未预期的面上: " + ", ".join(differ[:10])
    )


def test_off_matches_v080_wherever_081_already_matched(golden_vault: Path) -> None:
    """Requirement: 关闭态逐字节不变
    Scenario: off 态金样 (the v0.8.0 arm)

    GIVEN v0.8.0 与 0.8.1 基线的金样
    WHEN 在交付提交上以未配置状态跑同一矩阵
    THEN 每个在 0.8.1 基线上已与 v0.8.0 逐字节相同的请求，在交付提交上仍与
         v0.8.0 逐字节相同（native memory_search 全部属于此类）
    AND 其余请求与 0.8.1 基线逐字节相同（即与 v0.8.0 的差异只有 0.8.1 自带的那部分）
    """
    baseline, v080 = _arms()
    agree = sorted(rid for rid in baseline if baseline[rid]["sha256"] == v080[rid]["sha256"])
    differ = sorted(set(baseline) - set(agree))
    assert agree, "两臂金样没有任何一致的请求"

    actual = cjk_matrix.run_matrix(golden_vault)

    native_ids = sorted(rid for rid in baseline if ":native." in rid)
    assert native_ids and set(native_ids) <= set(agree), (
        "native memory_search 在 0.8.1 基线上就已与 v0.8.0 不同: "
        + ", ".join(sorted(set(native_ids) - set(agree))[:10])
    )

    problems = [
        f"{rid}: 与 v0.8.0 金样不同（记录 ids={v080[rid]['ids']} 实际 ids={actual[rid]['ids']}）"
        for rid in agree
        if actual[rid]["sha256"] != v080[rid]["sha256"]
    ]
    assert not problems, "off 在 0.8.1 已与 v0.8.0 一致的请求上偏离了 v0.8.0:\n" + "\n".join(
        problems[:20]
    )

    problems = [
        f"{rid}: 与 0.8.1 基线金样不同（记录 ids={baseline[rid]['ids']} 实际 ids={actual[rid]['ids']}）"
        for rid in differ
        if actual[rid]["sha256"] != baseline[rid]["sha256"]
    ]
    assert not problems, (
        "off 与 v0.8.0 的差异比 0.8.1 基线自带的差异更多:\n" + "\n".join(problems[:20])
    )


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
