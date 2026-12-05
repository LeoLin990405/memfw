"""Record access on Markdown-only vaults, preserving journals with committed state."""

import shutil
from pathlib import Path

import pytest

from memfw.core.errors import IntegrityError
from memfw.core.models import EventKind
from memfw.core.repository import Repository
from memfw.runtime import build_runtime


@pytest.mark.parametrize("withdraw_config", [False, True])
def test_accepted_hybrid_search_seeds_the_legacy_access_log(
    tmp_path: Path, withdraw_config: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    source = Repository(tmp_path / "source")
    source.init()
    source.add("Fixture", "Calibration", memory_id="fixture", privacy="public")
    legacy = Repository(tmp_path / "legacy")
    legacy.root.mkdir()
    shutil.copyfile(source.config_path, legacy.config_path)
    shutil.copytree(source.memories_dir, legacy.memories_dir)
    runtime = build_runtime(legacy.root, clearance=frozenset({"public"}), record_access=True)
    accepted = runtime.vault_yaml_snapshot()
    if withdraw_config:
        legacy.config_path.unlink()

    page = runtime.search("Calibration", 10, mode="hybrid", repository=legacy, vault_yaml=accepted)

    assert [row["id"] for row in page["results"]] == ["fixture"]
    assert [(event.kind, event.memory_id) for event in legacy.events()] == [
        (EventKind.MEMORY_ACCESS, "fixture"),
    ]
    assert legacy.config_path.exists() is not withdraw_config


@pytest.mark.parametrize("missing", [True, False])
def test_search_preserves_a_damaged_committed_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: bool,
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
        runtime.search("Calibration", 10, mode="hybrid")

    assert repo.event_state_path.read_bytes() == state
    if missing:
        assert not repo.events_path.exists()
    else:
        assert repo.events_path.read_bytes() == b"damaged journal\n"
