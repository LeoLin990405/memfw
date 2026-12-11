"""CLI, MCP and hook entries report a malformed vault.yaml type like the key's illegal scalar.

Console-script subprocesses (fix-vault-config-type-errors). For each trigger
(``budget_mode: [body]``, ``budget_scope: {a: 1}``, a 400-digit
``knowledge_protection_boost``) every entry prints exactly what it prints for
the control (the same key set to an illegal scalar): same stdout, stderr and
exit code, or the same MCP responses. Before the fix the triggers ended in a
Python traceback (``add``, ``update``, ``conversations list``), raw
``TypeError``/``OverflowError`` text and a JSON-RPC internal error for
``tools/list`` (MCP), or ``internal`` instead of ``vault_unreadable`` (hook,
boost only). ``search``, ``graph health`` and the hook with the two budget
keys already matched their control; they guard that it stays so.

The attachment paths (V-3): an ``attachments_blob_root`` or
``attachments_roots`` directory of the form ``~<unknown user>`` or with a NUL
is answered like the key's relative path. Before the fix ``add`` and
``conversations list`` ended in a traceback, MCP ``tools/list`` failed with a
JSON-RPC internal error, ``memfw-mcp --fleet-compat`` exited at start-up and
the hook reported ``internal``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

NINES_400 = "9" * 400
NOW = "2026-12-10T00:00:00Z"
SEED = "synthetic-seed"
BIN = Path(sys.executable).parent

#: (key, trigger, control): the control is the same key's illegal scalar.
PAIRS = [
    pytest.param("budget_mode", "[body]", "nope", id="budget_mode-list"),
    pytest.param("budget_scope", "{a: 1}", "nope", id="budget_scope-map"),
    pytest.param("knowledge_protection_boost", NINES_400, ".inf", id="boost-400-digits"),
]
#: Python error text that must not reach a user (any Python version).
PYTHON_TEXT = ("Traceback", "unhashable", "int too large", "TypeError", "OverflowError")


@dataclass(frozen=True)
class Run:
    returncode: int
    stdout: bytes
    stderr: bytes
    files: dict[str, str]


def _env(area: Path) -> dict[str, str]:
    home = area / "home"
    env = {
        key: value
        for key, value in os.environ.items()
        if "proxy" not in key.lower() and not key.startswith("MEMFW_")
    }
    env.update(
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / "config"),
            "XDG_DATA_HOME": str(home / "data"),
            "XDG_CACHE_HOME": str(home / "cache"),
            "XDG_STATE_HOME": str(home / "state"),
            "MEMFW_CACHE_DIR": str(home / "memfw-cache"),
            "TMPDIR": str(area / "tmp"),
            "NO_PROXY": "*",
            "NO_COLOR": "1",
            "TERM": "dumb",
            "COLUMNS": "200",
            "PYTHONWARNINGS": "ignore::SyntaxWarning",
            "_TYPER_FORCE_DISABLE_TERMINAL": "1",
        }
    )
    env.pop("FORCE_COLOR", None)
    return env


def _run(
    argv: list[str], area: Path, stdin: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    # A fresh home and temporary directory per run, so no run sees another's
    # caches (jieba caches its dictionary in the temporary directory).
    for scratch in (area / "home", area / "tmp"):
        shutil.rmtree(scratch, ignore_errors=True)
        scratch.mkdir()
    return subprocess.run(
        argv,
        input=stdin,
        cwd=area,
        env=_env(area),
        capture_output=True,
        timeout=120,
        check=False,
    )


def _files(vault: Path) -> dict[str, str]:
    """sha256 of every file under the vault except ``vault.yaml`` (it differs by design)."""

    return {
        path.relative_to(vault).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(vault.rglob("*"))
        if path.is_file() and path.name != "vault.yaml"
    }


def _source_of_truth(files: dict[str, str]) -> dict[str, str]:
    """Memories and the event log (a search also builds rebuildable index files)."""

    return {
        name: digest
        for name, digest in files.items()
        if name.startswith("memories/") or name in {"events.jsonl", "events.state.json"}
    }


#: jieba's progress lines on stderr (they carry a load time and a cache path).
_JIEBA_LOG = (b"Building prefix dict", b"Dumping model", b"Loading model", b"Prefix dict has")


def _without_jieba_log(stderr: bytes) -> bytes:
    lines = stderr.splitlines(keepends=True)
    return b"".join(line for line in lines if not line.startswith(_JIEBA_LOG))


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A synthetic vault: default vault.yaml plus a public and a local-private memory."""

    area = tmp_path_factory.mktemp("vault-config-types")
    vault = area / "template"
    memfw = [str(BIN / "memfw"), "--now", NOW, "--id-seed", SEED]
    steps = [
        [*memfw, "init", str(vault)],
        [*memfw, "add", "--id", "m-pub", "--title", "合成标题甲", "--body", "合成正文甲"]
        + ["--privacy", "public", "--root", str(vault)],
        [*memfw, "add", "--id", "m-priv", "--title", "合成标题丙", "--body", "合成正文丙"]
        + ["--privacy", "local-private", "--root", str(vault)],
    ]
    for argv in steps:
        proc = _run(argv, area)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    return vault


def _pair(
    tmp_path: Path,
    template: Path,
    key: str,
    literals: tuple[str, str],
    entry: Callable[[Path, Path], subprocess.CompletedProcess[bytes]],
) -> tuple[Run, Run]:
    """Run ``entry`` on a fresh copy of the template per literal, at the same vault path."""

    runs = []
    vault = tmp_path / "vault"
    for literal in literals:
        if vault.exists():
            shutil.rmtree(vault)
        shutil.copytree(template, vault)
        config = vault / "vault.yaml"
        # Replace the key's line: the default document already sets the key,
        # and a second line would be a duplicate key (a parse error).
        lines = config.read_text(encoding="utf-8").splitlines(keepends=True)
        kept = "".join(line for line in lines if line.split(":", 1)[0] != key)
        config.write_text(f"{kept}{key}: {literal}\n", encoding="utf-8")
        before = _files(vault)
        proc = entry(vault, tmp_path)
        runs.append(Run(proc.returncode, proc.stdout, proc.stderr, _files(vault)))
        assert _source_of_truth(runs[-1].files) == _source_of_truth(before)
    return runs[0], runs[1]


def _assert_same_as_control(trigger: Run, control: Run) -> None:
    assert trigger.returncode == control.returncode
    assert trigger.stdout == control.stdout
    assert _without_jieba_log(trigger.stderr) == _without_jieba_log(control.stderr)
    # The same derived files (a search builds its index for both).
    assert set(trigger.files) == set(control.files)
    for text in PYTHON_TEXT:
        assert text.encode("utf-8") not in trigger.stdout + trigger.stderr


def _memfw(*args: str) -> Callable[[Path, Path], subprocess.CompletedProcess[bytes]]:
    def entry(vault: Path, area: Path) -> subprocess.CompletedProcess[bytes]:
        argv = [str(BIN / "memfw"), "--now", NOW, "--id-seed", SEED, *args, "--root", str(vault)]
        return _run(argv, area)

    return entry


#: (memfw arguments, the control's exit code, the control names the key on stderr)
CLI_ENTRIES = [
    pytest.param(("add", "--title", "合成标题乙", "--body", "合成正文"), 2, True, id="add"),
    pytest.param(("update", "m-pub", "--title", "合成标题丁"), 2, True, id="update"),
    pytest.param(("conversations", "list"), 2, True, id="conversations-list"),
    # A guard: search answers without validating vault.yaml.
    pytest.param(("search", "合成"), 0, False, id="search"),
]


@pytest.mark.parametrize(("args", "control_exit", "names_key"), CLI_ENTRIES)
@pytest.mark.parametrize(("key", "trigger", "control"), PAIRS)
def test_cli_reports_trigger_like_control(
    tmp_path: Path,
    template: Path,
    key: str,
    trigger: str,
    control: str,
    args: tuple[str, ...],
    control_exit: int,
    names_key: bool,
) -> None:
    got, expected = _pair(tmp_path, template, key, (trigger, control), _memfw(*args))

    _assert_same_as_control(got, expected)
    # The control is the command's own error naming the key, not a crash.
    assert expected.returncode == control_exit
    assert (key.encode("utf-8") in expected.stderr) is names_key


@pytest.mark.parametrize(("key", "trigger", "control"), PAIRS)
def test_hook_session_start_reports_trigger_like_control(
    tmp_path: Path, template: Path, key: str, trigger: str, control: str
) -> None:
    def entry(vault: Path, area: Path) -> subprocess.CompletedProcess[bytes]:
        argv = [str(BIN / "memfw"), "hook", "session-start", "--root", str(vault)]
        return _run([*argv, "--agent", "claude"], area)

    got, expected = _pair(tmp_path, template, key, (trigger, control), entry)

    _assert_same_as_control(got, expected)
    assert expected.stderr == b"memfw-hook: degraded vault_unreadable\n"


def _mcp(fleet: bool) -> Callable[[Path, Path], subprocess.CompletedProcess[bytes]]:
    def entry(vault: Path, area: Path) -> subprocess.CompletedProcess[bytes]:
        argv = [str(BIN / "memfw-mcp"), "--root", str(vault)]
        if fleet:
            argv.append("--fleet-compat")
        requests = [
            {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "synthetic"}}},
            {"id": 2, "method": "tools/list"},
            {
                "id": 3,
                "method": "tools/call",
                "params": {"name": "memory_search", "arguments": {"query": "合成"}},
            },
        ]
        stdin = "".join(json.dumps({"jsonrpc": "2.0", **row}) + "\n" for row in requests)
        return _run(argv, area, stdin.encode("utf-8"))

    return entry


@pytest.mark.parametrize("fleet", [False, True], ids=["native", "fleet-compat"])
@pytest.mark.parametrize(("key", "trigger", "control"), PAIRS)
def test_mcp_memory_search_reports_trigger_like_control(
    tmp_path: Path, template: Path, key: str, trigger: str, control: str, fleet: bool
) -> None:
    got, expected = _pair(tmp_path, template, key, (trigger, control), _mcp(fleet))

    _assert_same_as_control(got, expected)
    responses = {row["id"]: row for row in map(json.loads, got.stdout.splitlines())}
    # The tool list is served (before the fix: JSON-RPC internal error, id null).
    assert set(responses) == {1, 2, 3}
    assert "error" not in responses[2]
    assert "memory_search" in {tool["name"] for tool in responses[2]["result"]["tools"]}
    assert "error" not in responses[3]


@pytest.mark.parametrize(("key", "trigger", "control"), PAIRS)
def test_graph_health_keeps_its_fixed_error(
    tmp_path: Path, template: Path, key: str, trigger: str, control: str
) -> None:
    def entry(vault: Path, area: Path) -> subprocess.CompletedProcess[bytes]:
        return _run([str(BIN / "memfw"), "graph", "health", "--json", "--root", str(vault)], area)

    got, expected = _pair(tmp_path, template, key, (trigger, control), entry)

    _assert_same_as_control(got, expected)
    assert got.returncode == 2
    assert got.stdout == b""
    assert got.stderr == b"error: graph_health_failed\n"


# --- attachment paths that cannot be expanded or resolved (V-3) -------------------

ROOTS_LINE = "attachments_roots: {kh: /synthetic-root}"
BLOB_CONTROL = "attachments_blob_root: relative/blobs"
ROOT_CONTROL = "attachments_roots: {kh: relative/root}"
#: (trigger lines, control lines, the key the error names), appended to the
#: default vault.yaml (it sets no attachment key). The control is the key's
#: relative path, already refused. ``~memfw-blobs`` is ``~/memfw-blobs``
#: without its slash: a user that does not exist.
PATH_PAIRS = [
    pytest.param(
        ("attachments_blob_root: ~memfw-blobs",),
        (BLOB_CONTROL,),
        "attachments_blob_root",
        id="blob_root-unknown-user",
    ),
    pytest.param(
        ('attachments_blob_root: "/synthetic\\0blobs"', ROOTS_LINE),
        (BLOB_CONTROL, ROOTS_LINE),
        "attachments_blob_root",
        id="blob_root-nul-with-roots",
    ),
    pytest.param(
        ("attachments_roots: {kh: ~memfw-root}",),
        (ROOT_CONTROL,),
        "attachments_roots.kh",
        id="root-unknown-user",
    ),
    pytest.param(
        ('attachments_roots: {kh: "/synthetic\\0root"}',),
        (ROOT_CONTROL,),
        "attachments_roots.kh",
        id="root-nul",
    ),
]
#: Python error text of these paths (any Python version) that must not reach a user.
PATH_TEXT = (
    "RuntimeError",
    "ValueError",
    "Could not determine home directory",
    "embedded null",
    "Exceeds the limit",
)


def _pair_lines(
    tmp_path: Path,
    template: Path,
    documents: tuple[tuple[str, ...], tuple[str, ...]],
    entry: Callable[[Path, Path], subprocess.CompletedProcess[bytes]],
) -> tuple[Run, Run]:
    """Run ``entry`` per document (lines appended to the template's vault.yaml), same path."""

    runs = []
    vault = tmp_path / "vault"
    for lines in documents:
        if vault.exists():
            shutil.rmtree(vault)
        shutil.copytree(template, vault)
        with (vault / "vault.yaml").open("a", encoding="utf-8") as handle:
            handle.write("".join(f"{line}\n" for line in lines))
        before = _files(vault)
        proc = entry(vault, tmp_path)
        runs.append(Run(proc.returncode, proc.stdout, proc.stderr, _files(vault)))
        assert _source_of_truth(runs[-1].files) == _source_of_truth(before)
    return runs[0], runs[1]


def _assert_path_trigger_like_control(trigger: Run, control: Run) -> None:
    _assert_same_as_control(trigger, control)
    for text in PATH_TEXT:
        assert text.encode("utf-8") not in trigger.stdout + trigger.stderr


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(("add", "--title", "合成标题乙", "--body", "合成正文"), id="add"),
        pytest.param(("conversations", "list"), id="conversations-list"),
    ],
)
@pytest.mark.parametrize(("trigger", "control", "key"), PATH_PAIRS)
def test_cli_reports_path_trigger_like_control(
    tmp_path: Path,
    template: Path,
    trigger: tuple[str, ...],
    control: tuple[str, ...],
    key: str,
    args: tuple[str, ...],
) -> None:
    got, expected = _pair_lines(tmp_path, template, (trigger, control), _memfw(*args))

    _assert_path_trigger_like_control(got, expected)
    # The control is the command's usage error naming the key, not a crash.
    assert expected.returncode == 2
    assert f"{key} must be an absolute or ~-prefixed path".encode() in expected.stderr


@pytest.mark.parametrize(("trigger", "control", "key"), PATH_PAIRS)
def test_hook_session_start_reports_path_trigger_like_control(
    tmp_path: Path, template: Path, trigger: tuple[str, ...], control: tuple[str, ...], key: str
) -> None:
    def entry(vault: Path, area: Path) -> subprocess.CompletedProcess[bytes]:
        argv = [str(BIN / "memfw"), "hook", "session-start", "--root", str(vault)]
        return _run([*argv, "--agent", "claude"], area)

    got, expected = _pair_lines(tmp_path, template, (trigger, control), entry)

    _assert_path_trigger_like_control(got, expected)
    assert expected.stderr == b"memfw-hook: degraded vault_unreadable\n"


@pytest.mark.parametrize("fleet", [False, True], ids=["native", "fleet-compat"])
@pytest.mark.parametrize(("trigger", "control", "key"), PATH_PAIRS)
def test_mcp_serves_path_trigger_like_control(
    tmp_path: Path,
    template: Path,
    trigger: tuple[str, ...],
    control: tuple[str, ...],
    key: str,
    fleet: bool,
) -> None:
    got, expected = _pair_lines(tmp_path, template, (trigger, control), _mcp(fleet))

    _assert_path_trigger_like_control(got, expected)
    # The server starts and answers every request: before the fix the
    # --fleet-compat server exited at start-up without a response, and native
    # tools/list was a JSON-RPC internal error (id null).
    assert got.returncode == 0
    responses = {row["id"]: row for row in map(json.loads, got.stdout.splitlines())}
    assert set(responses) == {1, 2, 3}
    assert "error" not in responses[2]
    assert "memory_search" in {tool["name"] for tool in responses[2]["result"]["tools"]}
    assert "error" not in responses[3]


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(("add", "--title", "合成标题乙", "--body", "合成正文"), id="add"),
        pytest.param(("conversations", "list"), id="conversations-list"),
    ],
)
def test_cli_reports_root_name_too_long_to_print(
    tmp_path: Path, template: Path, args: tuple[str, ...]
) -> None:
    # A hexadecimal root name past Python's limit for decimal text: its repr
    # raised ValueError (traceback, exit 1). It is now the root-name error, as
    # for any other invalid name, with the name shown in hexadecimal.
    limit = sys.get_int_max_str_digits()
    if limit == 0:
        pytest.skip("integer string conversion is unlimited in this interpreter")
    digits = "f" * (limit + 1)
    trigger = ("attachments_roots:", f"  ? 0x{digits}", "  : /synthetic-root")
    control = ("attachments_roots: {Bad: /synthetic-root}",)

    got, expected = _pair_lines(tmp_path, template, (trigger, control), _memfw(*args))

    assert expected.returncode == got.returncode == 2
    assert got.stdout == expected.stdout
    assert b"attachments_roots: root name 'Bad' must match" in expected.stderr
    # The name is long: ``add``'s error box wraps it onto lines of its own and
    # ``conversations list`` shortens its one-line error.
    assert b"attachments_roots: root name" in got.stderr
    assert b"0xffff" in got.stderr
    for text in PATH_TEXT + PYTHON_TEXT:
        assert text.encode("utf-8") not in got.stdout + got.stderr
