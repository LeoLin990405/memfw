# ruff: noqa: E501
"""Acceptance tests -- Requirement: 跳过码只出现在 errors.

Spec (`specs/notes-fts-cjk-ranking/spec.md`, quoted):

    `cjk_short_scoring_skipped:size` 与 `cjk_short_scoring_skipped:admission` SHALL 只出现在
    响应的 `errors` 中（`memory_explore` 为嵌套的 `search.errors`）。`retrieval_health`
    SHALL NOT 从跳过码推导任何理由码（包括 `source_error`），SHALL NOT 因跳过码改变 mode
    或 confidence。0.8.2 SHALL NOT 在合同 `qdrant-recall-v1` 的理由码表中新增码；跳过的
    计数从 `errors` 取。

Scenarios: 跳过时 health 与未跳过相同 / 准入跳过不掩盖其他理由码 / 理由码表不变.

Two honest gaps, both carried into README "未决问题" and the report's QUESTIONs:

* The scenario「准入跳过不掩盖其他理由码」names `semantic_empty`.  No embedder is
  configured in the acceptance environment, so the semantic side answers
  `semantic_unavailable` and `semantic_empty` cannot be produced from the public
  surface here (measured on both refs).  The test therefore uses the reason codes
  that *are* reachable (`keyword_only` + `semantic_unavailable`) and asserts the
  substance of the scenario: the skip does not mask another reason code, does not
  derive `source_error`, and leaves the health byte-identical.
* The reason-code table is the contract's derived table
  `docs/retrieval-health-codes.json` -- `contracts/qdrant-recall-v1.md` names it as the
  only derived code-table file -- and it is read from the ref under test.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import _cjk_env as cjk_env
import _cjk_matrix as cjk_matrix
import _cjk_surface as surface
import _cjk_vault as cjk_vault
import pytest

QUERY = cjk_vault.SPEC_QUERY

#: The number of reason codes the contract's table must keep (spec: 「共 32 个码」).
EXPECTED_CODE_COUNT = 32

#: The modes whose answers carry another reason code in this environment
#: (`keyword_only` + `semantic_unavailable`), i.e. a request that can be "masked".
MASKING_MODES = ("hybrid", "vector")

#: The two tools of the scenario「跳过时 health 与未跳过相同」.
SKIP_TOOLS = ("memory_search", "memory_explore")


def _repo_root() -> Path:
    """The checkout under test (the suite never reads the real home)."""
    for parent in Path(__file__).resolve().parents:
        if (parent / "docs" / "retrieval-health-codes.json").exists():
            return parent
    raise AssertionError(
        "找不到含 docs/retrieval-health-codes.json 的仓库根目录："
        "理由码表测试只能在被测 ref 的工作树里运行"
    )


def _health_spans(text: str) -> list[str]:
    """Every raw `retrieval_health` value of a response, byte for byte.

    `memory_explore` carries the block twice (top level and inside `search`), so
    every occurrence is collected in order; comparing two lists compares bytes.
    """
    decoder = json.JSONDecoder()
    needle = '"retrieval_health"'
    spans: list[str] = []
    cursor = 0
    while True:
        index = text.find(needle, cursor)
        if index < 0:
            return spans
        colon = text.index(":", index + len(needle))
        start = colon + 1
        while text[start] in " \t\r\n":
            start += 1
        _, end = decoder.raw_decode(text, start)
        spans.append(text[start:end])
        cursor = end


def _error_arrays(payload: Any) -> list[list[str]]:
    """Every `errors` array of a payload (`search.errors` included)."""
    arrays: list[list[str]] = []
    if not isinstance(payload, dict):
        return arrays
    errors = payload.get("errors")
    if isinstance(errors, list):
        arrays.append([str(item) for item in errors])
    block = payload.get("search")
    if isinstance(block, dict) and isinstance(block.get("errors"), list):
        arrays.append([str(item) for item in block["errors"]])
    return arrays


def _all_errors(payload: Any) -> list[str]:
    return [item for array in _error_arrays(payload) for item in array]


def _codes_in_errors(payload: Any, code: str) -> int:
    return sum(array.count(code) for array in _error_arrays(payload))


def _reasons(spans: list[str]) -> list[str]:
    reasons: list[str] = []
    for span in spans:
        block = json.loads(span)
        if isinstance(block, dict):
            reasons.extend(str(item) for item in block.get("reasons") or [])
    return reasons


def _rows(call: surface.ToolCall) -> list[tuple[str, Any]]:
    return [(str(row.get("id")), row.get("score")) for row in call.json().get("results") or []]


def _call(vault: Path, tool: str, *, setting: str, cap: str) -> surface.ToolCall:
    """One `memory_search` (native) or `memory_explore` (Fleet) under a setting and a cap."""
    arguments: dict[str, Any] = (
        {"query": QUERY, "top": 2, "max_lines": 40}
        if tool == "memory_explore"
        else {"query": QUERY, "limit": 10, "mode": "hybrid"}
    )
    with cjk_env.setting_env(
        **{cjk_env.SETTING_ENV: setting, cjk_env.MAX_SECTIONS_ENV: cap}
    ):
        instance = surface.gateway(vault, fleet_compat=tool == "memory_explore")
        return surface.call_tool(instance, tool, arguments)


def _search(vault: Path, *, mode: str, setting: str) -> surface.ToolCall:
    with cjk_env.setting_env(**{cjk_env.SETTING_ENV: setting}):
        instance = surface.gateway(vault)
        return surface.call_tool(
            instance, "memory_search", {"query": QUERY, "limit": 10, "mode": mode}
        )


# --------------------------------------------------------------------------- #
# Scenario: 跳过时 health 与未跳过相同
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("tool", SKIP_TOOLS)
def test_a_size_skip_leaves_the_health_byte_identical(tool: str, spec_vault: Path) -> None:
    """Requirement: 跳过码只出现在 errors
    Scenario: 跳过时 health 与未跳过相同

    GIVEN 设置为 bm25，上限设为 1，合成 trigram vault 可见节 ≥ 2
    WHEN 用含 CJK 短词的查询调用 memory_search 与 memory_explore
    THEN errors（或 search.errors）含 cjk_short_scoring_skipped:size
    AND retrieval_health 与同一请求在 off 下逐字节相同，不含 source_error
    """
    cjk_matrix.assert_trigram_after_search(spec_vault, QUERY, setting="off")
    sections = surface.count_sections(spec_vault)
    assert sections >= 2, f"可见节数是 {sections}，不足 2，场景前提不成立"

    skipped = _call(spec_vault, tool, setting="bm25", cap="1")
    plain = _call(spec_vault, tool, setting="off", cap="1")
    live = _call(spec_vault, tool, setting="bm25", cap="50000")

    for label, call in (("跳过", skipped), ("off", plain), ("不跳过", live)):
        assert not call.is_error, f"{tool} {label}: {call.text[:300]!r}"

    payload = skipped.json()
    assert cjk_env.CODE_SKIPPED_SIZE in _all_errors(payload), (
        f"{tool}: 跳过时 errors 里没有 {cjk_env.CODE_SKIPPED_SIZE}: {_error_arrays(payload)}"
    )
    for label, call in (("off", plain), ("不跳过", live)):
        assert _codes_in_errors(call.json(), cjk_env.CODE_SKIPPED_SIZE) == 0, (
            f"{tool} {label}: 不该出现跳过码: {_error_arrays(call.json())}"
        )
    # 「只出现在 errors」: the code occurs nowhere else in the response.
    assert skipped.text.count(cjk_env.CODE_SKIPPED_SIZE) == _codes_in_errors(
        payload, cjk_env.CODE_SKIPPED_SIZE
    ), f"{tool}: 跳过码出现在 errors 之外: {skipped.text[:400]!r}"

    spans = _health_spans(skipped.text)
    assert spans, f"{tool}: 回应里没有 retrieval_health"
    plain_spans = _health_spans(plain.text)
    assert spans == plain_spans, (
        f"{tool}: 跳过时的 retrieval_health 与 off 下不逐字节相同:\n"
        f"跳过 {spans}\noff  {plain_spans}"
    )
    reasons = _reasons(spans)
    assert not [item for item in reasons if item.startswith("source_error")], (
        f"{tool}: 跳过码被推导成了 source_error: {reasons}"
    )
    assert not [item for item in reasons if item.startswith("cjk_")], (
        f"{tool}: retrieval_health 里出现了 cjk_ 理由码: {reasons}"
    )
    for span in spans:
        assert "source_error" not in span, f"{tool}: health 里出现 source_error: {span}"
        assert "cjk_" not in span, f"{tool}: health 里出现 cjk_ 字样: {span}"

    # 非空性：不跳过时联合打分确实改变了这台 vault 的答案（memory_search 的顺序可辨）。
    if tool == "memory_search":
        assert list(live.ids) != list(plain.ids), (
            f"{tool}: 上限 50000 时联合打分没有改变顺序（{live.ids}），"
            f"「跳过」与「不跳过」无法区分"
        )


# --------------------------------------------------------------------------- #
# Scenario: 准入跳过不掩盖其他理由码
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("mode", MASKING_MODES)
def test_an_admission_skip_does_not_mask_the_other_reason_codes(
    mode: str, golden_vault: Path
) -> None:
    """Requirement: 跳过码只出现在 errors
    Scenario: 准入跳过不掩盖其他理由码

    GIVEN 设置为 bm25，测试钩子让准入判定整体抛出异常（同「准入整体抛异常」），
         且请求本身会产生其他理由码
    WHEN 调用 memory_search
    THEN errors 含 cjk_short_scoring_skipped:admission
    AND retrieval_health 与去掉钩子、设为 off 时相同，仍含其他理由码，不含 source_error

    The scenario names `semantic_empty`; this environment has no embedder, so the
    reachable reason codes are `keyword_only` + `semantic_unavailable` (README
    "未决问题", report QUESTION).
    """
    plain = _search(golden_vault, mode=mode, setting="off")
    with surface.admission_fault():
        skipped = _search(golden_vault, mode=mode, setting="bm25")
    live = _search(golden_vault, mode=mode, setting="bm25")

    assert not skipped.is_error, f"{mode}: 准入失败被抛给了调用方: {skipped.text[:300]!r}"
    assert cjk_env.CODE_SKIPPED_ADMISSION in skipped.errors, (
        f"{mode}: errors 里没有 {cjk_env.CODE_SKIPPED_ADMISSION}: {skipped.errors}"
    )
    assert cjk_env.CODE_SKIPPED_ADMISSION not in live.errors, (
        f"{mode}: 去掉钩子后仍记跳过码: {live.errors}"
    )
    assert _rows(skipped) == _rows(plain), (
        f"{mode}: 准入跳过后返回的不是原路径的排序: {_rows(skipped)} / {_rows(plain)}"
    )

    plain_spans = _health_spans(plain.text)
    skipped_spans = _health_spans(skipped.text)
    assert skipped_spans, f"{mode}: 回应里没有 retrieval_health"
    assert skipped_spans == plain_spans, (
        f"{mode}: 准入跳过时的 retrieval_health 与 off 下不逐字节相同:\n"
        f"跳过 {skipped_spans}\noff  {plain_spans}"
    )
    expected_reasons = _reasons(plain_spans)
    assert expected_reasons, f"{mode}: 这个请求本来就没有任何理由码，「不掩盖」无从判断"
    assert not [item for item in expected_reasons if item.startswith("source_error")], (
        f"{mode}: 对照本身已含 source_error（{expected_reasons}），无法判断是否由跳过码推导"
    )
    assert _reasons(skipped_spans) == expected_reasons, (
        f"{mode}: 准入跳过掩盖或改动了其他理由码: {_reasons(skipped_spans)} / {expected_reasons}"
    )
    for span in skipped_spans:
        assert "cjk_" not in span, f"{mode}: health 里出现 cjk_ 字样: {span}"

    # 非空性：去掉钩子后联合打分真的运行了。
    assert live.text != plain.text, (
        f"{mode}: 去掉钩子后联合打分没有改变回应，「没被掩盖」是空断言"
    )


# --------------------------------------------------------------------------- #
# Scenario: 理由码表不变
# --------------------------------------------------------------------------- #
def test_the_contract_reason_code_table_is_unchanged() -> None:
    """Requirement: 跳过码只出现在 errors
    Scenario: 理由码表不变

    WHEN 读取 qdrant-recall-v1 合同的理由码表
    THEN 共 32 个码，不含任何以 cjk_ 开头的码
    """
    root = _repo_root()
    table = json.loads(
        (root / "docs" / "retrieval-health-codes.json").read_text(encoding="utf-8")
    )
    assert table.get("schema") == "retrieval-health-codes/1", (
        f"码表 schema 变了: {table.get('schema')!r}"
    )
    codes = table.get("codes")
    assert isinstance(codes, dict), f"码表没有 codes 映射: {sorted(table)}"
    assert len(codes) == EXPECTED_CODE_COUNT, (
        f"理由码数量是 {len(codes)}，规格要求 {EXPECTED_CODE_COUNT}: {sorted(codes)}"
    )
    added = sorted(code for code in codes if code.startswith("cjk_"))
    assert not added, f"理由码表里新增了以 cjk_ 开头的码: {added}"

    contract = (root / "contracts" / "qdrant-recall-v1.md").read_text(encoding="utf-8")
    assert "docs/retrieval-health-codes.json" in contract, (
        "合同没有把 docs/retrieval-health-codes.json 指为码表衍生文件，"
        "本测试读的可能不是合同的理由码表"
    )
    named = sorted(set(re.findall(r"`(cjk_[A-Za-z0-9_.:-]+)`", contract)))
    assert not named, f"合同正文里出现了以 cjk_ 开头的理由码: {named}"


# --------------------------------------------------------------------------- #
# Scenario: 准入跳过不掩盖其他理由码 (the `semantic_empty` half)
# --------------------------------------------------------------------------- #
@pytest.mark.skip(
    reason=(
        "Q15（design「minimax r3 验收 REJECT 的裁定」）：没有 embedder 时 semantic_empty "
        "无法从公开入口构造，由开发单测覆盖；本套件用可达的理由码验证同一实质"
        "（test_an_admission_skip_does_not_mask_the_other_reason_codes）。"
    )
)
def test_an_admission_skip_does_not_mask_semantic_empty(golden_vault: Path) -> None:
    """Requirement: 跳过码只出现在 errors
    Scenario: 准入跳过不掩盖其他理由码 (the half the scenario names)

    GIVEN 设置为 bm25，测试钩子让准入判定整体抛出异常，且请求本身会产生 semantic_empty
    WHEN 调用 memory_search
    THEN errors 含 cjk_short_scoring_skipped:admission
    AND retrieval_health 与去掉钩子、设为 off 时相同，仍含 semantic_empty，不含 source_error

    Skipped on purpose: the acceptance environment has no embedder, so the
    semantic side answers `semantic_unavailable` on both refs and
    `semantic_empty` cannot be produced from the public surface.  The
    substance of the scenario (a skip neither masks another reason code nor
    derives `source_error`) is asserted with the reachable reason codes in
    `test_an_admission_skip_does_not_mask_the_other_reason_codes`.
    """
    raise AssertionError("此测试按 Q15 标注跳过；若它被执行，说明 skip 标记被移除了")
