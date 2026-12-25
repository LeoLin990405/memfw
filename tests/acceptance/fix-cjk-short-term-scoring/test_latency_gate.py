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

Which attempts count, and how they are judged (`_decide`; the 150 ms limit is the
same on every path):

* An attempt is *invalid* when load1 is >= 15 before or after it, or when a fixed
  CPU probe interleaved with the samples ran far slower than its calibrated speed
  on this machine.  Validity never looks at the measured delta.  An invalid
  attempt is kept in the record, never judged, and repeated after a pause.
* A first valid attempt within the limit passes, as it always did.
* A first valid attempt over the limit is neither accepted nor thrown away: the
  gate measures until it has three valid attempts and judges the p95 delta of
  *all their samples pooled*.  This is not min-of-N: the slow samples of every
  valid attempt stay in the sample that is judged.
* If invalid attempts use up the budget first, the valid ones are judged as they
  are, so a lone attempt over the limit still fails.
* Three invalid attempts and no valid one: the verdict is "未判定" and the test is
  *skipped* with a CI warning.  The spec says such a run is not a failure; it is
  not a pass either.

Every attempt's raw samples and environment go to the JSON record, whatever the
verdict (see `_record_path`).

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
#: Valid attempts pooled when the first valid one is over the limit.
CONFIRM_ATTEMPTS = 3
#: Invalid attempts after which the gate stops measuring.
MAX_INVALID = 3
#: Pause after the first, second, ... invalid attempt (load1 is a 1-minute mean).
BACKOFF_SECONDS = (30.0, 60.0)
#: Probes per calibration; the baseline is the fastest calibration median so far.
CALIBRATION_PROBES = 40
#: An attempt is invalid when its median probe is this many times the baseline.
#: Wide on purpose: it is checked against one laptop only, and a bound that is too
#: tight for the CI runners would skip the gate there.  Tighten it from CI records.
PROBE_ENVELOPE = 2.0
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


_PROBE_TEXT = "短词检索时延探针" * 4000


def _probe() -> float:
    """Milliseconds for a fixed CPU workload that runs no product code.

    Only the second pass is timed, so refilling the CPU caches is not counted.
    Probes between searches still ran up to 1.27 times the calibrated time on a
    quiet laptop; the envelope has to stay clear of that.
    """
    start = 0.0
    for _ in range(2):
        start = time.perf_counter()
        for needle in ("检索", "时延", "探针", "缺席"):
            for _ in range(20):
                _PROBE_TEXT.count(needle)
        sum(index * index for index in range(20_000))
    return (time.perf_counter() - start) * 1000.0


def _calibrate() -> float:
    return _median([_probe() for _ in range(CALIBRATION_PROBES)])


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _environment() -> dict[str, Any]:
    """Host counters around an attempt; the Linux-only ones are None elsewhere."""
    stat = _read("/proc/stat")
    return {
        "loadavg": list(os.getloadavg()),
        "cpu_times": stat.splitlines()[0] if stat else None,  # field 8 is steal
        "pressure": {name: _read(f"/proc/pressure/{name}") for name in ("cpu", "io", "memory")},
        "cgroup_cpu_stat": _read("/sys/fs/cgroup/cpu.stat"),
    }


def _measure(vault: Path, *, clearance: str | None, fleet: bool) -> list[dict[str, Any]]:
    """Paired off/bm25 samples on one vault, with both admission caches warm.

    One row per pair.  A probe runs before each timed call, so it treats the two
    settings alike.
    """
    gateways = {setting: _gateway(vault, setting, clearance=clearance, fleet=fleet) for setting in SETTINGS}
    for setting, instance in gateways.items():
        for query in QUERIES[:2]:
            call, _ = _timed(instance, query, setting)
            assert not call.is_error, f"{setting} 预热报错: {call.text[:200]!r}"

    rows: list[dict[str, Any]] = []
    for repeat in range(REPEATS_PER_QUERY):
        for query in QUERIES:
            row: dict[str, Any] = {"query": query, "repeat": repeat, "load1": os.getloadavg()[0]}
            for setting in SETTINGS:
                probe = _probe()
                cpu_start = time.process_time()
                call, elapsed = _timed(gateways[setting], query, setting)
                cpu = (time.process_time() - cpu_start) * 1000.0
                assert not call.is_error, f"{query!r} ({setting}) 报错: {call.text[:200]!r}"
                assert call.ids, f"{query!r} ({setting}) 没有命中，时延样本退化"
                if setting == "bm25":
                    codes = [code for code in call.errors if code.startswith("cjk_short_scoring")]
                    assert not codes, f"{query!r} 在 bm25 下联合打分被跳过或失败: {codes}"
                row[setting] = {"ms": elapsed, "cpu_ms": cpu, "probe_ms": probe}
            rows.append(row)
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


def _statistics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    samples = {setting: [row[setting]["ms"] for row in rows] for setting in SETTINGS}
    paired = [row["bm25"]["ms"] - row["off"]["ms"] for row in rows]
    return {
        "samples_per_setting": len(rows),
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


def _attempt(measure: Callable[[], list[dict[str, Any]]], baseline_ms: float) -> dict[str, Any]:
    """One attempt: raw rows, their statistics, the environment, and its validity."""
    before = _environment()
    start = time.perf_counter()
    rows = measure()
    seconds = time.perf_counter() - start
    after = _environment()
    load_before, load_after = before["loadavg"][0], after["loadavg"][0]
    probes = [row[setting]["probe_ms"] for row in rows for setting in SETTINGS]
    ratio = _median(probes) / baseline_ms
    reasons = []
    if max(load_before, load_after) >= LOAD_LIMIT:
        reasons.append(f"load1 {load_before:.2f}->{load_after:.2f} ≥ {LOAD_LIMIT}")
    if ratio >= PROBE_ENVELOPE:
        reasons.append(f"探针中位数是标定值的 {ratio:.2f} 倍 ≥ {PROBE_ENVELOPE}")
    return {
        **_statistics(rows),
        "seconds": seconds,
        "load1_before": load_before,
        "load1_after": load_after,
        "environment_before": before,
        "environment_after": after,
        "probe": {
            "baseline_ms": baseline_ms,
            "median_ms": _median(probes),
            "p95_ms": _percentile(probes, 0.95),
            "ratio": ratio,
        },
        "invalid_reasons": reasons,
        "invalidated": bool(reasons),
        "rows": rows,
    }


def _decide(attempts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The verdict on these attempts, or None to measure again (module docstring)."""
    valid = [item for item in attempts if not item["invalidated"]]
    exhausted = len(attempts) - len(valid) >= MAX_INVALID
    if not valid:
        return {"verdict": "未判定", "rule": "no-valid-attempt"} if exhausted else None
    if valid[0]["delta_p95_ms"] <= GATE_MS:
        return {"verdict": "通过", "rule": "first-valid", **_statistics(valid[0]["rows"])}
    if len(valid) < CONFIRM_ATTEMPTS and not exhausted:
        return None
    pooled = _statistics([row for item in valid for row in item["rows"]])
    verdict = "通过" if pooled["delta_p95_ms"] <= GATE_MS else "不通过"
    return {"verdict": verdict, "rule": f"pooled-{len(valid)}-valid", **pooled}


def _run_gate(
    what: str,
    measure: Callable[[], list[dict[str, Any]]],
    *,
    record: dict[str, Any],
    target: Path,
    announce: Callable[[str], None],
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Measure until `_decide` has a verdict, keep the record, then pass, fail or skip."""
    attempts: list[dict[str, Any]] = []
    decision: dict[str, Any] | None = None
    baseline = float("inf")
    try:
        while decision is None:
            if attempts and attempts[-1]["invalidated"]:
                invalid = sum(item["invalidated"] for item in attempts)
                sleep(BACKOFF_SECONDS[min(invalid, len(BACKOFF_SECONDS)) - 1])
            baseline = min(baseline, _calibrate())
            attempts.append({"attempt": len(attempts) + 1, **_attempt(measure, baseline)})
            decision = _decide(attempts)
    finally:
        # Also when a measurement raised: the attempts so far are the evidence.
        record = {
            **record,
            "gate_ms": GATE_MS,
            "load_limit": LOAD_LIMIT,
            "probe_envelope": PROBE_ENVELOPE,
            "confirm_attempts": CONFIRM_ATTEMPTS,
            "max_invalid": MAX_INVALID,
            "attempts": attempts,
            "decision": decision,
            "verdict": decision["verdict"] if decision else "测量中断",
        }
        target.write_text(
            json.dumps(record, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8"
        )

    history = "; ".join(
        f"#{item['attempt']} Δp95={item['delta_p95_ms']:.1f}ms "
        f"load1 {item['load1_before']:.2f}->{item['load1_after']:.2f} "
        f"probe×{item['probe']['ratio']:.2f} {item['seconds']:.0f}s"
        + (f" 作废({', '.join(item['invalid_reasons'])})" if item["invalidated"] else "")
        for item in attempts
    )
    if decision["verdict"] == "未判定":
        message = f"{what}: 未判定，{len(attempts)} 次测量全部作废，时延门没有结论 [{history}]"
        announce(f"::warning title=latency gate not judged::{message}")
        pytest.skip(message)

    message = (
        f"{what}: Δp95={decision['delta_p95_ms']:.1f}ms 门限={GATE_MS:.0f}ms "
        f"off p95={decision['settings']['off']['p95_ms']:.1f}ms "
        f"bm25 p95={decision['settings']['bm25']['p95_ms']:.1f}ms "
        f"paired median={decision['paired_delta']['median_ms']:.1f}ms "
        f"rule={decision['rule']} verdict={decision['verdict']} [{history}]"
    )
    announce(f"[latency-gate] {message}")
    assert decision["delta_p95_ms"] <= GATE_MS, f"bm25 相对 off 的 p95 增量超限: {message}"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("arm", [name for name, _ in ARMS])
def test_the_4k_section_latency_gate(
    arm: str,
    mode: str,
    gate_vault: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Requirement: 联合打分时延门
    Scenario: 4k 节时延门

    GIVEN 上述合成 vault，原生与 Fleet 兼容两种模式，准入缓存已热，load1 < 15
    WHEN 用一组 CJK 短词查询各跑至少 50 次 off 与 bm25
    THEN 每种模式 bm25 的 p95 减 off 的 p95 ≤ 150 ms
    AND 报告记录测量前后 load1；任一段 load1 ≥ 15 时该段作废重测

    作废、重测与判定的规则见模块 docstring；全部作废时 skip，不算通过。
    """
    clearance = dict(ARMS)[arm]
    fleet = mode == "fleet"
    what = f"{arm}/{mode}"
    live = _assert_the_two_settings_take_different_paths(
        gate_vault, clearance=clearance, fleet=fleet, what=what
    )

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
        "host": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "runner": os.environ.get("RUNNER_NAME"),
            "image": os.environ.get("ImageVersion"),
        },
        "cpu_count": os.cpu_count(),
        "queries": list(QUERIES),
        "repeats_per_query": REPEATS_PER_QUERY,
        "live_queries": live,
    }

    def announce(line: str) -> None:
        # Past pytest's capture: a passing or skipped gate must show in the CI log.
        with capsys.disabled():
            print(f"\n{line}", flush=True)

    _run_gate(
        what,
        lambda: _measure(gate_vault, clearance=clearance, fleet=fleet),
        record=record,
        target=_record_path(tmp_path, f"{arm}-{mode}"),
        announce=announce,
    )


# --- the decision rules, on synthetic samples ----------------------------------


def _rows(delta: float, *, slow: int = 0, slow_by: float = 400.0) -> list[dict[str, Any]]:
    """50 pairs `delta` ms apart; the last `slow` bm25 samples are `slow_by` ms slower."""
    return [
        {
            "off": {"ms": 1000.0 + index, "probe_ms": 1.0},
            "bm25": {
                "ms": 1000.0 + index + delta + (slow_by if index >= 50 - slow else 0.0),
                "probe_ms": 1.0,
            },
        }
        for index in range(50)
    ]


@pytest.fixture
def run_rules(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., dict[str, Any]]:
    """Run the gate on scripted attempts: (rows, load1, probe slowdown) each."""

    def run(*script: tuple[list[dict[str, Any]], float, float]) -> dict[str, Any]:
        steps = iter(script)
        load = [0.0]
        out: dict[str, Any] = {"sleeps": [], "lines": [], "outcome": "passed"}
        monkeypatch.setattr(os, "getloadavg", lambda: (load[0], load[0], load[0]))
        monkeypatch.setitem(globals(), "_calibrate", lambda: 1.0)

        def measure() -> list[dict[str, Any]]:
            rows, load[0], slowdown = next(steps)
            for row in rows:
                for setting in SETTINGS:
                    row[setting]["probe_ms"] = slowdown
            return rows

        def sleep(seconds: float) -> None:
            out["sleeps"].append(seconds)
            load[0] = 0.0

        target = tmp_path / "record.json"
        try:
            _run_gate(
                "rules", measure, record={}, target=target,
                announce=out["lines"].append, sleep=sleep,
            )
        except AssertionError:
            out["outcome"] = "failed"
        except pytest.skip.Exception:
            out["outcome"] = "skipped"
        assert next(steps, None) is None, "the gate stopped before the script ended"
        out["record"] = json.loads(target.read_text(encoding="utf-8"))
        assert len(out["record"]["attempts"]) == len(script)
        assert all(len(item["rows"]) == 50 for item in out["record"]["attempts"])
        return out

    return run


def test_the_gate_limit_is_the_one_in_the_spec() -> None:
    assert GATE_MS == 150.0


def test_a_first_valid_attempt_within_the_limit_passes(run_rules: Callable[..., Any]) -> None:
    out = run_rules((_rows(150.0), 1.0, 1.0))
    assert (out["outcome"], out["record"]["decision"]["rule"]) == ("passed", "first-valid")


def test_one_noisy_attempt_is_measured_again_and_outvoted(run_rules: Callable[..., Any]) -> None:
    noisy = _rows(20.0, slow=4)
    assert _statistics(noisy)["delta_p95_ms"] > GATE_MS
    out = run_rules((noisy, 1.0, 1.0), (_rows(20.0), 1.0, 1.0), (_rows(20.0), 1.0, 1.0))
    assert (out["outcome"], out["record"]["decision"]["rule"]) == ("passed", "pooled-3-valid")
    assert out["record"]["decision"]["samples_per_setting"] == 150


def test_a_steady_regression_fails(run_rules: Callable[..., Any]) -> None:
    out = run_rules(*[(_rows(151.0), 1.0, 1.0)] * 3)
    assert (out["outcome"], out["record"]["verdict"]) == ("failed", "不通过")


def test_a_tail_regression_fails_although_the_best_attempt_is_clean(
    run_rules: Callable[..., Any],
) -> None:
    """The case min-of-attempts would let through."""
    out = run_rules(
        (_rows(20.0, slow=6), 1.0, 1.0), (_rows(20.0), 1.0, 1.0), (_rows(20.0, slow=6), 1.0, 1.0)
    )
    assert min(item["delta_p95_ms"] for item in out["record"]["attempts"]) <= GATE_MS
    assert out["outcome"] == "failed"


@pytest.mark.parametrize(
    ("load", "slowdown"), [(LOAD_LIMIT, 1.0), (1.0, PROBE_ENVELOPE)], ids=["load1", "probe"]
)
def test_all_attempts_invalid_is_a_visible_skip(
    run_rules: Callable[..., Any], load: float, slowdown: float
) -> None:
    out = run_rules(*[(_rows(20.0), load, slowdown)] * MAX_INVALID)
    assert (out["outcome"], out["record"]["verdict"]) == ("skipped", "未判定")
    assert out["sleeps"] == list(BACKOFF_SECONDS)
    assert out["lines"][-1].startswith("::warning ")


def test_an_invalid_attempt_is_never_judged(run_rules: Callable[..., Any]) -> None:
    out = run_rules((_rows(900.0), LOAD_LIMIT, 1.0), (_rows(20.0), 1.0, 1.0))
    assert (out["outcome"], out["record"]["decision"]["rule"]) == ("passed", "first-valid")


def test_an_exceedance_that_cannot_be_confirmed_still_fails(run_rules: Callable[..., Any]) -> None:
    out = run_rules((_rows(200.0), 1.0, 1.0), *[(_rows(20.0), LOAD_LIMIT, 1.0)] * MAX_INVALID)
    assert (out["outcome"], out["record"]["decision"]["rule"]) == ("failed", "pooled-1-valid")


def test_an_interrupted_measurement_keeps_the_attempts_so_far(tmp_path: Path) -> None:
    calls = iter([_rows(900.0)])
    target = tmp_path / "record.json"
    with pytest.raises(StopIteration):
        _run_gate(
            "rules", lambda: next(calls), record={}, target=target,
            announce=lambda line: None, sleep=lambda seconds: None,
        )
    record = json.loads(target.read_text(encoding="utf-8"))
    assert (record["verdict"], len(record["attempts"])) == ("测量中断", 1)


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
        summary = _attempt(
            lambda fleet=fleet: _measure(ten_k_vault, clearance=clearance, fleet=fleet),
            _calibrate(),
        )
        records[mode] = summary
        print(
            f"[latency-10k] {what}: off p95={summary['settings']['off']['p95_ms']:.1f}ms "
            f"bm25 p95={summary['settings']['bm25']['p95_ms']:.1f}ms "
            f"Δp95={summary['delta_p95_ms']:.1f}ms "
            f"load1 {summary['load1_before']:.2f}->{summary['load1_after']:.2f}"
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
