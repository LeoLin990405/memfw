"""Guard against tests touching real per-user data or launch-agent dirs (one module instance).

Imported as ``tests.real_home_guard`` everywhere (``conftest.py`` and tests), so
the switch, provenance counters, and audit hook exist once per process.
"""

from __future__ import annotations

import os
import re
import sys
import threading
from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

#: The real HOME's live data (memfw's conversation store and worker state, the
#: fleet-memory deployment). Read once at import, before any test changes HOME.
_HOME = os.path.abspath(os.path.expanduser("~"))
_DIR_NAMES = ("memfw", "fleet-memory")


def _forms(path: str) -> tuple[str, ...]:
    """``path`` as written (absolute) and with symlinks resolved, normalised."""

    try:
        plain = os.path.normcase(os.path.abspath(path))
    except (OSError, ValueError):
        return ()
    try:
        real = os.path.normcase(os.path.realpath(path))
    except (OSError, ValueError):
        return (plain,)
    return (plain,) if real == plain else (plain, real)


_HOME_FORMS: tuple[str, ...] = _forms(_HOME)

#: Each protected data dir (reads, listings, and writes blocked), absolute and resolved.
PROTECTED_DIRS: tuple[str, ...] = tuple(
    dict.fromkeys(
        form for name in _DIR_NAMES for form in _forms(os.path.join(_HOME, ".local", "share", name))
    )
)
#: Protected per-user dirs where mutations are blocked while read-only listing remains allowed.
PROTECTED_WRITE_DIRS: tuple[str, ...] = tuple(
    dict.fromkeys(_forms(os.path.join(_HOME, "Library", "LaunchAgents")))
)

_WRITE_OPEN_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_READ_PATH_EVENTS = frozenset(
    {
        "os.listdir",
        "os.scandir",
        "os.walk",
        "glob.glob",
        "glob.glob/2",
        "pathlib.Path.glob",
        "pathlib.Path.rglob",
    }
)
_WRITE_ONE_PATH_EVENTS = frozenset(
    {
        "sqlite3.connect",
        "os.mkdir",
        "os.remove",
        "os.rmdir",
        "os.truncate",
        "os.chmod",
        "os.lchmod",
        "os.chflags",
        "os.lchflags",
        "os.chown",
        "os.lchown",
        "os.utime",
        "os.chdir",
        "shutil.rmtree",
        "shutil.chown",
    }
)
_WRITE_TWO_PATH_EVENTS = frozenset(
    {
        "os.rename",
        "os.symlink",
        "os.link",
        "shutil.copyfile",
        "shutil.copytree",
        "shutil.move",
        "shutil.copystat",
        "shutil.copymode",
    }
)
_PROCESS_EVENTS = frozenset({"subprocess.Popen", "os.posix_spawn", "os.system"})
#: All audit events inspected by the guard.
_PATH_EVENTS = (
    frozenset({"open"})
    | _READ_PATH_EVENTS
    | _WRITE_ONE_PATH_EVENTS
    | _WRITE_TWO_PATH_EVENTS
    | _PROCESS_EVENTS
)


@dataclass(frozen=True)
class GuardProvenance:
    """In-process snapshot of guard state, violations, and bypasses for a test window."""

    epoch: int
    violations: int
    bypasses: int


_guard_active = False
_guard_depth = 0
_guard_epoch = 0
_violation_count = 0
_bypass_count = 0
_epoch_start = GuardProvenance(epoch=0, violations=0, bypasses=0)
_recent_violations: deque[tuple[int, str]] = deque(maxlen=32)
_checking_local = threading.local()


def _all_protected_dirs() -> tuple[str, ...]:
    return PROTECTED_DIRS + PROTECTED_WRITE_DIRS


def _match_roots(value: Any, roots: tuple[str, ...]) -> str | None:
    if isinstance(value, int) or value is None:
        return None
    try:
        raw = os.fsdecode(os.fspath(value))
    except (TypeError, ValueError):
        return None
    if not raw or raw == ":memory:" or raw.startswith("file::memory:"):
        return None
    if raw.startswith("file:"):
        raw = unquote(raw[5:].split("?", 1)[0])
        if raw.startswith("//localhost/"):
            raw = raw[len("//localhost") :]
    try:
        expanded = os.path.expanduser(raw)
    except (OSError, ValueError):
        return None
    for path in _forms(expanded):
        for root in roots:
            if path == root or path.startswith(root + os.sep):
                return root
    return None


def protected_path(value: Any, *, roots: tuple[str, ...] | None = None) -> str | None:
    """The protected dir ``value`` falls under, else ``None`` (fds and odd values: ``None``).

    Both forms of ``value`` are compared with both forms of each dir, so a
    symlink into a protected dir (or a symlinked HOME) is caught too.
    """

    return _match_roots(value, PROTECTED_DIRS if roots is None else roots)


def _is_write_open(args: tuple[Any, ...]) -> bool:
    mode = args[1] if len(args) > 1 else None
    flags = args[2] if len(args) > 2 else 0
    if isinstance(mode, str) and any(ch in mode for ch in ("w", "a", "x", "+")):
        return True
    if isinstance(flags, int):
        return (flags & os.O_ACCMODE) != os.O_RDONLY or (flags & _WRITE_OPEN_FLAGS) != 0
    return False


def _format_violation(root: str, event: str) -> str:
    if root in PROTECTED_WRITE_DIRS and root not in PROTECTED_DIRS:
        return (
            f"test modified the real per-user launch agents dir {root} ({event}); "
            "isolate HOME (the isolated_home fixture) or pass a tmp path"
        )
    return (
        f"test touched the real per-user data dir {root} ({event}); "
        "isolate HOME (the isolated_home fixture) or pass a tmp path"
    )


def _text_matches_roots(value: Any, roots: tuple[str, ...]) -> str | None:
    found = _match_roots(value, roots)
    if found is not None:
        return found
    try:
        text = os.fsdecode(os.fspath(value))
    except (TypeError, ValueError):
        return None
    if "=" in text:
        found = _match_roots(text.split("=", 1)[1], roots)
        if found is not None:
            return found
    norm = os.path.normcase(text)
    for root in roots:
        if re.search(rf"(?:^|[\s\"'=:(,]){re.escape(root)}(?=$|[/\\\s\"':;),])", norm):
            return root
    return None


def _current_home_is_isolated() -> bool:
    current = os.environ.get("HOME")
    if not current:
        return False
    return not any(form in _HOME_FORMS for form in _forms(current))


def _check_env_mapping(env: Mapping[Any, Any], event: str, roots: tuple[str, ...]) -> str | None:
    home_isolated = _current_home_is_isolated()
    for key, val in env.items():
        try:
            key_text = os.fsdecode(key)
            val_text = os.fsdecode(val)
        except (TypeError, ValueError):
            continue
        found = _text_matches_roots(val_text, roots)
        if found is None and os.pathsep in val_text:
            for part in val_text.split(os.pathsep):
                found = _match_roots(part, roots)
                if found is not None:
                    break
        if found is not None:
            return _format_violation(found, event)
        if key_text == "HOME" and home_isolated:
            try:
                expanded = os.path.expanduser(val_text)
            except (OSError, ValueError):
                continue
            if any(form in _HOME_FORMS for form in _forms(expanded)):
                return (
                    f"test leaked the real per-user HOME into child process ({event}); "
                    "keep HOME isolated to tmp_path"
                )
    return None


def _check_process_event(event: str, args: tuple[Any, ...]) -> str | None:
    roots = _all_protected_dirs()
    if event == "os.system":
        found = _text_matches_roots(args[0], roots)
        return _format_violation(found, event) if found is not None else None

    # subprocess.Popen: (executable, argv, cwd, env); os.posix_spawn: (path, argv, env)
    executable = args[0]
    argv = args[1] if len(args) > 1 else ()
    cwd = args[2] if event == "subprocess.Popen" and len(args) > 2 else None
    env = (
        args[3]
        if event == "subprocess.Popen" and len(args) > 3
        else (args[2] if event == "os.posix_spawn" and len(args) > 2 else None)
    )

    for candidate in (executable, cwd):
        found = _match_roots(candidate, roots)
        if found is not None:
            return _format_violation(found, event)

    items = [argv] if isinstance(argv, (str, bytes, os.PathLike)) else (argv or ())
    for item in items:
        found = _text_matches_roots(item, roots)
        if found is not None:
            return _format_violation(found, event)

    if isinstance(env, Mapping):
        return _check_env_mapping(env, event, roots)
    return None


def _check_event(event: str, args: tuple[Any, ...]) -> str | None:
    if event == "open":
        roots = _all_protected_dirs() if _is_write_open(args) else PROTECTED_DIRS
        found = _match_roots(args[0], roots)
        return _format_violation(found, event) if found is not None else None
    if event in _READ_PATH_EVENTS:
        found = _match_roots(args[0], PROTECTED_DIRS)
        return _format_violation(found, event) if found is not None else None
    if event in _WRITE_ONE_PATH_EVENTS:
        found = _match_roots(args[0], _all_protected_dirs())
        return _format_violation(found, event) if found is not None else None
    if event in _WRITE_TWO_PATH_EVENTS:
        roots = _all_protected_dirs()
        for value in args[:2]:
            found = _match_roots(value, roots)
            if found is not None:
                return _format_violation(found, event)
        return None
    if event in _PROCESS_EVENTS:
        return _check_process_event(event, args)
    return None


def _audit(event: str, args: tuple[Any, ...]) -> None:
    global _violation_count
    if (
        not _guard_active
        or getattr(_checking_local, "active", False)
        or event not in _PATH_EVENTS
        or not args
    ):
        return
    _checking_local.active = True
    try:
        message = _check_event(event, args)
    finally:
        _checking_local.active = False
    if message is not None:
        _violation_count += 1
        _recent_violations.append((_violation_count, message))
        raise AssertionError(message)


sys.addaudithook(_audit)  # cannot be removed; ``_guard_active`` switches it


def is_guard_active() -> bool:
    """Whether the real-home audit hook is currently enforcing."""

    return _guard_active and _guard_depth >= 1


def guard_provenance() -> GuardProvenance:
    """Current in-process provenance counters for the active guard."""

    return GuardProvenance(
        epoch=_guard_epoch,
        violations=_violation_count,
        bypasses=_bypass_count,
    )


@contextmanager
def guarding() -> Iterator[GuardProvenance]:
    """Enable the real-home audit guard for the enclosed scope (re-entrant)."""

    global _guard_active, _guard_depth, _guard_epoch, _epoch_start
    _guard_depth += 1
    if _guard_depth == 1:
        _guard_epoch += 1
        _epoch_start = guard_provenance()
    was = _guard_active
    _guard_active = True
    try:
        yield _epoch_start
    finally:
        _guard_depth -= 1
        _guard_active = was


@contextmanager
def inspecting_real_home() -> Iterator[None]:
    """Temporarily suspend the guard (strictly for guard self-test setup; increments bypasses)."""

    global _guard_active, _bypass_count
    was = _guard_active
    if was:
        _bypass_count += 1
    _guard_active = False
    try:
        yield
    finally:
        _guard_active = was


def assert_real_home_untouched(
    isolated_home: Path,
    *,
    since: GuardProvenance | None = None,
) -> None:
    """Assert HOME stayed isolated and zero guarded accesses or bypasses occurred in-process."""

    actual_home = Path.home()
    if actual_home != isolated_home:
        raise AssertionError(
            f"Path.home() ({actual_home}) != isolated_home ({isolated_home})"
        )
    expanded_home = os.path.normcase(os.path.abspath(os.path.expanduser("~")))
    expected_home = os.path.normcase(os.path.abspath(str(isolated_home)))
    if expanded_home != expected_home:
        raise AssertionError(
            f"expanduser('~') ({expanded_home}) != isolated_home ({expected_home})"
        )
    if any(form in _HOME_FORMS for form in _forms(str(isolated_home))):
        raise AssertionError(
            f"isolated_home ({isolated_home}) resolves to the real per-user HOME"
        )
    if _match_roots(isolated_home, _all_protected_dirs()) is not None:
        raise AssertionError(
            f"isolated_home ({isolated_home}) falls inside a protected directory"
        )
    if not is_guard_active():
        raise AssertionError("real_home_guard must remain active for the entire test")
    baseline = _epoch_start if since is None else since
    if _guard_epoch != baseline.epoch:
        raise AssertionError("real_home_guard epoch changed unexpectedly during the test")
    if _bypass_count != baseline.bypasses:
        raise AssertionError(
            "inspecting_real_home() bypassed real_home_guard during the test"
        )
    if _violation_count != baseline.violations:
        delta = _violation_count - baseline.violations
        details = "; ".join(
            msg for idx, msg in _recent_violations if idx > baseline.violations
        )
        raise AssertionError(
            f"real_home_guard recorded {delta} violation(s) during the test: {details}"
        )
