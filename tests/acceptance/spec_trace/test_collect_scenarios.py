"""Black-box acceptance tests for Requirement 1: Collect requirements and scenarios.

Derived strictly from `openspec/changes/add-spec-trace/specs/spec-trace/spec.md`.
"""

from __future__ import annotations

from pathlib import Path

from _helpers import (
    assert_no_absolute_paths,
    collect_strings,
    entry_strings,
    find_scenario_record,
    iter_scenario_records,
    parse_json_stdout,
    run_trace,
    write_text,
)


def _make_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return home


def _has_rel_source(record: object, expected_rel_path: str) -> bool:
    strings = entry_strings(record)
    return any(
        s == expected_rel_path or s.startswith(f"{expected_rel_path}:")
        for s in strings
    )


def test_living_spec_and_change_deltas(tmp_path: Path) -> None:
    """Collect scenarios from living specs and active change deltas.

    Requirement: Collect requirements and scenarios
    Scenario: living spec and change deltas
    """
    repo = tmp_path / "repo"
    home = _make_home(tmp_path)

    write_text(
        repo / "openspec/specs/recall/spec.md",
        (
            "### Requirement: Search memory\n"
            "The system SHALL search stored entries.\n\n"
            "#### Scenario: exact match\n"
            "- **WHEN** a query matches an entry\n"
            "- **THEN** the matching entry is returned\n\n"
            "#### Scenario: empty query\n"
            "- **WHEN** the query is empty\n"
            "- **THEN** no entries are returned\n"
        ),
    )
    write_text(
        repo / "openspec/changes/x/specs/recall/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Rank results\n"
            "The system SHALL rank matching entries.\n\n"
            "#### Scenario: boost recent\n"
            "- **WHEN** two entries match equally\n"
            "- **THEN** the newer entry ranks first\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected exit 0, got {proc.returncode}: {proc.stderr}"
    data = parse_json_stdout(proc)

    expected_sources = {
        "recall/Search memory/exact match": "openspec/specs/recall/spec.md",
        "recall/Search memory/empty query": "openspec/specs/recall/spec.md",
        "recall/Rank results/boost recent": "openspec/changes/x/specs/recall/spec.md",
    }
    found_ids = {sid for sid, _ in iter_scenario_records(data)}
    assert found_ids == set(expected_sources), (
        f"expected exactly {sorted(expected_sources)}, got {sorted(found_ids)}"
    )

    for sid, expected_source in expected_sources.items():
        record = find_scenario_record(data, sid)
        assert _has_rel_source(record, expected_source), (
            f"scenario {sid!r} missing expected repo-relative source "
            f"{expected_source!r}; record={record!r}"
        )

    assert_no_absolute_paths(proc.stdout, roots=[tmp_path, repo], label="stdout")


def test_archive_ignored(tmp_path: Path) -> None:
    """Ignore scenarios stored under openspec/changes/archive/.

    Requirement: Collect requirements and scenarios
    Scenario: archive ignored
    """
    repo = tmp_path / "repo"
    home = _make_home(tmp_path)

    write_text(
        repo / "openspec/specs/recall/spec.md",
        (
            "### Requirement: Active lookup\n"
            "Active scenarios SHALL be collected.\n\n"
            "#### Scenario: active hit\n"
            "- **WHEN** an active spec defines a scenario\n"
            "- **THEN** it is reported\n"
        ),
    )
    write_text(
        repo / "openspec/changes/archive/old-change/specs/recall/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Retired lookup\n"
            "Archived scenarios SHALL be ignored.\n\n"
            "#### Scenario: archived only\n"
            "- **WHEN** a scenario exists only under changes/archive\n"
            "- **THEN** it is omitted\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected exit 0, got {proc.returncode}: {proc.stderr}"
    data = parse_json_stdout(proc)

    found_ids = {sid for sid, _ in iter_scenario_records(data)}
    assert found_ids == {"recall/Active lookup/active hit"}, (
        f"expected only active scenario, got {sorted(found_ids)}"
    )

    active_record = find_scenario_record(data, "recall/Active lookup/active hit")
    assert _has_rel_source(active_record, "openspec/specs/recall/spec.md")

    all_strings = collect_strings(data)
    for forbidden in ("archived only", "Retired lookup", "old-change"):
        assert not any(forbidden in s for s in all_strings), (
            f"archived token {forbidden!r} leaked into JSON report: {data!r}"
        )

    assert_no_absolute_paths(proc.stdout, roots=[tmp_path, repo], label="stdout")


def test_missing_openspec_directory(tmp_path: Path) -> None:
    """Handle a repository with no openspec/ directory cleanly.

    Requirement: Collect requirements and scenarios
    Scenario: living spec and change deltas
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    home = _make_home(tmp_path)

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected exit 0, got {proc.returncode}: {proc.stderr}"
    data = parse_json_stdout(proc)

    assert iter_scenario_records(data) == [], (
        f"expected 0 scenarios when openspec/ is missing, got {data!r}"
    )


def test_missing_living_specs_directory(tmp_path: Path) -> None:
    """Collect change deltas cleanly when openspec/specs/ does not exist.

    Requirement: Collect requirements and scenarios
    Scenario: living spec and change deltas
    """
    repo = tmp_path / "repo"
    home = _make_home(tmp_path)

    write_text(
        repo / "openspec/changes/add-notes/specs/notes/spec.md",
        (
            "## ADDED Requirements\n\n"
            "### Requirement: Store note\n"
            "The system SHALL store notes.\n\n"
            "#### Scenario: save draft\n"
            "- **WHEN** a draft is saved\n"
            "- **THEN** it persists\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected exit 0, got {proc.returncode}: {proc.stderr}"
    data = parse_json_stdout(proc)

    found_ids = {sid for sid, _ in iter_scenario_records(data)}
    assert found_ids == {"notes/Store note/save draft"}
    record = find_scenario_record(data, "notes/Store note/save draft")
    assert _has_rel_source(record, "openspec/changes/add-notes/specs/notes/spec.md")


def test_missing_changes_directory(tmp_path: Path) -> None:
    """Collect living specs cleanly when openspec/changes/ does not exist.

    Requirement: Collect requirements and scenarios
    Scenario: living spec and change deltas
    """
    repo = tmp_path / "repo"
    home = _make_home(tmp_path)

    write_text(
        repo / "openspec/specs/notes/spec.md",
        (
            "### Requirement: Store note\n"
            "The system SHALL load notes.\n\n"
            "#### Scenario: load draft\n"
            "- **WHEN** a draft is requested\n"
            "- **THEN** it is returned\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected exit 0, got {proc.returncode}: {proc.stderr}"
    data = parse_json_stdout(proc)

    found_ids = {sid for sid, _ in iter_scenario_records(data)}
    assert found_ids == {"notes/Store note/load draft"}
    record = find_scenario_record(data, "notes/Store note/load draft")
    assert _has_rel_source(record, "openspec/specs/notes/spec.md")


def test_empty_spec_file(tmp_path: Path) -> None:
    """Report zero scenarios without error for empty spec.md files.

    Requirement: Collect requirements and scenarios
    Scenario: living spec and change deltas
    """
    repo = tmp_path / "repo"
    home = _make_home(tmp_path)

    write_text(repo / "openspec/specs/emptycap/spec.md", "")
    write_text(repo / "openspec/changes/empty-change/specs/emptycap/spec.md", "")

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected exit 0, got {proc.returncode}: {proc.stderr}"
    data = parse_json_stdout(proc)

    assert iter_scenario_records(data) == [], (
        f"expected 0 scenarios for empty spec.md files, got {data!r}"
    )


def test_requirement_without_scenarios(tmp_path: Path) -> None:
    """Report zero scenarios for requirements that define no Scenario headings.

    Requirement: Collect requirements and scenarios
    Scenario: living spec and change deltas
    """
    repo = tmp_path / "repo"
    home = _make_home(tmp_path)

    write_text(
        repo / "openspec/specs/solo/spec.md",
        (
            "### Requirement: Solo lonely req\n"
            "Only prose exists here, with no scenario headings.\n"
        ),
    )
    write_text(
        repo / "openspec/specs/intake/spec.md",
        (
            "### Requirement: Lonely req\n"
            "This requirement has prose only and no scenarios.\n\n"
            "### Requirement: Populated req\n"
            "This requirement has one real scenario.\n\n"
            "#### Scenario: active case\n"
            "- **WHEN** triggered\n"
            "- **THEN** succeeds\n\n"
            "### Requirement: Trailing lonely req\n"
            "Trailing requirement with zero scenarios.\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected exit 0, got {proc.returncode}: {proc.stderr}"
    data = parse_json_stdout(proc)

    found_ids = {sid for sid, _ in iter_scenario_records(data)}
    assert found_ids == {"intake/Populated req/active case"}, (
        f"expected only Populated req scenario, got {sorted(found_ids)}"
    )
    assert not any(
        sid.startswith(("solo/", "intake/Lonely req/", "intake/Trailing lonely req/"))
        for sid in found_ids
    )


def test_non_bol_scenario_headings_ignored(tmp_path: Path) -> None:
    """Ignore indented, tab-indented, inline, and blockquoted scenario headings.

    Requirement: Collect requirements and scenarios
    Scenario: living spec and change deltas
    """
    repo = tmp_path / "repo"
    home = _make_home(tmp_path)

    write_text(
        repo / "openspec/specs/parser/spec.md",
        (
            "### Requirement: Heading parsing\n"
            "Only beginning-of-line scenario headings SHALL be collected.\n\n"
            "  #### Scenario: indented one\n"
            "- **WHEN** indented by spaces\n"
            "- **THEN** ignored\n\n"
            "\t#### Scenario: tabbed one\n"
            "- **WHEN** indented by a tab\n"
            "- **THEN** ignored\n\n"
            "Note: #### Scenario: inline one\n\n"
            "> #### Scenario: quoted one\n"
            "> - **WHEN** inside a blockquote\n"
            "> - **THEN** ignored\n\n"
            "#### Scenario: real bol scenario\n"
            "- **WHEN** heading starts at column zero\n"
            "- **THEN** it is collected\n"
        ),
    )

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected exit 0, got {proc.returncode}: {proc.stderr}"
    data = parse_json_stdout(proc)

    found_ids = {sid for sid, _ in iter_scenario_records(data)}
    assert found_ids == {"parser/Heading parsing/real bol scenario"}, (
        f"non-BOL headings were mistakenly collected: {sorted(found_ids)}"
    )

    all_strings = collect_strings(data)
    for bogus in ("indented one", "tabbed one", "inline one", "quoted one"):
        assert not any(bogus in s for s in all_strings), (
            f"non-BOL scenario {bogus!r} leaked into JSON report: {data!r}"
        )


def test_same_scenario_name_across_different_capabilities(tmp_path: Path) -> None:
    """Namespace identical requirement and scenario names by capability.

    Requirement: Collect requirements and scenarios
    Scenario: living spec and change deltas
    """
    repo = tmp_path / "repo"
    home = _make_home(tmp_path)

    spec_body = (
        "### Requirement: Shared rule\n"
        "The capability SHALL handle requests.\n\n"
        "#### Scenario: happy path\n"
        "- **WHEN** input is valid\n"
        "- **THEN** output succeeds\n"
    )
    write_text(repo / "openspec/specs/alpha/spec.md", spec_body)
    write_text(repo / "openspec/specs/beta/spec.md", spec_body)

    proc = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    assert proc.returncode == 0, f"expected exit 0, got {proc.returncode}: {proc.stderr}"
    data = parse_json_stdout(proc)

    expected_sources = {
        "alpha/Shared rule/happy path": "openspec/specs/alpha/spec.md",
        "beta/Shared rule/happy path": "openspec/specs/beta/spec.md",
    }
    found_ids = {sid for sid, _ in iter_scenario_records(data)}
    assert found_ids == set(expected_sources), (
        f"expected two capability-qualified IDs, got {sorted(found_ids)}"
    )

    for sid, expected_source in expected_sources.items():
        record = find_scenario_record(data, sid)
        assert _has_rel_source(record, expected_source), (
            f"scenario {sid!r} missing expected source {expected_source!r}: {record!r}"
        )


def test_duplicate_identical_scenario_id_deterministic(tmp_path: Path) -> None:
    """Handle duplicate identical scenario identifiers deterministically.

    Requirement: Collect requirements and scenarios
    Scenario: living spec and change deltas
    """
    repo = tmp_path / "repo"
    home = _make_home(tmp_path)

    spec_body = (
        "### Requirement: Shared lookup\n"
        "The system SHALL resolve repeated definitions cleanly.\n\n"
        "#### Scenario: repeated case\n"
        "- **WHEN** the same scenario identifier appears twice\n"
        "- **THEN** collection stays deterministic\n"
    )
    write_text(repo / "openspec/specs/recall/spec.md", spec_body)
    write_text(repo / "openspec/changes/delta-dup/specs/recall/spec.md", spec_body)

    proc1 = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)
    proc2 = run_trace(["--root", str(repo)], cwd=tmp_path, home=home)

    assert proc1.returncode == 0, f"run 1 expected exit 0, got {proc1.returncode}: {proc1.stderr}"
    assert proc2.returncode == 0, f"run 2 expected exit 0, got {proc2.returncode}: {proc2.stderr}"

    data1 = parse_json_stdout(proc1)
    data2 = parse_json_stdout(proc2)

    records1 = iter_scenario_records(data1)
    records2 = iter_scenario_records(data2)
    assert records1 == records2, (
        f"duplicate scenario handling is non-deterministic: {records1!r} != {records2!r}"
    )

    found_ids = {sid for sid, _ in records1}
    assert "recall/Shared lookup/repeated case" in found_ids, (
        f"expected duplicate scenario ID to be reported, got {sorted(found_ids)}"
    )

    assert_no_absolute_paths(proc1.stdout, roots=[tmp_path, repo], label="stdout")
