"""0.8.1 step 11 item 3: unversioned OKF packages follow v0.8.0 enumeration.

Version is read from the same snapshot before concepts are listed. An explicit
v0.3 package still hides dot-prefix paths. Explicit empty ``resource`` and
``sources`` survive only on an unversioned import.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository

NOTE = "---\ntitle: {title}\ntype: note\n---\nPublic synthetic note {title}.\n"
INDEX_V03 = '---\nokf_version: "0.3"\ntitle: Index\ndescription: Index\n---\nIndex.\n'
RUNNER = CliRunner()


def _note(title: str, extra: str = "") -> str:
    text = NOTE.format(title=title)
    if extra:
        text = text.replace("---\n\n", f"---\n{extra}", 1)
    return text


def _apply(bundle: Path, root: Path) -> tuple[int, dict[str, Any], str]:
    result = RUNNER.invoke(
        app,
        ["okf", "import", str(bundle), "--apply", "--json", "--root", str(root)],
    )
    payload: dict[str, Any] = {}
    if result.stdout.strip():
        payload = json.loads(result.stdout)
    return result.exit_code, payload, result.stderr


def _staged_files(root: Path) -> list[Path]:
    return sorted((root / "_candidates").rglob("*.md"))


def test_unversioned_bundle_stages_dot_prefix_concepts(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    hidden = bundle / ".archive"
    hidden.mkdir(parents=True)
    (bundle / "first.md").write_text(_note("first"), encoding="utf-8")
    (hidden / "second.md").write_text(_note("second"), encoding="utf-8")
    repo = Repository(tmp_path / "vault")
    repo.init()

    code, payload, _stderr = _apply(bundle, repo.root)
    files = _staged_files(repo.root)
    assert code == 0, payload
    assert payload["concept_count"] == 2
    assert payload["counts"] == {"staged": 2}
    assert len(files) == 2
    assert [item["concept"] for item in payload["items"]] == [
        ".archive/second.md",
        "first.md",
    ]


def test_unversioned_manifest_count_matches_dot_prefix_concepts(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    hidden = bundle / ".archive"
    hidden.mkdir(parents=True)
    (bundle / "first.md").write_text(_note("first"), encoding="utf-8")
    (hidden / "second.md").write_text(_note("second"), encoding="utf-8")
    (bundle / "manifest.json").write_text(
        json.dumps({"concept_count": 2}) + "\n", encoding="utf-8"
    )
    repo = Repository(tmp_path / "vault")
    repo.init()

    code, payload, stderr = _apply(bundle, repo.root)
    assert code == 0, (payload, stderr)
    assert payload["concept_count"] == payload["counts"]["staged"] == 2
    assert len(_staged_files(repo.root)) == 2


def test_explicit_versions_still_filter_dot_prefix_concepts(tmp_path: Path) -> None:
    cases = (
        ("0.3", INDEX_V03, {"okf_version": "0.3", "concept_count": 1}),
        ("0.2", "", {"okf_version": "0.2", "concept_count": 1}),
    )
    for version, index, manifest in cases:
        bundle = tmp_path / f"bundle-{version}"
        hidden = bundle / ".archive"
        hidden.mkdir(parents=True)
        (bundle / "first.md").write_text(_note("first"), encoding="utf-8")
        (hidden / "second.md").write_text(_note("second"), encoding="utf-8")
        if index:
            (bundle / "index.md").write_text(index, encoding="utf-8")
        (bundle / "manifest.json").write_text(
            json.dumps(manifest) + "\n", encoding="utf-8"
        )
        repo = Repository(tmp_path / f"vault-{version}")
        repo.init()
        code, payload, stderr = _apply(bundle, repo.root)
        assert code == 0, (version, payload, stderr)
        assert payload["concept_count"] == 1
        assert payload["counts"] == {"staged": 1}
        assert [item["concept"] for item in payload["items"]] == ["first.md"]
        assert len(_staged_files(repo.root)) == 1


def test_unversioned_render_keeps_explicit_empty_provenance(tmp_path: Path) -> None:
    omitted = tmp_path / "omitted"
    omitted.mkdir()
    (omitted / "note.md").write_text(
        "---\ntitle: Example\ntype: note\nstatus: stable\n"
        "description: Example note\n---\nExample body omitted.\n",
        encoding="utf-8",
    )
    provided = tmp_path / "provided"
    provided.mkdir()
    (provided / "note.md").write_text(
        "---\ntitle: Example\ntype: note\nstatus: stable\n"
        "description: Example note\nresource: \"\"\nsources: []\n"
        "---\nExample body provided.\n",
        encoding="utf-8",
    )
    versioned = tmp_path / "versioned"
    hidden = versioned / ".archive"
    hidden.mkdir(parents=True)
    (versioned / "index.md").write_text(INDEX_V03, encoding="utf-8")
    (versioned / "manifest.json").write_text(
        json.dumps({"okf_version": "0.3", "concept_count": 1}) + "\n",
        encoding="utf-8",
    )
    (versioned / "note.md").write_text(
        "---\ntitle: Example\ntype: note\nstatus: stable\n"
        "description: Example note\nresource: \"\"\nsources: []\n"
        "---\nExample body versioned.\n",
        encoding="utf-8",
    )
    repo = Repository(tmp_path / "vault")
    repo.init()

    def keys_for(bundle: Path) -> dict[str, Any]:
        code, payload, stderr = _apply(bundle, repo.root)
        assert code == 0, (payload, stderr)
        staged = [item for item in payload["items"] if item["status"] == "staged"]
        assert payload["concept_count"] == len(staged) == 1
        front = yaml.safe_load(
            Path(staged[0]["candidate"]).read_text(encoding="utf-8").split("---", 2)[1]
        )
        block = front["okf_import"]
        assert isinstance(block, dict)
        return block

    plain = keys_for(omitted)
    assert "resource" not in plain
    assert "sources" not in plain
    explicit = keys_for(provided)
    assert explicit["resource"] == ""
    assert explicit["sources"] == []
    current = keys_for(versioned)
    assert "resource" not in current
    assert "sources" not in current
