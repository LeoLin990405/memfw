"""Gap tests for M22 (embedder fingerprint) and M23 (placement), CONVENTIONS §6.1.

Why this file exists
--------------------
``test_embedder_fingerprint.py`` and ``test_placement.py`` were written before
``contracts/embedder-fingerprint-v1.md`` and ``contracts/placement-v1.md`` were
fixed.  Walking those two files through CONVENTIONS §6.1 leaves these gaps,
which this file closes (the existing files are not touched):

* recall level: a fingerprint mismatch must give **zero results** and must stop
  before the query is embedded -- the old suite only looks at the return value
  of the pure check helpers;
* every fingerprint-bearing input (configured collection, model version,
  query / document instruction, both sides of ``check_embedder``, both
  ``embedder_fingerprint`` string fields) with null / empty / blank /
  non-string values and with the key absent;
* every switch value (unset, ``""``, blank, ``"0"``, ``"false"``, ``"1"`` and
  the undefined spellings) of ``MEMFW_CATALOG_EMBEDDER_QDRANT`` and
  ``MEMFW_CATALOG_PLACEMENT``, plus both placement threshold variables;
* the placement rules the contract now fixes: summary shape, candidate links
  excluded, tombstones excluded, missing database, read-only reads,
  ``retrieval_health`` shadow row only, Runtime search unchanged.

Basis (and nothing else)
------------------------
``contracts/embedder-fingerprint-v1.md``, ``contracts/placement-v1.md``,
``contracts/catalog-v1.md`` §7, ``contracts/catalog-store-v1.md`` §3.2/§6/§9,
``contracts/qdrant-recall-v1.md`` §3.1/§3.4/§3.6, ``contracts/recall-kernel-v1.md``
§2/§5, ``contracts/remote-recall-v1.md`` §4.2.  Line numbers are cited in every
docstring.  No implementation source was read; constructor and method
signatures were only taken from ``inspect.signature`` / CLI ``--help``.

Where a contract does not decide a case the test either asserts a weak
property the contract does support ("refuses readably or fails closed, never
crashes with an unrelated exception, never embeds") or is an
``xfail(strict=False)`` whose reason names the missing contract line.

Every import of a product package happens inside the test through
``require_module`` so a ref that lacks the feature fails each test with a
readable reason instead of a collection error.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from v08_support import require_attr, require_module

# ---------------------------------------------------------------------------
# contract literals
# ---------------------------------------------------------------------------

#: embedder-fingerprint-v1.md:38 / catalog-v1.md:212 -- the one reason code.
MISMATCH = "embedder_mismatch"

#: embedder-fingerprint-v1.md:18 -- the Qdrant projection switch.
QDRANT_SWITCH = "MEMFW_CATALOG_EMBEDDER_QDRANT"

#: embedder-fingerprint-v1.md:24-25 -- the three new identity fields.
VERSION_ENV = "MEMFW_EMBEDDING_VERSION"
QUERY_INSTR_ENV = "MEMFW_EMBEDDING_QUERY_INSTRUCTION"
DOC_INSTR_ENV = "MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION"

#: placement-v1.md:13, :28-29.
PLACEMENT_SWITCH = "MEMFW_CATALOG_PLACEMENT"
DEGREE_ENV = "MEMFW_CATALOG_PLACEMENT_EXPLAINS_DEGREE"
TARGETS_ENV = "MEMFW_CATALOG_PLACEMENT_EXPLAINS_TARGETS"

#: placement-v1.md:38-48 -- the four classes; :51 -- the schema literal.
CLASSES = ("catalog", "metacognitive", "ordinary", "unclassified")
PLACEMENT_SCHEMA = "catalog-placement/1"

#: The synthetic embedder identity used by every recall-level test.
MODEL = "acceptance-model"
DIM = 8

#: Exceptions that count as a readable refusal of a malformed argument.  An
#: AttributeError / KeyError / IndexError / AssertionError is a crash, not a
#: refusal.
REFUSALS: tuple[type[BaseException], ...] = (TypeError, ValueError)


def formula(model: str, version: str, dimension: Any, q: str, d: str) -> str:
    """embedder-fingerprint-v1.md:8-10 / catalog-v1.md:210-211, computed here."""
    return hashlib.sha256(f"{model}|{version}|{dimension}|{q}|{d}".encode()).hexdigest()


GOOD_FP = formula(MODEL, "", DIM, "", "")
OTHER_FP = formula("another-model", "", DIM, "", "")


def _clean_memfw_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove every inherited ``MEMFW_*`` variable so each arm starts unset."""
    for name in list(os.environ):
        if name.startswith("MEMFW_"):
            monkeypatch.delenv(name, raising=False)


# ===========================================================================
# PART A -- embedder fingerprint
# ===========================================================================

# ---------------------------------------------------------------------------
# A.1 the pure helpers: both sides of check_embedder, the formula's strings
# ---------------------------------------------------------------------------


def _contract_check() -> Callable[[Any, Any], Any]:
    package = require_module(
        "memfw_catalog_contract",
        why="catalog-v1.md:212 / embedder-fingerprint-v1.md:3-4 要求 check_embedder",
    )
    return require_attr(
        package,
        "check_embedder",
        why="catalog-v1.md:212-213 规定 check_embedder(query, collection)",
    )


def _contract_fingerprint() -> Callable[..., Any]:
    package = require_module(
        "memfw_catalog_contract",
        why="embedder-fingerprint-v1.md:8-10 说契约包是唯一实现",
    )
    return require_attr(
        package,
        "embedder_fingerprint",
        why="embedder-fingerprint-v1.md:8-10 / catalog-v1.md:210",
    )


@pytest.mark.parametrize(
    ("query", "collection"),
    [
        pytest.param(None, GOOD_FP, id="query-None"),
        pytest.param(GOOD_FP, None, id="collection-None"),
        pytest.param(123, GOOD_FP, id="query-int"),
        pytest.param(GOOD_FP, 123, id="collection-int"),
        pytest.param(GOOD_FP.encode(), GOOD_FP, id="query-bytes"),
        pytest.param(GOOD_FP, [GOOD_FP], id="collection-list"),
    ],
)
def test_check_embedder_fails_closed_on_a_missing_or_non_string_side(
    query: Any, collection: Any
) -> None:
    """embedder-fingerprint-v1.md:37-39 -- missing / malformed fails closed.

    catalog-v1.md:212-213: ``embedder_mismatch`` "when the fingerprints
    differ".  A non-string side never equals a 64-hex string, so the only
    contract-compatible outcomes are the reason code or a readable refusal
    (TypeError / ValueError).  ``None`` (= "they match") is forbidden.
    """
    check = _contract_check()
    try:
        result = check(query, collection)
    except REFUSALS:
        return
    assert result == MISMATCH, (
        f"check_embedder({query!r}, {collection!r}) 返回 {result!r}；"
        f"缺失/非字符串的一侧必须 fail closed 为 {MISMATCH!r}"
    )


@pytest.mark.parametrize(
    ("query", "collection"),
    [
        pytest.param(GOOD_FP, GOOD_FP + " ", id="trailing-space"),
        pytest.param(" " + GOOD_FP, GOOD_FP, id="leading-space"),
        pytest.param(GOOD_FP, GOOD_FP + "\n", id="trailing-newline"),
        pytest.param(GOOD_FP.upper(), GOOD_FP, id="uppercase-query"),
        pytest.param(GOOD_FP, GOOD_FP.upper(), id="uppercase-collection"),
        pytest.param(GOOD_FP, GOOD_FP[:16], id="truncated-legacy-length"),
        pytest.param(GOOD_FP, "   ", id="blank-collection"),
        pytest.param("\t", GOOD_FP, id="tab-query"),
    ],
)
def test_check_embedder_does_not_normalise_blank_padding_or_case(
    query: str, collection: str
) -> None:
    """catalog-v1.md:212-213 ("differ") + embedder-fingerprint-v1.md:8-9
    ("full lowercase hex") -- no strip, no case fold, no prefix match."""
    check = _contract_check()
    result = check(query, collection)
    assert result == MISMATCH, (
        f"check_embedder({query!r}, {collection!r}) 返回 {result!r}，"
        "两个字符串不相等，必须是 embedder_mismatch"
    )


@pytest.mark.xfail(
    strict=False,
    reason=(
        "契约冲突：catalog-v1.md:212-213 说「不一致才返回 embedder_mismatch，否则 None」"
        "（两个相同的空白/None 是「一致」），embedder-fingerprint-v1.md:37-39 说"
        "「missing / malformed fail closed」；没有一条契约裁定两侧都是同一个畸形值时"
        "check_embedder 该返回什么"
    ),
)
@pytest.mark.parametrize("value", [None, "   ", "\t"], ids=["None", "spaces", "tab"])
def test_check_embedder_two_identical_malformed_sides(value: Any) -> None:
    """Records the reading of embedder-fingerprint-v1.md:37-39 on equal junk."""
    check = _contract_check()
    try:
        result = check(value, value)
    except REFUSALS:
        return
    assert result == MISMATCH, f"check_embedder({value!r}, {value!r}) 返回 {result!r}"


@pytest.mark.parametrize(
    ("model", "version", "q", "d"),
    [
        pytest.param("", "", "", "", id="all-empty"),
        pytest.param("  ", "", "", "", id="blank-model"),
        pytest.param(MODEL, "  ", "", "", id="blank-version"),
        pytest.param(MODEL, "", " ", "", id="blank-query-instr"),
        pytest.param(MODEL, "", "", "\t", id="tab-doc-instr"),
        pytest.param(" " + MODEL + " ", "v1", "q", "d", id="padded-model"),
        pytest.param(unicodedata.normalize("NFD", "modèle"), "v", "q", "d", id="nfd-model"),
        pytest.param(unicodedata.normalize("NFC", "modèle"), "v", "q", "d", id="nfc-model"),
    ],
)
def test_embedder_fingerprint_hashes_edge_strings_literally(
    model: str, version: str, q: str, d: str
) -> None:
    """embedder-fingerprint-v1.md:8-10, catalog-v1.md:210-211.

    The formula is "sha256(model|version|dimension|query_instr|doc_instr)
    using UTF-8": no stripping, no Unicode normalisation is written, so blank
    and NFD inputs hash literally.
    """
    fingerprint = _contract_fingerprint()
    actual = fingerprint(model, version, DIM, q, d)
    expected = formula(model, version, DIM, q, d)
    assert actual == expected, (
        f"embedder_fingerprint({model!r}, {version!r}, {DIM}, {q!r}, {d!r}) = "
        f"{actual!r}；按契约逐字节计算的 marker 是 "
        f"{f'{model}|{version}|{DIM}|{q}|{d}'!r} -> {expected!r}"
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"model": None}, id="model-None"),
        pytest.param({"version": None}, id="version-None"),
        pytest.param({"model": 7}, id="model-int"),
        pytest.param({"query_instr": None}, id="query-instr-None"),
        pytest.param({"doc_instr": b"d"}, id="doc-instr-bytes"),
        pytest.param({"dimension": "8"}, id="dimension-str"),
        pytest.param({"dimension": None}, id="dimension-None"),
    ],
)
def test_embedder_fingerprint_non_string_fields_refuse_or_stay_64_hex(
    kwargs: dict[str, Any],
) -> None:
    """Weak property only: no contract defines non-string fields.

    catalog-v1.md:76-78 fixes the *shape* of every fingerprint value (64
    lowercase hex) so a returned value must have that shape; otherwise only a
    readable refusal is acceptable, never an unrelated crash.
    """
    fingerprint = _contract_fingerprint()
    args: dict[str, Any] = {
        "model": MODEL,
        "version": "",
        "dimension": DIM,
        "query_instr": "",
        "doc_instr": "",
    }
    args.update(kwargs)
    try:
        value = fingerprint(
            args["model"],
            args["version"],
            args["dimension"],
            args["query_instr"],
            args["doc_instr"],
        )
    except REFUSALS:
        return
    assert (
        isinstance(value, str)
        and len(value) == 64
        and value == value.lower()
        and all(c in "0123456789abcdef" for c in value)
    ), f"embedder_fingerprint(**{kwargs!r}) 返回了非 64 位小写十六进制：{value!r}"


# ---------------------------------------------------------------------------
# A.2 recall level: the Qdrant projection switch
# ---------------------------------------------------------------------------


def _init_vault(root: Path) -> Path:
    """A real vault made with the public ``memfw init`` (qdrant-recall-v1.md:62)."""
    proc = subprocess.run(
        [
            sys.executable,
            "-W",
            "ignore",
            "-c",
            "import sys; from memfw.cli import app; sys.exit(app())",
            "init",
            str(root),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        pytest.fail(f"`memfw init` 失败（退出码 {proc.returncode}）：{proc.stderr[-800:]}")
    return root


def _counting_embedder() -> Any:
    """An ``EnvEmbedder`` subclass that counts embed calls and never answers.

    Subclassing the published class keeps exactly the identity attributes the
    product reads (qdrant-recall-v1.md:29, :173).  ``embed`` raises
    ``RuntimeError``, which qdrant-recall-v1.md:104 maps to
    ``embedding_unreachable`` -- a different code from ``embedder_mismatch``.
    Nothing touches the network.
    """
    embed = require_module(
        "memfw_adapter_qdrant.embed",
        why="qdrant-recall-v1.md:29, :173 规定 EnvEmbedder",
    )
    base = require_attr(embed, "EnvEmbedder", why="qdrant-recall-v1.md:29, :173")

    class CountingEmbedder(base):  # type: ignore[misc, valid-type]
        def embed(self, *args: Any, **kwargs: Any) -> Any:  # noqa: D401
            self.calls.append((args, kwargs))
            raise RuntimeError("acceptance embedder never answers")

    instance = CountingEmbedder("http://127.0.0.1:9/embed", model=MODEL, dimension=DIM)
    instance.calls = []
    return instance


def _provider(vault: Path, collection: Any, embedder: Any) -> Any:
    package = require_module(
        "memfw_adapter_qdrant",
        why="embedder-fingerprint-v1.md:52-56 的 Qdrant 投影由 memfw_adapter_qdrant 提供",
    )
    settings_class = require_attr(package, "Settings", why="qdrant-recall-v1.md:24-28")
    provider_class = require_attr(package, "QdrantProvider", why="qdrant-recall-v1.md:59-115")
    kwargs: dict[str, Any] = {
        "vault": vault,
        "url": "http://127.0.0.1:9",
        "collection": collection,
    }
    import inspect

    if "collection_explicit" in inspect.signature(settings_class).parameters:
        # "a configured collection must match" (embedder-fingerprint-v1.md:55):
        # mark the collection as configured where the public Settings has a
        # field for it.
        kwargs["collection_explicit"] = True
    settings = settings_class(**kwargs)
    return provider_class(settings, embedder=embedder)


def _budget() -> Any:
    kernel = require_module(
        "memfw.recall.kernel", why="recall-kernel-v1.md:7 规定 memfw.recall.kernel"
    )
    return require_attr(kernel, "RecallBudget", why="qdrant-recall-v1.md:191 RecallBudget")(
        timeout_seconds=2.0
    )


def _search(provider: Any, *, tenant: Any = "") -> tuple[str, Any]:
    """``("result", hits)`` or ``("raised", exception)``."""
    try:
        hits = provider.search(
            "synthetic query", limit=5, budget=_budget(), tenant=tenant, as_of=None
        )
    except Exception as exc:  # noqa: BLE001 - classified by the caller
        return ("raised", exc)
    return ("result", hits)


def _code_of(exc: BaseException) -> str:
    """The stable reason: ``code`` (qdrant-recall-v1.md:38-46) or the message."""
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        return code
    return str(exc)


def _describe(outcome: tuple[str, Any], embedder: Any) -> str:
    kind, value = outcome
    if kind == "raised":
        return (
            f"抛出 {type(value).__name__}(code={getattr(value, 'code', None)!r}, "
            f"str={str(value)[:200]!r})；embed 调用次数 {len(embedder.calls)}"
        )
    return f"返回 {list(value)[:5]!r}；embed 调用次数 {len(embedder.calls)}"


def _assert_mismatch_before_embedding(outcome: tuple[str, Any], embedder: Any, what: str) -> None:
    """embedder-fingerprint-v1.md:36-40 -- fail closed, zero results, no embed."""
    kind, value = outcome
    assert kind == "raised", (
        f"{what}：契约要求 fail closed 为 {MISMATCH}（零结果、不是空成功，"
        f"embedder-fingerprint-v1.md:38-44），实际{_describe(outcome, embedder)}"
    )
    assert MISMATCH in _code_of(value), (
        f"{what}：应当以 {MISMATCH} 拒绝，实际{_describe(outcome, embedder)}"
    )
    assert embedder.calls == [], (
        f"{what}：比对必须发生在嵌入查询之前（embedder-fingerprint-v1.md:36-37），"
        f"实际{_describe(outcome, embedder)}"
    )


def _assert_not_mismatch(outcome: tuple[str, Any], embedder: Any, what: str) -> None:
    kind, value = outcome
    if kind == "raised":
        assert MISMATCH not in _code_of(value), (
            f"{what}：指纹一致 / 开关关闭时不应当报 {MISMATCH}，实际{_describe(outcome, embedder)}"
        )


def test_qdrant_mismatch_returns_zero_results_through_the_recall_kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """embedder-fingerprint-v1.md:36-44 at the recall layer.

    The provider is driven through the public ``RecallKernel.search``
    (recall-kernel-v1.md:7, :23-37).  Expected: no hits, ``found`` false,
    ``partial`` true, a ``scope`` row for the source that is ``unavailable``
    (recall-kernel-v1.md:83, :105-107), and the query was never embedded.
    The row's reason must be ``embedder_mismatch`` when the existing error
    channel can carry it -- i.e. when ``ProviderUnavailable`` takes a ``code``
    (qdrant-recall-v1.md:38-49, :129; embedder-fingerprint-v1.md:43-44);
    otherwise the channel only permits the default ``unavailable``.
    """
    _clean_memfw_env(monkeypatch)
    monkeypatch.setenv(QDRANT_SWITCH, "1")
    vault = _init_vault(tmp_path / "vault")
    embedder = _counting_embedder()
    provider = _provider(vault, "memfw-" + OTHER_FP, embedder)
    kernel = require_module("memfw.recall.kernel", why="recall-kernel-v1.md:7")
    kernel_class = require_attr(kernel, "RecallKernel", why="recall-kernel-v1.md:7")
    boundary_class = require_attr(kernel, "RecallBoundary", why="recall-kernel-v1.md:23-37")
    name = getattr(provider, "name", None) or "qdrant"
    outcome = kernel_class([provider], resolvers={}).search(
        "synthetic query", boundary_class(tier="fast", sources=(name,))
    )
    rows = [row for row in outcome.scope if row.source == name]
    shown = (
        f"found={outcome.found!r} partial={outcome.partial!r} hits={outcome.hits!r} "
        f"scope={outcome.scope!r} embed 调用={len(embedder.calls)}"
    )
    assert tuple(outcome.hits) == (), f"指纹不一致必须零结果：{shown}"
    assert outcome.found is False, f"零结果时 found 应为假：{shown}"
    assert outcome.partial is True, f"被请求的来源不是 ok，partial 应为真：{shown}"
    assert len(rows) == 1 and rows[0].status == "unavailable", (
        f"scope 里该来源应当是 unavailable（recall-kernel-v1.md:83）：{shown}"
    )
    ports = require_module("memfw.ports.types", why="qdrant-recall-v1.md:40")
    import inspect

    unavailable = require_attr(ports, "ProviderUnavailable", why="qdrant-recall-v1.md:40")
    channel = "code" in inspect.signature(unavailable.__init__).parameters
    allowed = {MISMATCH} if channel else {MISMATCH, "unavailable"}
    assert rows[0].reason in allowed, (
        f"scope 原因码应当是 {sorted(allowed)}（ProviderUnavailable 有 code 通道={channel}）："
        f"{shown}"
    )
    assert embedder.calls == [], f"不一致时不许嵌入查询：{shown}"


@pytest.mark.parametrize(
    ("env", "collection_fp", "label"),
    [
        pytest.param({}, OTHER_FP, "only the model differs", id="model"),
        pytest.param(
            {}, formula(MODEL, "", DIM + 1, "", ""), "only the dimension differs", id="dimension"
        ),
        pytest.param({VERSION_ENV: "v2"}, GOOD_FP, "only the model version differs", id="version"),
        pytest.param(
            {QUERY_INSTR_ENV: "query: "},
            GOOD_FP,
            "only the query instruction differs",
            id="query-instr",
        ),
        pytest.param(
            {DOC_INSTR_ENV: "passage: "},
            GOOD_FP,
            "only the document instruction differs",
            id="doc-instr",
        ),
    ],
)
def test_qdrant_single_field_mismatch_fails_closed_before_embedding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    collection_fp: str,
    label: str,
) -> None:
    """embedder-fingerprint-v1.md:24-29, :36-40, :54-56.

    "The same applies when only a model version or one instruction differs."
    Each field is tested on its own (CONVENTIONS §6.1, one case per kind).
    """
    _clean_memfw_env(monkeypatch)
    monkeypatch.setenv(QDRANT_SWITCH, "1")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    vault = _init_vault(tmp_path / "vault")
    embedder = _counting_embedder()
    provider = _provider(vault, "memfw-" + collection_fp, embedder)
    _assert_mismatch_before_embedding(_search(provider), embedder, label)


@pytest.mark.parametrize(
    ("env", "collection_fp"),
    [
        pytest.param({}, GOOD_FP, id="all-unset"),
        pytest.param({VERSION_ENV: ""}, GOOD_FP, id="version-empty-equals-unset"),
        pytest.param({VERSION_ENV: "v2"}, formula(MODEL, "v2", DIM, "", ""), id="version"),
        pytest.param(
            {QUERY_INSTR_ENV: "query: "}, formula(MODEL, "", DIM, "query: ", ""), id="query-instr"
        ),
        pytest.param(
            {DOC_INSTR_ENV: "passage: "}, formula(MODEL, "", DIM, "", "passage: "), id="doc-instr"
        ),
        pytest.param(
            {QUERY_INSTR_ENV: "", DOC_INSTR_ENV: ""}, GOOD_FP, id="instr-empty-equals-unset"
        ),
    ],
)
def test_qdrant_matching_collection_is_not_a_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    collection_fp: str,
) -> None:
    """The control arm of the test above: embedder-fingerprint-v1.md:24-27, :54-56.

    With the canonical collection ``memfw-<fingerprint>`` built from the same
    five fields the query side reads, the check must pass.  "Version defaults
    to the empty string" (:26) -- unset and empty are one state.  Whatever
    happens after the check (here the embedder refuses) is not a mismatch.
    """
    _clean_memfw_env(monkeypatch)
    monkeypatch.setenv(QDRANT_SWITCH, "1")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    vault = _init_vault(tmp_path / "vault")
    embedder = _counting_embedder()
    provider = _provider(vault, "memfw-" + collection_fp, embedder)
    _assert_not_mismatch(
        _search(provider), embedder, f"环境 {env}，集合 memfw-{collection_fp[:12]}…"
    )


@pytest.mark.parametrize(
    "collection",
    [
        pytest.param("memfw", id="legacy-default-name"),
        pytest.param("memfw-" + GOOD_FP[:16], id="legacy-16-hex"),
        pytest.param("memfw-", id="prefix-only"),
        pytest.param("memfw-" + GOOD_FP[:63], id="63-hex"),
        pytest.param("memfw-" + GOOD_FP + "0", id="65-hex"),
        pytest.param("memfw-" + GOOD_FP.upper(), id="uppercase-hex"),
        pytest.param("MEMFW-" + GOOD_FP, id="uppercase-prefix"),
        pytest.param("memfw_" + GOOD_FP, id="wrong-separator"),
        pytest.param(GOOD_FP, id="no-prefix"),
        pytest.param(" memfw-" + GOOD_FP, id="leading-space"),
        pytest.param("memfw-" + GOOD_FP + " ", id="trailing-space"),
        pytest.param("", id="empty"),
        pytest.param("   ", id="blank"),
        pytest.param("\t", id="tab"),
    ],
)
def test_qdrant_missing_legacy_or_malformed_collection_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collection: str
) -> None:
    """embedder-fingerprint-v1.md:37-39 ("missing, legacy, malformed ... fail
    closed") and :54-56 (the name is ``memfw-<full 64-hex fingerprint>``).

    Each case either is refused readably when the settings are built, or
    fails closed with ``embedder_mismatch`` and never embeds.  Note the
    padded / uppercase / no-prefix spellings carry the *correct* fingerprint:
    accepting them would be a lossy normalisation the contract does not allow.
    """
    _clean_memfw_env(monkeypatch)
    monkeypatch.setenv(QDRANT_SWITCH, "1")
    vault = _init_vault(tmp_path / "vault")
    embedder = _counting_embedder()
    try:
        provider = _provider(vault, collection, embedder)
    except REFUSALS:
        assert embedder.calls == []
        return
    _assert_mismatch_before_embedding(_search(provider), embedder, f"集合名 {collection!r}")


@pytest.mark.parametrize(
    "collection", [None, 123, b"memfw", ["memfw-" + GOOD_FP]], ids=["None", "int", "bytes", "list"]
)
def test_qdrant_non_string_collection_is_refused_without_embedding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collection: Any
) -> None:
    """Weak property: no contract defines a non-string collection.

    embedder-fingerprint-v1.md:37-39 only allows failing closed, so the
    acceptable outcomes are a readable refusal (TypeError / ValueError) at
    construction or search, or ``embedder_mismatch`` -- never results, never
    an embed call, never an unrelated crash type.
    """
    _clean_memfw_env(monkeypatch)
    monkeypatch.setenv(QDRANT_SWITCH, "1")
    vault = _init_vault(tmp_path / "vault")
    embedder = _counting_embedder()
    try:
        provider = _provider(vault, collection, embedder)
    except REFUSALS:
        assert embedder.calls == []
        return
    kind, value = outcome = _search(provider)
    assert embedder.calls == [], f"集合 {collection!r}：{_describe(outcome, embedder)}"
    assert kind == "raised", f"集合 {collection!r} 不许返回结果：{_describe(outcome, embedder)}"
    assert isinstance(value, REFUSALS) or MISMATCH in _code_of(value), (
        f"集合 {collection!r}：只允许可读拒绝或 {MISMATCH}，实际{_describe(outcome, embedder)}"
    )


@pytest.mark.parametrize(
    "tenant", [None, "", "   ", 123, "tenant-x"], ids=["None", "empty", "blank", "int", "named"]
)
def test_qdrant_mismatch_holds_for_every_tenant_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tenant: Any
) -> None:
    """embedder-fingerprint-v1.md:36-37: "Each vector-enabled query compares
    ... before embedding the query" -- whatever the tenant routing field is.

    The order between tenant validation and the fingerprint check is not
    fixed, so a readable refusal is also accepted; an embed call or a result
    is not.
    """
    _clean_memfw_env(monkeypatch)
    monkeypatch.setenv(QDRANT_SWITCH, "1")
    vault = _init_vault(tmp_path / "vault")
    embedder = _counting_embedder()
    provider = _provider(vault, "memfw-" + OTHER_FP, embedder)
    kind, value = outcome = _search(provider, tenant=tenant)
    assert embedder.calls == [], f"tenant={tenant!r}：{_describe(outcome, embedder)}"
    assert kind == "raised", f"tenant={tenant!r} 不许返回结果：{_describe(outcome, embedder)}"
    assert isinstance(value, REFUSALS) or MISMATCH in _code_of(value), (
        f"tenant={tenant!r}：只允许可读拒绝或 {MISMATCH}，实际{_describe(outcome, embedder)}"
    )


@pytest.mark.parametrize("value", [None, "", "0", "false"], ids=["unset", "empty", "zero", "false"])
def test_qdrant_switch_off_values_keep_the_legacy_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    """embedder-fingerprint-v1.md:13-22 -- default off; only ``=1`` enables.

    With the switch off, a collection whose name carries a *different*
    fingerprint is not checked by the new rule, so no ``embedder_mismatch``
    may come from it.
    """
    _clean_memfw_env(monkeypatch)
    if value is not None:
        monkeypatch.setenv(QDRANT_SWITCH, value)
    vault = _init_vault(tmp_path / "vault")
    embedder = _counting_embedder()
    provider = _provider(vault, "memfw-" + OTHER_FP, embedder)
    _assert_not_mismatch(_search(provider), embedder, f"{QDRANT_SWITCH}={value!r}（关）")


def test_qdrant_switch_on_value_one_enables_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """embedder-fingerprint-v1.md:18 -- ``MEMFW_CATALOG_EMBEDDER_QDRANT=1``.

    The same configuration as the off arm, with the switch on, must fail
    closed.  Together the two arms show the switch is what decides.
    """
    _clean_memfw_env(monkeypatch)
    monkeypatch.setenv(QDRANT_SWITCH, "1")
    vault = _init_vault(tmp_path / "vault")
    embedder = _counting_embedder()
    provider = _provider(vault, "memfw-" + OTHER_FP, embedder)
    _assert_mismatch_before_embedding(_search(provider), embedder, f"{QDRANT_SWITCH}=1")


@pytest.mark.parametrize("value", ["true", "TRUE", "yes", " 1", "1 ", "   ", "2"])
def test_qdrant_switch_undefined_spellings_never_leak_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Weak property: embedder-fingerprint-v1.md:15-18 only defines ``=1``.

    Whether these spellings count as on or off is not written; either way the
    call must end as one of the two defined behaviours: a mismatch that did
    not embed (on), or no mismatch (off).  A mismatch reported *after*
    embedding, or results, is neither.
    """
    _clean_memfw_env(monkeypatch)
    monkeypatch.setenv(QDRANT_SWITCH, value)
    vault = _init_vault(tmp_path / "vault")
    embedder = _counting_embedder()
    provider = _provider(vault, "memfw-" + OTHER_FP, embedder)
    kind, result = outcome = _search(provider)
    if kind == "raised" and MISMATCH in _code_of(result):
        assert embedder.calls == [], f"{QDRANT_SWITCH}={value!r}：{_describe(outcome, embedder)}"
    else:
        assert kind == "raised" or list(result) == [], (
            f"{QDRANT_SWITCH}={value!r}：嵌入器从不应答，不可能有结果："
            f"{_describe(outcome, embedder)}"
        )


@pytest.mark.xfail(
    strict=False,
    reason=(
        "embedder-fingerprint-v1.md:24-27 只说这三个变量「提供新字段」、版本缺省为空串，"
        "没有说纯空白值是原样参与指纹、被 strip，还是被拒绝；这里记录「原样」读法"
    ),
)
@pytest.mark.parametrize(
    ("env_name", "position"),
    [(VERSION_ENV, 1), (QUERY_INSTR_ENV, 3), (DOC_INSTR_ENV, 4)],
    ids=["version", "query-instr", "doc-instr"],
)
def test_qdrant_blank_identity_env_values_are_hashed_literally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_name: str, position: int
) -> None:
    """Blank values of the three identity fields (CONVENTIONS §6.1)."""
    _clean_memfw_env(monkeypatch)
    monkeypatch.setenv(QDRANT_SWITCH, "1")
    monkeypatch.setenv(env_name, "   ")
    fields: list[Any] = [MODEL, "", DIM, "", ""]
    fields[position] = "   "
    literal_fp = formula(*fields)
    vault = _init_vault(tmp_path / "vault")
    embedder = _counting_embedder()
    _assert_not_mismatch(
        _search(_provider(vault, "memfw-" + literal_fp, embedder)),
        embedder,
        f"{env_name}='   '，集合用原样空白算的指纹",
    )
    embedder = _counting_embedder()
    _assert_mismatch_before_embedding(
        _search(_provider(vault, "memfw-" + GOOD_FP, embedder)),
        embedder,
        f"{env_name}='   '，集合用空串算的指纹",
    )


# ===========================================================================
# PART B -- placement
# ===========================================================================

_CLI = "import sys; from memfw.cli import app; sys.exit(app())"


def _memfw(
    args: list[Any], env: dict[str, str | None] | None = None
) -> subprocess.CompletedProcess:
    """Run the public CLI with a controlled ``MEMFW_*`` environment.

    ``None`` in ``env`` means "key absent".  Every inherited ``MEMFW_*``
    variable is dropped first so "unset" really is unset.
    """
    full = {k: v for k, v in os.environ.items() if not k.startswith("MEMFW_")}
    for key, value in (env or {}).items():
        if value is not None:
            full[key] = value
    return subprocess.run(
        [sys.executable, "-W", "ignore", "-c", _CLI, *[str(a) for a in args]],
        capture_output=True,
        text=True,
        env=full,
        timeout=120,
    )


def _show(proc: subprocess.CompletedProcess, limit: int = 1500) -> str:
    return (
        f"退出码 {proc.returncode}\nstdout: {proc.stdout[-limit:]!r}\n"
        f"stderr: {proc.stderr[-limit:]!r}"
    )


def _ok(proc: subprocess.CompletedProcess, what: str) -> subprocess.CompletedProcess:
    assert proc.returncode == 0, f"{what} 应当成功：{_show(proc)}"
    return proc


class Vault:
    """A synthetic vault made with ``memfw init`` / ``memfw add``."""

    def __init__(self, root: Path, memories: tuple[str, ...]) -> None:
        self.root = root
        _ok(_memfw(["init", root]), "`memfw init`")
        for mid in memories:
            _ok(
                _memfw(
                    [
                        "add",
                        "--title",
                        f"Synthetic {mid}",
                        "--body",
                        f"synthetic body {mid}",
                        "--id",
                        mid,
                        "--root",
                        root,
                    ]
                ),
                f"`memfw add --id {mid}`",
            )

    @property
    def database(self) -> Path:
        return self.root / "catalog.sqlite3"

    def candidates(self, rows: list[dict[str, Any]]) -> None:
        """catalog-store-v1.md:247-266 -- the candidate sidecar shape."""
        folder = self.root / "_candidates" / "links"
        folder.mkdir(parents=True, exist_ok=True)
        lines = []
        for row in rows:
            full = {
                "origin": "candidate",
                "weight": 0.5,
                "evidence": {"producer": "acceptance"},
                **row,
            }
            lines.append(json.dumps(full, sort_keys=True))
        (folder / "acceptance.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def build(self) -> None:
        _ok(_memfw(["catalog", "build", "--vault", self.root]), "`memfw catalog build`")

    def status(self, env: dict[str, str | None] | None = None) -> subprocess.CompletedProcess:
        return _memfw(["catalog", "status", "--vault", self.root], env)

    def export(self, env: dict[str, str | None] | None = None) -> subprocess.CompletedProcess:
        return _memfw(["catalog", "export", "--vault", self.root], env)


def _json(proc: subprocess.CompletedProcess, what: str) -> Any:
    _ok(proc, what)
    try:
        return json.loads(proc.stdout)
    except Exception as exc:  # noqa: BLE001
        raise AssertionError(f"{what} 的 stdout 不是 JSON：{exc}\n{_show(proc)}") from exc


def _class_counts(summary: Any) -> dict[str, int]:
    """The mapping that holds all four class counts (placement-v1.md:51-53).

    The contract fixes the class names but not whether they sit at the top
    of the summary or one level down, so both are looked at.
    """
    candidates = [summary] + [v for v in summary.values() if isinstance(v, dict)]
    for item in candidates:
        if all(name in item for name in CLASSES):
            return {name: item[name] for name in CLASSES}
    raise AssertionError(f"placement 摘要里找不到四类计数 {CLASSES}：{summary!r}")


def _threshold_values(summary: Any) -> list[int]:
    """Every integer inside the summary's threshold mapping (placement-v1.md:31-32)."""
    found = [
        v
        for v in summary.values()
        if isinstance(v, dict)
        and not all(n in v for n in CLASSES)
        and v
        and all(isinstance(x, int) for x in v.values())
    ]
    assert len(found) == 1, f"placement 摘要里应当恰好有一个阈值映射：{summary!r}"
    return sorted(found[0].values())


def _assert_summary(summary: Any, *, total: int | None = None) -> dict[str, int]:
    """placement-v1.md:51-54 -- schema, origin, total, four classes, sum == total."""
    assert isinstance(summary, dict), f"placement 不是对象：{summary!r}"
    assert summary.get("schema") == PLACEMENT_SCHEMA, f"schema 不对：{summary!r}"
    assert summary.get("origin") == "authored", f"origin 不对：{summary!r}"
    counts = _class_counts(summary)
    assert isinstance(summary.get("total"), int), f"没有整数 total：{summary!r}"
    assert sum(counts.values()) == summary["total"], (
        f"四类之和 {sum(counts.values())} 不等于 total {summary['total']}：{summary!r}"
    )
    if total is not None:
        assert summary["total"] == total, f"total 应为 {total}：{summary!r}"
    return counts


def _built(tmp_path: Path) -> Vault:
    """Two memories and a built catalogue.

    A plain helper, not a fixture: on a ref without the catalogue the build
    must fail *inside* the test (a readable ``failed``), not as a fixture
    ``error`` (CONVENTIONS §6.1, clean failures on the baseline).
    """
    vault = Vault(tmp_path / "vault", ("m-a", "m-b"))
    vault.build()
    return vault


# ---------------------------------------------------------------------------
# B.1 the switch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["", "0", "false", "no"], ids=["empty", "zero", "false", "no"])
def test_placement_switch_off_values_leave_status_byte_identical(
    tmp_path: Path, value: str
) -> None:
    """placement-v1.md:13-17 -- default off; only ``=1`` enables; off means
    "every existing ... JSON document ... is unchanged"."""
    built = _built(tmp_path)
    unset = _ok(built.status(), "status（开关未设置）").stdout
    other = _ok(
        built.status({PLACEMENT_SWITCH: value}), f"status（{PLACEMENT_SWITCH}={value!r}）"
    ).stdout
    assert other == unset, (
        f"{PLACEMENT_SWITCH}={value!r} 与未设置的 status 不逐字节相同：\n未设置 {unset[-600:]!r}\n"
        f"{value!r} {other[-600:]!r}"
    )


def test_placement_switch_one_adds_exactly_one_top_level_summary(tmp_path: Path) -> None:
    """placement-v1.md:13-14, :26-32, :51-54, :58.

    ``catalog_status()`` adds one top-level ``placement`` summary; nothing
    else in the document changes; the summary has the fixed schema, the
    actual default thresholds (3 and 3) and a partition of the two memories.
    """
    built = _built(tmp_path)
    off = _json(built.status(), "status（关）")
    on = _json(built.status({PLACEMENT_SWITCH: "1"}), "status（开）")
    assert set(on) - set(off) == {"placement"}, (
        f"开关打开后新增的顶层键应当只有 placement：{sorted(on)}"
    )
    assert {k: v for k, v in on.items() if k != "placement"} == off, (
        f"除 placement 外 status 其余内容必须不变：\n关 {off!r}\n开 {on!r}"
    )
    _assert_summary(on["placement"], total=2)
    assert _threshold_values(on["placement"]) == [3, 3], (
        f"默认阈值应为 3 与 3（placement-v1.md:28-29）：{on['placement']!r}"
    )


@pytest.mark.parametrize("value", ["true", "TRUE", "yes", " 1", "1 ", "   ", "2"])
def test_placement_switch_undefined_spellings_are_off_or_a_valid_summary(
    tmp_path: Path, value: str
) -> None:
    """Weak property: placement-v1.md:13 only defines ``=1``.

    Either the output is the off document byte for byte, or it is the off
    document plus one valid ``placement`` summary; nothing else.
    """
    built = _built(tmp_path)
    off = _ok(built.status(), "status（关）").stdout
    proc = _ok(built.status({PLACEMENT_SWITCH: value}), f"status（{PLACEMENT_SWITCH}={value!r}）")
    if proc.stdout == off:
        return
    document = json.loads(proc.stdout)
    assert {k: v for k, v in document.items() if k != "placement"} == json.loads(off), (
        f"{PLACEMENT_SWITCH}={value!r} 改动了 placement 以外的内容：{proc.stdout[-600:]!r}"
    )
    _assert_summary(document.get("placement"), total=2)


# ---------------------------------------------------------------------------
# B.2 the thresholds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("variable", [DEGREE_ENV, TARGETS_ENV], ids=["degree", "targets"])
@pytest.mark.parametrize(
    "bad",
    ["0", "-1", "abc", "3.0", "1e2", "0x3", "", "   ", " 3", "3 ", "zz-marker-77"],
    ids=[
        "zero",
        "negative",
        "word",
        "float",
        "exponent",
        "hex",
        "empty",
        "blank",
        "leading-space",
        "trailing-space",
        "marker",
    ],
)
def test_placement_invalid_threshold_fails_with_a_fixed_configuration_error(
    tmp_path: Path, variable: str, bad: str
) -> None:
    """placement-v1.md:31-32 -- "Both must be positive decimal integers.
    Invalid values fail with a fixed configuration error."

    Fixed means: nonzero exit, no traceback, no placement summary, the bad
    value is not echoed, and the error output is the same for two different
    invalid values of the same variable.
    """
    built = _built(tmp_path)
    on = {PLACEMENT_SWITCH: "1"}
    proc = built.status({**on, variable: bad})
    assert proc.returncode != 0, f"{variable}={bad!r} 应当失败：{_show(proc)}"
    text = proc.stdout + proc.stderr
    assert "Traceback" not in text, f"{variable}={bad!r} 的失败不应是崩溃：{_show(proc)}"
    assert PLACEMENT_SCHEMA not in proc.stdout, f"失败时不应输出 placement 摘要：{_show(proc)}"
    if bad.strip() and not bad.strip().isdigit() and len(bad.strip()) > 3:
        assert bad.strip() not in text, f"固定错误不应回显输入值 {bad!r}：{_show(proc)}"
    reference = built.status({**on, variable: "zz-marker-77" if bad != "zz-marker-77" else "-1"})
    assert (proc.returncode, proc.stdout, proc.stderr) == (
        reference.returncode,
        reference.stdout,
        reference.stderr,
    ), (
        f"同一变量两个不同的非法值应得到同一个固定错误：\n{bad!r}: {_show(proc)}\n"
        f"参照: {_show(reference)}"
    )


@pytest.mark.parametrize(
    "value", ["+3", "03", "٣"], ids=["plus-sign", "leading-zero", "arabic-indic-3"]
)
def test_placement_ambiguous_threshold_spellings_refuse_or_mean_three(
    tmp_path: Path, value: str
) -> None:
    """Weak property: "positive decimal integer" (placement-v1.md:31) does not
    say whether a sign, a leading zero or a non-ASCII decimal digit is one.

    Accepted means it is reported as 3; refused means a clean nonzero exit.
    """
    built = _built(tmp_path)
    proc = built.status({PLACEMENT_SWITCH: "1", DEGREE_ENV: value})
    if proc.returncode != 0:
        assert "Traceback" not in proc.stdout + proc.stderr, _show(proc)
        return
    summary = json.loads(proc.stdout)["placement"]
    assert _threshold_values(summary) == [3, 3], (
        f"{DEGREE_ENV}={value!r} 被接受时应当等于 3：{summary!r}"
    )


def test_placement_thresholds_report_the_actual_values(tmp_path: Path) -> None:
    """placement-v1.md:32 -- "Reports include the actual thresholds"."""
    built = _built(tmp_path)
    summary = _json(
        built.status({PLACEMENT_SWITCH: "1", DEGREE_ENV: "5", TARGETS_ENV: "7"}),
        "status（阈值 5/7）",
    )["placement"]
    _assert_summary(summary, total=2)
    assert _threshold_values(summary) == [5, 7], f"报告的阈值应为 5 与 7：{summary!r}"


@pytest.mark.parametrize("bad", ["abc", "0", ""], ids=["word", "zero", "empty"])
def test_placement_invalid_threshold_is_ignored_while_the_switch_is_off(
    tmp_path: Path, bad: str
) -> None:
    """placement-v1.md:15-16 -- with the switch off every existing document is
    unchanged, so an invalid threshold override cannot break ``status``."""
    built = _built(tmp_path)
    plain = _ok(built.status(), "status（关）").stdout
    proc = _ok(built.status({DEGREE_ENV: bad, TARGETS_ENV: bad}), f"status（关，阈值 {bad!r}）")
    assert proc.stdout == plain, f"开关关闭时阈值变量不应改变输出：{proc.stdout[-600:]!r}"


# ---------------------------------------------------------------------------
# B.3 classification inputs that a synthetic vault can express
# ---------------------------------------------------------------------------


def test_candidate_links_cannot_change_placement(tmp_path: Path) -> None:
    """placement-v1.md:21-22 ("Derived and candidate links cannot change
    placement"), :46-47 (ordinary = no outgoing *authored* links).

    ``m-a`` gets candidate links that would qualify it as ``catalog`` (a
    ``cites`` to a note) and as ``metacognitive`` (three distinct
    ``explains``) if candidates counted.  All three memories must therefore
    still be ``ordinary``.  Candidate sidecars are the only link input whose
    format the listed contracts fix (catalog-store-v1.md:247-266).
    """
    vault = Vault(tmp_path / "vault", ("m-a", "m-b", "m-c"))
    vault.candidates(
        [
            {"relation": "cites", "src": "mem:m-a", "dst": "kh:notes/acceptance.md#Heading"},
            {"relation": "explains", "src": "mem:m-a", "dst": "mem:m-b"},
            {"relation": "explains", "src": "mem:m-a", "dst": "mem:m-c"},
            {"relation": "explains", "src": "mem:m-a", "dst": "kh:notes/acceptance.md#Other"},
        ]
    )
    vault.build()
    status = _json(vault.status({PLACEMENT_SWITCH: "1"}), "status（开）")
    counts = _assert_summary(status.get("placement"), total=3)
    assert counts == {"catalog": 0, "metacognitive": 0, "ordinary": 3, "unclassified": 0}, (
        f"候选链接不许改变 placement：{status.get('placement')!r}"
    )


def test_tombstoned_memory_leaves_the_population(tmp_path: Path) -> None:
    """placement-v1.md:23-24 -- the population is current memory objects
    "without an active tombstone"; catalog-store-v1.md:58-62 -- a deletion
    produces a tombstone row."""
    vault = Vault(tmp_path / "vault", ("m-a", "m-b", "m-c"))
    vault.build()
    before = _json(vault.status({PLACEMENT_SWITCH: "1"}), "status（删除前）")["placement"]
    _assert_summary(before, total=3)
    _ok(_memfw(["delete", "m-c", "--root", vault.root]), "`memfw delete m-c`")
    vault.build()
    after = _json(vault.status({PLACEMENT_SWITCH: "1"}), "status（删除后）")["placement"]
    _assert_summary(after, total=2)


# ---------------------------------------------------------------------------
# B.4 missing state, read-only reads, retrieval_health, Runtime search
# ---------------------------------------------------------------------------


def test_missing_catalog_gives_the_legacy_shape_plus_an_empty_summary(tmp_path: Path) -> None:
    """placement-v1.md:60-62 -- missing catalog state returns the same outer
    shape as the legacy report with an empty placement summary; reads never
    create the catalog."""
    vault = Vault(tmp_path / "vault", ("m-a",))
    off = _json(vault.status(), "status（无目录库，关）")
    on = _json(vault.status({PLACEMENT_SWITCH: "1"}), "status（无目录库，开）")
    assert not vault.database.exists(), "读操作不许创建目录库"
    assert {k: v for k, v in on.items() if k != "placement"} == off, (
        f"无目录库时外层形状应与旧报告相同：\n关 {off!r}\n开 {on!r}"
    )
    summary = on.get("placement")
    counts = _assert_summary(summary, total=0)
    assert set(counts.values()) == {0}, f"空摘要的四类计数都应为 0：{summary!r}"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_enabled_reads_do_not_touch_the_database_or_the_export(tmp_path: Path) -> None:
    """placement-v1.md:9-11 (never persisted into canonical exports), :62
    (reads never mutate), :75-76 (database bytes and export hashes identical
    before and after enabled reads)."""
    built = _built(tmp_path)
    db_before = _sha(built.database)
    export_off = _ok(built.export(), "export（关）").stdout
    for _ in range(2):
        _ok(built.status({PLACEMENT_SWITCH: "1"}), "status（开）")
    export_on = _ok(built.export({PLACEMENT_SWITCH: "1"}), "export（开）").stdout
    assert _sha(built.database) == db_before, "打开 placement 的读操作改动了目录库字节"
    assert export_on == export_off, (
        f"打开 placement 后 export 不逐字节相同：\n关 {export_off[:400]!r}\n开 {export_on[:400]!r}"
    )
    assert "placement" not in json.dumps(json.loads(export_on)), "placement 不许进入规范导出"


def _retrieval_health(database: Any, monkeypatch: pytest.MonkeyPatch, on: bool) -> tuple[str, Any]:
    catalog = require_module(
        "memfw_catalog", why="placement-v1.md:14 memfw_catalog.retrieval_health()"
    )
    health = require_attr(catalog, "retrieval_health", why="placement-v1.md:14, :59")
    if on:
        monkeypatch.setenv(PLACEMENT_SWITCH, "1")
    else:
        monkeypatch.delenv(PLACEMENT_SWITCH, raising=False)
    try:
        return ("result", health(database))
    except Exception as exc:  # noqa: BLE001
        return ("raised", exc)


def test_retrieval_health_adds_the_summary_to_the_shadow_row_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """placement-v1.md:14, :59-60 -- the summary goes only into the existing
    ``shadow`` row; other rows (none here, so: no new row) are unchanged."""
    built = _built(tmp_path)
    _clean_memfw_env(monkeypatch)
    kind_off, off = _retrieval_health(built.database, monkeypatch, on=False)
    kind_on, on = _retrieval_health(built.database, monkeypatch, on=True)
    assert kind_off == kind_on == "result", f"retrieval_health 失败：关 {off!r} / 开 {on!r}"
    assert [row.get("name") for row in on] == [row.get("name") for row in off], (
        f"打开后不许增减行：关 {off!r}\n开 {on!r}"
    )
    shadow_rows = [row for row in on if row.get("name") == "shadow"]
    assert len(shadow_rows) == 1, f"应当恰好有一个 shadow 行：{on!r}"
    for row_off, row_on in zip(off, on, strict=False):
        if row_on.get("name") == "shadow":
            assert set(row_on) - set(row_off) == {"placement"}, (
                f"shadow 行只许新增 placement：{row_on!r}"
            )
            assert {k: v for k, v in row_on.items() if k != "placement"} == row_off, (
                f"shadow 行其余字段必须不变：\n关 {row_off!r}\n开 {row_on!r}"
            )
            _assert_summary(row_on["placement"], total=2)
        else:
            assert row_on == row_off, f"非 shadow 行必须不变：\n关 {row_off!r}\n开 {row_on!r}"


def test_retrieval_health_on_a_missing_database_matches_the_legacy_behaviour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """placement-v1.md:60-62 -- missing state keeps the legacy outer shape
    (whatever the legacy report does: same exception type, or same rows plus
    an empty summary) and never creates the catalog."""
    _clean_memfw_env(monkeypatch)
    missing = tmp_path / "absent" / "catalog.sqlite3"
    missing.parent.mkdir()
    kind_off, off = _retrieval_health(missing, monkeypatch, on=False)
    kind_on, on = _retrieval_health(missing, monkeypatch, on=True)
    assert not missing.exists(), "读操作不许创建目录库"
    assert kind_off == kind_on, (
        f"开关改变了缺库时的行为：关 {kind_off} {off!r} / 开 {kind_on} {on!r}"
    )
    if kind_off == "raised":
        assert type(on) is type(off), f"缺库时异常类型应相同：关 {off!r} / 开 {on!r}"
    else:
        assert [r.get("name") for r in on] == [r.get("name") for r in off], (
            f"关 {off!r} / 开 {on!r}"
        )


@pytest.mark.parametrize("database", [None, "", "   ", 123], ids=["None", "empty", "blank", "int"])
def test_retrieval_health_path_argument_boundaries_do_not_create_or_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, database: Any
) -> None:
    """Weak property: no contract defines a null / blank / non-string path.

    placement-v1.md:62 -- reads never create a catalog; with the switch on the
    call must either refuse (TypeError / ValueError / OSError) or behave as it
    does with the switch off, and no ``catalog.sqlite3`` appears in the cwd.
    """
    _clean_memfw_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    kind_off, off = _retrieval_health(database, monkeypatch, on=False)
    kind_on, on = _retrieval_health(database, monkeypatch, on=True)
    assert not list(tmp_path.rglob("catalog.sqlite3")), "读操作不许创建目录库"
    if kind_on == "raised":
        assert isinstance(on, REFUSALS + (OSError,)) or type(on) is type(off), (
            f"database={database!r}：开关打开后出现了无关的崩溃 {on!r}（关：{off!r}）"
        )
    else:
        assert kind_off == "result", f"database={database!r}：关时 {off!r}，开时却返回 {on!r}"


def _runtime_search(vault: Path, monkeypatch: pytest.MonkeyPatch, on: bool) -> Any:
    runtime = require_module(
        "memfw.runtime", why="placement-v1.md:16-17, :73-75 要求比较 Runtime 搜索响应"
    )
    runtime_class = require_attr(runtime, "Runtime", why="placement-v1.md:16-17")
    if on:
        monkeypatch.setenv(PLACEMENT_SWITCH, "1")
    else:
        monkeypatch.delenv(PLACEMENT_SWITCH, raising=False)
    instance = runtime_class(
        vault,
        tenant="",
        allowed_sources=(),
        embedder=None,
        entity_enabled=False,
        context_cache=False,
        usage_signal=False,
        record_access=False,
    )
    return json.loads(json.dumps(instance.search("synthetic", 10), sort_keys=True, default=str))


def _strip(document: Any, noisy: set[tuple[Any, ...]], path: tuple[Any, ...] = ()) -> Any:
    if path in noisy:
        return "<noise>"
    if isinstance(document, dict):
        return {k: _strip(v, noisy, path + (k,)) for k, v in document.items()}
    if isinstance(document, list):
        return [_strip(v, noisy, path + (i,)) for i, v in enumerate(document)]
    return document


def _diff_paths(a: Any, b: Any, path: tuple[Any, ...] = ()) -> set[tuple[Any, ...]]:
    if isinstance(a, dict) and isinstance(b, dict) and set(a) == set(b):
        out: set[tuple[Any, ...]] = set()
        for k in a:
            out |= _diff_paths(a[k], b[k], path + (k,))
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        out = set()
        for i, (x, y) in enumerate(zip(a, b, strict=False)):
            out |= _diff_paths(x, y, path + (i,))
        return out
    return set() if a == b else {path}


def test_runtime_search_response_is_unchanged_by_the_placement_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """placement-v1.md:16-17 ("enabling placement must not alter any Runtime
    or MCP search response bytes") and :73-75 (complete serialized responses,
    results, order, scores, providers, errors, health payloads).

    Two off runs are compared first; leaves that already differ between them
    (latencies, timestamps) are run-to-run noise and are masked.  Everything
    else of the on run must equal the off run.
    """
    built = _built(tmp_path)
    _clean_memfw_env(monkeypatch)
    first = _runtime_search(built.root, monkeypatch, on=False)
    second = _runtime_search(built.root, monkeypatch, on=False)
    noisy = _diff_paths(first, second)
    on = _runtime_search(built.root, monkeypatch, on=True)
    masked_off = _strip(first, noisy)
    masked_on = _strip(on, noisy)
    assert masked_on == masked_off, (
        "打开 placement 改变了 Runtime.search 响应（已屏蔽两次关闭运行间本就不同的 "
        f"{sorted(map(str, noisy))}）："
        f"\n差异路径 {sorted(map(str, _diff_paths(masked_off, masked_on)))}"
        f"\n关 {json.dumps(masked_off, ensure_ascii=False)[:800]}"
        f"\n开 {json.dumps(masked_on, ensure_ascii=False)[:800]}"
    )
