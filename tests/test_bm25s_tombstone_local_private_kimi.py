"""Regression tests for bm25s catalog tombstones and local-private clearance."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for source in (
    ROOT / "packages" / "adapters" / "memfw-adapter-bm25s" / "src",
    ROOT / "packages" / "memfw-catalog-contract" / "src",
):
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))

import memfw_catalog_contract as catalog  # noqa: E402
from memfw_adapter_bm25s import store  # noqa: E402

from memfw.ports.reference._vault import MemoryFile  # noqa: E402

ENV = "MEMFW_CATALOG_ADMIT_BM25S"
DATABASE = "MEMFW_CATALOG_DB"


@pytest.fixture(autouse=True)
def _isolated_catalog_and_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(DATABASE, raising=False)
    monkeypatch.setattr(store, "tokenize", lambda text: text.split())
    monkeypatch.setattr(store, "hashed", lambda tokens: [f"hash:{token}" for token in tokens])


def memory(memory_id: str, **front: object) -> MemoryFile:
    values: dict[str, object] = {
        "title": f"title {memory_id}",
        "tenant": "tenant-a",
        "privacy": "public",
        "lifecycle": "active",
        "join_status": "ok",
    }
    values.update(front)
    return MemoryFile(
        memory_id=memory_id,
        raw=f"raw {memory_id}".encode(),
        front=values,
        body=f"body {memory_id}",
    )


def write_tombstones(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE tombstones (ref TEXT, reason TEXT, time TEXT, "
            "PRIMARY KEY (ref, time, reason))"
        )
        connection.executemany(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            [
                ("mem:gone", "deleted", "2026-01-01T00:00:00Z"),
                ("mem:gone", "forgotten", "2026-02-01T00:00:00Z"),
            ],
        )


def test_active_tombstone_is_read_only_and_injected_before_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "catalog.sqlite3"
    write_tombstones(database)
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(DATABASE, str(database))
    monkeypatch.setattr(
        store,
        "iter_memories",
        lambda _vault: iter([("alive", memory("alive")), ("gone", memory("gone"))]),
    )
    seen: dict[str, catalog.ObjectRecord] = {}
    original_admit = catalog.admit

    def admit_spy(obj: catalog.ObjectRecord, profile: catalog.AdmissionProfile) -> catalog.Verdict:
        assert profile.off_host is True
        seen[str(obj.ref)] = obj
        return original_admit(obj, profile)

    monkeypatch.setattr(catalog, "admit", admit_spy)
    before = database.stat().st_mtime_ns

    result = store.read_corpus(tmp_path, frozenset({"public", "shared"}))

    assert database.stat().st_mtime_ns == before
    assert result.ids == ("alive",)
    assert result.skipped == {"unreadable": 0, "privacy": 0, "tombstone": 1}
    assert seen["mem:gone"].tombstone is not None
    assert seen["mem:gone"].tombstone.reason == "forgotten"
    assert seen["mem:gone"].tombstone.time.isoformat() == "2026-02-01T00:00:00+00:00"


def test_catalog_read_failure_closes_before_reading_source_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(DATABASE, str(tmp_path / "missing.sqlite3"))

    def source_must_not_be_read(_vault: Path) -> object:
        raise AssertionError("source files must not be read after a catalog failure")

    monkeypatch.setattr(store, "iter_memories", source_must_not_be_read)

    with pytest.raises(ValueError, match="cannot read catalog tombstones"):
        store.read_corpus(tmp_path, frozenset({"public", "shared"}))


def test_local_private_clearance_does_not_weaken_off_host_or_unknown_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setattr(store, "legacy_privacy", lambda _vault: "local-private")
    legacy_private = memory("legacy-private")
    del legacy_private.front["privacy"]
    participants = [
        ("public", memory("public")),
        ("explicit-private", memory("explicit-private", privacy="local-private")),
        ("legacy-private", legacy_private),
        ("tag-private", memory("tag-private", tags=["privacy:local-private"])),
        ("sensitivity-private", memory("sensitivity-private", sensitivity="private")),
        ("unknown", memory("unknown", privacy="unknown")),
        ("unknown-tag", memory("unknown-tag", tags=["privacy:not-a-level"])),
        ("unknown-empty", memory("unknown-empty", privacy="")),
    ]
    monkeypatch.setattr(store, "iter_memories", lambda _vault: iter(participants))
    profiles: list[catalog.AdmissionProfile] = []
    original_admit = catalog.admit

    def admit_spy(obj: catalog.ObjectRecord, profile: catalog.AdmissionProfile) -> catalog.Verdict:
        profiles.append(profile)
        return original_admit(obj, profile)

    monkeypatch.setattr(catalog, "admit", admit_spy)

    result = store.read_corpus(
        Path("synthetic-vault"),
        frozenset({"public", "shared", "local-private", "unknown"}),
    )

    assert result.ids == ("public",)
    assert result.skipped == {"unreadable": 0, "privacy": 7}
    assert profiles and all(profile.off_host is True for profile in profiles)


def test_default_off_does_not_read_catalog_or_change_legacy_clearance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(DATABASE, str(tmp_path / "missing.sqlite3"))
    monkeypatch.setattr(store, "legacy_privacy", lambda _vault: "local-private")
    monkeypatch.setattr(
        store,
        "iter_memories",
        lambda _vault: iter(
            [("public", memory("public")), ("private", memory("private", privacy="local-private"))]
        ),
    )

    result = store.read_corpus(tmp_path, frozenset({"public", "shared", "local-private"}))

    assert result.ids == ("public", "private")
    assert result.skipped == {"unreadable": 0, "privacy": 0}
