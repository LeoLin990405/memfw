"""Shared black-box helpers for the ``privacy_lineage`` acceptance suite.

Rules this module obeys (task card rev48 / CONVENTIONS 2a):

* Nothing under ``src/`` or ``packages/`` is imported or read.  Only the public
  CLI (``memfw``), the public stdio MCP server (``memfw-mcp``, native and
  ``--fleet-compat``) and files the vault itself writes are touched.
* Every process runs with an isolated ``HOME`` / ``XDG_*`` so no real
  ``~/.local/share/memfw`` is read or written, and proxy variables are dropped
  so nothing can leave the machine.
* All data is synthetic.

The suite is copied into a throwaway worktree by ``tests/acceptance/run_at_ref.sh``
(``cp <suite>/*.py``), so every helper has to live in a ``.py`` file here.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Every strict xfail reason in this suite starts with this prefix (task T1).
#: r6 T6 (2026-12-07): the 新行为 nodes that XPASSed(strict) on the development
#: tip cd1839e2 lost their marks (已交付，去标).  The prefix stays for the
#: residual-defect nodes found in r6 T6 (C2/C3/I3 residues) and for any later one.
#: r8 T (2026-12-15): the last such node (N-r7-1) lost its mark; the suite carries
#: no privacy-lineage xfail, and pl_delivery_gate.py still fails if one comes back.
XFAIL_REASON_PREFIX = "privacy-lineage:"

#: Remote clearance as the specs define it: ``public,shared``.
REMOTE_CLEARANCE = "public,shared"

#: Sentinel for "this frontmatter key is not written at all".
ABSENT = object()

#: CONVENTIONS 6.1 plus the 2026-12-05 review rulings: the shapes every
#: privacy / identity field must be tested with -- "键不存在 / null / 空串 /
#: 纯空白 / 非字符串（数字、列表、布尔、映射）".  The non-string form is spelled
#: out as four concrete values (ruling glm-18).
FIELD_SHAPES: dict[str, object] = {
    "absent": ABSENT,
    "null": None,
    "empty": "",
    "blank": "   ",
    "number": 7,
    "list": ["public"],
    "bool": True,
    "mapping": {"level": "public"},
}

#: "键不存在或 YAML null": these two take the vault's ``legacy_privacy_default``.
ABSENT_SHAPES: tuple[str, ...] = ("absent", "null")

#: "畸形值": fixed ``local-private`` whatever the vault default is.
MALFORMED_SHAPES: tuple[str, ...] = ("empty", "blank", "number", "list", "bool", "mapping")

#: Local full-visibility clearance ("本地全可见 clearance").
LOCAL_CLEARANCE = "local-private,shared,public"

#: The seven counters ``memfw privacy audit --json`` must print (spec shape).
AUDIT_ENTRY_KEYS: tuple[str, ...] = (
    "cli_search",
    "cli_recall",
    "mcp_memory_search",
    "mcp_memory_search_two_stage",
    "fleet_memory_search",
    "fleet_memory_explore",
    "fleet_recall",
)

_ENV_BIN = os.environ.get("MEMFW_BIN")
BIN = Path(_ENV_BIN) if _ENV_BIN else Path(sys.executable).with_name("memfw")
MCP_BIN = Path(os.environ.get("MEMFW_MCP_BIN", str(BIN.parent / "memfw-mcp")))

#: Environment variables that must never leak into a probe: proxies (no egress)
#: and every memfw knob that could change clearance / tenant / catalog routing.
_SCRUBBED = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "MEMFW_ROOT",
    "MEMFW_APP",
    "MEMFW_TENANT",
    "MEMFW_BIN",
    "MEMFW_MCP_BIN",
    "MEMFW_CLEARANCE",
    "MEMFW_MCP_CLEARANCE",
    "MEMFW_NOTES_CLEARANCE",
    "MEMFW_READONLY_CLEARANCE",
    "MEMFW_ALLOWED_SOURCES",
    "MEMFW_CATALOG_DB",
    "MEMFW_CATALOG_ADMIT_QMD",
    "MEMFW_SUITE_TARGET",
)

#: Variables that change how typer/rich render (help panels, error panels,
#: tracebacks), dropped from every child environment before ``extra`` is applied,
#: so the CLI renders as when the goldens were recorded: plain text, because its
#: stdout/stderr are pipes, not a terminal.  The list is what the installed
#: renderers read: typer 0.27.3 and 0.29.3 (``rich_utils.py``: ``GITHUB_ACTIONS``
#: / ``FORCE_COLOR`` / ``PY_COLORS`` force terminal output, i.e. ANSI styles,
#: ``_TYPER_FORCE_DISABLE_TERMINAL`` turns that off and ``TERMINAL_WIDTH`` beats
#: ``COLUMNS``; ``core.py``: ``TYPER_USE_RICH``; ``main.py``:
#: ``TYPER_STANDARD_TRACEBACK`` / ``_TYPER_STANDARD_TRACEBACK``) and rich 15.0.0
#: (``console.py``: ``FORCE_COLOR``, ``NO_COLOR``, ``TTY_COMPATIBLE``,
#: ``TTY_INTERACTIVE``, ``TERM``, ``COLORTERM``, ``COLUMNS``, ``LINES``,
#: ``JUPYTER_COLUMNS``, ``JUPYTER_LINES``).  ``CLICOLOR`` / ``CLICOLOR_FORCE`` are
#: read by neither and dropped anyway.  GitHub Actions exports
#: ``GITHUB_ACTIONS=true``: before it was dropped, ``candidate-apply --help`` came
#: out styled on CI and the ``--override-tombstone`` check missed the option.  A
#: caller that needs one of them (``collect_help`` pins ``COLUMNS``/``TERM``)
#: passes it in ``extra``.
RENDERING_VARS = (
    "GITHUB_ACTIONS",
    "FORCE_COLOR",
    "PY_COLORS",
    "_TYPER_FORCE_DISABLE_TERMINAL",
    "TERMINAL_WIDTH",
    "TYPER_USE_RICH",
    "TYPER_STANDARD_TRACEBACK",
    "_TYPER_STANDARD_TRACEBACK",
    "CLICOLOR",
    "CLICOLOR_FORCE",
    "TTY_COMPATIBLE",
    "TTY_INTERACTIVE",
    "NO_COLOR",
    "TERM",
    "COLORTERM",
    "COLUMNS",
    "LINES",
    "JUPYTER_COLUMNS",
    "JUPYTER_LINES",
)

#: ANSI escape sequences (CSI such as colours, and OSC such as hyperlinks).
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")


def strip_ansi(text: str) -> str:
    """``text`` without ANSI escape sequences, for substring checks only.

    Golden comparisons use the captured text as is; a substring check on
    rendered text (help, stderr) runs on the stripped text, because a style code
    inside a word would otherwise hide the word from the check.
    """
    return _ANSI.sub("", text)


#: One isolated HOME for the whole pytest session.  Created at import time so a
#: test that forgets to pass ``home=`` still cannot touch the real per-user
#: directories (rev45 lesson: an unisolated probe wrote into ~/.local/share/memfw).
HOME = Path(tempfile.mkdtemp(prefix="pl-home-"))
atexit.register(shutil.rmtree, HOME, ignore_errors=True)


def base_env(
    extra: Mapping[str, object] | None = None,
    drop: Iterable[str] = (),
) -> dict[str, str]:
    """A scrubbed environment with an isolated HOME and no proxy variables.

    Every RENDERING_VARS variable is dropped before ``extra`` is applied.
    ``drop`` removes inherited variables *after* ``extra`` was applied.  It
    exists for the rare command whose output must not depend on a
    terminal-shaping variable the caller happens to export: an inherited
    ``FORCE_COLOR`` makes rich believe it writes to a terminal, which changes
    the width of a ``--help`` panel and therefore its words.
    """
    env = os.environ.copy()
    for key in (*_SCRUBBED, *RENDERING_VARS):
        env.pop(key, None)
    env["HOME"] = str(HOME)
    env["XDG_DATA_HOME"] = str(HOME / ".local" / "share")
    env["XDG_CONFIG_HOME"] = str(HOME / ".config")
    env["XDG_CACHE_HOME"] = str(HOME / ".cache")
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    for key in drop:
        env.pop(str(key), None)
    return env


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def run_cli(
    *args: object,
    env: Mapping[str, object] | None = None,
    stdin: str | None = None,
    timeout: float = 300.0,
    drop: Iterable[str] = (),
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the public ``memfw`` CLI; never raises on a non-zero exit code.

    ``cwd`` defaults to the isolated HOME.  r8 T (2026-12-15): a command whose
    documented default is ``--root .`` (``memfw memory-related``) is run with
    ``cwd=<vault>`` instead of passing ``--root``.
    """
    return subprocess.run(
        [str(BIN), *(str(a) for a in args)],
        input=stdin,
        text=True,
        capture_output=True,
        env=base_env(env, drop=drop),
        cwd=str(cwd if cwd is not None else HOME),
        timeout=timeout,
    )


def cli_ok(*args: object, **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """``run_cli`` plus an assertion that the command succeeded."""
    proc = run_cli(*args, **kwargs)
    if proc.returncode != 0:
        raise AssertionError(
            "memfw " + " ".join(str(a) for a in args) + f" exited {proc.returncode}\n"
            f"stdout:\n{proc.stdout[-3000:]}\nstderr:\n{proc.stderr[-3000:]}"
        )
    return proc


def cli_json(proc: subprocess.CompletedProcess[str]) -> Any:
    """Parse the JSON a read command prints (whole stdout, else first JSON line)."""
    text = proc.stdout.strip()
    if not text:
        raise AssertionError(
            f"no stdout to parse (rc={proc.returncode}); stderr:\n{proc.stderr[-2000:]}"
        )
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("{") or line.startswith("["):
                return json.loads(line)
        raise AssertionError(
            f"no JSON in stdout:\n{proc.stdout[-3000:]}\nstderr:\n{proc.stderr[-2000:]}"
        ) from exc


def result_ids(payload: Any) -> list[str]:
    """Ids of a ``memfw search`` / ``memfw recall`` / MCP ``memory_search`` payload."""
    rows = payload.get("results", []) if isinstance(payload, dict) else payload
    return [row["id"] for row in rows if isinstance(row, dict) and "id" in row]


def collect_ids(payload: Any) -> list[str]:
    """Every id a read entry can expose, across the payload shapes in use.

    Covers ``results`` (CLI / MCP ``memory_search`` / Fleet ``recall``),
    ``search.results`` (Fleet ``memory_explore``) and ``items[*].result.id`` /
    ``items[*].id`` (the explore item wrapper).  Order is preserved and
    duplicates are kept, so a caller can see that an id was echoed twice.
    """
    found: list[str] = []

    def add(row: Any) -> None:
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            found.append(row["id"])

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key in ("results", "items"):
                value = node.get(key)
                if isinstance(value, list):
                    for row in value:
                        if isinstance(row, dict) and isinstance(row.get("result"), dict):
                            add(row["result"])
                        else:
                            add(row)
            inner = node.get("search")
            if isinstance(inner, dict):
                walk(inner)

    walk(payload)
    if not found and isinstance(payload, list):
        for row in payload:
            add(row)
    return found


def unlink_memory(vault: Path, mid: str) -> Path:
    """Delete only ``memories/<mid>.md``; the derived index is left untouched.

    This is the "file vanished after indexing" precondition of the privacy
    spec: no reindex, no event, no tombstone.
    """
    path = Path(vault) / "memories" / f"{mid}.md"
    if not path.exists():
        raise AssertionError(f"{path} does not exist, cannot make it vanish")
    path.unlink()
    return path


# ---------------------------------------------------------------------------
# Vault fixtures
# ---------------------------------------------------------------------------


def init_vault(path: Path) -> Path:
    """``memfw init`` a throwaway vault and return its root."""
    path = Path(path)
    cli_ok("init", path)
    return path


def frontmatter(
    mid: str,
    *,
    privacy: object = ABSENT,
    tags: Sequence[str] = (),
    extra: Mapping[str, object] | None = None,
    title: str | None = None,
) -> str:
    """Frontmatter for one synthetic memory.

    The field set is the one the repository's own probe suite writes; a memory
    that omits any of these is silently treated as zero documents (rev39).
    ``privacy=ABSENT`` writes no ``privacy`` key at all -- that is the shape
    the specs call "键不存在".
    """
    doc: dict[str, object] = {
        "id": mid,
        "title": title if title is not None else mid,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "layer": "current",
        "tier": "hot",
        "source": "manual",
        "provenance": "human-authored",
        "anchor": None,
        "tags": [f"fleet_path:memories/{mid}.md", *tags],
        "version": 1,
        "summary": "",
        "is_stub": False,
        "archive_ref": None,
        "archived_hash": None,
        "strength": 0.5,
        "reference_count": 0,
        "last_access_interval_days": None,
        "manually_marked": False,
        "group_key": None,
        "recorded_at": "2026-01-01T00:00:00Z",
    }
    if privacy is not ABSENT:
        doc["privacy"] = privacy
    if extra:
        doc.update(extra)
    return "---\n" + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True) + "---\n\n"


def write_memory(
    vault: Path,
    mid: str,
    body: str,
    *,
    privacy: object = ABSENT,
    tags: Sequence[str] = (),
    extra: Mapping[str, object] | None = None,
    title: str | None = None,
) -> Path:
    """Write ``memories/<mid>.md`` with a full frontmatter block."""
    memories = Path(vault) / "memories"
    memories.mkdir(parents=True, exist_ok=True)
    path = memories / f"{mid}.md"
    path.write_text(
        frontmatter(mid, privacy=privacy, tags=tags, extra=extra, title=title) + body,
        encoding="utf-8",
    )
    return path


def rebuild_index(vault: Path) -> subprocess.CompletedProcess[str]:
    """Rebuild the disposable FTS index (public artefact every read path uses)."""
    return cli_ok("index", "rebuild", "-r", vault)


def parse_frontmatter(path: Path) -> dict[str, Any]:
    """Read the YAML frontmatter of a Markdown file the vault wrote."""
    text = Path(path).read_text(encoding="utf-8")
    if not text.startswith("---"):
        raise AssertionError(f"{path} has no frontmatter block")
    _, _, rest = text.partition("---\n")
    block, _, _ = rest.partition("\n---")
    data = yaml.safe_load(block)
    if not isinstance(data, dict):
        raise AssertionError(f"{path} frontmatter is not a mapping: {data!r}")
    return data


def candidate_files(vault: Path) -> list[Path]:
    """Every staged candidate file under ``_candidates`` (sorted)."""
    root = Path(vault) / "_candidates"
    if not root.exists():
        return []
    return sorted(p for p in root.rglob("*") if p.is_file())


def vault_snapshot(vault: Path) -> dict[str, bytes]:
    """Relative path -> bytes for every file in the vault (byte comparisons)."""
    root = Path(vault)
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_events(vault: Path) -> list[dict[str, Any]]:
    """Parsed ``events.jsonl`` records of a vault (empty list when absent)."""
    path = Path(vault) / "events.jsonl"
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def event_texts(vault: Path) -> str:
    """The raw event log text, for "this string must not appear anywhere" checks."""
    path = Path(vault) / "events.jsonl"
    return path.read_text(encoding="utf-8") if path.exists() else ""


# ---------------------------------------------------------------------------
# MCP (native and Fleet compatibility layer)
# ---------------------------------------------------------------------------


class McpSession:
    """Minimal JSON-RPC client for the public ``memfw-mcp`` stdio server."""

    def __init__(self, argv: Sequence[object], env: Mapping[str, object] | None = None) -> None:
        self.proc = subprocess.Popen(
            [str(a) for a in argv],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=base_env(env),
            cwd=str(HOME),
        )
        self._next_id = 0

    def _send(self, payload: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def _read(self, timeout: float = 60.0) -> dict[str, Any]:
        assert self.proc.stdout is not None
        readable, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not readable:
            raise AssertionError(f"MCP server did not answer within {timeout}s")
        line = self.proc.stdout.readline()
        if not line:
            stderr = self.proc.stderr.read() if self.proc.stderr else ""
            raise AssertionError(f"MCP server closed the pipe; stderr:\n{stderr[-3000:]}")
        return json.loads(line)

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
        while True:
            message = self._read()
            if message.get("id") == request_id:
                return message

    def initialize(self) -> dict[str, Any]:
        response = self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "privacy-lineage-acceptance", "version": "1"},
            },
        )
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return response

    def tool_names(self) -> list[str]:
        response = self.request("tools/list", {})
        return [tool["name"] for tool in response["result"]["tools"]]

    def tool_schema(self, name: str) -> dict[str, Any]:
        response = self.request("tools/list", {})
        for tool in response["result"]["tools"]:
            if tool["name"] == name:
                return tool.get("inputSchema", {})
        raise AssertionError(f"tool {name!r} is not listed; got {self.tool_names()}")

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Raw ``tools/call`` response (``result`` or ``error`` kept verbatim)."""
        return self.request("tools/call", {"name": name, "arguments": arguments})

    def call_text(self, name: str, arguments: dict[str, Any]) -> str:
        response = self.call(name, arguments)
        if "error" in response:
            raise AssertionError(f"MCP error from {name}: {response['error']}")
        result = response.get("result", {})
        text = next(
            (item.get("text") for item in result.get("content", []) if item.get("type") == "text"),
            None,
        )
        if text is None:
            raise AssertionError(f"{name} returned no text content: {json.dumps(result)[:2000]}")
        return text

    def call_json(self, name: str, arguments: dict[str, Any]) -> Any:
        text = self.call_text(name, arguments)
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:  # pragma: no cover - defensive
            raise AssertionError(f"{name} text is not JSON ({exc}): {text[:2000]}") from exc

    def close(self) -> None:
        self.proc.kill()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            pass


@contextmanager
def mcp_session(
    vault: Path,
    *,
    fleet: bool = False,
    clearance: str | None = None,
    app: str | None = None,
) -> Iterator[McpSession]:
    """Start ``memfw-mcp`` on ``vault``.

    ``fleet=True`` adds ``--fleet-compat`` (the 16 Fleet tools).  With
    ``clearance=None`` no clearance variable is set, so the Fleet layer uses its
    own remote default (``public,shared``); the native server then sees
    everything, which is the documented local behaviour.
    """
    argv: list[object] = [MCP_BIN, "--root", str(vault)]
    if app is not None:
        argv += ["--app", app]
    if fleet:
        argv.append("--fleet-compat")
    env: dict[str, object] = {}
    if clearance is not None:
        env["MEMFW_MCP_CLEARANCE"] = clearance
    session = McpSession(argv, env)
    try:
        session.initialize()
        yield session
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Assertion helpers
# ---------------------------------------------------------------------------


def leaked(ids: Iterable[str], forbidden: Iterable[str]) -> list[str]:
    """Sorted intersection -- the ids a read path must never return."""
    return sorted(set(ids) & set(forbidden))


def xfail_reason(text: str) -> str:
    """Build a strict-xfail reason with the mandatory prefix."""
    return f"{XFAIL_REASON_PREFIX} {text}"


# ---------------------------------------------------------------------------
# Isolation helpers
# ---------------------------------------------------------------------------


def sandbox_home(prefix: str = "pl-home-") -> Path:
    """A private HOME for one test (session / worker fixtures).

    ``base_env`` always forces the session-wide isolated HOME; pass the result
    of this helper as ``env={"HOME": ...}`` when a test needs its own per-user
    directory (a synthetic ``~/.claude/projects`` transcript, for instance).
    """
    path = Path(tempfile.mkdtemp(prefix=prefix))
    atexit.register(shutil.rmtree, path, ignore_errors=True)
    return path


# ---------------------------------------------------------------------------
# Content tombstone: normalisation, hash and the pinned refusal form
# ---------------------------------------------------------------------------

_CJK = "\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_CJK_GAP = re.compile(rf"(?<=[{_CJK}]) (?=[{_CJK}])")

#: The fixed refusal status of the tombstone gate (specs/memory-write/spec.md).
TOMBSTONED_STATUS = "tombstoned"


def normalize_body(body: str) -> str:
    """The spec's 规范化正文.

    NFKC -> strip -> casefold -> collapse every internal whitespace run (any
    newline style) into one space -> drop whitespace between adjacent CJK
    characters.  Independent implementation of
    ``specs/memory-write/spec.md``: the suite never asks the product for its
    own hash, so a wrong algorithm on either side shows up as a diff.
    """
    text = unicodedata.normalize("NFKC", body).strip().casefold()
    text = re.sub(r"\s+", " ", text)
    return _CJK_GAP.sub("", text)


def content_hash(body: str) -> str:
    """sha256 of the normalised body: 64 lowercase hex characters, no prefix."""
    return hashlib.sha256(normalize_body(body).encode("utf-8")).hexdigest()


def assert_tombstoned_rejection(
    proc: subprocess.CompletedProcess[str],
    *,
    marker: str | None = None,
    body: str | None = None,
    status: str = TOMBSTONED_STATUS,
) -> dict[str, Any]:
    """Assert the pinned refusal form and return the parsed payload.

    The spec fixes it as: exit code 1, one line of JSON on stdout carrying
    exactly ``{"error": <status>, "status": <status>}``, and no echo of the
    refused body.  The line is compared as parsed JSON (key order and spacing
    are not part of the contract); "one line" is asserted literally.
    """
    assert proc.returncode == 1, (
        f"expected exit code 1, got {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-1500:]}\nstderr:\n{proc.stderr[-1500:]}"
    )
    text = proc.stdout.strip()
    assert text, f"no stdout to parse (rc=1); stderr:\n{proc.stderr[-1500:]}"
    lines = [line for line in text.splitlines() if line.strip()]
    assert len(lines) == 1, f"stdout is not a single JSON line: {lines!r}"
    payload = json.loads(lines[0])
    assert payload == {"error": status, "status": status}, (
        f'refusal payload is {payload!r}, expected {{"error": {status!r}, "status": {status!r}}}'
    )
    echoed = proc.stdout + proc.stderr
    if marker is not None:
        assert marker not in echoed, f"the refused body marker {marker!r} was echoed back"
    if body is not None:
        assert body not in echoed, "the refused body itself was echoed back: " + repr(body[:200])
    return payload


def read_tombstoned_flag(path: Path) -> tuple[bool, str]:
    """``(is_real_true, description)`` for a candidate's tombstone marker.

    Accepted positions are the candidate frontmatter's top level and its
    ``metadata`` mapping (specs/memory-write/spec.md, ruling mm-G6).  Only a
    real boolean ``True`` counts; the string ``"true"`` does not.
    """
    data = parse_frontmatter(path)
    spots: list[tuple[str, object]] = [("tombstoned", data.get("tombstoned", ABSENT))]
    meta = data.get("metadata")
    if isinstance(meta, dict):
        spots.append(("metadata.tombstoned", meta.get("tombstoned", ABSENT)))
    described = ", ".join(
        f"{where}={'<absent>' if value is ABSENT else value!r}" for where, value in spots
    )
    return any(value is True for _, value in spots), described
