"""Black-box acceptance tests for `--junit` and `--check-manifest` in `memfw-spec-trace`.

Covers:
- Requirement: Optional test results (`Scenario: outcome attached`)
- Requirement: Manifest check (`Scenario: modified test detected`,
  `Scenario: unlisted test detected`)
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from _helpers import (
    clean_env,
    collect_strings,
    find_manifest_section,
    find_scenario_record,
    parse_json_stdout,
    run_trace,
    write_manifest,
    write_text,
)

ALL_OUTCOMES: tuple[str, ...] = (
    "passed",
    "failed",
    "skipped",
    "xfailed",
    "xpassed",
    "missing",
)


def _matches_filename(value: Any, filename: str) -> bool:
    return isinstance(value, str) and (value == filename or value.endswith(f"/{filename}"))


def _has_test_outcome(
    obj: Any,
    *,
    rel_file: str,
    func_name: str,
    expected_outcome: str,
) -> bool:
    """Return True iff `obj` links `rel_file` & `func_name` to `expected_outcome`."""
    if isinstance(obj, dict):
        scalar_vals = [v for v in obj.values() if isinstance(v, str)]
        has_file = any(v == rel_file or rel_file in v for v in scalar_vals)
        has_func = any(v == func_name or f"::{func_name}" in v for v in scalar_vals)
        if has_file and has_func and expected_outcome in scalar_vals:
            return True
        for k, v in obj.items():
            if isinstance(k, str) and rel_file in k and func_name in k:
                if v == expected_outcome:
                    return True
                if isinstance(v, dict):
                    nested_scalars = [sv for sv in v.values() if isinstance(sv, str)]
                    if expected_outcome in nested_scalars:
                        return True
        return any(
            _has_test_outcome(
                v,
                rel_file=rel_file,
                func_name=func_name,
                expected_outcome=expected_outcome,
            )
            for v in obj.values()
        )
    if isinstance(obj, list):
        return any(
            _has_test_outcome(
                item,
                rel_file=rel_file,
                func_name=func_name,
                expected_outcome=expected_outcome,
            )
            for item in obj
        )
    return False


def _has_status_for_file(obj: Any, *, filename: str, statuses: Sequence[str]) -> bool:
    """Return True iff `obj` associates `filename` with any status in `statuses`."""
    wanted = {s.lower() for s in statuses}
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k.lower() in wanted:
                if any(_matches_filename(s, filename) for s in collect_strings(v)):
                    return True
            if _matches_filename(k, filename):
                val_strs = {s.lower() for s in collect_strings(v)}
                if val_strs & wanted:
                    return True
        scalar_vals = [v for v in obj.values() if isinstance(v, str)]
        if any(_matches_filename(v, filename) for v in scalar_vals) and any(
            v.lower() in wanted for v in scalar_vals
        ):
            return True
        return any(
            _has_status_for_file(v, filename=filename, statuses=statuses)
            for v in obj.values()
        )
    if isinstance(obj, list):
        return any(_has_status_for_file(item, filename=filename, statuses=statuses) for item in obj)
    if isinstance(obj, str):
        lower = obj.lower()
        return filename in obj and any(s in lower for s in wanted)
    return False


def _setup_minimal_suite(
    repo: Path,
    *,
    suite_name: str = "suite_a",
    extra_files: dict[str, str] | None = None,
) -> Path:
    write_text(
        repo / "openspec" / "specs" / "demo" / "spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Basic rule\n"
            "The system SHALL behave predictably.\n\n"
            "#### Scenario: nominal path\n"
            "- **WHEN** invoked normally\n"
            "- **THEN** it succeeds\n"
        ),
    )
    suite_dir = repo / "tests" / "acceptance" / suite_name
    write_text(
        suite_dir / "test_one.py",
        (
            "def test_one():\n"
            '    """\n'
            "    Requirement: Basic rule\n"
            "    Scenario: nominal path\n"
            '    """\n'
            "    assert True\n"
        ),
    )
    for rel, content in (extra_files or {}).items():
        write_text(suite_dir / rel, content)
    return suite_dir


def test_outcome_attached(tmp_path: Path) -> None:
    """
    Requirement: Optional test results
    Scenario: outcome attached
    """
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    home.mkdir()

    write_text(
        repo / "openspec" / "specs" / "demo" / "spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Widget behavior\n"
            "Widgets SHALL handle actions.\n\n"
            "#### Scenario: primary action\n"
            "- **WHEN** triggered\n"
            "- **THEN** it responds\n"
        ),
    )
    rel_test = "tests/acceptance/demo/test_demo.py"
    write_text(
        repo / rel_test,
        (
            "def test_one():\n"
            '    """\n'
            "    Requirement: Widget behavior\n"
            "    Scenario: primary action\n"
            '    """\n'
            "    assert False\n"
        ),
    )

    junit_xml = write_text(
        tmp_path / "junit.xml",
        (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<testsuites name="pytest tests">\n'
            '  <testsuite name="pytest" tests="1" failures="1" errors="0" skipped="0">\n'
            '    <testcase classname="tests.acceptance.demo.test_demo"'
            ' name="test_one" time="0.001">\n'
            '      <failure message="assertion error">assert False</failure>\n'
            "    </testcase>\n"
            "  </testsuite>\n"
            "</testsuites>\n"
        ),
    )

    proc = run_trace(
        ["--root", str(repo), "--junit", str(junit_xml)],
        cwd=tmp_path,
        home=home,
    )
    assert proc.returncode == 0, f"expected rc=0, got {proc.returncode}; stderr={proc.stderr!r}"
    data = parse_json_stdout(proc)

    record = find_scenario_record(data, "demo/Widget behavior/primary action")
    assert _has_test_outcome(
        record,
        rel_file=rel_test,
        func_name="test_one",
        expected_outcome="failed",
    ), f"expected test_one with outcome 'failed' in scenario record, got: {record!r}"
    for other in ("passed", "skipped", "xfailed", "xpassed", "missing"):
        assert not _has_test_outcome(
            record,
            rel_file=rel_test,
            func_name="test_one",
            expected_outcome=other,
        ), f"unexpected outcome {other!r} attached to test_one in record: {record!r}"


@pytest.fixture(scope="module")
def _six_outcome_repo(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, Path, Path]:
    """Build a synthetic repo + real pytest JUnit XML covering all 6 outcomes."""
    base = tmp_path_factory.mktemp("junit_six").resolve()
    repo = base / "repo"
    home = base / "home"
    home.mkdir()

    write_text(
        repo / "openspec" / "specs" / "alpha" / "spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Result reporting\n"
            "Each scenario SHALL reflect its test outcome.\n\n"
            "#### Scenario: case one\n"
            "- **WHEN** case one runs\n"
            "- **THEN** result is recorded\n\n"
            "#### Scenario: case two\n"
            "- **WHEN** case two runs\n"
            "- **THEN** result is recorded\n\n"
            "#### Scenario: case three\n"
            "- **WHEN** case three runs\n"
            "- **THEN** result is recorded\n\n"
            "#### Scenario: case four\n"
            "- **WHEN** case four runs\n"
            "- **THEN** result is recorded\n\n"
            "#### Scenario: case five\n"
            "- **WHEN** case five runs\n"
            "- **THEN** result is recorded\n\n"
            "#### Scenario: case six\n"
            "- **WHEN** case six is absent from the JUnit run\n"
            "- **THEN** result is recorded\n"
        ),
    )

    rel_test = "tests/acceptance/alpha/test_cases.py"
    write_text(
        repo / rel_test,
        (
            "import pytest\n\n"
            "def test_case_one():\n"
            '    """\n'
            "    Requirement: Result reporting\n"
            "    Scenario: case one\n"
            '    """\n'
            "    assert True\n\n"
            "def test_case_two():\n"
            '    """\n'
            "    Requirement: Result reporting\n"
            "    Scenario: case two\n"
            '    """\n'
            "    assert False\n\n"
            '@pytest.mark.skip(reason="synthetic skip")\n'
            "def test_case_three():\n"
            '    """\n'
            "    Requirement: Result reporting\n"
            "    Scenario: case three\n"
            '    """\n'
            "    pass\n\n"
            '@pytest.mark.xfail(reason="synthetic xfail")\n'
            "def test_case_four():\n"
            '    """\n'
            "    Requirement: Result reporting\n"
            "    Scenario: case four\n"
            '    """\n'
            "    assert False\n\n"
            '@pytest.mark.xfail(reason="synthetic xpass", strict=True)\n'
            "def test_case_five():\n"
            '    """\n'
            "    Requirement: Result reporting\n"
            "    Scenario: case five\n"
            '    """\n'
            "    assert True\n\n"
            "def test_case_six():\n"
            '    """\n'
            "    Requirement: Result reporting\n"
            "    Scenario: case six\n"
            '    """\n'
            "    assert True\n"
        ),
    )

    pytest_ini = write_text(base / "pytest.ini", "[pytest]\n")
    junit_xml = base / "junit_all_six.xml"
    gen_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(pytest_ini),
            f"--rootdir={repo}",
            "-p",
            "no:cacheprovider",
            f"--junitxml={junit_xml}",
            "-k",
            "not test_case_six",
            rel_test,
        ],
        cwd=str(repo),
        env=clean_env(home),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert junit_xml.is_file(), (
        f"failed to generate synthetic JUnit XML (rc={gen_proc.returncode}): "
        f"stdout={gen_proc.stdout!r}\nstderr={gen_proc.stderr!r}"
    )
    xml_text = junit_xml.read_text(encoding="utf-8")
    assert "test_case_one" in xml_text and "test_case_six" not in xml_text, (
        f"unexpected synthetic JUnit XML content:\n{xml_text}"
    )
    return base, repo, home, junit_xml


@pytest.mark.parametrize(
    "scenario_id,func_name,outcome",
    [
        pytest.param("alpha/Result reporting/case one", "test_case_one", "passed", id="passed"),
        pytest.param("alpha/Result reporting/case two", "test_case_two", "failed", id="failed"),
        pytest.param(
            "alpha/Result reporting/case three",
            "test_case_three",
            "skipped",
            id="skipped",
        ),
        pytest.param("alpha/Result reporting/case four", "test_case_four", "xfailed", id="xfailed"),
        pytest.param(
            "alpha/Result reporting/case five",
            "test_case_five",
            "xpassed",
            id="xpassed",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason=(
                    "spec-trace-outcome attached: pytest --junitxml emits strict XPASS as "
                    '<failure message="[XPASS(strict)] ...">, but 18424fbe classifies it as '
                    "'failed' instead of 'xpassed'"
                ),
            ),
        ),
        pytest.param("alpha/Result reporting/case six", "test_case_six", "missing", id="missing"),
    ],
)
def test_outcome_attached_per_status(
    _six_outcome_repo: tuple[Path, Path, Path, Path],
    scenario_id: str,
    func_name: str,
    outcome: str,
) -> None:
    """
    Requirement: Optional test results
    Scenario: outcome attached
    """
    base, repo, home, junit_xml = _six_outcome_repo
    rel_test = "tests/acceptance/alpha/test_cases.py"

    proc = run_trace(
        ["--root", str(repo), "--junit", str(junit_xml)],
        cwd=base,
        home=home,
    )
    assert proc.returncode == 0, f"expected rc=0, got {proc.returncode}; stderr={proc.stderr!r}"
    data = parse_json_stdout(proc)

    record = find_scenario_record(data, scenario_id)
    assert _has_test_outcome(
        record,
        rel_file=rel_test,
        func_name=func_name,
        expected_outcome=outcome,
    ), f"scenario {scenario_id!r}: expected {func_name} -> {outcome!r}, got record={record!r}"
    for other in ALL_OUTCOMES:
        if other == outcome:
            continue
        assert not _has_test_outcome(
            record,
            rel_file=rel_test,
            func_name=func_name,
            expected_outcome=other,
        ), (
            f"scenario {scenario_id!r}: unexpected outcome {other!r} "
            f"for {func_name} in {record!r}"
        )


def test_modified_test_detected(tmp_path: Path) -> None:
    """
    Requirement: Manifest check
    Scenario: modified test detected
    """
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    home.mkdir()

    suite_dir = _setup_minimal_suite(
        repo,
        extra_files={"test_two.py": "def test_two():\n    assert True\n"},
    )
    write_manifest(suite_dir, ["test_one.py", "test_two.py"])

    # Modify a listed file after recording its manifest hash.
    write_text(
        suite_dir / "test_one.py",
        (
            "def test_one():\n"
            '    """\n'
            "    Requirement: Basic rule\n"
            "    Scenario: nominal path\n"
            '    """\n'
            "    assert 1 + 1 == 2\n"
        ),
    )

    proc = run_trace(["--root", str(repo), "--check-manifest"], cwd=tmp_path, home=home)
    assert proc.returncode == 1, (
        f"expected rc=1 on modified test file, got {proc.returncode}; "
        f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
    )
    data = parse_json_stdout(proc)
    manifest = find_manifest_section(data)
    assert _has_status_for_file(manifest, filename="test_one.py", statuses=("modified",)), (
        f"expected test_one.py reported as 'modified' in manifest output: {manifest!r}"
    )
    assert not _has_status_for_file(
        manifest, filename="test_two.py", statuses=("modified", "unlisted", "missing")
    ), f"unchanged test_two.py should not be flagged in manifest output: {manifest!r}"


def test_unlisted_test_detected(tmp_path: Path) -> None:
    """
    Requirement: Manifest check
    Scenario: unlisted test detected
    """
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    home.mkdir()

    suite_dir = _setup_minimal_suite(repo)
    write_manifest(suite_dir, ["test_one.py"])
    write_text(suite_dir / "test_extra.py", "def test_extra():\n    assert True\n")

    proc = run_trace(["--root", str(repo), "--check-manifest"], cwd=tmp_path, home=home)
    assert proc.returncode == 1, (
        f"expected rc=1 on unlisted test file, got {proc.returncode}; "
        f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
    )
    data = parse_json_stdout(proc)
    manifest = find_manifest_section(data)
    assert _has_status_for_file(manifest, filename="test_extra.py", statuses=("unlisted",)), (
        f"expected test_extra.py reported as 'unlisted' in manifest output: {manifest!r}"
    )
    assert not _has_status_for_file(
        manifest, filename="test_one.py", statuses=("modified", "unlisted", "missing")
    ), f"listed test_one.py should not be flagged in manifest output: {manifest!r}"


def test_unlisted_conftest_detected(tmp_path: Path) -> None:
    """
    Requirement: Manifest check
    Scenario: unlisted test detected
    """
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    home.mkdir()

    suite_dir = _setup_minimal_suite(repo)
    write_manifest(suite_dir, ["test_one.py"])
    write_text(suite_dir / "conftest.py", "# synthetic fixture hook\n")

    proc = run_trace(["--root", str(repo), "--check-manifest"], cwd=tmp_path, home=home)
    assert proc.returncode == 1, (
        f"expected rc=1 on unlisted conftest.py, got {proc.returncode}; "
        f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
    )
    data = parse_json_stdout(proc)
    manifest = find_manifest_section(data)
    assert _has_status_for_file(manifest, filename="conftest.py", statuses=("unlisted",)), (
        f"expected conftest.py reported as 'unlisted' in manifest output: {manifest!r}"
    )


def test_manifest_missing_listed_file_fails(tmp_path: Path) -> None:
    """
    Requirement: Manifest check
    Scenario: modified test detected
    """
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    home.mkdir()

    suite_dir = _setup_minimal_suite(
        repo,
        extra_files={"test_gone.py": "def test_gone():\n    assert True\n"},
    )
    write_manifest(suite_dir, ["test_one.py", "test_gone.py"])
    (suite_dir / "test_gone.py").unlink()

    proc = run_trace(["--root", str(repo), "--check-manifest"], cwd=tmp_path, home=home)
    assert proc.returncode == 1, (
        f"expected rc=1 when a listed file is deleted, got {proc.returncode}; "
        f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
    )
    data = parse_json_stdout(proc)
    manifest = find_manifest_section(data)
    assert _has_status_for_file(
        manifest,
        filename="test_gone.py",
        statuses=("missing", "deleted", "not_found", "not found", "absent", "modified"),
    ), f"expected deleted test_gone.py reported in manifest output: {manifest!r}"


def test_manifest_empty_file_detects_unlisted(tmp_path: Path) -> None:
    """
    Requirement: Manifest check
    Scenario: unlisted test detected
    """
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    home.mkdir()

    suite_dir = _setup_minimal_suite(repo)
    write_text(suite_dir / "MANIFEST.sha256", "")

    proc = run_trace(["--root", str(repo), "--check-manifest"], cwd=tmp_path, home=home)
    assert proc.returncode == 1, (
        f"expected rc=1 for empty MANIFEST.sha256 with test_one.py, got {proc.returncode}; "
        f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
    )
    data = parse_json_stdout(proc)
    manifest = find_manifest_section(data)
    assert _has_status_for_file(manifest, filename="test_one.py", statuses=("unlisted",)), (
        f"expected test_one.py reported as 'unlisted' for empty manifest: {manifest!r}"
    )


def test_manifest_clean_passes(tmp_path: Path) -> None:
    """
    Requirement: Manifest check
    Scenario: modified test detected
    """
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    home.mkdir()

    suite_dir = _setup_minimal_suite(
        repo,
        extra_files={"conftest.py": "# clean suite fixture\n"},
    )
    write_manifest(suite_dir, ["conftest.py", "test_one.py"])

    proc = run_trace(["--root", str(repo), "--check-manifest"], cwd=tmp_path, home=home)
    assert proc.returncode == 0, (
        f"expected rc=0 for clean manifest, got {proc.returncode}; "
        f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
    )
    data = parse_json_stdout(proc)
    manifest = find_manifest_section(data)
    for fname in ("test_one.py", "conftest.py"):
        assert not _has_status_for_file(
            manifest,
            filename=fname,
            statuses=("modified", "unlisted", "missing", "deleted"),
        ), f"clean manifest should not report issues for {fname!r}: {manifest!r}"
