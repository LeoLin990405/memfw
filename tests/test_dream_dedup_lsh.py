"""Unit and contract tests for K4 MinHash+LSH deduplication (locked ``sha1`` scheme)."""

from __future__ import annotations

import hashlib
import json
import re
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from memfw.dream.dedup_lsh import (
    EXPECTED_DATASKETCH_VERSION,
    LSH_THRESHOLD,
    MINHASH_HASHFUNC_NAME,
    MINHASH_NUM_PERM,
    MINHASH_PERMUTATION_SCHEME,
    MINHASH_SCHEME,
    MINHASH_SEED,
    SHINGLE_CHAR_N,
    BuiltinMinHash,
    BuiltinMinHashLSH,
    dedup_lsh_candidates,
    exact_jaccard,
    optimal_lsh_params,
    probe_datasketch,
    sha1_hash32,
    shingle_text,
)
from memfw.dream.stage import DreamStageError
from memfw.dream.v0 import dream_lock, memory_candidates, retrieval_experience, run_dream_v0


def _legacy_features(text: str) -> set[str]:
    """Previous K4 v0 baseline feature extractor (word + CJK bigrams, threshold 0.8)."""

    ascii_words = set(re.findall(r"[a-z0-9_]+", text.casefold()))
    compact = "".join(re.findall(r"[一-鿿]", text))
    bigrams = {compact[index : index + 2] for index in range(max(0, len(compact) - 1))}
    return ascii_words | bigrams


def _legacy_pairwise_merges(
    rows: list[dict[str, Any]], *, threshold: float = 0.8
) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for left_idx, left in enumerate(rows):
        left_features = _legacy_features(str(left["text"]))
        for right in rows[left_idx + 1 :]:
            right_features = _legacy_features(str(right["text"]))
            union = left_features | right_features
            sim = len(left_features & right_features) / len(union) if union else 0.0
            if sim >= threshold:
                pairs.add((str(left["id"]), str(right["id"])))
    return pairs


def _make_fake_datasketch(
    *,
    version: str = EXPECTED_DATASKETCH_VERSION,
    record_calls: list[dict[str, Any]] | None = None,
    fail_on: str | None = None,
    accept_scheme: bool = True,
    accept_hashfunc: bool = True,
) -> types.ModuleType:
    """Build an in-memory fake ``datasketch`` module backed by locked BuiltinMinHash/LSH."""

    module = types.ModuleType("datasketch")
    module.__version__ = version  # type: ignore[attr-defined]

    if accept_scheme and accept_hashfunc:

        class FakeMinHash:
            def __init__(
                self,
                num_perm: int = MINHASH_NUM_PERM,
                seed: int = MINHASH_SEED,
                hashfunc: Any = None,
                scheme: str = MINHASH_PERMUTATION_SCHEME,
            ) -> None:
                if record_calls is not None:
                    record_calls.append(
                        {
                            "kind": "MinHash",
                            "num_perm": num_perm,
                            "seed": seed,
                            "hashfunc": hashfunc,
                            "scheme": scheme,
                        }
                    )
                if fail_on == "minhash_init":
                    raise RuntimeError("injected MinHash init failure")
                self._inner = BuiltinMinHash(
                    num_perm=num_perm,
                    seed=seed,
                    hashfunc=hashfunc or sha1_hash32,
                    scheme=scheme,
                )

            def update(self, value: bytes) -> None:
                self._inner.update(value)

            def jaccard(self, other: FakeMinHash) -> float:
                return self._inner.jaccard(other._inner)

    elif accept_hashfunc:

        class FakeMinHash:  # type: ignore[no-redef]
            def __init__(
                self,
                num_perm: int = MINHASH_NUM_PERM,
                seed: int = MINHASH_SEED,
                hashfunc: Any = None,
            ) -> None:
                if record_calls is not None:
                    record_calls.append(
                        {
                            "kind": "MinHash",
                            "num_perm": num_perm,
                            "seed": seed,
                            "hashfunc": hashfunc,
                        }
                    )
                self._inner = BuiltinMinHash(
                    num_perm=num_perm,
                    seed=seed,
                    hashfunc=hashfunc or sha1_hash32,
                    scheme=MINHASH_PERMUTATION_SCHEME,
                )

            def update(self, value: bytes) -> None:
                self._inner.update(value)

            def jaccard(self, other: FakeMinHash) -> float:
                return self._inner.jaccard(other._inner)

    else:

        class FakeMinHash:  # type: ignore[no-redef]
            def __init__(self, num_perm: int = MINHASH_NUM_PERM) -> None:
                self._inner = BuiltinMinHash(num_perm=num_perm)

            def update(self, value: bytes) -> None:
                self._inner.update(value)

            def jaccard(self, other: FakeMinHash) -> float:
                return self._inner.jaccard(other._inner)

    class FakeMinHashLSH:
        def __init__(
            self, threshold: float = LSH_THRESHOLD, num_perm: int = MINHASH_NUM_PERM
        ) -> None:
            if record_calls is not None:
                record_calls.append(
                    {"kind": "MinHashLSH", "threshold": threshold, "num_perm": num_perm}
                )
            self._inner = BuiltinMinHashLSH(threshold=threshold, num_perm=num_perm)
            self.b = self._inner.b
            self.r = self._inner.r

        def insert(self, key: str, minhash: Any) -> None:
            if fail_on == "lsh_insert":
                raise RuntimeError("injected MinHashLSH insert failure")
            self._inner.insert(key, minhash._inner)

        def query(self, minhash: Any) -> list[str]:
            if fail_on == "lsh_query":
                raise RuntimeError("injected MinHashLSH query failure")
            return self._inner.query(minhash._inner)

    module.MinHash = FakeMinHash  # type: ignore[attr-defined]
    module.MinHashLSH = FakeMinHashLSH  # type: ignore[attr-defined]
    return module


def test_locked_constants_and_deterministic_sha1_hash() -> None:
    assert EXPECTED_DATASKETCH_VERSION == "2.0.0"
    assert MINHASH_HASHFUNC_NAME == "sha1"
    assert MINHASH_SCHEME == "sha1"
    assert MINHASH_PERMUTATION_SCHEME == "affine32"
    assert MINHASH_NUM_PERM == 128
    assert LSH_THRESHOLD == 0.7
    assert SHINGLE_CHAR_N == 3
    assert optimal_lsh_params(LSH_THRESHOLD, MINHASH_NUM_PERM) == (14, 9)

    sample = "相位裕度".encode()
    expected = int.from_bytes(hashlib.sha1(sample).digest()[:4], "little", signed=False)
    assert sha1_hash32(sample) == expected

    # Short strings (< n) still yield one deterministic shingle; CJK spacing collapses cleanly.
    assert shingle_text("去重") == ("去重",)
    assert shingle_text("相位 裕度 实验") == shingle_text("相位裕度实验")


def test_builtin_bilingual_near_duplicate_detection_and_zero_text_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "datasketch", raising=False)
    # Also simulate import failure cleanly even if datasketch were present globally.
    import builtins

    real_import = builtins.__import__

    def no_datasketch(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "datasketch":
            raise ImportError("No module named 'datasketch'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_datasketch)

    rows = [
        {
            "id": "zh-1",
            "topic": "lumen",
            "okf_status": "stable",
            "text": "相位 裕度 实验 已经 完成",
        },
        {
            "id": "zh-2",
            "topic": "lumen",
            "okf_status": "stable",
            "text": "相位裕度实验已经完成了",
        },
        {
            "id": "bi-1",
            "topic": "dedup",
            "okf_status": "stable",
            "text": "Use sha1 scheme for MinHash LSH 去重索引策略",
        },
        {
            "id": "bi-2",
            "topic": "dedup",
            "okf_status": "stable",
            "text": "Use sha1 scheme in MinHash LSH 去重 索引策略",
        },
        {
            "id": "en-1",
            "topic": "cache",
            "okf_status": "stable",
            "text": "The build cache lives in the shared volume.",
        },
        {
            "id": "en-2",
            "topic": "cache",
            "okf_status": "stable",
            "text": "The build cache lives in the shared volume, really.",
        },
        {
            "id": "unrelated",
            "topic": "lumen",
            "okf_status": "deprecated",
            "text": "完全不同的另一条记忆记录",
        },
        {
            "id": "zh-conflict-dup",
            "topic": "lumen",
            "okf_status": "deprecated",
            "text": "相位裕度实验已经完成",
        },
    ]

    candidates, report = dedup_lsh_candidates(rows)
    pairs = {tuple(candidate.memory_ids) for candidate in candidates}
    assert ("zh-1", "zh-2") in pairs
    assert ("bi-1", "bi-2") in pairs
    assert ("en-1", "en-2") in pairs
    assert all("unrelated" not in pair for pair in pairs)
    # OKF stable vs deprecated conflict pair must NOT be merged.
    assert ("zh-1", "zh-conflict-dup") not in pairs

    assert report["dedup_backend"] == "builtin_minhash_lsh"
    assert report["hash_scheme"] == "sha1"
    assert report["permutation_scheme"] == "affine32"
    assert report["fallback_reason"] == "datasketch_not_installed"
    assert report["bands"] == 14
    assert report["rows_per_band"] == 9
    assert report["skipped_conflict_pairs"] >= 1

    for candidate in candidates:
        assert candidate.operation == "curate"
        assert candidate.action == "merge"
        assert candidate.changes["dedup_backend"] == "builtin_minhash_lsh"
        assert candidate.changes["hash_scheme"] == "sha1"
        assert candidate.changes["fallback_reason"] == "datasketch_not_installed"
        assert candidate.changes["exact_jaccard"] >= LSH_THRESHOLD
        assert 0.0 <= candidate.changes["minhash_jaccard"] <= 1.0
        steps = candidate.changes["per_step_scores"]
        assert steps["step_1_shingle"]["hash_scheme"] == "sha1"
        assert steps["step_2_minhash_lsh"]["lsh_candidate_hit"] is True
        assert steps["step_3_exact_verify"]["passed"] is True

    serialized = json.dumps(
        {"candidates": [c.as_dict() for c in candidates], "report": report},
        ensure_ascii=False,
    )
    for forbidden in ("相位", "去重索引", "shared volume", "完全不同"):
        assert forbidden not in serialized


def test_injected_datasketch_honors_locked_scheme_and_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    fake = _make_fake_datasketch(version="2.0.0", record_calls=calls)
    monkeypatch.setitem(sys.modules, "datasketch", fake)

    probe = probe_datasketch()
    assert probe["available"] is True
    assert probe["usable"] is True
    assert probe["backend"] == "datasketch"
    assert probe["version"] == "2.0.0"
    assert probe["version_match"] is True
    assert probe["hash_scheme"] == "sha1"
    assert probe["permutation_scheme"] == "affine32"
    assert probe["scheme_accepted"] is True
    assert probe["hashfunc_accepted"] is True
    assert probe["fallback_reason"] is None

    rows = [
        {"id": "m1", "topic": "t1", "text": "Phase margin experiment finished 已经完成"},
        {"id": "m2", "topic": "t1", "text": "Phase margin experiment finished 已经完成了"},
        {"id": "m3", "topic": "t1", "text": "Completely unrelated sentence 关于其他模块"},
    ]
    candidates, report = dedup_lsh_candidates(rows)
    assert len(candidates) == 1
    cand = candidates[0]
    assert cand.memory_ids == ["m1", "m2"]
    assert cand.changes["dedup_backend"] == "datasketch"
    assert cand.changes["datasketch_version"] == "2.0.0"
    assert cand.changes["hash_scheme"] == "sha1"
    assert cand.changes["permutation_scheme"] == "affine32"
    assert cand.changes["fallback_reason"] is None
    assert cand.changes["per_step_scores"]["step_2_minhash_lsh"]["backend"] == "datasketch"
    assert cand.changes["per_step_scores"]["step_2_minhash_lsh"]["bands"] == 14
    assert cand.changes["per_step_scores"]["step_2_minhash_lsh"]["rows_per_band"] == 9
    assert report["dedup_backend"] == "datasketch"

    mh_calls = [item for item in calls if item["kind"] == "MinHash"]
    lsh_calls = [item for item in calls if item["kind"] == "MinHashLSH"]
    assert len(mh_calls) == 3
    assert all(
        item["num_perm"] == MINHASH_NUM_PERM
        and item["seed"] == MINHASH_SEED
        and item["hashfunc"] is sha1_hash32
        and item["scheme"] == "affine32"
        for item in mh_calls
    )
    assert lsh_calls == [{"kind": "MinHashLSH", "threshold": LSH_THRESHOLD, "num_perm": 128}]


@pytest.mark.parametrize(
    ("fake_kwargs", "expected_reason"),
    [
        ({"version": "1.6.5"}, "datasketch_version_mismatch:1.6.5!=2.0.0"),
        ({"version": "2.0.0", "accept_hashfunc": False}, "datasketch_hashfunc_unsupported"),
        ({"version": "2.0.0", "fail_on": "minhash_init"}, "datasketch_runtime_error:RuntimeError"),
        ({"version": "2.0.0", "fail_on": "lsh_insert"}, "datasketch_runtime_error:RuntimeError"),
        ({"version": "2.0.0", "fail_on": "lsh_query"}, "datasketch_runtime_error:RuntimeError"),
    ],
)
def test_version_lock_and_runtime_failures_fall_back_safely(
    monkeypatch: pytest.MonkeyPatch,
    fake_kwargs: dict[str, Any],
    expected_reason: str,
) -> None:
    fake = _make_fake_datasketch(**fake_kwargs)
    monkeypatch.setitem(sys.modules, "datasketch", fake)

    rows = [
        {"id": "a", "topic": "k", "text": "Deterministic sha1 scheme test 确定性测试"},
        {"id": "b", "topic": "k", "text": "Deterministic sha1 scheme test 确定性测试啦"},
    ]
    candidates, report = dedup_lsh_candidates(rows)
    assert len(candidates) == 1
    assert candidates[0].memory_ids == ["a", "b"]
    assert report["dedup_backend"] == "builtin_minhash_lsh"
    assert report["fallback_reason"] == expected_reason
    assert candidates[0].changes["dedup_backend"] == "builtin_minhash_lsh"
    assert candidates[0].changes["fallback_reason"] == expected_reason


def test_cross_backend_parity_and_paired_comparison_vs_legacy_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus: list[dict[str, Any]] = [
        # Pair 1: Chinese near-duplicate (both agree)
        {"id": "dup-zh-a", "topic": "t1", "text": "相位 裕度 实验 已经 完成"},
        {"id": "dup-zh-b", "topic": "t1", "text": "相位 裕度 实验 已经 完成 了"},
        # Pair 2: English minor edit (char-3 Jaccard >= 0.7; LSH catches, 0.8 legacy misses)
        {
            "id": "dup-en-a",
            "topic": "t2",
            "text": "deploy pipeline uses locked sha1 hash scheme",
        },
        {
            "id": "dup-en-b",
            "topic": "t2",
            "text": "deploy pipeline use locked sha1 hash schemes today",
        },
        # Pair 3: Bilingual near-duplicate
        {
            "id": "dup-bi-a",
            "topic": "t3",
            "text": "MinHash LSH 锁定 sha1 哈希方案 避免索引漂移",
        },
        {
            "id": "dup-bi-b",
            "topic": "t3",
            "text": "MinHash LSH 锁定 sha1 哈希 方案 避免索引漂移问题",
        },
    ]
    # Add 44 unrelated synthetic memories to verify LSH candidate pruning vs O(N^2).
    subjects = ("sensor", "router", "worker", "ledger", "cache", "scheduler", "gateway")
    verbs = ("calibrates", "rotates", "verifies", "compacts", "snapshots", "audits")
    cn_terms = ("校准", "轮换", "校验", "压缩", "快照", "审计", "限流")
    for idx in range(44):
        tag = hashlib.sha1(f"noise-seed-{idx}".encode()).hexdigest()[:10]
        corpus.append(
            {
                "id": f"noise-{idx:02d}",
                "topic": f"topic-{idx % 7}",
                "text": (
                    f"{subjects[idx % len(subjects)]}-{tag} {verbs[idx % len(verbs)]} "
                    f"slot-{idx * 13} {cn_terms[idx % len(cn_terms)]}第{idx}项任务"
                ),
            }
        )

    # 1) Run builtin fallback.
    monkeypatch.delitem(sys.modules, "datasketch", raising=False)
    import builtins

    real_import = builtins.__import__

    def block_datasketch(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "datasketch":
            raise ImportError("offline")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", block_datasketch)
    builtin_cands, builtin_report = dedup_lsh_candidates(corpus)

    # 2) Run injected datasketch==2.0.0 backend.
    monkeypatch.setattr(builtins, "__import__", real_import)
    monkeypatch.setitem(sys.modules, "datasketch", _make_fake_datasketch(version="2.0.0"))
    ds_cands, ds_report = dedup_lsh_candidates(corpus)

    # Exact parity between builtin fallback and datasketch backend:
    assert [c.memory_ids for c in builtin_cands] == [c.memory_ids for c in ds_cands]
    for left, right in zip(builtin_cands, ds_cands, strict=True):
        assert left.changes["minhash_jaccard"] == right.changes["minhash_jaccard"]
        assert left.changes["exact_jaccard"] == right.changes["exact_jaccard"]
        assert left.changes["per_step_scores"]["step_1_shingle"] == (
            right.changes["per_step_scores"]["step_1_shingle"]
        )
    assert builtin_report["bands"] == ds_report["bands"]
    assert builtin_report["rows_per_band"] == ds_report["rows_per_band"]

    # LSH prunes pairs compared to O(N^2) (50*49//2 = 1225).
    total_pairs = len(corpus) * (len(corpus) - 1) // 2
    assert builtin_report["candidate_pairs_checked"] < total_pairs // 10

    # Paired comparison vs legacy K4 baseline:
    lsh_pairs = {tuple(c.memory_ids) for c in builtin_cands}
    legacy_pairs = _legacy_pairwise_merges(corpus, threshold=0.8)
    assert ("dup-zh-a", "dup-zh-b") in lsh_pairs and ("dup-zh-a", "dup-zh-b") in legacy_pairs
    assert ("dup-bi-a", "dup-bi-b") in lsh_pairs
    # English minor inflection pair: char-3 Jaccard >= 0.7, caught by LSH while legacy misses.
    j_en = exact_jaccard(shingle_text(corpus[2]["text"]), shingle_text(corpus[3]["text"]))
    assert 0.7 <= j_en < 0.85
    assert ("dup-en-a", "dup-en-b") in lsh_pairs
    assert ("dup-en-a", "dup-en-b") not in legacy_pairs
    # Zero false merges on all 44 noise documents.
    assert not any(a.startswith("noise-") or b.startswith("noise-") for a, b in lsh_pairs)


def test_time_budget_interruption_during_index_and_query() -> None:
    rows = [
        {"id": "d1", "topic": "t", "text": "Shared sentence for timing test 一致内容"},
        {"id": "d2", "topic": "t", "text": "Shared sentence for timing test 一致内容了"},
        {"id": "d3", "topic": "t", "text": "Another unrelated memory 另一个条目"},
    ]
    # Interrupt during indexing after doc 1.
    ticks_index = iter([0.0, 0.2, 1.5, 2.0])
    cands_idx, rep_idx = dedup_lsh_candidates(
        rows, started=next(ticks_index), max_seconds=1.0, monotonic=lambda: next(ticks_index)
    )
    assert rep_idx["time_exceeded"] is True
    assert rep_idx["documents_indexed"] == 1
    assert cands_idx == []

    # Interrupt during querying (3 indexing checks pass at < 1.0, query check 2 triggers >= 1.0).
    ticks_query = iter([0.0, 0.1, 0.2, 0.3, 0.4, 1.2])
    cands_q, rep_q = dedup_lsh_candidates(
        rows, started=next(ticks_query), max_seconds=1.0, monotonic=lambda: next(ticks_query)
    )
    assert rep_q["time_exceeded"] is True
    assert rep_q["documents_indexed"] == 3
    assert len(cands_q) == 1  # partial result from first query preserved cleanly


def test_dream_lock_isolation_and_run_dream_v0_non_interference(tmp_path: Path) -> None:
    logs = tmp_path / "logs.jsonl"
    logs.write_text('{"query_kind":"debug","found_source":"memory","status":"ok","elapsed_ms":5}\n')
    memories = tmp_path / "memories.json"
    memories.write_text(
        json.dumps(
            [
                {
                    "id": "m1",
                    "topic": "lumen",
                    "okf_status": "stable",
                    "text": "相位 裕度 实验 已经 完成",
                },
                {
                    "id": "m2",
                    "topic": "lumen",
                    "okf_status": "stable",
                    "text": "相位裕度实验已经完成了",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 1) Holding a separate cycle/worker lock must NOT block run_dream_v0.
    worker_lock = tmp_path / "conversations-work.lock"
    with dream_lock(tmp_path, "other.lock") as other_held:
        assert other_held is True
        worker_lock.write_text("cycle-lock", encoding="utf-8")
        res = run_dream_v0(tmp_path, retrieval_log=logs, memories=memories, dry_run=True)
        assert res["status"] == "ok"
        assert res["report"]["authority"] is False
        assert res["report"]["dedup"]["hash_scheme"] == "sha1"
        assert len([c for c in res["candidates"] if c["action"] == "merge"]) == 1

    # 2) Holding v0.lock causes run_dream_v0 to return locked without staging.
    with dream_lock(tmp_path, "v0.lock") as held:
        assert held is True
        locked_res = run_dream_v0(tmp_path, retrieval_log=logs, memories=memories, dry_run=False)
        assert locked_res == {"status": "locked", "candidates": [], "staged": None}
        assert not (tmp_path / "_candidates" / "dream" / "dream-v0").exists()

    # 3) Staging works after lock release and writes authority=False candidate files only.
    staged_res = run_dream_v0(tmp_path, retrieval_log=logs, memories=memories, dry_run=False)
    assert staged_res["status"] == "ok"
    assert staged_res["staged"] == "_candidates/dream/dream-v0"
    assert (tmp_path / "_candidates" / "dream" / "dream-v0" / "report.json").is_file()
    # memory_candidates helper also returns LSH merge candidate directly.
    direct = memory_candidates(json.loads(memories.read_text(encoding="utf-8")))
    assert len(direct) == 1 and direct[0].changes["hash_scheme"] == "sha1"


def test_dream_lock_refuses_symlink_dir(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "_candidates").mkdir()
    (tmp_path / "_candidates" / "dream").symlink_to(outside)
    with pytest.raises(DreamStageError):
        with dream_lock(tmp_path, "v0.lock"):
            pass


def test_retrieval_experience_per_kind_timeout_rate_and_float_elapsed() -> None:
    rows = [
        {"query_kind": "debug", "found_source": "notes", "status": "timeout", "elapsed_ms": 500.5},
        {"query_kind": "debug", "found_source": "notes", "status": "ok", "elapsed_ms": 100.25},
        {"query_kind": "debug", "found_source": "", "status": "timeout", "elapsed_ms": 999.0},
        {"query_kind": "factual", "found_source": "notes", "status": "ok", "elapsed_ms": 40.5},
        {"query_kind": "factual", "found_source": "notes", "status": "ok", "elapsed_ms": 60.5},
    ]
    rows_exp = retrieval_experience(rows, generated_at="2026-11-22T00:00:00Z")
    out = {item["query_kind"]: item for item in rows_exp}
    # In debug, notes appeared 2 times (1 timeout, 1 ok) -> rate must be 0.5, NOT 1/4=0.25!
    assert out["debug"]["timeouts"]["notes"] == {"count": 1, "rate": 0.5}
    # Empty found_source timeout gets rate <= 1.0 (1/1 = 1.0, never > 1.0).
    assert out["debug"]["timeouts"]["unknown"] == {"count": 1, "rate": 1.0}
    assert out["debug"]["preferred_sources"][0]["avg_elapsed_ms"] == 100.2
    assert out["factual"]["preferred_sources"][0]["avg_elapsed_ms"] == 50.5


def test_datasketch_missing_api_and_no_scheme_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    empty_mod = types.ModuleType("datasketch")
    empty_mod.__version__ = "2.0.0"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "datasketch", empty_mod)
    probe_empty = probe_datasketch()
    assert probe_empty["usable"] is False
    assert probe_empty["fallback_reason"] == "datasketch_missing_api"

    calls: list[dict[str, Any]] = []
    no_scheme_mod = _make_fake_datasketch(
        version="2.0.0", record_calls=calls, accept_scheme=False
    )
    monkeypatch.setitem(sys.modules, "datasketch", no_scheme_mod)
    cands, rep = dedup_lsh_candidates(
        [
            {"id": "x1", "topic": "k", "text": "Repeated memory text for check 一致记忆"},
            {"id": "x2", "topic": "k", "text": "Repeated memory text for check 一致记忆啦"},
        ]
    )
    assert len(cands) == 1
    assert rep["dedup_backend"] == "datasketch"
    assert rep["permutation_scheme"] == "default_unverified"


def test_run_dream_v0_experience_budget_interruption_and_determinism(tmp_path: Path) -> None:
    logs = tmp_path / "logs.jsonl"
    log_row = json.dumps(
        {"query_kind": "debug", "found_source": "memory", "status": "ok", "elapsed_ms": 5}
    )
    log_lines = [log_row for _ in range(130)]
    logs.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    memories = tmp_path / "memories.json"
    memories.write_text(
        json.dumps(
            [
                {"id": "a", "topic": "k", "text": "Deterministic memory 确定性记忆内容"},
                {"id": "b", "topic": "k", "text": "Deterministic memory 确定性记忆内容了"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    ticks = iter([0.0, 2.0, 3.0, 4.0])
    partial = run_dream_v0(
        tmp_path,
        retrieval_log=logs,
        memories=memories,
        max_seconds=1.0,
        dry_run=True,
        monotonic=lambda: next(ticks),
    )
    assert partial["report"]["time_exceeded"] is True
    assert partial["report"]["experience_count"] == 1

    first = run_dream_v0(tmp_path, retrieval_log=logs, memories=memories, dry_run=True)
    second = run_dream_v0(tmp_path, retrieval_log=logs, memories=memories, dry_run=True)
    assert first == second
