"""Black-box acceptance tests for `memfw-spec-trace` Requirement 2.

Covers `Requirement: Link acceptance tests to scenarios` from
`openspec/changes/add-spec-trace/specs/spec-trace/spec.md`.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from _helpers import (
    assert_no_absolute_paths,
    entry_strings,
    extract_id_set,
    find_scenario_record,
    has_entry_with_all,
    iter_scenario_records,
    parse_json_stdout,
    run_trace,
    write_text,
)


def _init_paths(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    return repo, home


def _assert_covered_by(
    data: dict[str, Any],
    scenario_id: str,
    rel_file: str,
    func_name: str,
) -> None:
    """Assert `scenario_id` is reported as covered by `(rel_file, func_name)`."""
    rec = find_scenario_record(data, scenario_id)
    strs = entry_strings(rec)
    assert any(rel_file in s for s in strs), (
        f"expected test file {rel_file!r} in scenario record for {scenario_id!r}, got: {rec!r}"
    )
    assert any(func_name in s for s in strs), (
        f"expected test function {func_name!r} in scenario record for {scenario_id!r}, got: {rec!r}"
    )
    if isinstance(rec, dict) and "covered" in rec:
        assert rec["covered"] is True, (
            f"scenario {scenario_id!r} marked covered=False: {rec!r}"
        )
    if "uncovered" in data:
        assert scenario_id not in extract_id_set(data["uncovered"]), (
            f"covered scenario {scenario_id!r} also listed under uncovered: "
            f"{data['uncovered']!r}"
        )


def _assert_uncovered(
    data: dict[str, Any],
    scenario_id: str,
    *,
    forbidden_tokens: Sequence[str] = (),
) -> None:
    """Assert `scenario_id` is listed under `uncovered` and not marked covered."""
    assert "uncovered" in data, f"'uncovered' key missing from report: {sorted(data.keys())}"
    assert scenario_id in extract_id_set(data["uncovered"]), (
        f"expected {scenario_id!r} in uncovered, got: {data['uncovered']!r}"
    )
    for sid, rec in iter_scenario_records(data):
        if sid != scenario_id:
            continue
        if isinstance(rec, dict) and "covered" in rec:
            assert rec["covered"] is False, (
                f"uncovered scenario {scenario_id!r} unexpectedly marked covered=True: {rec!r}"
            )
        if isinstance(rec, dict):
            for list_key in ("tests", "covered_by", "links"):
                if list_key in rec and isinstance(rec[list_key], list):
                    assert rec[list_key] == [], (
                        f"uncovered scenario {scenario_id!r} has non-empty {list_key}: {rec!r}"
                    )
        strs = entry_strings(rec)
        for token in forbidden_tokens:
            assert not any(token in s for s in strs), (
                f"uncovered scenario {scenario_id!r} unexpectedly references "
                f"{token!r}: {rec!r}"
            )


def _assert_dangling_empty(data: dict[str, Any]) -> None:
    dangling = data.get("dangling", [])
    assert isinstance(dangling, list), f"expected list for dangling, got: {dangling!r}"
    assert dangling == [], f"expected no dangling references, got: {dangling!r}"


def _assert_dangling_has(data: dict[str, Any], rel_file: str, func_name: str) -> None:
    assert "dangling" in data, f"'dangling' key missing from report: {sorted(data.keys())}"
    assert has_entry_with_all(data["dangling"], [rel_file, func_name]), (
        f"expected dangling entry for ({rel_file!r}, {func_name!r}), "
        f"got: {data['dangling']!r}"
    )


def test_covered_and_uncovered(tmp_path: Path) -> None:
    """
    Requirement: Link acceptance tests to scenarios
    Scenario: covered and uncovered
    """
    repo, home = _init_paths(tmp_path)
    write_text(
        repo / "openspec/specs/alpha/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Track widgets\n"
            "Widgets are tracked.\n\n"
            "#### Scenario: widget created\n"
            "- **WHEN** a widget is created\n"
            "- **THEN** it is recorded\n\n"
            "#### Scenario: widget deleted\n"
            "- **WHEN** a widget is deleted\n"
            "- **THEN** it is removed\n"
        ),
    )
    write_text(
        repo / "tests/acceptance/alpha/test_widgets.py",
        (
            "def test_widget_created():\n"
            '    """\n'
            "    Requirement: Track widgets\n"
            "    Scenario: widget created\n"
            '    """\n'
            "    assert True\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected rc=0, got {proc.returncode}: {proc.stderr}"
    assert_no_absolute_paths(proc.stdout, roots=[tmp_path, repo], label="stdout")
    data = parse_json_stdout(proc)

    _assert_covered_by(
        data,
        "alpha/Track widgets/widget created",
        "tests/acceptance/alpha/test_widgets.py",
        "test_widget_created",
    )
    _assert_uncovered(
        data,
        "alpha/Track widgets/widget deleted",
        forbidden_tokens=("test_widget_created", "tests/acceptance/alpha/test_widgets.py"),
    )
    _assert_dangling_empty(data)


def test_dangling_reference(tmp_path: Path) -> None:
    """
    Requirement: Link acceptance tests to scenarios
    Scenario: dangling reference
    """
    repo, home = _init_paths(tmp_path)
    write_text(
        repo / "openspec/specs/alpha/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Existing requirement\n"
            "Requirement text.\n\n"
            "#### Scenario: existing scenario\n"
            "- **WHEN** something happens\n"
            "- **THEN** result follows\n"
        ),
    )
    write_text(
        repo / "tests/acceptance/alpha/test_dangling.py",
        (
            "def test_missing_requirement():\n"
            '    """\n'
            "    Requirement: Nonexistent requirement\n"
            "    Scenario: phantom scenario\n"
            '    """\n'
            "    assert True\n\n"
            "def test_missing_scenario():\n"
            '    """\n'
            "    Requirement: Existing requirement\n"
            "    Scenario: nonexistent scenario\n"
            '    """\n'
            "    assert True\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected rc=0, got {proc.returncode}: {proc.stderr}"
    assert_no_absolute_paths(proc.stdout, roots=[tmp_path, repo], label="stdout")
    data = parse_json_stdout(proc)

    rel_file = "tests/acceptance/alpha/test_dangling.py"
    _assert_dangling_has(data, rel_file, "test_missing_requirement")
    _assert_dangling_has(data, rel_file, "test_missing_scenario")
    _assert_uncovered(
        data,
        "alpha/Existing requirement/existing scenario",
        forbidden_tokens=("test_missing_requirement", "test_missing_scenario"),
    )


def test_tests_are_not_executed(tmp_path: Path) -> None:
    """
    Requirement: Link acceptance tests to scenarios
    Scenario: tests are not executed
    """
    repo, home = _init_paths(tmp_path)
    sentinel = tmp_path / "import_side_effect.txt"
    write_text(
        repo / "openspec/specs/beta/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Safe inspection\n"
            "Inspect statically.\n\n"
            "#### Scenario: parse without running\n"
            "- **WHEN** a test module raises on import\n"
            "- **THEN** its docstring link is still reported\n"
        ),
    )
    write_text(
        repo / "tests/acceptance/beta/test_explosive.py",
        (
            "from pathlib import Path\n\n"
            f"Path({str(sentinel)!r}).write_text('ran', encoding='utf-8')\n"
            "raise RuntimeError('must not import')\n\n\n"
            "def test_safe_parse():\n"
            '    """\n'
            "    Requirement: Safe inspection\n"
            "    Scenario: parse without running\n"
            '    """\n'
            "    assert True\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected rc=0, got {proc.returncode}: {proc.stderr}"
    assert not sentinel.exists(), f"test module was executed: sentinel {sentinel} exists"
    assert_no_absolute_paths(proc.stdout, roots=[tmp_path, repo], label="stdout")
    data = parse_json_stdout(proc)

    _assert_covered_by(
        data,
        "beta/Safe inspection/parse without running",
        "tests/acceptance/beta/test_explosive.py",
        "test_safe_parse",
    )
    assert extract_id_set(data.get("uncovered", [])) == set()
    _assert_dangling_empty(data)


def test_multi_scenario_same_requirement(tmp_path: Path) -> None:
    """
    Requirement: Link acceptance tests to scenarios
    Scenario: covered and uncovered
    """
    repo, home = _init_paths(tmp_path)
    write_text(
        repo / "openspec/specs/batch/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Batch execution\n"
            "Run jobs.\n\n"
            "#### Scenario: first batch\n"
            "- **WHEN** batch one runs\n"
            "- **THEN** batch one completes\n\n"
            "#### Scenario: second batch\n"
            "- **WHEN** batch two runs\n"
            "- **THEN** batch two completes\n"
        ),
    )
    write_text(
        repo / "tests/acceptance/batch/nested/test_multi_same_req.py",
        (
            "def test_both_batches():\n"
            '    """Covers two scenarios under one requirement.\n\n'
            "    Requirement: Batch execution\n"
            "    Scenario: first batch\n"
            "    Scenario: second batch\n"
            '    """\n'
            "    assert True\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected rc=0, got {proc.returncode}: {proc.stderr}"
    assert_no_absolute_paths(proc.stdout, roots=[tmp_path, repo], label="stdout")
    data = parse_json_stdout(proc)

    rel_file = "tests/acceptance/batch/nested/test_multi_same_req.py"
    _assert_covered_by(data, "batch/Batch execution/first batch", rel_file, "test_both_batches")
    _assert_covered_by(data, "batch/Batch execution/second batch", rel_file, "test_both_batches")
    assert extract_id_set(data.get("uncovered", [])) == set()
    _assert_dangling_empty(data)


def test_multi_scenario_multiple_requirement_pairs(tmp_path: Path) -> None:
    """
    Requirement: Link acceptance tests to scenarios
    Scenario: covered and uncovered
    """
    repo, home = _init_paths(tmp_path)
    write_text(
        repo / "openspec/specs/multi/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: First rule\n"
            "Rule one.\n\n"
            "#### Scenario: first case\n"
            "- **WHEN** condition one holds\n"
            "- **THEN** outcome one holds\n\n"
            "### Requirement: Second rule\n"
            "Rule two.\n\n"
            "#### Scenario: second case\n"
            "- **WHEN** condition two holds\n"
            "- **THEN** outcome two holds\n"
        ),
    )
    write_text(
        repo / "tests/acceptance/multi/test_pairs.py",
        (
            "def test_two_pairs():\n"
            '    """Covers two distinct Requirement/Scenario pairs.\n\n'
            "    Requirement: First rule\n"
            "    Scenario: first case\n\n"
            "    Requirement: Second rule\n"
            "    Scenario: second case\n"
            '    """\n'
            "    assert True\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected rc=0, got {proc.returncode}: {proc.stderr}"
    assert_no_absolute_paths(proc.stdout, roots=[tmp_path, repo], label="stdout")
    data = parse_json_stdout(proc)

    rel_file = "tests/acceptance/multi/test_pairs.py"
    _assert_covered_by(data, "multi/First rule/first case", rel_file, "test_two_pairs")
    _assert_covered_by(data, "multi/Second rule/second case", rel_file, "test_two_pairs")
    assert extract_id_set(data.get("uncovered", [])) == set()
    _assert_dangling_empty(data)


def test_docstring_whitespace_trimming(tmp_path: Path) -> None:
    """
    Requirement: Link acceptance tests to scenarios
    Scenario: covered and uncovered
    """
    repo, home = _init_paths(tmp_path)
    write_text(
        repo / "openspec/specs/gamma/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Alpha req\n"
            "Trimming behavior.\n\n"
            "#### Scenario: beta scen\n"
            "- **WHEN** spaces surround names\n"
            "- **THEN** trimmed names match\n"
        ),
    )
    write_text(
        repo / "tests/acceptance/gamma/test_trim.py",
        "\n".join(
            [
                "def test_padded_names():",
                '    """Check leading and trailing whitespace trimming.',
                "",
                "        Requirement:   Alpha req   ",
                "        Scenario:   beta scen   ",
                '    """',
                "    assert True",
                "",
            ]
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected rc=0, got {proc.returncode}: {proc.stderr}"
    assert_no_absolute_paths(proc.stdout, roots=[tmp_path, repo], label="stdout")
    data = parse_json_stdout(proc)

    _assert_covered_by(
        data,
        "gamma/Alpha req/beta scen",
        "tests/acceptance/gamma/test_trim.py",
        "test_padded_names",
    )
    assert extract_id_set(data.get("uncovered", [])) == set()
    _assert_dangling_empty(data)


def test_case_and_internal_whitespace_mismatch_not_linked(tmp_path: Path) -> None:
    """
    Requirement: Link acceptance tests to scenarios
    Scenario: dangling reference
    """
    repo, home = _init_paths(tmp_path)
    write_text(
        repo / "openspec/specs/gamma/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Alpha req\n"
            "Exact matching behavior.\n\n"
            "#### Scenario: beta scen\n"
            "- **WHEN** case or internal spacing differs\n"
            "- **THEN** link does not match\n"
        ),
    )
    write_text(
        repo / "tests/acceptance/gamma/test_mismatch.py",
        (
            "def test_req_case_mismatch():\n"
            '    """\n'
            "    Requirement: alpha req\n"
            "    Scenario: beta scen\n"
            '    """\n'
            "    assert True\n\n"
            "def test_scen_case_mismatch():\n"
            '    """\n'
            "    Requirement: Alpha req\n"
            "    Scenario: Beta Scen\n"
            '    """\n'
            "    assert True\n\n"
            "def test_internal_space_mismatch():\n"
            '    """\n'
            "    Requirement: Alpha req\n"
            "    Scenario: beta  scen\n"
            '    """\n'
            "    assert True\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected rc=0, got {proc.returncode}: {proc.stderr}"
    assert_no_absolute_paths(proc.stdout, roots=[tmp_path, repo], label="stdout")
    data = parse_json_stdout(proc)

    rel_file = "tests/acceptance/gamma/test_mismatch.py"
    _assert_uncovered(
        data,
        "gamma/Alpha req/beta scen",
        forbidden_tokens=(
            "test_req_case_mismatch",
            "test_scen_case_mismatch",
            "test_internal_space_mismatch",
        ),
    )
    _assert_dangling_has(data, rel_file, "test_req_case_mismatch")
    _assert_dangling_has(data, rel_file, "test_scen_case_mismatch")
    _assert_dangling_has(data, rel_file, "test_internal_space_mismatch")


def test_missing_acceptance_directory(tmp_path: Path) -> None:
    """
    Requirement: Link acceptance tests to scenarios
    Scenario: covered and uncovered
    """
    repo, home = _init_paths(tmp_path)
    write_text(
        repo / "openspec/specs/delta/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Handle absence\n"
            "No acceptance directory exists.\n\n"
            "#### Scenario: first case\n"
            "- **WHEN** tests/acceptance is missing\n"
            "- **THEN** scenario is uncovered\n\n"
            "#### Scenario: second case\n"
            "- **WHEN** tests/acceptance is missing\n"
            "- **THEN** second scenario is uncovered\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected rc=0, got {proc.returncode}: {proc.stderr}"
    assert_no_absolute_paths(proc.stdout, roots=[tmp_path, repo], label="stdout")
    data = parse_json_stdout(proc)

    assert extract_id_set(data["uncovered"]) == {
        "delta/Handle absence/first case",
        "delta/Handle absence/second case",
    }
    _assert_uncovered(data, "delta/Handle absence/first case")
    _assert_uncovered(data, "delta/Handle absence/second case")
    _assert_dangling_empty(data)


def test_empty_test_file(tmp_path: Path) -> None:
    """
    Requirement: Link acceptance tests to scenarios
    Scenario: covered and uncovered
    """
    repo, home = _init_paths(tmp_path)
    write_text(
        repo / "openspec/specs/delta/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Handle empty module\n"
            "Empty test modules do not crash.\n\n"
            "#### Scenario: still uncovered\n"
            "- **WHEN** test_empty.py is empty\n"
            "- **THEN** scenario remains uncovered\n"
        ),
    )
    write_text(repo / "tests/acceptance/delta/test_empty.py", "")

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected rc=0, got {proc.returncode}: {proc.stderr}"
    assert_no_absolute_paths(proc.stdout, roots=[tmp_path, repo], label="stdout")
    data = parse_json_stdout(proc)

    _assert_uncovered(data, "delta/Handle empty module/still uncovered")
    _assert_dangling_empty(data)


def test_ignores_helper_files_and_non_test_functions(tmp_path: Path) -> None:
    """
    Requirement: Link acceptance tests to scenarios
    Scenario: covered and uncovered
    """
    repo, home = _init_paths(tmp_path)
    write_text(
        repo / "openspec/specs/epsilon/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Filter test discovery\n"
            "Only test_* functions in test_*.py files link scenarios.\n\n"
            "#### Scenario: valid test\n"
            "- **WHEN** a test_ function in test_*.py matches\n"
            "- **THEN** it covers the scenario\n\n"
            "#### Scenario: helper function ignored\n"
            "- **WHEN** a non-test_ function in test_*.py names a scenario\n"
            "- **THEN** it does not cover the scenario\n\n"
            "#### Scenario: helper file ignored\n"
            "- **WHEN** a test_ function lives in _helper.py\n"
            "- **THEN** it does not cover the scenario\n"
        ),
    )
    write_text(
        repo / "tests/acceptance/epsilon/_helper.py",
        (
            "def test_in_helper_file():\n"
            '    """\n'
            "    Requirement: Filter test discovery\n"
            "    Scenario: helper file ignored\n"
            '    """\n'
            "    assert True\n\n"
            "def test_dangling_in_helper_file():\n"
            '    """\n'
            "    Requirement: Ghost helper req\n"
            "    Scenario: ghost helper scen\n"
            '    """\n'
            "    assert True\n"
        ),
    )
    write_text(
        repo / "tests/acceptance/epsilon/test_suite.py",
        (
            "def helper_not_a_test():\n"
            '    """\n'
            "    Requirement: Filter test discovery\n"
            "    Scenario: helper function ignored\n"
            '    """\n'
            "    return True\n\n"
            "def another_helper_with_dangling():\n"
            '    """\n'
            "    Requirement: Ghost non-test req\n"
            "    Scenario: ghost non-test scen\n"
            '    """\n'
            "    return True\n\n"
            "def test_valid_case():\n"
            '    """\n'
            "    Requirement: Filter test discovery\n"
            "    Scenario: valid test\n"
            '    """\n'
            "    assert True\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected rc=0, got {proc.returncode}: {proc.stderr}"
    assert_no_absolute_paths(proc.stdout, roots=[tmp_path, repo], label="stdout")
    data = parse_json_stdout(proc)

    _assert_covered_by(
        data,
        "epsilon/Filter test discovery/valid test",
        "tests/acceptance/epsilon/test_suite.py",
        "test_valid_case",
    )
    _assert_uncovered(
        data,
        "epsilon/Filter test discovery/helper function ignored",
        forbidden_tokens=("helper_not_a_test",),
    )
    _assert_uncovered(
        data,
        "epsilon/Filter test discovery/helper file ignored",
        forbidden_tokens=("_helper.py", "test_in_helper_file"),
    )
    _assert_dangling_empty(data)


def test_prefix_case_mismatch_not_linked(tmp_path: Path) -> None:
    """Lowercase `requirement:` / `scenario:` prefixes do not match exact spec lines.

    Requirement: Link acceptance tests to scenarios
    Scenario: covered and uncovered
    """
    repo, home = _init_paths(tmp_path)
    write_text(
        repo / "openspec/specs/zeta/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Prefix strictness\n"
            "Exact line prefixes are required.\n\n"
            "#### Scenario: exact prefix\n"
            "- **WHEN** docstring uses lowercase prefixes\n"
            "- **THEN** it does not link to the scenario\n"
        ),
    )
    write_text(
        repo / "tests/acceptance/zeta/test_prefix.py",
        (
            "def test_lowercase_prefix():\n"
            '    """\n'
            "    requirement: Prefix strictness\n"
            "    scenario: exact prefix\n"
            '    """\n'
            "    assert True\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected rc=0, got {proc.returncode}: {proc.stderr}"
    data = parse_json_stdout(proc)

    _assert_uncovered(
        data,
        "zeta/Prefix strictness/exact prefix",
        forbidden_tokens=("test_lowercase_prefix",),
    )
    assert_no_absolute_paths(proc.stdout, roots=[tmp_path, repo], label="stdout")
