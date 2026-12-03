"""Regressions for root-index validation and the OKF migration draft."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.okf.export import validate_okf_bundle
from memfw.okf.importer import import_okf
from memfw.okf.lint import lint_okf
from memfw.okf.normalize import normalize_okf
from memfw.okf.profile import parse_frontmatter

CONCEPT = "---\ntype: note\ntitle: Note\ndescription: A test note.\nstatus: stable\n---\n\nBody.\n"


@pytest.mark.parametrize(
    ("manifest_version", "index", "code"),
    [
        ("0.3", None, "okf_missing_index"),
        ("0.3", '---\nokf_version: "0.3"\n---\n', "okf_index_field:title"),
        ("0.3", '---\nokf_version: "0.2"\n---\n', "okf_version_mismatch"),
        (
            "0.2", '---\nokf_version: "0.3"\ntitle: Test\ndescription: Test\n---\n',
            "okf_version_mismatch",
        ),
        (None, '---\nokf_version: "0.3"\n---\n', "okf_index_field:title"),
    ],
)
def test_bundle_entry_points_enforce_v03_index_before_staging(
    tmp_path: Path, manifest_version: str | None, index: str | None, code: str,
) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "note.md").write_text(CONCEPT, encoding="utf-8")
    if index is not None:
        (bundle / "index.md").write_text(index, encoding="utf-8")
    if manifest_version is not None:
        (bundle / "manifest.json").write_text(
            json.dumps({"okf_version": manifest_version}), encoding="utf-8",
        )
    repo = Repository(tmp_path / "vault")
    repo.init()

    result = CliRunner().invoke(
        app, ["okf", "import", str(bundle), "--root", str(repo.root), "--apply", "--json"],
    )

    assert result.exit_code == 1, result.output
    payload = json.loads(result.output)
    assert payload["valid"] is False
    assert f"index.md: {code}" in payload["errors"]
    assert f"index.md: {code}" in validate_okf_bundle(bundle).errors
    lint_errors = {(finding.file, finding.code) for finding in lint_okf(bundle).errors}
    assert ("index.md", code) in lint_errors
    assert not (repo.root / "_candidates").exists()


def test_undeclared_bundle_import_retains_legacy_warning(tmp_path: Path) -> None:
    bundle = tmp_path / "legacy"
    bundle.mkdir()
    (bundle / "note.md").write_text(CONCEPT, encoding="utf-8")
    repo = Repository(tmp_path / "vault")
    repo.init()

    result = import_okf(bundle, repo.root, dry_run=False)

    assert result.counts == {"staged": 1}
    assert "index.md: okf_missing_index" in result.warnings


def test_normalize_creates_index_and_validates_draft(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "note.md").write_text(CONCEPT, encoding="utf-8")
    output = tmp_path / "draft"

    dry_run = normalize_okf(source, output=output, dry_run=True)
    assert dry_run.ok
    assert "index.md: okf_missing_index" in dry_run.warnings
    assert "--- /dev/null\n+++ b/index.md" in dry_run.unified_diff
    assert not output.exists()
    result = normalize_okf(source, output=output)

    assert result.ok
    assert result.unified_diff == dry_run.unified_diff
    assert validate_okf_bundle(output).valid
    assert lint_okf(output).ok
    assert not (source / "index.md").exists()
    assert (source / "note.md").read_text(encoding="utf-8") == CONCEPT


def test_normalize_single_concept_produces_valid_bundle(tmp_path: Path) -> None:
    source = tmp_path / "note.md"
    original = CONCEPT.replace("status: stable", "status: active").encode()
    source.write_bytes(original)
    output = tmp_path / "draft"
    runner = CliRunner()

    dry_run = normalize_okf(source, output=output, dry_run=True)
    assert dry_run.ok
    assert not output.exists()
    normal = runner.invoke(app, ["okf", "normalize", str(source), "--out", str(output)])
    assert normal.exit_code == 0, normal.output
    validated = runner.invoke(app, ["okf", "validate", str(output)])

    assert validated.exit_code == 0, validated.output
    assert json.loads(validated.output)["concept_count"] == 1
    assert "status: stable" in (output / "note.md").read_text(encoding="utf-8")
    assert (output / "normalize.diff").read_text(encoding="utf-8") == dry_run.unified_diff
    assert "--- /dev/null\n+++ b/index.md" in dry_run.unified_diff
    assert "--- a/note.md\n+++ b/note.md" in dry_run.unified_diff
    assert source.read_bytes() == original


def test_normalize_standalone_root_index_preserves_body(tmp_path: Path) -> None:
    source = tmp_path / "index.md"
    body = "\r\n# Existing navigation  \r\n"
    original = ('---\r\nokf_version: "0.2"\r\n---\r\n' + body).encode()
    source.write_bytes(original)
    output = tmp_path / "draft"

    result = normalize_okf(source, output=output)

    assert result.ok
    assert validate_okf_bundle(output).valid
    front, output_body, error = parse_frontmatter((output / "index.md").read_bytes().decode())
    assert error is None and front is not None and front["okf_version"] == "0.3"
    assert output_body == body
    assert "--- a/index.md\n+++ b/index.md" in result.unified_diff
    assert source.read_bytes() == original


@pytest.mark.parametrize("name", ["log.md", "manifest.json", "normalize.diff"])
def test_normalize_refuses_standalone_non_index_metadata(tmp_path: Path, name: str) -> None:
    source = tmp_path / name
    source.write_text("Standalone metadata.\n", encoding="utf-8")
    output = tmp_path / "draft"

    result = normalize_okf(source, output=output)

    assert result.errors == [f"{name}: okf_reserved_source"]
    assert not output.exists()


def test_normalize_refuses_draft_with_oversize_diff(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    invalid_type = "x" * 1_100_000
    oversized_type = CONCEPT.replace("type: note", f"type: {invalid_type}")
    for name in ("one.md", "two.md"):
        (source / name).write_text(oversized_type, encoding="utf-8")
    output = tmp_path / "draft"

    for dry_run in (True, False):
        result = normalize_okf(source, output=output, dry_run=dry_run)
        assert not result.ok
        assert "normalize.diff: okf_draft_file_too_large" in result.errors
        assert not output.exists()


def test_normalize_upgrades_existing_index_and_preserves_navigation(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    nested = source / "notes"
    nested.mkdir()
    (nested / "note.md").write_text(CONCEPT, encoding="utf-8")
    index_body = "\r\n\r\n# Existing navigation  \r\n\r\n* [Note](notes/note.md)\r\n"
    index = (
        '---\r\nokf_version: "0.2"\r\ntitle: Existing title\r\nlicense: MIT\r\n'
        'x-memfw-lint-ignore: [asset.bin]\r\n---\r\n' + index_body
    ).encode()
    (source / "index.md").write_bytes(index)
    (source / "manifest.json").write_text(
        json.dumps({"okf_version": "0.2", "concept_count": 12, "bundle_id": "keep-me"}),
        encoding="utf-8",
    )
    (source / "log.md").write_bytes(b"# Persistent log\r\n")
    (source / "asset.bin").write_bytes(b"\xff\x00")
    output = tmp_path / "draft"

    result = normalize_okf(source, output=output)

    assert result.ok
    assert validate_okf_bundle(output).valid
    assert lint_okf(output).ok
    front, body, error = parse_frontmatter((output / "index.md").read_bytes().decode())
    assert error is None and front is not None
    assert front["okf_version"] == "0.3"
    assert front["title"] == "Existing title"
    assert front["description"]
    assert front["license"] == "MIT"
    assert body == index_body
    assert json.loads((output / "manifest.json").read_bytes()) == {
        "okf_version": "0.3", "concept_count": 1, "bundle_id": "keep-me",
    }
    assert (output / "log.md").read_bytes() == b"# Persistent log\r\n"
    assert (output / "asset.bin").read_bytes() == b"\xff\x00"
    assert (source / "index.md").read_bytes() == index
    assert "--- a/index.md\n+++ b/index.md" in result.unified_diff
    assert "--- a/manifest.json\n+++ b/manifest.json" in result.unified_diff
