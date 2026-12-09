# ruff: noqa: E501
"""Acceptance tests -- Requirement: CJK 短词联合打分设置.

Spec (`specs/notes-fts-cjk-ranking/spec.md`, quoted):

    memfw SHALL 支持 vault.yaml 设置 search.fts.cjk_short_scoring，取值只能是带引号的
    字符串 "off" 或 "bm25"，未配置时等同 "off"。环境变量
    MEMFW_SEARCH_CJK_SHORT_SCORING 存在时 SHALL 覆盖 vault.yaml。任何其他取值（其他
    字符串、布尔、数字、映射）SHALL 被当作配置错误报告，SHALL NOT 静默按 off 或
    bm25 处理。

Scenarios: 未配置等同 off / 环境变量覆盖 vault.yaml / 非法取值报错 /
上限环境变量覆盖 vault.yaml.

Supplementary, from design "r2 交付裁定" and `docs/cjk-short-term-scoring.md`:
the section cap `search.fts.cjk_short_scoring_max_sections` (1..50000, default
10000) and its environment variable, and a top-level `search` that is not a
mapping.

r4 revision (design「同源复审 #3 裁定」2): an environment variable that exists
but is **empty** is treated as unset, so the empty string is no longer a
configuration error; the malformed-`search` wording is pinned to the prefix the
spec names, and a non-empty environment value exempts the structure check.

Every comparison that could pass vacuously is guarded by
`cjk_matrix.assert_switch_is_live`: on a ref where the setting does nothing at
all, those tests fail instead of passing.
"""

from __future__ import annotations

from pathlib import Path

import _cjk_env as cjk_env
import _cjk_matrix as cjk_matrix
import _cjk_structure_golden
import _cjk_surface as surface
import _cjk_vault as cjk_vault
import pytest

QUERY = cjk_vault.SPEC_QUERY
MODES = ("hybrid", "fts", "two_stage", "multihop", "vector")

#: Every literal the spec's "任何其他取值" sentence covers, written as raw YAML.
INVALID_LITERALS: tuple[str, ...] = (
    "true",
    "false",
    "off",
    "yes",
    "no",
    '"BM25x"',
    '"BM25"',
    '" bm25"',
    '""',
    "1",
    "1.5",
    "{a: b}",
    "[a, b]",
    "null",
)

#: The three shapes the spec names explicitly, checked in every mode.
REPRESENTATIVE_LITERALS: tuple[str, ...] = ("true", '"BM25x"', "{a: b}")

#: The cap values the docs allow.
VALID_CAPS: tuple[str, ...] = ("1", "10000", "50000")

#: The cap values the docs refuse (an empty string included: the docs say "a
#: string" is a configuration error).
INVALID_CAPS: tuple[str, ...] = ("0", "-1", "50001", '"x"', "''", "true", "1.5")

#: Environment values the spec refuses.  The empty string is **not** among them:
#: design「同源复审 #3 裁定」2 revised the spec so that an existing-but-empty
#: variable is treated as unset ("环境变量设为空串时 SHALL 按未设置处理").  A single
#: space is still a value, and still invalid.
INVALID_ENV_VALUES: tuple[str, ...] = ("BM25x", "BM25", " bm25", " ", "1", "true")

#: The same for the cap's environment variable.
INVALID_CAP_ENV_VALUES: tuple[str, ...] = ("0", "50001", "abc", " ", "true", "1.5")

#: The two malformed `search` shapes of the spec scenario「search 段不是映射」.
STRUCTURE_SHAPES: tuple[str, ...] = ("top-level-search", "search-fts")

#: The modes that must ignore the structure problem ("行为与 0.8.1 相同").
IGNORED_MODES: tuple[str, ...] = ("fts", "multihop", "two_stage")


def _search(vault: Path, *, mode: str = "hybrid", limit: int = 10) -> surface.ToolCall:
    instance = surface.gateway(vault)
    return surface.call_tool(
        instance, "memory_search", {"query": QUERY, "limit": limit, "mode": mode}
    )


def _search_with_setting(vault: Path, literal: str, *, mode: str = "hybrid") -> surface.ToolCall:
    cjk_vault.set_setting(vault, literal)
    try:
        return _search(vault, mode=mode)
    finally:
        cjk_vault.clear_search_block(vault)


def _assert_configuration_error(call: surface.ToolCall, *, what: str) -> None:
    assert call.is_error, f"{what}: 没有报配置错误，返回了 {call.text[:300]!r}"
    assert cjk_env.ERROR_TEXT in call.text, f"{what}: 错误文案不含规定文本: {call.text[:300]!r}"
    assert '"results"' not in call.text, f"{what}: 配置错误里仍带检索结果: {call.text[:300]!r}"


def _assert_mapping_error(call: surface.ToolCall, *, what: str) -> None:
    """The malformed-`search` error: it must *start with* the wording the spec names."""
    assert call.is_error, f"{what}: 没有报配置错误，返回了 {call.text[:300]!r}"
    assert call.text.lstrip().startswith(cjk_env.MAPPING_ERROR_PREFIX), (
        f"{what}: 错误信息没有以 {cjk_env.MAPPING_ERROR_PREFIX!r} 开头: {call.text[:300]!r}"
    )
    assert '"results"' not in call.text, f"{what}: 配置错误里仍带检索结果: {call.text[:300]!r}"


def _apply_structure_shape(vault: Path, shape: str) -> None:
    if shape == "top-level-search":
        cjk_vault.set_top_level_search(vault, "nonsense")
    else:
        cjk_vault.set_non_mapping_fts(vault, '"x"')


def _structure_golden() -> dict[str, dict[str, object]]:
    """The 0.8.1 baseline answers under the malformed `search` shapes."""
    environment = cjk_matrix.env_key()
    arms = _cjk_structure_golden.ARMS.get(environment)
    assert arms is not None, (
        f"本环境 {environment} 没有录制结构金样（已录制: {sorted(_cjk_structure_golden.ARMS)}）；"
        f"用 record_structure.py 在基线上补录"
    )
    recorded = arms.get("baseline")
    assert recorded is not None, f"本环境 {environment} 缺少 baseline 臂（已有 {sorted(arms)}）"
    return recorded


# --------------------------------------------------------------------------- #
# Scenario: 未配置等同 off
# --------------------------------------------------------------------------- #
def test_unset_is_equivalent_to_off(golden_vault: Path) -> None:
    """Requirement: CJK 短词联合打分设置
    Scenario: 未配置等同 off

    GIVEN vault.yaml 没有 search 段，环境变量未设置
    WHEN 用一条含 CJK 短词的查询调用 memory_search
    THEN 响应与同一请求在 cjk_short_scoring: "off" 下逐字节相同
    """
    assert "search:" not in (golden_vault / "vault.yaml").read_text(encoding="utf-8")
    unset = cjk_matrix.search_text(golden_vault, QUERY, setting=None)
    off = cjk_matrix.search_text(golden_vault, QUERY, setting="off")
    assert unset.text == off.text, f"未配置与 off 不一致: {unset.ids} / {off.ids}"
    assert unset.ids, "探针查询没有命中任何记忆，比较是空的"
    cjk_matrix.assert_switch_is_live(golden_vault, QUERY)


# --------------------------------------------------------------------------- #
# Scenario: 环境变量覆盖 vault.yaml
# --------------------------------------------------------------------------- #
def test_environment_variable_overrides_vault_yaml(golden_vault: Path) -> None:
    """Requirement: CJK 短词联合打分设置
    Scenario: 环境变量覆盖 vault.yaml

    GIVEN vault.yaml 设 "off"，环境变量 MEMFW_SEARCH_CJK_SHORT_SCORING=bm25
    WHEN 用一条含 CJK 短词的查询调用 memory_search
    THEN 响应与 vault.yaml 设 "bm25"、不设环境变量时逐字节相同
    """
    cjk_vault.set_setting(golden_vault, '"off"')
    with cjk_env.setting_env(**{cjk_env.SETTING_ENV: "bm25"}):
        env_on = _search(golden_vault)
    cjk_vault.set_setting(golden_vault, '"bm25"')
    yaml_on = _search(golden_vault)
    cjk_vault.clear_search_block(golden_vault)

    assert env_on.text == yaml_on.text, f"环境变量与 vault.yaml 的 bm25 不一致: {env_on.ids} / {yaml_on.ids}"
    cjk_matrix.assert_switch_is_live(golden_vault, QUERY)


def test_environment_variable_off_overrides_vault_yaml_bm25(golden_vault: Path) -> None:
    """Requirement: CJK 短词联合打分设置
    Scenario: 环境变量覆盖 vault.yaml (the other direction)

    GIVEN vault.yaml 设 "bm25"，环境变量为 off
    THEN 响应与 vault.yaml 设 "off" 时逐字节相同
    """
    cjk_vault.set_setting(golden_vault, '"bm25"')
    with cjk_env.setting_env(**{cjk_env.SETTING_ENV: "off"}):
        env_off = _search(golden_vault)
    cjk_vault.set_setting(golden_vault, '"off"')
    yaml_off = _search(golden_vault)
    cjk_vault.clear_search_block(golden_vault)

    assert env_off.text == yaml_off.text, f"环境变量 off 没有压过 vault.yaml 的 bm25: {env_off.ids} / {yaml_off.ids}"
    cjk_matrix.assert_switch_is_live(golden_vault, QUERY)


def test_vault_yaml_alone_reaches_the_retriever(golden_vault: Path) -> None:
    """Requirement: CJK 短词联合打分设置 (supplementary: the vault.yaml tier)

    vault.yaml "bm25" without any environment variable must change the answer,
    otherwise the two override tests above would compare two identical runs.
    """
    yaml_off = _search_with_setting(golden_vault, '"off"')
    yaml_on = _search_with_setting(golden_vault, '"bm25"')
    assert yaml_off.text != yaml_on.text, f"vault.yaml 的 bm25 没有生效: {yaml_off.ids} / {yaml_on.ids}"


# --------------------------------------------------------------------------- #
# Scenario: 非法取值报错
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("literal", INVALID_LITERALS, ids=lambda value: value.strip('"'))
def test_invalid_vault_yaml_value_is_a_configuration_error(golden_vault: Path, literal: str) -> None:
    """Requirement: CJK 短词联合打分设置
    Scenario: 非法取值报错

    GIVEN vault.yaml 设 cjk_short_scoring: true（布尔）或 "BM25x"
    WHEN 调用 memory_search
    THEN 返回配置错误，错误文案指明 search.fts.cjk_short_scoring must be 'off' or 'bm25'
    AND 不返回任何检索结果
    """
    call = _search_with_setting(golden_vault, literal)
    _assert_configuration_error(call, what=f"cjk_short_scoring: {literal}")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("literal", REPRESENTATIVE_LITERALS)
def test_invalid_value_is_reported_in_every_mode(
    golden_vault: Path, literal: str, mode: str
) -> None:
    """Requirement: CJK 短词联合打分设置
    Scenario: 非法取值报错 (design 开发交付后裁定 3: 任何模式都 fail-closed)

    The ruling accepts the stricter behaviour: an invalid value is a
    configuration error in every memory_search mode, not only in the modes the
    setting affects.
    """
    call = _search_with_setting(golden_vault, literal, mode=mode)
    _assert_configuration_error(call, what=f"mode={mode} cjk_short_scoring: {literal}")


@pytest.mark.parametrize("value", INVALID_ENV_VALUES)
def test_invalid_environment_value_stops_startup(golden_vault: Path, value: str) -> None:
    """Requirement: CJK 短词联合打分设置
    Scenario: 非法取值报错 (the environment tier: "无效值启动时报错，不静默回退")

    An invalid environment value must stop the MCP server, so no search result
    is ever produced.
    """
    with cjk_env.setting_env(**{cjk_env.SETTING_ENV: value}):
        with pytest.raises(Exception) as caught:
            instance = surface.gateway(golden_vault)
            call = surface.call_tool(
                instance, "memory_search", {"query": QUERY, "limit": 10, "mode": "hybrid"}
            )
            pytest.fail(
                f"MEMFW_SEARCH_CJK_SHORT_SCORING={value!r} 既没有阻止启动，"
                f"也没有让 memory_search 报错（返回 {call.text[:200]!r}）"
            )
        if caught.type is pytest.fail.Exception:
            raise caught.value
    assert cjk_env.ERROR_TEXT in str(caught.value), f"启动错误文案不对: {caught.value!r}"


# --------------------------------------------------------------------------- #
# Scenario: 环境变量为空串按未设置处理 (design「同源复审 #3 裁定」2)
# --------------------------------------------------------------------------- #
def test_empty_environment_values_fall_back_to_vault_yaml(golden_vault: Path) -> None:
    """Requirement: CJK 短词联合打分设置
    Scenario: 环境变量为空串按未设置处理

    GIVEN vault.yaml 设 "bm25" 与上限 1，两个环境变量都存在且为空串
    AND 合成 trigram vault 中可见节数 ≥ 2
    WHEN 用含 CJK 短词的查询调用 memory_search
    THEN 不返回配置错误
    AND 响应与同一 vault.yaml、两个环境变量都不存在时逐字节相同
         （errors 含 cjk_short_scoring_skipped:size，说明生效的是 vault.yaml 的值）
    """
    cjk_vault.set_setting_and_cap(golden_vault, '"bm25"', "1")
    try:
        without = _search(golden_vault)
        with cjk_env.setting_env(
            **{cjk_env.SETTING_ENV: "", cjk_env.MAX_SECTIONS_ENV: ""}
        ):
            empty = _search(golden_vault)
    finally:
        cjk_vault.clear_search_block(golden_vault)

    assert surface.count_sections(golden_vault) >= 2, "本库可见节数不足 2，场景前提不成立"
    assert not empty.is_error, f"空串被当成了配置错误: {empty.text[:300]!r}"
    assert empty.text == without.text, (
        f"空串与未设置的回应不同: errors={empty.errors} / {without.errors}"
    )
    assert cjk_env.CODE_SKIPPED_SIZE in empty.errors, (
        f"生效的不是 vault.yaml 的上限 1: errors={empty.errors}"
    )
    assert cjk_env.CODE_SKIPPED_SIZE in without.errors, "未设置时 vault.yaml 的上限 1 也没有生效"


def test_empty_environment_values_fall_back_to_off_when_nothing_is_configured(
    golden_vault: Path,
) -> None:
    """Requirement: CJK 短词联合打分设置
    Scenario: 环境变量为空串按未设置处理 (second half)

    GIVEN vault.yaml 没有 search 段，两个环境变量都为空串
    WHEN 用同一查询调用 memory_search
    THEN 响应与 cjk_short_scoring: "off" 下逐字节相同
    """
    assert "search:" not in (golden_vault / "vault.yaml").read_text(encoding="utf-8")
    off = cjk_matrix.search_text(golden_vault, QUERY, setting="off")
    with cjk_env.setting_env(**{cjk_env.SETTING_ENV: "", cjk_env.MAX_SECTIONS_ENV: ""}):
        empty = _search(golden_vault)
    assert not empty.is_error, f"空串被当成了配置错误: {empty.text[:300]!r}"
    assert empty.text == off.text, f"空串与 off 的回应不同: {empty.ids} / {off.ids}"
    assert off.ids, "探针查询没有命中任何记忆，比较是空的"


# --------------------------------------------------------------------------- #
# Supplementary: the section cap's own validation (r2 裁定 Minor 1 + docs)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("cap", VALID_CAPS)
def test_max_sections_accepts_the_documented_range(golden_vault: Path, cap: str) -> None:
    """Requirement: CJK 短词联合打分设置 (supplementary: 节数上限 1..50000)

    An accepted cap must not turn a valid search into a configuration error, and
    it must decide the skip by the vault's real section count: a cap below the
    count reports `cjk_short_scoring_skipped:size`, a cap above it does not.
    """
    cjk_vault.set_setting_and_cap(golden_vault, '"bm25"', cap)
    try:
        call = _search(golden_vault)
    finally:
        cjk_vault.clear_search_block(golden_vault)
    assert not call.is_error, f"上限 {cap} 被当成了配置错误: {call.text[:300]!r}"
    sections = surface.count_sections(golden_vault)
    if int(cap) < sections:
        assert cjk_env.CODE_SKIPPED_SIZE in call.errors, (
            f"上限 {cap} 低于本库节数 {sections}，应记 skipped:size，实际 errors={call.errors}"
        )
    else:
        assert cjk_env.CODE_SKIPPED_SIZE not in call.errors, (
            f"上限 {cap} 不低于本库节数 {sections}，不应记 skipped:size，实际 errors={call.errors}"
        )


@pytest.mark.parametrize("cap", INVALID_CAPS)
def test_max_sections_rejects_other_values(golden_vault: Path, cap: str) -> None:
    """Requirement: CJK 短词联合打分设置 (supplementary: 节数上限的非法取值)

    docs: "Any other value (a boolean, a string, a float, 0, more than 50000)
    is a configuration error, like an invalid cjk_short_scoring."
    """
    cjk_vault.set_setting_and_cap(golden_vault, '"bm25"', cap)
    try:
        call = _search(golden_vault)
    finally:
        cjk_vault.clear_search_block(golden_vault)
    assert call.is_error, f"上限 {cap} 没有被拒绝: {call.text[:300]!r}"
    assert "cjk_short_scoring_max_sections" in call.text, f"错误文案没有点名上限设置: {call.text[:300]!r}"
    assert '"results"' not in call.text, f"配置错误里仍带检索结果: {call.text[:300]!r}"


@pytest.mark.parametrize("value", INVALID_CAP_ENV_VALUES)
def test_max_sections_environment_rejects_other_values(golden_vault: Path, value: str) -> None:
    """Requirement: CJK 短词联合打分设置 (supplementary: 上限的环境变量层)"""
    with cjk_env.setting_env(
        **{cjk_env.SETTING_ENV: "bm25", cjk_env.MAX_SECTIONS_ENV: value}
    ):
        with pytest.raises(Exception) as caught:
            instance = surface.gateway(golden_vault)
            call = surface.call_tool(
                instance, "memory_search", {"query": QUERY, "limit": 10, "mode": "hybrid"}
            )
            pytest.fail(
                f"MEMFW_SEARCH_CJK_SHORT_SCORING_MAX_SECTIONS={value!r} 没有被拒绝"
                f"（返回 {call.text[:200]!r}）"
            )
        if caught.type is pytest.fail.Exception:
            raise caught.value
    assert "cjk_short_scoring_max_sections" in str(caught.value), f"启动错误文案不对: {caught.value!r}"


# --------------------------------------------------------------------------- #
# Scenario: search 段不是映射 / 环境变量已设时不检查 vault.yaml 结构
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("shape", STRUCTURE_SHAPES)
def test_a_search_block_that_is_not_a_mapping_is_refused_only_where_it_applies(
    golden_vault: Path, shape: str
) -> None:
    """Requirement: CJK 短词联合打分设置
    Scenario: search 段不是映射

    GIVEN 环境变量未设置，vault.yaml 的 search 写成字符串 "x"，另一组写成 search: {fts: "x"}
    WHEN 分别以 mode=hybrid 与 mode=fts 调用 memory_search
    THEN hybrid 返回配置错误，错误信息以 vault.yaml search and search.fts must be mappings 开头
    AND fts 正常返回，响应与 0.8.1 基线在同一 vault.yaml 下逐字节相同

    The same is asserted for `vector` (refused) and for `multihop` / `two_stage`
    (ignored, byte-identical to the 0.8.1 baseline).
    """
    recorded = _structure_golden()
    _apply_structure_shape(golden_vault, shape)
    try:
        hybrid = _search(golden_vault, mode="hybrid")
        vector = _search(golden_vault, mode="vector")
        ignored = {mode: _search(golden_vault, mode=mode) for mode in IGNORED_MODES}
    finally:
        cjk_vault.clear_search_block(golden_vault)

    _assert_mapping_error(hybrid, what=f"{shape} + mode=hybrid")
    _assert_mapping_error(vector, what=f"{shape} + mode=vector")
    for mode, call in ignored.items():
        key = f"{shape}/{mode}"
        expected = recorded.get(key)
        assert expected is not None, f"结构金样缺少 {key}"
        assert cjk_env.MAPPING_ERROR_PREFIX not in call.text, (
            f"{key}: 该模式不应因结构问题报错: {call.text[:300]!r}"
        )
        assert bool(call.is_error) == bool(expected["is_error"]), (
            f"{key}: is_error 与 0.8.1 基线不同（基线 {expected['is_error']}，本提交 {call.is_error}）"
        )
        text, _ = surface.normalise_timing(call.text)
        text, _ = surface.normalise_metrics(text)
        assert surface.digest(text) == expected["sha256"], (
            f"{key}: 与 0.8.1 基线在同一 vault.yaml 下的回应不同"
            f"（基线 ids={expected['ids']}，本提交 ids={[] if call.is_error else call.ids}）"
        )


def test_a_non_empty_environment_value_exempts_the_structure_check(golden_vault: Path) -> None:
    """Requirement: CJK 短词联合打分设置
    Scenario: 环境变量已设时不检查 vault.yaml 结构

    GIVEN vault.yaml 的 search 写成字符串 "x"，环境变量 =off 且上限 =10000
    WHEN 以 mode=hybrid 调用 memory_search
    THEN 不返回配置错误
    """
    _apply_structure_shape(golden_vault, "top-level-search")
    try:
        with cjk_env.setting_env(
            **{cjk_env.SETTING_ENV: "off", cjk_env.MAX_SECTIONS_ENV: "10000"}
        ):
            hybrid = _search(golden_vault, mode="hybrid")
    finally:
        cjk_vault.clear_search_block(golden_vault)
    assert not hybrid.is_error, f"环境变量已设时仍因结构问题报错: {hybrid.text[:300]!r}"
    assert hybrid.ids, "环境变量已设时返回了空结果"


def test_empty_environment_values_do_not_exempt_the_structure_check(golden_vault: Path) -> None:
    """Requirement: CJK 短词联合打分设置
    Scenario: 环境变量已设时不检查 vault.yaml 结构 (空串按未设置处理，不豁免结构检查)
    """
    _apply_structure_shape(golden_vault, "top-level-search")
    try:
        with cjk_env.setting_env(
            **{cjk_env.SETTING_ENV: "", cjk_env.MAX_SECTIONS_ENV: ""}
        ):
            hybrid = _search(golden_vault, mode="hybrid")
    finally:
        cjk_vault.clear_search_block(golden_vault)
    _assert_mapping_error(hybrid, what="顶层 search 非映射 + 空串环境变量")


# --------------------------------------------------------------------------- #
# Scenario: 上限环境变量覆盖 vault.yaml
# --------------------------------------------------------------------------- #
def test_the_cap_environment_variable_overrides_vault_yaml(golden_vault: Path) -> None:
    """Requirement: CJK 短词联合打分设置
    Scenario: 上限环境变量覆盖 vault.yaml

    GIVEN vault.yaml 设 cjk_short_scoring_max_sections: 50000，环境变量
         MEMFW_SEARCH_CJK_SHORT_SCORING_MAX_SECTIONS=1，设置为 bm25
    AND 合成 trigram vault 中可见节数 ≥ 2
    WHEN 用含 CJK 短词的查询调用 memory_search
    THEN errors 含 cjk_short_scoring_skipped:size（说明生效的是环境变量的 1）
    """
    warm = _search(golden_vault)
    assert not warm.is_error, f"预热检索报错: {warm.text[:300]!r}"
    sections = surface.count_sections(golden_vault)
    assert sections >= 2, f"可见节数是 {sections}，不足 2，场景前提不成立"

    cjk_vault.set_setting_and_cap(golden_vault, '"bm25"', "50000")
    try:
        with cjk_env.setting_env(**{cjk_env.MAX_SECTIONS_ENV: "1"}):
            overridden = _search(golden_vault)
        control = _search(golden_vault)
    finally:
        cjk_vault.clear_search_block(golden_vault)
    cjk_vault.set_setting_and_cap(golden_vault, '"off"', "50000")
    try:
        off = _search(golden_vault)
    finally:
        cjk_vault.clear_search_block(golden_vault)

    assert not overridden.is_error, f"上限被环境变量覆盖时报错: {overridden.text[:300]!r}"
    assert cjk_env.CODE_SKIPPED_SIZE in overridden.errors, (
        f"环境变量的 1 没有生效（vault.yaml 的 50000 仍然生效）: errors={overridden.errors}"
    )
    assert cjk_env.CODE_SKIPPED_SIZE not in control.errors, (
        f"不设环境变量时 vault.yaml 的 50000 应当生效: errors={control.errors}"
    )
    assert cjk_env.CODE_SKIPPED_SIZE not in off.errors, f"off 下不应有跳过码: {off.errors}"

    # 跳过后返回原路径（off）的排序（Requirement: 节数上限按可见节计数）。
    rows_overridden = [
        (str(row.get("id")), row.get("score")) for row in overridden.json().get("results") or []
    ]
    rows_off = [(str(row.get("id")), row.get("score")) for row in off.json().get("results") or []]
    assert rows_overridden == rows_off, (
        f"跳过联合打分后返回的不是 off 的排序: {rows_overridden} / {rows_off}"
    )
    # 非空性：不设环境变量时联合打分确实改变了答案。
    assert control.text != off.text, (
        f"上限 50000 时联合打分没有改变回应（{control.ids}），「覆盖」是空断言"
    )
