"""Cache invalidation and fail-closed tests for bm25s catalog tombstones."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.ports import RecallBudget

ROOT = Path(__file__).resolve().parents[1]
for source in (
    ROOT / "packages" / "adapters" / "memfw-adapter-bm25s" / "src",
    ROOT / "packages" / "memfw-catalog-contract" / "src",
):
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))

pytest.importorskip("bm25s")
pytest.importorskip("jieba")

from memfw_adapter_bm25s import BM25S_VERSION, Bm25sProvider, factory, store  # noqa: E402

ENV = "MEMFW_CATALOG_ADMIT_BM25S"
DATABASE = "MEMFW_CATALOG_DB"


@pytest.fixture(autouse=True)
def _isolated_catalog_and_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(DATABASE, raising=False)
    # These tests exercise the projection cache, not catalog registration.
    monkeypatch.setattr(store, "_projection_registration", lambda _built: None)


def _vault(tmp_path: Path) -> Path:
    repository = Repository(tmp_path / "vault")
    repository.init()
    config = repository.root / "vault.yaml"
    config.write_text(
        config.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    repository.add("Alive", "living quokka notes", memory_id="alive")
    repository.add("Gone", "deleted wombat notes", memory_id="gone")
    return repository.root


def _catalog(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE tombstones (ref TEXT, reason TEXT, time TEXT, "
            "PRIMARY KEY (ref, time, reason))"
        )


def _tombstone(path: Path, ref: str = "mem:gone") -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            (ref, "deleted", "2026-11-23T00:00:00Z"),
        )


def _provider(root: Path, tmp_path: Path) -> Bm25sProvider:
    return factory({"vault": str(root), "data_dir": str(tmp_path / "index")})


def _read_spy(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    original = store.read_corpus

    def counted(*args: Any, **kwargs: Any) -> store.Corpus:
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "read_corpus", counted)
    return calls


def test_new_tombstone_invalidates_same_process_memory_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    _catalog(database)
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(DATABASE, str(database))
    provider = _provider(root, tmp_path)
    first = provider.refresh()
    assert first.ids == ("alive", "gone")
    calls = _read_spy(monkeypatch)

    _tombstone(database)
    second = provider.refresh()

    assert second.ids == ("alive",)
    assert second.skipped["tombstone"] == 1
    assert second.fingerprint != first.fingerprint
    assert calls == [1]


def test_new_tombstone_invalidates_disk_cache_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    _catalog(database)
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(DATABASE, str(database))
    first = _provider(root, tmp_path).refresh()
    old_build = _provider(root, tmp_path).index_dir() / f"idx-{first.fingerprint}"
    assert (old_build / store.MANIFEST).is_file()
    calls = _read_spy(monkeypatch)

    _tombstone(database)
    restarted = _provider(root, tmp_path)
    second = restarted.refresh()

    assert second.ids == ("alive",)
    assert second.fingerprint != first.fingerprint
    assert calls == [1]
    assert not old_build.exists()
    assert (restarted.index_dir() / f"idx-{second.fingerprint}" / store.MANIFEST).is_file()


def test_admission_switch_invalidates_cache_and_off_fingerprint_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    _catalog(database)
    monkeypatch.setenv(DATABASE, str(database))
    provider = _provider(root, tmp_path)
    legacy_fingerprint = store.fingerprint(
        root,
        settings=[
            BM25S_VERSION,
            repr(provider.settings.k1),
            repr(provider.settings.b),
            ",".join(sorted(provider.settings.clearance)),
        ],
    )
    disabled = provider.refresh()
    assert disabled.fingerprint == legacy_fingerprint
    calls = _read_spy(monkeypatch)

    monkeypatch.setenv(ENV, "1")
    enabled = provider.refresh()
    assert enabled.fingerprint != legacy_fingerprint
    assert calls == [1]

    monkeypatch.delenv(ENV)
    disabled_again = provider.refresh()
    assert disabled_again.fingerprint == legacy_fingerprint
    assert calls == [1, 1]


def test_default_off_does_not_read_even_a_corrupt_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    database.write_bytes(b"not a sqlite database")
    monkeypatch.setenv(DATABASE, str(database))
    provider = _provider(root, tmp_path)

    built = provider.refresh()

    assert built.ids == ("alive", "gone")
    assert built.fingerprint == store.fingerprint(
        root,
        settings=[
            BM25S_VERSION,
            repr(provider.settings.k1),
            repr(provider.settings.b),
            ",".join(sorted(provider.settings.clearance)),
        ],
    )


@pytest.mark.parametrize("restart", [False, True], ids=["memory-cache", "disk-cache"])
@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_catalog_failure_closes_before_either_cache_hit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    restart: bool,
    damage: str,
) -> None:
    root = _vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    _catalog(database)
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(DATABASE, str(database))
    provider = _provider(root, tmp_path)
    provider.refresh()
    if restart:
        provider = _provider(root, tmp_path)

    def cache_must_not_run(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("catalog failure must precede cache access and corpus rebuild")

    monkeypatch.setattr(store, "load", cache_must_not_run)
    monkeypatch.setattr(store, "read_corpus", cache_must_not_run)
    if damage == "missing":
        database.unlink()
    else:
        database.write_bytes(b"not a sqlite database")

    with pytest.raises(ValueError, match="cannot read catalog tombstones"):
        provider.refresh()


def test_tombstone_committed_after_corpus_read_retries_before_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    _catalog(database)
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(DATABASE, str(database))
    provider = _provider(root, tmp_path)
    original = store.read_corpus
    calls: list[int] = []

    def corpus_then_withdraw(*args: Any, **kwargs: Any) -> store.Corpus:
        corpus = original(*args, **kwargs)
        calls.append(1)
        if len(calls) == 1:
            _tombstone(database)
        return corpus

    monkeypatch.setattr(store, "read_corpus", corpus_then_withdraw)
    withdrawn = provider.search(
        "deleted wombat",
        limit=10,
        budget=RecallBudget(timeout_seconds=5),
        tenant="",
        as_of=None,
    )

    assert [candidate.ref for candidate in withdrawn] == []
    assert calls == [1, 1]
    built = provider.refresh()
    assert built.ids == ("alive",)
    assert built.skipped["tombstone"] == 1
    assert built.fingerprint
    assert (provider.index_dir() / f"idx-{built.fingerprint}" / store.MANIFEST).is_file()
    remaining = provider.search(
        "living quokka",
        limit=10,
        budget=RecallBudget(timeout_seconds=5),
        tenant="",
        as_of=None,
    )
    assert [candidate.ref for candidate in remaining] == ["alive"]
    assert calls == [1, 1]


def test_continuous_changes_retry_once_and_fail_closed_without_saving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    _catalog(database)
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(DATABASE, str(database))
    provider = _provider(root, tmp_path)
    original = store.read_corpus
    calls: list[int] = []

    def corpus_then_withdraw(*args: Any, **kwargs: Any) -> store.Corpus:
        corpus = original(*args, **kwargs)
        calls.append(1)
        _tombstone(database, ref="mem:gone" if len(calls) == 1 else "mem:alive")
        return corpus

    monkeypatch.setattr(store, "read_corpus", corpus_then_withdraw)
    candidates = provider.search(
        "living quokka",
        limit=10,
        budget=RecallBudget(timeout_seconds=5),
        tenant="",
        as_of=None,
    )

    assert candidates == []
    assert calls == [1, 1]
    assert provider._built is not None
    assert provider._built.fingerprint == ""
    assert provider._built.ids == ()
    assert not provider.index_dir().exists()


def test_default_off_change_after_corpus_read_keeps_legacy_result_unsaved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path)
    provider = _provider(root, tmp_path)
    original = store.read_corpus
    calls: list[int] = []

    def corpus_then_change(*args: Any, **kwargs: Any) -> store.Corpus:
        corpus = original(*args, **kwargs)
        calls.append(1)
        memory = root / "memories" / "gone.md"
        memory.write_text(
            memory.read_text(encoding="utf-8") + "\nchanged after corpus read\n",
            encoding="utf-8",
        )
        return corpus

    monkeypatch.setattr(store, "read_corpus", corpus_then_change)

    built = provider.refresh()

    assert built.ids == ("alive", "gone")
    assert built.model is not None
    assert built.fingerprint == ""
    assert calls == [1]
    assert not provider.index_dir().exists()
