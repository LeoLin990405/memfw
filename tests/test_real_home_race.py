"""Regression and provenance tests for real-home isolation without external mtime races."""

from __future__ import annotations

import inspect
import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import tests.real_home_guard as guard
from memfw.conversations import links as conv_links
from tests import (
    test_conv_v2_independent_20261121,
    test_conversations_share,
    test_conversations_worker,
    test_history_settled_archive,
)
from tests.conversation_fixtures import isolated_home  # noqa: F401  (fixture)

_AFFECTED_FIXTURES: tuple[tuple[Any, str], ...] = (
    (test_conversations_share, "real_home_untouched"),
    (test_conversations_worker, "real_home_untouched"),
    (test_history_settled_archive, "real_home_untouched"),
    (test_conv_v2_independent_20261121, "_real_home_untouched"),
)


def _make_synthetic_protected(tmp_path: Path) -> tuple[Path, Path]:
    """Create synthetic protected directories strictly inside ``tmp_path``."""

    host_home = tmp_path / "synthetic_host_home"
    data_dir = host_home / ".local" / "share" / "memfw"
    agents_dir = host_home / "Library" / "LaunchAgents"
    data_dir.mkdir(parents=True)
    agents_dir.mkdir(parents=True)
    (data_dir / "conversations.sqlite").write_bytes(b"synthetic-db")
    (data_dir / "conversations.sqlite-wal").write_bytes(b"wal-0")
    (data_dir / "conversations.sqlite-shm").write_bytes(b"shm-0")
    (data_dir / "subdir").mkdir()
    (agents_dir / "com.example.existing.plist").write_text("<plist/>", encoding="utf-8")
    return data_dir, agents_dir


def _spawn_external_writer(data_dir: Path, agents_dir: Path) -> subprocess.Popen[str]:
    """Launch a waiting child process before synthetic dirs are added to PROTECTED_DIRS."""

    code = (
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "sys.stdin.readline()\n"
        "data = Path(sys.argv[1])\n"
        "agents = Path(sys.argv[2])\n"
        "db = data / 'conversations.sqlite'\n"
        "wal = data / 'conversations.sqlite-wal'\n"
        "shm = data / 'conversations.sqlite-shm'\n"
        "wal.write_bytes(b'wal-external-writer')\n"
        "shm.write_bytes(b'shm-external-writer')\n"
        "bump = time.time_ns() + 50_000_000\n"
        "os.utime(db, ns=(bump, bump))\n"
        "(agents / 'com.example.concurrent.plist').write_text('<plist/>', encoding='utf-8')\n"
    )
    return subprocess.Popen(
        [sys.executable, "-c", code, str(data_dir), str(agents_dir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _trigger_and_wait(proc: subprocess.Popen[str]) -> None:
    try:
        assert proc.stdin is not None
        proc.stdin.write("go\n")
        proc.stdin.flush()
        proc.stdin.close()
        stderr = proc.stderr.read() if proc.stderr is not None else ""
        rc = proc.wait(timeout=15)
        assert rc == 0, stderr
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


@pytest.mark.parametrize(("module", "fixture_name"), _AFFECTED_FIXTURES)
def test_external_writer_mtime_race_does_not_fail_fixture(
    tmp_path: Path,
    isolated_home: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    fixture_name: str,
) -> None:
    """Concurrent external writes to protected dirs never flake in-process provenance."""

    data_dir, agents_dir = _make_synthetic_protected(tmp_path)
    writer = _spawn_external_writer(data_dir, agents_dir)
    try:
        # Redirect legacy snapshot attributes if present (baseline RED proof).
        monkeypatch.setattr(module, "REAL_DATA", data_dir, raising=False)
        monkeypatch.setattr(module, "REAL_AGENTS", agents_dir, raising=False)
        monkeypatch.setattr(guard, "PROTECTED_DIRS", guard._forms(str(data_dir)))
        if hasattr(guard, "PROTECTED_WRITE_DIRS"):
            monkeypatch.setattr(guard, "PROTECTED_WRITE_DIRS", guard._forms(str(agents_dir)))

        fixture_fn = getattr(module, fixture_name)
        raw_fn = getattr(fixture_fn, "__wrapped__", fixture_fn)
        available: dict[str, Any] = {
            "isolated_home": isolated_home,
            "monkeypatch": monkeypatch,
        }
        params = inspect.signature(raw_fn).parameters
        unknown = [name for name in params if name not in available]
        assert not unknown, (
            f"{module.__name__}.{fixture_name} requests unsupported fixture args: {unknown}"
        )
        gen = raw_fn(**{name: available[name] for name in params})
        next(gen)
        _trigger_and_wait(writer)
        with pytest.raises(StopIteration):
            next(gen)
    finally:
        if writer.poll() is None:
            writer.kill()
            writer.wait(timeout=5)


def test_affected_test_files_do_not_snapshot_real_home() -> None:
    """None of the 4 affected test modules depend on external snapshot inspection."""

    for module, _ in _AFFECTED_FIXTURES:
        assert not hasattr(module, "REAL_DATA"), f"{module.__name__} still defines REAL_DATA"
        assert not hasattr(module, "REAL_AGENTS"), f"{module.__name__} still defines REAL_AGENTS"
        assert not hasattr(module, "inspecting_real_home"), (
            f"{module.__name__} still imports inspecting_real_home"
        )


def test_in_process_filesystem_touches_are_caught(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All guarded filesystem operations raise AssertionError before touching protected files."""

    data_dir, _ = _make_synthetic_protected(tmp_path)
    monkeypatch.setattr(guard, "PROTECTED_DIRS", guard._forms(str(data_dir)))
    db = data_dir / "conversations.sqlite"
    before_mtime = db.stat().st_mtime_ns
    src = tmp_path / "src.txt"
    src.write_text("payload", encoding="utf-8")

    actions: list[tuple[str, Callable[[], Any]]] = [
        ("open-read", lambda: open(db)),  # noqa: SIM115
        ("open-write", lambda: open(data_dir / "new.txt", "w")),  # noqa: SIM115
        ("os.open-rdonly", lambda: os.close(os.open(db, os.O_RDONLY))),
        ("os.open-creat", lambda: os.close(os.open(data_dir / "c.txt", os.O_CREAT | os.O_WRONLY))),
        ("sqlite3.connect", lambda: sqlite3.connect(db)),
        ("sqlite3.uri", lambda: sqlite3.connect(f"file:{db}?mode=ro", uri=True)),
        ("os.utime", lambda: os.utime(db, None)),
        ("Path.touch", lambda: (data_dir / "touched.txt").touch()),
        ("os.unlink", lambda: os.unlink(db)),
        ("os.remove", lambda: os.remove(db)),
        ("Path.unlink", lambda: db.unlink()),
        ("os.replace", lambda: os.replace(db, tmp_path / "moved.sqlite")),
        ("os.rename", lambda: os.rename(db, tmp_path / "moved.sqlite")),
        ("Path.replace", lambda: db.replace(tmp_path / "moved.sqlite")),
        ("os.mkdir", lambda: os.mkdir(data_dir / "created")),
        ("os.makedirs", lambda: os.makedirs(data_dir / "a" / "b")),
        ("os.rmdir", lambda: os.rmdir(data_dir / "subdir")),
        ("os.symlink", lambda: os.symlink(db, tmp_path / "sym")),
        ("os.link", lambda: os.link(db, tmp_path / "hard")),
        ("shutil.copyfile", lambda: shutil.copyfile(src, data_dir / "copied.txt")),
        ("os.listdir", lambda: os.listdir(data_dir)),
        ("os.scandir", lambda: list(os.scandir(data_dir))),
        ("Path.glob", lambda: list(data_dir.glob("*"))),
        ("os.chdir", lambda: os.chdir(data_dir)),
    ]

    old_cwd = os.getcwd()
    try:
        for _name, action in actions:
            with pytest.raises(AssertionError, match="real per-user data dir"):
                action()
    finally:
        os.chdir(old_cwd)

    assert db.exists()
    assert db.stat().st_mtime_ns == before_mtime
    assert (data_dir / "subdir").is_dir()
    assert not (data_dir / "new.txt").exists()
    assert not (data_dir / "c.txt").exists()
    assert not (data_dir / "touched.txt").exists()
    assert not (data_dir / "created").exists()
    assert not (data_dir / "copied.txt").exists()
    assert not (tmp_path / "sym").is_symlink()
    assert not (tmp_path / "hard").exists()


def test_launch_agents_write_protected_but_listable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """~/Library/LaunchAgents blocks all mutations while preserving read-only listing."""

    _, agents_dir = _make_synthetic_protected(tmp_path)
    assert hasattr(guard, "PROTECTED_WRITE_DIRS")
    assert any("LaunchAgents" in entry for entry in guard.PROTECTED_WRITE_DIRS)

    monkeypatch.setattr(guard, "PROTECTED_WRITE_DIRS", guard._forms(str(agents_dir)))
    existing = agents_dir / "com.example.existing.plist"
    src = tmp_path / "candidate.plist"
    src.write_text("<plist/>", encoding="utf-8")

    # Read-only listing (used by acceptance tests) stays allowed.
    names = [entry.name for entry in agents_dir.iterdir()]
    assert names == ["com.example.existing.plist"]
    assert os.listdir(agents_dir) == ["com.example.existing.plist"]

    mutations: list[Callable[[], Any]] = [
        lambda: open(agents_dir / "evil.plist", "w"),  # noqa: SIM115
        lambda: os.close(os.open(agents_dir / "evil.plist", os.O_CREAT | os.O_WRONLY)),
        lambda: os.close(os.open(agents_dir, os.O_RDONLY)),
        lambda: os.close(os.open(agents_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))),
        lambda: conv_links._stage_atomic(
            agents_dir,
            "evil-batch",
            [],
            {"kind": "conversation-links-v1"},
            created_at="2026-01-01T00:00:00Z",
        ),
        lambda: (agents_dir / "evil.plist").write_text("<plist/>", encoding="utf-8"),
        lambda: os.mkdir(agents_dir / "sub"),
        lambda: os.unlink(existing),
        lambda: os.rename(existing, tmp_path / "stolen.plist"),
        lambda: os.utime(existing, None),
        lambda: os.symlink(src, agents_dir / "link.plist"),
        lambda: shutil.copyfile(src, agents_dir / "copied.plist"),
    ]
    for mutate in mutations:
        with pytest.raises(AssertionError, match="real per-user"):
            mutate()

    assert existing.exists()
    assert not (agents_dir / "evil.plist").exists()
    assert not (agents_dir / "dream").exists()


def test_subprocess_popen_guard_blocks_leaks_and_allows_clean_children(
    tmp_path: Path,
    isolated_home: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """subprocess.Popen blocks protected paths and real-HOME leaks while allowing valid runs."""

    data_dir, agents_dir = _make_synthetic_protected(tmp_path)
    monkeypatch.setattr(guard, "PROTECTED_DIRS", guard._forms(str(data_dir)))
    monkeypatch.setattr(guard, "PROTECTED_WRITE_DIRS", guard._forms(str(agents_dir)))
    synthetic_account_home = data_dir.parents[2]
    monkeypatch.setattr(guard, "_HOME", str(synthetic_account_home))
    monkeypatch.setattr(guard, "_HOME_FORMS", guard._forms(str(synthetic_account_home)))

    # 1. Clean subprocess with isolated HOME passes.
    clean_iso = subprocess.run(
        [sys.executable, "-c", "import pathlib; print(pathlib.Path.home())"],
        env={"PATH": os.environ["PATH"], "HOME": str(isolated_home)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert Path(clean_iso.stdout.strip()).resolve() == isolated_home.resolve()

    # 2. Clean subprocess without touching protected dirs in args/cwd/env passes.
    clean_no_protected = subprocess.run(
        [sys.executable, "-c", "print('ok')"],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        check=True,
    )
    assert clean_no_protected.stdout.strip() == "ok"

    # 3. Protected path in argv, flag=path, shell string, cwd, or env raises AssertionError.
    blocked_calls: list[Callable[[], Any]] = [
        lambda: subprocess.Popen([sys.executable, "-c", "pass", str(data_dir / "x.sqlite")]),
        lambda: subprocess.Popen(
            [sys.executable, "-c", "pass", f"--store={data_dir / 'x.sqlite'}"]
        ),
        lambda: subprocess.Popen(f"ls {data_dir}", shell=True),
        lambda: subprocess.Popen([sys.executable, "-c", "pass"], cwd=data_dir),
        lambda: subprocess.Popen([sys.executable, "-c", "pass"], cwd=agents_dir),
        lambda: subprocess.Popen(
            [sys.executable, "-c", "pass"],
            env={"PATH": os.environ["PATH"], "MEMFW_DB": str(data_dir / "x.sqlite")},
        ),
        # 4. Leaking real unisolated HOME while isolated_home is active raises AssertionError.
        lambda: subprocess.Popen(
            [sys.executable, "-c", "pass"],
            env={"PATH": os.environ["PATH"], "HOME": str(synthetic_account_home)},
        ),
    ]
    for call in blocked_calls:
        with pytest.raises(AssertionError):
            proc = call()
            if isinstance(proc, subprocess.Popen):
                proc.kill()
                proc.wait(timeout=5)


def test_provenance_catches_swallowed_violations_bypasses_and_home_tampering(
    tmp_path: Path,
    isolated_home: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-process provenance catches swallowed violations, guard bypasses, and HOME drift."""

    data_dir, _ = _make_synthetic_protected(tmp_path)
    monkeypatch.setattr(guard, "PROTECTED_DIRS", guard._forms(str(data_dir)))

    # Clean case passes.
    before = guard.guard_provenance()
    guard.assert_real_home_untouched(isolated_home, since=before)

    # Swallowing AssertionError in except Exception does not hide the violation.
    before_swallow = guard.guard_provenance()
    try:
        open(data_dir / "conversations.sqlite").close()  # noqa: SIM115
    except Exception:
        pass
    with pytest.raises(AssertionError, match="violation"):
        guard.assert_real_home_untouched(isolated_home, since=before_swallow)

    # Calling inspecting_real_home() inside a guarded test fails provenance.
    before_bypass = guard.guard_provenance()
    with guard.inspecting_real_home():
        pass
    with pytest.raises(AssertionError, match="inspecting_real_home"):
        guard.assert_real_home_untouched(isolated_home, since=before_bypass)

    # Restoring HOME / changing Path.home() away from isolated_home fails provenance.
    before_home = guard.guard_provenance()
    monkeypatch.setenv("HOME", str(tmp_path / "other_home"))
    with pytest.raises(AssertionError, match="isolated_home"):
        guard.assert_real_home_untouched(isolated_home, since=before_home)

    # Deactivating the guard manually fails provenance.
    monkeypatch.setenv("HOME", str(isolated_home))
    before_tamper = guard.guard_provenance()
    with monkeypatch.context() as mp:
        mp.setattr(guard, "_guard_active", False)
        with pytest.raises(AssertionError, match="active"):
            guard.assert_real_home_untouched(isolated_home, since=before_tamper)


def test_dir_fd_and_fchdir_bypasses_are_caught(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """dir_fd, file-fd, fchdir, and parent-dir_fd operations cannot bypass real_home_guard."""

    data_dir, agents_dir = _make_synthetic_protected(tmp_path)
    src = tmp_path / "src.txt"
    src.write_text("payload", encoding="utf-8")
    db = data_dir / "conversations.sqlite"
    existing_plist = agents_dir / "com.example.existing.plist"

    fds: list[int] = []
    old_cwd = os.getcwd()
    try:
        with guard.inspecting_real_home():
            data_fd = os.open(data_dir, os.O_RDONLY)
            data_file_fd = os.open(db, os.O_RDWR)
            agents_fd = os.open(agents_dir, os.O_RDONLY)
            agents_file_fd = os.open(existing_plist, os.O_RDWR)
            lib_fd = os.open(agents_dir.parent, os.O_RDONLY)
            tmp_fd = os.open(tmp_path, os.O_RDONLY)
            fds.extend([data_fd, data_file_fd, agents_fd, agents_file_fd, lib_fd, tmp_fd])

        with monkeypatch.context() as mp:
            mp.setattr(guard, "PROTECTED_DIRS", guard._forms(str(data_dir)))
            mp.setattr(guard, "PROTECTED_WRITE_DIRS", guard._forms(str(agents_dir)))

            uid, gid = os.getuid(), os.getgid()
            blocked_ops: list[tuple[str, Callable[[], Any]]] = [
                ("os.listdir(fd)", lambda: os.listdir(data_fd)),
                ("os.scandir(fd)", lambda: list(os.scandir(data_fd))),
                ("os.fchdir(data_fd)", lambda: os.fchdir(data_fd)),
                ("os.fchdir(agents_fd)", lambda: os.fchdir(agents_fd)),
                ("open(data_fd)", lambda: open(data_fd, closefd=False)),  # noqa: SIM115
                ("open(agents_fd)", lambda: open(agents_fd, closefd=False)),  # noqa: SIM115
                ("open(data_file_fd)", lambda: open(data_file_fd, closefd=False)),  # noqa: SIM115
                (
                    "open(agents_file_fd,w)",
                    lambda: open(agents_file_fd, "r+", closefd=False),  # noqa: SIM115
                ),
                ("os.mkdir(dir_fd=data)", lambda: os.mkdir("sub_fd", 0o700, dir_fd=data_fd)),
                (
                    "os.remove(dir_fd=data)",
                    lambda: os.remove("conversations.sqlite", dir_fd=data_fd),
                ),
                ("os.rmdir(dir_fd=data)", lambda: os.rmdir("subdir", dir_fd=data_fd)),
                (
                    "os.chmod(dir_fd=data)",
                    lambda: os.chmod("conversations.sqlite", 0o600, dir_fd=data_fd),
                ),
                (
                    "os.chown(dir_fd=data)",
                    lambda: os.chown("conversations.sqlite", uid, gid, dir_fd=data_fd),
                ),
                (
                    "os.utime(dir_fd=data)",
                    lambda: os.utime("conversations.sqlite", None, dir_fd=data_fd),
                ),
                (
                    "os.rename(src_dir_fd=data)",
                    lambda: os.rename(
                        "conversations.sqlite",
                        "moved.sqlite",
                        src_dir_fd=data_fd,
                        dst_dir_fd=tmp_fd,
                    ),
                ),
                (
                    "os.rename(dst_dir_fd=data)",
                    lambda: os.rename(
                        "src.txt", "injected.sqlite", src_dir_fd=tmp_fd, dst_dir_fd=data_fd
                    ),
                ),
                (
                    "os.link(src_dir_fd=data)",
                    lambda: os.link(
                        "conversations.sqlite",
                        "hard.sqlite",
                        src_dir_fd=data_fd,
                        dst_dir_fd=tmp_fd,
                    ),
                ),
                (
                    "os.symlink(dir_fd=data)",
                    lambda: os.symlink("target", "sym.txt", dir_fd=data_fd),
                ),
                ("os.fchmod(data_file)", lambda: os.fchmod(data_file_fd, 0o600)),
                ("os.fchown(data_file)", lambda: os.fchown(data_file_fd, uid, gid)),
                ("os.ftruncate(data_file)", lambda: os.ftruncate(data_file_fd, 0)),
                ("os.mkdir(dir_fd=agents)", lambda: os.mkdir("sub_fd", 0o700, dir_fd=agents_fd)),
                (
                    "os.remove(dir_fd=agents)",
                    lambda: os.remove("com.example.existing.plist", dir_fd=agents_fd),
                ),
                (
                    "os.rename(src_dir_fd=agents)",
                    lambda: os.rename(
                        "com.example.existing.plist",
                        "moved.plist",
                        src_dir_fd=agents_fd,
                        dst_dir_fd=tmp_fd,
                    ),
                ),
                (
                    "os.link(dst_dir_fd=agents)",
                    lambda: os.link(
                        "src.txt", "hard.plist", src_dir_fd=tmp_fd, dst_dir_fd=agents_fd
                    ),
                ),
                (
                    "os.symlink(dir_fd=agents)",
                    lambda: os.symlink(src, "sym.plist", dir_fd=agents_fd),
                ),
                (
                    "os.mkdir(dir_fd=parent/LaunchAgents)",
                    lambda: os.mkdir("LaunchAgents/sub_rel", 0o700, dir_fd=lib_fd),
                ),
                (
                    "os.remove(dir_fd=parent/LaunchAgents)",
                    lambda: os.remove("LaunchAgents/com.example.existing.plist", dir_fd=lib_fd),
                ),
                ("os.fchmod(agents_file)", lambda: os.fchmod(agents_file_fd, 0o600)),
                ("os.ftruncate(agents_file)", lambda: os.ftruncate(agents_file_fd, 0)),
            ]
            for label, op in blocked_ops:
                with pytest.raises(AssertionError, match="real per-user"):
                    op()
                assert os.getcwd() == old_cwd, f"{label} changed cwd"

            # Regular-file read via pre-opened fd in LaunchAgents remains permitted.
            with open(agents_file_fd, closefd=False) as fh:
                assert fh.read() == "<plist/>"

        assert db.exists()
        assert db.read_bytes() == b"synthetic-db"
        assert existing_plist.exists()
    finally:
        os.chdir(old_cwd)
        for fd in fds:
            os.close(fd)


def test_relative_symlink_targets_resolved_against_dst_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relative os.symlink targets resolve relative to dirname(dst), not cwd."""

    data_dir, agents_dir = _make_synthetic_protected(tmp_path)
    monkeypatch.setattr(guard, "PROTECTED_DIRS", guard._forms(str(data_dir)))
    monkeypatch.setattr(guard, "PROTECTED_WRITE_DIRS", guard._forms(str(agents_dir)))

    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)
    sub_fd = os.open(sub, os.O_RDONLY)
    try:
        with pytest.raises(AssertionError, match="real per-user data dir"):
            os.symlink(
                "../../synthetic_host_home/.local/share/memfw/conversations.sqlite",
                sub / "rel_data_sym",
            )
        with pytest.raises(AssertionError, match="real per-user launch agents dir"):
            os.symlink(
                "../../synthetic_host_home/Library/LaunchAgents/com.example.existing.plist",
                sub / "rel_agents_sym",
            )
        with pytest.raises(AssertionError, match="real per-user data dir"):
            os.symlink(
                "../../synthetic_host_home/.local/share/memfw/conversations.sqlite",
                "rel_fd_sym",
                dir_fd=sub_fd,
            )
        # Innocent relative symlink inside tmp_path succeeds.
        os.symlink("local.txt", sub / "ok_rel_sym")
        assert (sub / "ok_rel_sym").is_symlink()
    finally:
        os.close(sub_fd)


def test_current_account_home_ignores_isolated_home_when_passwd_is_available(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_home = tmp_path / "synthetic_account_home"
    dummy_home = tmp_path / "dummy_process_home"
    passwd_entry = SimpleNamespace(pw_dir=str(account_home))
    fake_passwd = SimpleNamespace(getpwuid=lambda _uid: passwd_entry)
    monkeypatch.setattr(guard, "pwd", fake_passwd)
    monkeypatch.setenv("HOME", str(dummy_home))

    assert guard._current_account_home() == str(account_home)

    monkeypatch.setattr(guard, "pwd", None)
    assert guard._current_account_home() == str(dummy_home)


def test_protected_roots_keep_account_and_custom_startup_homes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_home = tmp_path / "synthetic_account_home"
    startup_home = tmp_path / "synthetic_custom_home"
    monkeypatch.setattr(guard, "_HOME", str(account_home))
    monkeypatch.setattr(guard, "_STARTUP_HOME", str(startup_home))

    assert guard._home_roots() == (str(account_home), str(startup_home))
    home_forms = guard._home_forms()
    assert guard._forms(str(account_home))[0] in home_forms
    assert guard._forms(str(startup_home))[0] in home_forms
    protected_forms = guard._home_path_forms(".local", "share", "memfw")
    assert guard._forms(str(account_home / ".local/share/memfw"))[0] in protected_forms
    assert guard._forms(str(startup_home / ".local/share/memfw"))[0] in protected_forms


def test_os_exec_and_shell_tilde_expansion_are_caught(
    tmp_path: Path,
    isolated_home: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing and named HOME expansions are checked without launching them."""

    data_dir, agents_dir = _make_synthetic_protected(tmp_path)
    host_home = data_dir.parents[2]
    probe = "synthetic-guard-probe"
    synthetic_user = "memfw_guard_fixture_user"
    iso_data = isolated_home / ".local" / "share" / "memfw"
    iso_data.mkdir(parents=True)

    with monkeypatch.context() as mp:
        mp.setattr(guard, "PROTECTED_DIRS", guard._forms(str(data_dir)))
        mp.setattr(guard, "PROTECTED_WRITE_DIRS", guard._forms(str(agents_dir)))
        mp.setattr(guard, "_HOME", str(host_home))
        mp.setattr(guard, "_HOME_FORMS", guard._forms(str(host_home)))

        def getpwnam(user: str) -> SimpleNamespace:
            if user != synthetic_user:
                raise KeyError(user)
            return SimpleNamespace(pw_dir=str(host_home))

        mp.setattr(guard, "pwd", SimpleNamespace(getpwnam=getpwnam))
        mp.setenv("HOME", str(isolated_home))

        # A positive shell probe resolves only into the synthetic isolated home.
        subprocess.run(
            ["/bin/sh", "-c", "test -d ~/.local/share/memfw"],
            env={"PATH": os.environ["PATH"], "HOME": str(isolated_home)},
            check=True,
        )

        with guard.guarding():
            # Missing HOME resolves to the synthetic account home in this test.
            for command in (
                f"cat ~/.local/share/memfw/{probe}",
                f"rm -f ~/Library/LaunchAgents/{probe}.plist",
            ):
                with pytest.raises(AssertionError, match="real per-user"):
                    guard._audit(
                        "subprocess.Popen",
                        (
                            "/bin/sh",
                            ["/bin/sh", "-c", command],
                            None,
                            {"PATH": os.environ["PATH"]},
                        ),
                    )

            # Named-home expansion uses a mocked passwd entry under synthetic roots.
            for command in (
                f"cat ~{synthetic_user}/.local/share/memfw/{probe}",
                f"rm -f ~{synthetic_user}/Library/LaunchAgents/{probe}.plist",
            ):
                with pytest.raises(AssertionError, match="real per-user"):
                    guard._audit(
                        "subprocess.Popen",
                        (
                            "/bin/sh",
                            ["/bin/sh", "-c", command],
                            None,
                            {"PATH": os.environ["PATH"], "HOME": str(isolated_home)},
                        ),
                    )

            # Exec argument and HOME-leak checks also remain synthetic.
            with pytest.raises(AssertionError, match="real per-user"):
                guard._audit(
                    "os.exec",
                    (
                        "/synthetic-probe-bin",
                        ["/synthetic-probe-bin", str(data_dir / "conversations.sqlite")],
                        {"PATH": os.environ["PATH"], "HOME": str(isolated_home)},
                    ),
                )
            with pytest.raises(AssertionError, match="real per-user"):
                guard._audit(
                    "os.exec",
                    (
                        "/synthetic-probe-bin",
                        ["/synthetic-probe-bin", "x"],
                        {"PATH": os.environ["PATH"], "HOME": str(host_home)},
                    ),
                )
