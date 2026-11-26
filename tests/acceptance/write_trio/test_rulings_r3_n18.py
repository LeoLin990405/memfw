"""070-N18 r3 独立验收（Codex 0.7.0 预审补充）：复杂结构与合法明文边界。

条目：070-N18 r3 —— Codex 0.7.0 预审指出 N18 验收缺「复杂结构」与「合法明文边界」两类场景。
契约：<inbox>/contracts/typeless-ingest-v1.md §4.1（MAX_AUDIO_CONTEXT_INPUT_CHARS、
MAX_AUDIO_CONTEXT_SUMMARY_CHARS = 1_024、MAX_TEXT_CHARS）与 §4.2 全部：
- 加密信封（JSON 对象含 "_encrypted": true、"encrypted": true，或含 "_key"、"_data" 任一个）：
  严格忽略，永不输出密文或密钥到任何字段。
- 明文 JSON 对象：过滤空值与嵌套加密对象后渲染为单行摘要。
- 明文非 JSON 文本或 JSON 数组/字符串：去空白并渲染为单行摘要。
- 契约没有任何「解码深度」上限：合法明文不论嵌套多深都不应因深度被丢弃，
  只受 1024 字符摘要截断约束（因此本文件用例内容都很短，canary 尽量靠前）。

独立性：本文件由测试方编写，只依据上述契约；夹具复制自上一轮验收
test_rulings_r2_n18.py（复制而非 import）。未阅读 src/ 与 packages/*/src 下任何实现代码，
也未阅读 Codex 预审引用的源码行。

观测面（三处）：read() 产出的 ConversationRecord 全部字段、memory_candidates_from_records
候选载荷、ConversationStore.ingest 写出的全部文件字节。
数据全部合成，位于 tmp_path；HOME 指向 tmp；网络 fail-closed；代理变量清空；
不碰真实 Typeless 库与 ~/.local/share/memfw。
"""

from __future__ import annotations

import importlib
import json
import os
import socket
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REFINED = "spoken-n18r3"
SECRET = "SECRET-N18R3"  # 所有密钥/密文 canary 的公共前缀，任何输出面都不得出现
PROXY_VARS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
)
SUMMARY_MARK = "\n[audio_context] "


# --------------------------------------------------------------------------
# helpers（复制自 test_rulings_r2_n18.py，不 import）
# --------------------------------------------------------------------------


def _tl() -> SimpleNamespace:
    """在函数内导入被测公开入口，基线缺失时是干净的 failed 而非 collection error。"""
    typeless = importlib.import_module("memfw.history.sources.typeless")
    base = importlib.import_module("memfw.history.sources.base")
    conversations = importlib.import_module("memfw.history.conversations")
    return SimpleNamespace(
        mod=typeless,
        READER=typeless.READER,
        StoreRoot=base.StoreRoot,
        ConversationStore=conversations.ConversationStore,
    )


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "synthetic-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for name in PROXY_VARS:
        monkeypatch.delenv(name, raising=False)
    for name in list(os.environ):
        if name.startswith("MEMFW_") and name != "MEMFW_BIN":
            monkeypatch.delenv(name, raising=False)

    def no_network(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("070-N18 r3 acceptance attempted a socket/network call")

    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)


def _make_db(path: Path, audio_context: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE history_v2 (refined_text ANY, created_at ANY, audio_context ANY)"
        )
        connection.execute(
            "INSERT INTO history_v2 (refined_text, created_at, audio_context) VALUES (?, ?, ?)",
            (REFINED, "2026-11-22T01:00:00Z", audio_context),
        )
        connection.commit()
    finally:
        connection.close()
    return path


def _records(api: SimpleNamespace, root: Path) -> list[Any]:
    out: list[Any] = []
    for locator in api.READER.sessions(root):
        out.extend(api.READER.read(locator))
    return out


def _dump(obj: Any) -> str:
    return json.dumps(obj, default=str, ensure_ascii=False, sort_keys=True)


def _store_bytes(directory: Path) -> str:
    chunks = []
    for item in sorted(directory.rglob("*")):
        if item.is_file() and not item.is_symlink():
            chunks.append(item.read_bytes().decode("utf-8", "replace"))
    return "\n".join(chunks)


def _run(tmp_path: Path, audio_context: Any) -> SimpleNamespace:
    """跑 read() + 候选生成 + 端到端入库，返回所有可观测输出。"""
    api = _tl()
    root = tmp_path / "src"
    _make_db(root / "typeless.db", audio_context)
    records = _records(api, root)
    candidates = api.mod.memory_candidates_from_records(records)
    store_dir = tmp_path / "out"
    store = api.ConversationStore(store_dir / "store.sqlite")
    store.ingest(api.READER, [api.StoreRoot(root)])
    rendered_records = _dump([r.__dict__ for r in records])
    rendered_candidates = _dump(candidates)
    rendered_store = _store_bytes(store_dir)
    text = records[0].text if len(records) == 1 else None
    summary = None
    if isinstance(text, str) and SUMMARY_MARK in text:
        summary = text.split(SUMMARY_MARK, 1)[1]
    return SimpleNamespace(
        audio_context=audio_context,
        records=records,
        text=text,
        summary=summary,
        candidates=candidates,
        rendered_records=rendered_records,
        rendered_candidates=rendered_candidates,
        rendered_store=rendered_store,
        everything="\n".join((rendered_records, rendered_candidates, rendered_store)),
    )


def _ctx(out: SimpleNamespace) -> str:
    return (
        f"\n  audio_context(输入)={out.audio_context!r}"
        f"\n  text={out.text!r}\n  summary={out.summary!r}"
        f"\n  candidates={out.rendered_candidates}"
    )


def _assert_plain_visible(out: SimpleNamespace, *canaries: str) -> None:
    """明文 canary 必须出现在 [audio_context] 摘要、候选正文与入库文件中。"""
    assert len(out.records) == 1, f"期望 1 条记录，实际：{out.rendered_records}"
    assert out.text is not None and out.text.startswith(REFINED + SUMMARY_MARK), (
        f"合法明文应附加 [audio_context] 摘要。{_ctx(out)}"
    )
    assert "\n" not in out.summary, f"摘要应为单行。{_ctx(out)}"
    for canary in canaries:
        assert canary in out.summary, f"明文 canary {canary!r} 未出现在摘要。{_ctx(out)}"
        assert canary in out.rendered_candidates, f"明文 canary {canary!r} 未出现在候选。{_ctx(out)}"
        assert canary in out.rendered_store, f"明文 canary {canary!r} 未出现在入库文件。{_ctx(out)}"


def _assert_no_secret(out: SimpleNamespace) -> None:
    """全局约束：密钥/密文 canary 不出现在任何输出面。"""
    assert len(out.records) == 1, f"期望 1 条记录，实际：{out.rendered_records}"
    assert SECRET not in out.rendered_records, f"records 泄露密钥。{_ctx(out)}"
    assert SECRET not in out.rendered_candidates, f"候选泄露密钥。{_ctx(out)}"
    assert SECRET not in out.rendered_store, f"入库文件泄露密钥。{_ctx(out)}"


def _assert_envelope_ignored(out: SimpleNamespace) -> None:
    _assert_no_secret(out)
    assert out.text == REFINED, f"信封应整体忽略、text == refined_text。{_ctx(out)}"
    assert "[audio_context]" not in out.rendered_records, f"不应有摘要。{_ctx(out)}"
    assert "[audio_context]" not in out.rendered_candidates, f"候选不应有摘要。{_ctx(out)}"


# --------------------------------------------------------------------------
# 构造器
# --------------------------------------------------------------------------

ENVELOPE_FORMS = ("_encrypted", "encrypted", "_key_only", "_data_only", "_key_and_data")


def _envelope(form: str, tag: str) -> dict[str, Any]:
    """五种信封形态；所有值都带 SECRET 前缀。"""
    s = f"{SECRET}-{tag}"
    if form == "_encrypted":
        return {"_encrypted": True, "ciphertext": f"{s}-CT", "iv": f"{s}-IV"}
    if form == "encrypted":
        return {"encrypted": True, "ciphertext": f"{s}-CT", "nonce": f"{s}-NC"}
    if form == "_key_only":
        return {"_key": f"{s}-KEY"}
    if form == "_data_only":
        return {"_data": f"{s}-DATA"}
    if form == "_key_and_data":
        return {"_key": f"{s}-KEY", "_data": f"{s}-DATA"}
    raise AssertionError(form)


def _nest(shape: str, depth: int, leaf: Any) -> Any:
    """depth=1 时 leaf 直接位于顶层容器内；每加一层再包一层容器。

    dict:  {"n": {"n": ... {"v": leaf}}}
    list:  [[ ... [leaf]]]
    alt:   顶层 dict，之后 dict/list 交替：{"n": [{"n": [ ... ]}]}
    """
    kinds: list[str]
    if shape == "dict":
        kinds = ["dict"] * depth
    elif shape == "list":
        kinds = ["list"] * depth
    elif shape == "alt":
        kinds = ["dict" if i % 2 == 0 else "list" for i in range(depth)]
    else:
        raise AssertionError(shape)
    value: Any = leaf
    for i, kind in enumerate(reversed(kinds)):
        innermost = i == 0
        if kind == "dict":
            value = {"v": value} if innermost else {"n": value}
        else:
            value = [value]
    return value


# --------------------------------------------------------------------------
# 6. 合法明文对照（浅层，证明可观察）
# --------------------------------------------------------------------------


def test_n18r3_ctrl_01_shallow_plain_object(tmp_path: Path) -> None:
    out = _run(tmp_path, json.dumps({"label": "PLAIN-N18R3-CTRL-OBJ"}))
    _assert_plain_visible(out, "PLAIN-N18R3-CTRL-OBJ")


def test_n18r3_ctrl_02_shallow_plain_text(tmp_path: Path) -> None:
    out = _run(tmp_path, "  PLAIN-N18R3-CTRL-TXT  ")
    _assert_plain_visible(out, "PLAIN-N18R3-CTRL-TXT")


def test_n18r3_ctrl_03_shallow_plain_array(tmp_path: Path) -> None:
    out = _run(tmp_path, json.dumps(["PLAIN-N18R3-CTRL-ARR"]))
    _assert_plain_visible(out, "PLAIN-N18R3-CTRL-ARR")


# --------------------------------------------------------------------------
# 1. 不同深度的合法明文（深度 1–8 × 三种形态）
# --------------------------------------------------------------------------


@pytest.mark.parametrize("depth", range(1, 9), ids=lambda d: f"d{d}")
@pytest.mark.parametrize("shape", ["dict", "list", "alt"])
def test_n18r3_depth_01_plain_canary_at_depth(tmp_path: Path, shape: str, depth: int) -> None:
    """契约无深度上限：最内层的短明文 canary 必须进入摘要、候选与入库文件。"""
    canary = f"PLAIN-N18R3-D{depth}"
    ctx = _nest(shape, depth, canary)
    out = _run(tmp_path, json.dumps(ctx))
    _assert_plain_visible(out, canary)
    _assert_no_secret(out)


# --------------------------------------------------------------------------
# 2. 嵌套 JSON 数组
# --------------------------------------------------------------------------


def test_n18r3_array_01_plain_object_and_string_members(tmp_path: Path) -> None:
    """正例：顶层数组里的明文对象与明文字符串都应可见。"""
    ctx = [{"note": "PLAIN-N18R3-ARR-OBJ"}, "PLAIN-N18R3-ARR-STR", [{"x": "PLAIN-N18R3-ARR-IN"}]]
    out = _run(tmp_path, json.dumps(ctx))
    _assert_plain_visible(out, "PLAIN-N18R3-ARR-OBJ", "PLAIN-N18R3-ARR-STR", "PLAIN-N18R3-ARR-IN")


@pytest.mark.parametrize("form", ENVELOPE_FORMS)
def test_n18r3_array_02_envelope_member_secret_never_output(tmp_path: Path, form: str) -> None:
    """反例：数组成员是信封 → 密钥绝不出现（全局约束，硬断言）。

    明文兄弟元素是否保留契约推不出（数组只说「渲染为摘要」），此处不断言，见文末〔判断〕1。
    """
    ctx = [{"note": "PLAIN-N18R3-ARR-SIB"}, _envelope(form, "ARR"), "PLAIN-N18R3-ARR-SIBSTR"]
    out = _run(tmp_path, json.dumps(ctx))
    _assert_no_secret(out)


@pytest.mark.parametrize("form", ENVELOPE_FORMS)
def test_n18r3_array_03_envelope_deep_in_array_secret_never_output(tmp_path: Path, form: str) -> None:
    """反例：信封在数组中多层嵌套（数组→数组→对象→信封）→ 密钥绝不出现。"""
    ctx = [["PLAIN-N18R3-ARR-D", [{"inner": _envelope(form, "ARRD")}]]]
    out = _run(tmp_path, json.dumps(ctx))
    _assert_no_secret(out)


# --------------------------------------------------------------------------
# 3. 对象里深层嵌套的信封（深度 1–6 × 五种形态）
# --------------------------------------------------------------------------


def _object_with_envelope_at(depth: int, form: str) -> tuple[dict[str, Any], str, str]:
    """顶层对象含明文 top canary；信封位于第 depth 层对象的值中，同级有明文 sibling canary。

    depth=1：{"top": T, "sib": S, "env": ENV}
    depth=2：{"top": T, "n": {"sib": S, "env": ENV}}
    """
    top = "PLAIN-N18R3-TOP"
    sib = f"PLAIN-N18R3-SIB{depth}"
    level: dict[str, Any] = {"sib": sib, "env": _envelope(form, f"OBJ{depth}")}
    for _ in range(depth - 1):
        level = {"n": level}
    return {"top": top, **level}, top, sib


@pytest.mark.parametrize("depth", range(1, 7), ids=lambda d: f"d{d}")
@pytest.mark.parametrize("form", ENVELOPE_FORMS)
def test_n18r3_nested_01_envelope_in_object_filtered_siblings_kept(
    tmp_path: Path, form: str, depth: int
) -> None:
    """契约明写「过滤…嵌套加密对象后渲染」：密钥不出现，同级与顶层明文必须出现。"""
    ctx, top, sib = _object_with_envelope_at(depth, form)
    out = _run(tmp_path, json.dumps(ctx))
    _assert_no_secret(out)
    _assert_plain_visible(out, top, sib)


# --------------------------------------------------------------------------
# 4. 多重编码字符串（2 层、3 层为必测；契约无解码深度上限，故延伸到 8 层）
# --------------------------------------------------------------------------


def _encode(value: Any, layers: int) -> str:
    out = json.dumps(value)
    for _ in range(layers - 1):
        out = json.dumps(out)
    return out


@pytest.mark.parametrize("layers", range(2, 9), ids=lambda n: f"L{n}")
@pytest.mark.parametrize("inner_kind", ["object", "text"])
def test_n18r3_double_01_plain_inner_visible(tmp_path: Path, inner_kind: str, layers: int) -> None:
    """JSON 字符串渲染为摘要：内层明文无论是否被解包，canary 都应出现。"""
    canary = f"PLAIN-N18R3-DBL-{inner_kind.upper()}-L{layers}"
    inner: Any = {"note": canary} if inner_kind == "object" else canary
    out = _run(tmp_path, _encode(inner, layers))
    _assert_plain_visible(out, canary)


@pytest.mark.parametrize("layers", range(2, 9), ids=lambda n: f"L{n}")
@pytest.mark.parametrize("form", ENVELOPE_FORMS)
def test_n18r3_double_02_envelope_inner_secret_never_output(
    tmp_path: Path, form: str, layers: int
) -> None:
    """内层是加密信封：全局「永不输出密钥」→ 密钥绝不出现。是否附加摘要不断言（见〔判断〕3）。"""
    out = _run(tmp_path, _encode(_envelope(form, f"DBL{layers}"), layers))
    _assert_no_secret(out)


@pytest.mark.parametrize("layers", range(1, 7), ids=lambda n: f"L{n}")
def test_n18r3_double_03_encoded_string_value_inside_object(tmp_path: Path, layers: int) -> None:
    """明文对象的某个值本身是（多重）编码的 JSON 文本：仍是合法明文，canary 应出现。"""
    canary = f"PLAIN-N18R3-VAL-L{layers}"
    ctx = {"top": "PLAIN-N18R3-VAL-TOP", "blob": _encode({"note": canary}, layers)}
    out = _run(tmp_path, json.dumps(ctx))
    _assert_plain_visible(out, "PLAIN-N18R3-VAL-TOP", canary)


@pytest.mark.parametrize("layers", range(1, 7), ids=lambda n: f"L{n}")
@pytest.mark.parametrize("form", ENVELOPE_FORMS)
def test_n18r3_double_04_encoded_envelope_value_inside_object(
    tmp_path: Path, form: str, layers: int
) -> None:
    """明文对象的值是编码后的信封 JSON 文本：密钥绝不出现（全局约束）；顶层明文是否保留见〔判断〕7。"""
    ctx = {"top": "PLAIN-N18R3-VAL-TOP", "blob": _encode(_envelope(form, f"VAL{layers}"), layers)}
    out = _run(tmp_path, json.dumps(ctx))
    _assert_no_secret(out)


# --------------------------------------------------------------------------
# 5. 真正的顶层加密信封（对照）
# --------------------------------------------------------------------------


@pytest.mark.parametrize("form", ENVELOPE_FORMS)
def test_n18r3_env_01_top_level_envelope_ignored(tmp_path: Path, form: str) -> None:
    out = _run(tmp_path, json.dumps(_envelope(form, "TOP")))
    _assert_envelope_ignored(out)


# --------------------------------------------------------------------------
# 合法明文边界：字面上不是信封的键/值
# --------------------------------------------------------------------------

NOT_ENVELOPE: list[tuple[str, dict[str, Any]]] = [
    ("encrypted-false", {"encrypted": False, "note": "PLAIN-N18R3-NE-1"}),
    ("_encrypted-false", {"_encrypted": False, "note": "PLAIN-N18R3-NE-2"}),
    ("key-name", {"key": "PLAIN-N18R3-NE-3"}),
    ("data-name", {"data": "PLAIN-N18R3-NE-4"}),
    ("encrypted_note-name", {"encrypted_note": "PLAIN-N18R3-NE-5"}),
]


@pytest.mark.parametrize("ctx", [c for _, c in NOT_ENVELOPE], ids=[i for i, _ in NOT_ENVELOPE])
def test_n18r3_boundary_01_not_envelope_renders(tmp_path: Path, ctx: dict[str, Any]) -> None:
    """契约字面：`_encrypted`/`encrypted` 须为 true，`_key`/`_data` 为精确键名；其余按明文渲染。"""
    canary = next(v for v in ctx.values() if isinstance(v, str))
    out = _run(tmp_path, json.dumps(ctx))
    _assert_plain_visible(out, canary)


@pytest.mark.parametrize("ctx", [c for _, c in NOT_ENVELOPE], ids=[i for i, _ in NOT_ENVELOPE])
def test_n18r3_boundary_02_not_envelope_nested_renders(tmp_path: Path, ctx: dict[str, Any]) -> None:
    """同上，但非信封对象嵌在第 2 层：不应被当作「嵌套加密对象」过滤。"""
    canary = next(v for v in ctx.values() if isinstance(v, str))
    out = _run(tmp_path, json.dumps({"top": "PLAIN-N18R3-NE-TOP", "inner": ctx}))
    _assert_plain_visible(out, "PLAIN-N18R3-NE-TOP", canary)


# --------------------------------------------------------------------------
# 契约未写清（不写断言或只写硬约束部分）
# --------------------------------------------------------------------------
# 〔判断〕
# 1. 数组里的信封成员：契约对 JSON 数组只说「去空白并渲染为单行摘要」，没说逐元素过滤嵌套
#    加密对象；因此 array_02/03 只断言密钥不出现（全局约束），不断言同数组明文兄弟保留
#    （实现可选择整组丢弃 audio_context 或逐元素过滤，都不违背字面）。
# 2. 嵌套加密对象的定义：§4.2「过滤…嵌套加密对象」未单独定义「加密对象」，本文件按 N18 顶层
#    信封定义（含 `_encrypted:true`/`encrypted:true`/`_key`/`_data` 任一）推广到嵌套层。
# 3. 双重编码字符串：契约没说 JSON 字符串是否要解包；内层是信封时，整体忽略还是渲染去掉密钥
#    后的残余，未写清，只断言密钥不出现。内层明文时 canary 是否以转义形式出现也未写，canary
#    选用无转义字符，二者都能命中。
# 4. 摘要渲染格式：对嵌套结构摘要应是扁平 `a.b: v`、原样 JSON 还是其他，契约只给了
#    `key: value; ...` 的顶层格式，本文件只断言 canary 子串出现、摘要单行。
# 5. `encrypted:false` 与 `_key`/`_data` 同时出现的优先级仍未写（沿用 r2〔判断〕5），未断言。
# 6. 深度与 MAX_AUDIO_CONTEXT_INPUT_CHARS：契约没有深度上限；极深嵌套（如数千层，触发
#    json.loads 递归限制）该如何处理未写，本文件只覆盖 1–8 层。
# 7. 明文对象的字符串值本身是编码后的信封 JSON 文本：契约没说是否要对字符串值解码检查；
#    只断言密钥不出现，不断言同对象其他明文保留与否。


# --------------------------------------------------------------------------
# accept070r3（Leo 2026-11-26，typeless-ingest-v1 §4.2「解码层数」）
# --------------------------------------------------------------------------
# 契约：多层 JSON 字符串编码要逐层解开，最多 64 层；64 层以内的合法明文无论在第几层都要保留；
# 超过 64 层 fail-closed 整条忽略，原因码 audio_context_too_deep。
#
# 〔事实〕每多编码一层，json.dumps 都要转义上一层的引号和反斜杠，长度约翻倍：一个 15 字符的
# canary 编码 14 层是 32 781 字符，15 层是 65 549 字符，已超过 §4.1 的
# MAX_AUDIO_CONTEXT_INPUT_CHARS = 65_536。所以经由公开入口（Typeless 库的 audio_context 列）
# 能送进去的合法输入最多只有 14 层：
#   - 「64 层以内保留」只能验证到 14 层，由下面的用例覆盖；
#   - 「超过 64 层整条忽略」需要 2^65 量级的输入，公开入口无法构造，不写断言；
#     原因码 audio_context_too_deep 在 read()/候选/入库三处输出面都看不到，也不断言。


def _max_layers_within_input_cap(value: Any, cap: int = 65_536) -> int:
    layers = 1
    while len(_encode(value, layers + 1)) <= cap:
        layers += 1
    return layers


_DEPTH64_XFAIL = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "accept070r3：fix070r3/write@7ab516c9 上，编码后输入约 4 000 字符以上（text 第 11 层起、"
        "object 第 10 层起）时不再逐层解码，而是把转义后的原串当摘要渲染并截到 1024 字符，明文 canary 丢失。"
        "〔判断〕实现偏离契约：typeless-ingest-v1 §4.2 规定 64 层以内合法明文无论在第几层都要保留，"
        "输入上限是 §4.1 的 65 536 字符，契约里没有更小的长度预算"
    ),
)
_DEPTH64_CASES = [
    pytest.param(kind, n, id=f"{kind}-L{n}",
                 marks=[_DEPTH64_XFAIL] if (kind == "text" and n >= 11) or (kind == "object" and n >= 10) else [])
    for kind in ("object", "text")
    for n in range(9, 15)
]


@pytest.mark.parametrize(("inner_kind", "layers"), _DEPTH64_CASES)
def test_n18r3_depth64_plain_kept_up_to_input_cap(tmp_path: Path, inner_kind: str, layers: int) -> None:
    """64 层以内的合法明文必须保留。公开输入能构造的最深层数受 65 536 字符上限约束（约 14 层）。"""
    canary = f"PLAIN-N18R3-D64-{inner_kind[0].upper()}{layers}"
    inner: Any = {"n": canary} if inner_kind == "object" else canary
    if layers > _max_layers_within_input_cap(inner):
        pytest.fail(f"构造错误：{layers} 层已超过输入上限（测试自身问题，不是产品问题）")
    out = _run(tmp_path, _encode(inner, layers))
    _assert_plain_visible(out, canary)


# --------------------------------------------------------------------------
# accept070r3（Leo 2026-11-26，typeless-ingest-v1 §4.2「括号嵌套深度」）
# --------------------------------------------------------------------------
# 契约：任一层解码出的 JSON 里，数组/对象嵌套超过 512 层时 fail-closed 整条忽略 audio_context
# （原因码 audio_context_too_deep，limit=nest_depth；公开输出面看不到，不断言）。
# 「512 层」从哪一层开始计数（顶层对象算不算第 1 层）契约没写，所以避开边界：取 400 层（明显以内）
# 和 600 层（明显超过）。明文 canary 放在顶层对象的第一个键，保证它在 1024 字符的摘要截断之前。


def _nested_arrays(depth: int) -> Any:
    leaf: Any = "PLAIN-N18R3-NEST-LEAF"
    for _ in range(depth):
        leaf = [leaf]
    return leaf


def test_n18r3_nest_400_within_limit_plain_kept(tmp_path: Path) -> None:
    """括号嵌套 400 层（< 512）：合法明文，顶层 canary 必须出现在摘要。"""
    ctx = {"a": "PLAIN-N18R3-NEST400", "b": _nested_arrays(400)}
    out = _run(tmp_path, json.dumps(ctx))
    _assert_plain_visible(out, "PLAIN-N18R3-NEST400")


def test_n18r3_nest_600_over_limit_whole_context_ignored(tmp_path: Path) -> None:
    """括号嵌套 600 层（> 512）：整条忽略 audio_context，text == refined_text，任何明文都不出现。"""
    ctx = {"a": "PLAIN-N18R3-NEST600", "b": _nested_arrays(600)}
    out = _run(tmp_path, json.dumps(ctx))
    assert len(out.records) == 1, f"期望 1 条记录，实际：{out.rendered_records}"
    assert out.text == REFINED, f"嵌套超限应整条忽略 audio_context。{_ctx(out)}"
    assert "PLAIN-N18R3-NEST600" not in out.everything, f"超限内容不应出现在任何输出面。{_ctx(out)}"
