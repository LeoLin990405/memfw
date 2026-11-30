"""Black-box acceptance tests for `memfw-spec-trace` output and exit codes.

Covers Requirement: Output and exit codes from
`openspec/changes/add-spec-trace/specs/spec-trace/spec.md`.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _helpers import (
    assert_no_absolute_paths,
    collect_strings,
    entry_strings,
    extract_id_set,
    find_scenario_record,
    has_entry_with_all,
    parse_json_stdout,
    run_trace,
    write_manifest,
    write_text,
)


def _make_home(tmp_path: Path) -> Path:
    home = tmp_path / "isolated_home"
    home.mkdir(parents=True, exist_ok=True)
    return home


def _write_alpha_spec(repo: Path, scenarios: list[str]) -> None:
    lines = ["## ADDED Requirements", "", "### Requirement: Core behavior", ""]
    for name in scenarios:
        lines.extend(
            [
                f"#### Scenario: {name}",
                "- **WHEN** the synthetic condition holds",
                "- **THEN** the synthetic outcome is observed",
                "",
            ]
        )
    write_text(repo / "openspec/specs/alpha/spec.md", "\n".join(lines))


def test_strict_mode_fails_on_gaps(tmp_path: Path) -> None:
    """Verify --strict exit codes for uncovered, dangling, clean, and non-strict runs.

    Requirement: Output and exit codes
    Scenario: strict mode fails on gaps
    """
    home = _make_home(tmp_path)

    # 1. --strict with one uncovered scenario -> exit 1, scenario under uncovered
    repo_uncovered = tmp_path / "repo_uncovered"
    _write_alpha_spec(repo_uncovered, ["covered case", "missing case"])
    write_text(
        repo_uncovered / "tests/acceptance/alpha/test_alpha.py",
        (
            "def test_covered():\n"
            '    """\n'
            "    Requirement: Core behavior\n"
            "    Scenario: covered case\n"
            '    """\n'
            "    assert True\n"
        ),
    )
    proc_uncovered = run_trace(
        ["--root", str(repo_uncovered), "--strict"],
        cwd=tmp_path,
        home=home,
    )
    assert proc_uncovered.returncode == 1, (
        f"expected exit 1 for uncovered scenario under --strict, got {proc_uncovered.returncode}; "
        f"stdout={proc_uncovered.stdout!r}; stderr={proc_uncovered.stderr!r}"
    )
    data_uncovered = parse_json_stdout(proc_uncovered)
    assert "uncovered" in data_uncovered, f"missing 'uncovered' key: {data_uncovered!r}"
    uncovered_ids = extract_id_set(data_uncovered["uncovered"])
    assert "alpha/Core behavior/missing case" in uncovered_ids
    assert "alpha/Core behavior/covered case" not in uncovered_ids

    # 2. --strict with one dangling reference (all scenarios covered) -> exit 1
    repo_dangling = tmp_path / "repo_dangling"
    _write_alpha_spec(repo_dangling, ["covered case"])
    write_text(
        repo_dangling / "tests/acceptance/alpha/test_alpha.py",
        (
            "def test_covered():\n"
            '    """\n'
            "    Requirement: Core behavior\n"
            "    Scenario: covered case\n"
            '    """\n'
            "    assert True\n\n"
            "def test_ghost():\n"
            '    """\n'
            "    Requirement: Core behavior\n"
            "    Scenario: nonexistent case\n"
            '    """\n'
            "    assert True\n"
        ),
    )
    proc_dangling = run_trace(
        ["--root", str(repo_dangling), "--strict"],
        cwd=tmp_path,
        home=home,
    )
    assert proc_dangling.returncode == 1, (
        f"expected exit 1 for dangling reference under --strict, got {proc_dangling.returncode}; "
        f"stdout={proc_dangling.stdout!r}; stderr={proc_dangling.stderr!r}"
    )
    data_dangling = parse_json_stdout(proc_dangling)
    assert "dangling" in data_dangling, f"missing 'dangling' key: {data_dangling!r}"
    assert has_entry_with_all(data_dangling["dangling"], ("test_alpha.py", "test_ghost"))
    assert extract_id_set(data_dangling.get("uncovered", [])) == set()

    # 3. --strict with zero uncovered and zero dangling -> exit 0
    repo_clean = tmp_path / "repo_clean"
    _write_alpha_spec(repo_clean, ["covered case"])
    write_text(
        repo_clean / "tests/acceptance/alpha/test_alpha.py",
        (
            "def test_covered():\n"
            '    """\n'
            "    Requirement: Core behavior\n"
            "    Scenario: covered case\n"
            '    """\n'
            "    assert True\n"
        ),
    )
    proc_clean = run_trace(
        ["--root", str(repo_clean), "--strict"],
        cwd=tmp_path,
        home=home,
    )
    assert proc_clean.returncode == 0, (
        f"expected exit 0 for clean repo under --strict, got {proc_clean.returncode}; "
        f"stdout={proc_clean.stdout!r}; stderr={proc_clean.stderr!r}"
    )
    data_clean = parse_json_stdout(proc_clean)
    assert extract_id_set(data_clean.get("uncovered", [])) == set()
    assert not data_clean.get("dangling")

    # 4. Without --strict when uncovered and dangling exist -> exit 0, both reported in JSON
    repo_both = tmp_path / "repo_both"
    _write_alpha_spec(repo_both, ["covered case", "missing case"])
    write_text(
        repo_both / "tests/acceptance/alpha/test_alpha.py",
        (
            "def test_covered():\n"
            '    """\n'
            "    Requirement: Core behavior\n"
            "    Scenario: covered case\n"
            '    """\n'
            "    assert True\n\n"
            "def test_ghost():\n"
            '    """\n'
            "    Requirement: Core behavior\n"
            "    Scenario: nonexistent case\n"
            '    """\n'
            "    assert True\n"
        ),
    )
    proc_non_strict = run_trace(
        ["--root", str(repo_both)],
        cwd=tmp_path,
        home=home,
    )
    assert proc_non_strict.returncode == 0, (
        f"expected exit 0 without --strict, got {proc_non_strict.returncode}; "
        f"stdout={proc_non_strict.stdout!r}; stderr={proc_non_strict.stderr!r}"
    )
    data_both = parse_json_stdout(proc_non_strict)
    assert "alpha/Core behavior/missing case" in extract_id_set(data_both["uncovered"])
    assert has_entry_with_all(data_both["dangling"], ("test_alpha.py", "test_ghost"))


def test_relative_paths_only(tmp_path: Path) -> None:
    """Verify no absolute paths appear in stdout, stderr, JSON, or Markdown output.

    Requirement: Output and exit codes
    Scenario: relative paths only
    """
    home = _make_home(tmp_path)
    repo = tmp_path / "synthetic_repo"
    elsewhere = tmp_path / "elsewhere"
    artifacts = tmp_path / "artifacts"
    elsewhere.mkdir()
    artifacts.mkdir()

    write_text(
        repo / "openspec/specs/widget/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Render widget\n\n"
            "#### Scenario: covered render\n"
            "- **WHEN** widget input is valid\n"
            "- **THEN** widget renders\n\n"
            "#### Scenario: uncovered render\n"
            "- **WHEN** widget input is empty\n"
            "- **THEN** fallback renders\n"
        ),
    )
    suite_dir = repo / "tests/acceptance/widget"
    test_file = write_text(
        suite_dir / "test_widget.py",
        (
            "def test_covered_render():\n"
            '    """\n'
            "    Requirement: Render widget\n"
            "    Scenario: covered render\n"
            '    """\n'
            "    assert True\n\n"
            "def test_dangling_render():\n"
            '    """\n'
            "    Requirement: Render widget\n"
            "    Scenario: ghost render\n"
            '    """\n'
            "    assert True\n"
        ),
    )
    write_manifest(suite_dir, ["test_widget.py"])
    # Introduce both a modified file and an unlisted test to trigger manifest diagnostics
    test_file.write_text(
        test_file.read_text(encoding="utf-8") + "\n# drifted after manifest\n",
        encoding="utf-8",
    )
    write_text(suite_dir / "test_unlisted.py", "def test_extra():\n    assert True\n")

    json_file = artifacts / "report.json"
    md_file = artifacts / "report.md"

    proc = run_trace(
        [
            "--root",
            str(repo),
            "--out",
            str(json_file),
            "--markdown",
            str(md_file),
            "--check-manifest",
        ],
        cwd=elsewhere,
        home=home,
    )
    assert proc.returncode == 1, (
        f"expected exit 1 on manifest failure, got {proc.returncode}; "
        f"stdout={proc.stdout!r}; stderr={proc.stderr!r}"
    )
    assert json_file.is_file(), f"expected JSON output file at {json_file}"
    assert md_file.is_file(), f"expected Markdown output file at {md_file}"

    json_text = json_file.read_text(encoding="utf-8")
    md_text = md_file.read_text(encoding="utf-8")
    data = json.loads(json_text)
    assert isinstance(data, dict)

    roots = (repo, elsewhere, artifacts, tmp_path, home)
    assert_no_absolute_paths(proc.stdout, roots=roots, label="stdout")
    assert_no_absolute_paths(proc.stderr, roots=roots, label="stderr")
    assert_no_absolute_paths(json_text, roots=roots, label="json file")
    assert_no_absolute_paths(md_text, roots=roots, label="markdown file")

    all_strings = collect_strings(data)
    assert any("openspec/specs/widget/spec.md" in s for s in all_strings), (
        f"expected repo-relative spec path in JSON output; strings={sorted(all_strings)}"
    )
    assert any("tests/acceptance/widget/test_widget.py" in s for s in all_strings), (
        f"expected repo-relative test path in JSON output; strings={sorted(all_strings)}"
    )
    for value in all_strings:
        if any(
            marker in value
            for marker in ("spec.md", "test_widget.py", "test_unlisted.py", "MANIFEST.sha256")
        ):
            assert not value.startswith("/"), f"expected relative path, got {value!r}"


def test_out_json_and_markdown_table(tmp_path: Path) -> None:
    """Verify --out writes valid JSON and --markdown writes a Markdown table.

    Requirement: Output and exit codes
    Scenario: relative paths only
    """
    home = _make_home(tmp_path)
    repo = tmp_path / "billing_repo"
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    write_text(
        repo / "openspec/specs/billing/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Invoice totals\n\n"
            "#### Scenario: zero tax\n"
            "- **WHEN** tax rate is zero\n"
            "- **THEN** total equals subtotal\n\n"
            "#### Scenario: discount applied\n"
            "- **WHEN** a discount code is present\n"
            "- **THEN** total reflects the discount\n"
        ),
    )
    write_text(
        repo / "tests/acceptance/billing/test_billing.py",
        (
            "def test_zero_tax():\n"
            '    """\n'
            "    Requirement: Invoice totals\n"
            "    Scenario: zero tax\n"
            '    """\n'
            "    assert True\n"
        ),
    )

    json_path = out_dir / "trace.json"
    md_path = out_dir / "trace.md"

    proc = run_trace(
        [
            "--root",
            str(repo),
            "--out",
            str(json_path),
            "--markdown",
            str(md_path),
        ],
        cwd=tmp_path,
        home=home,
    )
    assert proc.returncode == 0, (
        f"expected exit 0, got {proc.returncode}; "
        f"stdout={proc.stdout!r}; stderr={proc.stderr!r}"
    )
    assert json_path.is_file(), f"expected JSON report at {json_path}"
    assert md_path.is_file(), f"expected Markdown report at {md_path}"

    json_text = json_path.read_text(encoding="utf-8")
    md_text = md_path.read_text(encoding="utf-8")

    data = json.loads(json_text)
    assert isinstance(data, dict)

    covered_id = "billing/Invoice totals/zero tax"
    uncovered_id = "billing/Invoice totals/discount applied"

    covered_rec = find_scenario_record(data, covered_id)
    assert "test_zero_tax" in entry_strings(covered_rec)
    find_scenario_record(data, uncovered_id)

    uncovered_ids = extract_id_set(data["uncovered"])
    assert uncovered_id in uncovered_ids
    assert covered_id not in uncovered_ids

    assert md_text.strip(), "expected non-empty Markdown output"
    table_lines = [line for line in md_text.splitlines() if "|" in line]
    assert len(table_lines) >= 2, f"expected Markdown table rows with '|':\n{md_text}"
    assert any("-" in line for line in table_lines), (
        f"expected Markdown table separator line:\n{md_text}"
    )
    assert covered_id in md_text, f"missing {covered_id!r} in Markdown:\n{md_text}"
    assert uncovered_id in md_text, f"missing {uncovered_id!r} in Markdown:\n{md_text}"

    roots = (repo, out_dir, tmp_path, home)
    assert_no_absolute_paths(json_text, roots=roots, label="json file")
    assert_no_absolute_paths(md_text, roots=roots, label="markdown file")
    assert_no_absolute_paths(proc.stdout, roots=roots, label="stdout")
    assert_no_absolute_paths(proc.stderr, roots=roots, label="stderr")


@pytest.mark.parametrize(
    "case",
    [
        "unknown_flag",
        "missing_root_value",
        "nonexistent_root",
        "nonexistent_junit",
    ],
)
def test_usage_errors_exit_2(tmp_path: Path, case: str) -> None:
    """Verify usage errors exit with code 2.

    Requirement: Output and exit codes
    Scenario: strict mode fails on gaps
    """
    home = _make_home(tmp_path)
    valid_repo = tmp_path / "valid_repo"
    _write_alpha_spec(valid_repo, ["covered case"])

    if case == "unknown_flag":
        args = ["--no-such-option"]
    elif case == "missing_root_value":
        args = ["--root"]
    elif case == "nonexistent_root":
        args = ["--root", str(tmp_path / "missing_repo_dir")]
    elif case == "nonexistent_junit":
        args = [
            "--root",
            str(valid_repo),
            "--junit",
            str(tmp_path / "missing_junit.xml"),
        ]
    else:
        raise AssertionError(f"unexpected test case: {case}")

    proc = run_trace(args, cwd=tmp_path, home=home)
    assert proc.returncode == 2, (
        f"case={case}: expected exit 2, got {proc.returncode}; "
        f"stdout={proc.stdout!r}; stderr={proc.stderr!r}"
    )


def test_direct_executable_entrypoint(tmp_path: Path) -> None:
    """Verify scripts/memfw-spec-trace can be invoked directly and emits valid JSON.

    Requirement: Output and exit codes
    Scenario: relative paths only
    """
    home = _make_home(tmp_path)
    repo = tmp_path / "smoke_repo"
    write_text(
        repo / "openspec/specs/smoke/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Basic run\n\n"
            "#### Scenario: happy path\n"
            "- **WHEN** the script is executed directly\n"
            "- **THEN** a valid JSON report is printed\n"
        ),
    )
    write_text(
        repo / "tests/acceptance/smoke/test_smoke.py",
        (
            "def test_happy_path():\n"
            '    """\n'
            "    Requirement: Basic run\n"
            "    Scenario: happy path\n"
            '    """\n'
            "    assert True\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home, direct=True)
    assert proc.returncode == 0, (
        f"expected exit 0 from direct invocation, got {proc.returncode}; "
        f"stdout={proc.stdout!r}; stderr={proc.stderr!r}"
    )
    data = parse_json_stdout(proc)
    rec = find_scenario_record(data, "smoke/Basic run/happy path")
    assert "test_happy_path" in entry_strings(rec)
    assert_no_absolute_paths(proc.stdout, roots=(repo, tmp_path, home), label="stdout")
