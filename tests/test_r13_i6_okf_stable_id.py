"""0.8.1 step 13 I6: OKF id and oid stay stable when the file is renamed."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository

RUNNER = CliRunner()
_INDEX = '---\nokf_version: "0.3"\ntitle: Garden\ndescription: Garden index.\n---\nGarden.\n'
_BODY = (
    "---\ntype: note\nstatus: stable\ntitle: Orchard\n"
    "description: Garden note.\ntags: [garden]\n{key}: concept:orchard\n---\nGarden body.\n"
)


def _import_id(tmp_path: Path, key: str, filename: str) -> tuple[str, str]:
    bundle = tmp_path / key / filename / "bundle"
    bundle.mkdir(parents=True)
    (bundle / "index.md").write_text(_INDEX, encoding="utf-8")
    (bundle / "manifest.json").write_text(
        json.dumps({"okf_version": "0.3", "concept_count": 1}), encoding="utf-8",
    )
    (bundle / f"{filename}.md").write_text(_BODY.format(key=key), encoding="utf-8")
    vault = tmp_path / f"vault-{key}-{filename}"
    Repository(vault).init()
    result = RUNNER.invoke(
        app, ["okf", "import", str(bundle), "--apply", "--json", "--root", str(vault)],
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    item = json.loads(result.stdout)["items"][0]
    return str(item["doc_id"]), str(item["proposal_id"])


def test_declared_id_and_oid_survive_rename(tmp_path: Path) -> None:
    for key in ("x-memfw-id", "id", "oid"):
        first = _import_id(tmp_path, key, "first")
        renamed = _import_id(tmp_path, key, "renamed")
        assert first == renamed, (key, first, renamed)
        assert first[0] == "concept:orchard"
