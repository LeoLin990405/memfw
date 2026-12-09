# ruff: noqa: E501
"""Acceptance tests -- Requirement: 关闭态逐字节不变 (the v0.8.0 arm).

Spec (`specs/notes-fts-cjk-ranking/spec.md`, quoted):

    设置为 off 或未配置时，memfw SHALL 让 memory_search、memory_explore、recall
    （原生与 Fleet 兼容两种模式）的响应与 0.8.1 基线逐字节相同，SHALL NOT 执行
    联合打分。

The acceptance task adds the v0.8.0 arm: the off state must be byte-identical to
v0.8.0.  The two recorded arms show that 0.8.1 itself already differs from v0.8.0
on the Fleet compatibility surfaces (`path` / `withheld_total` fields in Fleet
memory_search and memory_explore, and a different candidate count in Fleet
recall), while every native `memory_search` request is byte-identical between
the two.  A delivered commit therefore cannot be byte-identical to v0.8.0 on the
Fleet surfaces without also differing from the 0.8.1 baseline the spec names.
These tests assert the achievable claim -- off equals v0.8.0 on every request on
which 0.8.1 already equalled v0.8.0 (all native memory_search requests), and
equals the 0.8.1 baseline on the rest -- for the three ways of being "off":
unset, the environment variable, and vault.yaml.  See README "未决问题" and the
report's QUESTION.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import _cjk_env as cjk_env
import _cjk_golden
import _cjk_matrix as cjk_matrix
import _cjk_vault as cjk_vault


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


def _assert_v080_wherever_081_matched(actual: dict[str, dict[str, Any]], what: str) -> None:
    """Every request 0.8.1 already shared with v0.8.0 is still shared with v0.8.0;
    every other request still equals the 0.8.1 baseline."""
    baseline, v080 = _arms()
    agree = sorted(rid for rid in baseline if baseline[rid]["sha256"] == v080[rid]["sha256"])
    differ = sorted(set(baseline) - set(agree))
    assert agree, "两臂金样没有任何一致的请求"

    problems = [
        f"{rid}: 与 v0.8.0 金样不同（记录 ids={v080[rid]['ids']} 实际 ids={actual[rid]['ids']}）"
        for rid in agree
        if actual[rid]["sha256"] != v080[rid]["sha256"]
    ]
    assert not problems, f"{what}: 在 0.8.1 已与 v0.8.0 一致的请求上偏离了 v0.8.0:\n" + "\n".join(
        problems[:20]
    )

    problems = [
        f"{rid}: 与 0.8.1 基线金样不同（记录 ids={baseline[rid]['ids']} 实际 ids={actual[rid]['ids']}）"
        for rid in differ
        if actual[rid]["sha256"] != baseline[rid]["sha256"]
    ]
    assert not problems, f"{what}: 与 v0.8.0 的差异比 0.8.1 基线自带的差异更多:\n" + "\n".join(
        problems[:20]
    )


def test_native_memory_search_is_byte_identical_to_v080(golden_vault: Path) -> None:
    """Requirement: 关闭态逐字节不变 (the v0.8.0 arm, native memory_search)

    GIVEN 在 v0.8.0 上用合成 trigram vault 录制的金样
    AND 未配置该设置
    WHEN 在交付提交上以相同请求调用
    THEN 每个 native memory_search 响应与 v0.8.0 金样逐字节相同
    """
    _, v080 = _arms()
    actual = cjk_matrix.run_matrix(golden_vault)
    native = sorted(rid for rid in v080 if ":native." in rid)
    assert native, "v0.8.0 金样里没有 native memory_search 请求"
    problems = [
        f"{rid}: 与 v0.8.0 不同（记录 ids={v080[rid]['ids']} 实际 ids={actual[rid]['ids']}）"
        for rid in native
        if actual[rid]["sha256"] != v080[rid]["sha256"]
    ]
    assert not problems, "未配置时 native memory_search 与 v0.8.0 不一致:\n" + "\n".join(problems[:20])


def test_explicit_off_in_vault_yaml_matches_v080_wherever_081_matched(golden_vault: Path) -> None:
    """Requirement: 关闭态逐字节不变 (the v0.8.0 arm, vault.yaml "off")

    The setting is written into vault.yaml instead of the environment, so the
    third way of being "off" is covered as well.
    """
    cjk_vault.set_setting(golden_vault, '"off"')
    try:
        actual = cjk_matrix.run_matrix(golden_vault)
    finally:
        cjk_vault.clear_search_block(golden_vault)
    _assert_v080_wherever_081_matched(actual, what='vault.yaml cjk_short_scoring: "off"')


def test_off_with_a_section_cap_configured_is_still_v080(
    golden_vault: Path, monkeypatch
) -> None:
    """Requirement: 关闭态逐字节不变 (the v0.8.0 arm, cap configured while off)

    A configured section cap must not reach the joint scoring while the setting
    is off: no `cjk_short_scoring_skipped:size` may appear, and the answers stay
    what v0.8.0 / 0.8.1 answered.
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
    _assert_v080_wherever_081_matched(actual, what="off + 上限 1")
