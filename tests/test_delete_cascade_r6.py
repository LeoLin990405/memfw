"""fix-delete-derived-cascade r6: the other-key scan, second pass.

Audit g3-r5 I-1: r5 made every failed read in the scan of other vault keys
``unverified``, including a registered store whose file was simply gone.
Another vault on the same machine that once registered a related or
catalog store outside itself, then removed that file, left every other
vault's deleted memories ``unverified/os_error`` for good. This vault's own
key treats a registered store that is not there as no store; the other-key
scan now does the same.

Run through the CLI only (``delete --apply`` then ``forget residue``), so
the same file runs against r5 (red) and r6 (green), on py3.14 and py3.11.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.storage import cascade
from tests.test_delete_cascade_r5 import OTHER, TARGET, _memfw_cli, _vault

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions enforced for a non-root user",
)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.delenv("MEMFW_CACHE_DIR", raising=False)
    return path


def _other_vault(tmp_path: Path) -> Repository:
    """Vault W: another ordinary vault on the same machine (another vault key)."""

    repository = Repository(tmp_path / "w")
    repository.init()
    repository.config_path.write_text(
        repository.config_path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    repository.add("W note", "w body keyword", memory_id="mem-w")
    MemoryIndex(repository.index_path).rebuild(repository)
    return repository


def _register_outside(tmp_path: Path, home: Path, root: Path, name: str) -> tuple[Path, Path]:
    """Build W's related and catalog stores outside any vault (registered)."""

    related = tmp_path / f"{name}-r" / "related.sqlite3"
    catalog = tmp_path / f"{name}-c" / "catalog.sqlite3"
    related.parent.mkdir()
    catalog.parent.mkdir()
    built = _memfw_cli(home, "memory-related-build", "-r", str(root), "--related-db", str(related))
    assert built.returncode == 0, built.stderr[-2000:]
    built = _memfw_cli(home, "catalog", "build", "--root", str(root), "--db", str(catalog))
    assert built.returncode == 0, built.stderr[-2000:]
    assert related.is_file() and catalog.is_file()
    return related, catalog


def _delete_and_residue(home: Path, root: Path, memory_id: str = TARGET):  # type: ignore[no-untyped-def]
    deleted = _memfw_cli(home, "delete", memory_id, "-r", str(root), "--apply")
    residue = _memfw_cli(home, "forget", "residue", memory_id, "-r", str(root))
    return deleted, residue


def _other_key(report: dict) -> list[dict]:  # type: ignore[type-arg]
    return [c for c in report["checks"] if c.get("origin") == cascade.OTHER_KEY_ORIGIN]


@pytest.mark.parametrize("gone", ["removed", "parent-is-a-file"])
def test_other_vault_registered_store_removed_is_no_store(
    tmp_path: Path, home: Path, gone: str
) -> None:
    """Audit g3-r5 I-1: r5 said ``unverified/os_error`` here, forever."""

    vault = _vault(tmp_path)
    w = _other_vault(tmp_path)
    related, catalog = _register_outside(tmp_path, home, w.root, "w")
    for store in (related, catalog):
        if gone == "removed":
            store.unlink()  # ENOENT
        else:
            shutil.rmtree(store.parent)
            store.parent.write_text("not a directory")  # ENOTDIR

    deleted, residue = _delete_and_residue(home, vault.root)
    assert deleted.returncode == 0 and deleted.stderr == "", deleted.stderr
    assert residue.returncode == 0 and residue.stderr == "", (residue.stdout, residue.stderr)
    report = json.loads(residue.stdout)
    assert report["clean"] is True and _other_key(report) == [], report

    # A second deletion in the same vault stays quiet too (r5: one line each time).
    deleted, residue = _delete_and_residue(home, vault.root, OTHER)
    assert deleted.stderr == "" and residue.returncode == 0, (deleted.stderr, residue.stdout)


def test_own_key_registered_store_removed_is_no_store(tmp_path: Path, home: Path) -> None:
    """The rule the other-key scan now follows (unchanged since r4)."""

    vault = _vault(tmp_path)
    related, catalog = _register_outside(tmp_path, home, vault.root, "own")
    related.unlink()
    catalog.unlink()
    deleted, residue = _delete_and_residue(home, vault.root)
    assert deleted.stderr == "" and residue.returncode == 0, (deleted.stderr, residue.stdout)
    assert json.loads(residue.stdout)["clean"] is True


def test_other_vault_registered_store_still_listing_the_id_is_reported(
    tmp_path: Path, home: Path
) -> None:
    """Guard: a registered store under another key that is there and lists the id
    is still ``other_key`` residue; only a store that is gone is skipped."""

    vault = _vault(tmp_path)
    related, catalog = _register_outside(tmp_path, home, vault.root, "mine")
    # The vault moves: its registry now sits under a key that is not this vault's.
    registry = cascade.registry_path(vault.root)
    moved = registry.with_name("b" * 24 + ".json")
    registry.rename(moved)
    catalog.unlink()  # one of the two is gone: only the other is reported

    deleted, residue = _delete_and_residue(home, vault.root)
    assert deleted.returncode == 0 and "related" in deleted.stderr, deleted.stderr
    assert "catalog" not in deleted.stderr, deleted.stderr
    assert residue.returncode == 1
    report = json.loads(residue.stdout)
    (check,) = _other_key(report)
    assert (check["store"], check["residue"], check.get("error")) == ("related", True, None), check
    assert check["detail"] == f"vault key {'b' * 24}"


# --- Audit g3-r5 M-3: registries kept aside under another key ------------------

BACKUP_KEY = "c" * 24


def _backup_name() -> str:
    return f"{BACKUP_KEY}.json{cascade.REGISTRY_CORRUPT_INFIX}20261208T000000Z"


def test_other_key_backup_listing_a_store_with_the_id_is_reported(
    tmp_path: Path, home: Path
) -> None:
    """r5: the same content in another key's live registry was reported, in its
    ``.corrupt-*`` backup it was not read at all (clean)."""

    vault = _vault(tmp_path)
    related, catalog = _register_outside(tmp_path, home, vault.root, "kept")
    registry = cascade.registry_path(vault.root)
    backup = registry.with_name(_backup_name())
    registry.rename(backup)

    deleted, residue = _delete_and_residue(home, vault.root)
    assert deleted.returncode == 0, deleted.stderr[-2000:]
    lines = deleted.stderr.strip().splitlines()
    assert len(lines) == 1 and "related" in lines[0] and "catalog" in lines[0], deleted.stderr
    assert residue.returncode == 1, residue.stdout[-2000:]
    report = json.loads(residue.stdout)
    other = _other_key(report)
    assert {c["store"] for c in other} == {"related", "catalog"}, other
    for check in other:
        assert check["residue"] is True and check.get("error") is None, check
        # int082b 2b (audit g3-r6 M-2): the backup that listed it is named.
        assert check["detail"] == (
            f"vault key {BACKUP_KEY}, listed in registry backup {backup.name}"
        ), check
    assert str(tmp_path) not in residue.stdout + residue.stderr + deleted.stderr
    assert backup.is_file() and related.is_file() and catalog.is_file()  # never changed


def test_other_key_backup_unreadable_is_unverified(tmp_path: Path, home: Path) -> None:
    """A backup under another key that is not a registry: what it lists is unknown."""

    vault = _vault(tmp_path)
    directory = cascade.registry_path(vault.root).parent
    directory.mkdir(parents=True, exist_ok=True)
    backup = directory / _backup_name()
    backup.write_text("{not json")

    deleted, residue = _delete_and_residue(home, vault.root)
    lines = deleted.stderr.strip().splitlines()
    assert len(lines) == 1 and "related" in lines[0] and "catalog" in lines[0], deleted.stderr
    assert residue.returncode == 1
    report = json.loads(residue.stdout)
    other = _other_key(report)
    assert {c["store"] for c in other} == {"related", "catalog"}, other
    for check in other:
        assert (check["error"], check["reason"]) == ("unverified", "parse_error"), check
        assert check["detail"] == f"vault key {BACKUP_KEY}, registry backup {backup.name}"
    assert backup.read_text() == "{not json"
    assert str(tmp_path) not in residue.stdout + residue.stderr


def test_other_key_backup_whose_stores_are_gone_is_clean(tmp_path: Path, home: Path) -> None:
    """With I-1: a backup under another key naming only removed files adds nothing."""

    vault = _vault(tmp_path)
    related, catalog = _register_outside(tmp_path, home, vault.root, "gone")
    registry = cascade.registry_path(vault.root)
    registry.rename(registry.with_name(_backup_name()))
    related.unlink()
    catalog.unlink()

    deleted, residue = _delete_and_residue(home, vault.root)
    assert deleted.stderr == "" and residue.returncode == 0, (deleted.stderr, residue.stdout)
    assert _other_key(json.loads(residue.stdout)) == []


# --- Audit g3-r5 M-1: a .tmp-* directory left by a killed build ----------------


@pytest.mark.parametrize("variant", ["unreadable", "lists-target"])
def test_other_key_temporary_build_names_itself_and_steps_that_work(
    tmp_path: Path, home: Path, variant: str
) -> None:
    """r5 said ``make it readable`` for a ``.tmp-*`` directory that is not a build
    (``parse_error``): there is nothing to make readable. The remedy now says to
    check that no build is running, then delete the directory it names."""

    vault = _vault(tmp_path)
    temporary = home / cascade.BM25S_DATA_DIR / BACKUP_KEY / ".tmp-k1ll3d"
    temporary.mkdir(parents=True)
    if variant == "lists-target":
        (temporary / "docs.json").write_text(json.dumps({"ids": [TARGET], "tenants": [""]}))
    else:
        (temporary / "docs.json").write_text("{not json")

    deleted, residue = _delete_and_residue(home, vault.root)
    assert "bm25s" in deleted.stderr, deleted.stderr
    assert residue.returncode == 1
    (check,) = _other_key(json.loads(residue.stdout))
    assert check["store"] == "bm25s" and check["residue"] is True, check
    if variant == "unreadable":
        assert (check["error"], check["reason"]) == ("unverified", "parse_error"), check
    assert check["detail"] == f"vault key {BACKUP_KEY}, bm25s temporary directory .tmp-k1ll3d"
    remedy = check["remedy"]
    assert "make it readable" not in remedy, remedy
    assert remedy.index("no bm25s build is running") < remedy.index("delete that directory")
    assert str(tmp_path) not in residue.stdout + residue.stderr

    # Following the remedy (no build running here): delete it, run residue again.
    shutil.rmtree(temporary)
    again = _memfw_cli(home, "forget", "residue", TARGET, "-r", str(vault.root))
    assert again.returncode == 0 and json.loads(again.stdout)["clean"] is True, again.stdout
