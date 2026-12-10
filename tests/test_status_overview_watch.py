"""Cadence, output and signal behavior of the status watch command."""

from __future__ import annotations

import json
import select
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.runtime import Runtime, status_overview
from tests._status_budget import ROOMY_BUDGET

NOW = "2026-12-04T12:00:00+00:00"


@pytest.mark.parametrize("value", ["", "4", "0", "-1", "5.5", "/synthetic/private-watch"])
def test_watch_validation_has_one_safe_error_line(value: str) -> None:
    result = CliRunner().invoke(app, ["status", "--full", "--watch", value])
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == "error: invalid_watch\n"


def test_bare_watch_accepts_short_root_with_attached_value(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    Repository(root).init()
    result = CliRunner().invoke(
        app, ["status", "--full", "--json", *ROOMY_BUDGET, "--watch", f"-r{root}"],
        env={
            "HOME": str(tmp_path / "home"),
            "MEMFW_TESTING": "1",
            "MEMFW_STATUS_WATCH_FRAMES": "1",
        },
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["segments"]["memories"]["state"] == "ok"


def _watch_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    watch_args: list[str], seconds: int, as_json: bool,
) -> None:
    from memfw.runtime import status_overview_watch

    repository = Repository(tmp_path / "synthetic-vault")
    repository.init()
    repository.add("Synthetic title", "Synthetic body.")
    home = tmp_path / "test-home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MEMFW_TESTING", "1")
    monkeypatch.setenv("MEMFW_STATUS_WATCH_FRAMES", "3")
    clock = 100.0
    starts: list[float] = []
    probes: list[str] = []
    original = status_overview.collect_overview

    def sleep(duration: float) -> None:
        nonlocal clock
        clock += duration

    def collect(root: Path, **kwargs: Any) -> tuple[dict[str, Any], int]:
        starts.append(clock)
        sleep(1.25)
        return original(root, **kwargs)

    def probe(_runtime: Runtime, query: str, **_kwargs: Any) -> dict[str, Any]:
        probes.append(query)
        return {"retrieval_health": {"mode": "degraded", "reasons": ["semantic_partial"]}}

    def snapshot() -> dict[Path, tuple[int, bytes | None]]:
        return {
            path: (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
            for path in [repository.root, *repository.root.rglob("*")]
        }

    monkeypatch.setattr(
        status_overview_watch, "time", SimpleNamespace(monotonic=lambda: clock, sleep=sleep),
    )
    monkeypatch.setattr(status_overview, "collect_overview", collect)
    monkeypatch.setattr(Runtime, "recall_query", probe)
    before = snapshot()
    previous = {signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)}
    result = CliRunner().invoke(app, [
        "--now", NOW, "status", "--full", "--probe", *ROOMY_BUDGET, *watch_args,
        "--root", str(repository.root),
    ], env={"COLUMNS": "40", "NO_COLOR": None, "FORCE_COLOR": "1", "TERM": "xterm-256color"})
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    assert starts == pytest.approx([100.0, 100.0 + seconds, 100.0 + 2 * seconds])
    assert probes == ["memfw-status-probe-synthetic"] * 3
    assert snapshot() == before
    assert not home.exists()
    assert previous == {signum: signal.getsignal(signum) for signum in previous}
    lines = result.stdout.splitlines()
    if as_json:
        assert len(lines) == 3
        for line in lines:
            frame = json.loads(line)
            assert line == json.dumps(frame, ensure_ascii=False, separators=(",", ":"))
            assert frame["generated_at"] == NOW
            assert frame["overall"]["state"] == "degraded"
    else:
        heads = [index for index, line in enumerate(lines) if line == f"memfw status {NOW}"]
        assert heads[0] == 0 and len(heads) == 3
        for first, last in zip(heads, [*heads[1:], len(lines)], strict=True):
            assert lines[first + 1] == "总体：degraded retrieval:probe_failed"
            assert "需要你处理" in lines[first:last]
        assert all(char == "\n" or char.isprintable() for char in result.stdout)


@pytest.mark.parametrize(
    ("watch_args", "seconds", "as_json"),
    [
        (["--watch", "5", "--json"], 5, True),
        (["--watch", "--json"], 30, True),
        (["--watch=5"], 5, False),
    ],
)
def test_watch_frames_share_one_read_only_overview_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    watch_args: list[str], seconds: int, as_json: bool,
) -> None:
    _watch_frames(tmp_path, monkeypatch, watch_args, seconds, as_json)


def test_watch_frames_hold_when_memories_overruns_its_default_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Self-check for the slow-runner flake (push run 48544848143).

    The gated hook holds memories for 1 s of real time, longer than its share
    of the default 5000 ms budget (625 ms with ``--probe``, 714 ms without),
    as the loaded runner did. With the default budget that still turns
    memories into ``deadline``; the watch frames run on ``ROOMY_BUDGET`` and
    must come out exactly as on a fast host.
    """
    monkeypatch.setenv("MEMFW_TESTING", "1")
    monkeypatch.setenv("MEMFW_STATUS_SLOW_SEGMENT", "memories:1000")
    monkeypatch.setenv("HOME", str(tmp_path / "control-home"))
    control = tmp_path / "control-vault"
    Repository(control).init()
    default_budget = CliRunner().invoke(app, [
        "--now", NOW, "status", "--full", "--json", "--root", str(control),
    ])
    assert default_budget.exit_code == 1, default_budget.output
    assert "memories:deadline" in json.loads(default_budget.stdout)["overall"]["reasons"]
    _watch_frames(tmp_path, monkeypatch, ["--watch=5"], 5, False)


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_watch_process_finishes_frame_and_exits_zero(tmp_path: Path, signum: int) -> None:
    root = tmp_path / "vault"
    Repository(root).init()
    ready, release = tmp_path / "ready", tmp_path / "release"
    code = """
import sys
import time
from pathlib import Path
from memfw.cli import app
from memfw.runtime import status_overview

ready, release = map(Path, sys.argv[1:3])
del sys.argv[1:3]
original = status_overview.collect_overview

def hold(*args, **kwargs):
    ready.touch()
    while not release.exists():
        time.sleep(0.01)
    return original(*args, **kwargs)

status_overview.collect_overview = hold
app(prog_name="memfw")
"""
    with subprocess.Popen(
        [
            sys.executable, "-c", code, str(ready), str(release), "--now", NOW,
            "status", "--full", "--json", "--watch", "5", "--root", str(root),
        ],
        env={
            "HOME": str(tmp_path / "home"),
            "TMPDIR": str(tmp_path),
            "MEMFW_STATUS_WATCH_FRAMES": "1",
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            until = time.monotonic() + 5
            while not ready.exists() and process.poll() is None and time.monotonic() < until:
                time.sleep(0.01)
            assert ready.exists(), "the child did not start a frame"
            process.send_signal(signum)
            release.touch()
            stdout, stderr = process.communicate(timeout=3)
            assert process.returncode == 0
        finally:
            if process.poll() is None:
                process.kill()
    assert stderr == ""
    assert len(stdout.splitlines()) == 1
    assert json.loads(stdout)["generated_at"] == NOW


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_signal_before_first_frame_exits_zero_without_traceback(
    tmp_path: Path, signum: int,
) -> None:
    """Ruling M4: the handlers are in place from the command's entry.

    The gated hook holds the child right after the handlers are installed,
    before the overview modules are imported or any frame is drawn, and
    announces that through a file, so the signal lands in that window
    without depending on timing or load.
    """
    root = tmp_path / "vault"
    Repository(root).init()
    ready = tmp_path / "handlers-installed"
    with subprocess.Popen(
        [
            sys.executable, "-c", "from memfw.cli import app; app(prog_name='memfw')",
            "--now", NOW, "status", "--full", "--json", "--watch", "5", "--root", str(root),
        ],
        env={
            "HOME": str(tmp_path / "home"),
            "TMPDIR": str(tmp_path),
            "MEMFW_TESTING": "1",
            "MEMFW_STATUS_WATCH_READY_FILE": str(ready),
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            until = time.monotonic() + 30
            while not ready.exists() and process.poll() is None and time.monotonic() < until:
                time.sleep(0.01)
            assert ready.exists(), "the child did not reach the installed handlers"
            process.send_signal(signum)
            process.send_signal(signum)
            stdout, stderr = process.communicate(timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
    assert process.returncode == 0
    assert stderr == ""
    assert stdout == ""


def test_pre_frame_hold_is_gated_by_memfw_testing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.runtime.status_overview_watch import WatchSignals

    ready = tmp_path / "ready"
    monkeypatch.setenv("MEMFW_STATUS_WATCH_READY_FILE", str(ready))
    for testing in (None, "0", "true"):
        if testing is None:
            monkeypatch.delenv("MEMFW_TESTING", raising=False)
        else:
            monkeypatch.setenv("MEMFW_TESTING", testing)
        started = time.monotonic()
        WatchSignals().hold_for_tests()
        assert time.monotonic() - started < 1
        assert not ready.exists()


def test_watch_flushes_to_pipe_and_ignores_ungated_frame_limit(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    Repository(root).init()
    with subprocess.Popen(
        [
            sys.executable, "-c", "from memfw.cli import app; app(prog_name='memfw')",
            "--now", NOW, "status", "--full", "--watch", "--root", str(root),
        ],
        env={
            "HOME": str(tmp_path / "home"),
            "TMPDIR": str(tmp_path),
            "MEMFW_STATUS_WATCH_FRAMES": "1",
            "MEMFW_STATUS_WATCH_READY_FILE": str(tmp_path / "ungated-ready"),
            "FORCE_COLOR": "1",
            "TERM": "xterm-256color",
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            assert process.stdout is not None
            assert select.select([process.stdout], [], [], 5)[0]
            assert process.stdout.readline().rstrip("\n") == f"memfw status {NOW}"
            with pytest.raises(subprocess.TimeoutExpired):
                process.wait(timeout=0.2)
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=3) == 0
            assert process.stderr is not None
            stdout, stderr = process.stdout.read(), process.stderr.read()
        finally:
            if process.poll() is None:
                process.kill()
    assert stderr == ""
    assert "需要你处理" in stdout
    assert "memfw status " not in stdout
    assert not (tmp_path / "ungated-ready").exists()
