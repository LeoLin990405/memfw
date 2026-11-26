"""070-N46: a confirmed note-meta sidecar requires a non-empty privacy value.

catalog-store-v1 §5 (Leo 2026-11-25, 070-N46): absent, null, empty or
whitespace-only privacy in a sidecar is a missing required field and fails the
build; the catalog-v1 §4 "empty -> public" mapping does not apply. Synthetic
data only.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest
from memfw_catalog import builder as builder_module
from memfw_catalog.builder import CatalogBuilder, CatalogError

NOTE_PATH = "alpha.md"
NOTE_REF = "kh:alpha.md"


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(name, str(home / name.lower()))
    import os

    for name in list(os.environ):
        if name.startswith(("MEMFW_", "FLEET_MEMORY_")):
            monkeypatch.delenv(name, raising=False)


def _vault(root: Path, privacy_line: str | None) -> None:
    concept = root / "concepts" / "Tool" / "example.md"
    concept.parent.mkdir(parents=True, exist_ok=True)
    concept.write_text(
        "---\noid: concept:tool:example\nclass: Tool\npref_label: Example\nstatus: active\n---\n",
        encoding="utf-8",
    )
    notes = root / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / NOTE_PATH).write_text("# Synthetic note\n\nsynthetic body\n", encoding="utf-8")
    _sidecar(root, privacy_line)


def _sidecar(root: Path, privacy_line: str | None) -> None:
    digest = hashlib.sha256(NOTE_PATH.encode("utf-8")).hexdigest()
    sidecar = root / "note-meta" / f"{digest}.md"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"path: {NOTE_PATH}", 'tenant: ""']
    if privacy_line is not None:
        lines.append(privacy_line)
    lines += ["about:", "  - concept:tool:example", "---", "sidecar body is ignored", ""]
    sidecar.write_text("\n".join(lines), encoding="utf-8")


def _note_privacy(database: Path) -> str | None:
    if not database.exists():
        return None
    with sqlite3.connect(database) as connection:
        row = connection.execute("SELECT privacy FROM objects WHERE ref=?", (NOTE_REF,)).fetchone()
    return None if row is None else row[0]


MISSING = [
    pytest.param(None, id="absent-key"),
    pytest.param("privacy: null", id="null"),
    pytest.param("privacy: ~", id="tilde-null"),
    pytest.param("privacy:", id="bare-empty"),
    pytest.param('privacy: ""', id="empty-string"),
    pytest.param("privacy: ''", id="empty-single-quoted"),
    pytest.param('privacy: "   "', id="whitespace"),
    pytest.param('privacy: "\\t \\t"', id="tab-whitespace"),
]

VALID = [
    pytest.param("privacy: local-private", "local-private", id="local-private"),
    pytest.param("privacy: public", "public", id="public"),
    pytest.param("privacy: shared", "shared", id="shared"),
    pytest.param("privacy: fleet", "shared", id="fleet-legacy"),
]


@pytest.fixture(params=["pyyaml", "fallback"])
def parser(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    if request.param == "fallback":
        monkeypatch.setattr(builder_module, "_yaml", None)
    elif builder_module._yaml is None:
        pytest.skip("PyYAML not installed")
    return request.param


@pytest.mark.parametrize("privacy_line", MISSING)
def test_missing_sidecar_privacy_fails_build(
    tmp_path: Path, parser: str, privacy_line: str | None
) -> None:
    root = tmp_path / "vault"
    _vault(root, privacy_line)
    database = tmp_path / "catalog.sqlite3"
    with pytest.raises(CatalogError, match="invalid_note_sidecar"):
        CatalogBuilder(root).build(database)
    assert _note_privacy(database) != "public"


@pytest.mark.parametrize("privacy_line", MISSING)
def test_missing_sidecar_privacy_keeps_previous_catalog(
    tmp_path: Path, parser: str, privacy_line: str | None
) -> None:
    root = tmp_path / "vault"
    _vault(root, "privacy: local-private")
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database)
    assert _note_privacy(database) == "local-private"
    before = database.read_bytes()
    _sidecar(root, privacy_line)
    with pytest.raises(CatalogError, match="invalid_note_sidecar"):
        CatalogBuilder(root).build(database)
    assert database.read_bytes() == before
    assert _note_privacy(database) == "local-private"


@pytest.mark.parametrize("privacy_line", ["privacy: secret", "privacy: unknown", "privacy: 7"])
def test_invalid_sidecar_privacy_still_fails_closed(
    tmp_path: Path, parser: str, privacy_line: str
) -> None:
    root = tmp_path / "vault"
    _vault(root, privacy_line)
    database = tmp_path / "catalog.sqlite3"
    with pytest.raises(CatalogError, match="invalid_note_sidecar"):
        CatalogBuilder(root).build(database)
    assert _note_privacy(database) != "public"


@pytest.mark.parametrize(("privacy_line", "expected"), VALID)
def test_valid_sidecar_privacy_builds_with_mapped_class(
    tmp_path: Path, parser: str, privacy_line: str, expected: str
) -> None:
    root = tmp_path / "vault"
    _vault(root, privacy_line)
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database)
    assert _note_privacy(database) == expected
    with sqlite3.connect(database) as connection:
        links = connection.execute(
            "SELECT relation, dst, origin FROM links WHERE src=?", (NOTE_REF,)
        ).fetchall()
    assert ("about", "concept:tool:example", "authored") in links
