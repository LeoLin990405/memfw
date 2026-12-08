"""0.8.1 step 13 Minor 4: import reports the root version mismatch and concept errors."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository

RUNNER = CliRunner()


def test_import_keeps_version_mismatch_beside_a_concept_error(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "manifest.json").write_text(
        json.dumps({"okf_version": "0.3", "concept_count": 1}), encoding="utf-8",
    )
    (bundle / "index.md").write_text('---\nokf_version: "0.2"\n---\nExample\n', encoding="utf-8")
    (bundle / "item.md").write_text("---\ntitle: Example\n---\nExample note.\n", encoding="utf-8")
    vault = tmp_path / "vault"
    Repository(vault).init()
    validated = RUNNER.invoke(app, ["okf", "validate", str(bundle)])
    imported = RUNNER.invoke(
        app, ["okf", "import", str(bundle), "--root", str(vault), "--apply", "--json"],
    )
    assert validated.exit_code == 1
    assert imported.exit_code == 1
    validate_errors = " ".join(json.loads(validated.stdout).get("errors") or [])
    import_errors = " ".join(json.loads(imported.stdout).get("errors") or [])
    assert "okf_version_mismatch" in validate_errors
    assert "okf_version_mismatch" in import_errors
    assert "type" in import_errors
    assert list(vault.joinpath("_candidates").rglob("*.md")) == []
