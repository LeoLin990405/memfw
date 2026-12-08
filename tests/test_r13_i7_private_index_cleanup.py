"""0.8.1 step 13 I7: a failed private-index delete stays owned until a later cleanup."""

from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from memfw.attachments.proxies import (
    drop_proxy_index_file,
    private_index_in_use,
    proxy_index_file,
    register_live_private_index,
    release_live_private_index,
    retry_abandoned_private_indexes,
)
from memfw.core.repository import Repository
from memfw.index.proxies import ProxyIndex, proxy_index_path, proxy_index_residue
from tests.test_attachment_search import _corpus, _enable


def _private(shared: Path) -> Path:
    return shared.with_name(f".{shared.name}.deadbeef.private")


def _unpublished(shared: Path, token: str = "deadbeefdeadbeef") -> Path:
    return shared.with_name(f".{shared.name}.{token}.tmp")


def _lease(index: Path) -> Path:
    return index.with_name(index.name + ".live")


def _plant_lease(index: Path, pid: int, *, age_s: float = 0) -> Path:
    lease = _lease(index)
    fd = os.open(lease, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.write(fd, f"{pid}\n".encode("ascii"))
    os.close(fd)
    if age_s:
        stamp = time.time() - age_s
        os.utime(lease, (stamp, stamp))
    return lease


def _child_rebuild(root: str, home: str, started: Any, release: Any) -> None:
    """Rebuild in a spawned process and pause while the unpublished temp exists."""

    os.environ["HOME"] = home
    from memfw.core.repository import Repository
    from memfw.index import proxies as proxy_module
    from memfw.index.proxies import ProxyIndex, proxy_index_path

    repository = Repository(root)
    index = ProxyIndex(proxy_index_path(repository, home=Path(home)))
    real_fsync = os.fsync
    paused = False

    def fsync(fd: int) -> None:
        nonlocal paused
        if not paused:
            temps = list(index.path.parent.glob(f".{index.path.name}.*.tmp"))
            if len(temps) == 1:
                paused = True
                started.set()
                if not release.wait(90):
                    raise RuntimeError("parent did not release the rebuild")
        real_fsync(fd)

    proxy_module.os.fsync = fsync
    index.rebuild(repository, today=datetime.now(UTC).date())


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


def test_recover_retries_a_private_index_after_proxy_files_are_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recover still owes a finished private index once the proxy files are gone.

    The shared index may already have been rebuilt for other attachments, so
    recover must not delete that file.
    """

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = Repository(tmp_path / "vault")
    repo.init()
    shared = proxy_index_file(repo.root, home=home)
    shared.parent.mkdir(parents=True)
    shared.write_text("rebuilt shared index", encoding="utf-8")
    private = _private(shared)
    private.write_text("leftover segment", encoding="utf-8")
    wal = Path(f"{private}-wal")
    wal.write_text("wal", encoding="utf-8")
    temporary = _unpublished(shared)
    temporary.write_text("unpublished", encoding="utf-8")
    assert not repo.pending_path.exists()
    cleaned = repo.recover_pending()
    assert isinstance(cleaned, list)
    assert not private.exists()
    assert not wal.exists()
    assert not temporary.exists()
    assert shared.read_text(encoding="utf-8") == "rebuilt shared index"

    kept = _private(shared)
    kept.write_text("still serving", encoding="utf-8")
    register_live_private_index(kept)
    repo.recover_pending()
    assert kept.is_file()
    assert _lease(kept).is_file()
    release_live_private_index(kept)
    repo.recover_pending()
    assert not kept.exists()


def test_memfw_recover_cli_retries_finished_private_indexes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Public ``memfw recover`` retries finished private indexes and leaves the rest.

    Dry-run still writes nothing. Apply removes a finished private index, its
    wal sidecar, and an unpublished tmp. A ``.live`` private index and a
    rebuilt shared index stay. The JSON shape and exit code stay the same.
    """

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_CACHE_DIR", raising=False)
    repo = Repository(tmp_path / "vault")
    repo.init()
    shared = proxy_index_file(repo.root, home=home)
    shared.parent.mkdir(parents=True)
    shared.write_text("rebuilt shared index", encoding="utf-8")
    private = _private(shared)
    private.write_text("leftover segment", encoding="utf-8")
    wal = Path(f"{private}-wal")
    wal.write_text("wal", encoding="utf-8")
    temporary = _unpublished(shared)
    temporary.write_text("unpublished", encoding="utf-8")
    kept = shared.with_name(f".{shared.name}.cafebabe.cafebabe.private")
    kept.write_text("still serving", encoding="utf-8")
    assert register_live_private_index(kept) is True
    binary = Path(sys.executable).with_name("memfw")
    env = os.environ.copy()
    env["HOME"] = str(home)
    env.pop("MEMFW_CACHE_DIR", None)

    def invoke(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(binary), *args, "--root", str(repo.root)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    try:
        dry = invoke("recover", "--dry-run")
        assert dry.returncode == 0, dry.stderr
        assert json.loads(dry.stdout) == {"pending": False, "writes": False}
        assert private.is_file()
        assert wal.is_file()
        assert temporary.is_file()
        assert kept.is_file()
        assert shared.read_text(encoding="utf-8") == "rebuilt shared index"

        applied = invoke("recover")
        assert applied.returncode == 0, applied.stderr
        payload = json.loads(applied.stdout)
        assert set(payload) == {"reconciled_memory_ids"}
        assert isinstance(payload["reconciled_memory_ids"], list)
        assert not private.exists()
        assert not wal.exists()
        assert not temporary.exists()
        assert kept.is_file()
        assert _lease(kept).is_file()
        assert shared.read_text(encoding="utf-8") == "rebuilt shared index"
    finally:
        release_live_private_index(kept)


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
    assert not _lease(seen[0]).exists()
    assert index.path.is_file()
    assert index.ephemeral is None


def test_other_process_lease_blocks_cleanup_until_the_owner_is_gone(tmp_path: Path) -> None:
    shared = tmp_path / "proxy-index.sqlite"
    shared.parent.mkdir(parents=True, exist_ok=True)
    temporary = _unpublished(shared)
    temporary.write_text("open", encoding="utf-8")
    # pid 1 exists, and this user cannot signal it. That still counts as alive.
    lease = _plant_lease(temporary, 1)
    assert private_index_in_use(temporary)
    retry_abandoned_private_indexes(shared)
    assert temporary.is_file()
    assert lease.is_file()
    release_live_private_index(temporary)
    assert temporary.is_file()
    assert lease.read_bytes() == b"1\n"
    assert register_live_private_index(temporary) is False
    assert lease.read_bytes() == b"1\n"

    lease.unlink()
    _plant_lease(temporary, 2**22)
    assert not private_index_in_use(temporary)
    retry_abandoned_private_indexes(shared)
    assert not temporary.exists()
    assert not _lease(temporary).exists()


def test_live_owner_older_than_two_minutes_is_not_protected(tmp_path: Path) -> None:
    shared = tmp_path / "proxy-index.sqlite"
    shared.parent.mkdir(parents=True, exist_ok=True)
    temporary = _unpublished(shared)
    temporary.write_text("stuck", encoding="utf-8")
    _plant_lease(temporary, 1, age_s=121)
    assert not private_index_in_use(temporary)
    retry_abandoned_private_indexes(shared)
    assert not temporary.exists()
    assert not _lease(temporary).exists()


def test_crashed_owner_lease_is_reclaimed_by_the_next_search(tmp_path: Path) -> None:
    shared = tmp_path / "proxy-index.sqlite"
    shared.parent.mkdir(parents=True, exist_ok=True)
    temporary = _unpublished(shared)
    temporary.write_bytes(b"not sqlite")
    lease = _plant_lease(temporary, 2**22)
    assert lease.is_file()
    retry_abandoned_private_indexes(shared)
    assert not temporary.exists()
    assert not lease.exists()


def test_unreadable_lease_is_kept_until_a_new_builder_claims_it(tmp_path: Path) -> None:
    shared = tmp_path / "proxy-index.sqlite"
    shared.parent.mkdir(parents=True, exist_ok=True)
    temporary = _unpublished(shared)
    temporary.write_text("open", encoding="utf-8")
    lease = _lease(temporary)
    lease.write_bytes(b"nope")
    assert private_index_in_use(temporary)
    retry_abandoned_private_indexes(shared)
    assert temporary.is_file()
    assert lease.is_file()
    assert register_live_private_index(temporary) is True
    assert lease.read_bytes() == f"{os.getpid()}\n".encode("ascii")
    release_live_private_index(temporary)
    retry_abandoned_private_indexes(shared)
    assert not temporary.exists()
    assert not lease.exists()


def test_other_process_cannot_delete_an_index_while_rebuild_holds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("PYTHONPATH", str(repo_root))
    repo, _ids = _corpus(tmp_path)
    _enable(repo)
    index = ProxyIndex(proxy_index_path(repo, home=home))
    context = multiprocessing.get_context("spawn")
    started = context.Event()
    release = context.Event()
    proc = context.Process(
        target=_child_rebuild,
        args=(str(repo.root), str(home), started, release),
    )
    proc.start()
    try:
        assert started.wait(90)
        temps = list(index.path.parent.glob(f".{index.path.name}.*.tmp"))
        assert len(temps) == 1
        assert _lease(temps[0]).is_file()
        retry_abandoned_private_indexes(index.path)
        assert temps[0].is_file()
        assert _lease(temps[0]).is_file()
    finally:
        release.set()
        proc.join(90)
    assert proc.exitcode == 0
    assert not temps[0].exists()
    assert not _lease(temps[0]).exists()
    assert index.path.is_file()
