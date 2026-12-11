"""Bounded, fail-open command boundary for the three native runtime hooks."""

from __future__ import annotations

import json
import math
import os
import re
import select
import signal
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from types import FrameType
from typing import TextIO

from .hook_state import HookFailure, _BlockedDeadline, enqueue, is_agent_path, record_degraded
from .ports.usage import SESSION_REF_RULE, validate_compat_app_name

_OPTIONS = frozenset(
    {
        "root",
        "agent",
        "timeout",
        "max-bytes",
        "clearance",
        "session-ref",
        "session-from-stdin",
        "on-fail",
        "state-dir",
    }
)
_CLEARANCE = frozenset({"public", "shared"})
_FAILURES = frozenset(
    {
        "bad_args",
        "no_vault",
        "vault_unreadable",
        "remote_not_allowed",
        "context_unavailable",
        "timeout",
        "context_error",
        "queue_full",
        "internal",
    }
)
_NOTICE = {
    "session-start": (
        "memfw: context unavailable (degraded); call memory_context if you need memory.\n"
    ),
    "closing": "memfw: writeback list unavailable (degraded).\n",
    "ingest-conversation": "",
}
_STDIN_LIMIT = 64 * 1024
_URL = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
# Round-5 split, counted from ``started`` (``entrypoint.main``, before this
# module is imported). The external cap stays timeout + 1.0s.
# Assembly, including a slow ``hook_context`` import, stops at +0.4s. That
# 0.4s is the slack a slow import may borrow. The degraded record then has
# its own deadline at least 0.3s later and is not clamped back onto the
# assembly deadline. The leftover part of the 1.0s covers interpreter
# startup before ``started`` and process exit after ``run`` returns.
_ASSEMBLY_SLACK = 0.40
_RECORD_BUDGET = 0.30


class _DeadlineExpired(BaseException):
    """Escape application exception handlers and unwind locks and file descriptors."""


def _alarm(_number: int, _frame: FrameType | None) -> None:
    raise _DeadlineExpired


@contextmanager
def _deadline(until: float) -> Iterator[None]:
    previous = signal.signal(signal.SIGALRM, _alarm)
    try:
        remaining = until - time.monotonic()
        if remaining <= 0:
            raise _DeadlineExpired
        signal.setitimer(signal.ITIMER_REAL, remaining)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _parse(args: list[str]) -> tuple[dict[str, str], bool]:
    """Collect exact long options, retaining safe diagnostics when a flag is malformed."""
    options: dict[str, str] = {}
    invalid = False
    index = 0
    while index < len(args):
        token = args[index]
        index += 1
        flag, equals, value = token.partition("=")
        key = flag[2:]
        if not flag.startswith("--") or key not in _OPTIONS or key in options:
            invalid = True
            continue
        if not equals:
            if index == len(args) or args[index].startswith("--"):
                invalid = True
                continue
            value = args[index]
            index += 1
        options[key] = value
    return options, invalid


def _agent(value: str) -> str | None:
    try:
        return validate_compat_app_name(value) or None
    except ValueError:
        return None


_TIMEOUT = re.compile(r"^[0-9]+(\.[0-9]+)?$")


def _timeout(options: dict[str, str]) -> float:
    raw = options.get("timeout", "2.0")
    if _TIMEOUT.fullmatch(raw) is None:
        raise HookFailure("bad_args")
    seconds = float(raw)
    if not math.isfinite(seconds) or not 0.2 <= seconds <= 5.0:
        raise HookFailure("bad_args")
    return seconds


def _bounds(options: dict[str, str]) -> tuple[int, frozenset[str]]:
    raw = options.get("max-bytes", "8192")
    if not raw.isascii() or not raw.isdecimal() or len(raw.lstrip("0")) > 5:
        raise HookFailure("bad_args")
    limit = int(raw.lstrip("0") or "0")
    if not 1024 <= limit <= 65536:
        raise HookFailure("bad_args")
    clearance = frozenset(
        part.strip().lower() for part in options.get("clearance", "public,shared").split(",")
    )
    if not clearance <= _CLEARANCE:
        raise HookFailure("bad_args")
    return limit, clearance


def _read_stdin(key: str, until: float) -> object:
    try:
        # A host may start the hook with fd 0 closed, leaving ``sys.stdin`` None.
        # That is the same as giving no session_ref, not a hook failure.
        if sys.stdin is None or sys.stdin.isatty():
            return None
        fd = sys.stdin.fileno()
        snapshot = bytearray()
        while len(snapshot) <= _STDIN_LIMIT:
            remaining = until - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                return None
            # One sentinel byte distinguishes an exact-size input from an oversized one.
            chunk = os.read(fd, _STDIN_LIMIT + 1 - len(snapshot))
            if not chunk:
                payload = json.loads(snapshot)
                return payload.get(key) if isinstance(payload, dict) else None
            snapshot.extend(chunk)
    except (OSError, ValueError, RecursionError):
        return None
    return None


def _session(options: dict[str, str], until: float) -> str | None:
    direct: object = options.get("session-ref")
    key = options.get("session-from-stdin")
    if direct is not None and key is not None:
        raise HookFailure("bad_args")
    if key is not None:
        # A stalled pipe is optional input. Reserve half the remaining time for the hook.
        now = time.monotonic()
        direct = _read_stdin(key, now + min(0.2, (until - now) / 2))
    if isinstance(direct, str) and SESSION_REF_RULE.fullmatch(direct):
        return direct
    return None


def _root(options: dict[str, str]) -> Path | None:
    raw = options.get("root", os.environ.get("MEMFW_ROOT", ""))
    if not raw.strip():
        if "root" in options:
            raise HookFailure("bad_args")
        return None
    if _URL.match(raw.lstrip()) or raw.startswith("//"):
        raise HookFailure("remote_not_allowed")
    if "\0" in raw:
        raise HookFailure("bad_args")
    return Path(raw)


def _check_vault(root: Path | None) -> Path:
    if root is None:
        raise HookFailure("no_vault")
    if is_agent_path(root.absolute()):
        raise HookFailure("vault_unreadable")
    try:
        mode = (root / "vault.yaml").lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        raise HookFailure("no_vault") from None
    except OSError:
        raise HookFailure("vault_unreadable") from None
    if not stat.S_ISREG(mode) or not mode & 0o444:
        raise HookFailure("vault_unreadable")
    return root


def _state_dir(options: dict[str, str]) -> Path:
    raw = options.get("state-dir", os.environ.get("MEMFW_HOOK_STATE_DIR", ""))
    # Whitespace-only is unset, same as an empty string. An explicit blank
    # ``--state-dir`` never reaches this function: the caller returns first.
    if raw.strip():
        return Path(raw)
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home) if state_home else Path.home() / ".local/state"
    return base / "memfw/hooks"


def _testing_delay() -> str | None:
    if os.environ.get("MEMFW_TESTING") != "1":
        return None
    raw_delay = os.environ.get("MEMFW_TEST_HOOK_DELAY_MS", "").lstrip("0")
    if raw_delay.isascii() and raw_delay.isdecimal() and len(raw_delay) <= 5:
        delay = int(raw_delay)
        if 1 <= delay <= 60_000:
            time.sleep(delay / 1000)
    return os.environ.get("MEMFW_TEST_HOOK_FAIL")


def _emit(stream: TextIO, text: str) -> None:
    if not text:
        return
    # Bypass buffered stdout on real descriptors so a closed pipe cannot cause a
    # second flush (and change the exit status) during interpreter shutdown.
    try:
        fd = stream.fileno()
    except (AttributeError, OSError):
        stream.write(text)
        stream.flush()
    else:
        remaining = memoryview(text.encode("utf-8"))
        while remaining:
            remaining = remaining[os.write(fd, remaining) :]


def _bounded_emit(stream: TextIO, text: str, final_deadline: float) -> str | None:
    """Write within the caller's slack, but never with a deadline that is already past.

    A context import can use the 1s slack and still finish the inner budget.
    Emitting against that already-expired clock dropped stdout and the
    ``degraded`` line together, which looks like an empty success.
    """

    now = time.monotonic()
    limit = min(final_deadline, now + 0.10)
    if limit <= now:
        limit = now + 0.10
    try:
        with _deadline(limit):
            _emit(stream, text)
    except _DeadlineExpired:
        return "timeout"
    except (Exception, KeyboardInterrupt):
        return "internal"
    return None


def run(command: str, args: list[str], started: float) -> None:
    options, invalid = _parse(args)
    agent = None
    root = None
    reason = None
    timeout = 2.0
    result = ""
    on_fail = options.get("on-fail", "notice")
    blank_state = "state-dir" in options and not options["state-dir"].strip()
    budget_started = time.monotonic()
    assembly_deadline = started + timeout + _ASSEMBLY_SLACK
    record_deadline = assembly_deadline + _RECORD_BUDGET
    try:
        try:
            timeout = _timeout(options)
        except HookFailure:
            invalid = True
        assembly_deadline = started + timeout + _ASSEMBLY_SLACK
        record_deadline = assembly_deadline + _RECORD_BUDGET
        until = min(budget_started + timeout, assembly_deadline)
        with _deadline(until):
            agent = _agent(options.get("agent", ""))
            if invalid or agent is None or on_fail not in {"notice", "silent"}:
                raise HookFailure("bad_args")
            root = _root(options)
            max_bytes, clearance = _bounds(options)
            if blank_state:
                raise HookFailure("bad_args")
            if command == "ingest-conversation":
                session_ref = _session(options, until)
                if session_ref is None:
                    raise HookFailure("bad_args")
                enqueue(_state_dir(options), root, agent, session_ref)
            else:
                vault = _check_vault(root)
        if command != "ingest-conversation":
            # Import stays out of the assembly budget, so a fast import still
            # leaves the full ``--timeout`` for assembly. It may borrow the
            # 0.4s slack, and it stops at the assembly deadline so the record
            # keeps its 0.3s. A fixed 0.86s cap ignored --timeout 2 and 5;
            # adding the import onto assembly with no deadline made
            # --timeout 2 exit after about 3.9s.
            importing = time.monotonic()
            with _deadline(assembly_deadline):
                from .hook_context import build_context

            until = min(until + (time.monotonic() - importing), assembly_deadline)
            with _deadline(until):
                session_ref = _session(options, until)
                fail_phase = _testing_delay()
                result = build_context(
                    root=vault,
                    agent=agent,
                    phase="start" if command == "session-start" else "closing",
                    clearance=clearance,
                    session_ref=session_ref,
                    max_bytes=max_bytes,
                    fail_phase=fail_phase,
                )

    except (_DeadlineExpired, _BlockedDeadline):
        reason = "timeout"
    except HookFailure as exc:
        reason = exc.reason if exc.reason in _FAILURES else "internal"
    except (Exception, KeyboardInterrupt):
        reason = "internal"

    if reason is None:
        # If the receiver stops reading, output may already have reached the
        # pipe. Report the failure without appending a notice to that stream.
        reason = _bounded_emit(sys.stdout, result, record_deadline)
        if reason is None:
            return
    elif on_fail != "silent":
        _bounded_emit(sys.stdout, _NOTICE[command], record_deadline)

    _bounded_emit(sys.stderr, f"memfw-hook: degraded {reason}\n", record_deadline)
    # No ITIMER around the append. A 100ms real-time alarm fired during
    # scheduling stalls, the record was swallowed, and a temp name created
    # just outside its try could survive. record_degraded enforces the
    # deadline itself. That deadline stays at assembly + 0.30s: clamping it
    # to the assembly deadline dropped the record whenever a slow import
    # pushed assembly out to the old wall.
    signal.setitimer(signal.ITIMER_REAL, 0)
    if blank_state:
        # Q19: an explicit empty state directory writes no record anywhere.
        return
    with suppress(Exception, _DeadlineExpired, _BlockedDeadline):
        # Even a malformed invocation must not write beneath its known vault.
        with suppress(HookFailure):
            root = root or _root(options)
        elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
        record_degraded(
            _state_dir(options),
            root,
            command,
            agent,
            reason,
            elapsed_ms,
            deadline=record_deadline,
        )
