"""Shared harness of the ``unify-sqlite-snapshot`` acceptance suite.

Black box only
--------------
The suite drives two public entry points of the tree under test: the
``memfw`` command line (``init``, ``add``, ``graph rebuild``,
``memory-related-build``, ``graph health``, ``working read``) and the
``memfw-mcp`` stdio server (``working_update``, ``working_read``,
``memory_context``, ``conversations_handoff``).  No ``memfw`` module is
imported.  The projections and the working-graph store are only touched from
the outside, the way an operator or a foreign ``sqlite3`` process would: the
journal mode is switched, a write lock is held, a ``-wal`` file is placed
next to a file, a file is replaced by a symlink, a header byte is changed or
the mode bits are changed.

Goldens
-------
Every case below is a function ``case(workdir) -> Measured``.  The same
function is run by ``record_goldens.py`` on the base commit (``v0.8.2``) and
by the tests on the commit under test, so the recorder and the tests cannot
drift apart.  ``Measured.golden`` is the normalised, byte-comparable result;
``Measured.facts`` carries the decoded payloads for the spec assertions of the
tests.  Normalisation is documented in ``README.md`` and implemented only in
:func:`normalize_text` / :func:`normalize_value`.

This module does not import pytest, so the recorder can use it too.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

#: Synthetic clock and id seed for ``memfw add`` (public ``--now`` / ``--id-seed``).
FIXED_NOW = "2026-01-05T10:00:00Z"

#: The synthetic app namespace of every MCP / CLI call.
APP = "appx"

#: The working-graph session of the WG scenarios (card: ``s-1``).
SESSION_REF = "s-1"

#: The synthetic conversation the handoff reads.  It carries the same id as
#: the working-graph session: a handoff only attaches the working graph of
#: its own session (otherwise it reports ``working_omitted``).
CONVERSATION_ID = SESSION_REF

#: Synthetic memory count of the graph vault.
MEMORY_COUNT = 24

#: Page size SQLite gives the projections on this host (asserted, not assumed).
MAIN_PAGE_SIZE = 4096

#: Page size of the "different page size" stray-WAL variants.
OTHER_PAGE_SIZE = 512

#: WAL magic numbers (big endian) and the WAL format version of SQLite 3.
WAL_MAGICS = (0x377F0682, 0x377F0683)
WAL_FORMAT = 3007000
WAL_FILE_HEADER = 32
WAL_FRAME_HEADER = 24

#: Environment variables that never reach a child process.
_PROXY_KEYS = frozenset(
    {
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "ftp_proxy",
        "socks_proxy",
    }
)

#: Child-process timeout of one product command.
COMMAND_TIMEOUT = 240.0

#: How long a writer child may take to take its lock / to roll back.
WRITER_READY_TIMEOUT = 120.0
WRITER_STOP_TIMEOUT = 60.0

#: Strings the graph-health stderr must not carry (spec: no SQLite details).
SQLITE_DETAIL_NEEDLES = (
    "sqlite",
    "malformed",
    "not a database",
    "database disk image",
    "no such table",
    "unable to open database",
    "database is locked",
    "traceback",
)


class SetupError(RuntimeError):
    """The fixture could not be built (not a product verdict)."""


# --------------------------------------------------------------------------- #
# Binaries and environment
# --------------------------------------------------------------------------- #


def binary(name: str) -> str:
    """``memfw`` / ``memfw-mcp`` of the tree under test.

    ``MEMFW_BIN`` (exported by ``tests/acceptance/run_at_ref.sh``) wins; its
    sibling ``memfw-mcp`` is used for the server.  Otherwise the script next
    to the running interpreter is used.
    """

    exported = os.environ.get("MEMFW_BIN")
    if exported:
        candidate = Path(exported)
        if name != "memfw":
            candidate = candidate.with_name(name)
        if candidate.is_file():
            return str(candidate)
    sibling = Path(sys.executable).with_name(name)
    if sibling.is_file():
        return str(sibling)
    raise SetupError(f"cannot find {name!r}; set MEMFW_BIN or use the suite venv")


@dataclass
class Sandbox:
    """One isolated HOME / XDG / TMPDIR / cwd for the product processes."""

    root: Path

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def tmp(self) -> Path:
        return self.root / "tmp"

    @property
    def work(self) -> Path:
        return self.root / "work"

    @property
    def data_root(self) -> Path:
        return self.home / ".local" / "share" / "memfw"

    def create(self) -> Sandbox:
        for path in (self.home, self.tmp, self.work):
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
        return self

    def env(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        """A child environment: isolated, no proxies, no ambient ``MEMFW_*``."""

        env: dict[str, str] = {}
        for key, value in os.environ.items():
            lowered = key.lower()
            if lowered in _PROXY_KEYS or lowered.endswith("_proxy"):
                continue
            if key.startswith(("MEMFW_", "XDG_", "FLEET_")):
                continue
            if key in {"HOME", "TMPDIR", "PYTHONWARNINGS", "PYTHONSTARTUP"}:
                continue
            env[key] = value
        env["HOME"] = str(self.home)
        env["XDG_DATA_HOME"] = str(self.home / ".local" / "share")
        env["XDG_CONFIG_HOME"] = str(self.home / ".config")
        env["XDG_CACHE_HOME"] = str(self.home / ".cache")
        env["XDG_STATE_HOME"] = str(self.home / ".local" / "state")
        env["TMPDIR"] = str(self.tmp)
        env["NO_PROXY"] = "*"
        env["NO_COLOR"] = "1"
        env["TERM"] = "dumb"
        env["COLUMNS"] = "80"
        # Interpreter warnings (they differ between Python versions) are not
        # part of the product output this suite compares.
        env["PYTHONWARNINGS"] = "ignore"
        # Usage metering off: the read-only entries must not be blamed for
        # an unrelated metering write (same switch as the WG suite).
        env["MEMFW_USAGE_SIGNAL"] = "0"
        env.update(extra or {})
        return env


@dataclass
class Command:
    """A finished product subprocess."""

    args: list[str]
    returncode: int
    stdout: str
    stderr: str

    def describe(self) -> str:
        return (
            f"command={self.args!r}\nexit={self.returncode}\n"
            f"stdout={self.stdout[-2000:]!r}\nstderr={self.stderr[-2000:]!r}"
        )


def run_cli(
    sandbox: Sandbox,
    args: Sequence[str],
    *,
    stdin: str | None = None,
    extra: Mapping[str, str] | None = None,
) -> Command:
    """Run the ``memfw`` CLI of the tree under test inside ``sandbox``."""

    argv = [binary("memfw"), *args]
    done = subprocess.run(
        argv,
        input=stdin,
        capture_output=True,
        text=True,
        env=sandbox.env(extra),
        cwd=str(sandbox.work),
        timeout=COMMAND_TIMEOUT,
        check=False,
    )
    return Command(list(args), done.returncode, done.stdout, done.stderr)


def require_ok(command: Command, what: str) -> Command:
    if command.returncode != 0:
        raise SetupError(f"{what} failed\n{command.describe()}")
    return command


def parse_json(text: str, what: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise AssertionError(f"{what}: output is not JSON ({exc}): {text[:2000]!r}") from exc


# --------------------------------------------------------------------------- #
# MCP stdio client (newline-delimited JSON-RPC, one short-lived server)
# --------------------------------------------------------------------------- #


@dataclass
class MCPRun:
    returncode: int
    stdout: str
    stderr: str
    responses: list[dict[str, Any] | None]

    def response(self, index: int) -> dict[str, Any]:
        value = self.responses[index]
        if value is None:
            raise AssertionError(
                f"memfw-mcp gave no answer to call {index}; exit={self.returncode} "
                f"stderr={self.stderr[-1500:]!r}"
            )
        return value


def mcp_run(
    sandbox: Sandbox,
    vault: Path,
    calls: Sequence[tuple[str, Mapping[str, Any]]],
    *,
    extra: Mapping[str, str] | None = None,
) -> MCPRun:
    """Start one ``memfw-mcp``, send ``initialize`` plus ``tools/call`` requests."""

    requests: list[dict[str, Any]] = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "acceptance-sqlitesnap", "version": "0"},
            },
        }
    ]
    for number, (name, arguments) in enumerate(calls, start=2):
        requests.append(
            {
                "jsonrpc": "2.0",
                "id": number,
                "method": "tools/call",
                "params": {"name": name, "arguments": dict(arguments)},
            }
        )
    done = subprocess.run(
        [binary("memfw-mcp"), "--root", str(vault), "--app", APP],
        input="\n".join(json.dumps(item, ensure_ascii=False) for item in requests) + "\n",
        capture_output=True,
        text=True,
        env=sandbox.env(extra),
        cwd=str(sandbox.work),
        timeout=COMMAND_TIMEOUT,
        check=False,
    )
    by_id: dict[int, dict[str, Any]] = {}
    for line in done.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict) and isinstance(message.get("id"), int):
            by_id[message["id"]] = message
    responses = [by_id.get(number) for number in range(2, len(calls) + 2)]
    return MCPRun(done.returncode, done.stdout, done.stderr, responses)


def tool_text(response: Mapping[str, Any]) -> tuple[bool, str]:
    """``(is_error, text)`` of a raw ``tools/call`` answer (JSON-RPC errors too)."""

    if "error" in response:
        error = response.get("error") or {}
        return True, json.dumps(error, ensure_ascii=False, sort_keys=True)
    result = response.get("result") or {}
    blocks = result.get("content") or []
    text = "\n".join(str(block.get("text", "")) for block in blocks if block.get("type") == "text")
    return bool(result.get("isError")), text


# --------------------------------------------------------------------------- #
# Normalisation (the only place that decides what is masked)
# --------------------------------------------------------------------------- #

#: ISO-8601 UTC timestamps with a time part, as the product prints them.
_ISO_TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})")

#: JSON keys whose value is a clock reading or a duration.
VOLATILE_TS_KEYS = frozenset({"generated_at", "created_at", "updated_at", "projected_at"})


@dataclass
class Placeholders:
    """Run-specific path prefixes, replaced before a comparison."""

    pairs: list[tuple[str, str]] = field(default_factory=list)

    def add(self, path: Path | str, label: str) -> None:
        raw = str(path)
        variants = {raw}
        try:
            variants.add(str(Path(raw).resolve()))
        except OSError:  # pragma: no cover - resolve of an existing tmp dir
            pass
        for variant in variants:
            if variant and variant not in {"/", "."}:
                self.pairs.append((variant, label))
        # Longest first, so a nested path is replaced before its parent.
        self.pairs.sort(key=lambda item: len(item[0]), reverse=True)

    def apply(self, text: str) -> str:
        for raw, label in self.pairs:
            text = text.replace(raw, label)
        return text


def normalize_value(value: Any) -> Any:
    """Mask clock / duration values inside a decoded JSON payload."""

    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if key in VOLATILE_TS_KEYS and isinstance(item, str) and _ISO_TS.fullmatch(item):
                out[key] = f"<{key}>"
            elif key.endswith("_ms") and isinstance(item, (int, float)):
                out[key] = 0
            else:
                out[key] = normalize_value(item)
        return out
    if isinstance(value, list):
        return [normalize_value(item) for item in value]
    return value


def normalize_text(text: str, placeholders: Placeholders) -> str:
    """Mask ``"projected_at": "<ts>"`` and run paths in raw output text.

    Only the timestamp value of the documented ``projected_at`` key is
    replaced, so every other byte (spacing, key order, numbers) is kept.
    """

    text = re.sub(
        r'("(?:projected_at|generated_at|created_at|updated_at)"\s*:\s*)"' + _ISO_TS.pattern + '"',
        lambda match: f'{match.group(1)}"<ts>"',
        text,
    )
    return placeholders.apply(text)


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# --------------------------------------------------------------------------- #
# File inventories
# --------------------------------------------------------------------------- #


def inventory(root: Path) -> dict[str, tuple[Any, ...]]:
    """``relative path -> (kind, size, mode, mtime_ns, sha256 | link target)``.

    Regular files and symlinks below ``root`` (symlinks are not followed).
    """

    out: dict[str, tuple[Any, ...]] = {}
    if not root.exists():
        return out
    for path in sorted(root.rglob("*")):
        st = path.lstat()
        rel = path.relative_to(root).as_posix()
        if stat.S_ISLNK(st.st_mode):
            out[rel] = ("link", os.readlink(path))
        elif stat.S_ISREG(st.st_mode):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            out[rel] = ("file", st.st_size, stat.S_IMODE(st.st_mode), st.st_mtime_ns, digest)
        elif stat.S_ISDIR(st.st_mode):
            out[rel] = ("dir", stat.S_IMODE(st.st_mode))
    return out


def inventory_delta(before: Mapping[str, Any], after: Mapping[str, Any]) -> str:
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(key for key in set(before) & set(after) if before[key] != after[key])
    return f"added={added} removed={removed} changed={changed}"


# --------------------------------------------------------------------------- #
# SQLite file helpers (outside view only)
# --------------------------------------------------------------------------- #


def header_versions(path: Path) -> tuple[int, int, int]:
    """``(page_size, write_version, read_version)`` of a SQLite main file."""

    raw = path.read_bytes()[:100]
    if len(raw) < 100 or not raw.startswith(b"SQLite format 3\x00"):
        raise SetupError(f"{path.name} is not a SQLite main file")
    page_size = int.from_bytes(raw[16:18], "big")
    if page_size == 1:
        page_size = 65536
    return page_size, raw[18], raw[19]


def wal_info(raw: bytes) -> dict[str, Any]:
    """Header and frame headers of a SQLite WAL image."""

    if len(raw) < WAL_FILE_HEADER:
        raise SetupError("WAL image shorter than its header")
    page_size = int.from_bytes(raw[8:12], "big")
    frame = WAL_FRAME_HEADER + page_size
    frames: list[int] = []
    offset = WAL_FILE_HEADER
    while offset + frame <= len(raw):
        frames.append(int.from_bytes(raw[offset + 4 : offset + 8], "big"))
        offset += frame
    return {
        "magic": int.from_bytes(raw[0:4], "big"),
        "format": int.from_bytes(raw[4:8], "big"),
        "page_size": page_size,
        "frames": len(frames),
        "commit_frames": sum(1 for size in frames if size != 0),
    }


def count_rows(path: Path, sql: str, *, wal: bytes | None = None, scratch: Path) -> int:
    """Count rows of a *copy* of ``path`` (plus an optional WAL image).

    The copy lives in ``scratch``; the real file is never opened by SQLite.
    """

    scratch.mkdir(parents=True, exist_ok=True)
    copy = scratch / f"probe-{time.monotonic_ns()}.sqlite3"
    copy.write_bytes(path.read_bytes())
    if wal is not None:
        Path(f"{copy}-wal").write_bytes(wal)
    conn = sqlite3.connect(copy)
    try:
        row = conn.execute(sql).fetchone()
    finally:
        conn.close()
    return int(row[0])


# --------------------------------------------------------------------------- #
# Graph health fixture
# --------------------------------------------------------------------------- #


def _memory_plan() -> list[tuple[str, str, str | None, list[str]]]:
    """``(id, title, type, evidence ids)`` of the synthetic graph vault.

    m-000 .. m-019 form a ring with chords and one hub (m-000); m-020 ..
    m-023 are isolated.  Three ``type`` groups plus memories without a type.
    """

    plan: list[tuple[str, str, str | None, list[str]]] = []
    for index in range(MEMORY_COUNT):
        targets: list[int] = []
        if index < 20:
            targets.append((index + 1) % 20)
            if index % 3 == 0:
                targets.append((index + 7) % 20)
            if index % 4 == 1 and index != 1:
                targets.append(0)
        kind = {0: "decision", 1: "finding", 2: None}[index % 3]
        if index >= 20:
            kind = "lesson"
        ids = [f"m-{target:03d}" for target in dict.fromkeys(targets) if target != index]
        plan.append((f"m-{index:03d}", f"zorpq{index:03d}", kind, ids))
    return plan


_GRAPH_TEMPLATE: dict[str, Path] = {}


def graph_template(base: Path) -> Path:
    """Build (once per process) the synthetic vault with the public CLI.

    Every memory is written with ``memfw --now FIXED_NOW --id-seed …`` so the
    vault bytes are the same on every run.  The template is copied per case.
    """

    key = str(base)
    if key in _GRAPH_TEMPLATE and _GRAPH_TEMPLATE[key].is_dir():
        return _GRAPH_TEMPLATE[key]
    for stale in (base / "template-sandbox", base / "template-vault"):
        shutil.rmtree(stale, ignore_errors=True)
    sandbox = Sandbox(base / "template-sandbox").create()
    vault = base / "template-vault"
    require_ok(run_cli(sandbox, ["init", str(vault)]), "memfw init")
    for number, (mid, title, kind, evidence) in enumerate(_memory_plan()):
        args = [
            "--now",
            FIXED_NOW,
            "--id-seed",
            f"sqlitesnap-{number:03d}",
            "add",
            "--root",
            str(vault),
            "--id",
            mid,
            "--title",
            title,
            "--body",
            f"zorpq quilma {number:03d}",
        ]
        if kind is not None:
            args += ["--type", kind]
        for target in evidence:
            args += ["--evidence", f"mem:{target}"]
        require_ok(run_cli(sandbox, args), f"memfw add {mid}")
    _GRAPH_TEMPLATE[key] = vault
    return vault


@dataclass
class GraphFixture:
    sandbox: Sandbox
    vault: Path
    related: Path
    typed: Path
    scratch: Path
    placeholders: Placeholders

    def path_of(self, projection: str) -> Path:
        return self.related if projection == "related" else self.typed

    def projection_dirs(self) -> dict[str, Path]:
        return {"related": self.related.parent, "typed": self.typed.parent}


def build_graph_fixture(workdir: Path, template_base: Path) -> GraphFixture:
    """Fresh copy of the template vault plus freshly built projections."""

    template = graph_template(template_base)
    sandbox = Sandbox(workdir / "sb").create()
    vault = workdir / "vault"
    shutil.copytree(template, vault, symlinks=True)
    related_dir = workdir / "related"
    related_dir.mkdir()
    related = related_dir / "related.sqlite3"
    rebuilt = require_ok(
        run_cli(sandbox, ["graph", "rebuild", "--root", str(vault)]), "memfw graph rebuild"
    )
    typed = Path(parse_json(rebuilt.stdout, "graph rebuild")["path"])
    require_ok(
        run_cli(
            sandbox,
            ["memory-related-build", "--root", str(vault), "--related-db", str(related)],
        ),
        "memfw memory-related-build",
    )
    for path in (typed, related):
        if not path.is_file():
            raise SetupError(f"projection {path.name} was not built")
        page_size, write_version, read_version = header_versions(path)
        if (page_size, write_version, read_version) != (MAIN_PAGE_SIZE, 1, 1):
            raise SetupError(
                f"unexpected projection header {path.name}: page size {page_size}, "
                f"versions {write_version}/{read_version}"
            )
        for suffix in ("-wal", "-shm", "-journal"):
            if Path(f"{path}{suffix}").exists():
                raise SetupError(f"{path.name}{suffix} exists after the build")
    placeholders = Placeholders()
    placeholders.add(workdir, "<WORK>")
    placeholders.add(sandbox.home, "<HOME>")
    scratch = workdir / "scratch"
    scratch.mkdir()
    return GraphFixture(sandbox, vault, related, typed, scratch, placeholders)


#: Per projection: the semantic change a reader must never count, and the
#: count that shows whether that change is visible.
SEMANTIC_CHANGE = {
    "related": (
        "UPDATE related_edges SET dst_source = 'note'",
        "SELECT count(*) FROM related_edges WHERE dst_source = 'note'",
    ),
    "typed": (
        "UPDATE edges SET target_kind = 'note'",
        "SELECT count(*) FROM edges WHERE target_kind = 'note'",
    ),
}

#: A committed change that removes every edge of the projection.
DELETE_ALL = {
    "related": ("DELETE FROM related_edges", "SELECT count(*) FROM related_edges"),
    "typed": ("DELETE FROM edges", "SELECT count(*) FROM edges"),
}

#: A committed change that removes the edges of four memories only.
PARTIAL_DELETE = {
    "related": (
        "DELETE FROM related_edges WHERE src_id IN ('m-000', 'm-001', 'm-002', 'm-003')",
        "SELECT count(*) FROM related_edges",
    ),
    "typed": (
        "DELETE FROM edges WHERE source IN ('m-000', 'm-001', 'm-002', 'm-003')",
        "SELECT count(*) FROM edges",
    ),
}

#: Statements that dirty many pages, so a small page cache must spill.
PAD_STATEMENTS = (
    "CREATE TABLE IF NOT EXISTS zz_sqlitesnap_pad(x BLOB)",
    "INSERT INTO zz_sqlitesnap_pad SELECT zeroblob(1500) FROM "
    "(WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 96) "
    "SELECT n FROM c)",
)


def health(fixture: GraphFixture) -> Command:
    return run_cli(
        fixture.sandbox,
        [
            "graph",
            "health",
            "--json",
            "--root",
            str(fixture.vault),
            "--related-db",
            str(fixture.related),
        ],
    )


@dataclass
class Measured:
    """One case: the byte-comparable golden plus decoded facts for assertions."""

    golden: dict[str, Any]
    facts: dict[str, Any]


def measure_health(fixture: GraphFixture) -> Measured:
    """Run ``graph health --json`` with an inventory of both projection dirs.

    The inventory proves the command created, removed or modified nothing in
    the projection directories (the spec: no new file, mtime unchanged).
    """

    dirs = {**fixture.projection_dirs(), "vault": fixture.vault}
    before = {name: inventory(path) for name, path in dirs.items()}
    command = health(fixture)
    after = {name: inventory(path) for name, path in dirs.items()}
    for name in dirs:
        if after[name] != before[name]:
            raise AssertionError(
                f"graph health changed the {name} projection directory: "
                f"{inventory_delta(before[name], after[name])}"
            )
    payload: Any = None
    try:
        payload = json.loads(command.stdout)
    except ValueError:
        payload = None
    golden = {
        "exit": command.returncode,
        "stdout": normalize_text(command.stdout, fixture.placeholders),
        "stderr": normalize_text(command.stderr, fixture.placeholders),
    }
    facts = {
        "payload": payload,
        "raw_stdout": command.stdout,
        "raw_stderr": command.stderr,
        "secrets": [
            str(fixture.vault),
            str(fixture.related),
            str(fixture.typed),
            str(fixture.sandbox.home),
        ],
    }
    return Measured(golden, facts)


# -- writers ---------------------------------------------------------------- #

_WRITER_SRC = r"""
import json, os, sqlite3, sys, time

db, ready, stop = sys.argv[1:4]
plan = json.loads(sys.argv[4])
conn = sqlite3.connect(db, isolation_level=None, timeout=30)
info = {}
if plan.get("locking_mode"):
    info["locking_mode"] = conn.execute(
        "PRAGMA locking_mode=" + plan["locking_mode"]).fetchone()[0]
info["journal_mode"] = conn.execute("PRAGMA journal_mode=" + plan["journal_mode"]).fetchone()[0]
conn.execute("PRAGMA cache_size=2")
conn.execute("BEGIN IMMEDIATE")
for stmt in plan["statements"]:
    conn.execute(stmt)
if plan.get("commit"):
    conn.execute("COMMIT")
    # Touch the database again so an EXCLUSIVE locking mode really holds
    # its lock after the commit.
    conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
with open(ready, "w") as fh:
    fh.write(json.dumps(info))
while not os.path.exists(stop):
    time.sleep(0.05)
if not plan.get("commit"):
    conn.execute("ROLLBACK")
conn.close()
"""


@dataclass
class Writer:
    process: subprocess.Popen[str]
    stop: Path
    info: dict[str, Any]

    def release(self) -> None:
        try:
            self.stop.write_text("go", encoding="utf-8")
        except OSError:  # pragma: no cover - the stop file is ours
            pass
        try:
            self.process.communicate(timeout=WRITER_STOP_TIMEOUT)
        except subprocess.TimeoutExpired:  # pragma: no cover - a hung writer
            self.process.kill()
            self.process.communicate()


def start_writer(
    fixture: GraphFixture,
    db: Path,
    *,
    journal_mode: str,
    statements: Sequence[str],
    commit: bool,
    locking_mode: str | None = None,
    tag: str,
) -> Writer:
    """A foreign ``sqlite3`` process that holds a write lock on ``db``."""

    ready = fixture.scratch / f"ready-{tag}"
    stop = fixture.scratch / f"stop-{tag}"
    plan = {
        "journal_mode": journal_mode,
        "statements": list(statements),
        "commit": commit,
        "locking_mode": locking_mode,
    }
    process = subprocess.Popen(
        [sys.executable, "-c", _WRITER_SRC, str(db), str(ready), str(stop), json.dumps(plan)],
        env=fixture.sandbox.env(),
        cwd=str(fixture.sandbox.work),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + WRITER_READY_TIMEOUT
    while not ready.exists():
        if process.poll() is not None:
            out, err = process.communicate()
            raise SetupError(f"writer {tag} died: stdout={out!r} stderr={err!r}")
        if time.monotonic() > deadline:
            process.kill()
            process.communicate()
            raise SetupError(f"writer {tag} not ready within {WRITER_READY_TIMEOUT}s")
        time.sleep(0.05)
    info = json.loads(ready.read_text(encoding="utf-8") or "{}")
    return Writer(process, stop, info)


def assert_locked_out(path: Path) -> None:
    """A plain read-only connection is refused while the writer holds its lock."""

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0)
    try:
        try:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except sqlite3.OperationalError as exc:
            if "lock" not in str(exc).lower():
                raise SetupError(f"read-only probe failed without a lock error: {exc}") from exc
            return
    finally:
        conn.close()
    raise SetupError(f"the writer does not hold a lock on {path.name}")


def case_writer(
    workdir: Path,
    template_base: Path,
    *,
    projection: str,
    journal_mode: str,
) -> Measured:
    """An outside writer holds an uncommitted, spilled transaction."""

    fixture = build_graph_fixture(workdir, template_base)
    db = fixture.path_of(projection)
    change, probe = SEMANTIC_CHANGE[projection]
    before_bytes = db.read_bytes()
    if count_rows(db, probe, scratch=fixture.scratch) != 0:
        raise SetupError(f"{projection}: the semantic marker already exists")
    writer = start_writer(
        fixture,
        db,
        journal_mode=journal_mode,
        statements=[change, *PAD_STATEMENTS],
        commit=False,
        tag=f"{projection}-{journal_mode}",
    )
    try:
        reported = str(writer.info.get("journal_mode", "")).lower()
        if reported != journal_mode.lower():
            raise SetupError(f"writer runs in {reported!r}, wanted {journal_mode!r}")
        if db.read_bytes() == before_bytes:
            raise SetupError(f"{projection}: the uncommitted change did not spill")
        # The torn main file alone shows the uncommitted change: a reader that
        # ignored the lock would count it.
        spilled = count_rows(db, probe, scratch=fixture.scratch)
        if spilled == 0:
            raise SetupError(f"{projection}: the spilled pages do not carry the change")
        assert_locked_out(db)
        measured = measure_health(fixture)
    finally:
        writer.release()
    measured.facts["projection"] = projection
    measured.facts["spilled_marker_rows"] = spilled
    return measured


def case_writer_wal_exclusive(workdir: Path, template_base: Path, *, projection: str) -> Measured:
    """WAL + ``locking_mode=EXCLUSIVE`` writer: committed, still holding its lock."""

    fixture = build_graph_fixture(workdir, template_base)
    db = fixture.path_of(projection)
    change, _probe = DELETE_ALL[projection]
    writer = start_writer(
        fixture,
        db,
        journal_mode="WAL",
        locking_mode="EXCLUSIVE",
        statements=[change],
        commit=True,
        tag=f"{projection}-wal-exclusive",
    )
    try:
        if str(writer.info.get("journal_mode", "")).lower() != "wal":
            raise SetupError(f"writer not in WAL mode: {writer.info!r}")
        if str(writer.info.get("locking_mode", "")).lower() != "exclusive":
            raise SetupError(f"writer not in EXCLUSIVE locking mode: {writer.info!r}")
        wal = Path(f"{db}-wal")
        if not wal.exists() or wal_info(wal.read_bytes())["commit_frames"] == 0:
            raise SetupError(f"{projection}: no committed WAL frame while the writer holds")
        assert_locked_out(db)
        measured = measure_health(fixture)
    finally:
        writer.release()
    measured.facts["projection"] = projection
    return measured


# -- WAL projections and stray WALs ---------------------------------------- #


def _wal_image_of(
    db: Path,
    scratch: Path,
    *,
    statements: Sequence[str],
    committed: bool,
    page_size: int | None = None,
    vacuum_in_wal: bool = False,
) -> tuple[bytes, bytes]:
    """``(main bytes, WAL bytes)`` of a donor copy of ``db`` after a change.

    The donor is switched to WAL with automatic checkpoints off, so the main
    image is the state *before* the change and the WAL holds the change
    (committed or, for ``committed=False``, spilled but uncommitted frames).
    """

    scratch.mkdir(parents=True, exist_ok=True)
    donor = scratch / f"donor-{time.monotonic_ns()}.sqlite3"
    donor.write_bytes(db.read_bytes())
    conn = sqlite3.connect(donor, isolation_level=None)
    try:
        if page_size is not None:
            conn.execute(f"PRAGMA page_size={page_size}")
            conn.execute("VACUUM")
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if mode != "wal":
            raise SetupError(f"donor not in WAL mode: {mode!r}")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        if vacuum_in_wal:
            conn.execute("VACUUM")
        if committed:
            conn.execute("BEGIN IMMEDIATE")
            for statement in statements:
                conn.execute(statement)
            conn.execute("COMMIT")
        else:
            conn.execute("PRAGMA cache_size=2")
            conn.execute("BEGIN IMMEDIATE")
            for statement in statements:
                conn.execute(statement)
        main_bytes = donor.read_bytes()
        wal_bytes = Path(f"{donor}-wal").read_bytes()
        if not committed:
            conn.execute("ROLLBACK")
    finally:
        conn.close()
    return main_bytes, wal_bytes


def make_projection_wal(fixture: GraphFixture, projection: str) -> dict[str, Any]:
    """Switch a projection to WAL; leave a committed change only in its ``-wal``."""

    db = fixture.path_of(projection)
    change, probe = PARTIAL_DELETE[projection]
    rows_before = count_rows(db, probe, scratch=fixture.scratch)
    main_bytes, wal_bytes = _wal_image_of(db, fixture.scratch, statements=[change], committed=True)
    mode = stat.S_IMODE(db.stat().st_mode)
    db.write_bytes(main_bytes)
    os.chmod(db, mode)
    wal = Path(f"{db}-wal")
    wal.write_bytes(wal_bytes)
    os.chmod(wal, mode)
    page_size, write_version, read_version = header_versions(db)
    info = wal_info(wal_bytes)
    if (write_version, read_version) != (2, 2):
        raise SetupError(f"{projection}: main header is not WAL after the switch")
    if info["commit_frames"] == 0 or info["page_size"] != page_size:
        raise SetupError(f"{projection}: unexpected WAL image {info!r}")
    rows_main_only = count_rows(db, probe, scratch=fixture.scratch / "main-only")
    rows_with_wal = count_rows(db, probe, wal=wal_bytes, scratch=fixture.scratch / "with-wal")
    if not (rows_main_only == rows_before and 0 < rows_with_wal < rows_before):
        raise SetupError(
            f"{projection}: the committed change must live only in the WAL "
            f"(before={rows_before}, main={rows_main_only}, with WAL={rows_with_wal})"
        )
    return {"rows_before": rows_before, "rows_with_wal": rows_with_wal}


def case_normal(workdir: Path, template_base: Path, *, wal: bool) -> Measured:
    """Both projections DELETE-mode and complete, or both WAL with committed frames."""

    fixture = build_graph_fixture(workdir, template_base)
    applied: dict[str, Any] = {}
    if wal:
        for projection in ("related", "typed"):
            applied[projection] = make_projection_wal(fixture, projection)
    measured = measure_health(fixture)
    measured.facts["wal"] = applied
    return measured


#: Stray-WAL variants of the card: (same page size?, committed frames?, empty main?).
STRAY_VARIANTS: dict[str, tuple[bool, bool, bool]] = {
    "a_same_page_committed": (True, True, False),
    "b_same_page_uncommitted": (True, False, False),
    "c_other_page_committed": (False, True, False),
    "d_other_page_uncommitted": (False, False, False),
    "e_empty_main_committed": (True, True, True),
}


def case_stray_wal(
    workdir: Path, template_base: Path, *, projection: str, variant: str
) -> Measured:
    """A ``-wal`` next to a rollback-journal main file (``01 01`` header)."""

    same_page, committed, empty_main = STRAY_VARIANTS[variant]
    fixture = build_graph_fixture(workdir, template_base)
    db = fixture.path_of(projection)
    change, probe = DELETE_ALL[projection]
    if empty_main:
        # The whole database lives in committed WAL frames (VACUUM in WAL mode).
        _main, wal_bytes = _wal_image_of(
            db, fixture.scratch, statements=[], committed=True, vacuum_in_wal=True
        )
    elif committed:
        _main, wal_bytes = _wal_image_of(
            db,
            fixture.scratch,
            statements=[change],
            committed=True,
            page_size=None if same_page else OTHER_PAGE_SIZE,
        )
    else:
        _main, wal_bytes = _wal_image_of(
            db,
            fixture.scratch,
            statements=[change, *PAD_STATEMENTS],
            committed=False,
            page_size=None if same_page else OTHER_PAGE_SIZE,
        )
    info = wal_info(wal_bytes)
    page_size, write_version, read_version = header_versions(db)
    if (write_version, read_version) != (1, 1):
        raise SetupError(f"{projection}: main header must announce the rollback journal")
    if info["magic"] not in WAL_MAGICS or info["format"] != WAL_FORMAT:
        raise SetupError(f"{projection}: not a SQLite WAL image: {info!r}")
    expected_page = page_size if same_page else OTHER_PAGE_SIZE
    if info["page_size"] != expected_page or info["frames"] == 0:
        raise SetupError(f"{projection}: unexpected WAL page size / frames {info!r}")
    if committed and info["commit_frames"] == 0:
        raise SetupError(f"{projection}: the stray WAL must carry a commit frame {info!r}")
    if not committed and info["commit_frames"] != 0:
        raise SetupError(f"{projection}: the stray WAL must carry no commit frame {info!r}")
    if empty_main:
        db.write_bytes(b"")
    wal = Path(f"{db}-wal")
    wal.write_bytes(wal_bytes)
    os.chmod(wal, stat.S_IMODE(db.stat().st_mode))
    measured = measure_health(fixture)
    measured.facts.update({"projection": projection, "variant": variant, "wal": info})
    return measured


# -- symlinks and damaged files --------------------------------------------- #

BAD_FILE_VARIANTS = ("main_symlink", "wal_symlink", "bad_magic", "mode_0644")


def case_bad_file(workdir: Path, template_base: Path, *, projection: str, variant: str) -> Measured:
    """Symlinked main file / ``-wal``, damaged magic, or a 0644 main file."""

    fixture = build_graph_fixture(workdir, template_base)
    db = fixture.path_of(projection)
    elsewhere = workdir / "elsewhere"
    elsewhere.mkdir()
    if variant == "main_symlink":
        target = elsewhere / "real.sqlite3"
        shutil.copy2(db, target)
        db.unlink()
        db.symlink_to(target)
    elif variant == "wal_symlink":
        make_projection_wal(fixture, projection)
        wal = Path(f"{db}-wal")
        target = elsewhere / "real.sqlite3-wal"
        shutil.copy2(wal, target)
        wal.unlink()
        wal.symlink_to(target)
    elif variant == "bad_magic":
        raw = bytearray(db.read_bytes())
        raw[0:16] = b"XQLite format 3\x00"
        mode = stat.S_IMODE(db.stat().st_mode)
        db.write_bytes(bytes(raw))
        os.chmod(db, mode)
    elif variant == "mode_0644":
        os.chmod(db, 0o644)
    else:  # pragma: no cover - programming error in the suite
        raise AssertionError(variant)
    measured = measure_health(fixture)
    measured.facts.update({"projection": projection, "variant": variant})
    return measured


# --------------------------------------------------------------------------- #
# Working-graph fixture
# --------------------------------------------------------------------------- #


def _write_yaml_config(vault: Path) -> None:
    """Enable the working graph, the L3 context extension and conversation share.

    ``vault.yaml`` is YAML; the keys are appended as a block so the file
    ``memfw init`` wrote is kept byte for byte above them.
    """

    path = vault / "vault.yaml"
    text = path.read_text(encoding="utf-8")
    if re.search(r"^(runtime|conversation_share):", text, flags=re.MULTILINE):
        raise SetupError("vault.yaml already has runtime/conversation_share keys")
    text = text.rstrip("\n") + (
        "\nruntime:\n  working:\n    enabled: true\n  context:\n    extended: true\n"
        "conversation_share:\n  enabled: true\n"
    )
    path.write_text(text, encoding="utf-8")


def _write_conversation_store(home: Path) -> Path:
    """The documented ``conversation_turns`` store with a synthetic session."""

    store = home / ".local" / "share" / "memfw" / "conversations.sqlite"
    store.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    rows = [
        (0, "user", "plan the synthetic zorpq demo", "2026-01-05T10:00:00Z"),
        (1, "assistant", "we chose the quilma path", "2026-01-05T10:01:00Z"),
    ]
    conn = sqlite3.connect(store)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS conversation_turns (
                agent TEXT NOT NULL, session_id TEXT NOT NULL, offset INTEGER NOT NULL,
                turn INTEGER NOT NULL, role TEXT NOT NULL, ts TEXT NOT NULL,
                text TEXT NOT NULL, tool_calls TEXT NOT NULL, cwd TEXT NOT NULL,
                project TEXT NOT NULL, model TEXT NOT NULL, origin TEXT NOT NULL,
                withheld INTEGER NOT NULL, parser_version TEXT NOT NULL,
                locator TEXT NOT NULL, digest TEXT NOT NULL,
                PRIMARY KEY (agent, session_id, offset));
            """
        )
        conn.executemany(
            "INSERT OR REPLACE INTO conversation_turns VALUES "
            "(?, ?, ?, ?, ?, ?, ?, '[]', '/work/synthetic', 'synthetic', "
            "'synthetic-model', 'interactive', 0, '1', ?, ?)",
            [
                (
                    APP,
                    CONVERSATION_ID,
                    offset,
                    offset,
                    role,
                    ts,
                    text,
                    f"{APP}/{CONVERSATION_ID}",
                    f"d{offset}",
                )
                for offset, role, text, ts in rows
            ],
        )
        conn.commit()
    finally:
        conn.close()
    os.chmod(store, 0o600)
    return store


#: The two synthetic nodes of session ``s-1``.
SEED_OPS = [
    {"op": "add", "id": "g1", "type": "goal", "text": "合成目标甲 zorpq"},
    {"op": "add", "id": "f1", "type": "finding", "text": "合成发现乙 quilma", "parents": ["g1"]},
]

#: The read-only calls of the WG scenarios, in a fixed order.
WG_CALLS: list[tuple[str, str, dict[str, Any]]] = [
    ("working_read", "working_read", {"session_ref": SESSION_REF}),
    (
        "memory_context_working",
        "memory_context",
        {"v": 2, "slots": ["working"], "session_ref": SESSION_REF},
    ),
    (
        "conversations_handoff",
        "conversations_handoff",
        {"session_id": CONVERSATION_ID, "app": APP, "session_ref": SESSION_REF},
    ),
]


@dataclass
class WorkingFixture:
    sandbox: Sandbox
    vault: Path
    store: Path
    placeholders: Placeholders

    @property
    def working_dir(self) -> Path:
        return self.sandbox.data_root / "working"


def build_working_fixture(workdir: Path) -> WorkingFixture:
    """A vault with the working graph on and session ``s-1`` holding two nodes."""

    sandbox = Sandbox(workdir / "sb").create()
    vault = workdir / "vault"
    require_ok(run_cli(sandbox, ["init", str(vault)]), "memfw init")
    _write_yaml_config(vault)
    _write_conversation_store(sandbox.home)
    run = mcp_run(
        sandbox,
        vault,
        [("working_update", {"session_ref": SESSION_REF, "ops": SEED_OPS})],
    )
    is_error, text = tool_text(run.response(0))
    if is_error:
        raise SetupError(f"working_update failed: {text}")
    results = parse_json(text, "working_update").get("results") or []
    if len(results) != len(SEED_OPS) or not all(item.get("ok") for item in results):
        raise SetupError(f"working_update did not apply both ops: {text}")
    directory = sandbox.data_root / "working"
    stores = sorted(path for path in directory.iterdir() if path.name.endswith(".sqlite3"))
    if len(stores) != 1 or not re.fullmatch(r"[0-9a-f]{24}\.sqlite3", stores[0].name):
        raise SetupError(f"expected one working store, got {[p.name for p in stores]}")
    placeholders = Placeholders()
    placeholders.add(workdir, "<WORK>")
    placeholders.add(sandbox.home, "<HOME>")
    return WorkingFixture(sandbox, vault, stores[0], placeholders)


def convert_store_to_wal(fixture: WorkingFixture, *, keep_sidecars: bool) -> None:
    """Switch the store to WAL with an outside ``sqlite3`` and checkpoint it.

    ``keep_sidecars=True`` copies ``-wal`` / ``-shm`` while the outside
    connection is still open and puts them back after it closed, so the store
    is left in WAL mode *with* its two side files.
    """

    store = fixture.store
    mode = stat.S_IMODE(store.stat().st_mode)
    conn = sqlite3.connect(store)
    saved: dict[str, bytes] = {}
    try:
        got = conn.execute("PRAGMA journal_mode=WAL").fetchone()
        if got is None or str(got[0]).lower() != "wal":
            raise SetupError(f"store did not switch to WAL: {got!r}")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if keep_sidecars:
            for suffix in ("-wal", "-shm"):
                side = Path(f"{store}{suffix}")
                if not side.exists():
                    raise SetupError(f"{suffix} missing while the outside connection is open")
                saved[suffix] = side.read_bytes()
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        side = Path(f"{store}{suffix}")
        if keep_sidecars:
            side.write_bytes(saved[suffix])
            os.chmod(side, mode)
        elif side.exists():
            side.unlink()
    os.chmod(store, mode)
    _page, write_version, read_version = header_versions(store)
    if (write_version, read_version) != (2, 2):
        raise SetupError("store header is not WAL after the switch")
    present = {suffix: Path(f"{store}{suffix}").exists() for suffix in ("-wal", "-shm")}
    if keep_sidecars and not all(present.values()):
        raise SetupError(f"side files missing: {present}")
    if not keep_sidecars and any(present.values()):
        raise SetupError(f"side files left behind: {present}")


def measure_working(fixture: WorkingFixture) -> Measured:
    """The three MCP reads plus ``memfw working read``, with file inventories."""

    working_before = inventory(fixture.working_dir)
    data_before = inventory(fixture.sandbox.data_root)
    vault_before = inventory(fixture.vault)
    run = mcp_run(fixture.sandbox, fixture.vault, [(name, args) for _key, name, args in WG_CALLS])
    cli = run_cli(
        fixture.sandbox,
        [
            "working",
            "read",
            "--root",
            str(fixture.vault),
            "--session-ref",
            SESSION_REF,
            "--as-app",
            APP,
        ],
    )
    working_after = inventory(fixture.working_dir)
    data_after = inventory(fixture.sandbox.data_root)
    vault_after = inventory(fixture.vault)
    for label, before, after in (
        ("working/", working_before, working_after),
        ("the data root", data_before, data_after),
        ("the vault", vault_before, vault_after),
    ):
        if after != before:
            raise AssertionError(
                f"a read-only working-graph entry changed {label}: {inventory_delta(before, after)}"
            )
    golden: dict[str, Any] = {}
    facts: dict[str, Any] = {"texts": {}, "errors": {}, "payloads": {}}
    for index, (key, _name, _args) in enumerate(WG_CALLS):
        is_error, text = tool_text(run.response(index))
        facts["texts"][key] = text
        facts["errors"][key] = is_error
        try:
            payload: Any = json.loads(text)
        except ValueError:
            payload = None
        facts["payloads"][key] = payload
        if payload is not None:
            body = canonical(normalize_value(payload))
        else:
            body = normalize_text(text, fixture.placeholders)
        golden[key] = {
            "is_error": is_error,
            "body": fixture.placeholders.apply(body),
        }
    golden["cli_working_read"] = {
        "exit": cli.returncode,
        "stdout": normalize_text(cli.stdout, fixture.placeholders),
        "stderr": normalize_text(cli.stderr, fixture.placeholders),
    }
    facts["cli"] = cli
    facts["secrets"] = [str(fixture.store), str(fixture.sandbox.home), str(fixture.vault)]
    facts["working_files"] = sorted(working_after)
    return Measured(golden, facts)


def case_working_wal(workdir: Path, *, keep_sidecars: bool) -> Measured:
    fixture = build_working_fixture(workdir)
    convert_store_to_wal(fixture, keep_sidecars=keep_sidecars)
    return measure_working(fixture)


def case_working_0400(workdir: Path) -> Measured:
    fixture = build_working_fixture(workdir)
    convert_store_to_wal(fixture, keep_sidecars=False)
    os.chmod(fixture.store, 0o400)
    try:
        return measure_working(fixture)
    finally:
        os.chmod(fixture.store, 0o600)


def case_working_untrusted(workdir: Path, *, variant: str) -> Measured:
    """The store, after the WAL switch, is a symlink or a foreign SQLite file."""

    fixture = build_working_fixture(workdir)
    convert_store_to_wal(fixture, keep_sidecars=False)
    store = fixture.store
    elsewhere = workdir / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    if variant == "symlink":
        target = elsewhere / "moved.sqlite3"
        shutil.copy2(store, target)
        store.unlink()
        store.symlink_to(target)
    elif variant == "foreign":
        foreign = elsewhere / "foreign.sqlite3"
        conn = sqlite3.connect(foreign)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE zz_foreign(k TEXT PRIMARY KEY, v TEXT)")
            conn.execute("INSERT INTO zz_foreign VALUES ('zorpq', 'quilma')")
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        for suffix in ("-wal", "-shm"):
            Path(f"{foreign}{suffix}").unlink(missing_ok=True)
        os.chmod(foreign, 0o600)
        store.unlink()
        shutil.copyfile(foreign, store)
        os.chmod(store, 0o600)
        _page, write_version, read_version = header_versions(store)
        if (write_version, read_version) != (2, 2):
            raise SetupError("foreign store must be a WAL-mode SQLite file")
    else:  # pragma: no cover - programming error in the suite
        raise AssertionError(variant)
    measured = measure_working(fixture)
    measured.facts["variant"] = variant
    return measured


# --------------------------------------------------------------------------- #
# The case registry (recorder and tests share it)
# --------------------------------------------------------------------------- #

WRITER_MODES = ("MEMORY", "OFF", "DELETE", "TRUNCATE", "PERSIST")
PROJECTIONS = ("related", "typed")


def graph_case_ids() -> list[str]:
    ids = ["graph/normal/delete", "graph/normal/wal"]
    for projection in PROJECTIONS:
        for mode in WRITER_MODES:
            ids.append(f"graph/writer/{projection}/{mode.lower()}")
        ids.append(f"graph/writer/{projection}/wal_exclusive")
    for projection in PROJECTIONS:
        for variant in STRAY_VARIANTS:
            ids.append(f"graph/stray_wal/{projection}/{variant}")
    for projection in PROJECTIONS:
        for variant in BAD_FILE_VARIANTS:
            ids.append(f"graph/bad_file/{projection}/{variant}")
    return ids


WORKING_CASE_IDS = [
    "working/wal/no_sidecars",
    "working/wal/with_sidecars",
    "working/mode_0400",
    "working/untrusted/symlink",
    "working/untrusted/foreign",
]


def run_case(case_id: str, workdir: Path, template_base: Path) -> Measured:
    """Build the fixture of ``case_id`` under ``workdir`` and measure it."""

    parts = case_id.split("/")
    workdir.mkdir(parents=True, exist_ok=True)
    if parts[0] == "graph":
        if parts[1] == "normal":
            return case_normal(workdir, template_base, wal=parts[2] == "wal")
        if parts[1] == "writer":
            if parts[3] == "wal_exclusive":
                return case_writer_wal_exclusive(workdir, template_base, projection=parts[2])
            return case_writer(
                workdir, template_base, projection=parts[2], journal_mode=parts[3].upper()
            )
        if parts[1] == "stray_wal":
            return case_stray_wal(workdir, template_base, projection=parts[2], variant=parts[3])
        if parts[1] == "bad_file":
            return case_bad_file(workdir, template_base, projection=parts[2], variant=parts[3])
    if parts[0] == "working":
        if parts[1] == "wal":
            return case_working_wal(workdir, keep_sidecars=parts[2] == "with_sidecars")
        if parts[1] == "mode_0400":
            return case_working_0400(workdir)
        if parts[1] == "untrusted":
            return case_working_untrusted(workdir, variant=parts[2])
    raise AssertionError(f"unknown case {case_id!r}")


def all_case_ids() -> list[str]:
    return graph_case_ids() + WORKING_CASE_IDS


# --------------------------------------------------------------------------- #
# Golden helpers
# --------------------------------------------------------------------------- #


def interpreter_tag() -> str:
    return f"py{sys.version_info.major}.{sys.version_info.minor}"


#: Substrings a recorded golden must never contain (README: 不稳定字段).
def golden_leaks(text: str, extra: Iterable[str] = ()) -> list[str]:
    problems: list[str] = []
    if _ISO_TS.search(text.replace("2026-01-05T10:00:00Z", "").replace("2026-01-05T10:01:00Z", "")):
        problems.append("unmasked ISO timestamp")
    for marker in ("/Users/", "/home/", "/tmp/", "/private/", "/var/folders/"):
        if marker in text:
            problems.append(f"absolute path marker {marker!r}")
    for needle in extra:
        if needle and needle in text:
            problems.append(f"host-specific string {needle!r}")
    return problems


def diff_lines(expected: str, actual: str) -> str:
    """A short unified diff of two texts (for assertion messages)."""

    import difflib

    exp = expected.replace(",", ",\n").splitlines()
    act = actual.replace(",", ",\n").splitlines()
    lines = list(difflib.unified_diff(exp, act, "golden(v0.8.2)", "measured", lineterm="", n=2))
    return "\n".join(lines[:120])
