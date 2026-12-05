"""The request's repository and its accepted configuration name the same vault."""

import os

import pytest

from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.runtime import build_runtime
from memfw.runtime.runtime import Runtime


@pytest.mark.parametrize("same_config_inode", [False, True])
def test_native_get_keeps_the_accepted_root(tmp_path, monkeypatch, same_config_inode):
    a, b = [Repository(tmp_path / name) for name in ("a", "b")]
    for repo in (a, b):
        repo.init()
        repo.add("Fixture", repo.root.name, memory_id="fixture", privacy="public")
    if same_config_inode:
        b.config_path.unlink()
        os.link(a.config_path, b.config_path)
    link = tmp_path / "selected"
    link.symlink_to(a.root, target_is_directory=True)
    gateway = Gateway(link, clearance="public")
    read = gateway.runtime.vault_yaml_snapshot

    def rotate(*args, **kwargs):
        accepted = read(*args, **kwargs)
        replacement = tmp_path / "next"
        replacement.symlink_to(b.root, target_is_directory=True)
        replacement.replace(link)
        return accepted

    with monkeypatch.context() as patch:
        patch.setattr(gateway.runtime, "vault_yaml_snapshot", rotate)
        assert gateway.get("fixture")["body"] == "a"
    assert gateway.get("fixture")["body"] == "b"


@pytest.mark.parametrize("mode", ["fts", "two_stage", "hybrid"])
def test_search_does_not_initialize_a_new_vault_while_rebuilding(tmp_path, monkeypatch, mode):
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Calibrator", "Fixture", memory_id="fixture", privacy="public")
    runtime = build_runtime(repo.root, record_access=False)
    read = Runtime.vault_yaml_snapshot

    def withdraw(rt, *args, **kwargs):
        accepted = read(rt, *args, **kwargs)
        repo.config_path.unlink()
        return accepted

    assert not repo.index_path.exists()
    with monkeypatch.context() as patch:
        patch.setattr(Runtime, "vault_yaml_snapshot", withdraw)
        page = runtime.search("Calibrator", 2, mode=mode)
    assert [row["id"] for row in page["results"]] == ["fixture"]
    assert not repo.config_path.exists()
    with pytest.raises(ValueError, match="vault root does not exist"):
        runtime.search("Calibrator", 2, mode=mode)


@pytest.mark.parametrize("lane", ["lexical", "legacy", "hybrid", "vector"])
def test_failed_access_write_keeps_cold_hits(tmp_path, monkeypatch, lane):
    from memfw.core.models import Tier
    from memfw.index import MemoryIndex
    from memfw.memory_hybrid import MemoryHybridRetriever
    from memfw.notes import HashEmbeddingProvider
    from memfw.ports.vault_yaml_io import MAX_VAULT_YAML_BYTES

    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Fixture", "Public fixture", memory_id="fixture", privacy="public", tier=Tier.COLD)
    MemoryIndex(repo.index_path).rebuild(repo)
    embedder = HashEmbeddingProvider(8) if lane in {"hybrid", "vector"} else None
    runtime = build_runtime(repo.root, record_access=True, embedder=embedder)
    if lane == "legacy":

        def unavailable(self):
            raise OSError("synthetic missing notes index")

        monkeypatch.setattr(MemoryHybridRetriever, "_ensure_index", unavailable)
    accepted = runtime.vault_yaml_snapshot(repo.root)
    repo.config_path.write_bytes(b"#" * (MAX_VAULT_YAML_BYTES + 1))
    page = runtime.search(
        "Fixture",
        2,
        mode="vector" if lane == "vector" else "hybrid",
        repository=repo,
        vault_yaml=accepted,
    )
    assert [row["id"] for row in page["results"]] == ["fixture"]
    assert "access_not_recorded" in page["errors"]
    assert repo.get("fixture").tier == Tier.COLD
