"""0.8.1 step 13 Minor 5: unversioned packages keep v0.8.0 empty fields and tags."""

from __future__ import annotations

from pathlib import Path

import yaml
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository

RUNNER = CliRunner()
_NOTE = """---
type: note
title: Note
tags: garden
project: ""
area_names: []
verified: false
---
Public note.
"""


def test_unversioned_package_keeps_explicit_empty_fields(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "item.md").write_text(_NOTE, encoding="utf-8")
    vault = tmp_path / "vault"
    Repository(vault).init()
    result = RUNNER.invoke(
        app, ["okf", "import", str(bundle), "--apply", "--json", "--root", str(vault)],
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    staged = list(vault.joinpath("_candidates").rglob("*.md"))
    assert len(staged) == 1
    text = staged[0].read_text(encoding="utf-8")
    front = yaml.safe_load(text.split("---", 2)[1])
    unknown = front["okf_import"]["unknown_fields"]
    assert unknown["project"] == ""
    assert unknown["area_names"] == []
    assert "verified" not in front["okf_import"]
    assert "garden" not in front["tags"]
    assert "type:note" in front["tags"]
