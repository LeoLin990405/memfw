"""The conftest guard: no test may touch the real per-user data dirs."""

from __future__ import annotations

import inspect
import os
import runpy
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

import tests.real_home_guard as guard
from memfw.conversations.adapter import data_dir
from memfw.conversations.worker import state_path
from memfw.history import sources
from memfw.history.sources import minimax
from tests.real_home_guard import PROTECTED_DIRS, inspecting_real_home, protected_path

#: Under a protected dir, inside a subdir that does not exist: even without
#: the guard nothing could be created there.
PROBE = "guard-probe-does-not-exist"


@pytest.mark.parametrize("root", PROTECTED_DIRS)
def test_open_under_a_protected_dir_fails(root: str) -> None:
    target = os.path.join(root, PROBE, "x.txt")
    with pytest.raises(AssertionError, match="real per-user data dir"):
        open(target)  # noqa: SIM115 - the call itself is what is guarded


@pytest.mark.parametrize("root", PROTECTED_DIRS)
def test_sqlite_under_a_protected_dir_fails(root: str) -> None:
    target = os.path.join(root, PROBE, "x.sqlite")
    with pytest.raises(AssertionError, match="real per-user data dir"):
        sqlite3.connect(target)
    with pytest.raises(AssertionError, match="real per-user data dir"):
        sqlite3.connect(f"file:{target}?mode=ro", uri=True)


def test_protected_path_classification(tmp_path: Path) -> None:
    root = PROTECTED_DIRS[0]
    assert protected_path(root) == root
    assert protected_path(os.path.join(root, "a", "b")) == root
    assert protected_path(root + "-other") is None
    assert protected_path(tmp_path / "x") is None
    assert protected_path(3) is None
    assert protected_path(":memory:") is None


def test_the_default_worker_state_is_covered(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 2026-11 leak: worker state resolved under the real HOME. Resolution only."""

    monkeypatch.setenv("HOME", str(Path(PROTECTED_DIRS[0]).parents[2]))
    assert protected_path(data_dir()) is not None
    assert protected_path(state_path({})) is not None


def test_isolated_tmp_home_is_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    target = state_path({})
    target.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(target).close()
    assert target.exists()


@pytest.mark.parametrize("root", PROTECTED_DIRS)
def test_symlink_and_utime_into_a_protected_dir_fail(root: str, tmp_path: Path) -> None:
    link = tmp_path / "link"
    with pytest.raises(AssertionError, match="real per-user data dir"):
        os.symlink(os.path.join(root, PROBE), link)
    assert not link.exists() and not link.is_symlink()
    with pytest.raises(AssertionError, match="real per-user data dir"):
        os.utime(os.path.join(root, PROBE, "x"))


def test_a_symlink_into_a_protected_dir_is_resolved(tmp_path: Path) -> None:
    """A tmp symlink pointing at a protected dir is caught by its resolved form."""

    root = PROTECTED_DIRS[0]
    with inspecting_real_home():  # creating the link itself is the setup
        link = tmp_path / "sneaky"
        link.symlink_to(root, target_is_directory=True)
    assert protected_path(link / PROBE / "x") is not None
    with pytest.raises(AssertionError, match="real per-user data dir"):
        open(link / PROBE / "x")  # noqa: SIM115


# --- Raw transcript roots under the real HOME ---------------------------------


def test_minimax_runtime_index_is_blocked() -> None:
    relative = Path(sources.READERS["minimax"].default_roots[0]).parent / minimax._INDEX
    for home in guard._home_roots():
        with pytest.raises(AssertionError, match="real per-user data dir"):
            sys.audit("open", Path(home) / relative, "r", os.O_RDONLY)


def test_worker_home_is_blocked() -> None:
    for home in guard._home_roots():
        mirror = Path(home) / sources.WORKER_HOMES / PROBE / "home"
        target = mirror / sources.READERS["claude"].default_roots[0] / "session.jsonl"
        with pytest.raises(AssertionError, match="real per-user data dir"):
            sys.audit("open", target, "r", os.O_RDONLY)
        with pytest.raises(AssertionError, match="real per-user data dir"):
            sys.audit("os.system", f'cat "{target}"')


@pytest.mark.parametrize("inside", [False, True])
def test_worker_tmpdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inside: bool) -> None:
    base = tmp_path / sources.WORKER_HOMES
    worker = base / PROBE
    mirror = worker / "home"
    temp = (mirror if inside else worker) / "tmp"
    mirror.mkdir(parents=True)
    temp.mkdir()
    with monkeypatch.context() as patch:
        patch.setenv("HOME", str(tmp_path))
        patch.setattr(sys, "addaudithook", lambda hook: None)
        state = runpy.run_path(guard.__file__)
    for name in ("PROTECTED_DIRS", "_WORKER_DIRS"):
        monkeypatch.setattr(guard, name, state[name])
    assert protected_path(mirror) is not None
    monkeypatch.setenv("HOME", str(mirror))
    monkeypatch.setenv("TMPDIR", str(temp))
    monkeypatch.setattr(tempfile, "tempdir", None)
    if inside:
        with pytest.raises(AssertionError, match="TMPDIR 落在受保护的 worker home 镜像内"):
            with guard.guarding():
                pytest.fail("unsafe TMPDIR accepted")
    else:
        with guard.guarding(), tempfile.TemporaryDirectory(prefix="pytest-of-") as directory:
            assert Path(directory).parent.samefile(temp)
            (Path(directory) / "uv-test.lock").touch()


def test_worker_startup_with_sibling_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worker = tmp_path / sources.WORKER_HOMES / PROBE
    mirror = worker / "home"
    temp = worker / "tmp"
    temp.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(mirror))
    monkeypatch.setenv("TMPDIR", str(temp))
    monkeypatch.setattr(tempfile, "tempdir", None)
    with monkeypatch.context() as patch:
        patch.setattr(sys, "addaudithook", lambda hook: None)
        state = runpy.run_path(guard.__file__)
    assert state["TRANSCRIPT_ROOTS_ERROR"] is None
    for name in ("_STARTUP_HOME", "_WORKER_DIRS", "PROTECTED_DIRS", "PROTECTED_WRITE_DIRS"):
        monkeypatch.setattr(guard, name, state[name])

    # A reader-specific root alone would not protect an arbitrary file in the mirror.
    assert protected_path(mirror / "unregistered") == str(mirror)
    with guard.guarding(), tempfile.TemporaryDirectory(prefix="pytest-of-") as directory:
        assert Path(directory).parent.samefile(temp)
        _assert_reader_roots_protected()
    assert not mirror.exists()


@pytest.mark.parametrize("variable", ["TMPDIR", "TEMP", "TMP"])
def test_worker_temp_symlink_stops_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    base = tmp_path / sources.WORKER_HOMES
    mirror = base / PROBE / "home"
    mirror.mkdir(parents=True)
    link = tmp_path / "temp-link"
    link.symlink_to(mirror, target_is_directory=True)
    monkeypatch.setattr(guard, "_WORKER_DIRS", guard._forms(str(base)))
    monkeypatch.setenv(variable, str(link))
    before = guard.guard_provenance()
    with pytest.raises(AssertionError, match=f"{variable} 落在受保护的 worker home 镜像内"):
        with guard.guarding():
            pytest.fail(f"unsafe {variable} accepted")
    assert guard.guard_provenance() == before


@pytest.mark.parametrize("worker_id", ["", PROBE])
def test_worker_parent_operations(worker_id: str) -> None:
    base = Path(guard._HOME) / sources.WORKER_HOMES
    parent = base / worker_id
    for event, args in (
        ("open", (parent, "w", os.O_WRONLY)),
        ("shutil.rmtree", (parent,)),
        ("os.rename", (parent, "other")),
        ("shutil.copytree", (parent, "other")),
        ("subprocess.Popen", ("cp", ["cp", "-r", parent, "other"], None, None)),
        ("subprocess.Popen", ("cat", ["cat", "home/session"], parent, None)),
        ("os.system", (f'grep -r needle "{parent}/"',)),
    ):
        with pytest.raises(AssertionError, match="real per-user data dir"):
            sys.audit(event, *args)

    sys.audit("os.listdir", parent)
    temp = base / PROBE / "tmp"
    sys.audit("shutil.rmtree", temp)
    sys.audit("subprocess.Popen", "ls", ["ls", temp], temp, None)
    sys.audit("os.system", f'ls "{temp}/pytest-of-user"')


@pytest.mark.parametrize("problem", ["empty", "missing", "invalid"])
def test_incomplete_registry_stops_fixture(monkeypatch: pytest.MonkeyPatch, problem: str) -> None:
    from tests.conftest import guard_real_home

    if problem == "missing":
        monkeypatch.delattr(sources, "READERS")
    elif problem == "empty":
        monkeypatch.setattr(sources, "READERS", {})
    else:
        monkeypatch.setattr(sources.READERS["claude"], "default_roots", ("   ",))
    # Exercise import-time derivation without installing a second permanent audit hook.
    with monkeypatch.context() as patch:
        patch.setattr(sys, "addaudithook", lambda hook: None)
        state = runpy.run_path(guard.__file__)
    error = state["TRANSCRIPT_ROOTS_ERROR"]
    assert error and ("READERS" in error if problem != "invalid" else "ValueError" in error)
    monkeypatch.setattr(guard, "TRANSCRIPT_ROOTS_ERROR", error)
    with pytest.raises(AssertionError, match="incomplete real-home protection"):
        next(inspect.unwrap(guard_real_home)())


@pytest.mark.parametrize("relative", ["~nosuchuser_zz/logs", "   "])
def test_unresolvable_reader_root_is_uncovered(
    relative: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memfw.history.sources import READERS

    monkeypatch.setattr(os.path, "expanduser", lambda path: path)
    monkeypatch.setattr(READERS["claude"], "default_roots", (relative,))
    with pytest.raises(ValueError) as error:
        guard.transcript_root_forms()
    assert repr(relative) in str(error.value)
    with pytest.raises(AssertionError) as uncovered:
        _expected_transcript_roots()
    assert repr(relative) in str(uncovered.value)


def _normalise_transcript_root(relative: str, home: Path) -> Path | None:
    """``relative`` as an absolute path under ``home``, normalised independently.

    Deliberately not the guard's own helper: this is the expectation side of the
    comparison, so it must not inherit the guard's normalisation bugs.
    """

    raw = relative.strip()
    if not raw:
        return None
    if raw == "~":
        return home
    if raw.startswith("~/"):
        return home / raw[2:]
    if raw.startswith("~"):
        expanded = Path(os.path.expanduser(raw))
        return expanded if expanded.is_absolute() else None
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else home / candidate


def _expected_transcript_roots() -> list[tuple[str, str, Path]]:
    """(agent, relative, absolute) for every root the reader registry declares."""

    from memfw.history.sources import READERS

    homes = [Path(home) for home in guard._home_roots()]
    expected: list[tuple[str, str, Path]] = []
    for agent, reader in READERS.items():
        for relative in reader.default_roots:
            for home in homes:
                candidate = _normalise_transcript_root(relative, home)
                assert candidate is not None, f"uncovered reader root: {agent}:{relative!r}"
                expected.append((agent, relative, candidate))
    return expected


def test_reader_default_roots_are_protected() -> None:
    _assert_reader_roots_protected()


def _assert_reader_roots_protected() -> None:
    """The protection table covers every registered reader's default_roots.

    Derived from the registry on both sides, so a reader added later cannot
    silently reopen the hole; protection is path-based, so a root that does not
    exist on this machine is still required to be covered.
    """

    from memfw.history.sources import READERS

    assert READERS, "no reader is registered: the protection table cannot be verified"
    assert guard.TRANSCRIPT_ROOTS_ERROR is None, (
        f"reader registry could not be read, protection is incomplete: "
        f"{guard.TRANSCRIPT_ROOTS_ERROR}"
    )

    expected = _expected_transcript_roots()
    assert expected, "reader registry declared no default_roots"

    uncovered: list[str] = []
    for agent, relative, candidate in expected:
        if guard.protected_path(candidate) is None:
            uncovered.append(f"{agent}:{relative} -> {candidate}")
            continue
        # A dynamic worker mirror can cover the reader before any static root.
        # Probe a read-only file open without touching the filesystem.
        with pytest.raises(AssertionError, match="real per-user data dir"):
            sys.audit("open", candidate / PROBE, "r", os.O_RDONLY)
    assert not uncovered, "reader transcript roots missing from the protection table: " + "; ".join(
        uncovered
    )


def test_reading_a_real_home_transcript_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real-HOME-shaped transcript root is unreadable, while stat probing stays free.

    The fake HOME lives in ``tmp_path``: no real user session file is opened.
    """

    from memfw.history.sources import READERS

    reader = next(iter(READERS.values()))
    relative = reader.default_roots[0]

    fake_home = tmp_path / "synthetic_real_home"
    root = _normalise_transcript_root(relative, fake_home)
    assert root is not None, f"unresolvable reader root {relative!r}"
    root.mkdir(parents=True)
    transcript = root / "session.jsonl"
    transcript.write_text('{"role": "user"}\n', encoding="utf-8")
    outside = fake_home / "unrelated"
    outside.mkdir()
    (outside / "note.txt").write_text("not a transcript", encoding="utf-8")

    assert guard.protected_path(transcript) is None, "fake HOME must start unprotected"

    forms = guard.transcript_root_forms([relative], [str(fake_home)])
    assert forms, "guard derived no transcript root for the fake HOME"
    monkeypatch.setattr(
        guard,
        "PROTECTED_DIRS",
        tuple(dict.fromkeys(guard.PROTECTED_DIRS + forms)),
    )
    assert guard.protected_path(transcript) is not None

    size_before = transcript.stat().st_size

    # Read-only probing (stat / is_dir) stays allowed: readers and tests may
    # still ask whether a root exists.
    assert root.is_dir()
    assert transcript.stat().st_size == size_before

    for action in (
        lambda: open(transcript),  # noqa: SIM115 - the call itself is what is guarded
        lambda: open(transcript, "w"),  # noqa: SIM115
        lambda: os.listdir(root),
        lambda: list(root.glob("*")),
    ):
        with pytest.raises(AssertionError, match="real per-user data dir"):
            action()

    assert transcript.stat().st_size == size_before
    # Nothing outside the transcript root is over-blocked.
    assert (outside / "note.txt").read_text(encoding="utf-8") == "not a transcript"
