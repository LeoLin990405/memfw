# ruff: noqa: E501
"""Acceptance tests -- Requirement: 关闭态逐字节不变 (the native entry, v0.8.0 arm).

Spec (`specs/notes-fts-cjk-ranking/spec.md`, r5 revision, quoted):

    基线按入口分开：原生入口（原生模式的 memory_search、memory_explore、recall）
    对 v0.8.0；Fleet 兼容面（Fleet 兼容模式的 memory_search、memory_explore、
    recall）对 v0.8.1 ...

Scenarios: off 态原生入口对 v0.8.0 金样.

Design「minimax r3 验收 REJECT 的裁定」Q5 fixed this split.  The r3 round
compared the whole matrix against v0.8.0 and found that the Fleet
compatibility surfaces cannot satisfy it (0.8.1 itself already differs there);
the ruling is that the native entry is compared against v0.8.0 and the Fleet
surface against v0.8.1 (`test_off_unchanged.py`).

Both arms are recorded per `sqlite<version>+py<major.minor>` environment by
`record_golden.py` and stored in `_cjk_golden.py`.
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


def native_requests(recorded: dict[str, dict[str, Any]]) -> list[str]:
    """The native-entry requests of a recorded matrix."""
    return sorted(rid for rid in recorded if ":native." in rid)


def _assert_native_matches_v080(actual: dict[str, dict[str, Any]], what: str) -> None:
    """Every native request equals the v0.8.0 golden, byte for byte."""
    _, v080 = _arms()
    native = native_requests(v080)
    assert native, "v0.8.0 金样里没有原生入口的请求"
    problems = [
        f"{rid}: 与 v0.8.0 金样不同（记录 ids={v080[rid]['ids']} 实际 ids={actual[rid]['ids']}）"
        for rid in native
        if actual[rid]["sha256"] != v080[rid]["sha256"]
    ]
    assert not problems, f"{what}: 原生入口与 v0.8.0 不一致:\n" + "\n".join(problems[:20])


def test_native_entry_is_byte_identical_to_v080(golden_vault: Path) -> None:
    """Requirement: 关闭态逐字节不变
    Scenario: off 态原生入口对 v0.8.0 金样

    GIVEN 在 v0.8.0 上用合成 trigram vault、原生模式录制的金样：memory_search
        （limit 1/5/10/50）、memory_explore、recall（5 种意图）
    AND 未配置该设置
    WHEN 在交付提交上以原生模式发出相同请求
    THEN 每个响应与 v0.8.0 金样逐字节相同
    """
    _, v080 = _arms()
    actual = cjk_matrix.run_matrix(golden_vault)
    _assert_native_matches_v080(actual, what="未配置")
    assert len(actual) == len(v080), f"请求数不同: {len(actual)} / {len(v080)}"


def test_native_entry_with_explicit_off_is_v080(golden_vault: Path, monkeypatch) -> None:
    """Requirement: 关闭态逐字节不变
    Scenario: off 态原生入口对 v0.8.0 金样 (环境变量 off)
    """
    monkeypatch.setenv(cjk_env.SETTING_ENV, "off")
    actual = cjk_matrix.run_matrix(golden_vault)
    _assert_native_matches_v080(actual, what="MEMFW_SEARCH_CJK_SHORT_SCORING=off")


def test_native_entry_with_vault_yaml_off_is_v080(golden_vault: Path) -> None:
    """Requirement: 关闭态逐字节不变
    Scenario: off 态原生入口对 v0.8.0 金样 (vault.yaml "off")
    """
    cjk_vault.set_setting(golden_vault, '"off"')
    try:
        actual = cjk_matrix.run_matrix(golden_vault)
    finally:
        cjk_vault.clear_search_block(golden_vault)
    _assert_native_matches_v080(actual, what='vault.yaml cjk_short_scoring: "off"')


def test_native_entry_with_a_section_cap_is_still_v080(golden_vault: Path, monkeypatch) -> None:
    """Requirement: 关闭态逐字节不变
    Scenario: off 态原生入口对 v0.8.0 金样 (off + 上限 1)

    A configured section cap must not reach the joint scoring while the setting
    is off: no `cjk_short_scoring_skipped:size` may appear, and the answers stay
    what v0.8.0 answered.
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
    _assert_native_matches_v080(actual, what="off + 上限 1")


def test_the_split_is_meaningful_and_satisfiable() -> None:
    """Requirement: 关闭态逐字节不变 (the premise of Q5, golden-only)

    Two recorded facts make the split both meaningful and satisfiable:

    * 0.8.1 and v0.8.0 answer every **native** request identically, so the
      native entry can be held to the v0.8.0 golden;
    * they differ on at least one **Fleet** request, which is why the Fleet
      surface is held to 0.8.1 instead.

    If the first fact stops holding, the Q5 ruling cannot be met for that
    request and this test says so instead of leaving a vacuous comparison.
    """
    baseline, v080 = _arms()
    assert set(baseline) == set(v080), "两臂金样的请求集合不同"
    native = native_requests(baseline)
    assert native, "金样里没有原生入口的请求"
    differing_native = [rid for rid in native if baseline[rid]["sha256"] != v080[rid]["sha256"]]
    assert not differing_native, (
        "0.8.1 基线与 v0.8.0 在原生入口上已经不同，Q5 的「原生入口比 v0.8.0」"
        f"在这些请求上无法满足: {differing_native[:10]}"
    )
    differing_fleet = [
        rid for rid in baseline if ":fleet." in rid and baseline[rid]["sha256"] != v080[rid]["sha256"]
    ]
    assert differing_fleet, (
        "0.8.1 基线与 v0.8.0 在 Fleet 兼容面上完全一致：Q5 的分开比对没有独立信息"
    )
