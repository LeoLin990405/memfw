"""Shared black-box helpers for the ``add-native-hooks`` acceptance suite.

Scope and discipline (inbox task glm-2 rev8, tasks.md T1-T6):

* black box -- the suite only drives the public entry points the spec names:
  the ``memfw`` CLI (``memfw hook ...``), the ``memfw-mcp`` stdio server, the
  hook state directory and the files the commands write.  No file under
  ``src/`` or ``packages/`` is imported or read, and nothing here depends on
  how the commands are implemented internally.
* synthetic data only -- every vault is built under the test's temporary
  directory from a template produced by the public ``memfw init``; every
  child process gets an isolated ``HOME`` and ``XDG_STATE_HOME`` (nothing
  under the real home directory is read or written).
* a feature that is not delivered must make a test *fail with a readable
  reason*, never skip and never error out during fixture setup.  That is why
  ``run`` never raises for a non-zero exit and why every expectation is an
  ``assert`` inside the test body.

This module is deliberately free of ``pytest`` imports so that the golden
recorder (``anh_record_golden.py``) can reuse it as a plain library.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SUITE_DIR = Path(__file__).resolve().parent

#: Every module of the suite carries the ``anh_`` prefix so that nothing
#: shadows a standard-library or third-party module inside the product
#: process (the suite directory is put on ``PYTHONPATH`` only when a test
#: injects a ``sitecustomize.py``).
DOUBLES_MODULE = "anh_doubles"

#: Environment variables through which the test switches the in-process
#: tripwires on and names the file they record to (``write_sitecustomize``).
TRIPWIRE_LOG_ENV = "ANH_TRIPWIRE_LOG"

#: Environment variables that switch the closing-response double on and name
#: the file it reports to (``write_sitecustomize``); see README "替身".
CLOSING_DOUBLE_ENV = "ANH_CLOSING_DOUBLE"
CLOSING_DOUBLE_LOG_ENV = "ANH_CLOSING_DOUBLE_LOG"

# ---------------------------------------------------------------------------
# What the spec fixes (specs/agent-hooks/spec.md)
# ---------------------------------------------------------------------------

#: The closed set of degradation reason words.
REASONS = (
    "bad_args",
    "no_vault",
    "vault_unreadable",
    "remote_not_allowed",
    "context_unavailable",
    "timeout",
    "context_error",
    "queue_full",
    "internal",
)

RUNTIME_COMMANDS = ("session-start", "closing", "ingest-conversation")
TOOL_COMMANDS = ("print-config", "capabilities")

#: The one fixed notice line of each runtime command (``--on-fail notice``).
NOTICE_START = (
    "memfw: context unavailable (degraded); call memory_context if you need memory."
)
NOTICE_CLOSING = "memfw: writeback list unavailable (degraded)."
NOTICES = {"session-start": NOTICE_START, "closing": NOTICE_CLOSING, "ingest-conversation": ""}

DEGRADED_SCHEMA = "memfw-hook-degraded/1"
DEGRADED_KEYS = frozenset({"schema", "at", "command", "agent", "reason", "elapsed_ms"})
DEGRADED_FILE = "degraded.jsonl"
DEGRADED_KEEP = 1000

INGEST_SCHEMA = "memfw-hook-ingest-request/1"
INGEST_KEYS = frozenset({"schema", "app", "session_ref", "requested_at"})
INGEST_DIR = "ingest-queue"
INGEST_CAP = 200

STDIN_MAX_BYTES = 64 * 1024
STDIN_WAIT_S = 0.2

DEFAULT_TIMEOUT_S = 2.0
TIMEOUT_RANGE_S = (0.2, 5.0)
DEFAULT_MAX_BYTES = 8192
MAX_BYTES_RANGE = (1024, 65536)

#: The three sample capability declarations the change ships.
SAMPLE_AGENTS = ("claude-code", "codex", "gemini-cli")
VERIFY_NOTE_FRAGMENT = "本机版本待 L0 核对"

#: The test hooks of the spec (only active together with ``MEMFW_TESTING=1``).
TESTING_ENV = "MEMFW_TESTING"
HOOK_DELAY_ENV = "MEMFW_TEST_HOOK_DELAY_MS"
HOOK_FAIL_ENV = "MEMFW_TEST_HOOK_FAIL"

#: ``session_ref`` as the public ``memory_used`` tool description states it:
#: "letters, digits and _ . : @ + = -, at most 200 characters, no spaces".
SESSION_REF_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.:@+=-")
SESSION_REF_MAX_LEN = 200


def degraded_stderr(reason: str) -> str:
    """The one stderr line of a degraded runtime command."""
    return f"memfw-hook: degraded {reason}"


def is_valid_session_ref(value: object) -> bool:
    """The public ``session_ref`` rule, re-stated for the suite's samples."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= SESSION_REF_MAX_LEN
        and set(value) <= SESSION_REF_CHARS
    )


# ---------------------------------------------------------------------------
# Synthetic markers (all invented; nothing here is a real title or path)
# ---------------------------------------------------------------------------

MARK_ORCHID = "synthetic-orchid"
MARK_BASALT = "synthetic-basalt"
MARK_PRIVATE = "synthetic-private-marker"
MARK_FORGED = "synthetic-forged-entry"
MARK_SECRET_DIR = "secret-dir-7f3a"
MARK_SESSION = "synthetic-session-1"
MARK_BODY_SECRET = "synthetic-body-secret-9c2e"
MARK_AGENT = "test-agent"

#: The fixed instants the suite builds its vaults with (public ``memfw --now``).
INIT_NOW = "2026-01-01T00:00:00Z"
FIRST_MEMORY_NOW = "2026-01-02T03:04:05Z"


# ---------------------------------------------------------------------------
# Environment of every child process
# ---------------------------------------------------------------------------

#: Never inherited by a child: proxies in every spelling, and every product
#: or suite switch (the tests set what they need explicitly).
DROP_ENV = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)
DROP_ENV_PREFIXES = ("MEMFW_", "ANH_", "FLEET_", "PYTHON", "XDG_")

#: What a child process inherits from the runner: the interpreter's search
#: path, the locale and the temporary-directory setting -- nothing else.  In
#: particular no credential, agent token or desktop setting of the runner's
#: session reaches the product process.
KEEP_ENV = (
    "PATH",
    "TMPDIR",
    "LANG",
    "LANGUAGE",
    "USER",
    "LOGNAME",
    "SHELL",
    "__CF_USER_TEXT_ENCODING",
)
KEEP_ENV_PREFIXES = ("LC_",)


def _bin(name: str) -> Path:
    """A console script of the interpreter that runs the suite.

    ``MEMFW_BIN`` (the ``memfw`` executable) overrides the pair, the way the
    shared ``tests/acceptance/run_at_ref.sh`` runner passes it in; the MCP
    server is then looked up next to it.
    """
    override = os.environ.get("MEMFW_BIN")
    if override:
        return Path(override).with_name(name)
    return Path(sys.executable).with_name(name)


MEMFW_BIN = _bin("memfw")
MCP_BIN = _bin("memfw-mcp")

#: 0.8.2 integration (audit int082a): ``memfw hook capabilities`` and
#: ``print-config`` need the separate ``memfw-adapter-agent-native`` wheel (not a
#: workspace member, so a plain ``uv sync`` venv lacks it; see README). Without
#: it they answer ``error: adapter_missing``. Tests that need it skip with this
#: reason, decided only by whether the interpreter next to ``memfw`` can import
#: the adapter; once it can, they run and fail as usual.
AGENT_NATIVE_MISSING_REASON = (
    "memfw-adapter-agent-native is not installed next to memfw (build the wheel "
    "from packages/adapters/memfw-adapter-agent-native and install it, see README)"
)


def _memfw_interpreter(memfw_bin: Path) -> Path:
    """The interpreter that runs ``memfw_bin`` (int082b M-B).

    The ``python`` next to the executable, next to its resolved target (a
    symlinked ``memfw``), or the one its shebang names. A missing executable
    or an interpreter that cannot be located is a configuration error: the
    runner's own ``sys.executable`` may not see the wheel the ``memfw`` under
    test has, so it is never used as a stand-in.
    """
    if not memfw_bin.is_file():
        raise RuntimeError(f"MEMFW_BIN is not an executable file: {memfw_bin}")
    for candidate in (memfw_bin.with_name("python"), memfw_bin.resolve().with_name("python")):
        if candidate.exists():
            return candidate
    with memfw_bin.open("rb") as handle:
        first = handle.readline(4096)
    if first.startswith(b"#!"):
        words = first[2:].decode("utf-8", "replace").split()
        if words and Path(words[0]).name.startswith("python") and Path(words[0]).exists():
            return Path(words[0])
    raise RuntimeError(f"cannot locate the interpreter of MEMFW_BIN: {memfw_bin}")


def agent_native_adapter_missing() -> bool:
    """Whether the ``memfw`` under test cannot import ``memfw_adapter_agent_native``."""
    global _AGENT_NATIVE_MISSING
    if _AGENT_NATIVE_MISSING is None:
        python = _memfw_interpreter(MEMFW_BIN)
        probe = subprocess.run(
            [str(python), "-I", "-c",
             "import importlib.util, sys; "
             "sys.exit(0 if importlib.util.find_spec('memfw_adapter_agent_native') else 3)"],
            capture_output=True, timeout=120, check=False,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        )
        if probe.returncode not in (0, 3):
            raise RuntimeError(f"adapter probe failed: {probe.stderr!r}")
        _AGENT_NATIVE_MISSING = probe.returncode == 3
    return _AGENT_NATIVE_MISSING


_AGENT_NATIVE_MISSING: bool | None = None


def clean_env(
    *,
    home: Path,
    extra: Mapping[str, str | None] | None = None,
    pythonpath: Sequence[Path | str] = (),
) -> dict[str, str]:
    """The runner's environment made fit for a child process.

    Only ``KEEP_ENV`` (and ``LC_*``) is inherited: proxies, every ``MEMFW_`` /
    ``ANH_`` / ``FLEET_`` / ``PYTHON*`` / ``XDG_*`` switch, and every other
    variable of the runner's session (agent tokens, desktop settings) are not.
    ``HOME`` points into the test's temporary directory.  A value of ``None``
    in ``extra`` removes the variable, a string sets it.  ``pythonpath`` is put
    in front (the suite directory is *not* added unless listed) so a test can
    inject a ``sitecustomize.py``.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if k in KEEP_ENV or k.startswith(KEEP_ENV_PREFIXES)
    }
    assert not [k for k in env if k in DROP_ENV or k.startswith(DROP_ENV_PREFIXES)], (
        "test bug: KEEP_ENV and DROP_ENV overlap"
    )
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    # The help text is rendered for an 80-column terminal whatever the runner's
    # terminal is, and the child's text streams are UTF-8 whatever the locale.
    env["COLUMNS"] = "80"
    env["TERM"] = "dumb"
    env["PYTHONIOENCODING"] = "utf-8"
    env["TZ"] = "UTC"
    if pythonpath:
        env["PYTHONPATH"] = os.pathsep.join(str(p) for p in pythonpath)
    # ``extra`` is applied last, so without this a test could unknowingly send
    # the product to a HOME it does not control (the real one, for instance).
    overridden = sorted(key for key in (extra or {}) if key in ("HOME", "USERPROFILE"))
    assert not overridden, (
        f"test bug: {overridden} in extra_env would replace the isolated HOME of the child process"
    )
    if extra:
        for key, value in extra.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    return env


def scratch_dir(parent: Path, name: str) -> Path:
    """An empty working directory ``parent/name`` (made on demand) for a product process.

    The product never runs in the checkout (where it could write, and where the
    repository's own files would be in reach); the callers that have no test
    directory of their own give it one of these next to its isolated HOME.
    """
    path = parent / name
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------------------
# Child processes
# ---------------------------------------------------------------------------


@dataclass
class Proc:
    """One finished child process; ``elapsed`` is its wall-clock time in seconds."""

    cmd: list[str]
    returncode: int
    stdout: str
    stderr: str
    elapsed: float
    timed_out: bool = False

    @property
    def stdout_lines(self) -> list[str]:
        return self.stdout.splitlines()

    @property
    def stderr_lines(self) -> list[str]:
        return self.stderr.splitlines()

    def explain(self, limit: int = 1500) -> str:
        """A readable one-paragraph description for assertion messages."""
        return (
            f"command: {shlex.join(self.cmd)}\n"
            f"returncode: {self.returncode}  elapsed: {self.elapsed:.2f}s"
            f"{'  TIMED OUT' if self.timed_out else ''}\n"
            f"stdout ({len(self.stdout.encode('utf-8'))} bytes): {self.stdout[:limit]!r}\n"
            f"stderr: {self.stderr[:limit]!r}"
        )


class SetupError(RuntimeError):
    """A failure of the suite's own setup, not of the product under test.

    Raised when a public entry point that exists on the baseline (``memfw
    init``, ``memfw add``, the MCP server) misbehaves while the test builds its
    synthetic world.  It is deliberately *not* an ``AssertionError``: the rev8
    ``@delivered`` marker only expected assertion failures, so a setup problem
    showed up as a plain error on the baseline instead of hiding behind an
    "expected" red -- and a plain error is still what it is without the marker.
    """


def run(
    cmd: Sequence[str],
    *,
    home: Path,
    extra_env: Mapping[str, str | None] | None = None,
    stdin: str | None = None,
    timeout: float = 60.0,
    cwd: Path | None = None,
    pythonpath: Sequence[Path | str] = (),
    stdin_open: bool = False,
) -> Proc:
    """Run ``cmd`` to the end and return it; a non-zero exit is not an error.

    Only a process that does not exit within ``timeout`` seconds raises (it is
    killed first): the spec's wall-clock bounds are asserted by the tests on
    ``Proc.elapsed``, with a much larger harness bound so that a slow machine
    turns into a readable failure instead of a hang.

    ``stdin_open=True`` starts the process with an open pipe on stdin that is
    never written to and closed only after the process exited -- what an agent
    framework that hands over a terminal-less stdin and keeps it open looks
    like (``subprocess.run(input=...)`` would close it at once).
    """
    argv = [str(part) for part in cmd]
    started = time.monotonic()
    env = clean_env(home=home, extra=extra_env, pythonpath=pythonpath)
    if stdin_open:
        return _run_stdin_open(argv, env=env, cwd=cwd, timeout=timeout, started=started)
    try:
        done = subprocess.run(
            argv,
            input=stdin,
            text=True,
            encoding="utf-8",
            capture_output=True,
            env=env,
            cwd=str(cwd) if cwd else None,
            timeout=timeout,
            check=False,
        )
    except UnicodeDecodeError as exc:
        # A stream that is not UTF-8 is a product failure, so it is reported
        # the way every other product failure is: as an assertion.
        raise AssertionError(
            f"{argv[0]}: stdout or stderr is not valid UTF-8 ({exc}); a half character "
            "was written or the byte limit cut inside a character"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        out = (
            exc.stdout.decode("utf-8", "replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        err = (
            exc.stderr.decode("utf-8", "replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        proc = Proc(argv, -1, out, err, time.monotonic() - started, timed_out=True)
        raise AssertionError(f"process did not exit within {timeout}s\n{proc.explain()}") from exc
    return Proc(argv, done.returncode, done.stdout, done.stderr, time.monotonic() - started)


def _run_stdin_open(
    argv: list[str], *, env: dict[str, str], cwd: Path | None, timeout: float, started: float
) -> Proc:
    """``run`` with the stdin pipe held open (see ``run``)."""
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=str(cwd) if cwd else None,
    )
    chunks: dict[str, list[str]] = {"stdout": [], "stderr": []}

    def pump(stream: Any, key: str) -> None:
        try:
            chunks[key].append(stream.read())
        except (OSError, ValueError):  # pragma: no cover - pipe closed
            pass

    readers = [
        threading.Thread(target=pump, args=(stream, key), daemon=True)
        for key, stream in (("stdout", proc.stdout), ("stderr", proc.stderr))
    ]
    for reader in readers:
        reader.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        proc.wait(timeout=10)
    finally:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:  # pragma: no cover - pipe already closed
            pass
        for reader in readers:
            reader.join(timeout=10)
    finished = Proc(
        argv,
        proc.returncode,
        "".join(chunks["stdout"]),
        "".join(chunks["stderr"]),
        time.monotonic() - started,
        timed_out=timed_out,
    )
    if timed_out:
        raise AssertionError(
            f"process did not exit within {timeout}s while stdin stayed open\n{finished.explain()}"
        )
    return finished


def cli(*args: object, **options: Any) -> Proc:
    """Run the public ``memfw`` CLI: ``cli("hook", "session-start", ...)``."""
    return run([MEMFW_BIN, *(str(a) for a in args)], **options)


def hook(sub: str, *args: object, **options: Any) -> Proc:
    """Run ``memfw hook <sub> ...`` (a runtime or tool command of the spec)."""
    return cli("hook", sub, *args, **options)


# ---------------------------------------------------------------------------
# Synthetic vaults (public ``memfw init`` + ``memfw add`` only)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Memory:
    """One synthetic memory the vault builder writes with ``memfw add``.

    ``layer`` defaults to ``anchor``: on the v0.8.0 baseline the ``core`` slot
    (``memory_context`` v2, ``policy: strict``) returns anchor-layer memories
    only, and the hook scenarios expect their synthetic memories in ``## core``.
    """

    id: str
    title: str
    body: str
    privacy: str = "shared"
    layer: str | None = "anchor"
    now: str = FIRST_MEMORY_NOW


_WARMED: bool = False


def warm_third_party_bytecode(env: Mapping[str, str] | None = None) -> bool:
    """Compile the interpreter's third-party ``.py`` files once; returns whether it ran.

    Python >= 3.12 prints ``SyntaxWarning`` for invalid escape sequences *when
    it compiles a module for the first time* (jieba ships some).  Those lines
    are the interpreter's, not the product's, and the suite asserts "stderr is
    exactly one line" -- so the one-time compile is done here, before any
    assertion looks at a child's stderr.  Product code is not touched (``src/``
    is not under site-packages).  Called from ``init_template`` so that every
    path that builds a vault (tests and the golden recorder) goes through it.

    ``env`` is the environment of the two interpreter processes; ``init_template``
    passes ``clean_env`` so that they, too, get the isolated ``HOME`` instead of
    the runner's (the venv has its user site disabled either way).
    """
    global _WARMED
    if _WARMED or sys.version_info < (3, 12):
        return False
    _WARMED = True
    python = MEMFW_BIN.with_name("python")
    where = subprocess.run(
        [str(python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        capture_output=True,
        text=True,
        check=False,
        env=dict(env) if env is not None else None,
    )
    if where.returncode != 0:
        return False
    subprocess.run(
        [str(python), "-m", "compileall", "-q", "-j", "2", where.stdout.strip()],
        capture_output=True,
        check=False,
        timeout=900,
        env=dict(env) if env is not None else None,
    )
    return True


def init_template(home: Path) -> Path:
    """A pristine vault made by the public ``memfw init`` (copied per test)."""
    warm_third_party_bytecode(clean_env(home=home))
    template = home / "vault-template"
    if not template.exists():
        proc = cli(
            "--now", INIT_NOW, "--id-seed", "anh-template", "init", str(template),
            home=home,
            cwd=scratch_dir(home, "init-cwd"),
            extra_env={"TMPDIR": str(scratch_dir(home, "tmp"))},
        )
        if proc.returncode != 0:
            raise SetupError(f"memfw init failed:\n{proc.explain()}")
    return template


def make_vault(
    tmp_path: Path,
    name: str,
    *,
    template: Path,
    memories: Sequence[Memory] = (),
    yaml_extra: str = "",
    home: Path | None = None,
    cwd: Path | None = None,
    extra_env: Mapping[str, str | None] | None = None,
) -> Path:
    """A fresh synthetic vault under ``tmp_path/name``, copied from ``template``.

    Every memory is added through the public CLI at its own fixed ``--now``,
    so the vault bytes are the same on every run.  ``yaml_extra`` is appended
    verbatim to ``vault.yaml`` (the template has no ``runtime:`` block, so one
    appended block is the only one).  ``cwd`` is the working directory of the
    ``memfw add`` processes; without it an empty scratch directory next to the
    vault is used, never the checkout.
    """
    vault = tmp_path / name
    shutil.copytree(template, vault)
    home = home or tmp_path / "home"
    cwd = cwd or scratch_dir(tmp_path, "vault-cwd")
    for index, memory in enumerate(memories):
        args: list[object] = [
            "--now", memory.now, "--id-seed", f"anh-{name}-{index}", "add", "--root", str(vault),
            "--title", memory.title, "--body", memory.body, "--privacy", memory.privacy,
            "--id", memory.id,
        ]
        if memory.layer:
            args += ["--layer", memory.layer]
        proc = cli(*args, home=home, cwd=cwd, extra_env=extra_env)
        if proc.returncode != 0:
            raise SetupError(f"memfw add {memory.id} failed:\n{proc.explain()}")
    if yaml_extra:
        with (vault / "vault.yaml").open("a", encoding="utf-8") as handle:
            handle.write(yaml_extra)
    return vault


def runtime_block(**settings: Any) -> str:
    """``settings`` rendered as one ``runtime:`` block to append to ``vault.yaml``."""
    return yaml_block(runtime=settings)


def yaml_block(**settings: Any) -> str:
    """``settings`` rendered as a YAML block."""
    text = yaml.safe_dump(settings, sort_keys=False, allow_unicode=True)
    return "\n".join(text.splitlines()) + "\n"


def context_block(
    *, extended: bool = True, metering: bool = False, usage: bool = False, **more: Any
) -> str:
    """The ``runtime.context`` switches the hook scenarios name (spec spelling).

    ``extended`` is the switch ``add-native-hooks`` depends on, ``metering``
    and ``usage`` turn context metering on (needed where a scenario cites
    memories through ``memory_used``).  ``more`` goes under ``runtime.context``
    verbatim.
    """
    context: dict[str, Any] = {"extended": extended}
    context.update(more)
    if metering:
        context["metering"] = True
    runtime: dict[str, Any] = {"context": context}
    if usage:
        runtime["usage"] = {"enabled": True}
    return runtime_block(**runtime)


def read_vault_yaml(vault: Path) -> str:
    return (vault / "vault.yaml").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# The MCP stdio server (setup for the scenarios that cite memories, and the
# closed-state golden)
# ---------------------------------------------------------------------------


@dataclass
class CallResult:
    """One ``tools/call`` answer: the raw result plus convenient views."""

    tool: str
    raw: dict[str, Any] = field(default_factory=dict)
    rpc_error: dict[str, Any] | None = None

    @property
    def is_error(self) -> bool:
        return bool(self.raw.get("isError")) or self.rpc_error is not None

    @property
    def text(self) -> str:
        if self.rpc_error is not None:
            return json.dumps(self.rpc_error, ensure_ascii=False)
        parts = [c.get("text", "") for c in self.raw.get("content", []) if c.get("type") == "text"]
        return "\n".join(parts)

    @property
    def payload(self) -> Any:
        """The text parsed as JSON when it is JSON, else ``None``."""
        try:
            return json.loads(self.text)
        except ValueError:
            return None

    def __str__(self) -> str:  # pragma: no cover - diagnostics only
        return f"CallResult(tool={self.tool!r}, is_error={self.is_error}, text={self.text!r})"


class Server:
    """A ``memfw-mcp`` child process speaking newline-delimited JSON-RPC."""

    def __init__(self, proc: subprocess.Popen[str], vault: Path, env: dict[str, str]) -> None:
        self.proc = proc
        self.vault = vault
        self.env = env
        self._stderr_lines: list[str] = []
        self._next_id = 0
        #: The exact bytes of the last answer line ("逐字节一致" is checked on it).
        self.last_raw = ""
        self.initialize_result: dict[str, Any] | None = None
        self._reader = threading.Thread(target=self._pump_stderr, daemon=True)
        self._reader.start()

    def _pump_stderr(self) -> None:
        assert self.proc.stderr is not None
        try:
            for line in self.proc.stderr:
                self._stderr_lines.append(line)
        except (OSError, ValueError):  # pragma: no cover - pipe closed
            pass

    def initialize(self, timeout: float = 60.0) -> dict[str, Any] | None:
        """Send ``initialize``; the result, or ``None`` if the server died."""
        self._next_id += 1
        request_id = self._next_id
        try:
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "accept-hooks-probe", "version": "1"},
                    },
                }
            )
        except (BrokenPipeError, OSError):
            self.wait(10)
            return None
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SetupError(f"memfw-mcp did not answer initialize within {timeout}s")
            message = self._read(remaining)
            if message is None:
                self.wait(10)
                return None
            if message.get("id") == request_id:
                break
        if "error" in message:
            raise SetupError(f"initialize returned a JSON-RPC error: {message['error']}")
        self.initialize_result = message["result"]
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self.initialize_result

    def wait(self, timeout: float = 60.0) -> int | None:
        """Exit code once the process ends, or ``None`` if it is still alive."""
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def close(self) -> int | None:
        """Kill the server (by PID only) and return its exit code."""
        if self.proc.poll() is None:
            self.proc.kill()
        try:
            code = self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            code = None
        self._reader.join(timeout=10)
        return code

    def stderr_text(self) -> str:
        """Everything the server wrote to stderr so far."""
        if self.proc.poll() is not None:
            self._reader.join(timeout=10)
        return "".join(self._stderr_lines)

    def _send(self, payload: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _read(self, timeout: float) -> dict[str, Any] | None:
        assert self.proc.stdout is not None
        readable, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not readable:
            raise SetupError(f"memfw-mcp did not answer within {timeout:.0f}s")
        line = self.proc.stdout.readline()
        if not line:
            return None
        self.last_raw = line.rstrip("\n")
        return json.loads(line)

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
        while True:
            message = self._read(60.0)
            if message is None:
                raise SetupError(
                    f"memfw-mcp closed the pipe during {method}; "
                    f"stderr:\n{self.stderr_text()[-3000:]}"
                )
            if message.get("id") == request_id:
                return message

    def tools_list(self) -> list[dict[str, Any]]:
        message = self.rpc("tools/list")
        if "result" not in message:
            raise SetupError(f"tools/list failed: {message}")
        return list(message["result"]["tools"])

    def tool_entry(self, name: str) -> dict[str, Any] | None:
        for tool in self.tools_list():
            if tool["name"] == name:
                return tool
        return None

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> CallResult:
        message = self.rpc("tools/call", {"name": name, "arguments": arguments or {}})
        if "error" in message:
            return CallResult(tool=name, rpc_error=message["error"])
        return CallResult(tool=name, raw=message["result"])


def start_server(
    vault: Path,
    *,
    home: Path,
    app: str | None = MARK_AGENT,
    extra_env: Mapping[str, str | None] | None = None,
    pythonpath: Sequence[Path | str] = (),
    cwd: Path | None = None,
) -> Server:
    """Spawn ``memfw-mcp`` for ``vault`` without talking to it yet.

    ``cwd`` is the server's working directory; the harness and the golden
    recorder pass an empty directory of their own so that the server never
    runs in the checkout.
    """
    if not MCP_BIN.exists():
        raise SetupError(f"memfw-mcp not found at {MCP_BIN}")
    home.mkdir(parents=True, exist_ok=True)
    env = clean_env(home=home, extra=extra_env, pythonpath=pythonpath)
    cmd = [str(MCP_BIN), "--root", str(vault)]
    if app is not None:
        cmd += ["--app", app]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
        env=env,
        cwd=str(cwd) if cwd else None,
    )
    return Server(proc, vault, env)


def assert_tool_ok(result: CallResult) -> Any:
    """An MCP setup call succeeded; returns its decoded JSON payload.

    A failure here is the suite's setup failing (the MCP server of the
    baseline misbehaving), so it is a ``SetupError``, never an assertion the
    rev8 ``@delivered`` marker would have swallowed.
    """
    if result.rpc_error is not None or result.is_error:
        raise SetupError(f"unexpected MCP answer for {result.tool}: {str(result)[:500]}")
    return result.payload


# ---------------------------------------------------------------------------
# The comparison rule ("口径") of the closed-state golden
# ---------------------------------------------------------------------------

#: ``memfw-mcp`` has no public fixed-clock entry (``memfw --now`` is CLI-only),
#: so the per-call values of the MCP answers are replaced by placeholders:
#: the JSON-RPC request id and every ``generated_at`` timestamp.
_RPC_ID = re.compile(r'^(\{"jsonrpc": "2\.0", "id": )\d+(, )')
_GENERATED_AT = re.compile(r'(\\"generated_at\\": \\\")[^\\"]*(\\")|("generated_at": ")[^"]*(")')


def normalize_rpc_line(line: str) -> str:
    """Replace the per-call values of one raw JSON-RPC answer line."""
    line = _RPC_ID.sub(r"\1<ID>\2", line, count=1)

    def _stamp(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            return f"{match.group(1)}<TS>{match.group(2)}"
        return f"{match.group(3)}<TS>{match.group(4)}"

    return _GENERATED_AT.sub(_stamp, line)


#: A command row of the help text's command list, for the ``hook`` command.
HOOK_ROW = re.compile(r"^│ hook\s")
#: 0.8.2 integration: rows other approved changes add to ``memfw --help`` in the
#: same release (add-session-working-graph: ``working``). They are not part of
#: this change's closed-state rule and are set aside before the ``hook`` check.
#: 0.8.5 integration adds ``wiki`` (LLM Wiki: stage, check and approve), a
#: command row that only this release's ``memfw wiki`` sub-app contributes.
OTHER_APPROVED_ROWS = (re.compile(r"^│ working\s"), re.compile(r"^│ wiki\s"))

HelpChange = tuple[str, list[str], list[str]]

#: The top and bottom border of typer's global ``Options`` panel.
_OPTIONS_PANEL_TOP = re.compile(r"^╭─ Options ─+╮$")
_PANEL_BOTTOM = re.compile(r"^╰─+╯$")


def canonical_help(text: str) -> str:
    """``memfw --help`` with typer's global ``Options`` panel in a layout-free form.

    The panel is typer's own rendering of the global options (``--help`` and
    the two completion options are typer's, not the product's), and its layout
    follows the typer version, not memfw: typer 0.29 (what an unpinned
    ``pip install`` resolves, as on CI) prints ``<bool>`` as the metavar of a
    boolean flag where the locked typer 0.27.3 prints none, and the wider
    metavar column re-wraps the descriptions.  Inside that panel only, every
    option row (``│ --name ...`` plus its wrapped continuation lines) becomes
    one line ``│ <words>`` -- the words of the row joined by single spaces,
    with a ``<bool>`` right after the option names dropped.  Option names,
    every other metavar and every word of every description survive, so an
    option added, removed, renamed or re-described still shows as a changed
    line.  Everything outside that panel (usage, description, the command
    panels where the ``hook`` row goes) is returned byte for byte.  A text
    without the panel is returned unchanged.
    """
    lines = text.splitlines()
    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        out.append(line)
        index += 1
        if not _OPTIONS_PANEL_TOP.match(line):
            continue
        rows: list[list[str]] = []
        while index < len(lines) and not _PANEL_BOTTOM.match(lines[index]):
            inner = lines[index]
            index += 1
            if not (len(inner) >= 3 and inner[0] == "│" and inner[-1] == "│"):
                rows.append(["<raw>", inner])  # not a boxed row: kept verbatim, never dropped
                continue
            content = inner[1:-1]
            if rows and rows[-1][0] != "<raw>" and content[:2].strip() == "":
                rows[-1].extend(content.split())  # a wrapped continuation line
            else:
                rows.append(content.split())
        for words in rows:
            if words[:1] == ["<raw>"]:
                out.append(words[1])
                continue
            names = 0
            while names < len(words) and words[names].startswith("-"):
                names += 1
            if names and words[names : names + 1] == ["<bool>"]:
                del words[names]
            out.append("│ " + " ".join(words))
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def help_text_changes(baseline: str, current: str) -> list[HelpChange]:
    """Where two ``memfw --help`` texts differ, line by line.

    The non-``equal`` opcodes of ``difflib.SequenceMatcher`` as
    ``(tag, baseline lines, current lines)``; ``[]`` when the texts are equal.
    Both texts go through ``canonical_help`` first (typer's ``Options`` panel
    only; see there), so the lines of that panel are its canonical rows.
    """
    before = canonical_help(baseline).splitlines()
    after = canonical_help(current).splitlines()
    return [
        (tag, before[i1:i2], after[j1:j2])
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
            None, before, after, autojunk=False
        ).get_opcodes()
        if tag != "equal"
    ]


def help_difference_is_allowed(changes: Sequence[HelpChange]) -> bool:
    """The one difference the closed state permits (scenario ``帮助文本只多一行``).

    True only when the help text gained exactly one line and that line is the
    ``hook`` command row; on the recording commit itself (no change) this is
    False -- ``test_help_text_gains_exactly_one_line`` needs the row, while
    ``anh_record_golden.py --check`` accepts "no change" separately.
    """
    changes = [
        change
        for change in changes
        if not (
            change[0] == "insert"
            and len(change[2]) == 1
            and any(row.match(change[2][0]) for row in OTHER_APPROVED_ROWS)
        )
    ]
    return (
        len(changes) == 1
        and changes[0][0] == "insert"
        and len(changes[0][2]) == 1
        and HOOK_ROW.match(changes[0][2][0]) is not None
    )


# ---------------------------------------------------------------------------
# In-process tripwires: a ``sitecustomize.py`` the product process imports
# ---------------------------------------------------------------------------

_TRIPWIRE_SOURCE = '''
if _os.environ.get({log_env!r}):
    import json as _json
    import socket as _socket

    _LOG = _os.environ[{log_env!r}]

    def _rec(event, **details):
        try:
            with open(_LOG, "a", encoding="utf-8") as handle:
                handle.write(_json.dumps({{"event": event, **details}}) + "\\n")
        except OSError:
            pass

    # The proof that this file was imported by the product process: without
    # this first line every "no record" below could mean "tripwire never loaded".
    _rec("armed", pid=_os.getpid())

    class _Socket(_socket.socket):
        def connect(self, address):
            _rec("connect", address=repr(address))
            raise OSError("network tripwire")

        def connect_ex(self, address):
            _rec("connect_ex", address=repr(address))
            raise OSError("network tripwire")

        def sendto(self, *args, **kwargs):
            _rec("sendto", address=repr(args[1])[:200] if len(args) > 1 else None)
            raise OSError("network tripwire")

        def sendmsg(self, *args, **kwargs):
            _rec("sendmsg")
            raise OSError("network tripwire")

    def _create_connection(address, timeout=None, source_address=None):
        _rec("create_connection", address=repr(address))
        raise OSError("network tripwire")

    def _no_lookup(name):
        def _raise(*args, **kwargs):
            _rec(name, host=repr(args[0])[:200] if args else None)
            raise _socket.gaierror(_socket.EAI_FAIL, "network tripwire")

        return _raise

    def _blocked(name):
        def _raise(*args, **kwargs):
            _rec(name, args=repr(args)[:300])
            raise OSError("spawn tripwire")

        return _raise

    _socket.socket = _Socket
    _socket.create_connection = _create_connection
    for _name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr",
                  "getnameinfo"):
        if hasattr(_socket, _name):
            setattr(_socket, _name, _no_lookup(_name))
    for _name in ("fork", "forkpty", "posix_spawn", "posix_spawnp", "system",
                  "execv", "execve", "execvp", "execvpe", "execl", "execle", "execlp"):
        if hasattr(_os, _name):
            setattr(_os, _name, _blocked(_name))

    import subprocess as _subprocess
    try:
        import _posixsubprocess as _real
    except ImportError:  # pragma: no cover - non-POSIX
        _real = None
    if _real is not None:
        class _Shim:
            def __init__(self, real):
                self._real = real

            def __getattr__(self, name):
                return getattr(self._real, name)

            def fork_exec(self, *args, **kwargs):
                _rec("fork_exec", argv=repr(args[0])[:300] if args else None)
                raise OSError("spawn tripwire")

            def spawnv_passfds(self, *args, **kwargs):
                _rec("spawnv_passfds", argv=repr(args[1])[:300] if len(args) > 1 else None)
                raise OSError("spawn tripwire")

        _subprocess._posixsubprocess = _Shim(_real)
        if hasattr(_subprocess, "_fork_exec"):  # ``from _posixsubprocess import fork_exec``
            _subprocess._fork_exec = _subprocess._posixsubprocess.fork_exec
        # ``multiprocessing`` (spawn) imports the C module by its own name instead
        # of going through ``subprocess``; the same shim under that name closes
        # that path (rev9 adversarial review).
        _sys.modules["_posixsubprocess"] = _subprocess._posixsubprocess
'''

_CLOSING_DOUBLE_SOURCE = '''
if _os.environ.get({switch_env!r}):
    try:
        import anh_doubles
        anh_doubles.install_closing_probe(_os.environ[{log_env!r}])
    except Exception as _exc:  # never break the product process; the test reads the report
        try:
            with open(_os.environ[{log_env!r}], "w", encoding="utf-8") as _handle:
                _handle.write(_json.dumps({{"installed": False, "error": repr(_exc)}}))
        except (OSError, KeyError, ValueError):
            pass
'''

_SITECUSTOMIZE_HEADER = '''"""Written by the acceptance suite (anh_support.write_sitecustomize).

The sections below are active only when their environment variables are set:
{log_env!r} switches the network / child-process tripwires on, {switch_env!r}
the closing-response double (see README).
"""
import json as _json
import os as _os
import sys as _sys
'''

NETWORK_EVENTS = frozenset(
    {
        "connect",
        "connect_ex",
        "create_connection",
        "sendto",
        "sendmsg",
        "getaddrinfo",
        "gethostbyname",
        "gethostbyname_ex",
        "gethostbyaddr",
        "getnameinfo",
    }
)
SPAWN_EVENTS = frozenset(
    {
        "fork",
        "forkpty",
        "posix_spawn",
        "posix_spawnp",
        "system",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "execl",
        "execle",
        "execlp",
        "fork_exec",
        "spawnv_passfds",
    }
)
ARMED_EVENT = "armed"


def write_sitecustomize(
    directory: Path, *, tripwire: bool = False, closing_double: bool = False
) -> Path:
    """Write a ``sitecustomize.py`` with the requested sections; returns ``directory``.

    Put the directory (and, for the double, the suite directory, so that
    ``anh_doubles`` is importable) in front of ``PYTHONPATH`` of the product
    process.  Nothing in the file is active unless the matching environment
    variable of the child is set (``tripwire_env`` / ``closing_double_env``).
    """
    assert tripwire or closing_double, "test bug: write_sitecustomize needs a section"
    directory.mkdir(parents=True, exist_ok=True)
    text = _SITECUSTOMIZE_HEADER.format(log_env=TRIPWIRE_LOG_ENV, switch_env=CLOSING_DOUBLE_ENV)
    if tripwire:
        text += _TRIPWIRE_SOURCE.format(log_env=TRIPWIRE_LOG_ENV)
    if closing_double:
        text += _CLOSING_DOUBLE_SOURCE.format(
            switch_env=CLOSING_DOUBLE_ENV, log_env=CLOSING_DOUBLE_LOG_ENV
        )
    (directory / "sitecustomize.py").write_text(text, encoding="utf-8")
    return directory


def tripwire_env(log: Path) -> dict[str, str]:
    """The environment that switches the tripwires on, logging to ``log``."""
    return {TRIPWIRE_LOG_ENV: str(log)}


def closing_double_env(report: Path) -> dict[str, str]:
    """The environment that switches the closing double on, reporting to ``report``."""
    return {CLOSING_DOUBLE_ENV: "1", CLOSING_DOUBLE_LOG_ENV: str(report)}


def closing_double_report(report: Path) -> dict[str, Any]:
    """What the closing double reported; ``{"installed": False}`` when it said nothing."""
    if not report.exists():
        return {
            "installed": False,
            "error": "the double did not report (sitecustomize not imported)",
        }
    return json.loads(report.read_text(encoding="utf-8"))


def assert_double_installed(report: Mapping[str, Any]) -> None:
    """The double found the public registry and wrapped ``free``."""
    assert report.get("installed") is True, (
        f"the closing double is not installed in the product process; the scenario "
        f"cannot be exercised without it (see README 替身): {dict(report)!r}"
    )


def assert_double_exercised(report: Mapping[str, Any]) -> None:
    """The double was really used: it saw at least one suggestion and tagged every one.

    Without this the scenario "不认识的键被忽略" could pass although the product
    never went through the wrapped generator, or although the generator answered
    with objects the double could not add a key to.
    """
    assert_double_installed(report)
    unexpected = report.get("unexpected_types") or []
    assert not unexpected, (
        "the closing double could not add its extra key: the generator answered with "
        f"objects it does not know how to tag {unexpected!r} (see README 替身)"
    )
    tagged = report.get("tagged_count")
    assert isinstance(tagged, int) and tagged >= 1, (
        f"the closing double was installed but tagged no suggestion (calls made on the "
        f"wrapped generator: {report.get('calls')!r}); the scenario was not exercised: "
        f"{dict(report)!r}"
    )


def tripwire_records(log: Path) -> list[dict[str, Any]]:
    """What the tripwires recorded, in order; ``[]`` when nothing was (not even ``armed``)."""
    if not log.exists():
        return []
    rows = []
    for line in log.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def assert_tripwire_armed(records: Sequence[Mapping[str, Any]]) -> None:
    """The first record proves the tripwire ran inside the product process."""
    assert records, (
        "the tripwire never ran inside the product process: no 'armed' record was written "
        "(the sitecustomize.py was not imported, or could not write its log)"
    )
    assert records[0].get("event") == ARMED_EVENT, (
        f"the first tripwire record is not 'armed' but {dict(records[0])!r}"
    )


def assert_no_network(records: Sequence[Mapping[str, Any]]) -> None:
    """Armed, and not one connect / name lookup was attempted."""
    assert_tripwire_armed(records)
    network = [dict(r) for r in records if r.get("event") in NETWORK_EVENTS]
    assert not network, f"the runtime command used the network: {network}"


def assert_no_spawn(records: Sequence[Mapping[str, Any]]) -> None:
    """Armed, and not one child process was started."""
    assert_tripwire_armed(records)
    spawns = [dict(r) for r in records if r.get("event") in SPAWN_EVENTS]
    assert not spawns, f"the runtime command started a child process: {spawns}"


def process_table(needle: str) -> list[str]:
    """``ps`` rows whose command line contains ``needle`` (leftover detection).

    The needle must be unique to the test (its temporary directory), so that
    processes of other sessions on the same machine do not blur the picture.
    ``ps`` gets ``PATH`` and a fixed locale only (a ``C`` locale keeps the
    columns where they are), not the runner's environment.
    """
    done = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,command="],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": os.environ.get("PATH", ""), "LC_ALL": "C"},
    )
    if done.returncode != 0:
        raise SetupError(f"ps failed: rc={done.returncode} {done.stderr[:300]!r}")
    return sorted(line.strip() for line in done.stdout.splitlines() if needle in line)


def assert_no_leftover_process(
    before: Sequence[str], after: Sequence[str], label: str
) -> None:
    """No process that names the test's paths survived the command."""
    appeared = sorted(set(after) - set(before))
    assert not appeared, f"{label}: processes left behind after the command ended: {appeared!r}"


# ---------------------------------------------------------------------------
# Fingerprints
# ---------------------------------------------------------------------------


def _mode(info: os.stat_result) -> str:
    return f"{stat.S_IMODE(info.st_mode):04o}"


def _entry(path: Path) -> dict[str, Any]:
    """The fingerprint of one path (file, directory or symlink)."""
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        return {"type": "symlink", "target": os.readlink(path), "mode": _mode(info)}
    if stat.S_ISDIR(info.st_mode):
        return {"type": "dir", "mtime_ns": info.st_mtime_ns, "mode": _mode(info)}
    digest = None
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        pass
    return {
        "type": "file",
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "mode": _mode(info),
        "sha256": digest,
    }


def _walk(base: Path, directory: Path, out: dict[str, dict[str, Any]]) -> None:
    rel = directory.relative_to(base).as_posix()
    try:
        with os.scandir(directory) as entries:
            children = sorted(entries, key=lambda entry: entry.name)
    except OSError:
        # The contents cannot be listed (mode 0000): say so instead of pretending
        # the directory is empty -- otherwise a change below it would be invisible.
        out[rel] = {**out[rel], "unreadable": True}
        return
    for child in children:
        path = Path(child.path)
        child_rel = path.relative_to(base).as_posix()
        if child.is_symlink():
            out[child_rel] = _entry(path)
        elif child.is_dir(follow_symlinks=False):
            out[child_rel] = _entry(path)
            _walk(base, path, out)
        else:
            out[child_rel] = _entry(path)


def fingerprint(root: Path) -> dict[str, dict[str, Any]]:
    """``relative path -> {type, size, mtime_ns, mode, sha256}`` for a root and everything below it.

    The root itself is the entry ``"."`` (its mtime changes when a file is
    created or removed right below it -- a lock file written and deleted, for
    example); directories and symlinks are listed too (a new directory is a
    write, a symlink is never followed); ``sha256`` is ``None`` for directories,
    symlinks and files the test cannot read (the synthetic agent settings are
    ``0000``), which still compare by size, mtime and mode; a directory whose
    contents cannot be listed carries ``"unreadable": True``.
    """
    out: dict[str, dict[str, Any]] = {}
    if not os.path.lexists(root):
        return out
    out["."] = _entry(root)
    if root.is_dir() and not root.is_symlink():
        _walk(root, root, out)
    return out


def fingerprint_diff(
    before: Mapping[str, Mapping[str, Any]], after: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any]:
    """What changed between two fingerprints: added / removed / modified paths."""
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    modified = sorted(
        path for path in set(before) & set(after) if dict(before[path]) != dict(after[path])
    )
    out: dict[str, Any] = {"added": added, "removed": removed, "modified": modified}
    if modified:
        out["detail"] = {
            path: {"before": dict(before[path]), "after": dict(after[path])} for path in modified
        }
    return out


def assert_fingerprint_unchanged(
    before: Mapping[str, Mapping[str, Any]],
    after: Mapping[str, Mapping[str, Any]],
    label: str,
) -> None:
    diff = fingerprint_diff(before, after)
    assert not (diff["added"] or diff["removed"] or diff["modified"]), (
        f"{label} changed: {json.dumps(diff, ensure_ascii=False, indent=1)}"
    )


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Shell-level parsing of a printed hook command
# ---------------------------------------------------------------------------


def shell_words(command: str) -> list[str]:
    """The words ``/bin/sh`` makes of ``command``: quotes, escapes and expansions.

    ``shlex.split`` ignores ``$``-expansion, so a ``--root`` value printed
    inside double quotes would look fine to it although a real shell expands
    it.  The command text is only *parsed* by the shell (``set --``), never
    executed -- but ``set --`` still evaluates ``$(...)`` and backquotes, so
    the shell gets an *empty* ``PATH`` (a substitution can then run shell
    built-ins and absolute paths, but nothing looked up on the runner's PATH)
    and a fresh temporary directory as its working directory (a stray
    redirection in the printed text could only ever touch that directory).
    Nothing the product prints into a command string is executed by the suite;
    the defence is for the day the product prints such a substitution.
    """
    script = 'set -- ' + command + '\nprintf "%s\\n" "$@"\n'
    with tempfile.TemporaryDirectory(prefix="anh-sh-") as scratch:
        done = subprocess.run(
            ["/bin/sh", "-c", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            env={"PATH": ""},
            cwd=scratch,
        )
    assert done.returncode == 0, (
        f"not a valid shell command: {command!r}; sh said: {done.stderr[:300]!r}"
    )
    words = done.stdout.split("\n")
    if words and words[-1] == "":
        words.pop()
    return words


def shell_value(command: str, option: str) -> str | None:
    """The value of ``option`` in a hook command string, as the shell hands it over."""
    words = shell_words(command)
    for index, word in enumerate(words):
        if word == option and index + 1 < len(words):
            return words[index + 1]
        if word.startswith(option + "="):
            return word[len(option) + 1 :]
    return None


# ---------------------------------------------------------------------------
# Degradation: the one stderr line, the notice line, the record file
# ---------------------------------------------------------------------------


def assert_degraded(
    proc: Proc,
    reason: str,
    *,
    command: str,
    on_fail: str = "notice",
) -> None:
    """A degraded runtime command: exit 0, exactly one stderr line, the right stdout.

    ``reason`` is a word of ``REASONS``; ``command`` picks the notice line
    (``ingest-conversation`` never prints one); ``on_fail="silent"`` expects
    an empty stdout.
    """
    assert reason in REASONS, f"test bug: {reason!r} is not a reason word of the spec"
    assert command in RUNTIME_COMMANDS, f"test bug: {command!r} is not a runtime command"
    assert proc.timed_out is False, proc.explain()
    assert proc.returncode == 0, f"runtime command must exit 0:\n{proc.explain()}"
    assert proc.stderr == degraded_stderr(reason) + "\n", (
        f"stderr must be exactly one line {degraded_stderr(reason)!r}:\n{proc.explain()}"
    )
    expected = "" if on_fail == "silent" else NOTICES[command]
    if expected:
        assert proc.stdout == expected + "\n", (
            f"stdout must be exactly the notice line {expected!r}:\n{proc.explain()}"
        )
    else:
        assert proc.stdout == "", f"stdout must be empty:\n{proc.explain()}"


def assert_succeeded(proc: Proc) -> None:
    """A runtime command that did not degrade: exit 0 and an empty stderr."""
    assert proc.timed_out is False, proc.explain()
    assert proc.returncode == 0, f"runtime command must exit 0:\n{proc.explain()}"
    assert proc.stderr == "", f"stderr must be empty on success:\n{proc.explain()}"


def assert_within(proc: Proc, bound_s: float, label: str) -> None:
    """The process wall-clock time is at most ``bound_s`` (spec: timeout + 1.0 s)."""
    assert proc.elapsed <= bound_s, (
        f"{label}: wall-clock {proc.elapsed:.2f}s exceeds the bound {bound_s:.1f}s\n"
        f"{proc.explain()}"
    )


def degraded_path(state_dir: Path) -> Path:
    return state_dir / DEGRADED_FILE


def read_degraded(state_dir: Path) -> list[dict[str, Any]]:
    """The decoded ``degraded.jsonl`` rows; ``[]`` when the file does not exist."""
    path = degraded_path(state_dir)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def read_ingest_requests(state_dir: Path) -> dict[str, dict[str, Any]]:
    """``filename -> decoded request`` of the ingest queue; ``{}`` when absent."""
    queue = state_dir / INGEST_DIR
    if not queue.exists():
        return {}
    return {
        path.name: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(queue.iterdir())
        if path.is_file()
    }


def ingest_request_name(agent: str, session_ref: str) -> str:
    """The queue file name the spec prescribes for ``(agent, session_ref)``."""
    return hashlib.sha256(f"{agent}\0{session_ref}".encode()).hexdigest()[:16] + ".json"


def file_mode(path: Path) -> str:
    """The permission bits of ``path`` as an octal string (``'0600'``)."""
    return f"{stat.S_IMODE(path.lstat().st_mode):04o}"


def assert_inaccessible(path: Path, *, write: bool = False) -> None:
    """A permission-based input really is inaccessible to this process.

    Several cases are built with permission bits alone (``vault.yaml`` mode
    ``0000``, a state dir of ``0500``).  A process that may ignore the bits
    (root) would turn them into false reds, so the premise is checked and a
    failure is the suite's (``SetupError``), not the product's.  rev9 review.
    """
    what = "writable" if write else "readable"
    if os.access(path, os.W_OK if write else os.R_OK):
        raise SetupError(
            f"{path.name} is still {what} after chmod (mode {file_mode(path)}): the suite relies "
            "on permission bits and must not run with privileges that ignore them"
        )


_ISO_TZ = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?([+-]\d{2}:\d{2}|Z)$")


def is_iso8601_with_zone(value: object) -> bool:
    return isinstance(value, str) and _ISO_TZ.match(value) is not None


def assert_degraded_row(
    row: Mapping[str, Any], *, command: str, reason: str, agent: str | None
) -> None:
    """One ``memfw-hook-degraded/1`` record: six keys and the values the spec fixes."""
    assert set(row) == set(DEGRADED_KEYS), (
        f"degraded record keys differ from the spec: "
        f"extra={sorted(set(row) - set(DEGRADED_KEYS))} "
        f"missing={sorted(set(DEGRADED_KEYS) - set(row))} row={row!r}"
    )
    assert row["schema"] == DEGRADED_SCHEMA, row
    assert row["command"] == command, row
    assert row["reason"] == reason, row
    assert row["agent"] == agent, row
    assert is_iso8601_with_zone(row["at"]), f"'at' is not an ISO-8601 instant with a zone: {row!r}"
    elapsed = row["elapsed_ms"]
    assert isinstance(elapsed, int) and not isinstance(elapsed, bool) and elapsed >= 0, row


# ---------------------------------------------------------------------------
# Small text helpers for the rendered formats
# ---------------------------------------------------------------------------

CONTEXT_OPEN = "<!-- memfw:context phase=start pack="
CONTEXT_CLOSE = "<!-- memfw:end -->"
WRITEBACK_OPEN = "<!-- memfw:writeback advisory=true generator="
TRUNCATED_LINE = re.compile(r"^<!-- memfw:truncated items=(\d+) -->$")
ENTRY_LINE = re.compile(r"^- \[([^\]]+)\] (.*)$")


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def parse_hook_config_commands(document: Any) -> list[str]:
    """Every hook command string of a ``print-config`` JSON document."""
    commands: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "command" and isinstance(value, str):
                    commands.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(document)
    return commands


def shlex_value(command: str, option: str) -> str | None:
    """The value of ``option`` in a shell command string, parsed by shell rules."""
    words = shlex.split(command)
    for index, word in enumerate(words):
        if word == option and index + 1 < len(words):
            return words[index + 1]
        if word.startswith(option + "="):
            return word[len(option) + 1 :]
    return None
