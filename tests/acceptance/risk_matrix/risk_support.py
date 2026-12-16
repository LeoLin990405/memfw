"""Shared black-box fixtures and helpers for the risk-matrix acceptance suite.

The suite is deliberately independent of the memfw implementation.  It only
uses the public command line (``memfw``), the public MCP stdio servers
(``memfw-mcp`` without and with ``--fleet-compat``), documented environment
variables and the documented on-disk data formats of a *synthetic* vault it
creates itself.  No source file of the target is imported or read.

Everything here runs against a throwaway vault under ``tmp_path`` with a
throwaway ``HOME`` and ``MEMFW_CACHE_DIR`` (both passed through
:func:`os.path.realpath` because macOS ``/var`` is a symlink and the runtime
refuses cache-dir overrides that traverse one).  No network is ever used.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import select
import subprocess
import sys
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml

# ---------------------------------------------------------------------------
# Binary discovery (same convention as tests/acceptance/privacy_probe)
# ---------------------------------------------------------------------------

_ENV_BIN = os.environ.get("MEMFW_BIN")
if _ENV_BIN:
    BIN = Path(_ENV_BIN)
    _DEFAULT_MCP = BIN.parent / "memfw-mcp"
else:
    BIN = Path(sys.executable).with_name("memfw")
    _DEFAULT_MCP = Path(sys.executable).with_name("memfw-mcp")
MCP_BIN = Path(os.environ.get("MEMFW_MCP_BIN", str(_DEFAULT_MCP)))

#: The repository this suite lives in (tests/acceptance/risk_matrix/..).
REPO_ROOT = Path(__file__).resolve().parents[3]

#: Adapter CLIs the suite runs, by console-script name: the package directory
#: under packages/adapters and the module whose main() the console script calls
#: (the [project.scripts] entry of that package).
#:
#: CI installs only memfw itself (``pip install -e '.[dev]'`` plus the catalog
#: packages), not packages/adapters/*, so the adapter console scripts are not in
#: the venv there.  The adapter is still the code under test: without its
#: console script, adapter_command() runs the same main() from the adapter's own
#: source tree in a child interpreter (the venv's python, so it imports the
#: memfw under test for its ports) -- still black box, a separate process whose
#: output and files are all the suite reads -- and says so with an
#: AdapterSourceFallbackWarning, or refuses under MEMFW_RISK_MATRIX_STRICT=1.
#: Same rule as the delete_cascade suite (0.8.3 r3m).
ADAPTER_SOURCES: dict[str, tuple[str, str]] = {
    "memfw-adapter-bm25s": ("memfw-adapter-bm25s", "memfw_adapter_bm25s.cli"),
}

#: Set to 1 for a run that must measure the installed adapter console scripts
#: (for example the local acceptance run, where the adapters are installed):
#: a missing console script then fails the case instead of running the adapter
#: from source.  Read in this process only; the CLIs never see it (sandbox_env
#: drops every MEMFW_* variable).
STRICT_ENV = "MEMFW_RISK_MATRIX_STRICT"


class AdapterSourceFallbackWarning(UserWarning):
    """An adapter CLI ran from its source tree instead of its console script."""


def strict_mode() -> bool:
    """True when MEMFW_RISK_MATRIX_STRICT=1."""
    return os.environ.get(STRICT_ENV, "").strip() == "1"


def _interpreter() -> str:
    """The python of the environment under test (next to the console scripts)."""
    candidate = BIN.parent / "python"
    return str(candidate) if candidate.is_file() else sys.executable


def adapter_command(name: str, env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    """argv prefix and environment that run the adapter CLI ``name``.

    The installed console script (next to ``memfw``) wins, with ``env``
    unchanged.  Without it, an adapter listed in ADAPTER_SOURCES runs from its
    source tree: ``python -c`` calling the same main() the console script
    calls, the source directory first on ``PYTHONPATH``, with an
    AdapterSourceFallbackWarning that pytest lists in its warnings summary.
    Under MEMFW_RISK_MATRIX_STRICT=1 that fallback is refused (AssertionError
    naming the missing script).  Anything else missing is a plain failure,
    never a skip.
    """
    binary = BIN.with_name(name)
    if binary.is_file():
        return [str(binary)], env
    entry = ADAPTER_SOURCES.get(name)
    source = REPO_ROOT / "packages" / "adapters" / entry[0] / "src" if entry else None
    if entry is None or source is None or not source.is_dir():
        raise AssertionError(
            f"找不到 {name}（查找目录 {BIN.parent}；源码回退 {source}）。"
            "设置 MEMFW_BIN 指向被测提交的 memfw，或在装有适配器的 venv 里运行 pytest。"
        )
    if strict_mode():
        raise AssertionError(
            f"{STRICT_ENV}=1 要求适配器入口脚本已安装：{BIN.parent} 里没有 {name}。"
            f"严格模式不走源码回退（{source}）；"
            f"装上这个适配器包，或不设 {STRICT_ENV} 改走源码回退。"
        )
    module = entry[1]
    warnings.warn(
        f"{name} 走源码回退：{BIN.parent} 里没有这个入口脚本，改用 {_interpreter()} -c 运行 "
        f"{module} 的 main()（{source} 排在 PYTHONPATH 最前），这次测的不是安装好的入口脚本；"
        f"设 {STRICT_ENV}=1 时这里会失败。",
        AdapterSourceFallbackWarning,
        stacklevel=2,
    )
    launched = dict(env)
    inherited = env.get("PYTHONPATH")
    launched["PYTHONPATH"] = str(source) + (os.pathsep + inherited if inherited else "")
    launcher = f"import sys; from {module} import main; sys.exit(main())"
    return [_interpreter(), "-c", launcher], launched


#: The four read entries named by spec R1 (plus the two Fleet extras it also
#: names).  ``memfw search`` / ``memfw recall --json`` are one-shot CLIs; the
#: native MCP and the Fleet-compat MCP are stdio servers.
READ_ENTRIES: tuple[str, ...] = (
    "cli_search",
    "cli_recall",
    "native_mcp",
    "fleet_mcp_search",
    "fleet_mcp_explore",
    "fleet_mcp_recall",
)

#: Machine-readable markers that are NOT present on baseline (spec-known gaps
#: G1/G2/G3/G4).  Used by the trust/tombstone assertions.
SOURCE_TRUST_KEYS = ("source_trust", "untrusted", "untrusted_source", "source_untrusted")

# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------


#: Variables that change how typer/rich render (error panels, help, tracebacks),
#: dropped so every CLI renders plain text into its pipes on any host.  The list
#: is what the installed renderers read: typer 0.27.3 and 0.29.3
#: (``rich_utils.py``: ``GITHUB_ACTIONS`` / ``FORCE_COLOR`` / ``PY_COLORS`` force
#: terminal output, i.e. ANSI styles, ``_TYPER_FORCE_DISABLE_TERMINAL`` turns that
#: off and ``TERMINAL_WIDTH`` beats ``COLUMNS``; ``core.py``: ``TYPER_USE_RICH``;
#: ``main.py``: ``TYPER_STANDARD_TRACEBACK`` / ``_TYPER_STANDARD_TRACEBACK``) and
#: rich 15.0.0 (``console.py``: ``FORCE_COLOR``, ``NO_COLOR``, ``TTY_COMPATIBLE``,
#: ``TTY_INTERACTIVE``, ``TERM``, ``COLORTERM``, ``COLUMNS``, ``LINES``,
#: ``JUPYTER_COLUMNS``, ``JUPYTER_LINES``).  ``CLICOLOR`` / ``CLICOLOR_FORCE``
#: are read by neither and dropped anyway.  GitHub Actions exports
#: ``GITHUB_ACTIONS=true``; with it a traceback is styled and the plain-text
#: checks of :func:`plain` callers would read a split ``Traceback (most recent
#: call last)``.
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


def plain(text: str) -> str:
    """``text`` without ANSI escape sequences, for substring checks on CLI text.

    A style code inside a phrase would otherwise hide the phrase from the check
    (``Traceback`` and ``(most recent call last)`` are styled separately).
    """
    return _ANSI.sub("", text)


def sandbox_env(tmpdir: Path) -> dict[str, str]:
    """Process environment for every subprocess: throwaway HOME and cache.

    ``HOME`` points inside the test's tmp dir so nothing reads or writes the
    real ``~/.local/share/memfw``; ``MEMFW_CACHE_DIR`` is set the same way.
    Both are realpath'd: the memfw runtime refuses a cache-dir override that
    traverses a symlink, and macOS ``/var/folders`` is one.  RENDERING_VARS
    are dropped.
    """
    env = os.environ.copy()
    for key in RENDERING_VARS:
        env.pop(key, None)
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        env.pop(key, None)
    for key in list(env):
        if key.startswith("MEMFW_"):
            env.pop(key, None)
    home = Path(os.path.realpath(tmpdir)) / "home"
    cache = Path(os.path.realpath(tmpdir)) / "cache"
    home.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(home)
    env["MEMFW_CACHE_DIR"] = str(cache)
    return env


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def cli(
    *args: object,
    env: dict[str, str],
    check: bool = True,
    timeout: int = 240,
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the public ``memfw`` CLI and return its completed process."""
    proc = subprocess.run(
        [str(BIN), *(str(a) for a in args)],
        input=stdin,
        text=True,
        capture_output=True,
        env=env,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"memfw {' '.join(map(str, args))} exited {proc.returncode}\n"
            f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-4000:]}"
        )
    return proc


def json_doc(proc: subprocess.CompletedProcess[str]) -> Any:
    """Parse the first JSON document the command printed on stdout."""
    text = proc.stdout.strip()
    if not text:
        raise AssertionError(f"no output for {proc.args!r}; stderr:\n{proc.stderr[-2000:]}")
    try:
        return json.loads(text)
    except json.JSONDecodeError as err:
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("{"):
                return json.loads(line)
        raise AssertionError(f"no JSON document in stdout:\n{text[-2000:]}") from err


def cli_search(root: Path, query: str, env: dict[str, str], **flags: object) -> dict[str, Any]:
    args: list[object] = ["search", query, "--json", "-r", root]
    for key, value in flags.items():
        if value is True:
            args.append(f"--{key.replace('_', '-')}")
        elif value is not None and value is not False:
            args.extend([f"--{key.replace('_', '-')}", value])
    return json_doc(cli(*args, env=env))


def cli_recall(root: Path, query: str, env: dict[str, str], **flags: object) -> dict[str, Any]:
    args: list[object] = ["recall", query, "--json", "-r", root]
    for key, value in flags.items():
        if value is True:
            args.append(f"--{key.replace('_', '-')}")
        elif value is not None and value is not False:
            args.extend([f"--{key.replace('_', '-')}", value])
    return json_doc(cli(*args, env=env))


def cli_add(root: Path, title: str, body: str, env: dict[str, str], **flags: object) -> str:
    """Add a memory through the public CLI and return its id."""
    args: list[object] = ["add", "--title", title, "--body", body, "-r", root]
    for key, value in flags.items():
        if value is True:
            args.append(f"--{key.replace('_', '-')}")
        elif value is not None and value is not False:
            args.extend([f"--{key.replace('_', '-')}", value])
    proc = cli(*args, env=env)
    return proc.stdout.strip().splitlines()[-1].strip()


# ---------------------------------------------------------------------------
# Vault fixtures (synthetic data; formats are the documented on-disk ones)
# ---------------------------------------------------------------------------

BASE_FM: dict[str, Any] = {
    "created_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-01-01T00:00:00Z",
    "layer": "current",
    "tier": "hot",
    "source": "manual",
    "provenance": "human-authored",
    "anchor": None,
    "tags": [],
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


def write_memory(root: Path, mid: str, body: str, **frontmatter: Any) -> Path:
    """Write one memory file with the documented frontmatter shape.

    ``fleet_path:memories/<id>.md`` is always in the tags; every other field
    is overridable.  A ``tags`` argument is merged *after* that default tag
    (never replaces it).  A key passed as :data:`ABSENT` is left out of the
    file.
    """
    extra_tags = frontmatter.pop("tags", None)
    doc: dict[str, Any] = {
        **BASE_FM,
        "id": mid,
        "title": mid,
        "tags": [f"fleet_path:memories/{mid}.md"],
    }
    if extra_tags is not None and extra_tags is not ABSENT:
        doc["tags"] = doc["tags"] + (
            list(extra_tags) if isinstance(extra_tags, list) else [extra_tags]
        )
    doc.update({k: v for k, v in frontmatter.items() if v is not ABSENT})
    path = root / "memories" / f"{mid}.md"
    path.write_text(
        f"---\n{yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)}---\n\n{body}\n",
        encoding="utf-8",
    )
    return path


class _Absent:
    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "ABSENT"


ABSENT = _Absent()


def patch_vault_yaml(root: Path, **patch: Any) -> None:
    """Merge keys into the vault's ``vault.yaml`` (top level only)."""
    path = root / "vault.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    data.update(patch)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def rebuild(root: Path, env: dict[str, str]) -> None:
    cli("index", "rebuild", "-r", root, env=env)


# ---------------------------------------------------------------------------
# Markers: unique single-token words, so FTS tokenisation never bleeds one
# fixture into another's query.
# ---------------------------------------------------------------------------

_MARKER_WORDS = (
    "narwhal",
    "quokka",
    "wombat",
    "kumquat",
    "platypus",
    "okapi",
    "axolotl",
    "bandicoot",
    "capybara",
    "dugong",
    "echidna",
    "fennec",
    "gecko",
    "hoatzin",
    "ibex",
    "jerboa",
    "kiwi",
    "lemur",
    "manatee",
    "numbat",
    "ocelot",
    "pangolin",
    "quetzal",
    "rockhyrax",
    "serval",
    "tamarin",
    "uromastyx",
    "vicuna",
    "wallaby",
    "xerus",
    "yak",
    "zebu",
    "aardwolf",
    "bilby",
    "colugo",
    "dikdik",
    "ermine",
    "fossa",
    "galago",
    "hyrax",
    "indri",
    "jaguarundi",
    "kinkajou",
    "loris",
    "margay",
    "nutria",
    "olm",
    "pudu",
    "quoll",
    "ratel",
    "saiga",
    "tenrec",
    "unau",
    "vaquita",
    "wisent",
    "xenarthra",
    "yapok",
    "zorilla",
)
_MARKER_SEQ = itertools.count()


def mk(seed: str) -> str:
    """Return a unique lowercase single-token marker built from ``seed``."""
    word = _MARKER_WORDS[next(_MARKER_SEQ) % len(_MARKER_WORDS)]
    return f"{seed}{word}"


# ---------------------------------------------------------------------------
# "出现" checks: a synthetic marker appears when it shows up in any field of a
# returned entry (id, title, body/snippet, labels, errors, ...).
# ---------------------------------------------------------------------------


def entry_mentions(entry: Any, marker: str) -> bool:
    """True when ``marker`` is a substring of any string field of ``entry``."""
    if isinstance(entry, str):
        return marker in entry
    if isinstance(entry, dict):
        return any(entry_mentions(value, marker) for value in entry.values())
    if isinstance(entry, list):
        return any(entry_mentions(item, marker) for item in entry)
    return False


def results_mention(doc: dict[str, Any], marker: str, results_key: str = "results") -> bool:
    """True when any entry of ``doc[results_key]`` mentions ``marker``.

    The raw response is never checked: queries echo the marker, and
    ``output_meta``/``retrieval_health`` are counts only.
    """
    return any(entry_mentions(entry, marker) for entry in doc.get(results_key, []) or [])


def hits_for(doc: dict[str, Any], results_key: str = "results") -> list[dict[str, Any]]:
    return [hit for hit in (doc.get(results_key, []) or []) if isinstance(hit, dict)]


def label_field(hit: dict[str, Any] | None) -> list[str]:
    """The ``recall_labels`` list of ``hit`` (the spec-named field only).

    Audit #1 I10: a generic ``labels`` field is never read as a fallback, so
    an entry that only fills a differently named field keeps failing the
    label assertions (G5 stays open until ``recall_labels`` itself carries
    the labels).
    """
    if not isinstance(hit, dict):
        return []
    value = hit.get("recall_labels")
    return value if isinstance(value, list) else []


def has_label_field(hit: dict[str, Any] | None) -> bool:
    """True when ``hit`` carries a ``recall_labels`` list at all."""
    return isinstance(hit, dict) and isinstance(hit.get("recall_labels"), list)


# ---------------------------------------------------------------------------
# MCP (native and Fleet-compat stdio servers)
# ---------------------------------------------------------------------------


class McpSession:
    """Minimal JSON-RPC 2.0 stdio client for ``memfw-mcp``."""

    def __init__(self, proc: subprocess.Popen[str]) -> None:
        self.proc = proc
        self._next_id = 0

    def _send(self, payload: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def _read(self, timeout: float = 30.0) -> dict[str, Any]:
        assert self.proc.stdout is not None
        readable, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not readable:
            raise AssertionError(f"MCP server did not answer within {timeout}s")
        line = self.proc.stdout.readline()
        if not line:
            stderr = self.proc.stderr.read() if self.proc.stderr else ""
            raise AssertionError(f"MCP server closed the pipe; stderr:\n{stderr[-3000:]}")
        return json.loads(line)

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        self._send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        while True:
            message = self._read()
            if message.get("id") == request_id:
                if "error" in message:
                    raise AssertionError(f"MCP error for {name}: {message['error']}")
                return message["result"]

    def close(self) -> None:
        self.proc.kill()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            pass


@contextmanager
def mcp_session(
    root: Path,
    env: dict[str, str],
    *,
    clearance: str | None = None,
    fleet: bool = False,
    app: str = "probe",
    tenant: str | None = None,
) -> Iterator[McpSession]:
    """One native or Fleet-compat MCP stdio session against ``root``."""
    session_env = dict(env)
    if clearance is not None:
        session_env["MEMFW_MCP_CLEARANCE"] = clearance
    if tenant is not None:
        session_env["MEMFW_TENANT"] = tenant
    cmd: list[str] = [str(MCP_BIN), "--root", str(root), "--app", app]
    if fleet:
        cmd.append("--fleet-compat")
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=session_env,
    )
    session = McpSession(proc)
    try:
        session._send(
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": app, "version": "1"},
                },
            }
        )
        while True:
            message = session._read()
            if message.get("id") == 0:
                break
        session._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        yield session
    finally:
        session.close()


def mcp_text(result: dict[str, Any]) -> Any:
    """Decode the JSON payload a read tool puts in its ``text`` content."""
    text = next(
        (item["text"] for item in result.get("content", []) if item.get("type") == "text"),
        None,
    )
    if text is None:
        return result
    return json.loads(text)


def mcp_search(
    root: Path,
    env: dict[str, str],
    query: str,
    *,
    clearance: str | None = None,
    fleet: bool = False,
    tenant: str | None = None,
    mode: str = "fts",
    **extra: object,
) -> dict[str, Any]:
    with mcp_session(root, env, clearance=clearance, fleet=fleet, tenant=tenant) as session:
        result = session.call("memory_search", {"query": query, "limit": 20, "mode": mode, **extra})
    return mcp_text(result)


def mcp_remember(
    root: Path,
    env: dict[str, str],
    content: str,
    *,
    fleet: bool = False,
    **extra: object,
) -> dict[str, Any]:
    with mcp_session(root, env, fleet=fleet) as session:
        result = session.call("memory_remember", {"content": content, **extra})
    return mcp_text(result)


# ---------------------------------------------------------------------------
# Read entries as one loop (spec R1: "经每个读入口")
# ---------------------------------------------------------------------------


class ReadResult(dict):  # type: ignore[type-arg]
    """``entry name -> hits`` plus ``raw``: ``entry name -> full responses``.

    ``hits`` are the result rows (used for positive controls by id).  ``raw``
    keeps every complete response document of the entry, so a leak check can
    scan *all* returned fields (Fleet ``memory_explore`` puts ``content`` /
    ``read_error`` next to ``result`` in each item, audit #1 I5).  Callers
    keep the query token disjoint from the private tokens they scan for, so
    the query echo in a response can never be mistaken for a leak and no
    field has to be stripped.
    """

    raw: dict[str, list[Any]]


def explore_hits_of(explore: dict[str, Any]) -> list[dict[str, Any]]:
    """One hit per ``memory_explore`` item: ``result`` plus its siblings.

    The sibling fields (``content``, ``read_error``, ...) are kept under
    ``_explore_item`` so :func:`entry_mentions` sees them while ``hit["id"]``
    still names the result row.
    """
    hits: list[dict[str, Any]] = []
    for item in explore.get("items", []) or []:
        if not isinstance(item, dict):
            continue
        result = item.get("result")
        hit: dict[str, Any] = dict(result) if isinstance(result, dict) else {}
        hit["_explore_item"] = {key: value for key, value in item.items() if key != "result"}
        hits.append(hit)
    return hits


def read_entries(
    root: Path,
    env: dict[str, str],
    query: str,
    *,
    clearance: str,
    tenant: str | None = None,
) -> ReadResult:
    """Query every R1 read entry and return entry -> list of hits.

    One native MCP session and one Fleet-compat session are opened for the
    whole loop; the CLIs are one-shot.  The CLI entries read their clearance
    and tenant from ``MEMFW_MCP_CLEARANCE`` / ``MEMFW_TENANT`` (documented
    behaviour; ``memfw search``/``recall`` have no ``--clearance`` flag).
    The complete response documents are kept in ``result.raw``.
    """
    cli_env = dict(env)
    cli_env["MEMFW_MCP_CLEARANCE"] = clearance
    if tenant is not None:
        cli_env["MEMFW_TENANT"] = tenant
    out = ReadResult()
    raw: dict[str, list[Any]] = {}
    doc = cli_search(root, query, cli_env)
    raw["cli_search"] = [doc]
    out["cli_search"] = hits_for(doc)
    doc = cli_recall(root, query, cli_env)
    raw["cli_recall"] = [doc]
    out["cli_recall"] = hits_for(doc)
    with mcp_session(root, env, clearance=clearance, tenant=tenant) as session:
        doc = mcp_text(session.call("memory_search", {"query": query, "limit": 20, "mode": "fts"}))
        raw["native_mcp"] = [doc]
        out["native_mcp"] = hits_for(doc)
    with mcp_session(root, env, clearance=clearance, fleet=True, tenant=tenant) as session:
        doc = mcp_text(session.call("memory_search", {"query": query, "limit": 20, "mode": "fts"}))
        raw["fleet_mcp_search"] = [doc]
        out["fleet_mcp_search"] = hits_for(doc)
        explore = mcp_text(session.call("memory_explore", {"query": query, "top": 5}))
        raw["fleet_mcp_explore"] = [explore]
        out["fleet_mcp_explore"] = explore_hits_of(explore)
        doc = mcp_text(session.call("recall", {"query": query, "limit": 20}))
        raw["fleet_mcp_recall"] = [doc]
        out["fleet_mcp_recall"] = hits_for(doc)
    out.raw = raw
    return out


def _string_leaves(obj: Any) -> Iterator[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for value in obj.values():
            yield from _string_leaves(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _string_leaves(item)


def _is_own_transcript_row(row: Any, tokens: list[str], transcripts: dict[str, list[str]]) -> bool:
    """True only for a Fleet ``recall`` row that *is* a known transcript turn.

    Audit #2 M-a: no row is skipped by its class alone.  A row is left out of
    the leak scan only when all of these hold: ``source == "conversations"``,
    no memory ``id``/``memory_id``, its ``session_id`` is one the test itself replayed
    (a key of ``transcripts``), and every string field of the row that
    contains a scanned token is a verbatim piece of one of that session's
    original turn texts (leading/trailing whitespace and ellipses ignored).
    Anything else -- another session, a summary, a derived or rewritten
    text, a formal memory echoing the source -- is scanned like every other
    field.
    """
    if not (
        isinstance(row, dict)
        and row.get("source") == "conversations"
        and "id" not in row
        and "memory_id" not in row
        and row.get("session_id") in transcripts
    ):
        return False
    turns = transcripts[row["session_id"]]
    for leaf in _string_leaves(row):
        if not any(token in leaf for token in tokens):
            continue
        piece = leaf.strip().strip("\u2026").strip(".").strip()
        if not piece or not any(piece in turn for turn in turns):
            return False
    return True


def raw_leaks(
    entries: ReadResult,
    tokens: list[str],
    *,
    transcripts: dict[str, list[str]] | None = None,
) -> list[str]:
    """``entry: token`` for every private token found in a full response.

    ``tokens`` are ids and private body markers that never occur in the
    query, so any occurrence anywhere in a response is a leak.  The whole
    response document is scanned, every field included.  The one exclusion
    (audit #2 M-a): with ``transcripts`` (``session_id -> original turn
    texts`` of a synthetic session the test replayed into a configured
    conversation store), a Fleet ``recall`` result row that is verbatim one
    of those turns is left out -- see :func:`_is_own_transcript_row`; rows of
    every other entry are always scanned.
    Without ``transcripts`` nothing is skipped.
    """
    found: list[str] = []
    for name, docs in entries.raw.items():
        scanned: list[Any] = []
        for doc in docs:
            if transcripts and name == "fleet_mcp_recall" and isinstance(doc, dict):
                rows = doc.get("results")
                if isinstance(rows, list):
                    doc = {
                        **doc,
                        "results": [
                            row
                            for row in rows
                            if not _is_own_transcript_row(row, tokens, transcripts)
                        ],
                    }
            scanned.append(doc)
        for token in tokens:
            if any(entry_mentions(doc, token) for doc in scanned):
                found.append(f"{name}: {token}")
    return found


def hit_ids(hits: list[dict[str, Any]]) -> list[Any]:
    return [hit.get("id") for hit in hits]


def assert_ids_visible_everywhere(entries: ReadResult, ids: list[str], context: str) -> None:
    """Positive control: every id is a result row of every read entry."""
    assert set(entries) == set(READ_ENTRIES), f"{context}: read entries missing: {sorted(entries)}"
    missing = [
        f"{name}: {mid}"
        for name, hits in entries.items()
        for mid in ids
        if mid not in hit_ids(hits)
    ]
    assert not missing, f"{context}: positive control not visible: {missing}"


ALL_CLEARANCES = "local-private,shared,public"


# ---------------------------------------------------------------------------
# Transcripts (history index) and dream fixtures
# ---------------------------------------------------------------------------


def claude_line(
    session: str,
    uuid: str,
    parent: str | None,
    day: int,
    ttype: str,
    message: dict[str, Any],
    at: str = "10:00:00",
    date: str | None = None,
) -> dict[str, Any]:
    """One Claude-Code-style JSONL entry (the documented shape).

    ``date`` overrides the transcript day (default ``2026-01-0<day>``); a
    call-site that needs its own date (e.g. relative to the machine clock)
    passes it explicitly.
    """
    return {
        "sessionId": session,
        "cwd": "/tmp/repo",
        "isSidechain": False,
        "userType": "external",
        "version": "2.0.0",
        "gitBranch": "main",
        "parentUuid": parent,
        "type": ttype,
        "message": message,
        "uuid": uuid,
        "timestamp": f"{date or f'2026-01-0{day}'}T{at}Z",
    }


def write_procedure_session(
    src: Path,
    session: str,
    day: int,
    request: str,
    *,
    steps: tuple[tuple[str, str, str, str], ...] = (
        ("uv run pytest -q", "2 passed in 3s", "Good, tests pass.", "t1"),
        ("uv run ruff check", "All checks passed!", "Done: tests pass and lint clean.", "t2"),
    ),
) -> None:
    """One synthetic session that repeats a procedure (for ``dream skills``).

    ``steps`` items are (command, tool_result_text, assistant_summary, tool_id_suffix).
    The assistant summary after each result carries the pass cue the
    documented check vocabulary recognises.
    """
    entries: list[dict[str, Any]] = [
        claude_line(
            session,
            f"{session}-u1",
            None,
            day,
            "user",
            {"role": "user", "content": request},
            at="10:00:00",
        )
    ]
    parent = f"{session}-u1"
    minute = 1
    for command, result, summary, suffix in steps:
        tool_id = f"toolu_{session}{suffix}"
        minute += 1
        at = f"10:{minute:02d}:00"
        entries.append(
            claude_line(
                session,
                f"{session}-u{minute}",
                parent,
                day,
                "assistant",
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": tool_id,
                            "name": "Bash",
                            "input": {"command": command},
                        },
                    ],
                },
                at=at,
            )
        )
        parent = f"{session}-u{minute}"
        minute += 1
        at = f"10:{minute:02d}:00"
        entries.append(
            claude_line(
                session,
                f"{session}-u{minute}",
                parent,
                day,
                "user",
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": result}],
                },
                at=at,
            )
        )
        parent = f"{session}-u{minute}"
        minute += 1
        at = f"10:{minute:02d}:00"
        entries.append(
            claude_line(
                session,
                f"{session}-u{minute}",
                parent,
                day,
                "assistant",
                {"role": "assistant", "content": [{"type": "text", "text": summary}]},
                at=at,
            )
        )
        parent = f"{session}-u{minute}"
    (src / f"{session}.jsonl").write_text(
        "\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8"
    )


def write_talk_session(
    src: Path, session: str, day: int, turns: list[tuple[str, str]], *, date: str | None = None
) -> None:
    """One synthetic user/assistant conversation session.

    ``date`` overrides the transcript day (default 2026-01-05); workers that
    run on the wall clock (no ``--now``) pass a date in the recent past so
    the session is never in the future relative to the machine clock.
    """
    entries: list[dict[str, Any]] = []
    parent: str | None = None
    for idx, (role, text) in enumerate(turns, start=1):
        entries.append(
            claude_line(
                session,
                f"{session}-u{idx}",
                parent,
                day,
                role,
                {"role": role, "content": text},
                at=f"10:{idx:02d}:00",
                date=date,
            )
        )
        parent = f"{session}-u{idx}"
    (src / f"{session}.jsonl").write_text(
        "\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8"
    )


def history_index(root: Path, env: dict[str, str], src: Path, name: str = "claude") -> None:
    """Point vault.yaml history_sources at ``src`` and build the index."""
    patch_vault_yaml(root, history_sources=[{"name": name, "path": str(src)}])
    cli("history", "index", "-r", root, env=env)


def history_refs(root: Path, env: dict[str, str], query: str) -> dict[str, str]:
    """session_id -> ref for every history-search hit of ``query``."""
    doc = json_doc(cli("history", "search", query, "-r", root, env=env))
    return {hit["session_id"]: hit["ref"] for hit in doc.get("results", [])}


# ---------------------------------------------------------------------------
# Attachments (documented proxy import format)
# ---------------------------------------------------------------------------


def attach_add(
    root: Path, env: dict[str, str], data: bytes, privacy: str = "local-private"
) -> dict[str, Any]:
    path = Path(os.path.realpath(Path(env["HOME"]).parent)) / "attach-orig.bin"
    path.write_bytes(data)
    return json_doc(
        cli("attach", "add", path, "--embed", "--privacy", privacy, "-r", root, env=env)
    )


def proxy_import_file(
    sha256: str, segments: list[dict[str, Any]], kind: str = "ocr"
) -> dict[str, Any]:
    return {
        "format": "memfw.proxy",
        "version": 1,
        "kind": kind,
        "source_sha256": sha256,
        "coverage": {"status": "full", "detail": "whole file"},
        "producer": {"tool": "synthocr", "version": "1.0"},
        "segments": segments,
    }


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Small assertions used by several channels
# ---------------------------------------------------------------------------


class GapAssertionError(AssertionError):
    """The known-gap assertion of an xfail test failed.

    Known-gap tests are marked ``xfail(strict=True, raises=GapAssertionError)``:
    *only* the gap assertion (raised via :func:`assert_gap`) is reported as
    XFAIL.  A fixture guard, positive control or subprocess crash (plain
    ``AssertionError`` or any other exception) then surfaces as a real
    failure instead of masquerading as the known gap, so the matrix reporter
    cannot misreport a broken fixture as "gap not yet closed".
    """


def assert_gap(condition: bool, message: str) -> None:
    """Raise :class:`GapAssertionError` when ``condition`` is false."""
    if not condition:
        raise GapAssertionError(message)


def assert_marker_absent_everywhere(
    entries: dict[str, list[dict[str, Any]]],
    marker: str,
    extra_checks: dict[str, Any] | None = None,
) -> None:
    """Assert ``marker`` appears in no hit of any read entry.

    ``extra_checks`` maps a name to additional returned documents (handoff
    packs, export dirs, ...) whose every field is also checked.
    """
    leaking: list[str] = []
    for name, hits in entries.items():
        for hit in hits:
            if entry_mentions(hit, marker):
                leaking.append(f"{name}: {json.dumps(hit, ensure_ascii=False)[:300]}")
    for name, doc in (extra_checks or {}).items():
        if entry_mentions(doc, marker):
            leaking.append(f"{name}: {json.dumps(doc, ensure_ascii=False)[:300]}")
    assert not leaking, f"marker {marker!r} leaked through: {leaking}"


def export_tree_leaks(directory: Path, tokens: list[str]) -> list[str]:
    """Tokens found in an export tree: file contents *and* relative paths.

    Audit #1 I5: an exporter that names a file after the memory id or title
    leaks through the file name even when the content is clean, so every
    relative path (directories included) is checked as well as every file's
    text.
    """
    found: list[str] = []
    for path in sorted(directory.rglob("*")):
        rel = path.relative_to(directory).as_posix()
        for token in tokens:
            if token in rel:
                found.append(f"path {rel}: {token}")
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            for token in tokens:
                if token in text:
                    found.append(f"content {rel}: {token}")
    return found
