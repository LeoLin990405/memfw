"""Record access on Markdown-only vaults, preserving journals with committed state."""

import os
import shutil
from pathlib import Path

import pytest

from memfw.core.errors import IntegrityError
from memfw.core.models import EventKind
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.runtime import build_runtime


@pytest.mark.parametrize("mode", ["hybrid", "two_stage", "fts"])
@pytest.mark.parametrize("index_state", ["missing", "stale", "current"])
@pytest.mark.parametrize("withdraw_config", [False, True])
def test_accepted_search_preserves_legacy_journal_behavior(
    tmp_path: Path, withdraw_config: bool, monkeypatch: pytest.MonkeyPatch,
    mode: str, index_state: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    source = Repository(tmp_path / "source")
    source.init()
    source.add("Fixture", "Calibration", memory_id="fixture", privacy="public")
    legacy = Repository(tmp_path / "legacy")
    legacy.root.mkdir()
    shutil.copyfile(source.config_path, legacy.config_path)
    shutil.copytree(source.memories_dir, legacy.memories_dir)
    if index_state != "missing":
        MemoryIndex(legacy.index_path).rebuild(legacy)
        if index_state == "stale":
            os.utime(legacy.index_path, times=(1, 1))
    runtime = build_runtime(legacy.root, clearance=frozenset({"public"}), record_access=True)
    accepted = runtime.vault_yaml_snapshot()
    if withdraw_config:
        legacy.config_path.unlink()

    page = runtime.search("Calibration", 10, mode=mode, repository=legacy, vault_yaml=accepted)

    assert [row["id"] for row in page["results"]] == ["fixture"]
    # Index preparation creates the business layout only on a rebuild. Hybrid
    # also prepares its own access journal on a warm memory index.
    journal = mode == "hybrid" or index_state != "current"
    assert legacy.events_path.exists() is journal
    expected = [(EventKind.MEMORY_ACCESS, "fixture")] if journal and mode != "fts" else []
    assert [(event.kind, event.memory_id) for event in legacy.events()] == expected
    expects_warning = mode == "two_stage" and not journal
    assert ("access_not_recorded" in page["errors"]) is expects_warning
    assert legacy.config_path.exists() is not withdraw_config


@pytest.mark.parametrize("missing", [True, False])
@pytest.mark.parametrize("mode", ["hybrid", "fts", "two_stage"])
def test_search_preserves_a_damaged_committed_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: bool, mode: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Fixture", "Calibration", memory_id="fixture", privacy="public")
    if missing:
        repo.events_path.unlink()
    else:
        repo.events_path.write_bytes(b"damaged journal\n")
    state = repo.event_state_path.read_bytes()
    runtime = build_runtime(repo.root, clearance=frozenset({"public"}), record_access=True)

    with pytest.raises(IntegrityError):
        runtime.search("Calibration", 10, mode=mode)

    if mode in {"fts", "two_stage"}:
        assert not repo.index_path.exists()
    assert repo.event_state_path.read_bytes() == state
    if missing:
        assert not repo.events_path.exists()
    else:
        assert repo.events_path.read_bytes() == b"damaged journal\n"
