"""The installed vault operations share the bounded vault.yaml read contract."""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.core.vault_yaml import MAX_VAULT_YAML_BYTES, VaultYamlReadError
from memfw.meta.review_batch import (
    WARN_SIGNER_ISOLATION_ENV,
    resolve_review_allowed_signers,
    resolve_signer_isolation_warn_enabled,
)
from memfw.meta.wiring import resolve_write_gate_mode
from memfw.ports.vault_yaml_io import VaultConfigReadError
from memfw.ports.write_gate import WRITE_GATE_ENV, detect_configured_write_gate_mode
from memfw.projections.obsidian import ObsidianProjector, vault_legacy_privacy
from memfw.runtime.context_eval import SnapshotRefused, evaluate_snapshot


@pytest.fixture(autouse=True)
def isolate_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    monkeypatch.delenv(WRITE_GATE_ENV, raising=False)
    monkeypatch.delenv(WARN_SIGNER_ISOLATION_ENV, raising=False)


@pytest.fixture(params=["oversized", "symlink", "duplicate", "changed"])
def invalid_config(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Callable[[Path], str]:
    def replace(config: Path) -> str:
        if request.param == "oversized":
            pad = MAX_VAULT_YAML_BYTES + 1 - config.stat().st_size
            with config.open("ab") as stream:
                stream.write(b"#" + b"x" * (pad - 2) + b"\n")
            return "config_too_large"
        if request.param == "symlink":
            target = config.with_name("linked-config.yaml")
            config.rename(target)
            config.symlink_to(target)
        elif request.param == "duplicate":
            with config.open("ab") as stream:
                stream.write(b"test_value: first\ntest_value: second\n")
        else:
            initial = config.stat()
            generation = (initial.st_dev, initial.st_ino)
            original_read = os.read
            changed = False

            def read_and_change(fd: int, size: int) -> bytes:
                nonlocal changed
                data = original_read(fd, size)
                info = os.fstat(fd)
                if data and not changed and (info.st_dev, info.st_ino) == generation:
                    with config.open("ab") as stream:
                        stream.write(b"# The same config changed during its read.\n")
                    changed = True
                return data

            monkeypatch.setattr(os, "read", read_and_change)
        return "config_unreadable"

    return replace


@pytest.mark.parametrize(
    "load",
    [
        resolve_write_gate_mode,
        resolve_review_allowed_signers,
        resolve_signer_isolation_warn_enabled,
        vault_legacy_privacy,
    ],
)
def test_policy_readers_share_config_error(
    tmp_path: Path, invalid_config: Callable[[Path], str], load: Callable[[Path], object]
) -> None:
    config = tmp_path / "vault.yaml"
    config.write_text("runtime: {}\n", encoding="utf-8")
    code = invalid_config(config)

    with pytest.raises(VaultYamlReadError, match="^config_error$") as exc:
        load(tmp_path)

    assert exc.value.code == code


@pytest.mark.parametrize("replacement", ["oversized", "directory"])
def test_standalone_write_gate_reports_fixed_read_error(
    tmp_path: Path, replacement: str,
) -> None:
    path = tmp_path / "vault.yaml"
    if replacement == "oversized":
        path.write_bytes(b"#" + b"x" * MAX_VAULT_YAML_BYTES)
        code = "config_too_large"
    else:
        path.mkdir()
        code = "config_unreadable"

    with pytest.raises(VaultConfigReadError, match="^config_error$") as exc:
        detect_configured_write_gate_mode(tmp_path)

    assert exc.value.code == code


def test_projection_refuses_invalid_config_before_writing_output(
    tmp_path: Path, invalid_config: Callable[[Path], str]
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    code = invalid_config(repo.config_path)
    out = tmp_path / "board"

    with pytest.raises(VaultYamlReadError, match="^config_error$") as exc:
        ObsidianProjector().build(repo.root, out)

    assert exc.value.code == code
    assert not out.exists()


def test_context_eval_refuses_invalid_config_before_copying_snapshot(
    tmp_path: Path, invalid_config: Callable[[Path], str]
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    code = invalid_config(repo.config_path)
    workdir = tmp_path / "work"

    with pytest.raises(SnapshotRefused, match="^config_error$") as exc:
        evaluate_snapshot(repo.root, workdir=workdir)

    assert isinstance(exc.value.__cause__, VaultYamlReadError)
    assert exc.value.__cause__.code == code
    assert not workdir.exists()


def test_invalid_foreign_config_cannot_authorize_blob_takeover(
    tmp_path: Path, invalid_config: Callable[[Path], str]
) -> None:
    owner = Repository(tmp_path / "owner")
    owner.init()
    owner.configure({**owner.read_config(), "attachments_blob_root": str(tmp_path / "blobs")})
    source = tmp_path / "attachment.txt"
    source.write_text("synthetic blob", encoding="utf-8")
    owner.add_attachment(source)
    store = owner.attachment_blob_store()
    assert store is not None
    copy = Repository(tmp_path / "copy")
    shutil.copytree(owner.root, copy.root)
    code = invalid_config(owner.config_path)

    with pytest.raises(VaultYamlReadError, match="^config_error$") as exc:
        copy.reown_blob_store(confirm=True)

    assert exc.value.code == code
    assert store.owner_status() == "own"
    copy.reown_blob_store(confirm=True, force_take_over=True)
    assert store.owner_status() == "foreign"


def test_history_skips_pruning_after_read_failure_during_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid_config: Callable[[Path], str]
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    doc = repo.add("Synthetic memory", "first body")
    first_version = (repo.memories_dir / f"{doc.id}.md").read_bytes()
    first_hash = repo.events()[-1].after_hash
    assert first_hash is not None
    repo.update(doc.id, body="second body")
    prune_history = repo._prune_history

    def change_config_then_prune(memory_id: str) -> None:
        repo.config_path.write_text("history_keep: 1\n", encoding="utf-8")
        invalid_config(repo.config_path)
        prune_history(memory_id)

    monkeypatch.setattr(repo, "_prune_history", change_config_then_prune)

    updated = repo.update(doc.id, body="third body")

    assert updated.version == 3 and repo.get(doc.id).body == "third body"
    assert repo._read_version(doc.id, first_hash) == first_version
    assert not repo.pending_path.exists()


def test_optional_consumers_keep_defaults_when_config_is_missing(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "events.jsonl").touch()

    assert resolve_write_gate_mode(root, environ={}) == "off"
    assert resolve_review_allowed_signers(root) is None
    assert resolve_signer_isolation_warn_enabled(root) is False
    assert ObsidianProjector().build(root, tmp_path / "board").manifest.projected == 0
