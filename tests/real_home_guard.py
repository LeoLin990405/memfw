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
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

try:
    import pwd
except ImportError:  # pragma: no cover - non-POSIX fallback
    pwd = None  # type: ignore[assignment]


def _current_account_home() -> str:
    """Resolve the account home independently of an isolated process HOME."""

    if pwd is not None:
        try:
            account_home = pwd.getpwuid(os.getuid()).pw_dir
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            pass
        else:
            if isinstance(account_home, str) and account_home:
                return os.path.abspath(account_home)
    return os.path.abspath(os.path.expanduser("~"))


#: Read once at import, before tests can change HOME. The passwd database keeps
#: the protected account identity stable while subprocess tests use isolated HOME.
_HOME = _current_account_home()
#: Preserve any custom process HOME that was configured when the guard loaded.
_STARTUP_HOME = os.path.abspath(os.path.expanduser("~"))
_DIR_NAMES = ("memfw", "fleet-memory")


def _forms(path: str) -> tuple[str, ...]:
    """``path`` as written (absolute) and with symlinks resolved, normalised."""

    # macOS normcase preserves case. Case aliases can bypass this guard on
    # insensitive volumes. Folding globally would misclassify sensitive mounts.
    try:
        plain = os.path.normcase(os.path.abspath(path))
    except (OSError, ValueError):
        return ()
    try:
        real = os.path.normcase(os.path.realpath(path))
    except (OSError, ValueError):
        return (plain,)
    return (plain,) if real == plain else (plain, real)


def _home_roots() -> tuple[str, ...]:
    """Include the account home and any distinct HOME supplied at startup."""

    return tuple(dict.fromkeys((_HOME, _STARTUP_HOME)))


def _home_path_forms(*parts: str) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(form for home in _home_roots() for form in _forms(os.path.join(home, *parts)))
    )


def _home_forms() -> tuple[str, ...]:
    return tuple(dict.fromkeys(form for home in _home_roots() for form in _forms(home)))


_HOME_FORMS: tuple[str, ...] = _home_forms()


def _reader_default_roots() -> tuple[str, ...]:
    """Every registered reader's ``default_roots``, taken from the registry.

    Derived, never hand-written: a reader added later is protected without
    touching this file. Readers only read their store, so these roots are
    raw, unredacted transcripts that must stay on the machine.
    """

    from memfw.history.sources import READERS

    relatives: list[str] = []
    for reader in READERS.values():
        for relative in reader.default_roots:
            if relative not in relatives:
                relatives.append(relative)
    if not relatives:
        raise ValueError("READERS declared no transcript roots")
    return tuple(relatives)


def _transcript_candidate(relative: str, home: str) -> str | None:
    """``relative`` as an absolute path under ``home``; ``None`` when unresolvable.

    ``~``/``~/…`` forms expand against the protected home root (never the
    ambient ``HOME``); ``~user`` forms use the passwd database.
    """

    raw = relative.strip()
    if not raw:
        return None
    if raw == "~" or raw.startswith(("~/", "~\\")):
        return os.path.abspath(os.path.join(home, raw[1:].lstrip("/\\")))
    if raw.startswith("~"):
        try:
            expanded = os.path.expanduser(raw)
        except (OSError, ValueError):
            return None
        return os.path.abspath(expanded) if os.path.isabs(expanded) else None
    if os.path.isabs(raw):
        return os.path.abspath(raw)
    return os.path.abspath(os.path.join(home, raw))


def transcript_root_forms(
    relatives: Iterable[str] | None = None,
    homes: Iterable[str] | None = None,
) -> tuple[str, ...]:
    """Absolute, resolved forms of reader transcript roots under ``homes``."""

    if relatives is None:
        relatives = _reader_default_roots()
    roots = tuple(homes) if homes is not None else _home_roots()
    forms: list[str] = []
    for relative in relatives:
        for home in roots:
            candidate = _transcript_candidate(relative, home)
            if candidate is None:
                raise ValueError(f"uncovered reader root: cannot resolve {relative!r}")
            for form in _forms(candidate):
                if form not in forms:
                    forms.append(form)
    return tuple(forms)


try:
    from memfw.history.sources import READERS, WORKER_HOMES, minimax

    _WORKER_DIRS = _home_path_forms(os.fspath(WORKER_HOMES))
    # A worker may start with HOME already pointing at the mirror.
    _startup = Path(_STARTUP_HOME)
    if _startup.name == "home" and _startup.parent.parent.match(os.fspath(WORKER_HOMES)):
        _WORKER_DIRS += _forms(str(_startup.parent.parent))

    TRANSCRIPT_ROOT_RELATIVES: tuple[str, ...] = _reader_default_roots()
    _index = Path(READERS["minimax"].default_roots[0]).parent / minimax._INDEX
    _INDEX_DIRS = _home_path_forms(str(_index.parent))
    PROTECTED_TRANSCRIPT_DIRS = transcript_root_forms(TRANSCRIPT_ROOT_RELATIVES)
    #: The autouse fixture refuses to run tests with incomplete protection.
    TRANSCRIPT_ROOTS_ERROR: str | None = None
except Exception as exc:  # pragma: no cover - a failed derivation must stay visible
    _WORKER_DIRS = ()
    _INDEX_DIRS = ()
    TRANSCRIPT_ROOT_RELATIVES = ()
    PROTECTED_TRANSCRIPT_DIRS = ()
    TRANSCRIPT_ROOTS_ERROR = f"{type(exc).__name__}: {exc}"

#: Each protected data dir (reads, listings, and writes blocked), absolute and resolved.
_BASE_PROTECTED_DIRS: tuple[str, ...] = tuple(
    dict.fromkeys(form for name in _DIR_NAMES for form in _home_path_forms(".local", "share", name))
)
PROTECTED_DIRS: tuple[str, ...] = tuple(
    dict.fromkeys(
        _BASE_PROTECTED_DIRS
        + PROTECTED_TRANSCRIPT_DIRS
        # MiniMax reads its runtime index beside the transcript root.
        + _INDEX_DIRS
    )
)
#: Protected per-user dirs where mutations are blocked while read-only listing remains allowed.
PROTECTED_WRITE_DIRS: tuple[str, ...] = _home_path_forms("Library", "LaunchAgents")

_WRITE_OPEN_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_READ_PATH_EVENTS = frozenset(
    {
        "os.listdir",
        "os.scandir",
        "os.walk",
        "os.fwalk",
        "glob.glob",
        "glob.glob/2",
        "pathlib.Path.glob",
        "pathlib.Path.rglob",
    }
)
_WRITE_ONE_DIR_FD_INDEX: dict[str, int] = {
    "os.remove": 1,
    "os.rmdir": 1,
    "os.mkdir": 2,
    "os.chmod": 2,
    "os.chown": 3,
    "os.utime": 3,
}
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
_PROCESS_EVENTS = frozenset({"subprocess.Popen", "os.posix_spawn", "os.exec", "os.system"})
#: All audit events inspected by the guard.
_PATH_EVENTS = (
    frozenset({"open"})
    | _READ_PATH_EVENTS
    | _WRITE_ONE_PATH_EVENTS
    | _WRITE_TWO_PATH_EVENTS
    | _PROCESS_EVENTS
)

_BOUNDARY_PREFIX = r"(?:^|[\s\"'=:(,;<>|&`])"
_BOUNDARY_SUFFIX = r"(?=$|[/\\\s\"':;),<>|&`])"
_TILDE_TOKEN_RE = re.compile(r"(^|[\s\"'=:(,;<>|&`])~([^/\s\"':;),<>|&`]*)(?=$|[/\s\"':;),<>|&`])")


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


def _resolve_dir_fd(fd: Any) -> str | None:
    if not isinstance(fd, int) or isinstance(fd, bool) or fd < 0:
        return None
    if fcntl is not None and hasattr(fcntl, "F_GETPATH"):
        try:
            buf = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024)
        except (OSError, ValueError):
            return None
        raw = os.fsdecode(bytes(buf).split(b"\0", 1)[0])
        return raw or None
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None


def _resolve_with_dir_fd(value: Any, dir_fd: Any = None) -> Any:
    if isinstance(value, int) and not isinstance(value, bool):
        return _resolve_dir_fd(value)
    if value is None:
        return None
    if not isinstance(dir_fd, int) or isinstance(dir_fd, bool) or dir_fd < 0:
        return value
    try:
        raw = os.fsdecode(os.fspath(value))
    except (TypeError, ValueError):
        return value
    if not raw or os.path.isabs(raw):
        return raw
    base = _resolve_dir_fd(dir_fd)
    if base is None:
        return value
    return os.path.join(base, raw)


def _extract_path(value: Any, *, home_override: str | None = None) -> str | None:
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
    if home_override is not None and (raw == "~" or raw.startswith("~/")):
        return home_override + raw[1:]
    try:
        return os.path.expanduser(raw)
    except (OSError, ValueError):
        return None


def _worker_home(path: str) -> str | None:
    """Match exactly one worker ID, including mirrors created after guard startup."""
    for base in _WORKER_DIRS:
        if path.startswith(base + os.sep):
            parts = path[len(base) + 1 :].split(os.sep, 2)
            if len(parts) >= 2 and parts[1] == "home":
                return os.path.join(base, parts[0], "home")
    return None


def _match_roots(
    value: Any,
    roots: tuple[str, ...],
    *,
    home_override: str | None = None,
) -> str | None:
    expanded = _extract_path(value, home_override=home_override)
    if expanded is None:
        return None
    all_roots = roots == _all_protected_dirs()
    for path in _forms(expanded):
        if roots is PROTECTED_DIRS or all_roots:
            if mirror := _worker_home(path):
                return mirror
        # A recursive mutation or child process can reach home via either parent.
        # Match only the parents themselves, never the sibling tmp subtree.
        if all_roots or roots is PROTECTED_WRITE_DIRS:
            if path in _WORKER_DIRS or os.path.dirname(path) in _WORKER_DIRS:
                return path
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


def _is_protected_write_open(args: tuple[Any, ...], candidate: Any) -> bool:
    if _is_write_open(args):
        return True
    flags = args[2] if len(args) > 2 else 0
    if isinstance(flags, int) and (flags & getattr(os, "O_DIRECTORY", 0)) != 0:
        return True
    expanded = _extract_path(candidate)
    if expanded is None:
        return False
    try:
        return os.path.isdir(expanded)
    except (OSError, ValueError):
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


def _resolve_tilde_user(user: str) -> str | None:
    if not user:
        return None
    home_name = Path(_HOME).name
    if home_name and user == home_name:
        return _HOME
    if pwd is not None:
        try:
            return os.path.abspath(pwd.getpwnam(user).pw_dir)
        except KeyError:
            return None
    return None


def _resolve_child_home(env: Any) -> str:
    if isinstance(env, Mapping):
        for key, val in env.items():
            try:
                if os.fsdecode(key) == "HOME":
                    raw = os.fsdecode(val)
                    return os.path.abspath(os.path.expanduser(raw)) if raw else _HOME
            except (TypeError, ValueError, OSError):
                continue
        return _HOME
    current = os.environ.get("HOME")
    if current:
        try:
            return os.path.abspath(os.path.expanduser(current))
        except (OSError, ValueError):
            return _HOME
    return _HOME


def _expand_shell_tildes(text: str, child_home: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        prefix, user = match.group(1), match.group(2)
        target = child_home if not user else _resolve_tilde_user(user)
        if not target:
            return match.group(0)
        return f"{prefix}{target}"

    return _TILDE_TOKEN_RE.sub(_replace, text)


def _text_matches_roots(
    value: Any,
    roots: tuple[str, ...],
    *,
    child_home: str | None = None,
) -> str | None:
    effective_home = _resolve_child_home(None) if child_home is None else child_home
    found = _match_roots(value, roots, home_override=effective_home)
    if found is not None:
        return found
    try:
        text = os.fsdecode(os.fspath(value))
    except (TypeError, ValueError):
        return None
    if "=" in text:
        found = _match_roots(text.split("=", 1)[1], roots, home_override=effective_home)
        if found is not None:
            return found
    home_forms = _forms(effective_home) or (effective_home,)
    for home_form in home_forms:
        norm = os.path.normcase(_expand_shell_tildes(text, home_form))
        for base in _WORKER_DIRS:
            sep = re.escape(os.sep)
            pattern = (
                rf"{_BOUNDARY_PREFIX}({re.escape(base)}{sep}[^{sep}]+{sep}home)"
                rf"{_BOUNDARY_SUFFIX}"
            )
            if match := re.search(pattern, norm):
                return match.group(1)
            # Unlike a mirror, a parent must end the shell token (allow trailing /).
            parent = (
                rf"{_BOUNDARY_PREFIX}({re.escape(base)}(?:{sep}[^{sep}\s\"':;),<>|&`]+)?)"
                rf"{sep}*(?=$|[\s\"':;),<>|&`])"
            )
            if match := re.search(parent, norm):
                return match.group(1)
        for root in roots:
            if re.search(rf"{_BOUNDARY_PREFIX}{re.escape(root)}{_BOUNDARY_SUFFIX}", norm):
                return root
    return None


def _current_home_is_isolated() -> bool:
    current = os.environ.get("HOME")
    if not current:
        return False
    return not any(form in _HOME_FORMS for form in _forms(current))


def _check_env_mapping(
    env: Mapping[Any, Any],
    event: str,
    roots: tuple[str, ...],
    *,
    child_home: str,
) -> str | None:
    home_isolated = _current_home_is_isolated()
    for key, val in env.items():
        try:
            key_text = os.fsdecode(key)
            val_text = os.fsdecode(val)
        except (TypeError, ValueError):
            continue
        found = _text_matches_roots(val_text, roots, child_home=child_home)
        if found is None and os.pathsep in val_text:
            for part in val_text.split(os.pathsep):
                found = _match_roots(part, roots, home_override=child_home)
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
        found = _text_matches_roots(args[0], roots, child_home=_resolve_child_home(None))
        return _format_violation(found, event) if found is not None else None

    # subprocess.Popen: (executable, argv, cwd, env)
    # os.posix_spawn / os.exec: (path, argv, env)
    executable = args[0]
    argv = args[1] if len(args) > 1 else ()
    cwd = args[2] if event == "subprocess.Popen" and len(args) > 2 else None
    env = (
        args[3]
        if event == "subprocess.Popen" and len(args) > 3
        else (args[2] if event in {"os.posix_spawn", "os.exec"} and len(args) > 2 else None)
    )
    child_home = _resolve_child_home(env)

    for candidate in (executable, cwd):
        found = _match_roots(candidate, roots, home_override=child_home)
        if found is not None:
            return _format_violation(found, event)

    items = [argv] if isinstance(argv, (str, bytes, os.PathLike)) else (argv or ())
    for item in items:
        found = _text_matches_roots(item, roots, child_home=child_home)
        if found is not None:
            return _format_violation(found, event)

    if isinstance(env, Mapping):
        return _check_env_mapping(env, event, roots, child_home=child_home)
    return None


def _check_symlink_event(args: tuple[Any, ...], roots: tuple[str, ...]) -> str | None:
    if len(args) < 2:
        return None
    dir_fd = args[2] if len(args) > 2 else None
    resolved_dst = _resolve_with_dir_fd(args[1], dir_fd)
    found = _match_roots(resolved_dst, roots)
    if found is not None:
        return _format_violation(found, "os.symlink")
    src = args[0]
    found = _match_roots(src, roots)
    if found is not None:
        return _format_violation(found, "os.symlink")
    try:
        src_raw = os.fsdecode(os.fspath(src))
        dst_raw = os.fsdecode(os.fspath(resolved_dst))
    except (TypeError, ValueError):
        return None
    if src_raw and dst_raw and not os.path.isabs(src_raw) and not src_raw.startswith("~"):
        for parent_fn in (os.path.abspath, os.path.realpath):
            try:
                dst_parent = os.path.dirname(parent_fn(dst_raw))
            except (OSError, ValueError):
                continue
            found = _match_roots(os.path.join(dst_parent, src_raw), roots)
            if found is not None:
                return _format_violation(found, "os.symlink")
    return None


def _check_event(event: str, args: tuple[Any, ...]) -> str | None:
    if event == "open":
        candidate = _resolve_with_dir_fd(args[0])
        found = _match_roots(candidate, PROTECTED_DIRS)
        if found is not None:
            return _format_violation(found, event)
        found_write = _match_roots(candidate, PROTECTED_WRITE_DIRS)
        if found_write is not None and _is_protected_write_open(args, candidate):
            return _format_violation(found_write, event)
        return None
    if event in _READ_PATH_EVENTS:
        target = _resolve_with_dir_fd(args[0]) if event in {"os.listdir", "os.scandir"} else args[0]
        found = _match_roots(target, PROTECTED_DIRS)
        return _format_violation(found, event) if found is not None else None
    if event in _WRITE_ONE_PATH_EVENTS:
        fd_idx = _WRITE_ONE_DIR_FD_INDEX.get(event)
        dir_fd = args[fd_idx] if fd_idx is not None and len(args) > fd_idx else None
        target = _resolve_with_dir_fd(args[0], dir_fd)
        found = _match_roots(target, _all_protected_dirs())
        return _format_violation(found, event) if found is not None else None
    if event in _WRITE_TWO_PATH_EVENTS:
        roots = _all_protected_dirs()
        if event == "os.symlink":
            return _check_symlink_event(args, roots)
        if len(args) < 2:
            return None
        if event in {"os.rename", "os.link"}:
            src_dir_fd = args[2] if len(args) > 2 else None
            dst_dir_fd = args[3] if len(args) > 3 else None
            candidates = (
                _resolve_with_dir_fd(args[0], src_dir_fd),
                _resolve_with_dir_fd(args[1], dst_dir_fd),
            )
        else:
            candidates = args[:2]
        for value in candidates:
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
    for variable in ("TMPDIR", "TEMP", "TMP"):
        tmpdir = os.environ.get(variable)
        if tmpdir and any(_worker_home(path) for path in _forms(tmpdir)):
            raise AssertionError(f"{variable} 落在受保护的 worker home 镜像内: {tmpdir}")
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
        raise AssertionError(f"Path.home() ({actual_home}) != isolated_home ({isolated_home})")
    expanded_home = os.path.normcase(os.path.abspath(os.path.expanduser("~")))
    expected_home = os.path.normcase(os.path.abspath(str(isolated_home)))
    if expanded_home != expected_home:
        raise AssertionError(
            f"expanduser('~') ({expanded_home}) != isolated_home ({expected_home})"
        )
    if any(form in _HOME_FORMS for form in _forms(str(isolated_home))):
        raise AssertionError(f"isolated_home ({isolated_home}) resolves to the real per-user HOME")
    if _match_roots(isolated_home, _all_protected_dirs()) is not None:
        raise AssertionError(f"isolated_home ({isolated_home}) falls inside a protected directory")
    if not is_guard_active():
        raise AssertionError("real_home_guard must remain active for the entire test")
    baseline = _epoch_start if since is None else since
    if _guard_epoch != baseline.epoch:
        raise AssertionError("real_home_guard epoch changed unexpectedly during the test")
    if _bypass_count != baseline.bypasses:
        raise AssertionError("inspecting_real_home() bypassed real_home_guard during the test")
    if _violation_count != baseline.violations:
        delta = _violation_count - baseline.violations
        details = "; ".join(msg for idx, msg in _recent_violations if idx > baseline.violations)
        raise AssertionError(
            f"real_home_guard recorded {delta} violation(s) during the test: {details}"
        )
