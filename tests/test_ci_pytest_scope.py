"""The CI pytest gate: scopes, shards, the `checks` aggregate and the workflow.

`.github/scripts/run-pytest.py` runs the timing nodes one at a time, runs the
record-only latency measurement only in the full scope, deselects both from the
rest, and splits the rest by file into shards. `.github/scripts/check-shards.py`
is the `checks` gate over the shards' manifests. `.github/workflows/ci.yml`
uses the pr scope for pull requests and pushes to main, and the full scope for
nightly runs, manual runs and release tags.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
DURATIONS = ROOT / ".github" / "test-durations.json"
LINT_PREFIXES = ("ruff check", "mypy ")
PLAIN_NODES = (
    "tests/test_alpha.py::test_one",
    "tests/test_alpha.py::test_two",
    "tests/test_beta.py::test_one",
    "tests/sub/test_gamma.py::TestCase::test_one",
    "tests/sub/test_gamma.py::test_param[a]",
)
REQUIRED_JOBS = ["lint", "pytest", "standalone-wheels"]
SUCCESS = {job: {"result": "success"} for job in REQUIRED_JOBS}


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def runner() -> ModuleType:
    return _load("run-pytest")


@pytest.fixture
def checker() -> ModuleType:
    return _load("check-shards")


def _collected(nodes: list[str]) -> str:
    return "\n".join([*nodes, "", f"{len(nodes)} tests collected in 1.00s"])


def _all_nodes(runner: ModuleType) -> list[str]:
    return [*PLAIN_NODES, *runner.TIMING_NODES, *runner.RECORD_ONLY_NODES]


def _write_junit(
    path: Path, tests: int, failures: int = 0, skipped: int = 0, *, nodes: tuple[str, ...] = ()
) -> None:
    root = ET.Element("testsuites")
    suite = ET.SubElement(
        root,
        "testsuite",
        tests=str(tests),
        failures=str(failures),
        errors="0",
        skipped=str(skipped),
    )
    for node in nodes:
        file, name = node.split("::", 1)
        ET.SubElement(suite, "testcase", file=file, name=name)
    path.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(path)


def _named_nodes(command: list[str]) -> list[str]:
    return [arg for arg in command if "::" in arg and not arg.startswith("-")]


def _is_rest(command: list[str]) -> bool:
    return any(arg.startswith("--deselect=") for arg in command)


class FakePytest:
    """Stands in for the pytest processes: records calls, writes junit reports."""

    def __init__(self, runner: ModuleType, *, fail_on: str | None = None, short: int = 0):
        self.runner = runner
        self.fail_on = fail_on
        self.short = short
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []

    def __call__(self, command: list[str], env: dict[str, str] | None = None) -> int:
        self.calls.append((command, env))
        junit = next(
            (Path(arg.split("=", 1)[1]) for arg in command if arg.startswith("--junitxml=")),
            None,
        )
        if junit is not None:
            if _is_rest(command):
                files = {arg for arg in command if arg.endswith(".py") and not arg.startswith("-")}
                isolated = {*self.runner.TIMING_NODES, *self.runner.RECORD_ONLY_NODES}
                ran = [
                    node
                    for node in _all_nodes(self.runner)
                    if self.runner.node_file(node) in files and node not in isolated
                ]
                count = len(ran) - self.short
                _write_junit(junit, count, nodes=tuple(ran[:count]))
            else:
                _write_junit(junit, 1)
        return 1 if self.fail_on is not None and self.fail_on in command else 0

    def isolated(self) -> list[str]:
        return [
            node
            for command, _ in self.calls
            if not _is_rest(command)
            for node in _named_nodes(command)
        ]

    def rest(self) -> list[list[str]]:
        return [command for command, _ in self.calls if _is_rest(command)]


def _fake(runner: ModuleType, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> FakePytest:
    fake = FakePytest(runner, **kwargs)
    monkeypatch.setattr(runner, "_collect", lambda: _collected(_all_nodes(runner)))
    monkeypatch.setattr(runner, "_run_pytest", fake)
    return fake


def _manifest(report_dir: Path, shard: int) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((report_dir / f"shard-{shard}.json").read_text())
    return data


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


# --- run-pytest.py: collection ------------------------------------------------


def test_collection_accepts_every_isolated_node_once(runner: ModuleType) -> None:
    valid, message = runner._validate_collection(_collected(_all_nodes(runner)))
    assert valid, message
    assert "10 exact timing nodes" in message


@pytest.mark.parametrize("which", ["timing", "record-only"])
def test_collection_refuses_a_missing_isolated_node(runner: ModuleType, which: str) -> None:
    gone = runner.TIMING_NODES[0] if which == "timing" else runner.RECORD_ONLY_NODES[0]
    nodes = [node for node in _all_nodes(runner) if node != gone]
    valid, message = runner._validate_collection(_collected(nodes))
    assert not valid
    assert gone in message


def test_collection_refuses_a_repeated_isolated_node(runner: ModuleType) -> None:
    nodes = [*_all_nodes(runner), runner.RECORD_ONLY_NODES[0]]
    valid, message = runner._validate_collection(_collected(nodes))
    assert not valid
    assert "repeated 1" in message


def test_collected_nodes_stop_at_the_summary(runner: ModuleType) -> None:
    output = _collected(list(PLAIN_NODES)) + "\n\nwarnings summary\ntests/test_alpha.py::test_one\n"
    assert runner.collected_nodes(output) == list(PLAIN_NODES)


def test_record_only_node_names_a_test_in_the_suite(runner: ModuleType) -> None:
    for node in runner.RECORD_ONLY_NODES:
        path, name = node.split("::")
        assert f"def {name}(" in (ROOT / path).read_text(encoding="utf-8"), node


# --- run-pytest.py: commands ---------------------------------------------------


def test_the_rest_deselects_every_isolated_node_and_lists_the_slowest(
    runner: ModuleType, tmp_path: Path
) -> None:
    command = runner.rest_command(["tests/test_alpha.py"], tmp_path / "j.xml")
    deselected = {
        arg.removeprefix("--deselect=") for arg in command if arg.startswith("--deselect=")
    }
    assert deselected == {*runner.TIMING_NODES, *runner.RECORD_ONLY_NODES}
    assert f"--durations={runner.SLOWEST_SHOWN}" in command
    assert f"--junitxml={tmp_path / 'j.xml'}" in command
    assert command[-1] == "tests/test_alpha.py"


def test_record_env_points_the_latency_record_into_the_directory(
    runner: ModuleType, tmp_path: Path
) -> None:
    assert runner.record_env(None) is None
    env = runner.record_env(tmp_path)
    assert env is not None
    assert env[runner.LATENCY_RECORD_VAR] == str(tmp_path / "cjk-latency-gate.json")


def test_isolated_runs_use_this_interpreter(runner: ModuleType) -> None:
    assert runner.isolated_command("x")[:3] == [sys.executable, "-m", "pytest"]
    assert runner.rest_command()[:3] == [sys.executable, "-m", "pytest"]


@pytest.mark.parametrize("text", ["0/3", "4/3", "1/0", "a/b", "2"])
def test_a_bad_shard_is_refused(runner: ModuleType, text: str) -> None:
    with pytest.raises(SystemExit):
        runner.main(["--shard", text])


def test_an_unknown_scope_is_refused(runner: ModuleType) -> None:
    with pytest.raises(SystemExit):
        runner.main(["--scope", "everything"])


# --- run-pytest.py: the shard plan --------------------------------------------


def test_the_plan_covers_every_file_once_and_balances_by_duration(runner: ModuleType) -> None:
    nodes = [f"tests/test_{index:02d}.py::test_x" for index in range(20)]
    seconds = {f"tests/test_{index:02d}.py": float(index + 1) for index in range(20)}
    plan = runner.plan_shards(nodes, 4, "pr", seconds, {})
    flat = [path for group in plan for path in group]
    assert sorted(flat) == sorted(seconds) and len(flat) == len(set(flat))
    loads = [sum(seconds[path] for path in group) for group in plan]
    assert max(loads) - min(loads) <= max(seconds.values())
    assert plan == runner.plan_shards(list(reversed(nodes)), 4, "pr", seconds, {})


def test_shard_one_carries_the_isolated_nodes_time(runner: ModuleType) -> None:
    nodes = _all_nodes(runner)
    record = runner.RECORD_ONLY_NODES[0]
    plan_pr = runner.plan_shards(nodes, 2, "pr", {}, {record: 10_000.0})
    plan_full = runner.plan_shards(nodes, 2, "full", {}, {record: 10_000.0})
    assert plan_pr[0] and plan_pr[1]
    assert plan_full[0] == []  # the 10k measurement alone outweighs every file


def test_an_unknown_file_weighs_its_test_count(runner: ModuleType) -> None:
    nodes = [*(f"tests/test_new.py::test_{index}" for index in range(8)), "tests/test_old.py::t"]
    plan = runner.plan_shards(nodes, 2, "pr", {"tests/test_old.py": 1.0}, {})
    assert plan == [["tests/test_new.py"], ["tests/test_old.py"]]


def test_the_seeded_durations_name_existing_test_files(runner: ModuleType) -> None:
    files, nodes = runner.load_durations(DURATIONS)
    assert files and all((ROOT / path).is_file() for path in files)
    assert set(nodes) <= {*runner.TIMING_NODES, *runner.RECORD_ONLY_NODES}


# --- run-pytest.py: main --------------------------------------------------------


def test_pr_scope_never_runs_the_record_only_node(
    runner: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _fake(runner, monkeypatch)
    reports, records = tmp_path / "report", tmp_path / "records"
    argv = ["--scope", "pr", "--record-dir", str(records), "--report-dir", str(reports)]
    assert runner.main(argv) == 0
    assert fake.isolated() == list(runner.TIMING_NODES)
    assert len(fake.rest()) == 1
    rest_env = next(env for command, env in fake.calls if _is_rest(command))
    assert rest_env is not None
    assert rest_env[runner.LATENCY_RECORD_VAR] == str(reports / "cjk-latency-gate.json")
    assert not records.exists()
    manifest = _manifest(reports, 1)
    assert manifest["left_out_by_scope"] == list(runner.RECORD_ONLY_NODES)
    assert manifest["reported_rest_tests"] == manifest["expected_rest_tests"] == len(PLAIN_NODES)


@pytest.mark.parametrize("argv", [["--scope", "full"], []], ids=["explicit", "default"])
def test_full_scope_runs_the_record_only_node_alone_with_its_record_path(
    runner: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str]
) -> None:
    records = tmp_path / "records"
    fake = _fake(runner, monkeypatch)
    assert runner.main([*argv, "--record-dir", str(records), "--report-dir", str(tmp_path)]) == 0
    assert fake.isolated() == [*runner.TIMING_NODES, *runner.RECORD_ONLY_NODES]
    for command, env in fake.calls:
        if _is_rest(command):
            # The 4k latency gate runs here; its records go where CI always uploads.
            assert env is not None
            assert env[runner.LATENCY_RECORD_VAR] == str(tmp_path / "cjk-latency-gate.json")
        elif runner.RECORD_ONLY_NODES[0] not in command:
            assert env is None
        else:
            assert env is not None
            assert env[runner.LATENCY_RECORD_VAR] == str(records / "cjk-latency-gate.json")
    assert records.is_dir()
    assert _manifest(tmp_path, 1)["left_out_by_scope"] == []


def test_only_shard_one_runs_the_isolated_nodes(
    runner: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _fake(runner, monkeypatch)
    assert runner.main(["--scope", "full", "--shard", "2/2", "--report-dir", str(tmp_path)]) == 0
    assert fake.isolated() == []
    assert _manifest(tmp_path, 2)["isolated_nodes"] == []


def test_a_failing_record_only_node_fails_the_gate(
    runner: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _fake(runner, monkeypatch, fail_on=runner.RECORD_ONLY_NODES[0])
    assert runner.main(["--scope", "full", "--report-dir", str(tmp_path)]) == 1
    assert len(fake.rest()) == 1  # the rest still ran


def test_a_shard_that_reports_fewer_tests_than_collected_fails(
    runner: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake(runner, monkeypatch, short=1)
    assert runner.main(["--scope", "pr", "--report-dir", str(tmp_path)]) == 1
    manifest = _manifest(tmp_path, 1)
    assert manifest["reported_rest_tests"] == manifest["expected_rest_tests"] - 1
    assert 3 in manifest["exit_codes"]


def _run_shards(
    runner: ModuleType, monkeypatch: pytest.MonkeyPatch, reports: Path, shards: int
) -> Path:
    c1 = tuple(
        f"tests/test_fleet_vault_sync_{part}.py::test_case[{i}]"
        for part, count in (("evidence", 147), ("script", 79))
        for i in range(count)
    )
    monkeypatch.setattr(sys.modules[__name__], "PLAIN_NODES", PLAIN_NODES + c1)
    _fake(runner, monkeypatch)
    for shard in range(1, shards + 1):
        report = reports / f"pytest-report-{shard}"
        argv = ["--scope", "pr", "--shard", f"{shard}/{shards}", "--report-dir", str(report)]
        assert runner.main(argv) == 0
    return reports


def test_the_shards_together_run_the_whole_suite_once(
    runner: ModuleType, checker: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reports = _run_shards(runner, monkeypatch, tmp_path, 3)
    manifests = checker.load_manifests(reports)
    assert checker.manifest_problems(manifests, 3) == []
    files = [path for manifest in manifests for path in manifest["files"]]
    assert sorted(files) == sorted({runner.node_file(node) for node in _all_nodes(runner)})


# --- check-shards.py ------------------------------------------------------------


def _rewrite(path: Path, **changes: Any) -> None:
    data = json.loads(path.read_text())
    data.update(changes)
    path.write_text(json.dumps(data))


def test_checks_passes_a_complete_run(
    runner: ModuleType,
    checker: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reports = _run_shards(runner, monkeypatch, tmp_path, 2)
    monkeypatch.setenv("NEEDS_JSON", json.dumps(SUCCESS))
    assert checker.main(["--shards", "2", "--reports", str(reports)]) == 0
    assert "2 of 2 shard reports" in capsys.readouterr().out


@pytest.mark.parametrize("fault", ["skipped", "failure", "error", "missing", "duplicate", "other"])
def test_checks_requires_every_c1_case_to_pass(
    runner: ModuleType,
    checker: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fault: str,
) -> None:
    reports = _run_shards(runner, monkeypatch, tmp_path, 2)
    monkeypatch.setenv("NEEDS_JSON", json.dumps(SUCCESS))
    target = "tests/test_alpha.py" if fault == "other" else "tests/test_fleet_vault_sync_script.py"
    for path in reports.rglob("junit-rest.xml"):
        xml = ET.parse(path)
        suite = xml.getroot()[0]
        cases = suite.findall(f"testcase[@file='{target}']")
        if not cases:
            continue
        if fault == "missing":
            cases[0].set("file", "tests/test_other.py")  # overall count still matches
        elif fault == "duplicate":
            cases[0].set("name", cases[1].attrib["name"])
        else:
            tag = "skipped" if fault == "other" else fault
            ET.SubElement(cases[0], tag)
            suite.set({"failure": "failures", "error": "errors"}.get(tag, tag), "1")
        xml.write(path)
        break
    else:
        pytest.fail(f"missing fixture for {target}")
    expected = 0 if fault == "other" else 1
    assert checker.main(["--shards", "2", "--reports", str(reports)]) == expected
    assert checker.main(["--c1-only", "--reports", str(reports)]) == expected


@pytest.mark.parametrize("job", REQUIRED_JOBS)
@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped"])
def test_checks_fails_when_a_needed_job_did_not_succeed(
    runner: ModuleType,
    checker: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    job: str,
    result: str,
) -> None:
    reports = _run_shards(runner, monkeypatch, tmp_path, 2)
    needs = json.loads(json.dumps(SUCCESS))
    needs[job]["result"] = result
    monkeypatch.setenv("NEEDS_JSON", json.dumps(needs))
    assert checker.main(["--shards", "2", "--reports", str(reports)]) == 1


def test_checks_fails_without_job_results_or_reports(
    checker: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert checker.job_problems({}) == ["no job results to check"]
    monkeypatch.setenv("NEEDS_JSON", json.dumps(SUCCESS))
    assert checker.main(["--shards", "2", "--reports", str(tmp_path / "missing")]) == 1


def test_checks_fails_on_a_missing_shard(
    runner: ModuleType, checker: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reports = _run_shards(runner, monkeypatch, tmp_path, 2)
    (reports / "pytest-report-2" / "shard-2.json").unlink()
    problems = checker.manifest_problems(checker.load_manifests(reports), 2)
    assert any("expected manifests of shards 1..2" in problem for problem in problems)
    assert any("files, the collection has" in problem for problem in problems)


def test_checks_fails_when_shards_saw_different_collections(
    runner: ModuleType, checker: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reports = _run_shards(runner, monkeypatch, tmp_path, 2)
    _rewrite(reports / "pytest-report-2" / "shard-2.json", collection_sha256="0" * 64)
    problems = checker.manifest_problems(checker.load_manifests(reports), 2)
    assert any("disagree on collection_sha256" in problem for problem in problems)


def test_checks_fails_when_a_file_ran_twice_or_a_count_is_short(
    runner: ModuleType, checker: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reports = _run_shards(runner, monkeypatch, tmp_path, 2)
    first = _manifest(reports / "pytest-report-1", 1)
    second = reports / "pytest-report-2" / "shard-2.json"
    data = json.loads(second.read_text())
    _rewrite(
        second,
        files=[*data["files"], first["files"][0]],
        reported_rest_tests=data["expected_rest_tests"] - 1,
    )
    problems = checker.manifest_problems(checker.load_manifests(reports), 2)
    assert any("ran in shards 1 and 2" in problem for problem in problems)
    assert any("shard 2 reported" in problem for problem in problems)


def test_checks_sums_the_junit_reports(checker: ModuleType, tmp_path: Path) -> None:
    _write_junit(tmp_path / "a" / "junit-rest.xml", 10, failures=1, skipped=2)
    _write_junit(tmp_path / "b" / "junit-isolated-01.xml", 1)
    assert checker.junit_totals(tmp_path) == {
        "tests": 11,
        "failures": 1,
        "errors": 0,
        "skipped": 2,
    }


# --- update-test-durations.py ---------------------------------------------------


def test_durations_sum_files_and_keep_isolated_nodes_apart(
    runner: ModuleType, tmp_path: Path
) -> None:
    updater = _load("update-test-durations")
    record = runner.RECORD_ONLY_NODES[0]
    record_file, record_name = record.split("::")
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite")
    for file, name, seconds in [
        ("tests/test_ci_pytest_scope.py", "test_a", "1.5"),
        ("tests/test_ci_pytest_scope.py", "test_b", "2.0"),
        (record_file, record_name, "900.0"),
        (record_file, "test_other", "3.0"),
    ]:
        ET.SubElement(suite, "testcase", file=file, name=name, time=seconds)
    report = tmp_path / "junit.xml"
    ET.ElementTree(root).write(report)
    data = updater.durations([report], (*runner.TIMING_NODES, *runner.RECORD_ONLY_NODES))
    assert data["files"] == {"tests/test_ci_pytest_scope.py": 3.5, record_file: 3.0}
    assert data["nodes"] == {record: 900.0}


def test_durations_read_xunit2_classnames() -> None:
    updater = _load("update-test-durations")
    case = ET.Element("testcase", classname="tests.test_ci_pytest_scope.TestX", name="t")
    assert updater.testcase_file(case) == "tests/test_ci_pytest_scope.py"
    assert updater.testcase_file(ET.Element("testcase", classname="tests.nowhere")) is None


# --- ci.yml ----------------------------------------------------------------------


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


def test_the_shard_matrix_matches_the_shard_count() -> None:
    workflow = _workflow()
    shards = int(workflow["env"]["PYTEST_SHARDS"])
    pytest_job = workflow["jobs"]["pytest"]
    assert pytest_job["strategy"]["matrix"]["shard"] == list(range(1, shards + 1))
    assert pytest_job["strategy"]["fail-fast"] is False


def test_scope_is_full_for_nightly_manual_and_tag_runs_and_pr_otherwise() -> None:
    job = _workflow()["jobs"]["pytest"]
    scope = job["env"]["PYTEST_SCOPE"]
    for event in ("github.event_name == 'schedule'", "github.event_name == 'workflow_dispatch'"):
        assert event in scope
    assert "startsWith(github.ref, 'refs/tags/')" in scope
    assert scope.replace(" ", "").endswith("&&'full'||'pr'}}")
    pytest_lines = [line for line in _run_lines(job) if "run-pytest.py" in line]
    assert pytest_lines == [
        'python .github/scripts/run-pytest.py --scope "$PYTEST_SCOPE" '
        '--shard "${{ matrix.shard }}/$PYTEST_SHARDS" '
        "--durations-file .github/test-durations.json "
        '--report-dir "$RUNNER_TEMP/pytest-report" '
        '--record-dir "$RUNNER_TEMP/latency-records"'
    ]


def test_nightly_coverage_is_record_only_and_not_part_of_checks() -> None:
    workflow = _workflow()
    coverage = workflow["jobs"]["coverage"]
    summary = workflow["jobs"]["coverage-summary"]
    assert coverage["if"].replace(" ", "") == "${{github.event_name=='schedule'}}"
    assert coverage["continue-on-error"] is True
    assert summary["continue-on-error"] is True
    assert summary["needs"] == "coverage"
    assert not {"coverage", "coverage-summary"} & set(workflow["jobs"]["checks"]["needs"])
    shards = int(workflow["env"]["PYTEST_SHARDS"])
    assert coverage["strategy"]["matrix"]["shard"] == list(range(1, shards + 1))
    addopts = coverage["env"]["PYTEST_ADDOPTS"]
    assert "--cov=src/memfw" in addopts
    assert "--cov-append" in addopts
    assert "--fail-under" not in addopts
    lines = "\n".join(_run_lines(coverage))
    assert 'run-pytest.py --scope full --shard "${{ matrix.shard }}/$PYTEST_SHARDS"' in lines
    assert "--fail-under" not in lines
    summary_lines = "\n".join(_run_lines(summary))
    assert "coverage combine" in summary_lines
    assert "--fail-under" not in summary_lines


def test_every_shard_uploads_its_report_and_shard_one_the_latency_record() -> None:
    steps = _workflow()["jobs"]["pytest"]["steps"]
    uploads = {
        step["with"]["name"]: step
        for step in steps
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    }
    report = uploads["pytest-report-${{ matrix.shard }}"]
    assert "always()" in report["if"]
    assert report["with"]["path"] == "${{ runner.temp }}/pytest-report/"
    record = uploads["latency-records"]
    assert "always()" in record["if"] and "env.PYTEST_SCOPE == 'full'" in record["if"]
    assert "matrix.shard == 1" in record["if"]


def test_checks_always_runs_after_all_required_jobs() -> None:
    checks = _workflow()["jobs"]["checks"]
    assert checks["needs"] == REQUIRED_JOBS
    assert checks["if"].replace(" ", "") == "${{always()}}"
    run = [step for step in checks["steps"] if "run" in step]
    assert run[-1]["run"].startswith("python3 .github/scripts/check-shards.py")
    assert run[-1]["env"]["NEEDS_JSON"] == "${{ toJSON(needs) }}"
    download = next(
        step for step in checks["steps"] if "download-artifact" in str(step.get("uses", ""))
    )
    assert download["with"]["pattern"] == "pytest-report-*"


def test_standalone_wheels_checks_manifests_and_builds_every_workspace_member() -> None:
    job = _workflow()["jobs"]["standalone-wheels"]
    runs = [
        step["run"]
        for step in job["steps"]
        if "run" in step and "if" not in step and not step.get("continue-on-error")
    ]
    assert (
        'python3 scripts/memfw-spec-trace --check-manifest --out "$RUNNER_TEMP/spec-trace.json"'
        in runs
    )
    workspace = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["uv"]["workspace"]
    for member in workspace["members"]:
        project = tomllib.loads((ROOT / member / "pyproject.toml").read_text())["project"]
        assert f'uv build --wheel --package {project["name"]} -o "$RUNNER_TEMP/dist"' in runs


def test_lint_runs_ruff_and_mypy_and_the_shards_do_not() -> None:
    jobs = _workflow()["jobs"]
    lint_lines = _run_lines(jobs["lint"])
    assert any(line.startswith("ruff check") for line in lint_lines)
    assert "mypy src" in lint_lines
    assert not any(line.startswith(LINT_PREFIXES) for line in _run_lines(jobs["pytest"]))
    # The same installs as the shards, so mypy sees the same packages.
    installs = [line for line in _run_lines(jobs["pytest"]) if line.startswith("pip install")]
    assert [line for line in lint_lines if line.startswith("pip install")] == installs


def test_a_refresh_keeps_the_numbers_of_untimed_isolated_nodes(
    runner: ModuleType, tmp_path: Path
) -> None:
    updater = _load("update-test-durations")
    record = runner.RECORD_ONLY_NODES[0]
    timing = runner.TIMING_NODES[0]
    output = tmp_path / "durations.json"
    output.write_text(
        json.dumps({"files": {"gone.py": 9.0}, "nodes": {record: 900.0, timing: 9.0}})
    )
    timing_file, timing_name = timing.split("::")
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite")
    ET.SubElement(suite, "testcase", file="tests/test_ci_pytest_scope.py", name="t", time="1.0")
    ET.SubElement(suite, "testcase", file=timing_file, name=timing_name, time="2.0")
    report = tmp_path / "junit.xml"
    ET.ElementTree(root).write(report)
    assert updater.main([str(report), "-o", str(output)]) == 0
    data = json.loads(output.read_text())
    assert data["files"] == {"tests/test_ci_pytest_scope.py": 1.0}  # gone.py is dropped
    assert data["nodes"] == {record: 900.0, timing: 2.0}
