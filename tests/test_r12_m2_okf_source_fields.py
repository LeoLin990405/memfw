"""0.8.1 step 12 minor 2: unversioned OKF keeps v0.8.0 source fields."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository

RUNNER = CliRunner()
EMPTY = (
    "---\ntitle: Example\ntype: note\ndescription: \"\"\ngenerated: {}\n"
    "---\nExample body.\n"
)
TIMED = (
    "---\ntitle: Example\ntype: note\n"
    "generated:\n  at: 2024-01-02T03:04:05Z\n"
    "---\nExample body.\n"
)
INDEX = '---\nokf_version: "0.3"\ntitle: Index\ndescription: Index\n---\nIndex.\n'


def _block(bundle: Path, vault: Path) -> dict[str, Any]:
    result = RUNNER.invoke(
        app, ["okf", "import", str(bundle), "--apply", "--json", "--root", str(vault)],
    )
    payload = json.loads(result.stdout)
    assert result.exit_code == 0, payload
    staged = [item for item in payload["items"] if item["status"] == "staged"]
    assert len(staged) == 1
    front = yaml.safe_load(
        Path(staged[0]["candidate"]).read_text(encoding="utf-8").split("---", 2)[1]
    )
    block = front["okf_import"]
    assert isinstance(block, dict)
    return block


def test_unversioned_keeps_empty_description_and_generated(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "note.md").write_text(EMPTY, encoding="utf-8")
    repo = Repository(tmp_path / "vault")
    repo.init()
    block = _block(bundle, repo.root)
    assert block["description"] == ""
    assert block["generated"] == {}


def test_unversioned_renders_generated_at_like_v080(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "note.md").write_text(TIMED, encoding="utf-8")
    repo = Repository(tmp_path / "vault")
    repo.init()
    block = _block(bundle, repo.root)
    assert block["generated"]["at"] == "2024-01-02 03:04:05+00:00"


def test_versioned_package_keeps_strict_empty_drop_and_surface_time(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "index.md").write_text(INDEX, encoding="utf-8")
    (bundle / "manifest.json").write_text(
        json.dumps({"okf_version": "0.3", "concept_count": 1}) + "\n", encoding="utf-8",
    )
    (bundle / "note.md").write_text(
        "---\ntitle: Example\ntype: note\ndescription: \"\"\n"
        "generated:\n  at: 2024-01-02T03:04:05Z\n---\nExample body.\n",
        encoding="utf-8",
    )
    repo = Repository(tmp_path / "vault")
    repo.init()
    block = _block(bundle, repo.root)
    assert "description" not in block
    assert block["generated"]["at"] == "2024-01-02T03:04:05Z"
