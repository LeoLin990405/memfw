"""Exercise real disk generations and the production cascade reader."""

from __future__ import annotations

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
