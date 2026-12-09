# ruff: noqa: E501
"""The one place where this suite touches the product.

Every entry point used by the tests is collected here, together with the
document that names it.  The acceptance author does not read the
implementation, so anything that is not named by the spec / design / docs is
an **assumption**, marked `ASSUMPTION`, and it fails loudly (never silently)
when the ref under test does not expose it.

Named by the documents
----------------------
* `memfw.mcp.server.Gateway(root, *, clearance=..., fleet_compat=...)` and
  `Gateway.handle(jsonrpc_message)` -- the local JSON-RPC dispatcher the
  acceptance suites of this repository already use for `tools/call`
  (`tests/acceptance/recall_060/test_mcp_fleet_compat.py`,
  `tests/acceptance/searchable_memory/searchable_memory_support.py`), and the
  surface `tasks.md` T1 names ("MCP memory_search/memory_explore/recall、
  Gateway.handlers()、vault.yaml 与环境变量").
* `memfw` command line (`init`, `index rebuild`) -- public CLI.
* `.memory-hybrid.sqlite` -- the notes index the spec names ("trigram 索引指
  `.memory-hybrid.sqlite` 的 `sections_fts` 用 `tokenize='trigram'` 建表
  （测试须先从 `sqlite_master` 确认）").
* `meta.fts_tokenizer` -- named by the spec scenario "打开开关后索引文件不变".

ASSUMPTION A1 -- fault injection
--------------------------------
`tasks.md` T1 allows injecting a SQLite error by monkeypatching the
`sqlite3` connection only.  `sqlite3.Connection`/`sqlite3.Cursor` are
immutable types, so the injection replaces `sqlite3.connect` with a factory
subclass.  The predicate is a *pattern* (never the exact SQL text), and every
test asserts that the injection actually fired, so a refactor of the SQL
cannot turn a fault test into a silent pass.

ASSUMPTION A2 -- the admission fault hook
-----------------------------------------
The spec and the r2 ruling name the code `cjk_short_scoring_skipped:admission`
and say it is emitted when "the caller's admission cannot be evaluated (it
raises)", but no document names a public way to make that admission raise.
This suite therefore patches the notes-index admission-id helper
(`NotesIndex._admitted_note_ids`) to raise.  When the ref does not expose
that attribute the test fails with `SurfaceMissing` -- it never skips.
See README "未决问题" and the report's QUESTION.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

NOTES_INDEX_NAME = ".memory-hybrid.sqlite"
#: The manifest the spec names next to the notes index ("删除
#: `.memory-hybrid.sqlite` 与 `.memory-hybrid.manifest.json` 后由下一次
#: `memory_search` 重建").
NOTES_MANIFEST_NAME = ".memory-hybrid.manifest.json"
MEMORY_INDEX_NAME = "index.sqlite3"


class SurfaceMissing(AssertionError):
    """The assumed public entry point is not there on this ref."""


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
def run_cli(*args: object, env: dict[str, str] | None = None, check: bool = True):
    """Run the public `memfw` command line of the ref under test."""
    command = [sys.executable, "-c", "from memfw.cli import app; app()", *(str(a) for a in args)]
    proc = subprocess.run(
        command,
        capture_output=True,
        text=True,
        env=env if env is not None else dict(os.environ),
        timeout=600,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"memfw {' '.join(str(a) for a in args)} exited {proc.returncode}\n"
            f"stdout:\n{proc.stdout[-3000:]}\nstderr:\n{proc.stderr[-3000:]}"
        )
    return proc


# --------------------------------------------------------------------------- #
# Gateway / JSON-RPC
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ToolCall:
    """One `tools/call` answer."""

    is_error: bool
    text: str

    def json(self) -> Any:
        try:
            return json.loads(self.text)
        except ValueError as exc:
            raise AssertionError(f"工具回应不是 JSON: {self.text[:600]!r}") from exc

    @property
    def ids(self) -> list[str]:
        payload = self.json()
        return [str(row.get("id")) for row in payload.get("results") or []]

    @property
    def errors(self) -> list[str]:
        payload = self.json()
        errors = payload.get("errors")
        if errors is None:
            return []
        return [str(item) for item in errors]

    @property
    def reasons(self) -> list[str]:
        """The reason codes of `retrieval_health` (empty when it is absent)."""
        health = self.json().get("retrieval_health") or {}
        return [str(item) for item in health.get("reasons") or []]

    @property
    def scores(self) -> list[float]:
        """The `score` of every returned row, in order."""
        return [float(row.get("score")) for row in self.json().get("results") or []]


def gateway(
    vault: Path | str,
    *,
    clearance: str | None = None,
    fleet_compat: bool = False,
    tenant: str | None = None,
) -> Any:
    """Build a `Gateway` over `vault` (and lock a caller app in Fleet mode)."""
    try:
        from memfw.mcp.server import Gateway
    except ImportError as exc:  # pragma: no cover - every supported ref has it
        raise SurfaceMissing(f"此 ref 没有 memfw.mcp.server.Gateway: {exc}") from None
    kwargs: dict[str, Any] = {}
    if clearance is not None:
        kwargs["clearance"] = clearance
    if fleet_compat:
        kwargs["fleet_compat"] = True
    if tenant is not None:
        kwargs["tenant"] = tenant
    instance = Gateway(str(vault), **kwargs)
    if fleet_compat:
        rpc(
            instance,
            "initialize",
            {
                "clientInfo": {"name": "minimax-acceptance", "version": "1"},
                "protocolVersion": "2024-11-05",
            },
            request_id=0,
        )
    return instance


def rpc(gateway_instance: Any, method: str, params: Any = None, request_id: int = 1) -> dict[str, Any]:
    """Send one JSON-RPC message through `Gateway.handle()`."""
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        gateway_instance.handle(message)
    output = buffer.getvalue().strip()
    assert output, f"网关没有回应 {method}"
    for line in reversed(output.splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    raise AssertionError(f"网关回应不是 JSON: {output[:600]!r}")


def call_tool(gateway_instance: Any, name: str, arguments: dict[str, Any], request_id: int = 1) -> ToolCall:
    """Call one MCP tool and return its `(isError, text)`."""
    response = rpc(
        gateway_instance,
        "tools/call",
        {"name": name, "arguments": arguments},
        request_id=request_id,
    )
    result = response.get("result")
    if result is None:
        error = response.get("error", {})
        raise AssertionError(f"{name} 没有 result: {error!r}")
    text = ""
    for item in result.get("content") or []:
        if item.get("type") == "text":
            text = str(item.get("text", ""))
    return ToolCall(is_error=bool(result.get("isError")), text=text)


def tool_names(gateway_instance: Any) -> list[str]:
    """The tool names `tools/list` exposes on this ref."""
    return sorted(str(tool["name"]) for tool in rpc(gateway_instance, "tools/list")["result"]["tools"])


# --------------------------------------------------------------------------- #
# The notes index artefact
# --------------------------------------------------------------------------- #
def notes_index(vault: Path) -> Path:
    return Path(vault) / NOTES_INDEX_NAME


def memory_index(vault: Path) -> Path:
    return Path(vault) / MEMORY_INDEX_NAME


def index_sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@contextlib.contextmanager
def sqlite_readonly(path: Path) -> Iterator[sqlite3.Connection]:
    """Open `path` read-only; never creates an empty database by accident."""
    target = Path(path)
    if not target.exists():
        raise AssertionError(f"索引文件不存在: {target}")
    connection = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    try:
        yield connection
    finally:
        connection.close()


def sections_fts_sql(vault: Path) -> str:
    with sqlite_readonly(notes_index(vault)) as connection:
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'sections_fts'"
        ).fetchone()
    if row is None or not row[0]:
        raise AssertionError("sections_fts 不存在，无法确认分词器")
    return str(row[0])


def meta_value(vault: Path, key: str) -> str | None:
    with sqlite_readonly(notes_index(vault)) as connection:
        row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def count_sections(vault: Path) -> int:
    with sqlite_readonly(notes_index(vault)) as connection:
        return int(connection.execute("SELECT count(*) FROM sections").fetchone()[0])


def count_notes(vault: Path) -> int:
    with sqlite_readonly(notes_index(vault)) as connection:
        return int(connection.execute("SELECT count(*) FROM notes").fetchone()[0])


def assert_trigram_index(vault: Path) -> str:
    """The spec's precondition: `sections_fts` was built with trigram."""
    sql = sections_fts_sql(vault)
    assert "tokenize='trigram'" in sql.replace('"', "'"), f"sections_fts 不是 trigram: {sql!r}"
    tokenizer = meta_value(vault, "fts_tokenizer")
    assert tokenizer == "trigram", f"meta.fts_tokenizer = {tokenizer!r}，应为 'trigram'"
    return sql


def assert_unicode61_index(vault: Path) -> str:
    sql = sections_fts_sql(vault)
    assert "trigram" not in sql.lower(), f"sections_fts 仍是 trigram: {sql!r}"
    tokenizer = meta_value(vault, "fts_tokenizer")
    assert tokenizer == "unicode61", f"meta.fts_tokenizer = {tokenizer!r}，应为 'unicode61'"
    return sql


# --------------------------------------------------------------------------- #
# Fault injection (ASSUMPTION A1)
# --------------------------------------------------------------------------- #
Predicate = Callable[[str, str], bool]


def _make_cursor_class(predicate: Predicate, fired: list[tuple[str, str]]) -> type[sqlite3.Cursor]:
    class FaultCursor(sqlite3.Cursor):
        def execute(self, sql: Any, *args: Any, **kwargs: Any) -> Any:
            text = sql if isinstance(sql, str) else str(sql)
            if predicate(text, "execute"):
                fired.append(("execute", text))
                raise sqlite3.OperationalError("acceptance test: injected SQLite failure")
            return super().execute(sql, *args, **kwargs)

        def executemany(self, sql: Any, *args: Any, **kwargs: Any) -> Any:
            text = sql if isinstance(sql, str) else str(sql)
            if predicate(text, "executemany"):
                fired.append(("executemany", text))
                raise sqlite3.OperationalError("acceptance test: injected SQLite failure")
            return super().executemany(sql, *args, **kwargs)

    return FaultCursor


def _make_connection_class(
    predicate: Predicate, fired: list[tuple[str, str]], cursor_class: type[sqlite3.Cursor]
) -> type[sqlite3.Connection]:
    class FaultConnection(sqlite3.Connection):
        def execute(self, sql: Any, *args: Any, **kwargs: Any) -> Any:
            text = sql if isinstance(sql, str) else str(sql)
            if predicate(text, "execute"):
                fired.append(("execute", text))
                raise sqlite3.OperationalError("acceptance test: injected SQLite failure")
            return super().execute(sql, *args, **kwargs)

        def executemany(self, sql: Any, *args: Any, **kwargs: Any) -> Any:
            text = sql if isinstance(sql, str) else str(sql)
            if predicate(text, "executemany"):
                fired.append(("executemany", text))
                raise sqlite3.OperationalError("acceptance test: injected SQLite failure")
            return super().executemany(sql, *args, **kwargs)

        def cursor(self, *args: Any, **kwargs: Any) -> Any:
            kwargs.setdefault("factory", cursor_class)
            return sqlite3.Connection.cursor(self, *args, **kwargs)

    return FaultConnection


@contextlib.contextmanager
def sqlite_fault(predicate: Predicate) -> Iterator[list[tuple[str, str]]]:
    """Make every `sqlite3` connection of this process raise on matching SQL.

    Yields the list of `(method, sql)` pairs the predicate matched, so a test
    can assert that the injection really fired.
    """
    real_connect = sqlite3.connect
    fired: list[tuple[str, str]] = []
    cursor_class = _make_cursor_class(predicate, fired)
    connection_class = _make_connection_class(predicate, fired, cursor_class)

    def patched_connect(*args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("factory", connection_class)
        return real_connect(*args, **kwargs)

    saved: list[tuple[Any, str, Any]] = []
    sqlite3.connect = patched_connect  # type: ignore[assignment]
    for name, module in list(sys.modules.items()):
        if not name.startswith("memfw") or module is None:
            continue
        try:
            if getattr(module, "connect", None) is real_connect:
                saved.append((module, "connect", real_connect))
                setattr(module, "connect", patched_connect)
        except Exception:  # pragma: no cover - defensive
            continue
    try:
        yield fired
    finally:
        sqlite3.connect = real_connect  # type: ignore[assignment]
        for module, attribute, original in saved:
            try:
                setattr(module, attribute, original)
            except Exception:  # pragma: no cover - defensive
                pass


@contextlib.contextmanager
def reverse_unordered_selects() -> Iterator[list[str]]:
    """Make SQLite answer every unordered SELECT of this process in reverse.

    `PRAGMA reverse_unordered_selects=ON` is a connection-level setting of the
    SQLite library itself: it changes no statement, only the order in which the
    rows of a SELECT without `ORDER BY` come back.  A ranking that is decided by
    an explicit `ORDER BY` or by an explicit tie-break in the caller is
    unaffected; one that leans on the scan order is not.

    Yields the list of databases the pragma was applied to, so a test can assert
    that it really was in force (a connection that was never opened would make
    the comparison vacuous).
    """
    real_connect = sqlite3.connect
    applied: list[str] = []

    def patched_connect(*args: Any, **kwargs: Any) -> Any:
        connection = real_connect(*args, **kwargs)
        try:
            connection.execute("PRAGMA reverse_unordered_selects=ON")
            applied.append(str(args[0]) if args else "")
        except Exception:  # pragma: no cover - a read-only connection still works
            pass
        return connection

    saved: list[tuple[Any, str, Any]] = []
    sqlite3.connect = patched_connect  # type: ignore[assignment]
    for name, module in list(sys.modules.items()):
        if not name.startswith("memfw") or module is None:
            continue
        try:
            if getattr(module, "connect", None) is real_connect:
                saved.append((module, "connect", real_connect))
                setattr(module, "connect", patched_connect)
        except Exception:  # pragma: no cover - defensive
            continue
    try:
        yield applied
    finally:
        sqlite3.connect = real_connect  # type: ignore[assignment]
        for module, attribute, original in saved:
            try:
                setattr(module, attribute, original)
            except Exception:  # pragma: no cover - defensive
                pass


def joint_candidate_predicate(sql: str, method: str) -> bool:
    """The joint candidate query: the one statement that substring-matches the
    short terms and returns the concatenated section text plus its length.

    On the delivered ref this statement has two shapes: when the query also
    carries long terms it asks sections_fts for them as well, when it has short
    terms only it does not.  Both select the concatenated text and its length,
    which the original (off) substring query never does -- that one selects
    "s.id AS id, 0.0 AS score" -- so the predicate stays off the off path.
    A pattern, never the exact SQL text (ASSUMPTION A1).
    """
    low = sql.lower()
    return (
        "instr(" in low
        and "from sections s join notes n" in low
        and "length(s.heading)" in low
    )


def joint_statistics_predicate(sql: str, method: str) -> bool:
    """The corpus statistics of the joint scoring (N and avgdl).

    The only statement of a search that averages a section length.
    """
    low = sql.lower()
    return "avg(" in low and "length(s.heading)" in low


def joint_section_count_predicate(sql: str, method: str) -> bool:
    """The section count the size cap is decided on (before admission)."""
    low = sql.lower()
    return (
        "count(*) from sections s join notes n" in low
        and "avg(" not in low
        and "instr(" not in low
    )


def shadow_only_predicate(instr_count: int) -> Predicate:
    """A predicate for the note-keywords *shadow* query's candidate statement.

    With `MEMFW_NOTE_KEYWORDS=shadow` the product searches the caller's query
    (primary) and the rewritten text (shadow); both can take the joint path and
    both run the same statement shape.  What tells them apart is the number of
    short terms: the candidate statement holds three `instr(` per short term
    (heading, content, title), so a query whose rewrite has one short term fewer
    gives the shadow statement three `instr(` fewer.  `instr_count` is that
    number for the suite's shadow query (README §5.3).
    """

    def predicate(sql: str, method: str) -> bool:
        low = sql.lower()
        return (
            "sections_fts" in low
            and "instr(" in low
            and low.count("instr(") == instr_count
        )

    return predicate


def trigram_predicate(sql: str, method: str) -> bool:
    """Every statement that asks SQLite for the trigram tokenizer."""
    return "trigram" in sql.lower()


@contextlib.contextmanager
def admission_fault() -> Iterator[None]:
    """Make the notes-index admission evaluation raise (ASSUMPTION A2).

    The helper is a `staticmethod` on this ref, so the descriptor is read from
    `__dict__` and restored from it: restoring with `getattr` would turn the
    static method into an instance method and break every later call.
    """
    try:
        from memfw.notes import index as notes_index_module
    except ImportError as exc:
        raise SurfaceMissing(f"此 ref 没有 memfw.notes.index: {exc}") from None
    index_class = getattr(notes_index_module, "NotesIndex", None)
    if index_class is None:
        raise SurfaceMissing("此 ref 没有 memfw.notes.index.NotesIndex")
    attribute = "_admitted_note_ids"
    descriptor = index_class.__dict__.get(attribute)
    if descriptor is None:
        raise SurfaceMissing(
            "此 ref 的 NotesIndex 没有 " + attribute + "：无法注入准入失败"
            "（规格没有点名公开的故障注入入口，见报告 QUESTION）"
        )

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("acceptance test: admission evaluation failed")

    if isinstance(descriptor, staticmethod):
        replacement: Any = staticmethod(boom)
    elif isinstance(descriptor, classmethod):
        replacement = classmethod(boom)
    else:
        replacement = boom
    setattr(index_class, attribute, replacement)
    try:
        yield
    finally:
        setattr(index_class, attribute, descriptor)


# --------------------------------------------------------------------------- #
# A cold process (an admitted-id set never survives one)
# --------------------------------------------------------------------------- #
_FRESH_PROCESS_SCRIPT = """
import json
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])

import _cjk_surface as surface

spec = json.loads(sys.argv[2])
instance = surface.gateway(
    Path(spec["vault"]),
    clearance=spec.get("clearance"),
    fleet_compat=bool(spec.get("fleet_compat")),
    tenant=spec.get("tenant"),
)
call = surface.call_tool(instance, spec["tool"], spec["arguments"])
print(json.dumps({"is_error": call.is_error, "text": call.text}, ensure_ascii=False))
"""


def fresh_process_call(
    vault: Path | str,
    tool: str,
    arguments: dict[str, Any],
    *,
    clearance: str | None = None,
    fleet_compat: bool = False,
    tenant: str | None = None,
    cwd: Path | str | None = None,
) -> ToolCall:
    """The same tool call in a **new process**, i.e. with a cold admission cache.

    The freshness scenarios of the spec compare the answer of the process that
    has already answered once against "the answer of a new process on the
    changed vault"; this is that new process.  It inherits the caller's
    environment (the fake HOME, PYTHONPATH and every product variable the test
    set), so the process is the only difference.
    """
    here = Path(__file__).resolve().parent
    spec = {
        "vault": str(vault),
        "tool": tool,
        "arguments": arguments,
        "clearance": clearance,
        "fleet_compat": fleet_compat,
        "tenant": tenant,
    }
    proc = subprocess.run(
        [sys.executable, "-c", _FRESH_PROCESS_SCRIPT, str(here), json.dumps(spec)],
        capture_output=True,
        text=True,
        env=dict(os.environ),
        cwd=None if cwd is None else str(cwd),
        timeout=600,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"新进程里的 {tool} 退出码 {proc.returncode}\nstderr:\n{proc.stderr[-2000:]}"
        )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    return ToolCall(is_error=bool(payload["is_error"]), text=str(payload["text"]))


# --------------------------------------------------------------------------- #
# The catalog the visibility rule may read
# --------------------------------------------------------------------------- #
def catalog_build(vault: Path, database: Path, *, env: dict[str, str] | None = None) -> None:
    """`memfw catalog build` -- the public command that writes the catalogue."""
    proc = run_cli(
        "catalog",
        "build",
        "--vault",
        str(vault),
        "--database",
        str(database),
        env=env,
        check=False,
    )
    if proc.returncode != 0 or not Path(database).exists():
        raise AssertionError(
            f"memfw catalog build 失败（rc={proc.returncode}）\n"
            f"stdout:\n{proc.stdout[-1500:]}\nstderr:\n{proc.stderr[-1500:]}"
        )
    assert_catalog_schema(Path(database))


def assert_catalog_schema(database: Path) -> None:
    """The catalogue this suite writes tombstones into must have that table."""
    with sqlite_readonly(Path(database)) as connection:
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tombstones'"
        ).fetchone()
    assert row is not None, f"catalog {database} 没有 tombstones 表，无法改变准入结果"
    assert "ref" in str(row[0]), f"tombstones 表的形状与预期不同: {row[0]!r}"


def catalog_tombstone(
    database: Path,
    ref: str,
    *,
    add: bool,
    reason: str = "acceptance-test",
    when: str = "2026-01-01T00:00:00Z",
    wal: bool = False,
) -> "sqlite3.Connection | None":
    """Add or remove one catalogue tombstone.

    The spec's scenario changes the admission result of one memory "通过
    catalog ...（写入落在主库或 -wal）", so the write is an ordinary SQL
    statement against the catalogue the product itself built.

    With `wal=True` the connection is switched to WAL with auto-checkpoint
    disabled and **returned open**: SQLite checkpoints the log into the main
    database when the last connection closes, so a caller that wants the change
    to live only in `-wal` has to keep this handle open until it is done
    measuring, and close it afterwards.
    """
    connection = sqlite3.connect(str(database))
    try:
        if wal:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA wal_autocheckpoint=0")
        if add:
            connection.execute(
                "INSERT OR REPLACE INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
                (ref, reason, when),
            )
        else:
            connection.execute("DELETE FROM tombstones WHERE ref = ?", (ref,))
        connection.commit()
    except BaseException:
        connection.close()
        raise
    if wal:
        return connection
    connection.close()
    return None


# --------------------------------------------------------------------------- #
# Small helpers shared by the tests
# --------------------------------------------------------------------------- #
def normalise_timing(text: str) -> tuple[str, bool]:
    """Replace the only volatile field of a payload, `elapsed_ms`, by 0.

    Returns `(normalised_text, matched)`; `matched` is False when the payload
    carries no timing field at all, so a test can tell "no timing field" from
    "timing field renamed".
    """
    pattern = re.compile(r'("elapsed_ms"\s*:\s*)[-+]?[0-9]*\.?[0-9]+([eE][-+]?[0-9]+)?')
    normalised, count = pattern.subn(r"\g<1>0", text)
    return normalised, count > 0


def normalise_metrics(text: str) -> tuple[str, bool]:
    """Replace the timing fields of `recall_metrics` by 0.

    `memory_search` in `two_stage` mode answers with a `recall_metrics` block
    whose `total_ms` and per-provider `latency_ms` differ between two runs of
    the *same* commit on the same vault; every other byte is stable.  Returns
    `(normalised_text, matched)`.
    """
    pattern = re.compile(
        r'("(?:total_ms|latency_ms)"\s*:\s*)[-+]?[0-9]*\.?[0-9]+([eE][-+]?[0-9]+)?'
    )
    normalised, count = pattern.subn(r"\g<1>0", text)
    return normalised, count > 0


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
