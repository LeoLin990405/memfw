"""M22 -- the unified embedder fingerprint (black-box acceptance).

What is under test
------------------
Data architecture step 6 (0.8.0): one embedder fingerprint for everybody --
``sha256(model|version|dimension|query_instr|doc_instr)`` -- a check that
refuses to answer when the query side and the collection side disagree, and
the default-off switches that keep the old behaviour unchanged.

The whole basis (no implementation source is read)
--------------------------------------------------
* ``contracts/catalog-v1.md`` section 7, lines 210-213 -- the fingerprint
  formula, ``check_embedder`` and the ``embedder_mismatch`` reason code.
* ``contracts/qdrant-recall-v1.md`` section 2, lines 26-29 -- the default-off
  switches and their default values; section 5, lines 166-176 --
  ``unified_embedder_fingerprint``, ``check_embedder_fingerprint`` and the
  version-aware embedder fingerprint.
* ``contracts/remote-recall-v1.md`` section 4.2, lines 162-188 -- the same
  5-field formula and the remote identity check.

Discipline
----------
Black box: every observation goes through a published package surface.  No
implementation source file is read to decide what is asserted, nothing is
downloaded, no model is loaded, no real vault is read.

A missing entry point is a *result*, not a reason to stay silent: the shared
helpers ``require_module`` / ``require_attr`` fail the test with a readable
reason instead of skipping it.

Where the contract does not fix something, the test says so: those cases are
marked ``xfail(strict=False)`` or ``skip`` and the reason names the contract
line that is missing.

A known divergence, measured rather than hidden
-----------------------------------------------
``catalog-v1.md:212-213`` says ``check_embedder`` returns ``embedder_mismatch``
"when the fingerprints differ, otherwise None" -- so two *equal* fingerprints
(including two empty ones) give ``None``.  ``qdrant-recall-v1.md:172`` says
``check_embedder_fingerprint`` returns ``None`` "if and only if both are
non-empty strings and equal", so an empty side is a mismatch.  The two
contracts disagree about the empty case; both behaviours are asserted
separately and the divergence is asserted on its own
(``test_the_two_check_helpers_disagree_about_two_empty_fingerprints``).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

import pytest
from conftest import require_attr, require_module

# ---------------------------------------------------------------------------
# contract literals
# ---------------------------------------------------------------------------

#: 64 lowercase hexadecimal characters: the shape every fingerprint field has
#: (catalog-v1.md:77, :211; qdrant-recall-v1.md:171; remote-recall-v1.md:180).
HEX64_RE = re.compile(r"\A[0-9a-f]{64}\Z")

#: The one reason code the contracts name for a fingerprint disagreement
#: (catalog-v1.md:212-213; qdrant-recall-v1.md:66, :100, :113;
#: remote-recall-v1.md:182, :197).
MISMATCH_CODE = "embedder_mismatch"

#: A few identities whose fingerprints are computed independently here.
IDENTITIES = (
    ("m", "v", 1024, "q", "d"),
    ("model-a", "", 768, "", ""),
    ("bge-m3", "2024-05", 1024, "Represent this sentence", "Represent this passage"),
    ("多语言模型", "v2", 1536, "查询指令", "文档指令"),
    ("m", "v", 1024, "q", "d "),
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def expected_fingerprint(
    model: str, version: str, dimension: int, query_instr: str, doc_instr: str
) -> str:
    """The formula the contracts spell out, computed independently here.

    catalog-v1.md:210-211 -- "sha256(model|version|dimension|query_instr|doc_instr)"
    using UTF-8 and lowercase hex.  qdrant-recall-v1.md:171 writes the marker
    literally as ``f"{model}|{version}|{dimension}|{query_instruction}|{document_instruction}"``
    and remote-recall-v1.md:174 does the same.
    """
    marker = f"{model}|{version}|{dimension}|{query_instr}|{doc_instr}"
    return hashlib.sha256(marker.encode("utf-8")).hexdigest()


def contract_package() -> Any:
    """The M17 value contract package ``memfw-catalog-contract``."""
    return require_module(
        "memfw_catalog_contract",
        why="catalog-v1.md:210-213 要求 memfw_catalog_contract 提供 "
        "embedder_fingerprint 与 check_embedder",
    )


def contract_fingerprint() -> Any:
    """``memfw_catalog_contract.embedder_fingerprint`` (catalog-v1.md:210)."""
    return require_attr(
        contract_package(),
        "embedder_fingerprint",
        why="catalog-v1.md:210 规定 embedder_fingerprint(model, version, dimension, "
        "query_instr, doc_instr) 是统一指纹公式",
    )


def contract_check() -> Any:
    """``memfw_catalog_contract.check_embedder`` (catalog-v1.md:212)."""
    return require_attr(
        contract_package(),
        "check_embedder",
        why="catalog-v1.md:212 规定 check_embedder(query, collection) 在指纹不一致时"
        "返回 embedder_mismatch",
    )


def qdrant_package() -> Any:
    """The Qdrant recall adapter package."""
    return require_module(
        "memfw_adapter_qdrant",
        why="qdrant-recall-v1.md:170-172 要求 memfw_adapter_qdrant 提供 "
        "unified_embedder_fingerprint 与 check_embedder_fingerprint",
    )


def qdrant_helper(name: str) -> Any:
    """One of the two Qdrant fingerprint helpers.

    qdrant-recall-v1.md:170 says the helpers live in ``memfw_adapter_qdrant.embed``
    and are re-exported by the package root, so either spelling is accepted and
    anything else is a failure.
    """
    package = qdrant_package()
    value = getattr(package, name, None)
    if value is None:
        embed = require_module(
            "memfw_adapter_qdrant.embed",
            why=f"qdrant-recall-v1.md:170 说 {name} 定义在 memfw_adapter_qdrant.embed",
        )
        value = require_attr(
            embed,
            name,
            why=f"qdrant-recall-v1.md:171-172 要求 {name} 存在",
        )
    return value


def qdrant_settings_class() -> Any:
    """The Qdrant adapter's ``Settings`` (qdrant-recall-v1.md:26-28)."""
    package = qdrant_package()
    value = getattr(package, "Settings", None)
    if value is None:
        provider = require_module(
            "memfw_adapter_qdrant.provider",
            why="qdrant-recall-v1.md:26-28 说 Settings 带着三个默认关闭的开关",
        )
        value = require_attr(
            provider,
            "Settings",
            why="qdrant-recall-v1.md:26-28 说 Settings 带着三个默认关闭的开关",
        )
    return value


def settings_instance(tmp_path: Any) -> Any:
    """A ``Settings`` built with only the arguments the contract requires."""
    settings_class = qdrant_settings_class()
    try:
        return settings_class(vault=tmp_path)
    except TypeError as exc:
        pytest.fail(f"Settings(vault=...) 构造失败：{exc}")


def settings_field(instance: Any, name: str, *, why: str) -> Any:
    """Read one field off a ``Settings`` instance.

    ``require_attr`` formats its message with ``module.__name__``, which a
    dataclass instance does not have, so the missing-field case is reported
    here instead -- with the same "fail, never skip" discipline.
    """
    if not hasattr(instance, name):
        pytest.fail(f"Settings 上没有 {name}：{why}")
    return getattr(instance, name)


def env_embedder_class() -> Any:
    """``memfw_adapter_qdrant.embed.EnvEmbedder`` (qdrant-recall-v1.md:29, :173)."""
    embed = require_module(
        "memfw_adapter_qdrant.embed",
        why="qdrant-recall-v1.md:29 与 :173 规定 EnvEmbedder / embedder_from_env "
        "的 model_version 与 MEMFW_EMBEDDING_VERSION",
    )
    return require_attr(
        embed,
        "EnvEmbedder",
        why="qdrant-recall-v1.md:29 与 :173 规定 EnvEmbedder 的 model_version",
    )


def env_embedder_from(environ: dict[str, str]) -> Any:
    """``embedder_from_env`` with a controlled environment."""
    embed = require_module(
        "memfw_adapter_qdrant.embed",
        why="qdrant-recall-v1.md:29 与 :173 规定 embedder_from_env 读取 "
        "MEMFW_EMBEDDING_VERSION",
    )
    factory = require_attr(
        embed,
        "embedder_from_env",
        why="qdrant-recall-v1.md:173 规定 embedder_from_env(..., model_version=None) "
        "读取环境变量 MEMFW_EMBEDDING_VERSION",
    )
    result = factory(environ)
    if result is None:
        pytest.fail(
            "embedder_from_env 在这个环境里返回了 None，无法观察 model_version；"
            f"传入的环境是 {sorted(environ)}"
        )
    return result


#: The environment an embedder needs to be constructed.  ``MEMFW_EMBEDDING_URL``
#: is named in remote-recall-v1.md:156; the model and dimension knobs are the
#: product's existing ones.
EMBEDDER_ENV = {
    "MEMFW_EMBEDDING_URL": "http://127.0.0.1:9/embed",
    "MEMFW_EMBEDDING_MODEL": "acceptance-model",
    "MEMFW_EMBEDDING_DIM": "8",
}


# ---------------------------------------------------------------------------
# 1. the formula
# ---------------------------------------------------------------------------


def test_contract_fingerprint_is_the_formula_the_contract_writes() -> None:
    """catalog-v1.md:210-213 -- the contract package computes the 5-field hash.

    The expected value is computed here from the contract's own words, so the
    test fails if the implementation hashes something else (a different field
    order, a different separator, a truncated digest, ...).
    """
    fingerprint = contract_fingerprint()
    for model, version, dimension, query_instr, doc_instr in IDENTITIES:
        actual = fingerprint(model, version, dimension, query_instr, doc_instr)
        assert actual == expected_fingerprint(
            model, version, dimension, query_instr, doc_instr
        ), (
            f"embedder_fingerprint({model!r}, {version!r}, {dimension!r}, "
            f"{query_instr!r}, {doc_instr!r}) 不是契约写的 sha256("
            f"model|version|dimension|query_instr|doc_instr)"
        )


@pytest.mark.parametrize(
    ("model", "version", "dimension", "query_instr", "doc_instr"), IDENTITIES
)
def test_contract_fingerprint_is_64_lowercase_hex(
    model: str, version: str, dimension: int, query_instr: str, doc_instr: str
) -> None:
    """catalog-v1.md:211 -- "using UTF-8 and lowercase hex".

    catalog-v1.md:77 fixes the same shape for every metadata hash field.
    """
    fingerprint = contract_fingerprint()
    value = fingerprint(model, version, dimension, query_instr, doc_instr)
    assert HEX64_RE.match(value), f"指纹不是 64 位小写十六进制：{value!r}"


def test_contract_fingerprint_separates_different_identities() -> None:
    """catalog-v1.md:210-211 -- the formula must depend on every field.

    A constant or a truncated implementation would collapse these to one
    value; the contract's formula cannot.
    """
    fingerprint = contract_fingerprint()
    values = {
        fingerprint(model, version, dimension, query_instr, doc_instr)
        for model, version, dimension, query_instr, doc_instr in IDENTITIES
    }
    assert len(values) == len(IDENTITIES), (
        f"{len(IDENTITIES)} 组输入只得到 {len(values)} 个不同的指纹，公式没有用上每个字段"
    )


@pytest.mark.xfail(
    strict=False,
    reason=(
        "catalog-v1.md:210 把签名写成 embedder_fingerprint(model, version, dimension, "
        "query_instr, doc_instr)，没有说 query_instr / doc_instr 有没有默认值；"
        "remote-recall-v1.md:167-173 只为另一个包的 unified_embedder_fingerprint "
        "规定了默认值 = ''"
    ),
)
def test_contract_fingerprint_defaults_to_empty_instructions() -> None:
    """The 3-argument call is only defined if the defaults exist.

    remote-recall-v1.md:167-176 and qdrant-recall-v1.md:171 do fix the
    defaults for the two helper functions of the other packages; this test
    records the same shape for the contract package without pretending the
    contract fixes it.
    """
    fingerprint = contract_fingerprint()
    assert fingerprint("m", "v", 1024) == expected_fingerprint("m", "v", 1024, "", "")


def test_qdrant_unified_fingerprint_is_the_formula_the_contract_writes() -> None:
    """qdrant-recall-v1.md:171 -- the adapter's helper computes the same hash.

    qdrant-recall-v1.md:171 spells the marker out literally; remote-recall-v1.md:166-176
    writes the same function with the same body.
    """
    unified = qdrant_helper("unified_embedder_fingerprint")
    for model, version, dimension, query_instr, doc_instr in IDENTITIES:
        actual = unified(model, version, dimension, query_instr, doc_instr)
        assert actual == expected_fingerprint(
            model, version, dimension, query_instr, doc_instr
        ), (
            f"unified_embedder_fingerprint({model!r}, {version!r}, {dimension!r}, "
            f"{query_instr!r}, {doc_instr!r}) 不是契约写的 sha256("
            f"model|version|dimension|query_instruction|document_instruction)"
        )


def test_qdrant_unified_fingerprint_takes_the_documented_keyword_names() -> None:
    """qdrant-recall-v1.md:171 -- the parameter names are part of the contract.

    A caller that writes ``query_instruction=`` / ``document_instruction=``
    must work, because the contract names exactly those keywords.
    """
    unified = qdrant_helper("unified_embedder_fingerprint")
    value = unified(
        model="m",
        version="v",
        dimension=1024,
        query_instruction="q",
        document_instruction="d",
    )
    assert value == expected_fingerprint("m", "v", 1024, "q", "d")


def test_the_two_packages_compute_the_same_fingerprint() -> None:
    """One formula, two packages -- catalog-v1.md:210, qdrant-recall-v1.md:171.

    remote-recall-v1.md:164-176 says the formula is *the* unified one, so the
    two helpers must not drift apart.  This is the check that catches a copy
    that was edited on one side only.
    """
    contract = contract_fingerprint()
    unified = qdrant_helper("unified_embedder_fingerprint")
    for model, version, dimension, query_instr, doc_instr in IDENTITIES:
        assert contract(model, version, dimension, query_instr, doc_instr) == unified(
            model, version, dimension, query_instr, doc_instr
        ), (
            "两个包的指纹公式不一致："
            f"memfw_catalog_contract 与 memfw_adapter_qdrant 对 "
            f"({model!r}, {version!r}, {dimension!r}, {query_instr!r}, {doc_instr!r}) "
            "算出不同的值"
        )


# ---------------------------------------------------------------------------
# 2. the two checkers
# ---------------------------------------------------------------------------


def test_contract_check_embedder_returns_none_for_equal_fingerprints() -> None:
    """catalog-v1.md:212-213 -- "otherwise None"."""
    check = contract_check()
    value = expected_fingerprint("m", "v", 1024, "q", "d")
    assert check(value, value) is None


def test_contract_check_embedder_returns_embedder_mismatch_when_they_differ() -> None:
    """catalog-v1.md:212-213 -- the reason code is the literal ``embedder_mismatch``."""
    check = contract_check()
    left = expected_fingerprint("m", "v", 1024, "q", "d")
    right = expected_fingerprint("m", "v", 1024, "q", "other")
    assert check(left, right) == MISMATCH_CODE
    # An empty side differs from a non-empty fingerprint, so it is a mismatch
    # too.  Measured on the contract package: ("", "") is the only cell where
    # the two packages disagree (see
    # ``test_the_two_check_helpers_disagree_about_two_empty_fingerprints``).
    assert check(left, "") == MISMATCH_CODE
    assert check("", right) == MISMATCH_CODE


def test_contract_check_embedder_treats_two_empty_fingerprints_as_equal() -> None:
    """catalog-v1.md:212-213 -- the rule is "when the fingerprints differ".

    Two empty strings do not differ, so the contract's rule gives ``None``.
    This is the reading that conflicts with qdrant-recall-v1.md:172; the
    divergence is asserted in
    ``test_the_two_check_helpers_disagree_about_two_empty_fingerprints``.
    """
    check = contract_check()
    assert check("", "") is None


def test_qdrant_check_embedder_fingerprint_returns_none_for_equal_fingerprints() -> None:
    """qdrant-recall-v1.md:172 -- "if and only if both are non-empty and equal"."""
    check = qdrant_helper("check_embedder_fingerprint")
    value = expected_fingerprint("m", "v", 1024, "q", "d")
    assert check(value, value) is None


def test_qdrant_check_embedder_fingerprint_returns_mismatch_when_they_differ() -> None:
    """qdrant-recall-v1.md:172 -- a difference is an ``embedder_mismatch``."""
    check = qdrant_helper("check_embedder_fingerprint")
    left = expected_fingerprint("m", "v", 1024, "q", "d")
    right = expected_fingerprint("m", "v", 1024, "q", "other")
    assert check(left, right) == MISMATCH_CODE


@pytest.mark.parametrize(
    ("actual", "expected"),
    [
        ("", expected_fingerprint("m", "v", 1024, "q", "d")),
        (expected_fingerprint("m", "v", 1024, "q", "d"), ""),
        ("", ""),
    ],
)
def test_qdrant_check_embedder_fingerprint_treats_an_empty_side_as_a_mismatch(
    actual: str, expected: str
) -> None:
    """qdrant-recall-v1.md:172 -- an empty side is a mismatch, never ``None``.

    This is the rule that conflicts with catalog-v1.md:212-213 (see the module
    docstring).
    """
    check = qdrant_helper("check_embedder_fingerprint")
    assert check(actual, expected) == MISMATCH_CODE


@pytest.mark.xfail(
    strict=False,
    reason=(
        "两个包从未共存于同一个 ref，本条在当前任何 ref 上都无法判定："
        "契约包 memfw_catalog_contract 只在 kimi/catalog* 上存在，"
        "而带 check_embedder_fingerprint 的 qdrant 适配器只在 gemini/qdrant 上存在"
        "（实测：kimi/catalog* 的 memfw_adapter_qdrant.embed 里没有这个助手，"
        "gemini/qdrant 上没有 memfw_catalog_contract）。"
        "等两者合到同一分支，本条就能真正判定"
    ),
)
def test_the_two_check_helpers_disagree_about_two_empty_fingerprints() -> None:
    """The two contracts do not say the same thing -- measured, not assumed.

    * catalog-v1.md:212-213: mismatch "when the fingerprints differ,
      otherwise None"  -> two empty strings are equal -> ``None``.
    * qdrant-recall-v1.md:172: ``None`` only "if and only if both are non-empty
      strings and equal" -> an empty side -> ``embedder_mismatch``.

    The contract texts are inconsistent; this test records which behaviour each
    package actually has, so that the divergence is visible instead of hidden
    behind one of the two readings.

    Measured (both packages, one branch each): ``check_embedder("", "")`` is
    ``None`` and ``check_embedder_fingerprint("", "")`` is
    ``embedder_mismatch``; the other three cells (``("", "x")``, ``("x", "")``,
    ``("x", "x")``) agree between the two.  The two helpers cannot be compared
    on one ref today, so this is an ``xfail`` until they meet.
    """
    contract_result = contract_check()("", "")
    qdrant_result = qdrant_helper("check_embedder_fingerprint")("", "")
    assert contract_result is None, (
        f"catalog-v1.md:212-213 读作「不一致才返回 embedder_mismatch」，"
        f"两个空串应当相等，实际得到 {contract_result!r}"
    )
    assert qdrant_result == MISMATCH_CODE, (
        f"qdrant-recall-v1.md:172 读作「两边都非空且相等才返回 None」，"
        f"空串应当是 embedder_mismatch，实际得到 {qdrant_result!r}"
    )
    assert contract_result != qdrant_result, (
        "两份契约在空串上的读法不同，但两个实现现在给出同一个结果；"
        "契约需要裁定哪一个是对的"
    )


# ---------------------------------------------------------------------------
# 3. the default-off switches
# ---------------------------------------------------------------------------


def test_settings_verify_embedder_fingerprint_defaults_to_false(tmp_path: Any) -> None:
    """qdrant-recall-v1.md:26 -- the switch is off by default.

    "默认行为: 保持旧默认：不检查 expected_embedder_fingerprint、集合向量维度或
    must_not scroll".  The switch must therefore be ``False`` on a fresh
    ``Settings``.
    """
    instance = settings_instance(tmp_path)
    value = settings_field(
        instance,
        "verify_embedder_fingerprint",
        why="qdrant-recall-v1.md:26 规定 Settings.verify_embedder_fingerprint "
        "默认 False",
    )
    assert value is False, f"verify_embedder_fingerprint 默认值是 {value!r}，契约要求 False"


def test_settings_expected_embedder_fingerprint_defaults_to_empty(tmp_path: Any) -> None:
    """qdrant-recall-v1.md:27 -- an empty expected fingerprint triggers nothing."""
    instance = settings_instance(tmp_path)
    value = settings_field(
        instance,
        "expected_embedder_fingerprint",
        why="qdrant-recall-v1.md:27 规定 Settings.expected_embedder_fingerprint "
        "默认空串",
    )
    assert value == "", f"expected_embedder_fingerprint 默认值是 {value!r}，契约要求空串"


def test_settings_embedder_version_defaults_to_empty(tmp_path: Any) -> None:
    """qdrant-recall-v1.md:28 -- ``embedder_version`` defaults to the empty string.

    The same line says the default keeps the old 4-field 16-hex fingerprint; the
    *value* of that old formula is not pinned by the contract texts (see
    ``test_the_default_embedder_fingerprint_is_still_the_old_formula``), so only
    the empty default is asserted here.
    """
    instance = settings_instance(tmp_path)
    value = settings_field(
        instance,
        "embedder_version",
        why="qdrant-recall-v1.md:28 规定 Settings.embedder_version 默认空串",
    )
    assert value == "", f"embedder_version 默认值是 {value!r}，契约要求空串"


def test_the_embedder_version_is_empty_when_the_env_var_is_unset() -> None:
    """qdrant-recall-v1.md:29 and :173 -- "unset means empty".

    ``MEMFW_EMBEDDING_VERSION`` is the only environment variable the contract
    names here, so the assertion is made through the public factory with a
    controlled environment instead of the process environment.
    """
    environ = dict(EMBEDDER_ENV)
    assert "MEMFW_EMBEDDING_VERSION" not in environ
    embedder = env_embedder_from(environ)
    value = getattr(embedder, "model_version", None)
    assert value == "", (
        f"MEMFW_EMBEDDING_VERSION 未设置时 model_version 应当是空串，实际是 {value!r}"
    )


def test_an_empty_model_version_and_an_absent_one_hash_the_same() -> None:
    """qdrant-recall-v1.md:29, :173, :174 -- "unset" and "empty" are one state.

    This is the *relative* form of the old-formula requirement: it never pins
    the value of the old 4-field formula (which the contract texts describe
    inconsistently -- qdrant-recall-v1.md:168 and :29 disagree about the
    instructions), it only pins that "no version" means "empty version".
    """
    embedder_class = env_embedder_class()
    without = embedder_class(
        endpoint=EMBEDDER_ENV["MEMFW_EMBEDDING_URL"],
        model=EMBEDDER_ENV["MEMFW_EMBEDDING_MODEL"],
        dimension=8,
    )
    with_empty = embedder_class(
        endpoint=EMBEDDER_ENV["MEMFW_EMBEDDING_URL"],
        model=EMBEDDER_ENV["MEMFW_EMBEDDING_MODEL"],
        dimension=8,
        model_version="",
    )
    assert without.fingerprint == with_empty.fingerprint


def test_a_non_empty_model_version_changes_the_embedder_fingerprint() -> None:
    """qdrant-recall-v1.md:175 -- a non-empty version takes part in the hash.

    The contract writes the old formula with the version in it; the test only
    asserts the *effect* the contract states, never the old formula's value.
    """
    embedder_class = env_embedder_class()
    plain = embedder_class(
        endpoint=EMBEDDER_ENV["MEMFW_EMBEDDING_URL"],
        model=EMBEDDER_ENV["MEMFW_EMBEDDING_MODEL"],
        dimension=8,
    )
    versioned = embedder_class(
        endpoint=EMBEDDER_ENV["MEMFW_EMBEDDING_URL"],
        model=EMBEDDER_ENV["MEMFW_EMBEDDING_MODEL"],
        dimension=8,
        model_version="v9",
    )
    assert plain.fingerprint != versioned.fingerprint


def test_the_default_embedder_fingerprint_is_one_of_the_two_known_formulas() -> None:
    """The default is one of the two formulas the contracts name.

    Which one the default is, the contracts do not decide:

    * qdrant-recall-v1.md:28 and :171 keep the **old** 4-field 16-hex
      fingerprint as the default, "until the one-off re-embedding migration
      window planned for 0.8.0" (:171, :176);
    * :166-176 records that the **unified** 5-field formula is the design's
      specification (remote-recall-v1.md:166-176 says the same).

    So the test asserts only that the default is one of the two -- a
    constant, a truncated digest or an unrelated hash fails, but the choice
    between the two formulas is not this suite's to make.  (The old formula is
    ``sha256(f"{model}|{dimension}|{q}|{d}")[:16]`` with the empty
    instructions, the unified one is the 64-hex 5-field hash.)
    """
    embedder_class = env_embedder_class()
    unified = qdrant_helper("unified_embedder_fingerprint")
    embedder = embedder_class(
        endpoint=EMBEDDER_ENV["MEMFW_EMBEDDING_URL"],
        model=EMBEDDER_ENV["MEMFW_EMBEDDING_MODEL"],
        dimension=8,
    )
    model = EMBEDDER_ENV["MEMFW_EMBEDDING_MODEL"]
    dimension = 8
    old_marker = f"{model}|{dimension}||"
    old_formula = hashlib.sha256(old_marker.encode("utf-8")).hexdigest()[:16]
    unified_formula = unified(model, "", dimension, "", "")
    assert embedder.fingerprint in {old_formula, unified_formula}, (
        "默认指纹既不是旧公式（qdrant-recall-v1.md:28 / :171，"
        f"{old_formula}），也不是统一公式（remote-recall-v1.md:166-176，"
        f"{unified_formula}），实际是 {embedder.fingerprint}"
    )


# ---------------------------------------------------------------------------
# 4. what the contracts do not fix
# ---------------------------------------------------------------------------


def test_the_qdrant_collection_name_carries_the_fingerprint() -> None:
    """The collection name is not pinned by any contract.

    design draft :177 ("换模型 = 新建一个集合（集合名带指纹）") and :206 ("按嵌入指纹建集合")
    require the *behaviour*, but no contract fixes the spelling: not the prefix,
    not the separator, not the truncation.  A Qdrant collection name is limited
    to ``^[A-Za-z0-9_-]{1,64}$`` (Qdrant's own rule), so the full 64-character
    hex digest of remote-recall-v1.md:175 cannot be the whole name and the
    contract has to say what is left of it.  Until it does, there is nothing
    this test could compare against.
    """
    pytest.skip(
        "契约没有规定集合名的拼法（design draft :177/:206 只要求带指纹；"
        "Qdrant 集合名 ^[A-Za-z0-9_-]{1,64}$ 放不下 64 位完整指纹，"
        "qdrant-recall-v1.md 也没有写前缀、分隔符或截断规则）"
    )


def test_the_qdrant_payload_carries_the_object_kind() -> None:
    """The payload field name is not pinned by any contract.

    design draft :206 ("种类放在载荷里用过滤区分") and the task book 10:15
    ("种类放进载荷用过滤区分") require the behaviour, but no contract names the
    field.  qdrant-recall-v1.md:79-86 shows the payload shape for the
    ``vault`` and ``embedder`` keys only.
    """
    pytest.skip(
        "契约没有规定载荷里承载种类的字段名（design draft :206 与任务书 10:15 只说"
        "「放进载荷」；qdrant-recall-v1.md:79-86 只固定了 vault 与 embedder 两个键）"
    )


def test_a_fingerprint_mismatch_is_reported_as_embedder_mismatch() -> None:
    """The *shape* of the mismatch report is not decided.

    Three shapes are in the contracts at once: a reason code string
    (catalog-v1.md:212-213), ``Availability.missing("embedder_mismatch")``
    (qdrant-recall-v1.md:66) and
    ``ProviderUnavailable("embedder_mismatch", code="embedder_mismatch")``
    (qdrant-recall-v1.md:100, :113).  They live at different layers, but no
    contract says which one the unified check must produce, so a test would
    have to pick one of them and be wrong twice out of three.
    """
    pytest.skip(
        "embedder_mismatch 的形状没有裁决：返回字符串（catalog-v1.md:212-213）、"
        "Availability.missing（qdrant-recall-v1.md:66）、"
        "ProviderUnavailable（qdrant-recall-v1.md:100, :113）三种并存，"
        "M22 用哪一种契约没有写"
    )
