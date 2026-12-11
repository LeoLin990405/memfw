"""Generation checks for a vault.yaml read that races a writer.

The audit case is a 70,000 byte document. After the first 65,536 byte chunk,
a same-inode equal-length rewrite restores mtime. That mix must be rejected.
A path replace (old fd nlink 0 and the path inode changed) still returns the
whole old document. A read that starts on the new file returns that whole
document. An unclear ctime change, including an unlink that leaves no new
inode, is rejected.
"""

from __future__ import annotations

import os
from pathlib import Path

from memfw.core.repository import Repository
from memfw.core.vault_yaml import VaultYamlReadError
from memfw.index.readonly import ServiceError, _standalone_vault_config

SIZE = 70_000
CHUNK = 65_536
FIXED_NS = 1_700_000_000_000_000_000
HEAD_A = b"head_marker: AAAAAA\n"
TAIL_A = b"tail_marker: AAAAAA\n"
HEAD_B = b"head_marker: BBBBBB\n"
TAIL_B = b"tail_marker: BBBBBB\n"


def _document(head: bytes, tail: bytes) -> bytes:
    pad = SIZE - len(head) - len(tail)
    return head + b"#" + b"x" * (pad - 2) + b"\n" + tail


OLD = _document(HEAD_A, TAIL_A)
NEW = _document(HEAD_B, TAIL_B)
assert len(OLD) == len(NEW) == SIZE


def _plant(tmp_path: Path, payload: bytes) -> tuple[Path, Path]:
    root = tmp_path / "vault"
    root.mkdir()
    path = root / "vault.yaml"
    path.write_bytes(payload)
    os.utime(path, ns=(FIXED_NS, FIXED_NS))
    return root, path


def _hook_os_read(monkeypatch, path: Path, rewrite) -> dict[str, int | bool]:
    real = os.read
    identity = (path.stat().st_dev, path.stat().st_ino)
    state: dict[str, int | bool] = {"fired": False, "first_len": 0}

    def hooked(fd: int, size: int) -> bytes:
        chunk = real(fd, size)
        if state["fired"] or len(chunk) != CHUNK:
            return chunk
        try:
            held = os.fstat(fd)
        except OSError:
            return chunk
        if (held.st_dev, held.st_ino) != identity:
            return chunk
        state["fired"] = True
        state["first_len"] = len(chunk)
        rewrite(held)
        return chunk

    monkeypatch.setattr(os, "read", hooked)
    return state


def _hook_fdopen(monkeypatch, path: Path, rewrite) -> dict[str, int | bool]:
    real = os.fdopen
    identity = (path.stat().st_dev, path.stat().st_ino)
    state: dict[str, int | bool] = {"fired": False, "first_len": 0}

    def wrapped(fd: int, *args, **kwargs):
        # Default buffering can pull the tail into the buffer inside the first
        # 65,536 byte read. An unbuffered file makes that chunk a real boundary.
        stream = real(fd, *args, buffering=0, **kwargs)
        try:
            held = os.fstat(fd)
        except OSError:
            return stream
        if (held.st_dev, held.st_ino) != identity:
            return stream

        class _Proxy:
            def read(self, n: int = -1) -> bytes:
                if state["fired"]:
                    return stream.read(n)
                want = CHUNK if n < 0 else min(n, CHUNK)
                first = stream.read(want)
                state["fired"] = True
                state["first_len"] = len(first)
                rewrite(held)
                if n < 0 or n > len(first):
                    rest = stream.read(-1 if n < 0 else n - len(first))
                    return first + (rest or b"")
                return first

            def __enter__(self):
                return self

            def __exit__(self, *exc: object) -> object:
                return stream.__exit__(*exc)

        return _Proxy()

    monkeypatch.setattr(os, "fdopen", wrapped)
    return state


def _attack(path: Path, kind: str):
    def rewrite(held: os.stat_result) -> None:
        if kind == "replace":
            nxt = path.with_name("next.yaml")
            nxt.write_bytes(NEW)
            os.replace(nxt, path)
            return
        if kind == "unlink":
            path.unlink()
            return
        with path.open("r+b", buffering=0) as handle:
            handle.write(NEW)
        if kind == "restore_mtime":
            os.utime(path, ns=(held.st_atime_ns, held.st_mtime_ns))

    return rewrite


def _assert_attack(state: dict[str, int | bool]) -> None:
    assert state["fired"] is True
    assert state["first_len"] == CHUNK


def _core_rejected(root: Path) -> str:
    try:
        seen = Repository(root).read_config()
    except VaultYamlReadError as exc:
        assert str(exc) == "config_error"
        assert exc.code == "config_unreadable"
        return "rejected"
    return f"accepted head={seen.get('head_marker')} tail={seen.get('tail_marker')}"


def _standalone_rejected(root: Path) -> str:
    try:
        seen = _standalone_vault_config(root)
    except ServiceError as exc:
        assert str(exc) == "config_error"
        assert exc.code == "config_error"
        return "rejected"
    return f"accepted head={seen.get('head_marker')} tail={seen.get('tail_marker')}"


def test_core_replace_returns_the_whole_old_document(tmp_path: Path, monkeypatch) -> None:
    root, path = _plant(tmp_path, OLD)
    state = _hook_os_read(monkeypatch, path, _attack(path, "replace"))

    seen = Repository(root).read_config()

    _assert_attack(state)
    assert seen["head_marker"] == "AAAAAA"
    assert seen["tail_marker"] == "AAAAAA"
    assert path.read_bytes() == NEW


def test_core_read_returns_the_whole_new_document(tmp_path: Path) -> None:
    root, _path = _plant(tmp_path, NEW)

    seen = Repository(root).read_config()

    assert seen["head_marker"] == "BBBBBB"
    assert seen["tail_marker"] == "BBBBBB"


def test_core_same_inode_mtime_restored_rewrite_is_rejected(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root, path = _plant(tmp_path, OLD)
    state = _hook_os_read(monkeypatch, path, _attack(path, "restore_mtime"))

    outcome = _core_rejected(root)

    _assert_attack(state)
    info = path.stat()
    assert info.st_nlink == 1
    assert info.st_mtime_ns == FIXED_NS
    assert path.read_bytes() == NEW
    assert outcome == "rejected", outcome


def test_core_same_inode_ordinary_write_is_rejected(tmp_path: Path, monkeypatch) -> None:
    root, path = _plant(tmp_path, OLD)
    state = _hook_os_read(monkeypatch, path, _attack(path, "ordinary"))

    outcome = _core_rejected(root)

    _assert_attack(state)
    assert path.stat().st_nlink == 1
    assert path.stat().st_mtime_ns != FIXED_NS
    assert outcome == "rejected", outcome


def test_core_unlink_without_a_new_inode_is_rejected(tmp_path: Path, monkeypatch) -> None:
    root, path = _plant(tmp_path, OLD)
    state = _hook_os_read(monkeypatch, path, _attack(path, "unlink"))

    outcome = _core_rejected(root)

    _assert_attack(state)
    assert not path.exists()
    assert outcome == "rejected", outcome


def test_standalone_replace_returns_the_whole_old_document(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root, path = _plant(tmp_path, OLD)
    state = _hook_fdopen(monkeypatch, path, _attack(path, "replace"))

    seen = _standalone_vault_config(root)

    _assert_attack(state)
    assert seen is not None
    assert seen["head_marker"] == "AAAAAA"
    assert seen["tail_marker"] == "AAAAAA"
    assert path.read_bytes() == NEW


def test_standalone_read_returns_the_whole_new_document(tmp_path: Path) -> None:
    root, _path = _plant(tmp_path, NEW)

    seen = _standalone_vault_config(root)

    assert seen is not None
    assert seen["head_marker"] == "BBBBBB"
    assert seen["tail_marker"] == "BBBBBB"


def test_standalone_same_inode_mtime_restored_rewrite_is_rejected(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root, path = _plant(tmp_path, OLD)
    state = _hook_fdopen(monkeypatch, path, _attack(path, "restore_mtime"))

    outcome = _standalone_rejected(root)

    _assert_attack(state)
    info = path.stat()
    assert info.st_nlink == 1
    assert info.st_mtime_ns == FIXED_NS
    assert path.read_bytes() == NEW
    assert outcome == "rejected", outcome


def test_standalone_same_inode_ordinary_write_is_rejected(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root, path = _plant(tmp_path, OLD)
    state = _hook_fdopen(monkeypatch, path, _attack(path, "ordinary"))

    outcome = _standalone_rejected(root)

    _assert_attack(state)
    assert path.stat().st_nlink == 1
    assert outcome == "rejected", outcome


def test_standalone_unlink_without_a_new_inode_is_rejected(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root, path = _plant(tmp_path, OLD)
    state = _hook_fdopen(monkeypatch, path, _attack(path, "unlink"))

    outcome = _standalone_rejected(root)

    _assert_attack(state)
    assert not path.exists()
    assert outcome == "rejected", outcome
