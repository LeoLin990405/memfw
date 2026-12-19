"""Memory evidence must be justified by both live, visible endpoints."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.related import RelatedIndex


@pytest.fixture(autouse=True)
def _clearance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    for key in ("MEMFW_TENANT", "MEMFW_APP", "MEMFW_ALLOWED_SOURCES"):
        monkeypatch.delenv(key, raising=False)


def _vault(root: Path) -> Repository:
    repo = Repository(root)
    repo.init()
    for identifier in ("m-subject", "m-other"):
        repo.add(
            identifier,
            "common OrchidQuartz",
            tags=["lanternfold"],
            memory_id=identifier,
            privacy="public",
        )
    RelatedIndex(root / ".memfw-related.sqlite").rebuild_memory(repo)
    return repo


def _related(repo: Repository, db: Path | None = None) -> list[dict[str, Any]]:
    result = CliRunner().invoke(
        app,
        [
            "memory-related",
            "m-subject",
            "--root",
            str(repo.root),
            "--related-db",
            str(db or repo.root / ".memfw-related.sqlite"),
        ],
    )
    assert result.exit_code == 0, (result.stdout, result.stderr, result.exception)
    return json.loads(result.stdout)["related"]


def _replace(repo: Repository, identifier: str, before: str, after: str) -> None:
    path = repo.memories_dir / f"{identifier}.md"
    original = path.read_text(encoding="utf-8")
    assert before in original
    path.write_text(original.replace(before, after), encoding="utf-8")


@pytest.mark.parametrize("endpoint", ["m-subject", "m-other"])
@pytest.mark.parametrize(
    ("removed", "replacement", "retained"),
    [
        ("OrchidQuartz", "OrchidQuartzLonger", "lanternfold"),
        ("lanternfold", "lanternfold-extra", "OrchidQuartz"),
    ],
)
def test_related_rechecks_each_term_on_both_endpoints_without_rebuild(
    tmp_path: Path, endpoint: str, removed: str, replacement: str, retained: str
) -> None:
    repo = _vault(tmp_path / "v")
    before = _related(repo)[0]["evidence"]
    assert {ev["direction"] for ev in before if ev.get("entity") == "OrchidQuartz"} == {
        "incoming",
        "outgoing",
    }
    assert {ev["direction"] for ev in before if ev.get("tag") == "lanternfold"} == {
        "incoming",
        "outgoing",
    }

    _replace(repo, endpoint, removed, replacement)
    evidence = _related(repo)[0]["evidence"]
    assert removed not in json.dumps(evidence)
    assert retained in json.dumps(evidence)


def test_related_live_privacy_downgrade_hides_neighbour_without_rebuild(tmp_path: Path) -> None:
    repo = _vault(tmp_path / "v")
    assert _related(repo)[0]["id"] == "m-other"
    _replace(repo, "m-other", "privacy: public", "privacy: local-private")
    assert _related(repo) == []


@pytest.mark.parametrize("fleet", [False, True], ids=["native", "fleet"])
def test_related_mcp_rechecks_terms_between_calls(tmp_path: Path, fleet: bool) -> None:
    repo = _vault(tmp_path / "v")
    handler = Gateway(repo.root, fleet_compat=fleet).handlers()["memory_related"]

    def evidence() -> str:
        return json.dumps(handler({"memory_id": "m-subject"})["related"][0]["evidence"])

    assert "OrchidQuartz" in evidence()
    _replace(repo, "m-subject", "OrchidQuartz", "replacement")
    _replace(repo, "m-other", "lanternfold", "other-tag")
    current = evidence()
    assert "OrchidQuartz" not in current
    assert "lanternfold" not in current


@pytest.mark.parametrize("mode", ["explicit", "copied", "symlink"])
@pytest.mark.parametrize("cleared", [True, False])
def test_related_foreign_db_even_with_identical_ids_and_terms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, cleared: bool
) -> None:
    local = _vault(tmp_path / "local")
    foreign = _vault(tmp_path / "foreign")
    if not cleared:
        monkeypatch.delenv("MEMFW_MCP_CLEARANCE")
    db = foreign.root / ".memfw-related.sqlite"
    if mode != "explicit":
        target = local.root / db.name
        target.unlink()
        if mode == "copied":
            target.write_bytes(db.read_bytes())
        else:
            target.symlink_to(db)
        db = target
    rows = _related(local, db)
    assert [row["id"] for row in rows] == ["m-other"]
    assert rows[0]["evidence"] == []


def test_related_direct_read_rechecks_privacy_with_clearance(tmp_path: Path) -> None:
    repo = _vault(tmp_path / "v")
    index = RelatedIndex(repo.root / ".memfw-related.sqlite")
    _replace(repo, "m-other", "privacy: public", "privacy: local-private")
    evidence = json.dumps(index.related("memory", "m-subject")[0]["evidence"])
    assert "OrchidQuartz" not in evidence
    assert "lanternfold" not in evidence


@pytest.mark.parametrize("rollback", [False, True], ids=["default", "rollback"])
def test_related_no_clearance_keeps_live_private_evidence_and_drops_deleted_terms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rollback: bool
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE")
    repo = _vault(tmp_path / "v")
    index = RelatedIndex(repo.root / ".memfw-related.sqlite")
    public = json.dumps(index.related("memory", "m-subject")[0]["evidence"])
    if rollback:
        config = repo.read_config()
        config["privacy"] = {"related_from_vault": False}
        repo.configure(config)
    for identifier in ("m-subject", "m-other"):
        _replace(repo, identifier, "privacy: public", "privacy: local-private")
    before = json.dumps(index.related("memory", "m-subject")[0]["evidence"])
    assert before == public
    assert "OrchidQuartz" in before
    assert "lanternfold" in before
    _replace(repo, "m-other", "OrchidQuartz", "replacement")
    current = index.related("memory", "m-subject")[0]["evidence"]
    assert "OrchidQuartz" not in json.dumps(current)
    assert "lanternfold" in json.dumps(current)


@pytest.mark.parametrize("mode", ["copied", "symlink"])
def test_related_rollback_false_never_releases_ownerless_foreign_payload(
    tmp_path: Path, mode: str
) -> None:
    local = _vault(tmp_path / "local")
    foreign = _vault(tmp_path / "foreign")
    for identifier in ("m-subject", "m-other"):
        _replace(foreign, identifier, "lanternfold", "ForeignSecretMarker")
    foreign_db = foreign.root / ".memfw-related.sqlite"
    RelatedIndex(foreign_db).rebuild_memory(foreign)
    assert "ForeignSecretMarker" in json.dumps(_related(foreign))
    with sqlite3.connect(foreign_db) as connection:
        connection.execute("DROP TABLE related_memory_owner")
    local_db = local.root / foreign_db.name
    local_db.unlink()
    if mode == "copied":
        shutil.copyfile(foreign_db, local_db)
    else:
        local_db.symlink_to(foreign_db)
    config = local.read_config()
    config["privacy"] = {"related_from_vault": False}
    local.configure(config)
    rows = _related(local)
    assert "ForeignSecretMarker" not in json.dumps(rows)
    evidence = rows[0]["evidence"]
    assert evidence and all(set(item) == {"direction", "method"} for item in evidence)


def test_related_custom_db_uses_build_owner_and_not_its_directory(tmp_path: Path) -> None:
    repo = _vault(tmp_path / "v")
    custom = tmp_path / "elsewhere" / "custom.sqlite"
    RelatedIndex(custom).rebuild_memory(repo)
    assert _related(repo, custom) == _related(repo)
    _replace(repo, "m-other", "OrchidQuartz", "replacement")
    evidence = json.dumps(_related(repo, custom)[0]["evidence"])
    assert "OrchidQuartz" not in evidence
    assert "lanternfold" in evidence


def test_related_unbound_legacy_db_never_returns_words_or_writes(tmp_path: Path) -> None:
    repo = _vault(tmp_path / "v")
    db = repo.root / ".memfw-related.sqlite"
    with sqlite3.connect(db) as connection:
        connection.execute("DROP TABLE related_memory_owner")
    before = db.read_bytes()
    evidence = _related(repo)[0]["evidence"]
    assert evidence and all(set(item) == {"direction", "method"} for item in evidence)
    assert db.read_bytes() == before


def test_related_direct_read_checks_privacy_tags_on_subject(tmp_path: Path) -> None:
    repo = _vault(tmp_path / "v")
    index = RelatedIndex(repo.root / ".memfw-related.sqlite")
    _replace(repo, "m-subject", "lanternfold", "lanternfold\n- privacy:local-private")
    assert "privacy:local-private" in repo.get("m-subject").tags
    evidence = index.related("memory", "m-subject")[0]["evidence"]
    assert all("entity" not in item and "tag" not in item for item in evidence)


def test_related_from_vault_false_keeps_projection_evidence(tmp_path: Path) -> None:
    repo = _vault(tmp_path / "v")
    expected = _related(repo)[0]["evidence"]
    assert "OrchidQuartz" in json.dumps(expected)
    _replace(repo, "m-other", "OrchidQuartz", "replacement")
    config = repo.read_config()
    config["privacy"] = {"related_from_vault": False}
    repo.configure(config)
    assert _related(repo)[0]["evidence"] == expected


def test_related_rollback_cannot_restore_words_from_a_forked_vault(tmp_path: Path) -> None:
    repo = _vault(tmp_path / "local")
    fork = Repository(shutil.copytree(repo.root, tmp_path / "fork"))
    for identifier in ("m-subject", "m-other"):
        _replace(fork, identifier, "OrchidQuartz", "ForkOnly")
    db = ".memfw-related.sqlite"
    RelatedIndex(fork.root / db).rebuild_memory(fork)
    assert "ForkOnly" in json.dumps(_related(fork))
    shutil.copyfile(fork.root / db, repo.root / db)
    config = repo.read_config()
    config["privacy"] = {"related_from_vault": False}
    repo.configure(config)
    assert "ForkOnly" not in json.dumps(_related(repo)[0]["evidence"])
