# ruff: noqa: E501
"""Latency record of the two settings on a 2000-memory synthetic corpus.

This file records numbers; it is **not** a latency gate.  The task states that
latency is recorded only ("时延只记录，不作为通过条件"), with the absolute figure
of 150 ms as a reference and `load1` recorded next to it.

What *is* asserted here is only what makes the record meaningful:

* the corpus really holds 2000 notes / 4000 sections in a trigram notes index;
* every timed sample answers without error and with hits (no empty searches
  that would make the timing degenerate);
* the joint scoring really runs under bm25 (no `skipped:*` / `failed` code, and
  the answer differs from off for at least half of the queries) -- otherwise the
  off/bm25 delta would be measuring the same code path twice.

On a ref that does not know the setting (the 0.8.1 baseline) the last point is
false, so this test is expected to fail there; that is the point of the check.

Each sample pair is taken back to back (off, then bm25) so the delta is not
swamped by drift in the machine load; both the pooled p95 difference and the
median of the paired differences are recorded.

The record is written to `$MEMFW_PERF_RECORD` when the runner sets it, and to
the test's temporary directory otherwise.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import _cjk_env as cjk_env
import _cjk_matrix as cjk_matrix
import _cjk_surface as surface
import _cjk_vault as cjk_vault
import pytest

CORPUS_SIZE = 2000
SECTIONS_PER_NOTE = 2
SAMPLES_PER_QUERY = 3
LIMIT = 10
SETTINGS = ("off", "bm25")
REFERENCE_MS = 150.0

QUERIES = cjk_vault.PERF_QUERIES


def _percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile of a non-empty sample."""
    ordered = sorted(values)
    rank = max(1, -(-int(round(fraction * 100)) * len(ordered) // 100))
    return ordered[min(rank, len(ordered)) - 1]


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


@pytest.fixture(scope="module")
def perf_vault(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A 2000-memory synthetic Chinese vault, built from scratch."""
    root = tmp_path_factory.mktemp("cjk-perf")
    env = cjk_env.child_env(cjk_env.fake_home(root))
    return cjk_vault.build_vault(
        root / "perf", cjk_vault.perf_memories(CORPUS_SIZE), env=env
    )


def _gateway(vault: Path, setting: str) -> Any:
    with cjk_env.setting_env(**{cjk_env.SETTING_ENV: setting}):
        return surface.gateway(vault)


def _timed_search(instance: Any, query: str, setting: str) -> tuple[surface.ToolCall, float]:
    """One `memory_search` and its wall-clock duration in milliseconds."""
    with cjk_env.setting_env(**{cjk_env.SETTING_ENV: setting}):
        start = time.perf_counter()
        call = surface.call_tool(
            instance, "memory_search", {"query": query, "limit": LIMIT, "mode": "hybrid"}
        )
        elapsed = (time.perf_counter() - start) * 1000.0
    return call, elapsed


def test_latency_record_of_the_two_settings(perf_vault: Path, tmp_path: Path) -> None:
    """Record `memory_search` latency of off vs bm25 on 2000 synthetic memories.

    GIVEN 2000 条合成中文记忆（4000 节）的 trigram notes 索引
    WHEN 同一批含 2 字中文短词的查询在 off 与 bm25 下成对调用 SAMPLES_PER_QUERY 次
    THEN 记录两者的 p50 / p95、p95 差值、成对差值的中位数与 load1（不作通过条件）
    AND bm25 下的联合打分确实执行了（errors 为空，且至少一半查询的顺序与 off 不同）
    """
    warm = cjk_matrix.search_text(perf_vault, QUERIES[0], setting="off")
    assert not warm.is_error, f"预热检索报错: {warm.text[:300]!r}"
    surface.assert_trigram_index(perf_vault)
    notes = surface.count_notes(perf_vault)
    sections = surface.count_sections(perf_vault)
    assert notes == CORPUS_SIZE, f"语料笔记数是 {notes}，应为 {CORPUS_SIZE}"
    assert sections == CORPUS_SIZE * SECTIONS_PER_NOTE, (
        f"语料节数是 {sections}，应为 {CORPUS_SIZE * SECTIONS_PER_NOTE}"
    )

    gateways = {setting: _gateway(perf_vault, setting) for setting in SETTINGS}
    for setting, instance in gateways.items():
        call, _ = _timed_search(instance, QUERIES[0], setting)
        assert not call.is_error, f"{setting} 预热报错: {call.text[:300]!r}"

    # Liveness first: without it the delta below would compare one path with
    # itself, and a slow record would be meaningless.
    live: list[str] = []
    hits: dict[str, int] = {}
    for query in QUERIES:
        off, _ = _timed_search(gateways["off"], query, "off")
        on, _ = _timed_search(gateways["bm25"], query, "bm25")
        assert not off.is_error and not on.is_error, (
            f"{query!r}: {off.text[:200]!r} / {on.text[:200]!r}"
        )
        assert on.errors == [], f"{query!r} 在 bm25 下联合打分被跳过或失败: {on.errors}"
        hits[query] = len(on.ids)
        if off.ids != on.ids:
            live.append(query)
    assert len(live) >= len(QUERIES) // 2, (
        f"只有 {len(live)}/{len(QUERIES)} 条查询在 bm25 下顺序不同，"
        f"联合打分没有在这份语料上生效: {live}"
    )

    load_before = os.getloadavg()
    samples: dict[str, list[float]] = {setting: [] for setting in SETTINGS}
    per_query: dict[str, dict[str, list[float]]] = {
        query: {setting: [] for setting in SETTINGS} for query in QUERIES
    }
    paired_deltas: list[float] = []
    for query in QUERIES:
        for _ in range(SAMPLES_PER_QUERY):
            pair: dict[str, float] = {}
            for setting in SETTINGS:
                call, elapsed = _timed_search(gateways[setting], query, setting)
                assert not call.is_error, f"{query!r} ({setting}) 报错: {call.text[:200]!r}"
                assert call.ids, f"{query!r} ({setting}) 没有命中，时延样本退化"
                samples[setting].append(elapsed)
                per_query[query][setting].append(elapsed)
                pair[setting] = elapsed
            paired_deltas.append(pair["bm25"] - pair["off"])
    load_after = os.getloadavg()

    summary: dict[str, Any] = {
        "corpus": {
            "memories": notes,
            "sections": sections,
            "tokenizer": surface.meta_value(perf_vault, "fts_tokenizer"),
        },
        "cpu_count": os.cpu_count(),
        "environment": cjk_matrix.env_key(),
        "limit": LIMIT,
        "load1_before": load_before[0],
        "load1_after": load_after[0],
        "load5_before": load_before[1],
        "load15_before": load_before[2],
        "queries": list(QUERIES),
        "samples_per_setting": len(samples["off"]),
        "live_queries": live,
        "hits": hits,
        "per_query": {
            query: {
                setting: {
                    "p50_ms": _median(values),
                    "p95_ms": _percentile(values, 0.95),
                }
                for setting, values in row.items()
            }
            for query, row in per_query.items()
        },
        "reference_ms": REFERENCE_MS,
        "settings": {},
    }
    for setting in SETTINGS:
        values = samples[setting]
        summary["settings"][setting] = {
            "p50_ms": _median(values),
            "p95_ms": _percentile(values, 0.95),
            "min_ms": min(values),
            "max_ms": max(values),
            "above_reference": _percentile(values, 0.95) > REFERENCE_MS,
        }
    summary["delta_p95_ms"] = (
        summary["settings"]["bm25"]["p95_ms"] - summary["settings"]["off"]["p95_ms"]
    )
    summary["delta_p50_ms"] = (
        summary["settings"]["bm25"]["p50_ms"] - summary["settings"]["off"]["p50_ms"]
    )
    summary["paired_delta"] = {
        "median_ms": _median(paired_deltas),
        "p95_ms": _percentile(paired_deltas, 0.95),
        "min_ms": min(paired_deltas),
        "max_ms": max(paired_deltas),
        "pairs": len(paired_deltas),
    }
    summary["load1_reference_only"] = max(load_before[0], load_after[0]) >= 15.0

    target = Path(os.environ.get("MEMFW_PERF_RECORD") or (tmp_path / "cjk-perf-record.json"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(summary, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    assert json.loads(target.read_text(encoding="utf-8"))["corpus"]["memories"] == CORPUS_SIZE
    print(
        f"[perf] off p50={summary['settings']['off']['p50_ms']:.1f}ms "
        f"p95={summary['settings']['off']['p95_ms']:.1f}ms | "
        f"bm25 p50={summary['settings']['bm25']['p50_ms']:.1f}ms "
        f"p95={summary['settings']['bm25']['p95_ms']:.1f}ms | "
        f"delta p95={summary['delta_p95_ms']:.1f}ms | "
        f"paired median={summary['paired_delta']['median_ms']:.1f}ms | "
        f"load1 {load_before[0]:.2f}->{load_after[0]:.2f} cpus={os.cpu_count()} | "
        f"record={target}"
    )
