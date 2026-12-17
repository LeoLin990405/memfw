"""The CI pytest gate's scopes and the workflow that picks them.

`.github/scripts/run-pytest.py` runs the timing nodes one at a time, runs the
record-only latency measurement only in the full scope, and deselects both from
the rest of the suite. `.github/workflows/ci.yml` uses the pr scope for pull
requests and pushes to main, and the full scope for nightly runs, manual runs
and release tags.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / ".github" / "scripts" / "run-pytest.py"
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
LINT_PREFIXES = ("ruff check", "mypy ")


def _load_runner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ci_run_pytest", RUNNER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def runner() -> ModuleType:
    return _load_runner()


def _collected(nodes: list[str]) -> str:
    return "\n".join([*nodes, "", f"{len(nodes)} tests collected in 1.00s"])


def _record_runs(
    runner: ModuleType, monkeypatch: pytest.MonkeyPatch, *, fail_on: str | None = None
) -> list[tuple[list[str], dict[str, str] | None]]:
    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run(command: list[str], env: dict[str, str] | None = None) -> int:
        calls.append((command, env))
        return 1 if fail_on is not None and fail_on in command else 0

    monkeypatch.setattr(runner, "_collect_nodes", lambda: True)
    monkeypatch.setattr(runner, "_run_pytest", fake_run)
    return calls


def _workflow() -> dict[Any, Any]:
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(workflow, dict)
    return workflow


def _triggers(workflow: dict[Any, Any]) -> dict[str, Any]:
    # PyYAML reads the bare key `on` as the boolean True.
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict), triggers
    return triggers


def _run_lines(job: dict[str, Any]) -> list[str]:
    lines = []
    for step in job["steps"]:
        for raw in str(step.get("run", "")).splitlines():
            line = raw.strip()
            if line and not line.startswith("#"):
                lines.append(line)
    return lines


# --- run-pytest.py ---------------------------------------------------------


def test_collection_accepts_every_isolated_node_once(runner: ModuleType) -> None:
    nodes = [*runner.TIMING_NODES, *runner.RECORD_ONLY_NODES]
    valid, message = runner._validate_collection(_collected(nodes))
    assert valid, message
    assert "10 exact timing nodes" in message


@pytest.mark.parametrize("which", ["timing", "record-only"])
def test_collection_refuses_a_missing_isolated_node(runner: ModuleType, which: str) -> None:
    gone = runner.TIMING_NODES[0] if which == "timing" else runner.RECORD_ONLY_NODES[0]
    nodes = [node for node in (*runner.TIMING_NODES, *runner.RECORD_ONLY_NODES) if node != gone]
    valid, message = runner._validate_collection(_collected(nodes))
    assert not valid
    assert gone in message


def test_collection_refuses_a_repeated_isolated_node(runner: ModuleType) -> None:
    nodes = [*runner.TIMING_NODES, *runner.RECORD_ONLY_NODES, runner.RECORD_ONLY_NODES[0]]
    valid, message = runner._validate_collection(_collected(nodes))
    assert not valid
    assert "repeated 1" in message


def test_record_only_node_names_a_test_in_the_suite(runner: ModuleType) -> None:
    for node in runner.RECORD_ONLY_NODES:
        path, name = node.split("::")
        assert f"def {name}(" in (ROOT / path).read_text(encoding="utf-8"), node


def test_the_rest_deselects_every_isolated_node_and_lists_the_slowest(
    runner: ModuleType,
) -> None:
    command = runner.rest_command()
    deselected = {
        arg.removeprefix("--deselect=") for arg in command if arg.startswith("--deselect=")
    }
    assert deselected == {*runner.TIMING_NODES, *runner.RECORD_ONLY_NODES}
    assert f"--durations={runner.SLOWEST_SHOWN}" in command


def test_record_env_points_the_latency_record_into_the_directory(
    runner: ModuleType, tmp_path: Path
) -> None:
    assert runner.record_env(None) is None
    env = runner.record_env(tmp_path)
    assert env is not None
    assert env[runner.LATENCY_RECORD_VAR] == str(tmp_path / "cjk-latency-gate.json")


def test_pr_scope_never_runs_the_record_only_node(
    runner: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _record_runs(runner, monkeypatch)
    assert runner.main(["--scope", "pr", "--record-dir", str(tmp_path / "records")]) == 0
    isolated = [command[-1] for command, _ in calls[:-1]]
    assert isolated == list(runner.TIMING_NODES)
    assert calls[-1] == (runner.rest_command(), None)
    assert not (tmp_path / "records").exists()


@pytest.mark.parametrize("argv", [["--scope", "full"], []], ids=["explicit", "default"])
def test_full_scope_runs_the_record_only_node_alone_with_its_record_path(
    runner: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str]
) -> None:
    records = tmp_path / "records"
    calls = _record_runs(runner, monkeypatch)
    assert runner.main([*argv, "--record-dir", str(records)]) == 0
    timing = len(runner.TIMING_NODES)
    assert [command[-1] for command, _ in calls[:timing]] == list(runner.TIMING_NODES)
    assert all(env is None for _, env in calls[:timing])
    record_calls = calls[timing:-1]
    assert [command for command, _ in record_calls] == [
        runner.isolated_command(node) for node in runner.RECORD_ONLY_NODES
    ]
    for _, env in record_calls:
        assert env is not None
        assert env[runner.LATENCY_RECORD_VAR] == str(records / "cjk-latency-gate.json")
    assert calls[-1] == (runner.rest_command(), None)
    assert records.is_dir()


def test_a_failing_record_only_node_fails_the_gate(
    runner: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _record_runs(runner, monkeypatch, fail_on=runner.RECORD_ONLY_NODES[0])
    assert runner.main(["--scope", "full"]) == 1
    assert calls[-1][0] == runner.rest_command()  # the rest still runs


def test_an_unknown_scope_is_refused(runner: ModuleType) -> None:
    with pytest.raises(SystemExit):
        runner.main(["--scope", "everything"])


def test_isolated_runs_use_this_interpreter(runner: ModuleType) -> None:
    assert runner.isolated_command("x")[:3] == [sys.executable, "-m", "pytest"]
    assert runner.rest_command()[:3] == [sys.executable, "-m", "pytest"]


# --- ci.yml ----------------------------------------------------------------


def test_push_runs_only_on_main_and_release_tags() -> None:
    triggers = _triggers(_workflow())
    assert triggers["push"] == {"branches": ["main"], "tags": ["v*"]}
    assert "pull_request" in triggers
    assert triggers["schedule"] and "workflow_dispatch" in triggers


def test_only_a_pull_requests_own_runs_cancel_each_other() -> None:
    concurrency = _workflow()["concurrency"]
    assert concurrency["cancel-in-progress"] is True
    group = concurrency["group"]
    assert "github.event.pull_request.number" in group
    assert "github.run_id" in group  # every other run has a group of its own


def test_scope_is_full_for_nightly_manual_and_tag_runs_and_pr_otherwise() -> None:
    checks = _workflow()["jobs"]["checks"]
    scope = checks["env"]["PYTEST_SCOPE"]
    for event in ("github.event_name == 'schedule'", "github.event_name == 'workflow_dispatch'"):
        assert event in scope
    assert "startsWith(github.ref, 'refs/tags/')" in scope
    assert scope.replace(" ", "").endswith("&&'full'||'pr'}}")
    pytest_lines = [line for line in _run_lines(checks) if "run-pytest.py" in line]
    assert pytest_lines == [
        'python .github/scripts/run-pytest.py --scope "$PYTEST_SCOPE" '
        '--record-dir "$RUNNER_TEMP/latency-records"'
    ]


def test_the_latency_record_is_uploaded_in_the_full_scope() -> None:
    steps = _workflow()["jobs"]["checks"]["steps"]
    uploads = [
        step for step in steps if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert len(uploads) == 1
    upload = uploads[0]
    assert "always()" in upload["if"] and "env.PYTEST_SCOPE == 'full'" in upload["if"]
    assert upload["with"]["path"] == "${{ runner.temp }}/latency-records/"


def test_lint_job_runs_the_same_lint_commands_as_checks_without_pytest() -> None:
    jobs = _workflow()["jobs"]
    lint_lines = _run_lines(jobs["lint"])
    checks_lint = [line for line in _run_lines(jobs["checks"]) if line.startswith(LINT_PREFIXES)]
    assert checks_lint, "checks lost its lint commands"
    assert [line for line in lint_lines if line.startswith(LINT_PREFIXES)] == checks_lint
    assert not any("pytest" in line for line in lint_lines)
    # The same installs as checks, so mypy sees the same packages.
    installs = [line for line in _run_lines(jobs["checks"]) if line.startswith("pip install")]
    assert [line for line in lint_lines if line.startswith("pip install")] == installs
