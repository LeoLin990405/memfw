"""0.8.1 step 13 Minor 3: version validity is not the comparison token."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.okf.profile import declarations_agree, parse_okf_declaration

RUNNER = CliRunner()


def test_cross_type_versions_do_not_share_a_sentinel() -> None:
    number = parse_okf_declaration(1)
    text = parse_okf_declaration("invalid:1")
    same_text = parse_okf_declaration("1")
    assert not declarations_agree(number, text)
    assert declarations_agree(number, same_text)
    assert not declarations_agree(parse_okf_declaration(True), parse_okf_declaration(False))
    assert not declarations_agree(parse_okf_declaration(1), parse_okf_declaration(2))
    assert declarations_agree(parse_okf_declaration(0.3), parse_okf_declaration("0.3"))


def test_colliding_string_does_not_stage(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "index.md").write_text(
        '---\nokf_version: "invalid:1"\ntitle: Index\ndescription: Index\n---\nIndex.\n',
        encoding="utf-8",
    )
    (bundle / "manifest.json").write_text(
        json.dumps({"okf_version": 1, "concept_count": 1}), encoding="utf-8",
    )
    (bundle / "item.md").write_text(
        "---\ntitle: Item\ntype: note\n---\nPublic note.\n", encoding="utf-8",
    )
    vault = tmp_path / "vault"
    Repository(vault).init()
    result = RUNNER.invoke(
        app, ["okf", "import", str(bundle), "--apply", "--json", "--root", str(vault)],
    )
    assert result.exit_code == 1, result.stdout
    assert "okf_version_mismatch" in result.stdout
    assert list(vault.joinpath("_candidates").rglob("*.md")) == []
