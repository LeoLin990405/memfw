"""0.8.1 step 12 item 3: one OKF version judgment for validate and import."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository

NOTE = "---\ntitle: {title}\ntype: note\n---\nPublic synthetic note {title}.\n"
INDEX_NUMERIC = "---\nokf_version: 0.3\ntitle: Index\ndescription: Index\n---\nIndex.\n"
INDEX_STRING = '---\nokf_version: "0.3"\ntitle: Index\ndescription: Index\n---\nIndex.\n'
INDEX_OTHER_NUMERIC = "---\nokf_version: 0.2\ntitle: Index\ndescription: Index\n---\nIndex.\n"
INDEX_BAD_STRING = '---\nokf_version: "9.9"\ntitle: Index\ndescription: Index\n---\nIndex.\n'
RUNNER = CliRunner()


def _note(title: str) -> str:
    return NOTE.format(title=title)


def _bundle(root: Path, name: str, index: str, manifest: dict[str, Any] | None) -> Path:
    bundle = root / name
    hidden = bundle / ".archive"
    hidden.mkdir(parents=True)
    (bundle / "first.md").write_text(_note("first"), encoding="utf-8")
    (hidden / "second.md").write_text(_note("second"), encoding="utf-8")
    (bundle / "index.md").write_text(index, encoding="utf-8")
    if manifest is not None:
        (bundle / "manifest.json").write_text(
            json.dumps(manifest) + "\n", encoding="utf-8"
        )
    return bundle


def _validate(bundle: Path) -> tuple[int, dict[str, Any]]:
    result = RUNNER.invoke(app, ["okf", "validate", str(bundle)])
    return result.exit_code, json.loads(result.stdout)


def _import(bundle: Path, vault: Path) -> tuple[int, dict[str, Any]]:
    result = RUNNER.invoke(
        app, ["okf", "import", str(bundle), "--apply", "--json", "--root", str(vault)],
    )
    payload: dict[str, Any] = json.loads(result.stdout) if result.stdout.strip() else {}
    return result.exit_code, payload


def _staged(vault: Path) -> list[str]:
    return sorted(path.name for path in (vault / "_candidates").rglob("*.md"))


def test_numeric_0_3_matches_string_version(tmp_path: Path) -> None:
    cases = (
        ("numeric-none", INDEX_NUMERIC, None),
        ("numeric-count", INDEX_NUMERIC, {"concept_count": 1}),
        ("string-count", INDEX_STRING, {"okf_version": "0.3", "concept_count": 1}),
    )
    for name, index, manifest in cases:
        bundle = _bundle(tmp_path, name, index, manifest)
        validate_code, validated = _validate(bundle)
        repo = Repository(tmp_path / f"vault-{name}")
        repo.init()
        import_code, imported = _import(bundle, repo.root)
        assert validate_code == 0, (name, validated)
        assert validated["valid"] is True
        assert validated["concept_count"] == 1
        assert import_code == 0, (name, imported)
        assert imported["concept_count"] == 1
        assert imported["counts"] == {"staged": 1}
        assert [item["concept"] for item in imported["items"]] == ["first.md"]
        assert _staged(repo.root)


def test_other_numeric_version_matches_invalid_string(tmp_path: Path) -> None:
    numeric = _bundle(tmp_path, "numeric-other", INDEX_OTHER_NUMERIC, {"concept_count": 1})
    textual = _bundle(tmp_path, "bad-string", INDEX_BAD_STRING, {"concept_count": 1})
    numeric_code, numeric_body = _validate(numeric)
    text_code, text_body = _validate(textual)
    assert numeric_code == text_code == 1
    assert numeric_body["valid"] is False
    assert numeric_body["concept_count"] == text_body["concept_count"] == 1
    assert numeric_body["errors"] == text_body["errors"]
    assert any("okf_index_field:okf_version" in error for error in numeric_body["errors"])

    imported: dict[str, tuple[int, dict[str, Any]]] = {}
    for name, bundle in (("numeric-other", numeric), ("bad-string", textual)):
        repo = Repository(tmp_path / f"vault-{name}")
        repo.init()
        imported[name] = _import(bundle, repo.root)
        code, payload = imported[name]
        assert [item["concept"] for item in payload.get("items", [])] != [".archive/second.md"]
        if code == 0:
            assert payload["concept_count"] == 1
            assert [item["concept"] for item in payload["items"]] == ["first.md"]
            assert len(_staged(repo.root)) == 1
        else:
            assert _staged(repo.root) == []
    numeric_code, numeric_payload = imported["numeric-other"]
    text_code, text_payload = imported["bad-string"]
    assert numeric_code == text_code
    assert numeric_payload.get("errors") == text_payload.get("errors")
    assert numeric_payload.get("warnings") == text_payload.get("warnings")
    rendered = json.dumps(numeric_payload, sort_keys=True)
    assert "okf_index_field:okf_version" in rendered


def test_distinct_numeric_versions_mismatch_like_strings(tmp_path: Path) -> None:
    index_num = "---\nokf_version: 1\ntitle: Index\ndescription: Index\n---\nIndex.\n"
    index_str = '---\nokf_version: "1"\ntitle: Index\ndescription: Index\n---\nIndex.\n'
    numeric = _bundle(tmp_path, "num-mismatch", index_num, {"okf_version": 2, "concept_count": 1})
    textual = _bundle(tmp_path, "str-mismatch", index_str, {"okf_version": "2", "concept_count": 1})
    numeric_code, numeric_body = _validate(numeric)
    text_code, text_body = _validate(textual)
    assert numeric_code == text_code == 1
    assert "okf_version_mismatch" in "".join(numeric_body["errors"])
    assert numeric_body["errors"] == text_body["errors"]
    for name, bundle in (("num-mismatch", numeric), ("str-mismatch", textual)):
        repo = Repository(tmp_path / f"vault-{name}")
        repo.init()
        code, payload = _import(bundle, repo.root)
        assert code == 1, (name, payload)
        assert "okf_version_mismatch" in "".join(payload["errors"])
        assert _staged(repo.root) == []
