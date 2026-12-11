# ruff: noqa: E501
"""Acceptance tests -- Requirement: 联合打分时延门.

Spec (`specs/notes-fts-cjk-ranking/spec.md`, quoted):

    在 load1 < 15 的机器上，用合成 trigram vault（约 2,000 条记忆、4,000 可见节，25%
    local-private、25% shared），走真实调用路径（MCP memory_search，含准入与准入缓存），
    CJK 短词查询在 bm25 下相对 off 的 p95 增量 SHALL ≤ 150 ms，并记录每段测量前后的
    load1。10,000 可见节规模 SHALL 测量并记录，但不作为门。

Scenarios: 4k 节时延门 / 10k 节只记录.

Readings this suite had to fix (both are recorded in the report):

* "4,000 可见节" and "25% local-private" cannot both hold under a
  `public,shared` clearance: a quarter of the sections would be invisible, so
  only 3,000 sections would be visible.  The corpus therefore holds 2,000
  memories / 4,000 sections with 25% `local-private` and 25% `shared`, and the
  gate is measured twice -- with the remote default clearance (3,000 visible
  sections, admission actually filtering) and with a clearance that admits every
  level (4,000 visible sections).
* "用一组 CJK 短词查询各跑至少 50 次 off 与 bm25" is read as at least 50 samples
  per setting and mode; the suite takes 10 queries x 5 repetitions, paired
  back-to-back on the same vault.

A segment whose load1 is >= 15 before or after the measurement is discarded and
measured again (at most three attempts).  If no attempt lands under the limit the
verdict is recorded as "未判定" and nothing is asserted -- the spec says such a
run is not a failure.

The two scenarios the acceptance card allows to be skipped (a 2-second window and
a pending transaction) are not needed here: the 2-second window is constructible
and is covered by `test_admission_cache.py`; the pending-transaction half that
cannot be built from a public entry is documented there and in the report.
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

CORPUS_MEMORIES = 2000
TEN_K_MEMORIES = 5000
SECTIONS_PER_NOTE = 2
REPEATS_PER_QUERY = 5
LIMIT = 10
GATE_MS = 150.0
LOAD_LIMIT = 15.0
MAX_ATTEMPTS = 3
SETTINGS = ("off", "bm25")

QUERIES = cjk_vault.PERF_QUERIES

#: (arm name, clearance).  `None` is not used: both arms are native clearances.
ARMS: tuple[tuple[str, str], ...] = (
    ("remote-default", "public,shared"),
    ("all-levels", "public,shared,local-private"),
)
MODES: tuple[str, ...] = ("native", "fleet")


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


def _build_corpus(root: Path, memories: int) -> Path:
    env = cjk_env.child_env(cjk_env.fake_home(root))
    vault = cjk_vault.build_vault(
        root / f"latency-{memories}", cjk_vault.perf_memories_mixed(memories), env=env
    )
    warm = cjk_matrix.search_text(vault, QUERIES[0], setting="off")
    assert not warm.is_error, f"预热检索报错: {warm.text[:300]!r}"
    surface.assert_trigram_index(vault)
    return vault


@pytest.fixture(scope="module")
def gate_vault(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """2,000 synthetic Chinese memories, 4,000 sections, a quarter of them private."""
    vault = _build_corpus(tmp_path_factory.mktemp("cjk-latency-gate"), CORPUS_MEMORIES)
    assert surface.count_notes(vault) == CORPUS_MEMORIES
    assert surface.count_sections(vault) == CORPUS_MEMORIES * SECTIONS_PER_NOTE
    return vault


@pytest.fixture(scope="module")
def ten_k_vault(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """5,000 synthetic Chinese memories, 10,000 sections (recorded, not gated)."""
    vault = _build_corpus(tmp_path_factory.mktemp("cjk-latency-10k"), TEN_K_MEMORIES)
    assert surface.count_sections(vault) == TEN_K_MEMORIES * SECTIONS_PER_NOTE
    return vault


def _gateway(vault: Path, setting: str, *, clearance: str | None, fleet: bool) -> Any:
    with cjk_env.setting_env(**{cjk_env.SETTING_ENV: setting}):
        return surface.gateway(vault, clearance=clearance, fleet_compat=fleet)


def _timed(instance: Any, query: str, setting: str) -> tuple[surface.ToolCall, float]:
    with cjk_env.setting_env(**{cjk_env.SETTING_ENV: setting}):
        start = time.perf_counter()
        call = surface.call_tool(
            instance, "memory_search", {"query": query, "limit": LIMIT, "mode": "hybrid"}
        )
        elapsed = (time.perf_counter() - start) * 1000.0
    return call, elapsed


def _assert_the_two_settings_take_different_paths(
    vault: Path, *, clearance: str | None, fleet: bool, what: str
) -> list[str]:
    """Liveness: without it the delta below would compare one path with itself."""
    gateways = {setting: _gateway(vault, setting, clearance=clearance, fleet=fleet) for setting in SETTINGS}
    differing: list[str] = []
    for query in QUERIES:
        off, _ = _timed(gateways["off"], query, "off")
        on, _ = _timed(gateways["bm25"], query, "bm25")
        assert not off.is_error and not on.is_error, (
            f"{what}: {query!r} 报错: {off.text[:200]!r} / {on.text[:200]!r}"
        )
        assert on.errors == [], f"{what}: {query!r} 在 bm25 下联合打分被跳过或失败: {on.errors}"
        assert on.ids, f"{what}: {query!r} 在 bm25 下没有命中"
        if off.ids != on.ids:
            differing.append(query)
    assert len(differing) >= len(QUERIES) // 2, (
        f"{what}: 只有 {len(differing)}/{len(QUERIES)} 条查询在 bm25 下顺序不同，"
        f"联合打分没有在这份语料上生效: {differing}"
    )
    return differing


def _measure(
    vault: Path, *, clearance: str | None, fleet: bool
) -> tuple[dict[str, list[float]], list[float], list[str]]:
    """Paired off/bm25 samples on one vault, with both admission caches warm."""
    gateways = {setting: _gateway(vault, setting, clearance=clearance, fleet=fleet) for setting in SETTINGS}
    for setting, instance in gateways.items():
        for query in QUERIES[:2]:
            call, _ = _timed(instance, query, setting)
            assert not call.is_error, f"{setting} 预热报错: {call.text[:200]!r}"

    samples: dict[str, list[float]] = {setting: [] for setting in SETTINGS}
    paired: list[float] = []
    live: list[str] = []
    for _ in range(REPEATS_PER_QUERY):
        for query in QUERIES:
            pair: dict[str, float] = {}
            answers: dict[str, list[str]] = {}
            for setting in SETTINGS:
                call, elapsed = _timed(gateways[setting], query, setting)
                assert not call.is_error, f"{query!r} ({setting}) 报错: {call.text[:200]!r}"
                assert call.ids, f"{query!r} ({setting}) 没有命中，时延样本退化"
                if setting == "bm25":
                    codes = [code for code in call.errors if code.startswith("cjk_short_scoring")]
                    assert not codes, f"{query!r} 在 bm25 下联合打分被跳过或失败: {codes}"
                samples[setting].append(elapsed)
                answers[setting] = call.ids
                pair[setting] = elapsed
            paired.append(pair["bm25"] - pair["off"])
            if answers["off"] != answers["bm25"] and query not in live:
                live.append(query)
    return samples, paired, live


def _record_path(tmp_path: Path, suffix: str) -> Path:
    """Where this measurement is recorded.

    With `MEMFW_LATENCY_GATE_RECORD` set, every parametrisation writes its own
    file (`<stem>-<suffix>.json`) -- otherwise the four gate arms and the 10k
    record would overwrite each other and only the last one would survive.  A
    passing test's `print` is captured by pytest, so this file is where the
    numbers of a *passing* gate are read from.
    """
    configured = os.environ.get("MEMFW_LATENCY_GATE_RECORD")
    if configured:
        target = Path(configured)
        target = target.with_name(f"{target.stem}-{suffix}{target.suffix or '.json'}")
    else:
        target = tmp_path / f"cjk-latency-gate-{suffix}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _summarise(
    samples: dict[str, list[float]],
    paired: list[float],
    *,
    load_before: float,
    load_after: float,
    attempt: int,
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "attempt": attempt,
        "load1_before": load_before,
        "load1_after": load_after,
        "samples_per_setting": len(samples["off"]),
        "settings": {
            setting: {
                "p50_ms": _median(values),
                "p95_ms": _percentile(values, 0.95),
                "min_ms": min(values),
                "max_ms": max(values),
            }
            for setting, values in samples.items()
        },
        "delta_p95_ms": _percentile(samples["bm25"], 0.95) - _percentile(samples["off"], 0.95),
        "delta_p50_ms": _median(samples["bm25"]) - _median(samples["off"]),
        "paired_delta": {
            "median_ms": _median(paired),
            "p95_ms": _percentile(paired, 0.95),
            "pairs": len(paired),
        },
    }
    return summary


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("arm", [name for name, _ in ARMS])
def test_the_4k_section_latency_gate(
    arm: str, mode: str, gate_vault: Path, tmp_path: Path
) -> None:
    """Requirement: 联合打分时延门
    Scenario: 4k 节时延门

    GIVEN 上述合成 vault，原生与 Fleet 兼容两种模式，准入缓存已热，load1 < 15
    WHEN 用一组 CJK 短词查询各跑至少 50 次 off 与 bm25
    THEN 每种模式 bm25 的 p95 减 off 的 p95 ≤ 150 ms
    AND 报告记录测量前后 load1；任一段 load1 ≥ 15 时该段作废重测
    """
    clearance = dict(ARMS)[arm]
    fleet = mode == "fleet"
    what = f"{arm}/{mode}"
    live = _assert_the_two_settings_take_different_paths(
        gate_vault, clearance=clearance, fleet=fleet, what=what
    )

    attempts: list[dict[str, Any]] = []
    accepted: dict[str, Any] | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        load_before = os.getloadavg()[0]
        samples, paired, _ = _measure(gate_vault, clearance=clearance, fleet=fleet)
        load_after = os.getloadavg()[0]
        summary = _summarise(
            samples, paired, load_before=load_before, load_after=load_after, attempt=attempt
        )
        summary["invalidated"] = max(load_before, load_after) >= LOAD_LIMIT
        attempts.append(summary)
        if not summary["invalidated"]:
            accepted = summary
            break

    record = {
        "requirement": "联合打分时延门",
        "arm": arm,
        "clearance": clearance,
        "mode": mode,
        "corpus": {
            "memories": surface.count_notes(gate_vault),
            "sections": surface.count_sections(gate_vault),
            "tokenizer": surface.meta_value(gate_vault, "fts_tokenizer"),
        },
        "environment": cjk_matrix.env_key(),
        "cpu_count": os.cpu_count(),
        "queries": list(QUERIES),
        "repeats_per_query": REPEATS_PER_QUERY,
        "live_queries": live,
        "gate_ms": GATE_MS,
        "load_limit": LOAD_LIMIT,
        "attempts": attempts,
        "verdict": "未判定" if accepted is None else (
            "通过" if accepted["delta_p95_ms"] <= GATE_MS else "不通过"
        ),
    }
    target = _record_path(tmp_path, f"{arm}-{mode}")
    target.write_text(
        json.dumps(record, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )

    if accepted is None:
        print(
            f"[latency-gate] {what}: {MAX_ATTEMPTS} 次测量 load1 都 ≥ {LOAD_LIMIT}"
            f"（{[(item['load1_before'], item['load1_after']) for item in attempts]}），记为未判定"
        )
        return

    print(
        f"[latency-gate] {what}: off p95={accepted['settings']['off']['p95_ms']:.1f}ms "
        f"bm25 p95={accepted['settings']['bm25']['p95_ms']:.1f}ms "
        f"Δp95={accepted['delta_p95_ms']:.1f}ms "
        f"paired median={accepted['paired_delta']['median_ms']:.1f}ms "
        f"load1 {accepted['load1_before']:.2f}->{accepted['load1_after']:.2f} "
        f"verdict={record['verdict']} record={target}"
    )
    assert accepted["delta_p95_ms"] <= GATE_MS, (
        f"{what}: bm25 相对 off 的 p95 增量 {accepted['delta_p95_ms']:.1f} ms 超过 {GATE_MS} ms"
        f"（off p95 {accepted['settings']['off']['p95_ms']:.1f} ms，"
        f"bm25 p95 {accepted['settings']['bm25']['p95_ms']:.1f} ms，"
        f"load1 {accepted['load1_before']:.2f}->{accepted['load1_after']:.2f}）"
    )


def test_the_10k_section_latency_is_recorded(ten_k_vault: Path, tmp_path: Path) -> None:
    """Requirement: 联合打分时延门
    Scenario: 10k 节只记录

    GIVEN 同上方法，可见节 10,000
    WHEN 测量 p95 增量
    THEN 报告写出数值与 load1，不判通过与否
    """
    clearance = "public,shared,local-private"
    records: dict[str, Any] = {}
    for mode in MODES:
        fleet = mode == "fleet"
        what = f"10k/{mode}"
        _assert_the_two_settings_take_different_paths(
            ten_k_vault, clearance=clearance, fleet=fleet, what=what
        )
        load_before = os.getloadavg()[0]
        samples, paired, _ = _measure(ten_k_vault, clearance=clearance, fleet=fleet)
        load_after = os.getloadavg()[0]
        summary = _summarise(
            samples, paired, load_before=load_before, load_after=load_after, attempt=1
        )
        summary["invalidated"] = max(load_before, load_after) >= LOAD_LIMIT
        records[mode] = summary
        print(
            f"[latency-10k] {what}: off p95={summary['settings']['off']['p95_ms']:.1f}ms "
            f"bm25 p95={summary['settings']['bm25']['p95_ms']:.1f}ms "
            f"Δp95={summary['delta_p95_ms']:.1f}ms "
            f"load1 {load_before:.2f}->{load_after:.2f}"
        )

    record = {
        "requirement": "联合打分时延门（10k 只记录）",
        "clearance": clearance,
        "corpus": {
            "memories": surface.count_notes(ten_k_vault),
            "sections": surface.count_sections(ten_k_vault),
            "tokenizer": surface.meta_value(ten_k_vault, "fts_tokenizer"),
        },
        "environment": cjk_matrix.env_key(),
        "cpu_count": os.cpu_count(),
        "queries": list(QUERIES),
        "repeats_per_query": REPEATS_PER_QUERY,
        "gate_ms": GATE_MS,
        "load_limit": LOAD_LIMIT,
        "modes": records,
        "verdict": "只记录",
    }
    target = _record_path(tmp_path, "10k")
    target.write_text(
        json.dumps(record, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    assert json.loads(target.read_text(encoding="utf-8"))["verdict"] == "只记录"
