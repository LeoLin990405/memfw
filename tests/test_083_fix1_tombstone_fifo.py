"""0.8.3-a fix round 1, M-a (slice A audit #3 M-1): a FIFO sidecar never hangs a write.

``.memfw/content-tombstones.jsonl`` that is a FIFO, or a symlink to one, used to
block the sidecar read forever (``add --apply`` and MCP ``memory_remember``,
native and Fleet): opening a FIFO for reading waits for a writer. A plain FIFO
also blocked the append pre-check of ``delete --apply``; a symlink to a FIFO
never did there (``O_NOFOLLOW`` refuses it), so that case is a guard. Every
entry point must return promptly and refuse with the existing
unreadable-tombstone semantics.

Each entry point runs in a child process with a timeout: a hang is a failure,
never a stuck test run.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from memfw.core.content_tombstone import SIDECAR_DIR, SIDECAR_NAME
from memfw.core.repository import Repository

pytestmark = pytest.mark.skipif(
    not hasattr(os, "mkfifo") or sys.platform == "win32", reason="needs POSIX FIFOs"
)

BODY = "Synthetic fifo body alpha: the uploader retry budget was never armed."
OTHER = "Synthetic fifo body beta: a different sentence about an unused cache key."
#: Generous for a loaded machine; the defect is an unbounded hang.
_TIMEOUT = 30.0
_PROXY_VARS = ("http_proxy", "https_proxy", "all_proxy")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    return path


def _vault(tmp_path: Path) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Synthetic", BODY, memory_id="live1", privacy="public")
    return repository


def _fifo_sidecar(repository: Repository, tmp_path: Path, kind: str) -> None:
    directory = repository.root / SIDECAR_DIR
    directory.mkdir(exist_ok=True)
    sidecar = directory / SIDECAR_NAME
    if kind == "fifo":
        os.mkfifo(sidecar)
    else:
        target = tmp_path / "outside.fifo"
        os.mkfifo(target)
        sidecar.symlink_to(target)


def _memfw(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("MEMFW_") and k.lower() not in _PROXY_VARS
    }
    env["HOME"] = str(home)
    binary = Path(sys.executable).with_name("memfw")
    try:
        return subprocess.run(
            [str(binary), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"memfw {args[0]} hung on a FIFO tombstone sidecar (> {_TIMEOUT:.0f} s)")


def _no_pending(repository: Repository) -> None:
    assert not (repository.root / ".pending.json").exists()
    assert not (repository.root / ".event-append.pending.json").exists()


@pytest.mark.parametrize("kind", ["fifo", "symlink-to-fifo"])
def test_add_apply_refuses_a_fifo_sidecar_as_unreadable(
    tmp_path: Path, home: Path, kind: str
) -> None:
    repository = _vault(tmp_path)
    _fifo_sidecar(repository, tmp_path, kind)
    events_before = repository.events_path.read_bytes()
    memories_before = sorted(path.name for path in repository.memories_dir.glob("*.md"))

    refused = _memfw(
        home,
        "add",
        "--apply",
        "--root",
        str(repository.root),
        "--title",
        "Blocked",
        "--body",
        OTHER,
    )

    assert refused.returncode == 1, (refused.stdout, refused.stderr)
    assert json.loads(refused.stdout) == {
        "error": "tombstone_unreadable",
        "status": "tombstone_unreadable",
    }
    assert OTHER not in refused.stdout + refused.stderr
    assert "Traceback" not in refused.stderr
    assert repository.events_path.read_bytes() == events_before
    assert sorted(path.name for path in repository.memories_dir.glob("*.md")) == memories_before
    _no_pending(repository)


@pytest.mark.parametrize(
    "kind",
    [
        "fifo",
        # Guard, not red->green: the append pre-check opens with O_NOFOLLOW,
        # which already refused a symlinked sidecar before M-a.
        pytest.param("symlink-to-fifo", id="symlink-to-fifo-guard"),
    ],
)
def test_delete_apply_refuses_a_fifo_sidecar_as_unreadable(
    tmp_path: Path, home: Path, kind: str
) -> None:
    repository = _vault(tmp_path)
    _fifo_sidecar(repository, tmp_path, kind)
    events_before = repository.events_path.read_bytes()
    live = repository.memories_dir / "live1.md"
    live_before = live.read_bytes()

    deleted = _memfw(home, "delete", "live1", "--apply", "--root", str(repository.root))

    assert deleted.returncode != 0, (deleted.stdout, deleted.stderr)
    assert "tombstone_unreadable" in deleted.stdout + deleted.stderr
    assert "Deleted" not in deleted.stdout
    assert "Traceback" not in deleted.stderr
    assert repository.events_path.read_bytes() == events_before
    assert live.read_bytes() == live_before
    _no_pending(repository)


#: One MCP ``memory_remember`` call in a fresh process (argv: vault, mode, content).
_MCP_CHILD = """
import json
import sys
from pathlib import Path

from memfw.mcp.server import Gateway

gateway = Gateway(Path(sys.argv[1]), fleet_compat=sys.argv[2] == "fleet")
requests = (
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"}}},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
        "name": "memory_remember",
        "arguments": {"content": sys.argv[3], "title": "Blocked"}}},
)
for request in requests:
    reply = gateway.handle(request)
    if reply is not None:
        print(json.dumps(reply), flush=True)
"""


def _candidate_files(repository: Repository) -> list[str]:
    base = repository.root / "_candidates"
    return sorted(str(path.relative_to(base)) for path in base.rglob("*") if path.is_file())


@pytest.mark.parametrize("mode", ["native", "fleet"])
@pytest.mark.parametrize("kind", ["fifo", "symlink-to-fifo"])
def test_mcp_memory_remember_refuses_a_fifo_sidecar_as_unreadable(
    tmp_path: Path, home: Path, kind: str, mode: str
) -> None:
    repository = _vault(tmp_path)
    _fifo_sidecar(repository, tmp_path, kind)
    events_before = repository.events_path.read_bytes()
    candidates_before = _candidate_files(repository)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("MEMFW_") and k.lower() not in _PROXY_VARS
    }
    env["HOME"] = str(home)

    try:
        child = subprocess.run(
            [sys.executable, "-c", _MCP_CHILD, str(repository.root), mode, OTHER],
            env=env,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"MCP memory_remember ({mode}) hung on a FIFO sidecar (> {_TIMEOUT:.0f} s)")

    assert child.returncode == 0, child.stderr[-2000:]
    replies = [json.loads(line) for line in child.stdout.splitlines() if line.startswith("{")]
    (reply,) = [item for item in replies if item.get("id") == 2]
    assert reply["result"]["isError"] is True
    assert reply["result"]["content"] == [{"type": "text", "text": "tombstone_unreadable"}]
    assert OTHER not in child.stdout + child.stderr
    assert repository.events_path.read_bytes() == events_before
    assert _candidate_files(repository) == candidates_before
