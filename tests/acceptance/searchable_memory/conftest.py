"""Shared fixtures for the searchable-memory acceptance suite.

Subject under test
------------------
The change-event separation of the memfw recall line: the public
``memfw.searchable`` predicate and accounting helpers, plus the projections
the contract names (``memfw search``, ``memfw recall``, the MCP
``memory_search`` route, the ``memfw status`` report).

Normative document
------------------
``/Users/leo/conductor-wt/inbox/contracts/searchable-memory-v1.md`` -- only
its clauses are used here; the implementation is never read.

Everything is synthetic
-----------------------
The vault is written from scratch in a temporary directory: three memories,
two change events, two near misses and one private change event -- exactly
the shape of contract section 6.  No real vault, note tree, conversation
store or private evaluation set is read, and nothing leaves the machine.

Two helpers live here because more than one test file needs them:

* :func:`synthetic_vault` -- a throwaway vault holding the eight documents;
* :func:`run_cli` -- runs the ``memfw`` command line of the ref under test.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator, NamedTuple

import pytest

#: The term every document carries, so one query reaches all of them.
TERM = "zephyr"

#: The change-event tag prefix from contract section 1.
TAG_PREFIX = "fleet_path:feedback-change-event-"

#: The private change event of contract section 6.
PRIVATE_EVENT_ID = "evt-private"

#: The three ordinary memories of contract section 6.
MEMORY_IDS: tuple[str, ...] = ("mem-1", "mem-2", "mem-3")

#: The two change events of contract section 6.
EVENT_IDS: tuple[str, ...] = ("evt-1", "evt-2")

#: The two near misses of contract section 6 -- a title-only lookalike and a
#: tag that merely contains the prefix.
NEAR_MISS_IDS: tuple[str, ...] = ("near-1", "near-2")

#: Every document of the synthetic vault.
ALL_IDS: tuple[str, ...] = MEMORY_IDS + EVENT_IDS + NEAR_MISS_IDS + (PRIVATE_EVENT_ID,)

#: The counts contract section 6 expects: three memories plus two near
#: misses count as memories, the two change events plus the private one
#: count as change events, and all eight documents are considered.
EXPECTED_MEMORY_DOCUMENTS = 5
EXPECTED_CHANGE_EVENT_DOCUMENTS = 3
EXPECTED_VAULT_DOCUMENTS = 8

#: A fixed instant, so nothing depends on the wall clock.
NOW_ISO = "2026-11-24T12:00:00.000000Z"

#: The minimum vault configuration the projection needs.
VAULT_YAML = """schema_version: 1
content_format: markdown-frontmatter
default_layer: current
default_tier: hot
permissions: propose_then_confirm
history_keep: 2
archive_keep_history: 1
log_keep_recent: 100
budget_level: 10MB
budget_mode: body
budget_scope: hot
anchor_always_hot: true
keyness_enabled: false
keyness_window: 20
keyness_top_k: 5
knowledge_protection_boost: 1.0
auto_enforce_on_write: false
"""


class CliResult(NamedTuple):
    """The outcome of one ``memfw`` command line run."""

    returncode: int
    stdout: str
    stderr: str

    @property
    def json(self) -> Any:
        """Parse the standard output as JSON."""
        try:
            return json.loads(self.stdout)
        except ValueError as exc:  # pragma: no cover - only on a broken run
            raise AssertionError(
                f"命令输出不是 JSON: {self.stdout!r} / stderr={self.stderr!r}"
            ) from exc


def memfw_binary() -> str:
    """Return the ``memfw`` executable of the ref under test.

    The shared runner exports ``MEMFW_BIN``; when the suite is run directly
    the command is looked up on ``PATH``.
    """
    candidate = os.environ.get("MEMFW_BIN")
    if candidate and Path(candidate).exists():
        return candidate
    found = shutil.which("memfw")
    if found:
        return found
    pytest.skip("找不到 memfw 可执行文件（设置 MEMFW_BIN 或把 memfw 放进 PATH）")


def run_cli(*args: str) -> CliResult:
    """Run ``memfw`` with ``args`` and return its outcome."""
    completed = subprocess.run(
        [memfw_binary(), *args],
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )
    return CliResult(completed.returncode, completed.stdout, completed.stderr)


def write_document(
    vault: Path,
    memory_id: str,
    title: str,
    body: str,
    tags: list[str] | None = None,
    privacy: str = "public",
) -> Path:
    """Write one synthetic memory file into ``vault`` and return its path.

    The frontmatter carries every field the projection reads.  The tag list
    uses the YAML block form on purpose: the inline flow form is what made the
    bm25s adapter treat a tagged document as unreadable.
    """
    lines = [
        "---",
        f"id: {memory_id}",
        f"title: {title}",
        f"created_at: '{NOW_ISO}'",
        f"updated_at: '{NOW_ISO}'",
        "layer: current",
        "tier: hot",
        "source: manual",
        "provenance: human-authored",
        "anchor: null",
    ]
    if tags:
        lines.append("tags:")
        lines.extend(f"- {tag}" for tag in tags)
    else:
        lines.append("tags: []")
    lines.extend(
        [
            "version: 1",
            "summary: ''",
            "is_stub: false",
            "archive_ref: null",
            "archived_hash: null",
            "strength: 0.5",
            "reference_count: 0",
            "last_access_interval_days: null",
            "manually_marked: false",
            "group_key: null",
            f"recorded_at: '{NOW_ISO}'",
            f"privacy: {privacy}",
            "---",
            "",
            body,
        ]
    )
    path = vault / "memories" / f"{memory_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def synthetic_vault(tmp_path: Path) -> Path:
    """A throwaway vault holding the eight documents of contract section 6.

    * three memories with no change-event tag;
    * two change events, tagged ``fleet_path:feedback-change-event-...``;
    * one near miss whose *title* looks like a change event but which has no
      tag at all;
    * one near miss whose tag merely *contains* the prefix mid-string;
    * one private change event -- tagged as a change event *and* marked
      private.
    """
    vault = tmp_path / "vault"
    (vault / "memories").mkdir(parents=True, exist_ok=True)
    (vault / "vault.yaml").write_text(VAULT_YAML, encoding="utf-8")

    write_document(vault, "mem-1", "Memory one", f"{TERM} alpha plain memory one")
    write_document(vault, "mem-2", "Memory two", f"{TERM} bravo plain memory two")
    write_document(vault, "mem-3", "Memory three", f"{TERM} charlie plain memory three")
    write_document(
        vault,
        "evt-1",
        "Change event one",
        f"{TERM} delta change event one",
        [f"{TAG_PREFIX}20261124-1"],
    )
    write_document(
        vault,
        "evt-2",
        "Change event two",
        f"{TERM} echo change event two",
        [f"{TAG_PREFIX}20261124-2"],
    )
    write_document(
        vault,
        "near-1",
        "Fleet change event x",
        f"{TERM} foxtrot near miss title only",
        [],
    )
    write_document(
        vault,
        "near-2",
        "Near miss two",
        f"{TERM} golf near miss mid string tag",
        ["note:fleet_path:feedback-change-event-x"],
    )
    write_document(
        vault,
        PRIVATE_EVENT_ID,
        "Private change event",
        f"{TERM} hotel private change event",
        [f"{TAG_PREFIX}20261124-3", "sensitivity:private"],
        privacy="local-private",
    )
    return vault


@pytest.fixture
def memory_bytes(synthetic_vault: Path) -> dict[str, bytes]:
    """The bytes of every memory file, keyed by memory id."""
    return {
        path.stem: path.read_bytes()
        for path in sorted((synthetic_vault / "memories").glob("*.md"))
    }


def search_json(vault: Path, *flags: str) -> CliResult:
    """Run ``memfw search`` over ``vault`` and return the CLI outcome."""
    return run_cli("search", TERM, "--root", str(vault), "--json", *flags)


def recall_json(vault: Path, *flags: str) -> CliResult:
    """Run ``memfw recall`` over ``vault`` and return the CLI outcome."""
    return run_cli("recall", TERM, "--root", str(vault), "--json", *flags)


def status_json(vault: Path) -> CliResult:
    """Run ``memfw status`` over ``vault`` and return the CLI outcome."""
    return run_cli("status", "--root", str(vault), "--json")


def result_ids(payload: Any) -> list[str]:
    """The ids of the ``results`` list of a search or recall payload."""
    rows = payload.get("results") or []
    return [str(row.get("id")) for row in rows]


def event_ids(payload: Any) -> list[str]:
    """The ids of the ``events`` list of a search or recall payload."""
    rows = payload.get("events") or []
    return [str(row.get("id")) for row in rows]


def mcp_tool_call(vault: Path, tool: str, arguments: dict[str, Any]) -> Any:
    """Call one MCP tool through ``Gateway.handle()`` and return its payload.

    The gateway answers on standard output; the envelope's ``content[0].text``
    holds the JSON payload of the tool.
    """
    from memfw.mcp.server import Gateway

    gateway = Gateway(str(vault), clearance="public")
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        gateway.handle(message)
    output = buffer.getvalue().strip()
    assert output, f"网关没有回应 {tool}"
    envelope: Any = None
    for line in reversed(output.splitlines()):
        try:
            envelope = json.loads(line)
            break
        except ValueError:
            continue
    assert envelope is not None, f"网关回应不是 JSON: {output!r}"
    return json.loads(envelope["result"]["content"][0]["text"])


def require_module(dotted: str) -> Any:
    """Import ``dotted`` inside a test body, failing cleanly when absent.

    The baseline ref has no ``memfw.searchable`` at all.  Importing it in the
    test body keeps the baseline run a clean set of failures instead of a
    collection error.
    """
    import importlib

    try:
        return importlib.import_module(dotted)
    except ModuleNotFoundError as exc:
        pytest.fail(f"本 ref 没有该模块: {dotted} ({exc})")


def memory_document(memory_id: str, tags: list[str]) -> Any:
    """Build a public ``MemoryDocument`` for the predicate tests."""
    import datetime

    from memfw.projection import MemoryDocument

    now = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
    return MemoryDocument(
        id=memory_id,
        title=f"合成文档 {memory_id}",
        tags=list(tags),
        created_at=now,
        updated_at=now,
        body=f"{TERM} body of {memory_id}",
    )


def python_version() -> tuple[int, int]:
    """The running interpreter's version, for the report."""
    return sys.version_info[:2]
