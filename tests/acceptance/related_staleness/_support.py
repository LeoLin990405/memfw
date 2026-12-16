"""Black-box helpers for the related_staleness acceptance suite.

OpenSpec change: fix-related-projection-staleness (card agy-g6f, memfw 0.8.3-a).

The suite never imports or reads the product implementation.  It drives only
the public surfaces the change names:

* the memfw CLI (init, add, update, memory-related-build, memory-related);
* the memfw-mcp stdio server, native and with --fleet-compat (tools/call);
* vault.yaml and environment variables;
* the derived database file, which a test only rewrites in the scenarios the
  spec marks as a derived-database exception (see _tamper.py) and otherwise
  only hashes.

Reference behaviour ("the same command on v0.8.1 / v0.8.2") is recorded live:
the tagged release is unpacked with ``git archive`` from the repository object
store (the tag must still resolve to the pinned commit), given console scripts
generated from that release's own ``[project.scripts]``, and run with the same
interpreter, the same environment and the same fixture bytes as the build under
test.  Nothing of the tree under test is ever used for a reference run.

Everything is synthetic: a temporary HOME, temporary vaults, invented titles.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import select
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SUITE_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Binaries of the build under test
# ---------------------------------------------------------------------------

_ENV_BIN = os.environ.get("MEMFW_BIN")
BIN = Path(_ENV_BIN) if _ENV_BIN else Path(sys.executable).with_name("memfw")
_ENV_MCP = os.environ.get("MEMFW_MCP_BIN")
MCP_BIN = Path(_ENV_MCP) if _ENV_MCP else BIN.with_name("memfw-mcp")

# ---------------------------------------------------------------------------
# Synthetic vocabulary (spec 通用约定)
# ---------------------------------------------------------------------------

TITLE_PUB = "合成标题甲"
TITLE_SH = "合成标题乙"
TITLE_PRIV = "合成标题丙"
#: The renamed title of m-sh.  QUESTION 3 (ruled 2026-12-15 as recommended):
#: the spec's 「合成标题乙二」 contains the old title as a substring, so the
#: literal "输出中不出现「合成标题乙」" could never hold; the new title is one
#: that does not contain the old one.
TITLE_SH_NEW = "合成标题丁"
#: Title of m-sh in the other vault of the cross-vault scenario.
TITLE_OTHER_PRIVATE = "他库私有标题"

MARKER = "zeppelinmarker"
BODY_PUB = f"alpha bravo charlie {MARKER} echo foxtrot"
BODY_SH = f"alpha bravo charlie {MARKER}"
BODY_PRIV = f"alpha bravo charlie {MARKER} secretkiwi"

#: Remote clearance (spec 通用约定).
REMOTE = "public,shared"

ROW_KEYS = {"source", "id", "title", "path", "methods", "score", "evidence"}

#: The two reference releases and the commits their tags must resolve to.
REFS = {
    "v0.8.1": "c2dfd5b3ef9c5a27e144ff2a2dec3e039c78824f",
    "v0.8.2": "4438e615a4101b458a3a5213ad396710e2806d48",
}

#: Wide enough that no rendered traceback line wraps, whatever the install
#: path length, so a traceback comparison only has to normalise the path
#: prefix and the line numbers (spec: G6 audit M-9).
COLUMNS = "400"


def fixture_error(message: str) -> AssertionError:
    """A precondition failure: always an assertion, never an incidental error."""

    return AssertionError(f"FIXTURE: {message}")


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------

_HOME: Path | None = None


def set_session_home(path: object) -> None:
    global _HOME
    _HOME = Path(str(path))


def home() -> Path:
    global _HOME
    if _HOME is None:
        _HOME = Path(tempfile.mkdtemp(prefix="related-staleness-home-"))
    return _HOME


#: Variables that change how typer/rich render a traceback or an error panel,
#: dropped from every child environment so both installs render plain text (the
#: output is a pipe, not a terminal) at the pinned width.  The list is what the
#: installed renderers read: typer 0.27.3 and 0.29.3 (``rich_utils.py``:
#: ``GITHUB_ACTIONS`` / ``FORCE_COLOR`` / ``PY_COLORS`` force terminal output,
#: i.e. ANSI styles, ``_TYPER_FORCE_DISABLE_TERMINAL`` turns that off and
#: ``TERMINAL_WIDTH`` beats ``COLUMNS``; ``core.py``: ``TYPER_USE_RICH``;
#: ``main.py``: ``TYPER_STANDARD_TRACEBACK`` / ``_TYPER_STANDARD_TRACEBACK``) and
#: rich 15.0.0 (``console.py``: ``FORCE_COLOR``, ``NO_COLOR``,
#: ``TTY_COMPATIBLE``, ``TTY_INTERACTIVE``, ``TERM``, ``COLORTERM``, ``LINES``,
#: ``JUPYTER_COLUMNS``, ``JUPYTER_LINES``; ``COLUMNS`` is pinned instead).
#: ``CLICOLOR_FORCE`` is read by neither and dropped anyway.  GitHub Actions
#: exports ``GITHUB_ACTIONS=true``: before it was listed, the damaged-database
#: tracebacks of R8 came out styled on CI, and the M-9 normalisation (which
#: anchors on the plain ``│`` gutter) no longer lined the two installs up.
RENDERING_VARS = (
    "GITHUB_ACTIONS",
    "FORCE_COLOR",
    "PY_COLORS",
    "_TYPER_FORCE_DISABLE_TERMINAL",
    "TERMINAL_WIDTH",
    "TYPER_USE_RICH",
    "TYPER_STANDARD_TRACEBACK",
    "_TYPER_STANDARD_TRACEBACK",
    "CLICOLOR_FORCE",
    "TTY_COMPATIBLE",
    "TTY_INTERACTIVE",
    "NO_COLOR",
    "TERM",
    "COLORTERM",
    "LINES",
    "JUPYTER_COLUMNS",
    "JUPYTER_LINES",
)

#: ANSI escape sequences (CSI such as colours, and OSC such as hyperlinks).
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")


def strip_ansi(text: str) -> str:
    """``text`` without ANSI escape sequences, for substring checks only.

    Byte comparisons (with the reference release) use the raw bytes; a
    substring check runs on the stripped text, because a style code inside a
    word would otherwise hide the word from the check.
    """

    return _ANSI.sub("", text)


def clean_env(
    extra: dict[str, str] | None = None, *, pythonpath: str | None = None
) -> dict[str, str]:
    """Environment with no memfw setting and no proxy, HOME under pytest's tmp,
    and none of the RENDERING_VARS (COLUMNS pinned instead)."""

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("MEMFW_") and not key.upper().endswith("_PROXY")
    }
    for key in RENDERING_VARS:
        env.pop(key, None)
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    env["COLUMNS"] = COLUMNS
    root = home()
    env["HOME"] = str(root)
    env["XDG_DATA_HOME"] = str(root / "xdg-data")
    env["XDG_CONFIG_HOME"] = str(root / "xdg-config")
    env["XDG_CACHE_HOME"] = str(root / "xdg-cache")
    if pythonpath is not None:
        env["PYTHONPATH"] = pythonpath
    if extra:
        env.update(extra)
    return env


# ---------------------------------------------------------------------------
# Installs: the build under test and the live reference releases
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Install:
    """One runnable memfw: its two console scripts and its import path."""

    name: str
    memfw: Path
    memfw_mcp: Path
    #: None keeps the PYTHONPATH the runner set for the tree under test.
    pythonpath: str | None
    #: Directory that contains ``src/memfw`` (for traceback normalisation).
    root: Path


def _package_root(pythonpath: str | None) -> Path:
    """Where the memfw package of an install is imported from (public fact)."""

    proc = subprocess.run(
        [sys.executable, "-c", "import memfw, sys; sys.stdout.write(memfw.__file__)"],
        env=clean_env(pythonpath=pythonpath),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        raise fixture_error(f"cannot import memfw: {proc.stderr[-2000:]}")
    # .../src/memfw/__init__.py -> the directory that holds src/
    return Path(proc.stdout).resolve().parents[2]


_TESTED: Install | None = None


def under_test() -> Install:
    """The build under test: the console scripts the runner points at."""

    global _TESTED
    if _TESTED is None:
        _TESTED = Install("tested", BIN, MCP_BIN, None, _package_root(None))
    return _TESTED


def _git_dir() -> str:
    override = os.environ.get("MEMFW_GIT_DIR")
    if override:
        return override
    proc = subprocess.run(
        ["git", "-C", str(SUITE_DIR), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        raise fixture_error(f"no git repository around the suite: {proc.stderr!r}")
    return proc.stdout.strip()


def _wrapper(target: str) -> str:
    """A console script exactly like the one an installer writes for target."""

    module, _, func = target.partition(":")
    shebang = BIN.read_text(encoding="utf-8").splitlines()[0]
    if not shebang.startswith("#!"):
        raise fixture_error(f"{BIN} has no shebang line: {shebang!r}")
    return (
        f"{shebang}\n"
        "# -*- coding: utf-8 -*-\n"
        "import sys\n"
        f"from {module} import {func}\n"
        'if __name__ == "__main__":\n'
        '    if sys.argv[0].endswith("-script.pyw"):\n'
        "        sys.argv[0] = sys.argv[0][:-11]\n"
        '    elif sys.argv[0].endswith(".exe"):\n'
        "        sys.argv[0] = sys.argv[0][:-4]\n"
        f"    sys.exit({func}())\n"
    )


def materialize_reference(tag: str, dest: Path) -> Install:
    """Unpack a tagged release and give it its own console scripts."""

    expected = REFS[tag]
    git_dir = _git_dir()
    resolved = subprocess.run(
        ["git", "--git-dir", git_dir, "rev-parse", "--verify", f"{tag}^{{commit}}"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if resolved.returncode != 0 or resolved.stdout.strip() != expected:
        raise fixture_error(
            f"tag {tag} must resolve to {expected}, got {resolved.stdout.strip()!r} "
            f"{resolved.stderr.strip()!r}"
        )
    root = dest / tag
    root.mkdir(parents=True)
    archive = subprocess.run(
        ["git", "--git-dir", git_dir, "archive", "--format=tar", expected, "src", "packages"],
        capture_output=True,
        timeout=300,
    )
    if archive.returncode != 0:
        raise fixture_error(f"git archive {tag} failed: {archive.stderr[-2000:]!r}")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(root, filter="data")
    pyproject = subprocess.run(
        ["git", "--git-dir", git_dir, "show", f"{expected}:pyproject.toml"],
        capture_output=True,
        timeout=60,
    )
    scripts = tomllib.loads(pyproject.stdout.decode("utf-8"))["project"]["scripts"]
    bindir = root / "bin"
    bindir.mkdir()
    for name in ("memfw", "memfw-mcp"):
        script = bindir / name
        script.write_text(_wrapper(scripts[name]), encoding="utf-8")
        script.chmod(0o755)
    parts = [str(root / "src")]
    for pattern in ("packages/*/src", "packages/adapters/*/src"):
        parts += [str(path) for path in sorted(root.glob(pattern)) if path.is_dir()]
    pythonpath = os.pathsep.join(parts)
    install = Install(tag, bindir / "memfw", bindir / "memfw-mcp", pythonpath, root)
    found = _package_root(pythonpath)
    if found != root.resolve():
        raise fixture_error(f"reference {tag} imports memfw from {found}, not from {root}")
    # Compile the bytecode once, so the first measured run is not a cold one.
    warm = run_cli("--help", install=install)
    if warm.returncode != 0:
        raise fixture_error(f"reference {tag} does not start: {warm.stderr[-2000:]}")
    return install


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@dataclass
class CliRun:
    args: list[str]
    returncode: int
    stdout_bytes: bytes
    stderr_bytes: bytes
    seconds: float = 0.0
    install: str = ""

    @property
    def stdout(self) -> str:
        return self.stdout_bytes.decode("utf-8", errors="replace")

    @property
    def stderr(self) -> str:
        return self.stderr_bytes.decode("utf-8", errors="replace")

    def describe(self) -> str:
        return (
            f"[{self.install}] memfw {' '.join(self.args)} -> exit {self.returncode}\n"
            f"stdout={self.stdout[:1500]!r}\nstderr={self.stderr[-1500:]!r}"
        )


def run_cli(
    *args: object,
    install: Install | None = None,
    cwd: object | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 600.0,
) -> CliRun:
    """Run one memfw console script.  Never raises on a non-zero exit."""

    install = install or under_test()
    argv = [str(arg) for arg in args]
    started = time.perf_counter()
    proc = subprocess.run(
        [str(install.memfw), *argv],
        cwd=None if cwd is None else str(cwd),
        env=clean_env(env, pythonpath=install.pythonpath),
        capture_output=True,
        timeout=timeout,
    )
    elapsed = time.perf_counter() - started
    return CliRun(argv, proc.returncode, proc.stdout, proc.stderr, elapsed, install.name)


def related_cli(
    subject: str,
    *,
    vault: Path,
    install: Install | None = None,
    clearance: str | None = REMOTE,
    related_db: object | None = None,
    limit: int | None = None,
    root: object | None = None,
    cwd: object | None = None,
    env: dict[str, str] | None = None,
) -> CliRun:
    """memfw memory-related with only the options a scenario needs.

    The vault is the working directory unless cwd says otherwise, so the
    default ``--root .`` judges against it and no option unknown to v0.8.1 is
    passed.  clearance=None leaves MEMFW_MCP_CLEARANCE unset.
    """

    args: list[object] = ["memory-related", subject]
    args += ["--related-db", related_db if related_db is not None else vault / RELATED_DB]
    if limit is not None:
        args += ["--limit", limit]
    if root is not None:
        args += ["--root", root]
    extra = dict(env or {})
    if clearance is not None:
        extra["MEMFW_MCP_CLEARANCE"] = clearance
    return run_cli(*args, install=install, cwd=cwd if cwd is not None else vault, env=extra)


def parse_related(run: CliRun) -> dict[str, Any]:
    assert run.returncode == 0, f"expected exit 0\n{run.describe()}"
    try:
        payload = json.loads(run.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"stdout is not JSON\n{run.describe()}") from exc
    assert isinstance(payload, dict) and isinstance(payload.get("related"), list), run.describe()
    return payload


def strict_json(text: str) -> Any:
    """RFC 8259 JSON: NaN and +/-Infinity literals are refused."""

    def refuse(literal: str) -> Any:
        raise ValueError(f"non-standard JSON literal {literal}")

    return json.loads(text, parse_constant=refuse)


def assert_cli_error(run: CliRun, message: str, *, paths: Sequence[object] = ()) -> None:
    """Spec error form: stdout empty, stderr exactly one line, exit 2."""

    assert run.returncode == 2, f"expected exit 2\n{run.describe()}"
    assert run.stdout_bytes == b"", f"stdout must be empty\n{run.describe()}"
    assert run.stderr.splitlines() == [message], (
        f"stderr must be exactly the line {message!r}\n{run.describe()}"
    )
    assert run.stderr in (message, message + "\n"), f"stderr is more than one line: {run.stderr!r}"
    assert_clean_text(run.stderr, paths=paths)


def assert_clean_text(text: str, *, paths: Sequence[object] = ()) -> None:
    """No traceback, no SQLite error text and no fixture path in text.

    Checked on the text with ANSI escape sequences removed (strip_ansi).
    """

    text = strip_ansi(text)
    assert "Traceback" not in text, f"traceback leaked: {text!r}"
    for needle in ("sqlite", "SQLite", "no such table", "database is locked", "not a database"):
        assert needle not in text, f"raw SQLite error text {needle!r} leaked: {text!r}"
    candidates = {str(home()), os.path.realpath(home())}
    for path in paths:
        candidates.add(str(path))
        candidates.add(os.path.realpath(str(path)))
    for candidate in candidates:
        assert candidate not in text, f"path {candidate!r} leaked into {text!r}"


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


@dataclass
class McpReply:
    """One tools/call answer: the raw JSON-RPC line and its parsed form."""

    raw: str
    message: dict[str, Any]
    request_id: int

    @property
    def result(self) -> dict[str, Any]:
        assert "result" in self.message, f"JSON-RPC error instead of a result: {self.raw}"
        return self.message["result"]

    @property
    def text(self) -> str:
        return "\n".join(
            item.get("text", "")
            for item in self.result.get("content", [])
            if item.get("type") == "text"
        )

    @property
    def is_error(self) -> bool:
        return bool(self.result.get("isError"))

    @property
    def normalized(self) -> str:
        """The response line with the request id masked (spec 通用约定)."""

        token = f'"id": {self.request_id}'
        assert self.raw.count(token) >= 1, f"request id not found in {self.raw!r}"
        return self.raw.replace(token, '"id": "<id>"', 1)

    def payload(self) -> dict[str, Any]:
        assert not self.is_error, f"unexpected tool error: {self.text!r}"
        return json.loads(self.text)


class McpSession:
    def __init__(self, proc: subprocess.Popen[str], install: Install) -> None:
        self.proc = proc
        self.install = install
        self._next_id = 0

    def _send(self, payload: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def _read(self, timeout: float) -> str:
        assert self.proc.stdout is not None
        readable, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not readable:
            raise AssertionError(f"[{self.install.name}] MCP server silent for {timeout}s")
        line = self.proc.stdout.readline()
        if not line:
            raise AssertionError(
                f"[{self.install.name}] MCP server closed its stdout (exit {self.proc.poll()})"
            )
        return line

    def request_raw(self, method: str, params: dict[str, Any], timeout: float = 120.0) -> McpReply:
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            line = self._read(timeout)
            message = json.loads(line)
            if message.get("id") == request_id:
                return McpReply(line.rstrip("\n"), message, request_id)

    def call(self, name: str, arguments: dict[str, Any]) -> McpReply:
        return self.request_raw("tools/call", {"name": name, "arguments": arguments})

    def related(self, subject: str, limit: int | None = None) -> McpReply:
        arguments: dict[str, Any] = {"memory_id": subject}
        if limit is not None:
            arguments["limit"] = limit
        return self.call("memory_related", arguments)

    def tool_names(self) -> list[str]:
        reply = self.request_raw("tools/list", {})
        return sorted(tool["name"] for tool in reply.result["tools"])

    def alive(self) -> bool:
        return self.proc.poll() is None


@contextmanager
def mcp_session(
    vault: Path,
    *,
    fleet: bool,
    install: Install | None = None,
    clearance: str | None = REMOTE,
    env: dict[str, str] | None = None,
) -> Iterator[McpSession]:
    install = install or under_test()
    extra = dict(env or {})
    if clearance is not None:
        extra["MEMFW_MCP_CLEARANCE"] = clearance
    args = [str(install.memfw_mcp), "--root", str(vault)]
    if fleet:
        args.append("--fleet-compat")
    stderr_file = tempfile.TemporaryFile()
    proc = subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=stderr_file,
        text=True,
        encoding="utf-8",
        bufsize=1,
        cwd=str(vault),
        env=clean_env(extra, pythonpath=install.pythonpath),
    )
    session = McpSession(proc, install)
    try:
        session.request_raw(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "related-staleness-acceptance", "version": "1"},
            },
        )
        session._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        names = session.tool_names()
        # Positive control: --fleet-compat really switched the Fleet layer on
        # (and only then), so a Fleet result is not a native one in disguise.
        assert "memory_related" in names, f"memory_related not listed: {names}"
        assert ("memory_explore" in names) == fleet, (
            f"FIXTURE: fleet={fleet} but tools/list is {names}"
        )
        yield session
    finally:
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            pass
        stderr_file.close()


def assert_mcp_error(reply: McpReply, text: str, *, paths: Sequence[object] = ()) -> None:
    """Spec: a tool error whose text is exactly text."""

    assert reply.is_error, f"expected a tool error {text!r}, got {reply.raw}"
    assert reply.text == text, f"tool error text must be exactly {text!r}, got {reply.text!r}"
    assert_clean_text(reply.raw, paths=paths)


# ---------------------------------------------------------------------------
# Vaults and derived databases
# ---------------------------------------------------------------------------

RELATED_DB = ".memfw-related.sqlite"


@dataclass(frozen=True)
class Mem:
    id: str
    title: str
    body: str
    privacy: str = "public"


def standard_memories() -> list[Mem]:
    return [
        Mem("m-pub", TITLE_PUB, BODY_PUB, "public"),
        Mem("m-sh", TITLE_SH, BODY_SH, "shared"),
        Mem("m-priv", TITLE_PRIV, BODY_PRIV, "local-private"),
    ]


def init_vault(path: Path) -> Path:
    proc = run_cli("init", path)
    if proc.returncode != 0:
        raise fixture_error(f"memfw init failed: {proc.describe()}")
    return path


def add_memory(vault: Path, mem: Mem) -> None:
    proc = run_cli(
        "add",
        "--root",
        vault,
        "--id",
        mem.id,
        "--title",
        mem.title,
        "--body",
        mem.body,
        "--privacy",
        mem.privacy,
    )
    if proc.returncode != 0:
        raise fixture_error(f"memfw add {mem.id} failed: {proc.describe()}")


def clone_memories(vault: Path, template_id: str, mems: Sequence[Mem], *, tags: int = 0) -> None:
    """Write many memories at once, each a copy of one that memfw add wrote.

    Thousands of ``memfw add`` processes would take most of an hour; the
    product's own file for template_id is the template, so the format is
    whatever the build under test writes.  Only id, title, privacy, tags and
    body are substituted.
    """

    template = (vault / "memories" / f"{template_id}.md").read_text(encoding="utf-8")
    head, sep, _ = template.partition("\n---\n")
    if not sep or not head.startswith("---\n"):
        raise fixture_error(f"unexpected memory file layout: {template[:200]!r}")
    lines = head.splitlines()

    def replace(key: str, value: str, source: list[str]) -> list[str]:
        hits = [i for i, line in enumerate(source) if line.startswith(f"{key}:")]
        if len(hits) != 1:
            raise fixture_error(f"template has {len(hits)} {key!r} lines: {head!r}")
        out = list(source)
        out[hits[0]] = f"{key}: {value}"
        return out

    for mem in mems:
        fields = replace("id", mem.id, lines)
        fields = replace("title", mem.title, fields)
        fields = replace("privacy", mem.privacy, fields)
        if tags:
            stem = mem.id.replace("-", "")
            fields = replace(
                "tags", "[" + ", ".join(f"{stem}t{j:03d}" for j in range(tags)) + "]", fields
            )
        text = "\n".join(fields) + "\n---\n\n" + mem.body + "\n"
        (vault / "memories" / f"{mem.id}.md").write_text(text, encoding="utf-8")


def build_related_db(
    vault: Path,
    db: Path | None = None,
    *,
    env: dict[str, str] | None = None,
    extra_args: Sequence[object] = (),
) -> Path:
    target = db if db is not None else vault / RELATED_DB
    proc = run_cli(
        "memory-related-build", "--root", vault, "--related-db", target, *extra_args, env=env
    )
    if proc.returncode != 0 or not target.is_file():
        raise fixture_error(f"memory-related-build failed: {proc.describe()}")
    return target


def rename_memory(vault: Path, memory_id: str, title: str) -> None:
    proc = run_cli("update", memory_id, "--root", vault, "--title", title)
    if proc.returncode != 0:
        raise fixture_error(f"memfw update --title failed: {proc.describe()}")
    text = (vault / "memories" / f"{memory_id}.md").read_text(encoding="utf-8")
    if f"title: {title}\n" not in text:
        raise fixture_error(f"the rename of {memory_id} did not reach its file: {text[:300]!r}")


def build_vault(path: Path, mems: Sequence[Mem], *, db: bool = True) -> Path:
    init_vault(path)
    for mem in mems:
        add_memory(path, mem)
    if db:
        build_related_db(path)
    return path


def append_vault_yaml(vault: Path, text: str) -> None:
    target = vault / "vault.yaml"
    current = target.read_text(encoding="utf-8")
    if not current.endswith("\n"):
        current += "\n"
    target.write_text(current + text, encoding="utf-8")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def db_state(db: Path) -> dict[str, Any]:
    """sha256 of the derived database and the listing of its directory."""

    return {
        "sha256": sha256_file(db) if db.is_file() else None,
        "listing": sorted(os.listdir(db.parent)),
        "side_files": sorted(
            name for name in os.listdir(db.parent) if name.startswith(db.name) and name != db.name
        ),
    }


# ---------------------------------------------------------------------------
# Scenes: a fixture directory that is restored byte for byte before each use
# ---------------------------------------------------------------------------


def _make_writable(path: Path) -> None:
    if not path.exists():
        return
    for item in [path, *path.rglob("*")]:
        try:
            mode = item.lstat().st_mode
            if not stat.S_ISLNK(mode):
                item.chmod(
                    mode | stat.S_IWUSR | stat.S_IRUSR | (stat.S_IXUSR if item.is_dir() else 0)
                )
        except OSError:
            pass


@dataclass
class Scene:
    """A fixture built once per session in ``live`` and restored from a copy.

    Every run starts from the same bytes at the same absolute paths, so a
    reference run and a run of the build under test see identical input, and
    whatever one of them writes never reaches the other.
    """

    base: Path
    note: str = ""
    _snapshot: Path = field(init=False)

    def __post_init__(self) -> None:
        self._snapshot = self.base / "pristine"

    @property
    def live(self) -> Path:
        return self.base / "live"

    @property
    def vault(self) -> Path:
        return self.live / "vault"

    @property
    def db(self) -> Path:
        return self.vault / RELATED_DB

    def freeze(self) -> Scene:
        if self._snapshot.exists():
            _make_writable(self._snapshot)
            shutil.rmtree(self._snapshot)
        shutil.copytree(self.live, self._snapshot, symlinks=True)
        return self

    def reset(self, yaml: str | None = None) -> Path:
        """Restore the frozen bytes; append yaml to vault.yaml when given."""

        _make_writable(self.live)
        if self.live.exists():
            shutil.rmtree(self.live)
        shutil.copytree(self._snapshot, self.live, symlinks=True)
        if yaml is not None:
            append_vault_yaml(self.vault, yaml)
        return self.vault


# ---------------------------------------------------------------------------
# Comparison against a reference release
# ---------------------------------------------------------------------------

_LINE_NUMBER = re.compile(r"(\.py):\d+( in )")
_GUTTER = re.compile(r"^(│\s*)(❱\s*)?\d+(\s+│)")
_PAD = re.compile(r"\s+│$")


def normalize_traceback(text: str, roots: Sequence[Path]) -> str:
    """G6 audit M-9 normalisation of a rendered traceback.

    * the install prefix of every root (the tree under test, the reference
      tree and the console-script directory) becomes ``<ROOT>``;
    * frame line numbers (``file.py:NNN in``) and the line numbers of the
      source gutter become ``<N>``;
    * the padding the box adds before its right border goes, because it only
      moves with the prefix length.

    Everything else - frame files, functions, code lines, exception type and
    message - stays byte for byte.
    """

    for root in sorted(
        {str(r) for r in roots} | {os.path.realpath(str(r)) for r in roots}, key=len, reverse=True
    ):
        text = text.replace(root, "<ROOT>")
    out = []
    for line in text.splitlines():
        line = _LINE_NUMBER.sub(r"\1:<N>\2", line)
        line = _GUTTER.sub(lambda m: f"│ {'❱ ' if m.group(2) else ''}<N> │", line)
        line = _PAD.sub(" │", line)
        out.append(line)
    return "\n".join(out)


def comparable_cli(run: CliRun, install: Install) -> tuple[int, bytes, bytes]:
    """CLI outcome for a byte comparison; tracebacks normalised per M-9 only."""

    stderr = run.stderr_bytes
    if b"Traceback" in stderr:
        roots = [install.root, install.memfw.parent]
        stderr = normalize_traceback(run.stderr, roots).encode("utf-8")
    return run.returncode, run.stdout_bytes, stderr


def assert_same_cli(reference: CliRun, ref_install: Install, current: CliRun) -> None:
    left = comparable_cli(reference, ref_install)
    right = comparable_cli(current, under_test())
    assert right == left, (
        "output differs from the reference release\n"
        f"--- reference ---\n{reference.describe()}\n--- under test ---\n{current.describe()}\n"
        f"normalised reference stderr:\n{left[2].decode('utf-8', 'replace')}\n"
        f"normalised stderr under test:\n{right[2].decode('utf-8', 'replace')}"
    )


@dataclass(frozen=True)
class Request:
    subject: str
    limit: int | None = None


def observe(
    scene: Scene,
    entry: str,
    requests: Sequence[Request],
    *,
    install: Install | None = None,
    yaml: str | None = None,
    clearance: str | None = REMOTE,
    env: dict[str, str] | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """Run requests through one entry on freshly restored fixture bytes.

    Returns the outcomes (CliRun or McpReply) and the derived database state
    after the run.
    """

    install = install or under_test()
    vault = scene.reset(yaml)
    outcomes: list[Any] = []
    if entry == "cli":
        for request in requests:
            outcomes.append(
                related_cli(
                    request.subject,
                    vault=vault,
                    install=install,
                    clearance=clearance,
                    limit=request.limit,
                    env=env,
                )
            )
    else:
        with mcp_session(
            vault, fleet=(entry == "fleet"), install=install, clearance=clearance, env=env
        ) as session:
            for request in requests:
                outcomes.append(session.related(request.subject, request.limit))
    return outcomes, db_state(scene.db)


ENTRIES = ("cli", "native", "fleet")


def assert_same_as_reference(
    scene: Scene,
    entry: str,
    requests: Sequence[Request],
    reference: Install,
    *,
    yaml: str | None = None,
    clearance: str | None = REMOTE,
    env: dict[str, str] | None = None,
    compare_db: bool = True,
) -> list[Any]:
    """Byte comparison of one entry against the reference release.

    The database state after the run is compared as well (sha256 and side
    files), which is what "每份派生库运行后的 sha256 与在 v0.8.2 上运行后相同"
    asks for.  Returns the outcomes under test.
    """

    ref_out, ref_db = observe(
        scene, entry, requests, install=reference, yaml=yaml, clearance=clearance, env=env
    )
    cur_out, cur_db = observe(scene, entry, requests, yaml=yaml, clearance=clearance, env=env)
    for request, left, right in zip(requests, ref_out, cur_out, strict=True):
        if entry == "cli":
            assert_same_cli(left, reference, right)
        else:
            assert right.normalized == left.normalized, (
                f"[{entry}] {request} differs from {reference.name}\n"
                f"reference: {left.raw}\nunder test: {right.raw}"
            )
    if compare_db:
        assert cur_db["sha256"] == ref_db["sha256"], (
            f"[{entry}] derived database after the run differs from {reference.name}: "
            f"{cur_db} vs {ref_db}"
        )
        assert cur_db["side_files"] == ref_db["side_files"], (cur_db, ref_db)
    return cur_out


# ---------------------------------------------------------------------------
# Three-entry helpers
# ---------------------------------------------------------------------------


def related_rows_any(outcome: Any) -> list[dict[str, Any]]:
    """Neighbour rows of a successful CLI run or MCP reply."""

    if isinstance(outcome, CliRun):
        return parse_related(outcome)["related"]
    return outcome.payload()["related"]


def assert_unavailable(outcome: Any, *, paths: Sequence[object] = ()) -> None:
    """The unified related_unavailable form of the entry outcome came from."""

    if isinstance(outcome, CliRun):
        assert_cli_error(outcome, "error: related_unavailable", paths=paths)
    else:
        assert_mcp_error(outcome, "related_unavailable", paths=paths)


def run_three(
    scene: Scene,
    requests: Sequence[Request],
    *,
    yaml: str | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, tuple[list[Any], dict[str, Any]]]:
    """The three entries of the build under test on the same restored bytes."""

    return {entry: observe(scene, entry, requests, yaml=yaml, env=env) for entry in ENTRIES}
