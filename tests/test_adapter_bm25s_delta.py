"""Exercise real disk generations and the production cascade reader."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from memfw.core.repository import Repository
from memfw.ports import RecallBudget
from memfw.storage import cascade

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "packages/adapters/memfw-adapter-bm25s/src")
)
bm25s = pytest.importorskip("bm25s")
pytest.importorskip("jieba")
from memfw_adapter_bm25s import Bm25sProvider, factory, store  # noqa: E402


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "vault"
    Repository(root).init()
    write(root, "one", "firstword")
    return root


def write(root: Path, ref: str, text: str, owner: str = "a", privacy: str = "public") -> None:
    path = root / "memories" / f"{ref}.md"
    path.write_text(f"---\nid: {ref}\ntenant: {owner}\nprivacy: {privacy}\n---\n{text}\n")


def hits(provider: Bm25sProvider, query: str, tenant: str = "a") -> list[str]:
    return [
        item.ref
        for item in provider.search(
            query, tenant=tenant, budget=RecallBudget(), limit=10, as_of=None
        )
    ]


def test_overlay_reuse_mask_reload_and_purge(vault: Path) -> None:
    provider = factory({"vault": vault})
    assert hits(provider, "firstword") == ["one"]
    inode = next(provider.index_dir().glob("idx-*/data.csc.index.npy")).stat().st_ino
    with patch.object(store, "build", wraps=store.build) as build:
        write(vault, "two", "secondword")
        assert hits(provider, "secondword") == ["two"]
        write(vault, "one", "replacement", "b")
        assert hits(provider, "firstword") == []
        assert hits(provider, "replacement") == []
        assert hits(factory({"vault": vault}), "replacement", "b") == ["one"]
        (vault / "memories/one.md").unlink()
        assert hits(provider, "replacement", "b") == []
        assert hits(provider, "firstword") == []
        assert provider.status()["documents"] == 1
        assert build.call_count == 0
    (directory,) = cascade.bm25s_builds(vault)
    assert (directory / "data.csc.index.npy").stat().st_ino == inode
    assert b"secondword" not in (directory / "delta.json").read_bytes()
    assert cascade.bm25s_build_listing(directory, "one")
    assert cascade.bm25s_build_listing(directory, "two")
    assert cascade.purge_bm25s(vault, "two") == 1
    assert not directory.exists()


def test_compact(vault: Path) -> None:
    provider = factory({"vault": vault, "delta_threshold": 1})
    provider.refresh()
    with patch.object(store, "build", wraps=store.build) as build:
        write(vault, "two", "secondword")
        assert hits(provider, "secondword") == ["two"]
        assert build.call_count == 0
        (vault / "memories/one.md").unlink()
        assert hits(provider, "firstword") == []
        assert build.call_count == 1
        assert not list(provider.index_dir().glob("idx-*/delta.json"))
        assert hits(provider, "secondword") == ["two"]


@pytest.mark.parametrize("option", ["mmap", "include_cards", "include_wiki", "delta_threshold"])
def test_settings(vault: Path, option: str) -> None:
    with pytest.raises(ValueError, match=option):
        factory({"vault": vault, option: "false"})


@pytest.mark.parametrize("mode,fail", [(True, False), (True, True), (False, False)])
def test_load(vault: Path, mode: bool, fail: bool) -> None:
    import numpy as np

    factory({"vault": vault}).refresh()
    original = bm25s.BM25.load

    def load(path, *, mmap, show_progress):
        if mmap and fail:
            raise OSError("mmap unavailable")
        return original(path, mmap=mmap, show_progress=show_progress)

    with patch.object(bm25s.BM25, "load", side_effect=load) as reader:
        provider = factory({"vault": vault, "mmap": mode})
        assert hits(provider, "firstword") == ["one"]
        assert [c.kwargs["mmap"] for c in reader.call_args_list] == (
            [True, False] if fail else [mode]
        )
        assert isinstance(provider.refresh().model.scores["data"], np.memmap) == (mode and not fail)


def test_revoke_and_isolate(vault: Path) -> None:
    provider = factory({"vault": vault})
    provider.refresh()
    write(vault, "one", "firstword", privacy="local-private")
    write(vault, "two", "firstword", privacy="unknown")
    write(vault, "three", "firstword", owner="b")
    assert hits(provider, "firstword") == []
    assert hits(provider, "firstword", "b") == ["three"]
    assert hits(factory({"vault": vault}), "firstword") == []
    elevated = factory({"vault": vault, "clearance": "local-private,public"})
    assert hits(elevated, "firstword") == ["one"]
    assert hits(factory({"vault": vault}), "firstword") == []


def test_paths_approval_and_source_revocation(vault: Path) -> None:
    cards = vault / "knowledge/cards"
    cards.mkdir(parents=True, exist_ok=True)
    wiki = vault / "wiki"
    wiki.mkdir(exist_ok=True)
    (cards / "one.md").write_text("---\nsource_refs: [one]\n---\ncardneedle")
    (cards / "bad.md").write_text("---\nsource_refs: [one, missing]\n---\ncardneedle")
    page = wiki / "topic.md"
    page.write_text("---\nstatus: draft\ntenant: a\nprivacy: shared\n---\nwikineedle")
    assert hits(factory({"vault": vault}), "cardneedle") == []
    provider = factory({"vault": vault, "include_cards": True, "include_wiki": True})
    assert hits(provider, "cardneedle") == ["knowledge/cards/one.md"]
    assert hits(provider, "cardneedle", "b") == []
    assert hits(provider, "wikineedle") == []
    page.write_text(page.read_text().replace("draft", "approved"))
    assert hits(provider, "wikineedle") == ["wiki/topic.md"]
    assert hits(provider, "wikineedle", "b") == []
    page.write_text(page.read_text().replace("shared", "unknown"))
    write(vault, "one", "firstword", privacy="local-private")
    assert hits(provider, "wikineedle") == []
    assert hits(provider, "cardneedle") == []


def test_residue_and_cascade_for_delta_only_id(vault: Path) -> None:
    from memfw.curation.residue import projection_residue

    provider = factory({"vault": vault})
    provider.refresh()
    write(vault, "added", "overlay")
    assert hits(provider, "overlay") == ["added"]
    (vault / "memories/added.md").unlink()
    report = projection_residue(vault, "added")
    assert any(row["store"] == "bm25s" and row["residue"] for row in report["checks"])
    cascade.cascade_delete(vault, "added")
    assert not cascade.bm25s_builds(vault)
    assert hits(provider, "overlay") == []


def test_empty_baseline_and_broken_delta(vault: Path) -> None:
    (vault / "memories/one.md").unlink()
    provider = factory({"vault": vault})
    assert provider.refresh().ids == ()
    write(vault, "two", "secondword")
    with patch.object(store, "build", wraps=store.build) as build:
        assert hits(provider, "secondword") == ["two"]
        assert build.call_count == 0
    delta = next(provider.index_dir().glob("idx-*/delta.json"))
    delta.write_bytes(b"{}")
    assert hits(factory({"vault": vault}), "secondword") == ["two"]
    assert not delta.exists()
    with patch.object(store, "build", wraps=store.build) as build:
        assert hits(factory({"vault": vault}), "secondword") == ["two"]
        assert build.call_count == 0


def test_sync_and_inventory_full_and_delta(vault: Path) -> None:
    provider = factory({"vault": vault})
    real_sync = os.fsync
    synced = set()

    def track(fd: int) -> None:
        info = os.fstat(fd)
        synced.add(info.st_ino)
        if stat.S_ISDIR(info.st_mode):
            raise OSError("directory sync unsupported")
        real_sync(fd)

    for delta in (False, True):
        if delta:
            write(vault, "one", "replacement")
        synced.clear()
        with patch.object(os, "fsync", track):
            built = provider.refresh()
        generation = provider.index_dir() / f"idx-{built.fingerprint}"
        assert (generation / "delta.json").exists() == delta
        files = list(generation.glob("*.index.*"))
        assert files and all(p.stat().st_ino in synced for p in files)
        assert generation.stat().st_ino in synced
        assert generation.parent.stat().st_ino in synced
        manifest = json.loads((generation / store.MANIFEST).read_text())
        assert manifest["model_files"] == {
            p.name: {"size": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
            for p in files
        }
        docs = json.loads((generation / store.DOCS).read_text())
        assert set(docs) == {"ids", "tenants", "signatures"}
        assert docs["ids"] == ["one"]


@pytest.mark.parametrize("damage", ["missing", "size", "sha256", "model_files", "omitted"])
def test_integrity_before_loader(vault: Path, damage: str) -> None:
    provider = factory({"vault": vault})
    built = provider.refresh()
    directory = provider.index_dir()
    generation = directory / f"idx-{built.fingerprint}"
    path = generation / "data.csc.index.npy"
    if damage == "missing":
        path.unlink()
    elif damage == "size":
        path.write_bytes(path.read_bytes()[:-1])
    elif damage == "sha256":
        data = path.read_bytes()
        path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    else:
        manifest = generation / store.MANIFEST
        payload = json.loads(manifest.read_text())
        if damage == "omitted":
            del payload["model_files"][path.name]
        else:
            del payload["model_files"]
        manifest.write_text(json.dumps(payload))
    with patch.object(bm25s.BM25, "load") as loader:
        for mmap in (True, False):
            reason = "missing" if damage == "omitted" else damage
            with pytest.raises(store.ModelIntegrityError, match=reason):
                store.load(directory, built.fingerprint, mmap=mmap)
        loader.assert_not_called()
    store.save(built, directory, bm25s_version=bm25s.__version__)
    assert store.load(directory, built.fingerprint) is not None


def test_legacy_without_inventory_uses_eager_load(vault: Path) -> None:
    provider = factory({"vault": vault})
    fingerprint = provider.refresh().fingerprint
    directory = provider.index_dir()
    path = directory / f"idx-{fingerprint}" / store.MANIFEST
    manifest = json.loads(path.read_text())
    del manifest["model_files"]
    manifest["format"] = 3
    path.write_text(json.dumps(manifest))
    with patch.object(bm25s.BM25, "load", wraps=bm25s.BM25.load) as loader:
        assert store.load(directory, fingerprint, mmap=True) is not None
        assert loader.call_args.kwargs["mmap"] is False


def test_legacy_truncated_file_returns_none_without_mmap(vault: Path) -> None:
    provider = factory({"vault": vault})
    fingerprint = provider.refresh().fingerprint
    directory = provider.index_dir()
    generation = directory / f"idx-{fingerprint}"
    manifest_path = generation / store.MANIFEST
    manifest = json.loads(manifest_path.read_text())
    del manifest["model_files"]
    manifest["format"] = 3
    manifest_path.write_text(json.dumps(manifest))
    matrix = generation / "data.csc.index.npy"
    matrix.write_bytes(matrix.read_bytes()[:8])
    with patch.object(bm25s.BM25, "load", wraps=bm25s.BM25.load) as loader:
        assert store.load(directory, fingerprint, mmap=True) is None
        assert loader.call_count == 1
        assert loader.call_args.kwargs["mmap"] is False
    # Provider search recovers cleanly and republishes a verified format-4 generation.
    recovered = factory({"vault": vault})
    assert hits(recovered, "firstword") == ["one"]
    rebuilt_manifest = json.loads((generation / store.MANIFEST).read_text())
    assert rebuilt_manifest["format"] == store.INDEX_FORMAT
    assert "model_files" in rebuilt_manifest


def test_provider_quarantines_and_rebuilds_corrupted_generation(vault: Path) -> None:
    provider = factory({"vault": vault})
    fingerprint = provider.refresh().fingerprint
    directory = provider.index_dir()
    generation = directory / f"idx-{fingerprint}"
    matrix = generation / "data.csc.index.npy"
    matrix.write_bytes(matrix.read_bytes()[:-1])
    with patch.object(bm25s.BM25, "load", wraps=bm25s.BM25.load) as loader:
        fresh = factory({"vault": vault})
        assert hits(fresh, "firstword") == ["one"]
        # Integrity check rejected the truncated generation before bm25s.BM25.load could mmap it.
        loader.assert_not_called()
    assert fresh.status()["documents"] == 1
    assert store.load(directory, fingerprint, mmap=True) is not None


def test_newest_matching_base(vault: Path) -> None:
    provider = factory({"vault": vault})
    original = provider.index_dir() / f"idx-{provider.refresh().fingerprint}"
    candidates = []
    for i, name in enumerate(("old", "new", "other", "broken")):
        candidate = shutil.copytree(original, original.with_name(f"idx-{name}"))
        manifest = candidate / store.MANIFEST
        payload = json.loads(manifest.read_text())
        payload["fingerprint"] = name
        if name == "other":
            payload["scope"] = "different"
        if name == "broken":
            (candidate / "data.csc.index.npy").unlink()
        manifest.write_text(json.dumps(payload))
        os.utime(candidate, ns=(0, 1_700_000_000_000_000_000 + i * 100_000_000))
        candidates.append(candidate)
    shutil.rmtree(original)
    write(vault, "two", "secondword")
    glob = Path.glob

    def ordered(path: Path, pattern: str):
        if path == provider.index_dir() and pattern == "idx-*":
            return iter(candidates)
        return glob(path, pattern)

    with patch.object(Path, "glob", ordered):
        assert provider.refresh().source == candidates[1]


def test_model_sync_failure_aborts_publication(vault: Path) -> None:
    provider = factory({"vault": vault})
    real_sync = os.fsync

    def fail_matrix_sync(fd: int) -> None:
        inode = os.fstat(fd).st_ino
        if any(p.stat().st_ino == inode for p in provider.index_dir().glob(".tmp-*/*.index.*")):
            raise OSError("matrix sync failed")
        real_sync(fd)

    with patch.object(os, "fsync", fail_matrix_sync), pytest.raises(OSError, match="matrix sync"):
        provider.refresh()
    assert not list(provider.index_dir().glob("idx-*"))
    assert not list(provider.index_dir().glob(".tmp-*"))
