"""Shared black-box fixtures for the privacy / tenant probes.

The suite is deliberately independent of the memfw implementation.  It only
uses the public command line (``memfw``), the public MCP server
(``memfw-mcp``) and the public Python modules that the contracts name
(``memfw_catalog_contract`` and ``memfw.projection``).  No source file of the
target is imported or read.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml
from _cases import ABSENT, BODY_TOKEN, CASES

_ENV_BIN = os.environ.get("MEMFW_BIN")
if _ENV_BIN:
    BIN = Path(_ENV_BIN)
    _DEFAULT_MCP = BIN.parent / "memfw-mcp"
else:
    BIN = Path(sys.executable).with_name("memfw")
    _DEFAULT_MCP = Path(sys.executable).with_name("memfw-mcp")
MCP_BIN = Path(os.environ.get("MEMFW_MCP_BIN", str(_DEFAULT_MCP)))

# ---------------------------------------------------------------------------
# Process helpers
# ---------------------------------------------------------------------------


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    # Local-only probes: no egress, no proxy surprises.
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
    env.pop("MEMFW_MCP_CLEARANCE", None)
    env.pop("MEMFW_CATALOG_ADMIT_QMD", None)
    env.pop("MEMFW_CATALOG_DB", None)
    if extra:
        env.update(extra)
    return env


def run_cli(
    *args: object,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run the public ``memfw`` CLI and return its completed process."""
    cmd = [str(BIN), *(str(a) for a in args)]
    proc = subprocess.run(
        cmd,
        input=stdin,
        text=True,
        capture_output=True,
        env=_clean_env(env),
        timeout=180,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"memfw {' '.join(map(str, args))} exited {proc.returncode}\n"
            f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-4000:]}"
        )
    return proc


def json_line(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    """Parse the single JSON object line a CLI read command prints."""
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError(f"no JSON line in stdout:\n{proc.stdout[-4000:]}")


# ---------------------------------------------------------------------------
# Vault fixture
# ---------------------------------------------------------------------------


def _frontmatter(mid: str, case: dict[str, Any]) -> str:
    doc: dict[str, Any] = {
        "id": mid,
        "title": mid,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "layer": "current",
        "tier": "hot",
        "source": "manual",
        "provenance": "human-authored",
        "anchor": None,
        "tags": [f"fleet_path:memories/{mid}.md", *case.get("tags", ())],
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
    privacy = case.get("privacy", ABSENT)
    if privacy is not ABSENT:
        doc["privacy"] = privacy
    sensitivity = case.get("sensitivity", ABSENT)
    if sensitivity is not ABSENT:
        doc["sensitivity"] = sensitivity
    if "tenant" in case:
        doc["tenant"] = case["tenant"]
    return "---\n" + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True) + "---\n\n"


def write_memories(root: Path) -> None:
    for mid, case in CASES.items():
        body = f"{_frontmatter(mid, case)}{BODY_TOKEN}-{mid}\n"
        (root / "memories" / f"{mid}.md").write_text(body, encoding="utf-8")


def _meta_item(mid: str, *, privacy: Any = ABSENT, tenant: str = "") -> dict[str, Any]:
    item: dict[str, Any] = {
        "path": f"memories/{mid}.md",
        "status": "unconfirmed",
        "lifecycle": "active",
        "tenant": tenant,
        "updated_at": "2026-01-01T00:00:00Z",
    }
    if privacy is not ABSENT:
        item["privacy"] = privacy
    return item


def write_meta_index(path: Path, *, privacy: Any = ABSENT) -> None:
    """Write a lifecycle source covering every fixture memory."""
    items = [
        _meta_item(mid, privacy=privacy, tenant=CASES[mid].get("tenant", ""))
        for mid in CASES
    ]
    path.write_text(
        json.dumps(
            {
                "generated_at": "2026-01-02T00:00:00Z",
                "root": "privacy-probe-vault",
                "stats": {},
                "items": items,
            },
            indent=1,
        ),
        encoding="utf-8",
    )


@pytest.fixture(scope="session")
def vault(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A synthetic vault with every privacy/sensitivity/tenant fixture case."""
    root = tmp_path_factory.mktemp("privacy-probe") / "vault"
    run_cli("init", root)
    write_memories(root)
    # MCP search reads the rebuildable FTS index; building it here keeps every
    # probe on the same public artefact.
    run_cli("index", "rebuild", "-r", root)
    return root


@pytest.fixture(scope="session")
def meta_qmd(vault: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Lifecycle source with no privacy opinion (vault metadata must decide)."""
    path = tmp_path_factory.mktemp("privacy-probe-meta") / "meta-qmd.json"
    write_meta_index(path)
    return path


@pytest.fixture(scope="session")
def meta_resolve(vault: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Lifecycle source whose privacy says public; the vault says otherwise."""
    path = tmp_path_factory.mktemp("privacy-probe-meta") / "meta-resolve.json"
    write_meta_index(path, privacy="public")
    return path


# ---------------------------------------------------------------------------
# MCP client
# ---------------------------------------------------------------------------


class McpSession:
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
                    raise AssertionError(f"MCP error: {message['error']}")
                return message["result"]


@contextmanager
def mcp_session(vault: Path, clearance: str | None) -> Iterator[McpSession]:
    env = _clean_env()
    if clearance is not None:
        env["MEMFW_MCP_CLEARANCE"] = clearance
    proc = subprocess.Popen(
        [str(MCP_BIN), "--root", str(vault)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=env,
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
                    "clientInfo": {"name": "privacy-probe", "version": "1"},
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
        proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            pass


def mcp_search_ids(
    vault: Path, clearance: str | None, *, mode: str = "fts"
) -> set[str]:
    """Ids returned by the public MCP ``memory_search`` tool."""
    with mcp_session(vault, clearance) as session:
        result = session.call(
            "memory_search",
            {"query": BODY_TOKEN, "limit": 100, "mode": mode},
        )
    text = next(
        (item["text"] for item in result.get("content", []) if item.get("type") == "text"),
        None,
    )
    if text is None:
        raise AssertionError(f"memory_search returned no text content: {result!r}")
    payload = json.loads(text)
    return {hit["id"] for hit in payload.get("results", [])}


# ---------------------------------------------------------------------------
# CLI projection helpers
# ---------------------------------------------------------------------------


def obsidian_ids(vault: Path, out: Path, clearance: str) -> set[str]:
    run_cli("project", "obsidian", "-r", vault, "--out", out, "--clearance", clearance)
    memories = out / "memories"
    return {path.stem for path in memories.glob("*.md")}


def okf_ids(vault: Path, out: Path, clearance: str) -> set[str]:
    run_cli("okf", "export", out, "-r", vault, "--clearance", clearance)
    ignored = {"index", "log"}
    return {path.stem for path in out.glob("*.md") if path.stem not in ignored}


def qmd_export(vault: Path, out: Path, meta: Path, tmp: Path) -> dict[str, str]:
    """Run the opt-in QMD projection and return id -> projected Markdown."""
    policy = tmp / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "projection_policy_version": 1,
                "skip_privacy": [],
            }
        ),
        encoding="utf-8",
    )
    run_cli(
        "projection",
        "export",
        "-r",
        vault,
        "--out",
        out,
        "--lifecycle-source",
        meta,
        "--policy",
        policy,
        env={"MEMFW_CATALOG_ADMIT_QMD": "1"},
    )
    files = list(out.glob("tree-*/files/memories/*.md"))
    if not files:
        raise AssertionError(f"projection export produced no memory files under {out}")
    return {path.stem: path.read_text(encoding="utf-8") for path in files}


def resolve_payload(vault: Path, meta: Path, ids: list[str]) -> dict[str, Any]:
    proc = run_cli(
        "resolve",
        "-r",
        vault,
        "--ids-stdin",
        "--lifecycle-source",
        meta,
        "--max-lines",
        "200",
        stdin="\n".join(ids) + "\n",
    )
    return json_line(proc)


def body_ids(documents: list[dict[str, Any]]) -> set[str]:
    return {doc["id"] for doc in documents if doc.get("body")}
