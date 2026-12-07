"""Slice A round 6: cold-stub delete hash, sidecar symlinks, catalog pre-check."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import types
from pathlib import Path

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.content_tombstone import (
    SIDECAR_DIR,
    SIDECAR_NAME,
    TombstoneUnreadable,
    _delete_hashes_in_payload,
    _hashes_from_events,
    _hashes_from_sidecar,
    content_hash,
    is_tombstoned,
)
from memfw.core.models import EventKind, Tier
from memfw.core.repository import Repository

BODY = "Synthetic cold body alpha: the uploader retry budget was never armed."
OTHER = "Synthetic cold body beta: a different sentence about an unused cache key."
RUNNER = CliRunner()
VALID_HASH = "ab" * 32


@pytest.fixture(autouse=True)
def _no_external_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)


def _vault(tmp_path: Path) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    return repository


def _switch(repository: Repository, enabled: bool) -> None:
    config = repository.read_config()
    config["write"] = {"tombstone_check": enabled}
    repository.configure(config)


def _cold_stub(tmp_path: Path, body: str = BODY, memory_id: str = "cold1") -> Repository:
    repository = _vault(tmp_path)
    repository.add(
        "Synthetic cold",
        body,
        memory_id=memory_id,
        tier=Tier.COLD,
        privacy="public",
    )
    repository.cold_archive("arc-r6")
    stub = repository.get(memory_id)
    assert stub.is_stub
    assert stub.body == ""
    return repository


def _no_pending(repository: Repository) -> None:
    assert not (repository.root / ".pending.json").exists()
    assert not (repository.root / ".event-append.pending.json").exists()


def _delete(repository: Repository, memory_id: str):
    return RUNNER.invoke(
        app,
        ["delete", memory_id, "--apply", "--root", str(repository.root)],
    )


def _add(repository: Repository, title: str, body: str):
    return RUNNER.invoke(
        app,
        [
            "add",
            "--apply",
            "--root",
            str(repository.root),
            "--title",
            title,
            "--body",
            body,
        ],
    )


def _memory_path(repository: Repository, memory_id: str) -> Path:
    return repository.memories_dir / f"{memory_id}.md"


def test_cold_stub_delete_hashes_the_archived_body(tmp_path: Path) -> None:
    repository = _cold_stub(tmp_path)
    deleted = _delete(repository, "cold1")
    assert deleted.exit_code == 0, deleted.stdout + deleted.stderr
    events = [event for event in repository.events() if event.kind == EventKind.DELETE]
    assert events[-1].details["content_hash"] == content_hash(BODY)
    assert events[-1].details["content_hash"] != content_hash("")
    sidecar = repository.root / SIDECAR_DIR / SIDECAR_NAME
    line = json.loads(sidecar.read_text(encoding="utf-8").splitlines()[-1])
    assert line["hash"] == content_hash(BODY)
    refused = _add(repository, "Again", BODY)
    assert refused.exit_code == 1
    assert json.loads(refused.stdout) == {"error": "tombstoned", "status": "tombstoned"}
    accepted = _add(repository, "Different", OTHER)
    assert accepted.exit_code == 0, accepted.stdout + accepted.stderr
    assert any(item.body.strip() == OTHER for item in repository.list())


def test_corrupt_archive_delete_leaves_the_vault(tmp_path: Path) -> None:
    repository = _cold_stub(tmp_path)
    archive = next(repository.archives_dir.glob("*.tar.zst"))
    raw = bytearray(archive.read_bytes())
    raw[len(raw) // 2] ^= 0xFF
    archive.write_bytes(bytes(raw))
    events_before = repository.events_path.read_bytes()
    stub_before = _memory_path(repository, "cold1").read_bytes()
    archive_before = archive.read_bytes()
    deleted = _delete(repository, "cold1")
    assert deleted.exit_code != 0
    assert "Deleted" not in deleted.stdout
    assert repository.events_path.read_bytes() == events_before
    assert _memory_path(repository, "cold1").read_bytes() == stub_before
    assert archive.read_bytes() == archive_before
    _no_pending(repository)
    accepted = _add(repository, "Unrelated", OTHER)
    assert accepted.exit_code == 0, accepted.stdout + accepted.stderr


def test_sidecar_directory_symlink_does_not_receive_the_delete(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    document = repository.add("Synthetic", BODY, memory_id="live1", privacy="public")
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_bytes(b"outside-sentinel-v1")
    outside_sidecar = outside / SIDECAR_NAME
    outside_sidecar.write_bytes(b"outside-sidecar-v1\n")
    (repository.root / SIDECAR_DIR).symlink_to(outside, target_is_directory=True)
    events_before = repository.events_path.read_bytes()
    stub_before = _memory_path(repository, document.id).read_bytes()
    deleted = _delete(repository, document.id)
    assert deleted.exit_code != 0
    assert b"tombstone_unreadable" in (deleted.stdout + deleted.stderr).encode()
    assert sentinel.read_bytes() == b"outside-sentinel-v1"
    assert outside_sidecar.read_bytes() == b"outside-sidecar-v1\n"
    assert repository.events_path.read_bytes() == events_before
    assert _memory_path(repository, document.id).read_bytes() == stub_before
    _no_pending(repository)


def test_sidecar_file_symlink_does_not_receive_the_delete(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    document = repository.add("Synthetic", BODY, memory_id="live2", privacy="public")
    outside = tmp_path / "outside-sidecar.jsonl"
    outside.write_bytes(b"outside-sidecar-v1\n")
    directory = repository.root / SIDECAR_DIR
    directory.mkdir()
    (directory / SIDECAR_NAME).symlink_to(outside)
    events_before = repository.events_path.read_bytes()
    live_before = _memory_path(repository, document.id).read_bytes()
    deleted = _delete(repository, document.id)
    assert deleted.exit_code != 0
    assert b"tombstone_unreadable" in (deleted.stdout + deleted.stderr).encode()
    assert outside.read_bytes() == b"outside-sidecar-v1\n"
    assert repository.events_path.read_bytes() == events_before
    assert _memory_path(repository, document.id).read_bytes() == live_before
    _no_pending(repository)


def _catalog_db(tmp_path: Path) -> Path:
    path = tmp_path / "catalog.sqlite"
    sqlite3.connect(path).close()
    return path


def test_catalog_import_failure_aborts_before_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _vault(tmp_path)
    document = repository.add("Synthetic", BODY, memory_id="cat1", privacy="public")
    database = _catalog_db(tmp_path)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    monkeypatch.setitem(sys.modules, "memfw_catalog.store", None)
    events_before = repository.events_path.read_bytes()
    live_before = _memory_path(repository, document.id).read_bytes()
    db_before = database.read_bytes()
    deleted = _delete(repository, document.id)
    assert deleted.exit_code != 0
    assert repository.events_path.read_bytes() == events_before
    assert _memory_path(repository, document.id).read_bytes() == live_before
    assert database.read_bytes() == db_before
    _no_pending(repository)
    accepted = _add(repository, "Unrelated", OTHER)
    assert accepted.exit_code == 0, accepted.stdout + accepted.stderr


def test_catalog_without_writer_aborts_before_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _vault(tmp_path)
    document = repository.add("Synthetic", BODY, memory_id="cat2", privacy="public")
    database = _catalog_db(tmp_path)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    package = types.ModuleType("memfw_catalog")
    store = types.ModuleType("memfw_catalog.store")
    package.store = store
    monkeypatch.setitem(sys.modules, "memfw_catalog", package)
    monkeypatch.setitem(sys.modules, "memfw_catalog.store", store)
    events_before = repository.events_path.read_bytes()
    live_before = _memory_path(repository, document.id).read_bytes()
    deleted = _delete(repository, document.id)
    assert deleted.exit_code != 0
    assert b"tombstone_unreadable" in (deleted.stdout + deleted.stderr).encode()
    assert repository.events_path.read_bytes() == events_before
    assert _memory_path(repository, document.id).read_bytes() == live_before
    _no_pending(repository)


def test_catalog_writer_records_the_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _vault(tmp_path)
    document = repository.add("Synthetic", BODY, memory_id="cat3", privacy="public")
    database = _catalog_db(tmp_path)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    try:
        from memfw_catalog.store import ensure_tombstone_hashes
    except ImportError:
        package = types.ModuleType("memfw_catalog")
        store = types.ModuleType("memfw_catalog.store")

        def ensure_tombstone_hashes(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS tombstone_hashes (
                    hash TEXT PRIMARY KEY,
                    deleted_at TEXT NOT NULL,
                    event_id TEXT NOT NULL
                )
                """
            )

        store.ensure_tombstone_hashes = ensure_tombstone_hashes
        package.store = store
        monkeypatch.setitem(sys.modules, "memfw_catalog", package)
        monkeypatch.setitem(sys.modules, "memfw_catalog.store", store)
    else:
        assert callable(ensure_tombstone_hashes)
    deleted = _delete(repository, document.id)
    assert deleted.exit_code == 0, deleted.stdout + deleted.stderr
    _no_pending(repository)
    sidecar = repository.root / SIDECAR_DIR / SIDECAR_NAME
    assert content_hash(BODY) in sidecar.read_text(encoding="utf-8")
    events = [event for event in repository.events() if event.kind == EventKind.DELETE]
    assert events[-1].details["content_hash"] == content_hash(BODY)
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        rows = connection.execute("SELECT hash FROM tombstone_hashes").fetchall()
    finally:
        connection.close()
    assert rows == [(content_hash(BODY),)]


def test_missing_catalog_file_is_not_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _vault(tmp_path)
    document = repository.add("Synthetic", BODY, memory_id="cat4", privacy="public")
    missing = tmp_path / "absent.sqlite"
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(missing))
    deleted = _delete(repository, document.id)
    assert deleted.exit_code == 0, deleted.stdout + deleted.stderr
    assert not missing.exists()


def test_unwritable_catalog_aborts_before_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _vault(tmp_path)
    document = repository.add("Synthetic", BODY, memory_id="cat5", privacy="public")
    database = _catalog_db(tmp_path)
    os.chmod(database, 0o444)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    events_before = repository.events_path.read_bytes()
    try:
        deleted = _delete(repository, document.id)
        assert deleted.exit_code != 0
        assert repository.events_path.read_bytes() == events_before
        assert _memory_path(repository, document.id).is_file()
        _no_pending(repository)
    finally:
        os.chmod(database, 0o644)


def test_non_hex_content_hash_stores_nothing(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    line = json.dumps(
        {"kind": "delete", "details": {"content_hash": "gg" * 32}},
        sort_keys=True,
    )
    with repository.events_path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    refused = _add(repository, "Blocked", OTHER)
    combined = refused.stdout + refused.stderr
    assert refused.exit_code == 1
    assert json.loads(refused.stdout) == {
        "error": "tombstone_unreadable",
        "status": "tombstone_unreadable",
    }
    assert OTHER not in combined
    assert list(repository.memories_dir.glob("*.md")) == []


def test_legacy_delete_without_content_hash_allows_unrelated_text(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    _switch(repository, False)
    document = repository.add("Synthetic", BODY, memory_id="legacy1", privacy="public")
    repository.delete(document.id)
    deleted = [event for event in repository.events() if event.kind == EventKind.DELETE]
    assert "content_hash" not in deleted[-1].details
    _switch(repository, True)
    assert is_tombstoned(repository.root, OTHER) is False
    accepted = _add(repository, "Unrelated", OTHER)
    assert accepted.exit_code == 0, accepted.stdout + accepted.stderr
    assert any(item.body.strip() == OTHER for item in repository.list())


def test_hash_shape_readers(tmp_path: Path) -> None:
    root = tmp_path / "shape"
    root.mkdir()
    events = root / "events.jsonl"
    events.write_text(
        json.dumps({"kind": "delete", "details": {"operation": "delete"}}) + "\n",
        encoding="utf-8",
    )
    assert _hashes_from_events(root) == set()
    events.write_text(
        json.dumps({"kind": "delete", "details": {"content_hash": VALID_HASH}}) + "\n",
        encoding="utf-8",
    )
    assert _hashes_from_events(root) == {VALID_HASH}
    for bad in ("", "gg" * 32, "AB" * 32, None, 12):
        events.write_text(
            json.dumps({"kind": "delete", "details": {"content_hash": bad}}) + "\n",
            encoding="utf-8",
        )
        with pytest.raises(TombstoneUnreadable):
            _hashes_from_events(root)
    wrapped = json.dumps({"kind": "delete", "details": {"operation": "delete"}}) + "\n"
    assert _delete_hashes_in_payload(wrapped.encode()) == set()
    bad_wrapped = json.dumps({"kind": "delete", "details": {"content_hash": "nope"}}) + "\n"
    with pytest.raises(TombstoneUnreadable):
        _delete_hashes_in_payload(bad_wrapped.encode())
    sidecar_dir = root / SIDECAR_DIR
    sidecar_dir.mkdir()
    sidecar = sidecar_dir / SIDECAR_NAME
    sidecar.write_text(
        json.dumps({"hash": VALID_HASH, "event_id": "e", "memory_id": "m"}) + "\n",
        encoding="utf-8",
    )
    assert _hashes_from_sidecar(root) == {VALID_HASH}
    sidecar.write_text(
        json.dumps({"hash": "not-hex", "event_id": "e", "memory_id": "m"}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(TombstoneUnreadable):
        _hashes_from_sidecar(root)


def test_non_hex_sidecar_hash_stores_nothing(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    sidecar = repository.root / SIDECAR_DIR / SIDECAR_NAME
    sidecar.parent.mkdir()
    sidecar.write_text(
        json.dumps({"hash": "not-hex", "event_id": "e", "memory_id": "m"}) + "\n",
        encoding="utf-8",
    )
    refused = _add(repository, "Blocked", OTHER)
    assert refused.exit_code == 1
    assert json.loads(refused.stdout) == {
        "error": "tombstone_unreadable",
        "status": "tombstone_unreadable",
    }
    assert list(repository.memories_dir.glob("*.md")) == []


def test_switch_off_skips_sidecar_and_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _vault(tmp_path)
    _switch(repository, False)
    document = repository.add("Synthetic", BODY, memory_id="off1", privacy="public")
    database = _catalog_db(tmp_path)
    os.chmod(database, 0o444)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    monkeypatch.setitem(sys.modules, "memfw_catalog.store", None)
    sidecar = repository.root / SIDECAR_DIR / SIDECAR_NAME
    sidecar.parent.mkdir()
    sidecar.write_bytes(b"{not-json\n")
    try:
        deleted = _delete(repository, document.id)
        assert deleted.exit_code == 0, deleted.stdout + deleted.stderr
        assert sidecar.read_bytes() == b"{not-json\n"
        events = [event for event in repository.events() if event.kind == EventKind.DELETE]
        assert "content_hash" not in events[-1].details
        assert not _memory_path(repository, document.id).exists()
        _no_pending(repository)
    finally:
        os.chmod(database, 0o644)


def test_forget_hard_apply_does_not_delete_a_cold_stub(tmp_path: Path) -> None:
    """``forget run --action hard --apply`` defaults to scope hot and leaves cold stubs."""

    repository = _cold_stub(tmp_path)
    stub_before = _memory_path(repository, "cold1").read_bytes()
    result = RUNNER.invoke(
        app,
        [
            "forget",
            "run",
            "--policy",
            "fifo",
            "--action",
            "hard",
            "--apply",
            "--root",
            str(repository.root),
        ],
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert _memory_path(repository, "cold1").read_bytes() == stub_before
    assert repository.get("cold1").is_stub
    assert not any(
        event.kind == EventKind.DELETE and event.memory_id == "cold1"
        for event in repository.events()
    )
    assert is_tombstoned(repository.root, BODY) is False
