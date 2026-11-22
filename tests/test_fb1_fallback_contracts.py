"""FB1 contract tests for ``MEMFW_FORCE_FALLBACK`` on the conv-v3 / dream side.

Covers both ``simple`` (``src/memfw/history/simple_fts.py``) and ``datasketch``
(``src/memfw/dream/dedup_lsh.py``) parameterized over ``mode in ["external", "fallback"]``.
Never hardcodes external library paths; reads ``MEMFW_SIMPLE_PATH`` from env.
"""

from __future__ import annotations

import builtins
import hashlib
import importlib
import os
import random
import sqlite3
import struct
import sys
import types
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import pytest

from memfw.conversations.adapter import SqliteStoreSource
from memfw.conversations.policy import SharePolicy
from memfw.conversations.share import ConversationShare
from memfw.conversations.store import ts_key
from memfw.dream.dedup_lsh import (
    EXPECTED_DATASKETCH_VERSION,
    LSH_THRESHOLD,
    MINHASH_NUM_PERM,
    MINHASH_PERMUTATION_SCHEME,
    MINHASH_SEED,
    dedup_lsh_candidates,
    optimal_lsh_params,
    probe_datasketch,
    sha1_hash32,
)
from memfw.fallback import forced
from memfw.history.conversations import ConversationStore, OptOut
from memfw.history.simple_fts import (
    SimpleUnavailable,
    plan_conversation_query,
    prepare_query,
    search_with_simple_fts,
    segment_with_library,
    simple_fts_path,
    sync_simple_fts,
    try_enable_simple,
)
from memfw.history.sources.base import ConversationRecord, SessionLocator, StoreRoot
from tests.conversation_fixtures import isolated_home, turn, write_store  # noqa: F401


@pytest.fixture(autouse=True)
def _auto_home(isolated_home: Path) -> Path:  # noqa: F811
    return isolated_home


def _library_file(path: str) -> str:
    if os.path.isfile(path):
        return path
    suffixed = f"{path}.dylib"
    if os.path.isfile(suffixed):
        return suffixed
    return ""


def _require_simple_library() -> str:
    path = os.environ.get("MEMFW_SIMPLE_PATH", "")
    if not path or not _library_file(path):
        pytest.skip("MEMFW_SIMPLE_PATH not set or missing")
    return path


def _guard_no_simple_loader(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[sqlite3.Connection], None]:
    calls: list[str] = []

    def boom_load_simple(connection: sqlite3.Connection, path: str) -> None:
        del connection
        calls.append(path)
        raise AssertionError(f"load_simple must not run when fallback is forced ({path})")

    def boom_loader(connection: sqlite3.Connection) -> None:
        del connection
        calls.append("<loader>")
        raise AssertionError("loader must not run when fallback is forced")

    monkeypatch.setattr("memfw.history.simple_fts.load_simple", boom_load_simple)
    return boom_loader


def _seed_chinese_batch(db_path: Path) -> Path:
    rows = [
        turn(
            "claude",
            "zh-trunc-1",
            1,
            "user",
            "多路检索的上下文窗口经常被裁剪，导致整体截断率偏高。",
            "2026-11-10T09:00:00Z",
        ),
        turn(
            "codex",
            "zh-mixed-4",
            1,
            "user",
            "DeepSeek 试跑时 conv-v2 标签验证失败，截断率统计也有波动。",
            "2026-11-13T12:00:00Z",
        ),
        turn(
            "codex",
            "partial-1",
            1,
            "user",
            "仅讨论知识库索引同步进度。",
            "2026-11-15T10:00:00Z",
        ),
        turn(
            "codex",
            "partial-2",
            1,
            "user",
            "正在设计知识库分块接口。",
            "2026-11-15T11:00:00Z",
        ),
        turn(
            "codex",
            "partial-4",
            1,
            "user",
            "完成知识库分块策略迁移方案评审。",
            "2026-11-14T08:00:00Z",
        ),
    ]
    return write_store(db_path, rows)


# -- 1. simple vs jieba (conv-v3 side) ----------------------------------------


@pytest.mark.parametrize("mode", ["external", "fallback"])
def test_fb1_simple_query_planning_and_loaders(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str
) -> None:
    if mode == "external":
        _require_simple_library()
        monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
        monkeypatch.delenv("MEMFW_USE_SIMPLE", raising=False)

        conn = sqlite3.connect(":memory:")
        try:
            loaded, reason = try_enable_simple(conn)
            assert (loaded, reason) == (True, "")
        finally:
            conn.close()

        segmented, prep_reason = prepare_query("为什么检索截断率过高")
        assert prep_reason == ""
        assert segmented.strip()

        plan = plan_conversation_query("为什么检索截断率过高")
        assert plan.tokenizer == "simple"
        assert plan.tokenizer_reason == ""
        assert plan.has_cjk is True
        assert plan.match_mode == "and_or_ranked"
        assert plan.simple_fts_query.strip()
        assert "检索" in plan.terms
        assert "截断" in plan.terms

        expr_plan = plan_conversation_query("(截断 OR jieduan) AND (检索 OR jiansuo)")
        assert expr_plan.tokenizer == "simple"
        assert expr_plan.tokenizer_reason == ""
        assert expr_plan.terms == ("截断", "检索")
        return

    # Fallback arm: keep MEMFW_SIMPLE_PATH set when present, force simple fallback.
    if not os.environ.get("MEMFW_SIMPLE_PATH"):
        bogus = tmp_path / "libsimple.dylib"
        bogus.write_bytes(b"not-loaded")
        monkeypatch.setenv("MEMFW_SIMPLE_PATH", str(bogus))
    monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "simple")
    boom_loader = _guard_no_simple_loader(monkeypatch)

    def boom_segment(query: str) -> str:
        raise AssertionError(f"segment must not run when forced: {query}")

    conn = sqlite3.connect(":memory:")
    try:
        assert try_enable_simple(conn, loader=boom_loader) == (False, "fallback_forced")
        assert try_enable_simple(conn, path=os.environ["MEMFW_SIMPLE_PATH"]) == (
            False,
            "fallback_forced",
        )
    finally:
        conn.close()

    kept, prep_reason = prepare_query("为什么检索截断率过高", segment=boom_segment)
    assert kept == "为什么检索截断率过高"
    assert prep_reason == "fallback_forced"

    with pytest.raises(SimpleUnavailable):
        segment_with_library("为什么检索截断率过高", loader=boom_loader)

    plan = plan_conversation_query(
        "为什么检索截断率过高",
        path=os.environ["MEMFW_SIMPLE_PATH"],
        loader=boom_loader,
    )
    assert plan.tokenizer == "jieba"
    assert plan.tokenizer_reason == "fallback_forced"
    assert plan.simple_fts_query == ""
    assert plan.has_cjk is True
    assert plan.match_mode == "and_or_ranked"
    assert "检索" in plan.terms
    assert "截断" in plan.terms
    assert "为什么" not in plan.terms

    expr_plan = plan_conversation_query(
        "(截断 OR jieduan) AND (检索 OR jiansuo)",
        loader=boom_loader,
    )
    assert expr_plan.tokenizer == "jieba"
    assert expr_plan.tokenizer_reason == "fallback_forced"
    assert expr_plan.simple_fts_query == ""
    assert expr_plan.terms == ("截断", "检索")

    # Non-existent library path still yields fallback_forced (never simple_unavailable).
    missing_plan = plan_conversation_query("为什么检索截断率过高", path=str(tmp_path / "missing"))
    assert missing_plan.tokenizer == "jieba"
    assert missing_plan.tokenizer_reason == "fallback_forced"


@pytest.mark.parametrize("mode", ["external", "fallback"])
def test_fb1_simple_sync_search_adapter_and_share_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    db_path = _seed_chinese_batch(tmp_path / "conversations.sqlite")
    loader: Callable[[sqlite3.Connection], None] | None = None

    if mode == "external":
        _require_simple_library()
        monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
        monkeypatch.delenv("MEMFW_USE_SIMPLE", raising=False)
    else:
        if not os.environ.get("MEMFW_SIMPLE_PATH"):
            bogus = tmp_path / "libsimple.dylib"
            bogus.write_bytes(b"not-loaded")
            monkeypatch.setenv("MEMFW_SIMPLE_PATH", str(bogus))
        monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "simple")
        loader = _guard_no_simple_loader(monkeypatch)

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        conn.create_function("memfw_ts_key", 1, ts_key, deterministic=True)
        synced = sync_simple_fts(db_path, conn, simple_loader=loader)
        plan_partial = plan_conversation_query("知识库分块策略迁移是什么时候决定的", loader=loader)
        fts_hits = search_with_simple_fts(
            db_path,
            conn,
            plan_partial,
            where_scope="1",
            scope_params=[],
            since_clause=None,
            since_value=None,
            ts_key_fn=ts_key,
            limit=10,
            offset=0,
            simple_loader=loader,
        )

    if mode == "external":
        assert synced is True
        assert simple_fts_path(db_path).is_file()
        assert plan_partial.tokenizer == "simple"
        assert plan_partial.tokenizer_reason == ""
        assert fts_hits is not None
        assert [str(row["session_id"]) for row in fts_hits] == [
            "partial-4",
            "partial-2",
            "partial-1",
        ]
    else:
        assert synced is False
        assert not simple_fts_path(db_path).exists()
        assert plan_partial.tokenizer == "jieba"
        assert plan_partial.tokenizer_reason == "fallback_forced"
        assert fts_hits is None

    adapter = SqliteStoreSource(db_path, simple_loader=loader)
    share = ConversationShare(adapter, SharePolicy(enabled=True), "operator")

    for query, expected_sessions in (
        ("为什么检索截断率过高", ["zh-trunc-1"]),
        ("conv-v2标签验证为什么失败", ["zh-mixed-4"]),
        ("知识库分块策略迁移是什么时候决定的", ["partial-4", "partial-2", "partial-1"]),
    ):
        adapter_hits = [hit.session_id for hit in adapter.search(query, limit=10)]
        share_res = share.search(query, limit=10)
        share_hits = [item["session_id"] for item in share_res["results"]]
        two_stage_hits = [
            item["session_id"]
            for item in share.search(query, mode="two_stage", limit=10)["sessions"]
        ]
        assert adapter_hits[: len(expected_sessions)] == expected_sessions
        assert share_hits[: len(expected_sessions)] == expected_sessions
        assert expected_sessions[0] in two_stage_hits


@pytest.mark.parametrize("mode", ["external", "fallback"])
def test_fb1_store_ingest_respects_forced_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    class _SingleTurnReader:
        agent = "codex"
        default_roots: tuple[str, ...] = ()
        parser_version = "1"
        append_only = True

        def sessions(self, root: Path) -> Any:
            yield SessionLocator(
                agent="codex", path=root / "s1.jsonl", key="s1.jsonl", session_id="s1"
            )

        def read(self, locator: SessionLocator, *, after: int = -1) -> Any:
            if after < 0:
                yield ConversationRecord(
                    agent="codex",
                    session_id=locator.session_id,
                    offset=0,
                    turn=0,
                    role="user",
                    text="知识库分块策略迁移已经完成。",
                    timestamp="2026-11-22T00:00:00Z",
                )

    raw_root = tmp_path / "raw"
    raw_root.mkdir()
    store_db = tmp_path / "data" / "conversations.sqlite"

    if mode == "external":
        _require_simple_library()
        monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
        monkeypatch.delenv("MEMFW_USE_SIMPLE", raising=False)
        ConversationStore(store_db, optout=OptOut()).ingest(
            _SingleTurnReader(), [StoreRoot(raw_root)]
        )
        assert simple_fts_path(store_db).is_file()
        return

    if not os.environ.get("MEMFW_SIMPLE_PATH"):
        bogus = tmp_path / "libsimple.dylib"
        bogus.write_bytes(b"not-loaded")
        monkeypatch.setenv("MEMFW_SIMPLE_PATH", str(bogus))
    monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "simple")
    loader = _guard_no_simple_loader(monkeypatch)
    ConversationStore(store_db, optout=OptOut(), simple_loader=loader).ingest(
        _SingleTurnReader(), [StoreRoot(raw_root)]
    )
    assert not simple_fts_path(store_db).exists()


@pytest.mark.parametrize("mode", ["external", "fallback"])
def test_fb1_known_difference_pinyin_yunceng_to_hanzi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Known difference: pinyin ``yunceng`` matches ``云层`` on external ``simple``, not fallback.

    Reason: ``search_with_simple_fts`` uses ``libsimple``'s ``simple_query("yunceng")``
    which expands pinyin prefixes against FTS5 ``tokenize='simple'``. When
    ``MEMFW_FORCE_FALLBACK=simple`` is set, ``search_with_simple_fts`` returns ``None``
    and the ``jieba`` + ``LIKE`` fallback searches literal ``%yunceng%``, which cannot
    match Hanzi ``云层`` (and ``SqliteStoreSource.search`` also keeps pure-ASCII queries
    on literal ``LIKE`` so ``%``/``_`` remain escaped).
    """

    db_path = write_store(
        tmp_path / "conversations.sqlite",
        [
            turn(
                "codex",
                "zh-cloud",
                1,
                "user",
                "云层分布实验已经完成记录。",
                "2026-11-10T09:00:00Z",
            ),
            turn(
                "codex",
                "zh-other",
                1,
                "user",
                "终端长日志挤占了分窗预算。",
                "2026-11-11T09:00:00Z",
            ),
        ],
    )
    if mode == "external":
        _require_simple_library()
        monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
        monkeypatch.delenv("MEMFW_USE_SIMPLE", raising=False)
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.create_function("memfw_ts_key", 1, ts_key, deterministic=True)
            assert sync_simple_fts(db_path, conn) is True
            hits = search_with_simple_fts(
                db_path,
                conn,
                plan_conversation_query("yunceng"),
                where_scope="1",
                scope_params=[],
                since_clause=None,
                since_value=None,
                ts_key_fn=ts_key,
                limit=10,
                offset=0,
            )
        assert hits is not None
        assert [str(row["session_id"]) for row in hits] == ["zh-cloud"]
        return

    if not os.environ.get("MEMFW_SIMPLE_PATH"):
        bogus = tmp_path / "libsimple.dylib"
        bogus.write_bytes(b"not-loaded")
        monkeypatch.setenv("MEMFW_SIMPLE_PATH", str(bogus))
    monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "simple")
    loader = _guard_no_simple_loader(monkeypatch)

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        conn.create_function("memfw_ts_key", 1, ts_key, deterministic=True)
        assert sync_simple_fts(db_path, conn, simple_loader=loader) is False
        hits = search_with_simple_fts(
            db_path,
            conn,
            plan_conversation_query("yunceng", loader=loader),
            where_scope="1",
            scope_params=[],
            since_clause=None,
            since_value=None,
            ts_key_fn=ts_key,
            limit=10,
            offset=0,
            simple_loader=loader,
        )
    assert hits is None
    adapter = SqliteStoreSource(db_path, simple_loader=loader)
    share = ConversationShare(adapter, SharePolicy(enabled=True), "operator")
    assert adapter.search("yunceng", limit=10) == []
    assert share.search("yunceng", limit=10)["results"] == []


# -- 2. datasketch vs pure Python MinHash -------------------------------------


def _bilingual_dedup_batch() -> list[dict[str, Any]]:
    return [
        # Near-dups (Chinese)
        {
            "id": "zh-near-1",
            "topic": "optics",
            "okf_status": "stable",
            "text": "相位 裕度 校准 实验 已经 全部 完成 通过 验收",
        },
        {
            "id": "zh-near-2",
            "topic": "optics",
            "okf_status": "stable",
            "text": "相位裕度校准实验已经全部完成通过验收啦",
        },
        # Near-dups (Bilingual)
        {
            "id": "bi-near-1",
            "topic": "dedup",
            "okf_status": "stable",
            "text": "MinHash LSH 去重策略锁定 sha1 哈希方案避免索引漂移",
        },
        {
            "id": "bi-near-2",
            "topic": "dedup",
            "okf_status": "stable",
            "text": "MinHash LSH 去重 策略 锁定 sha1 哈希方案避免索引漂移问题",
        },
        # Exact dups after NFKC + whitespace + case folding
        {
            "id": "exact-1",
            "topic": "cache",
            "okf_status": "stable",
            "text": "Shared Build Cache Lives In ＭｅｍＦＷ 工作区 目录",
        },
        {
            "id": "exact-2",
            "topic": "cache",
            "okf_status": "stable",
            "text": "shared build cache lives in memfw 工作区目录",
        },
        # OKF conflict pair (stable vs deprecated on same topic -> never merged)
        {
            "id": "okf-stable",
            "topic": "policy",
            "okf_status": "stable",
            "text": "记忆 晋升 策略 必须 人工 复核 后 写入 主库",
        },
        {
            "id": "okf-deprecated",
            "topic": "policy",
            "okf_status": "deprecated",
            "text": "记忆晋升策略必须人工复核后写入主库",
        },
        # Non-dups
        {
            "id": "nondup-zh",
            "topic": "audio",
            "okf_status": "stable",
            "text": "音频降噪模块采用自适应滤波算法处理环境杂音",
        },
        {
            "id": "nondup-en",
            "topic": "net",
            "okf_status": "stable",
            "text": "HTTP proxy pool handles exponential backoff on transient timeouts.",
        },
    ]


def _candidate_signature(candidates: list[Any]) -> list[tuple[Any, ...]]:
    return [
        (
            cand.operation,
            cand.action,
            list(cand.memory_ids),
            cand.oid,
            cand.changes["exact_jaccard"],
            dict(cand.changes["per_step_scores"]["step_1_shingle"]),
        )
        for cand in candidates
    ]


def _guard_no_datasketch_import(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__
    real_import_module = importlib.import_module

    def guarded_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "datasketch" or name.startswith("datasketch."):
            raise AssertionError(f"datasketch import attempted while forced: {name}")
        return real_import(name, *args, **kwargs)

    def guarded_import_module(name: str, package: str | None = None) -> Any:
        if name == "datasketch" or name.startswith("datasketch."):
            raise AssertionError("importlib.import_module('datasketch') called while forced")
        return real_import_module(name, package)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    monkeypatch.setattr(importlib, "import_module", guarded_import_module)


def _make_spec_datasketch_standin(
    *, signature_kind: Literal["affine32", "standard"]
) -> types.ModuleType:
    """In-process spec-faithful ``datasketch==2.0.0`` stand-in (independent of BuiltinMinHash)."""

    mersenne_prime = (1 << 61) - 1
    max_hash = (1 << 32) - 1
    uint32_mask = 0xFFFFFFFF

    module = types.ModuleType("datasketch")
    module.__version__ = EXPECTED_DATASKETCH_VERSION  # type: ignore[attr-defined]

    def _fmix(val: int) -> int:
        h = val & uint32_mask
        h ^= h >> 16
        h = (h * 0x85EBCA6B) & uint32_mask
        h ^= h >> 13
        h = (h * 0xC2B2AE35) & uint32_mask
        h ^= h >> 16
        return h

    def _affine32_pairs(num_perm: int, seed: int) -> list[tuple[int, int]]:
        pairs: list[tuple[int, int]] = []
        for idx in range(num_perm):
            digest = hashlib.sha1(f"memfw-affine32:{seed}:{idx}".encode("ascii")).digest()
            slope = (int.from_bytes(digest[:4], "little", signed=False) | 1) & uint32_mask
            offset = int.from_bytes(digest[4:8], "little", signed=False) & uint32_mask
            pairs.append((slope, offset))
        return pairs

    def _mersenne_pairs(num_perm: int, seed: int) -> list[tuple[int, int]]:
        rng = random.Random(seed)
        return [
            (rng.randrange(1, mersenne_prime), rng.randrange(0, mersenne_prime))
            for _ in range(num_perm)
        ]

    class _BaseStandinMinHash:
        def __init__(
            self,
            num_perm: int,
            seed: int,
            hashfunc: Callable[[bytes], int],
            *,
            use_affine32: bool,
        ) -> None:
            self.num_perm = num_perm
            self.seed = seed
            self.hashfunc = hashfunc
            self._use_affine32 = use_affine32
            self._pairs = (
                _affine32_pairs(num_perm, seed)
                if use_affine32
                else _mersenne_pairs(num_perm, seed)
            )
            self.hashvalues: list[int] = [max_hash] * num_perm

        def update(self, value: bytes) -> None:
            hv = self.hashfunc(value)
            if self._use_affine32:
                mixed = _fmix(hv)
                for idx, (a, b) in enumerate(self._pairs):
                    cand = (a * mixed + b) & uint32_mask
                    if cand < self.hashvalues[idx]:
                        self.hashvalues[idx] = cand
            else:
                for idx, (a, b) in enumerate(self._pairs):
                    cand = ((a * hv + b) % mersenne_prime) & max_hash
                    if cand < self.hashvalues[idx]:
                        self.hashvalues[idx] = cand

        def jaccard(self, other: _BaseStandinMinHash) -> float:
            same = sum(
                1
                for left, right in zip(self.hashvalues, other.hashvalues, strict=True)
                if left == right
            )
            return same / len(self.hashvalues)

    if signature_kind == "affine32":

        class SpecMinHash(_BaseStandinMinHash):
            def __init__(
                self,
                num_perm: int = MINHASH_NUM_PERM,
                seed: int = MINHASH_SEED,
                hashfunc: Callable[[bytes], int] = sha1_hash32,
                scheme: str = MINHASH_PERMUTATION_SCHEME,
            ) -> None:
                if scheme != MINHASH_PERMUTATION_SCHEME:
                    raise ValueError(f"unsupported scheme: {scheme}")
                super().__init__(num_perm, seed, hashfunc, use_affine32=True)

    else:

        class SpecMinHash(_BaseStandinMinHash):  # type: ignore[no-redef]
            def __init__(
                self,
                num_perm: int = MINHASH_NUM_PERM,
                seed: int = MINHASH_SEED,
                hashfunc: Callable[[bytes], int] = sha1_hash32,
            ) -> None:
                super().__init__(num_perm, seed, hashfunc, use_affine32=False)

    class SpecMinHashLSH:
        def __init__(
            self,
            threshold: float = LSH_THRESHOLD,
            num_perm: int = MINHASH_NUM_PERM,
        ) -> None:
            bands, rows = optimal_lsh_params(threshold, num_perm)
            self.b = bands
            self.r = rows
            self._fmt = f"<{rows}I"
            self._tables: list[dict[bytes, list[str]]] = [defaultdict(list) for _ in range(bands)]

        def _keys(self, mh: _BaseStandinMinHash) -> list[bytes]:
            return [
                struct.pack(self._fmt, *mh.hashvalues[i * self.r : (i + 1) * self.r])
                for i in range(self.b)
            ]

        def insert(self, key: str, mh: _BaseStandinMinHash) -> None:
            for table, band_key in zip(self._tables, self._keys(mh), strict=True):
                table[band_key].append(key)

        def query(self, mh: _BaseStandinMinHash) -> list[str]:
            found: set[str] = set()
            for table, band_key in zip(self._tables, self._keys(mh), strict=True):
                found.update(table.get(band_key, ()))
            return sorted(found)

    module.MinHash = SpecMinHash  # type: ignore[attr-defined]
    module.MinHashLSH = SpecMinHashLSH  # type: ignore[attr-defined]
    return module


@pytest.mark.parametrize("mode", ["external", "fallback"])
def test_fb1_datasketch_real_package_or_builtin(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    batch = _bilingual_dedup_batch()

    if mode == "external":
        monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
        try:
            real_ds = importlib.import_module("datasketch")
        except ImportError:
            pytest.skip("datasketch==2.0.0 not installed (awaiting Leo approval)")
        if getattr(real_ds, "__version__", None) != EXPECTED_DATASKETCH_VERSION:
            pytest.skip("datasketch==2.0.0 not installed (awaiting Leo approval)")

        probe = probe_datasketch()
        assert probe["available"] is True
        assert probe["usable"] is True
        assert probe["backend"] == "datasketch"
        assert probe["fallback_reason"] is None

        ext_cands, ext_report = dedup_lsh_candidates(batch)
        assert ext_report["dedup_backend"] == "datasketch"
        assert ext_report["fallback_reason"] is None

        monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "datasketch")
        fb_cands, _ = dedup_lsh_candidates(batch)
        assert _candidate_signature(ext_cands) == _candidate_signature(fb_cands)
        return

    monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "datasketch")
    assert forced("datasketch") is True
    _guard_no_datasketch_import(monkeypatch)

    probe = probe_datasketch()
    assert probe["available"] is False
    assert probe["usable"] is False
    assert probe["backend"] == "builtin_minhash_lsh"
    assert probe["fallback_reason"] == "fallback_forced"

    cands, report = dedup_lsh_candidates(batch)
    assert report["dedup_backend"] == "builtin_minhash_lsh"
    assert report["fallback_reason"] == "fallback_forced"
    assert report["skipped_conflict_pairs"] >= 1
    assert [cand.memory_ids for cand in cands] == [
        ["zh-near-1", "zh-near-2"],
        ["bi-near-1", "bi-near-2"],
        ["exact-1", "exact-2"],
    ]
    for cand in cands:
        assert cand.changes["dedup_backend"] == "builtin_minhash_lsh"
        assert cand.changes["fallback_reason"] == "fallback_forced"


@pytest.mark.parametrize("signature_kind", ["affine32", "standard"])
@pytest.mark.parametrize("mode", ["external", "fallback"])
def test_fb1_datasketch_standin_parity_and_switch(
    monkeypatch: pytest.MonkeyPatch,
    signature_kind: Literal["affine32", "standard"],
    mode: str,
) -> None:
    batch = _bilingual_dedup_batch()
    standin = _make_spec_datasketch_standin(signature_kind=signature_kind)
    monkeypatch.setitem(sys.modules, "datasketch", standin)

    # Capture external baseline for cross-arm candidate parity assertion.
    monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
    ext_probe = probe_datasketch()
    assert ext_probe["available"] is True
    assert ext_probe["usable"] is True
    assert ext_probe["backend"] == "datasketch"
    assert ext_probe["fallback_reason"] is None
    assert ext_probe["scheme_accepted"] is (signature_kind == "affine32")
    assert ext_probe["hashfunc_accepted"] is True
    ext_cands, ext_report = dedup_lsh_candidates(batch)
    assert ext_report["dedup_backend"] == "datasketch"
    assert ext_report["datasketch_version"] == EXPECTED_DATASKETCH_VERSION
    assert ext_report["fallback_reason"] is None
    assert ext_report["permutation_scheme"] == (
        "affine32" if signature_kind == "affine32" else "default_unverified"
    )
    assert ext_report["skipped_conflict_pairs"] >= 1

    if mode == "external":
        assert [cand.memory_ids for cand in ext_cands] == [
            ["zh-near-1", "zh-near-2"],
            ["bi-near-1", "bi-near-2"],
            ["exact-1", "exact-2"],
        ]
        return

    monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "datasketch")
    _guard_no_datasketch_import(monkeypatch)

    fb_probe = probe_datasketch()
    assert fb_probe["available"] is False
    assert fb_probe["usable"] is False
    assert fb_probe["backend"] == "builtin_minhash_lsh"
    assert fb_probe["fallback_reason"] == "fallback_forced"

    fb_cands, fb_report = dedup_lsh_candidates(batch)
    assert fb_report["dedup_backend"] == "builtin_minhash_lsh"
    assert fb_report["fallback_reason"] == "fallback_forced"
    assert fb_report["skipped_conflict_pairs"] == ext_report["skipped_conflict_pairs"]
    for cand in fb_cands:
        assert cand.changes["dedup_backend"] == "builtin_minhash_lsh"
        assert cand.changes["fallback_reason"] == "fallback_forced"

    assert _candidate_signature(fb_cands) == _candidate_signature(ext_cands)
