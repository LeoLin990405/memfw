"""Unit tests for CLI orchestration. All collectors can be replaced independently."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from tests._status_budget import ROOMY_BUDGET, ROOMY_DEADLINE_MS

SECTIONS = (
    "memories", "conversations", "notes", "tiers",
    "catalog", "candidates", "retrieval", "cost",
)


def test_status_full_init(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "vault"
    Repository(root).init()
    result = CliRunner().invoke(
        app, ["status", "--root", str(root), "--full", "--json", *ROOMY_BUDGET],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["schema"] == "status-overview/1"
    assert payload["overall"] == {"state": "ok", "reasons": []}
    assert set(payload) == {"schema", "generated_at", "overall", "segments"}
    assert datetime.fromisoformat(payload["generated_at"]).utcoffset().total_seconds() == 0
    assert tuple(payload["segments"]) == SECTIONS
    assert [section["state"] for section in payload["segments"].values()] == [
        "ok", "absent", "absent", "ok", "absent", "ok", "not_probed", "unknown",
    ]
    for section in payload["segments"].values():
        assert set(section) == {"state", "reasons", "data"}


def test_status_full_deadline_and_error_isolate_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.runtime import status_overview

    release = threading.Event()
    order: list[str] = []

    def slow(_root: Path) -> dict[str, Any]:
        order.append("memories")
        release.wait(10)
        return {"state": "ok", "reasons": []}

    def broken(_root: Path) -> dict[str, Any]:
        order.append("conversations")
        raise ValueError("synthetic exception body must never reach the caller")

    def healthy(_root: Path) -> dict[str, Any]:
        order.append("healthy")
        return {"state": "ok", "reasons": [], "notes": 3}

    def forbidden(_root: Path) -> dict[str, Any]:
        pytest.fail("retrieval collector called without --probe")

    collectors = dict.fromkeys(SECTIONS, healthy)
    collectors.update(memories=slow, conversations=broken, retrieval=forbidden)
    monkeypatch.setattr(status_overview, "_section_collectors", lambda **_: collectors)
    started = time.monotonic()
    try:
        result = CliRunner().invoke(app, [
            "status", "--full", "--json", "--deadline-ms", "200", "--root", str(tmp_path),
        ])
        elapsed = time.monotonic() - started
        assert order == ["memories", "conversations", *["healthy"] * 5]
        assert elapsed < 1.5
        assert result.exit_code == 2, result.output
        assert "synthetic exception body" not in result.output
        payload = json.loads(result.stdout)
        assert payload["overall"] == {
            "state": "error", "reasons": ["memories:deadline", "conversations:corrupt"],
        }
        sections = payload["segments"]
        assert sections["memories"] == {"state": "degraded", "reasons": ["deadline"]}
        assert sections["conversations"] == {
            "state": "error", "reasons": ["corrupt"], "data": {},
        }
        assert sections["notes"]["data"]["notes"] == 3
        assert sections["retrieval"]["state"] == "not_probed"
    finally:
        release.set()


def test_status_full_probe_exit_and_view_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.runtime import status_overview

    calls: list[Path] = []

    def healthy(_root: Path) -> dict[str, Any]:
        return {"state": "ok", "reasons": []}

    def probe(root: Path) -> dict[str, Any]:
        calls.append(root)
        return {"state": "degraded", "reasons": ["source_degraded:notes"]}

    collectors = dict.fromkeys(SECTIONS, healthy)
    collectors["retrieval"] = probe
    monkeypatch.setattr(status_overview, "_section_collectors", lambda **_: collectors)
    result = CliRunner().invoke(app, ["status", "--full", "--probe", "--root", str(tmp_path)])
    assert result.exit_code == 1, result.output
    assert calls == [tmp_path]
    assert result.stdout.splitlines()[0] == "总体：degraded retrieval:source_degraded:notes"
    machine = CliRunner().invoke(app, [
        "status", "--full", "--probe", "--root", str(tmp_path), "--json",
    ])
    payload = json.loads(machine.stdout)
    assert payload["overall"] == {
        "state": "degraded", "reasons": ["retrieval:source_degraded:notes"],
    }


@pytest.mark.parametrize("probe", [True, False])
def test_status_shares_remaining_time_in_order_after_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe: bool,
) -> None:
    """Ruling M1: equal base shares with cumulative boundaries, so time an
    earlier segment leaves unused carries over to the following segments."""

    from memfw.runtime import status_overview

    clock = 0.0
    calls: list[tuple[str, float]] = []
    spent = {"memories": 0.5, "conversations": 0.25}

    def prepare(*, runs: int, now: datetime):
        nonlocal clock
        assert runs == 23
        clock += 20
        return {name: name for name in SECTIONS}

    def collect(_root: Path, name: str, until: float, delay_ms: int, **_: Any):
        nonlocal clock
        calls.append((name, until - clock))
        assert delay_ms == 0
        clock += spent.get(name, 0)
        return {"state": "ok", "reasons": []}

    monkeypatch.setattr(status_overview, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(status_overview, "_section_collectors", prepare)
    monkeypatch.setattr(status_overview, "_collect_before", collect)
    args = ["status", "--full", "--runs", "23", *(["--probe"] if probe else [])]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    active = [name for name in SECTIONS if probe or name != "retrieval"]
    assert [name for name, _ in calls] == active
    share = 5 / len(active)
    used = [0.0, 0.5, *[0.75] * (len(active) - 2)]
    assert [budget for _, budget in calls] == pytest.approx(
        [share * (index + 1) - used[index] for index in range(len(active))]
    )
    # The last segment always runs to the overall deadline itself.
    assert calls[-1][1] == pytest.approx(5 - 0.75)
    # The third segment (notes) gets its own share plus what the first two
    # segments left unused, not an equal split of what remains.
    assert calls[2][1] > (5 - 0.75) / (len(active) - 2)


def test_status_unused_budget_carries_over_to_the_next_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ruling M1 end to end: a segment slower than one equal share still
    finishes when the segments before it were fast, and the total stays
    within the deadline."""

    from memfw.runtime import status_overview

    def fast(_root: Path) -> dict[str, Any]:
        return {"state": "ok", "reasons": []}

    def slow_notes(_root: Path) -> dict[str, Any]:
        time.sleep(0.3)
        return {"state": "ok", "reasons": [], "notes": 1}

    collectors = dict.fromkeys(SECTIONS, fast)
    collectors["notes"] = slow_notes
    monkeypatch.setattr(status_overview, "_section_collectors", lambda **_: collectors)
    started = time.monotonic()
    # 7 collected segments share 1400 ms: one share is 200 ms, notes may use
    # until 600 ms after the start because the first two segments were fast.
    payload, code = status_overview.collect_overview(tmp_path, probe=False, deadline_ms=1400)
    assert time.monotonic() - started < 1.4 + 0.5
    assert code == 0, payload
    assert payload["segments"]["notes"]["data"] == {"notes": 1}


def test_status_reasons_follow_segment_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ruling I-2: overall reasons follow segment order, then each segment's
    own reason order, without duplicates -- not lexicographic order."""

    from memfw.runtime import status_overview

    returned = {
        "memories": {"state": "degraded", "reasons": ["zeta", "alpha", "zeta"]},
        "notes": {"state": "error", "reasons": ["beta"]},
        "cost": {"state": "degraded", "reasons": ["alpha"]},
    }

    def make(name: str):
        return lambda _root: returned.get(name, {"state": "ok", "reasons": []})

    collectors = {name: make(name) for name in SECTIONS}
    monkeypatch.setattr(status_overview, "_section_collectors", lambda **_: collectors)
    payload, code = status_overview.collect_overview(tmp_path, probe=False)
    assert code == 2
    assert payload["overall"]["reasons"] == [
        "memories:zeta", "memories:alpha", "notes:beta", "cost:alpha",
    ]


def test_status_deadline_reasons_follow_segment_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ruling I-2 with ``--deadline-ms 1``: every collected segment misses
    its deadline and the reasons keep segment order."""

    from memfw.runtime import status_overview

    release = threading.Event()

    def blocked(_root: Path) -> dict[str, Any]:
        release.wait(10)
        return {"state": "ok", "reasons": []}

    monkeypatch.setattr(
        status_overview, "_section_collectors", lambda **_: dict.fromkeys(SECTIONS, blocked),
    )
    try:
        result = CliRunner().invoke(app, [
            "status", "--full", "--probe", "--json", "--deadline-ms", "1",
            "--root", str(tmp_path),
        ])
    finally:
        release.set()
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["overall"]["reasons"] == [f"{name}:deadline" for name in SECTIONS]


def test_status_watch_probe_does_not_overlap_a_running_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ruling M6: while the previous frame's probe still runs, the next frame
    does not start another one; retrieval reports the deadline section."""

    from memfw.runtime import status_overview

    release = threading.Event()
    entered = threading.Event()
    probes: list[int] = []

    def healthy(_root: Path) -> dict[str, Any]:
        return {"state": "ok", "reasons": []}

    def probe(_root: Path) -> dict[str, Any]:
        probes.append(1)
        entered.set()
        release.wait(10)
        return {"state": "ok", "reasons": [], "semantic": "none"}

    collectors = dict.fromkeys(SECTIONS, healthy)
    collectors["retrieval"] = probe
    monkeypatch.setattr(status_overview, "_section_collectors", lambda **_: collectors)
    guard = status_overview.ProbeGuard()
    deadline = {"state": "degraded", "reasons": ["deadline"]}
    try:
        first, code = status_overview.collect_overview(
            tmp_path, probe=True, deadline_ms=300, probe_guard=guard,
        )
        assert code == 1
        assert first["segments"]["retrieval"] == deadline
        assert entered.wait(5)

        # A caller without the loop's guard (another command) is unaffected.
        other, _code = status_overview.collect_overview(tmp_path, probe=True, deadline_ms=300)
        assert other["segments"]["retrieval"] == deadline
        before = len(probes)
        started = time.monotonic()
        second, code = status_overview.collect_overview(
            tmp_path, probe=True, deadline_ms=300, probe_guard=guard,
        )
        assert code == 1
        assert second["segments"]["retrieval"] == deadline
        assert second["overall"]["reasons"] == ["retrieval:deadline"]
        assert time.monotonic() - started < 1
        assert len(probes) == before  # the guarded frame started no probe
        assert guard.skipped == 1
    finally:
        release.set()

    waited = time.monotonic() + 5
    while guard.in_flight() and time.monotonic() < waited:
        time.sleep(0.01)
    assert not guard.in_flight()
    third, code = status_overview.collect_overview(
        tmp_path, probe=True, deadline_ms=2000, probe_guard=guard,
    )
    assert code == 0, third
    assert third["segments"]["retrieval"]["data"] == {"semantic": "none"}
    assert len(probes) == before + 1
    assert guard.skipped == 1


@pytest.mark.parametrize(
    ("options", "code"),
    [
        (["--full", "--deadline-ms", "0"], "invalid_deadline_ms"),
        (["--full", "--deadline-ms", "60001"], "invalid_deadline_ms"),
        (["--full", "--deadline-ms", "/private/status.deadline.test"], "invalid_deadline_ms"),
        (["--full", "--deadline-ms"], "invalid_status_arguments"),
        (["--full", "--runs", "0"], "invalid_runs"),
        (["--full", "--runs", "101"], "invalid_runs"),
        (["--full", "--runs", "1.5"], "invalid_runs"),
        (["--full", "--unknown=private.status.host"], "invalid_status_arguments"),
        (["--probe"], "requires_full"),
        (["--deadline-ms", "5000"], "requires_full"),
        (["--runs", "20"], "requires_full"),
        (["--watch"], "requires_full"),
    ],
)
def test_status_argument_errors_are_one_line(options: list[str], code: str) -> None:
    result = CliRunner().invoke(app, ["status", *options], env={"FORCE_COLOR": "1"})
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == f"error: {code}\n"


def test_invalid_overview_clock_has_one_safe_error_line() -> None:
    result = CliRunner().invoke(
        app, ["--now", "/synthetic/private-clock", "status", "--full"],
        env={"NO_COLOR": None, "FORCE_COLOR": "1", "TERM": "xterm-256color"},
    )
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == "error: invalid_now\n"


@pytest.mark.parametrize("testing", ["0", "1"])
def test_status_deadline_is_a_process_exit(tmp_path: Path, testing: str) -> None:
    root = tmp_path / "synthetic-vault"
    Repository(root).init()
    # With the hook on, memories sleeps 10 s and its share is all the run waits
    # for: 3500 ms makes that share 500 ms and moves the tiers boundary from
    # 571 ms (with 1000 ms) to 2 s, so a stall of over 1 s in the collectors
    # after memories no longer fails the run. With the hook off nothing waits,
    # so the real collectors get the roomy budget.
    budget = "3500" if testing == "1" else str(ROOMY_DEADLINE_MS)
    started = time.monotonic()
    result = subprocess.run(
        [
            sys.executable, "-c", "from memfw.cli import app; app(prog_name='memfw')",
            "status", "--full", "--json",
            "--root", str(root), "--deadline-ms", budget,
        ],
        env={
            "HOME": str(tmp_path / "home"),
            "TMPDIR": str(tmp_path),
            "MEMFW_TESTING": testing,
            "MEMFW_STATUS_SLOW_SEGMENT": "memories:10000",
        },
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    assert time.monotonic() - started < 3
    assert result.returncode == int(testing), result.stderr
    assert result.stderr == ""
    sections = json.loads(result.stdout)["segments"]
    if testing == "1":
        assert sections["memories"] == {"state": "degraded", "reasons": ["deadline"]}
    else:
        assert sections["memories"]["state"] == "ok"
    assert sections["tiers"]["state"] == "ok"
    assert sections["cost"]["state"] == "unknown"


def test_status_full_canary_and_vault_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import sqlite3
    from contextlib import closing

    from memfw.notes.index import NotesIndex
    from memfw.runtime.runtime import Runtime

    canaries = (
        "synthetic-private-memory-and-summary",
        "/fake/private/status-probe.md",
        "status-canary.internal.example",
        "-".join(("sk", "synthetic-status-test-0123456789abcdef")),
    )
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "vault"
    repository = Repository(root)
    repository.init()
    repository.add("Synthetic diagnostic", canaries[0])
    candidate = root / "_candidates" / canaries[2] / "pending.md"
    candidate.parent.mkdir(parents=True)
    candidate.write_text(canaries[0], encoding="utf-8")
    notes_path = root / ".memfw-notes.sqlite"
    NotesIndex(notes_path).initialize()
    with closing(sqlite3.connect(notes_path)) as connection, connection:
        connection.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [(canary, canary) for canary in canaries],
        )

    calls: list[str] = []

    def probe(_runtime: Runtime, query: str, **_kwargs: Any) -> dict[str, Any]:
        calls.append(query)
        return {
            "query": query,
            "results": [{"body": " ".join(canaries)}],
            "retrieval_health": {
                "mode": "empty",
                "reasons": [f"source_error:{canaries[2]}", "empty_degraded"],
            },
        }

    def snapshot() -> dict[Path, tuple[str | None, int]]:
        return {
            path.relative_to(root): (
                hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None,
                path.stat().st_mtime_ns,
            )
            for path in [root, *root.rglob("*")]
        }

    monkeypatch.setattr(Runtime, "recall_query", probe)
    before = snapshot()
    runner = CliRunner()
    args = ["status", "--full", "--json", *ROOMY_BUDGET, "--root", str(root)]
    offline = runner.invoke(app, args)
    assert offline.exit_code == 0, offline.output
    assert not calls

    probed = runner.invoke(app, [*args, "--probe"])
    assert probed.exit_code == 1, probed.output
    assert len(calls) == 1
    assert snapshot() == before
    for text in (*canaries, calls[0]):
        assert text not in offline.output + probed.output
    retrieval = json.loads(probed.stdout)["segments"]["retrieval"]
    assert retrieval["state"] == "degraded"
    assert retrieval["reasons"] == ["source_degraded:<host>"]


def test_status_full_probe_on_empty_vault_without_fts_index_exits_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spec: 空库探针的退出码 — retrieval ``degraded``, exit code exactly 1."""

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for key in ("MEMFW_CATALOG_DB", "MEMFW_EMBEDDING_URL", "MEMFW_ALLOWED_SOURCES"):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / "vault"
    repository = Repository(root)
    repository.init()
    assert not repository.index_path.exists()

    result = CliRunner().invoke(
        app, ["status", "--full", "--probe", "--json", "--root", str(root)],
    )
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["segments"]["retrieval"]["state"] == "degraded"
    assert payload["overall"]["state"] == "degraded"
    assert not repository.index_path.exists()


def test_status_full_probe_imports_a_local_module_factory_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ruling Q-probe-adapter (a), end to end through the CLI with no stubs."""

    import sys

    import yaml

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    module = "status_cli_local_adapter_r4"
    adapters = tmp_path / "adapters"
    adapters.mkdir()
    (adapters / f"{module}.py").write_text(
        "from memfw.ports import Availability\n"
        "class _P:\n"
        "    name = 'cli-counting'\n"
        "    def __init__(self, counter): self._counter = counter\n"
        "    def available(self): return Availability.ok()\n"
        "    def search(self, query, *, limit, budget, tenant, as_of):\n"
        "        with open(self._counter, 'a', encoding='utf-8') as out:\n"
        "            out.write(query + '\\n')\n"
        "        return []\n"
        "def factory(options): return _P(options['counter'])\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(adapters))
    monkeypatch.delitem(sys.modules, module, raising=False)
    root = tmp_path / "vault"
    repository = Repository(root)
    repository.init()
    counter = tmp_path / "counter.txt"
    config = repository.read_config()
    config["runtime"] = {"recall": {"adapter_mode": "on", "adapters": [
        {"factory": f"{module}:factory", "options": {"counter": str(counter)}},
    ]}}
    repository.config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    args = ["status", "--full", "--json", *ROOMY_BUDGET, "--root", str(root)]
    offline = CliRunner().invoke(app, args)
    assert offline.exit_code == 0, offline.output
    assert not counter.exists()
    probed = CliRunner().invoke(app, [*args, "--probe"])
    retrieval = json.loads(probed.stdout)["segments"]["retrieval"]
    assert counter.read_text(encoding="utf-8").splitlines() == ["memfw-status-probe-synthetic"]
    assert retrieval["data"]["by_provider"]["cli-counting"]["reasons"] == ["no_match"]
    assert "retrieval:source_degraded:other" not in probed.stdout
