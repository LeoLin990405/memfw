"""070-N18 独立验收：只有 ``_key`` 或只有 ``_data`` 的 audio_context 加密信封。

条目：070-N18（裁定单 inbox/rulings-070-080-20261125.md，Leo 2026-11-25 选 A）。
契约：<inbox>/contracts/typeless-ingest-v1.md §4.2（第 63 行）
「加密信封（JSON 对象含 "_encrypted": true、"encrypted": true，或含 "_key"、"_data"
任一个）：严格忽略，永不输出密文或密钥到任何字段。」并结合 §4.2 摘要拼接规则
（无摘要时 ``ConversationRecord.text`` 等于清洗后的 ``refined_text``）、§5 read()、
§6.2 候选生成（title/body/external_ref 等）。

独立性：本文件由测试方编写，只读契约、裁定单和已有验收测试
（test_typeless_gaps_mx15.py / test_typeless_ingest_independent_kimi_20261122.py，
夹具代码复制而非 import）；未阅读 src/ 下任何实现代码。

观测面：read() 产出的每个 ConversationRecord 全部字段、memory_candidates_from_records
产出的候选载荷全部内容、ConversationStore.ingest 写出的所有文件字节。
数据全部合成，位于 tmp_path；HOME 指向 tmp；网络 fail-closed；代理变量清空。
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

REFINED = "spoken-n18"
CANARY = "CANARY-N18"
KEY_CANARY = "CANARY-N18-KEY-7f3a"
DATA_CANARY = "CANARY-N18-DATA-9c1e"
SIB_CANARY = "CANARY-N18-SIB-4b2d"
PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


# --------------------------------------------------------------------------
# helpers（复制自已有验收测试的夹具思路，不 import）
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
        raise AssertionError("070-N18 acceptance attempted a socket/network call")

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
    return SimpleNamespace(
        records=records,
        candidates=candidates,
        rendered_records=rendered_records,
        rendered_candidates=rendered_candidates,
        rendered_store=rendered_store,
        everything="\n".join((rendered_records, rendered_candidates, rendered_store)),
    )


def _assert_envelope_ignored(out: SimpleNamespace) -> None:
    assert len(out.records) == 1, f"期望 1 条记录，实际：{out.rendered_records}"
    rec = out.records[0]
    assert rec.text == REFINED, (
        f"信封应整体忽略、不附加 [audio_context] 摘要；实际 text={rec.text!r}；"
        f"records={out.rendered_records}"
    )
    assert "[audio_context]" not in out.rendered_candidates, (
        f"候选正文不应含 [audio_context]：{out.rendered_candidates}"
    )
    assert CANARY not in out.rendered_records, f"records 泄露 canary：{out.rendered_records}"
    assert CANARY not in out.rendered_candidates, f"候选泄露 canary：{out.rendered_candidates}"
    assert CANARY not in out.rendered_store, f"入库文件泄露 canary；records={out.rendered_records}"


# --------------------------------------------------------------------------
# 对照（正例）：证明渲染可观测
# --------------------------------------------------------------------------


def test_n18_ctrl_01_plain_json_object_renders_into_summary(tmp_path: Path) -> None:
    """§4.2 明文 JSON 对象：不含信封键时，明文值进入 [audio_context] 摘要与候选正文。"""
    ctx = {"label": "visible-ctrl-n18", "note": SIB_CANARY}
    out = _run(tmp_path, json.dumps(ctx))
    assert len(out.records) == 1, out.rendered_records
    text = out.records[0].text
    assert text.startswith(f"{REFINED}\n[audio_context] "), f"实际 text={text!r}"
    assert "visible-ctrl-n18" in text and SIB_CANARY in text, f"实际 text={text!r}"
    assert SIB_CANARY in out.rendered_candidates, f"候选={out.rendered_candidates}"
    assert SIB_CANARY in out.rendered_store, "对照明文值应进入入库文件"


def test_n18_ctrl_02_key_and_data_together_ignored(tmp_path: Path) -> None:
    """§4.2 既有语义：`_key` 与 `_data` 同时存在仍整体忽略。"""
    ctx = {"_key": KEY_CANARY, "_data": DATA_CANARY}
    _assert_envelope_ignored(_run(tmp_path, json.dumps(ctx)))


# --------------------------------------------------------------------------
# 反例（070-N18 新语义）：任一键存在即信封
# --------------------------------------------------------------------------

ODD_VALUES: list[tuple[str, Any]] = [
    ("null", None),
    ("empty", ""),
    ("blank", "  \t "),
    ("int", 12345),
    ("float", 1.5),
    ("bool-false", False),
    ("list", ["x", 1]),
    ("dict", {"inner": "v"}),
]


@pytest.mark.parametrize("marker", ["_key", "_data"])
def test_n18_neg_01_marker_alone(tmp_path: Path, marker: str) -> None:
    """只有 `_key` / 只有 `_data`（值为 canary 字符串）：整体忽略，canary 不出现在任何输出。"""
    value = KEY_CANARY if marker == "_key" else DATA_CANARY
    _assert_envelope_ignored(_run(tmp_path, json.dumps({marker: value})))


@pytest.mark.parametrize("marker", ["_key", "_data"])
def test_n18_neg_02_marker_with_plaintext_siblings(tmp_path: Path, marker: str) -> None:
    """`_key`/`_data` + 其他明文键（含 cwd/project）：整个对象作信封忽略，兄弟明文也不渲染。"""
    value = KEY_CANARY if marker == "_key" else DATA_CANARY
    ctx = {
        marker: value,
        "label": SIB_CANARY,
        "cwd": f"/synthetic/{SIB_CANARY}/work",
        "project": SIB_CANARY,
    }
    out = _run(tmp_path, json.dumps(ctx))
    _assert_envelope_ignored(out)
    rec = out.records[0]
    assert rec.cwd == "" and rec.project == "", (
        f"信封整体忽略，不应取 cwd/project；实际 cwd={rec.cwd!r} project={rec.project!r}"
    )


@pytest.mark.parametrize("value", [v for _, v in ODD_VALUES], ids=[i for i, _ in ODD_VALUES])
@pytest.mark.parametrize("marker", ["_key", "_data"])
def test_n18_neg_03_marker_any_value_is_envelope(tmp_path: Path, marker: str, value: Any) -> None:
    """键存在即信封，值为 null/""/空白/数字/布尔/列表/对象都不影响；兄弟明文 canary 不得渲染。"""
    ctx = {marker: value, "note": SIB_CANARY}
    _assert_envelope_ignored(_run(tmp_path, json.dumps(ctx)))


@pytest.mark.parametrize("marker", ["_key", "_data"])
def test_n18_neg_04_marker_value_object_holding_canary(tmp_path: Path, marker: str) -> None:
    """值为嵌套对象/列表且内含 canary：同样整体忽略，不泄露内部值。"""
    ctx = {marker: {"k": KEY_CANARY, "arr": [DATA_CANARY]}}
    _assert_envelope_ignored(_run(tmp_path, json.dumps(ctx)))


# --------------------------------------------------------------------------
# 契约未写清（不写断言）
# --------------------------------------------------------------------------
# 〔判断〕以下各点契约 §4.2 没写清，本文件不做断言：
# 1. 键名变体：`_KEY`、`_Key`、`key`、`data`、带空白的 `" _key"` / `"_key "` 是否算信封键。
#    契约字面只写 `"_key"`、`"_data"`，未说大小写/去空白规则。
# 2. 嵌套位置：§4.2 明文 JSON 规则写「过滤空值与嵌套加密对象」，但未说明「嵌套加密对象」
#    是否沿用 070-N18 的「`_key`/`_data` 任一个」定义（既有测试只覆盖嵌套 `_key`+`_data`）。
#    因此 `{"label": "x", "inner": {"_key": "..."}}` 中 inner 只有一个键时是否过滤，未断言。
# 3. JSON 数组里的信封：`[{"_key": "..."}]` 走「JSON 数组 → 单行摘要」还是逐元素过滤，未写。
# 4. refined_text 列：§3.3(2) 只把 `_encrypted`/`encrypted` 为 true 的 refined_text 当信封；
#    只有 `_key` 或 `_data` 的 refined_text JSON 是否跳过，N18 未扩展到 §3.3，未断言。
# 5. 信封键与 `_encrypted: false` 同时出现的优先级未写
#    （如 `{"_key": "...", "_encrypted": false}`）；
#    按「含任一个」字面应仍算信封，但属推断，未单独断言。
# 6. 字符串形式的 JSON（audio_context 为 `"\"{\\\"_key\\\": ...}\""` 二次编码）是否解包检查，未写。
