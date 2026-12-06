"""0.8.1 step 13 I7: a failed private-index delete stays owned until a later cleanup."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from memfw.attachments.proxies import (
    drop_proxy_index_file,
    proxy_index_file,
    register_live_private_index,
    release_live_private_index,
    retry_abandoned_private_indexes,
)
from memfw.index.proxies import ProxyIndex, proxy_index_path, proxy_index_residue
from tests.test_attachment_search import _corpus, _enable


def _private(shared: Path) -> Path:
    return shared.with_name(f".{shared.name}.deadbeef.private")


def _unpublished(shared: Path, token: str = "deadbeefdeadbeef") -> Path:
    return shared.with_name(f".{shared.name}.{token}.tmp")


def test_failed_unlink_is_retried_and_a_live_file_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = tmp_path / "proxy-index.sqlite"
    shared.parent.mkdir(parents=True, exist_ok=True)
    private = _private(shared)
    private.write_text("attachment segment", encoding="utf-8")
    index = ProxyIndex(shared)
    register_live_private_index(private)
    index.ephemeral = private
    real_unlink = Path.unlink

    def fail_once(self: Path, *args: object, **kwargs: object) -> None:
        if self == private:
            raise OSError(5, "synthetic transient unlink failure")
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_once)
    index.discard_ephemeral()
    monkeypatch.undo()
    assert private.is_file()
    retry_abandoned_private_indexes(shared)
    assert not private.exists()

    kept = _private(shared)
    kept.write_text("still serving", encoding="utf-8")
    register_live_private_index(kept)
    retry_abandoned_private_indexes(shared)
    assert kept.is_file()
    release_live_private_index(kept)
    retry_abandoned_private_indexes(shared)
    assert not kept.exists()


def test_purge_and_residue_see_a_finished_private_index(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    home = tmp_path / "home"
    shared = proxy_index_file(root, home=home)
    shared.parent.mkdir(parents=True)
    private = _private(shared)
    private.write_text("not sqlite", encoding="utf-8")
    assert proxy_index_residue(root, "att-1", home=home) == 1
    assert drop_proxy_index_file(root, home=home) is True
    assert not private.exists()
    assert proxy_index_residue(root, "att-1", home=home) == 0


def test_failed_unlink_of_unpublished_tmp_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = tmp_path / "proxy-index.sqlite"
    shared.parent.mkdir(parents=True, exist_ok=True)
    temporary = _unpublished(shared)
    temporary.write_text("attachment segment", encoding="utf-8")
    sidecar = Path(f"{temporary}-wal")
    sidecar.write_text("wal", encoding="utf-8")
    index = ProxyIndex(shared)
    register_live_private_index(temporary)
    index.ephemeral = temporary
    real_unlink = Path.unlink

    def fail_once(self: Path, *args: object, **kwargs: object) -> None:
        if self == temporary:
            raise OSError(5, "synthetic transient unlink failure")
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_once)
    index.discard_ephemeral()
    monkeypatch.undo()
    assert temporary.is_file()
    retry_abandoned_private_indexes(shared)
    assert not temporary.exists()
    assert not sidecar.exists()

    kept = _unpublished(shared, "cafebabecafebabe")
    kept.write_text("still serving", encoding="utf-8")
    register_live_private_index(kept)
    retry_abandoned_private_indexes(shared)
    assert kept.is_file()
    release_live_private_index(kept)
    retry_abandoned_private_indexes(shared)
    assert not kept.exists()


def test_purge_and_residue_see_unpublished_tmp_only(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    home = tmp_path / "home"
    shared = proxy_index_file(root, home=home)
    shared.parent.mkdir(parents=True)
    temporary = _unpublished(shared)
    temporary.write_text("not sqlite", encoding="utf-8")
    decoys = [
        _unpublished(shared, "deadbeef"),
        shared.with_name(f".{shared.name}.AAAAAAAAAAAAAAAA.tmp"),
        shared.with_name(f".{shared.name}.deadbeefdeadbeef.extra.tmp"),
        shared.parent / "note.md.tmp",
    ]
    for decoy in decoys:
        decoy.write_text("leave me", encoding="utf-8")
    assert proxy_index_residue(root, "att-1", home=home) == 1
    assert drop_proxy_index_file(root, home=home) is True
    assert not temporary.exists()
    assert all(path.is_file() for path in decoys)
    assert proxy_index_residue(root, "att-1", home=home) == 0


def test_in_progress_tmp_survives_a_concurrent_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo, _ids = _corpus(tmp_path)
    _enable(repo)
    index = ProxyIndex(proxy_index_path(repo, home=home))
    today = datetime.now(UTC).date()
    seen: list[Path] = []
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        temps = list(index.path.parent.glob(f".{index.path.name}.*.tmp"))
        assert len(temps) == 1
        seen.extend(temps)
        retry_abandoned_private_indexes(index.path)
        assert temps[0].is_file()
        real_fsync(fd)

    with patch("memfw.index.proxies.os.fsync", fsync):
        count = index.rebuild(repo, today=today)
    assert count > 0
    assert seen and not seen[0].exists()
    assert index.path.is_file()
    assert index.ephemeral is None
