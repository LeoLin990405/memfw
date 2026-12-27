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
measured again (at most three attempts). The first valid attempt decides the
gate, including when its p95 delta exceeds 150 ms. If all attempts are invalid,
the test records "未判定" and fails with an environment/measurement error.

The two scenarios the acceptance card allows to be skipped (a 2-second window and
a pending transaction) are not needed here: the 2-second window is constructible
and is covered by `test_admission_cache.py`; the pending-transaction half that
cannot be built from a public entry is documented there and in the report.
"""

from __future__ import annotations

import json
import os
import platform
import sqlite3
import subprocess
import time
from collections.abc import Callable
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


def _sample_order(query_index: int, repeat: int) -> tuple[str, str]:
    """Alternate AB/BA by query and repeat so each query covers both orders."""
    return ("off", "bm25") if (query_index + repeat) % 2 == 0 else ("bm25", "off")


def _measure(
    vault: Path, *, clearance: str | None, fleet: bool, alternate_order: bool = True
) -> list[dict[str, Any]]:
    """Paired off/bm25 samples on one vault, with both admission caches warm."""
    gateways = {setting: _gateway(vault, setting, clearance=clearance, fleet=fleet) for setting in SETTINGS}
    for setting, instance in gateways.items():
        for query in QUERIES[:2]:
            call, _ = _timed(instance, query, setting)
            assert not call.is_error, f"{setting} 预热报错: {call.text[:200]!r}"

    rows: list[dict[str, Any]] = []
    for repeat in range(REPEATS_PER_QUERY):
        for query_index, query in enumerate(QUERIES):
            pair: dict[str, float] = {}
            order = _sample_order(query_index, repeat) if alternate_order else SETTINGS
            load_at_pair = os.getloadavg()[0]
            for setting in order:
                cpu_start = time.process_time()
                call, elapsed = _timed(gateways[setting], query, setting)
                cpu_elapsed = (time.process_time() - cpu_start) * 1000.0
                assert not call.is_error, f"{query!r} ({setting}) 报错: {call.text[:200]!r}"
                assert call.ids, f"{query!r} ({setting}) 没有命中，时延样本退化"
                if setting == "bm25":
                    codes = [code for code in call.errors if code.startswith("cjk_short_scoring")]
                    assert not codes, f"{query!r} 在 bm25 下联合打分被跳过或失败: {codes}"
                pair[setting] = elapsed
                pair[f"{setting}_cpu_ms"] = cpu_elapsed
            rows.append({
                "query": query,
                "query_index": query_index,
                "repeat": repeat,
                "order": list(order),
                "load1": load_at_pair,
                "off_ms": pair["off"],
                "bm25_ms": pair["bm25"],
                "off_cpu_ms": pair["off_cpu_ms"],
                "bm25_cpu_ms": pair["bm25_cpu_ms"],
                "paired_delta_ms": pair["bm25"] - pair["off"],
            })
    return rows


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
    rows: list[dict[str, Any]],
    *,
    load_before: float,
    load_after: float,
    elapsed_seconds: float,
    attempt: int,
) -> dict[str, Any]:
    samples = {
        "off": [row["off_ms"] for row in rows],
        "bm25": [row["bm25_ms"] for row in rows],
    }
    paired = [row["paired_delta_ms"] for row in rows]
    off_p95 = _percentile(samples["off"], 0.95)
    bm25_p95 = _percentile(samples["bm25"], 0.95)
    summary: dict[str, Any] = {
        "attempt": attempt,
        "load1_before": load_before,
        "load1_after": load_after,
        "elapsed_seconds": elapsed_seconds,
        "rows": rows,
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
        "delta_p95_ms": bm25_p95 - off_p95,
        "p95_ratio": bm25_p95 / off_p95 if off_p95 else None,
        "delta_p50_ms": _median(samples["bm25"]) - _median(samples["off"]),
        "paired_delta": {
            "median_ms": _median(paired),
            "p95_ms": _percentile(paired, 0.95),
            "pairs": len(paired),
        },
    }
    return summary


def _measure_until_valid(
    measure: Callable[[], list[dict[str, Any]]],
    *,
    load1: Callable[[], float] = lambda: os.getloadavg()[0],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Retry only load-invalid measurements and stop at the first valid one."""
    attempts: list[dict[str, Any]] = []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        load_before = load1()
        started = time.monotonic()
        rows = measure()
        elapsed = time.monotonic() - started
        load_after = load1()
        summary = _summarise(
            rows,
            load_before=load_before,
            load_after=load_after,
            elapsed_seconds=elapsed,
            attempt=attempt,
        )
        summary["invalidated"] = max(load_before, load_after) >= LOAD_LIMIT
        attempts.append(summary)
        if not summary["invalidated"]:
            return attempts, summary
    return attempts, None


def _write_record(target: Path, record: dict[str, Any]) -> None:
    target.write_text(
        json.dumps(record, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )


def _linux_cpu_model(cpuinfo: Path = Path("/proc/cpuinfo")) -> str:
    """Read a model name when Linux exposes one; do not infer it from the architecture."""
    try:
        for line in cpuinfo.read_text(encoding="utf-8", errors="replace").splitlines():
            key, separator, value = line.partition(":")
            if separator and key.strip().lower() == "model name" and value.strip():
                return value.strip()
    except OSError:
        pass
    return "unknown"


def _cpu_model(system: str | None = None) -> str:
    """Best-effort host CPU model for the 4k record only."""
    system = system or platform.system()
    if system == "Linux":
        return _linux_cpu_model()
    if system == "Darwin":
        try:
            result = subprocess.run(
                ["/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string"],
                capture_output=True,
                check=False,
                text=True,
                errors="replace",
                timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired):
            return "unknown"
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    return "unknown"


def _gate_record(
    record: dict[str, Any], target: Path, accepted: dict[str, Any] | None
) -> dict[str, Any]:
    """Write the record, then return a passing attempt or fail with evidence."""
    attempts = record.get("attempts", [])
    sample_dump = " | ".join(
        f"#{item['attempt']} off_ms={[row['off_ms'] for row in item['rows']]} "
        f"bm25_ms={[row['bm25_ms'] for row in item['rows']]}"
        for item in attempts
    )
    history = "; ".join(
        f"#{item['attempt']} load1={item['load1_before']:.2f}->{item['load1_after']:.2f} "
        f"off_p95={item['settings']['off']['p95_ms']:.1f}ms "
        f"bm25_p95={item['settings']['bm25']['p95_ms']:.1f}ms "
        f"ratio={item['p95_ratio']} delta={item['delta_p95_ms']:.1f}ms "
        f"threshold={GATE_MS:.1f}ms invalidated={item['invalidated']}"
        for item in attempts
    )
    if accepted is None:
        record["verdict"] = "未判定"
        _write_record(target, record)
        pytest.fail(
            f"测量环境/数据缺失：{MAX_ATTEMPTS} 次 attempt 均被 load1 作废；"
            f"已记录未判定结果到 {target}（不是产品性能判定）；"
            f"attempts: {history}；原始样本: {sample_dump}",
            pytrace=False,
        )
    passed = accepted["delta_p95_ms"] <= GATE_MS
    record["verdict"] = "通过" if passed else "不通过"
    _write_record(target, record)
    if passed:
        return accepted
    pytest.fail(
        f"产品性能失败：bm25 相对 off 的 p95 增量 {accepted['delta_p95_ms']:.1f}ms "
        f"超过 {GATE_MS:.1f}ms；attempts: {history}；原始样本: {sample_dump}；JSON: {target}",
        pytrace=False,
    )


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

    attempts, accepted = _measure_until_valid(
        lambda: _measure(gate_vault, clearance=clearance, fleet=fleet)
    )
    cpu_model = _cpu_model()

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
        "host": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "cpu_model": cpu_model,
        },
        "queries": list(QUERIES),
        "repeats_per_query": REPEATS_PER_QUERY,
        "live_queries": live,
        "gate_ms": GATE_MS,
        "load_limit": LOAD_LIMIT,
        "attempts": attempts,
    }
    target = _record_path(tmp_path, f"{arm}-{mode}")
    accepted = _gate_record(record, target, accepted)

    print(
        f"[latency-gate] {what}: off p95={accepted['settings']['off']['p95_ms']:.1f}ms "
        f"bm25 p95={accepted['settings']['bm25']['p95_ms']:.1f}ms "
        f"Δp95={accepted['delta_p95_ms']:.1f}ms "
        f"paired median={accepted['paired_delta']['median_ms']:.1f}ms "
        f"load1 {accepted['load1_before']:.2f}->{accepted['load1_after']:.2f} "
        f"verdict={record['verdict']} record={target}"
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
        started = time.monotonic()
        rows = _measure(
            ten_k_vault, clearance=clearance, fleet=fleet, alternate_order=False
        )
        elapsed = time.monotonic() - started
        load_after = os.getloadavg()[0]
        summary = _summarise(
            rows,
            load_before=load_before,
            load_after=load_after,
            elapsed_seconds=elapsed,
            attempt=1,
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
    _write_record(target, record)
    assert json.loads(target.read_text(encoding="utf-8"))["verdict"] == "只记录"


def test_sample_order_alternates_and_balances_each_query() -> None:
    orders = [_sample_order(3, repeat) for repeat in range(REPEATS_PER_QUERY)]
    assert orders == [
        ("bm25", "off"), ("off", "bm25"), ("bm25", "off"),
        ("off", "bm25"), ("bm25", "off"),
    ]
    all_orders = [
        _sample_order(query, repeat)
        for query in range(len(QUERIES))
        for repeat in range(REPEATS_PER_QUERY)
    ]
    assert all_orders.count(("off", "bm25")) == 25
    assert all_orders.count(("bm25", "off")) == 25


def test_nearest_rank_p95_of_50_is_the_48th_value_and_gate_boundary() -> None:
    values = [float(index) for index in range(1, 51)]
    assert _percentile(values, 0.95) == 48.0
    rows = [
        {"off_ms": 1000.0 + index, "bm25_ms": 1150.0 + index, "paired_delta_ms": 150.0}
        for index in range(50)
    ]
    summary = _summarise(
        rows, load_before=0.0, load_after=0.0, elapsed_seconds=1.0, attempt=1
    )
    assert summary["delta_p95_ms"] == GATE_MS
    assert summary["delta_p95_ms"] <= GATE_MS


def _synthetic_rows(delta: float) -> list[dict[str, Any]]:
    return [
        {
            "off_ms": 1000.0 + index,
            "bm25_ms": 1000.0 + index + delta,
            "paired_delta_ms": delta,
        }
        for index in range(len(QUERIES) * REPEATS_PER_QUERY)
    ]


def test_first_valid_over_limit_is_not_retried_or_averaged(tmp_path: Path) -> None:
    calls = 0

    def measure() -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return _synthetic_rows(150.1)

    loads = iter([1.0, 1.0])
    attempts, accepted = _measure_until_valid(measure, load1=lambda: next(loads))
    assert calls == 1
    assert len(attempts) == 1
    assert accepted is attempts[0]
    with pytest.raises(pytest.fail.Exception, match="超过 150.0ms"):
        _gate_record({"attempts": attempts}, tmp_path / "performance-failure.json", accepted)


def test_invalid_attempt_then_valid_attempt_stops_after_first_valid(tmp_path: Path) -> None:
    calls = 0

    def measure() -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return _synthetic_rows(200.0 if calls == 1 else 150.0)

    loads = iter([LOAD_LIMIT, 1.0, 1.0, 1.0])
    attempts, accepted = _measure_until_valid(measure, load1=lambda: next(loads))
    assert calls == 2
    assert len(attempts) == 2
    assert attempts[0]["invalidated"] is True
    assert accepted is attempts[1]
    assert accepted["delta_p95_ms"] == GATE_MS
    record = {"attempts": attempts}
    accepted = _gate_record(record, tmp_path / "boundary.json", accepted)
    assert accepted is attempts[1]
    assert json.loads((tmp_path / "boundary.json").read_text(encoding="utf-8"))["verdict"] == "通过"


def test_all_invalid_writes_undetermined_before_environment_failure(tmp_path: Path) -> None:
    target = tmp_path / "invalid.json"
    loads = iter([LOAD_LIMIT] * (MAX_ATTEMPTS * 2))
    attempts, accepted = _measure_until_valid(
        lambda: _synthetic_rows(20.0), load1=lambda: next(loads)
    )
    assert len(attempts) == MAX_ATTEMPTS
    assert accepted is None
    record = {"attempts": attempts}
    with pytest.raises(pytest.fail.Exception, match="测量环境/数据缺失"):
        _gate_record(record, target, accepted)
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["verdict"] == "未判定"
    assert saved["attempts"] == record["attempts"]


def test_cpu_model_is_read_from_linux_model_name_or_unknown(tmp_path: Path) -> None:
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text("processor : 0\nmodel name : Example CPU 123\n", encoding="utf-8")
    assert _linux_cpu_model(cpuinfo) == "Example CPU 123"
    assert _linux_cpu_model(tmp_path / "unavailable") == "unknown"
    assert _cpu_model(system="Unsupported") == "unknown"


#: How many trailing rows of the tail-heavy sample carry the over-the-gate tail.
TAIL_SAMPLES = 10
#: Step between two consecutive tail rows, in milliseconds.
TAIL_STEP_MS = 30.0
#: Delta of the body rows: inside the gate, so the median never sees the tail.
BODY_DELTA_MS = 100.0


def _tail_heavy_rows() -> list[dict[str, Any]]:
    """Deterministic sample whose tail breaks the gate while its median does not.

    `_synthetic_rows` shifts every row by the same offset, so all order
    statistics move together and p95 and the median always agree: a gate
    rewired to the median would pass exactly when the p95 gate passes.  Here the
    body keeps a small delta and only the last `TAIL_SAMPLES` rows grow, which
    is the shape a real joint-scoring regression has -- most queries stay cheap
    and a few get slow.
    """
    total = len(QUERIES) * REPEATS_PER_QUERY
    body = total - TAIL_SAMPLES
    assert body > 0, "样本数必须多于尾样本数"
    rows: list[dict[str, Any]] = []
    for index in range(total):
        off_ms = 1000.0 + index
        delta = (
            BODY_DELTA_MS
            if index < body
            else BODY_DELTA_MS + TAIL_STEP_MS * (index - body + 1)
        )
        rows.append({
            "off_ms": off_ms,
            "bm25_ms": off_ms + delta,
            "paired_delta_ms": delta,
        })
    return rows


def test_sample_tail_breaks_the_gate_while_its_median_stays_inside(tmp_path: Path) -> None:
    """The two statistics must disagree, or the sample cannot tell p95 from median."""
    rows = _tail_heavy_rows()
    summary = _summarise(
        rows, load_before=0.0, load_after=0.0, elapsed_seconds=1.0, attempt=1
    )
    assert summary["delta_p95_ms"] > GATE_MS
    assert summary["delta_p50_ms"] <= GATE_MS
    assert summary["paired_delta"]["median_ms"] <= GATE_MS
    # `_measure_until_valid` stamps this on every attempt before the gate reads it.
    summary["invalidated"] = False

    target = tmp_path / "tail-heavy.json"
    record = {"attempts": [summary]}
    with pytest.raises(pytest.fail.Exception, match="超过 150.0ms"):
        _gate_record(record, target, summary)
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["verdict"] == "不通过"


def test_retry_path_does_not_rescue_a_p95_failure_the_median_would_pass(tmp_path: Path) -> None:
    """The real measure -> summarise -> gate wiring, on the tail-heavy sample."""
    calls = 0

    def measure() -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return _tail_heavy_rows()

    loads = iter([1.0, 1.0])
    attempts, accepted = _measure_until_valid(measure, load1=lambda: next(loads))
    assert calls == 1
    assert accepted is attempts[0]
    assert accepted["delta_p95_ms"] > GATE_MS
    assert accepted["delta_p50_ms"] <= GATE_MS

    target = tmp_path / "tail-heavy-retry.json"
    with pytest.raises(pytest.fail.Exception, match="产品性能失败"):
        _gate_record({"attempts": attempts}, target, accepted)
    assert json.loads(target.read_text(encoding="utf-8"))["verdict"] == "不通过"
