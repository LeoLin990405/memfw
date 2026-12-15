"""Black-box helpers for the fleet_recall_labels_followups acceptance suite.

Nothing here imports a memfw module or reads a memfw source file.  Every
observation goes through public entry points only:

* the ``memfw`` command line (``memfw init``, ``memfw index rebuild``,
  ``memfw show``),
* the ``memfw-mcp`` stdio JSON-RPC server (``--fleet-compat`` for the Fleet
  compatible ``recall`` / ``memory_status``, no flag for the native
  ``memory_search`` / ``memory_get``),
* ``vault.yaml`` and the vault's files on disk.

The one exception the spec allows (tasks T1) is the in-process replacement of
the public repository entry ``Repository.get`` for the M5 scenario; that lives
in ``_g5f_patched_mcp.py`` and is started as its own server process.

All data is synthetic, every vault lives under pytest's ``tmp_path`` and every
child process runs with a throwaway HOME and MEMFW_CACHE_DIR inside it, so the
real per-user memfw data directory is never read or written.  Every inherited
``MEMFW_*`` and proxy variable is dropped before a child starts; nothing goes
to the network.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import select
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

#: The directory this suite lives in (put on the child PYTHONPATH so the
#: patched server module can be started from it).
SUITE_DIR = Path(__file__).resolve().parent

#: The query token the rows that must come back carry in their body.
TOKEN = "quokkaplan"

#: The synthetic concepts (the spec's ``c-topic`` plus an unrelated one).
CONCEPT = "concept:c-topic"
OTHER_CONCEPT = "concept:c-other"

#: Two megabytes, the Fleet row admission limit the spec names.
TWO_MB = 2 * 1024 * 1024

#: Frontmatter every fixture memory carries.  Only synthetic values.
BASE_FRONTMATTER: dict[str, Any] = {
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


# ---------------------------------------------------------------------------
# Binaries and child environments
# ---------------------------------------------------------------------------


def memfw_bin() -> Path:
    """The public memfw CLI of the ref under test."""
    value = os.environ.get("MEMFW_BIN")
    if value:
        return Path(value)
    return Path(sys.executable).with_name("memfw")


def mcp_bin() -> Path:
    """The public memfw-mcp stdio server of the ref under test."""
    value = os.environ.get("MEMFW_MCP_BIN")
    if value:
        return Path(value)
    return Path(sys.executable).with_name("memfw-mcp")


_PROXY_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


def child_env(home: Path, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """An environment for a child process: no inherited memfw or proxy state."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("MEMFW_")}
    for key in _PROXY_KEYS:
        env.pop(key, None)
    env["NO_PROXY"] = "*"
    env["HOME"] = str(home)
    env["MEMFW_CACHE_DIR"] = str(home / "cache")
    for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        env[name] = str(home / ("xdg-" + name.split("_")[1].lower()))
    inherited = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(part for part in (str(SUITE_DIR), inherited) if part)
    if extra:
        env.update(extra)
    return env


def run_cli(
    *args: object,
    home: Path,
    env: Mapping[str, str] | None = None,
    check: bool = True,
    timeout: float = 900.0,
) -> subprocess.CompletedProcess[str]:
    """Run the public memfw CLI and return the completed process."""
    proc = subprocess.run(
        [str(memfw_bin()), *(str(arg) for arg in args)],
        capture_output=True,
        text=True,
        env=child_env(home, env),
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            "memfw "
            + " ".join(str(arg) for arg in args)
            + " exited "
            + str(proc.returncode)
            + "\nstdout:\n"
            + proc.stdout[-2000:]
            + "\nstderr:\n"
            + proc.stderr[-4000:]
        )
    return proc


# ---------------------------------------------------------------------------
# Synthetic documents
# ---------------------------------------------------------------------------


def _document(mid: str, title: str, body: str, extra: Mapping[str, Any]) -> str:
    front: dict[str, Any] = {"id": mid, "title": title}
    front.update(BASE_FRONTMATTER)
    front.update(extra)
    dumped = yaml.safe_dump(front, sort_keys=False, allow_unicode=True)
    return "---\n" + dumped + "---\n\n" + body + "\n"


def memory_doc(mid: str, title: str, body: str, **extra: Any) -> str:
    """One synthetic public memory file (Markdown with YAML frontmatter)."""
    extra.setdefault("privacy", "public")
    return _document(mid, title, body, extra)


def question_doc(
    mid: str,
    title: str,
    body: str,
    *,
    conflicts: Sequence[str] = (),
    **extra: Any,
) -> str:
    """One synthetic public ``type: open-question`` memory file."""
    block = {
        "question": body.strip(),
        "conflicts": list(conflicts),
        "missing": "synthetic evidence is missing",
        "resolved_by": None,
    }
    fields: dict[str, Any] = {"type": "open-question", "open_question": block}
    extra.setdefault("privacy", "public")
    fields.update(extra)
    return _document(mid, title, body, fields)


def contradiction_library() -> dict[str, str]:
    """G5 "same key contradiction" plus "shared concept only", spec ids.

    ``m-row1`` and ``m-row2`` contradict each other and are listed in the
    conflicts of ``q-alpha``; ``m-row3`` shares the concept without being a
    conflict; ``m-other`` is about another concept.  The question body does
    not carry the query token, so the question is never a row of the query
    and only the label step reads it; its body carries ALPHA_MARKER so a query
    for that marker can check that Fleet would return it as a row.
    """
    return {
        "m-row1": memory_doc(
            "m-row1",
            "Synthetic row one",
            "Row one says the " + TOKEN + " works.",
            about=[CONCEPT],
        ),
        "m-row2": memory_doc(
            "m-row2",
            "Synthetic row two",
            "Row two says the " + TOKEN + " fails.",
            about=[CONCEPT],
        ),
        "m-row3": memory_doc(
            "m-row3",
            "Synthetic row three",
            "Row three gives background on the " + TOKEN + ".",
            about=[CONCEPT],
        ),
        "m-other": memory_doc(
            "m-other",
            "Synthetic other row",
            "Another subject next to the " + TOKEN + ".",
            about=[OTHER_CONCEPT],
        ),
        "q-alpha": question_doc(
            "q-alpha",
            "Synthetic question alpha",
            ALPHA_MARKER + " Does the plan hold up?",
            conflicts=["m-row1", "m-row2"],
            about=[CONCEPT],
        ),
    }


#: Body markers: a recall for one of them finds exactly that question.
ALPHA_MARKER = "alphacheck"
BETA_MARKER = "betacheck"
ANCHOR_MARKER = "anchorcheck"
EDGE_MARKER = "edgecheck"
TAG_MARKER = "tagcheck"


def beta_question() -> str:
    """A second visible question about CONCEPT that lists no conflicts."""
    return question_doc(
        "q-beta",
        "Synthetic question beta",
        BETA_MARKER + " Is the background complete?",
        about=[CONCEPT],
    )


def closed_state_library() -> dict[str, str]:
    """The library of the closed-state goldens (G5 closed-state shape).

    The contradiction library plus an anchor-layer row about the same concept
    (``m-layer``, which already carries a filter label) and a question that the
    query hits (``q-hit``), so the query returns memory rows of every kind the
    G5 closed-state golden covered.
    """
    documents = contradiction_library()
    documents["m-layer"] = memory_doc(
        "m-layer",
        "Synthetic anchor layer row",
        "The anchor layer keeps the " + TOKEN + ".",
        about=[CONCEPT],
        layer="anchor",
    )
    documents["q-hit"] = question_doc(
        "q-hit",
        "Synthetic question hit by the query",
        "Is the " + TOKEN + " still valid?",
        conflicts=["m-row1"],
        about=[CONCEPT],
    )
    return documents


#: The spec's "large vault": 1,500 synthetic public memories, each < 8 KB.
LARGE_VAULT_SIZE = 1500

#: Every LARGE_HIT_STRIDE-th memory of the large vault carries the query token.
LARGE_HIT_STRIDE = 300

#: Concepts the large vault spreads its memories over.
LARGE_CONCEPTS = 30

#: Synthetic tags every large-vault memory carries.  With LARGE_SUMMARY they
#: make each file's frontmatter a few KB (the whole file stays under 8 KB, about
#: 7.6 KB), so a full metadata scan of the vault takes several times the
#: memory deadline (measured on both refs: about 1.5-2.1 s at load1 35).
#: 100 tags is still admitted as a Fleet row; a few hundred is not.
LARGE_TAG_COUNT = 100
LARGE_TAGS = tuple("t-" + str(index).zfill(3) for index in range(LARGE_TAG_COUNT))

#: A synthetic multi-sentence summary for the same purpose.
LARGE_SUMMARY = " ".join("Summary clause " + str(index) + " on ledgers." for index in range(150))

_FILLER = (
    "Synthetic filler sentence about ledgers, lanterns and lattices that carries"
    " no query token and only gives the file a realistic size. "
)


def _stamp(index: int) -> str:
    """A distinct, increasing synthetic timestamp for memory ``index``."""
    day = 1 + index // 96
    minutes = (index % 96) * 15
    month = 1 + (day - 1) // 28
    day_of_month = 1 + (day - 1) % 28
    return f"2026-{month:02d}-{day_of_month:02d}T{minutes // 60:02d}:{minutes % 60:02d}:00Z"


def large_library(count: int = LARGE_VAULT_SIZE) -> dict[str, str]:
    """``count`` public memories, same tenant, each well under 8 KB.

    The memories share LARGE_CONCEPTS concepts and carry increasing
    timestamps, so the memory metadata scan (``possibly_stale``/``newer_ref``)
    has real work on every file.  Every LARGE_HIT_STRIDE-th memory carries the
    query token, so a recall for the token returns a handful of memory rows.
    """
    documents: dict[str, str] = {}
    for index in range(count):
        mid = "m-bulk-" + str(index).zfill(5)
        stamp = _stamp(index)
        token = (
            (" The " + TOKEN + " note number " + str(index) + ".")
            if index % LARGE_HIT_STRIDE == 0
            else ""
        )
        body = "Bulk memory " + str(index) + "." + token + " " + _FILLER * 12
        documents[mid] = memory_doc(
            mid,
            "Synthetic bulk memory " + str(index),
            body,
            tags=list(LARGE_TAGS),
            summary=LARGE_SUMMARY,
            about=["concept:c-bulk-" + str(index % LARGE_CONCEPTS).zfill(2)],
            created_at=stamp,
            updated_at=stamp,
            recorded_at=stamp,
        )
    return documents


#: How many open questions make the label scan run past a 0.3 s deadline.
HEAVY_QUESTION_COUNT = 100

#: The long synthetic ``summary`` every heavy question carries (about 36 KB of
#: frontmatter).  Measured on both refs (README, "fixtures"): Fleet row
#: admission withholds a question with a frontmatter this large, so the memory
#: metadata scan passes over it in about a millisecond, while the label step
#: still spends milliseconds on each one.  HEAVY_QUESTION_COUNT of them keep the
#: label step busy well past 0.3 s on any host, and a single file stays far
#: below the 0.1 s grace period.
HEAVY_SUMMARY = " ".join("Clause " + str(index) + " on ledgers." for index in range(1500))


def heavy_questions(count: int, *, prefix: str = "q-heavy-") -> dict[str, str]:
    """``count`` open questions about CONCEPT with a very large frontmatter.

    They list ``m-row1``/``m-row2`` as conflicts and do not carry the query
    token, so none of them is a row of the query: the label step reads them,
    and with enough of them it runs past its deadline.  Fleet row admission
    withholds them (see HEAVY_SUMMARY), so they never produce a label
    themselves and the metadata scan does not grow with them.
    """
    documents: dict[str, str] = {}
    for index in range(count):
        mid = prefix + str(index).zfill(5)
        documents[mid] = question_doc(
            mid,
            "Synthetic heavy question " + str(index),
            "Is the evidence for item " + str(index) + " sufficient?",
            conflicts=["m-row1", "m-row2"],
            about=[CONCEPT],
            summary=HEAVY_SUMMARY,
        )
    return documents


def padded_question(mid: str, size: int, *, marker: str = "") -> str:
    """A visible open question about CONCEPT padded to exactly ``size`` bytes.

    The padding is plain Markdown body text after a normal frontmatter;
    ``marker`` (when given) is put in the body so a query for it can check
    whether Fleet returns the question as a row.
    """
    head = question_doc(
        mid,
        "Synthetic padded question " + mid,
        (marker + " " if marker else "") + "Is the padded plan sound?",
        about=[CONCEPT],
    )
    line = "Padding line about ledgers and lanterns without any query token.\n"
    missing = size - len(head.encode("utf-8"))
    assert missing >= 0, (mid, size)
    text = head + line * (missing // len(line)) + "x" * (missing % len(line))
    assert len(text.encode("utf-8")) == size
    return text


def _plain_frontmatter(mid: str, title: str) -> str:
    front: dict[str, Any] = {"id": mid, "title": title}
    front.update(BASE_FRONTMATTER)
    return yaml.safe_dump(front, sort_keys=False, allow_unicode=True)


_OPEN_QUESTION_BLOCK = (
    "open_question:\n"
    "  question: Is the plan sound?\n"
    "  conflicts: []\n"
    "  missing: synthetic evidence is missing\n"
    "  resolved_by: null\n"
)


def anchor_question(mid: str) -> str:
    """An open question whose ``about`` is written with a YAML anchor and alias.

    Native ``memory_search labels=true`` reads it; Fleet row admission does
    not accept anchors or aliases.
    """
    front = _plain_frontmatter(mid, "Synthetic anchor question")
    front = front.replace("tags: []\n", "tags: &topics\n- " + CONCEPT + "\n")
    assert "&topics" in front
    return (
        "---\n"
        + front
        + "type: open-question\n"
        + _OPEN_QUESTION_BLOCK
        + "about: *topics\n"
        + "privacy: public\n"
        + "---\n\n"
        + ANCHOR_MARKER
        + " Anchored question body.\n"
    )


#: The ``%TAG`` directive of the spec scenario, and the directives-end marker
#: that follows it.  The marker carries a YAML comment so it is not a bare
#: ``---`` line: a bare one would close the Markdown frontmatter fence.
TAG_DIRECTIVE = "%TAG !e! tag:yaml.org,2002:\n"
DIRECTIVES_END = "--- # end of YAML directives\n"


def tag_question(mid: str, *, marker: str) -> str:
    """The ``%TAG`` open question of the spec scenario (README, "spec gaps" G-1).

    The frontmatter starts with a ``%TAG`` directive that names a handle
    ``!e!`` for the standard YAML tag prefix; ``type`` is written
    ``!e!str open-question`` and the ``about`` concept is written with the same
    handle as ``!e!binary`` (base64), so the concept's text never appears in
    the file's bytes and there is no ``!!`` or ``!<`` in it.  ``marker`` goes
    into the body so a query for it can check the Fleet row admission.

    The spec's literal prefix ``tag:example.invalid,2026:`` is not used: with
    it ``!e!str`` is an unknown tag, the file is not indexed at all and Fleet
    never returns it as a row on either ref, so the scenario's own GIVEN
    ("Fleet returns it as a memory row") cannot hold.
    """
    encoded = base64.b64encode(CONCEPT.encode("ascii")).decode("ascii")
    assert CONCEPT not in encoded
    text = (
        "---\n"
        + TAG_DIRECTIVE
        + DIRECTIVES_END
        + _plain_frontmatter(mid, "Synthetic tag question")
        + _OPEN_QUESTION_BLOCK
        + "about:\n- !e!binary "
        + encoded
        + "\n"
        + "privacy: public\n"
        + "type: !e!str open-question\n"
        + "---\n\n"
        + marker
        + " Tagged question body.\n"
    )
    assert CONCEPT not in text and "!!" not in text and "!<" not in text
    return text


def bad_tag_question(mid: str) -> str:
    """A question file with a ``%TAG`` directive whose YAML does not parse."""
    return (
        "---\n"
        + TAG_DIRECTIVE
        + DIRECTIVES_END
        + _plain_frontmatter(mid, "Synthetic broken tag question")
        + "type: open-question\n"
        + "about: ["
        + CONCEPT
        + "\n"
        + "privacy: public\n"
        + "  broken: : [\n"
        + "---\n\nBroken tag question body.\n"
    )


def small_library() -> dict[str, str]:
    """20 public memories over 4 concepts; later ones make earlier ones stale."""
    documents: dict[str, str] = {}
    for index in range(20):
        mid = "m-small-" + str(index).zfill(2)
        stamp = f"2026-02-{index + 1:02d}T10:00:00Z"
        topic = TOKEN if index % 2 == 0 else "ledger"
        documents[mid] = memory_doc(
            mid,
            "Synthetic small memory " + str(index),
            "Small memory " + str(index) + " about the " + topic + " topic.",
            about=["concept:c-small-" + str(index % 4)],
            created_at=stamp,
            updated_at=stamp,
            recorded_at=stamp,
        )
    return documents


#: The memory source deadline of the large-vault scenarios.  The spec names
#: 0.3 s.  At 0.3 s the delivered build lost the memory source itself once
#: (`fts: timeout`, no rows, not busy) at load1 45 on the reference host, which
#: the scenario's "every call has memory rows" does not allow; following the
#: spec's rule for timing scenarios (tune the limit so red and green separate
#: under load, G5 audit M3) it is raised to 0.5 s.  The metadata scan still
#: takes three to four times as long, so every call still times the scan out.
MEMORY_DEADLINE = 0.5

#: The spec's large-vault configuration (the switches are not written).
LARGE_RECALL = {"max_inflight": 1, "source_timeouts": {"memory": MEMORY_DEADLINE}}

#: Immediate retries of the 20-call scenarios.
RETRIES = 20


# ---------------------------------------------------------------------------
# Vaults and configuration
# ---------------------------------------------------------------------------


def write_documents(root: Path, documents: Mapping[str, str]) -> None:
    """Write the documents as ``memories/<id>.md`` (bypasses the write gate)."""
    memories = root / "memories"
    memories.mkdir(parents=True, exist_ok=True)
    for mid, text in documents.items():
        (memories / (mid + ".md")).write_text(text, encoding="utf-8")


def build_vault(root: Path, documents: Mapping[str, str], *, home: Path) -> Path:
    """Initialise a throwaway vault, write the documents and rebuild the index."""
    run_cli("init", root, home=home)
    write_documents(root, documents)
    run_cli("index", "rebuild", "-r", root, home=home)
    return root


def read_config(vault: Path) -> dict[str, Any]:
    """The current vault.yaml as a mapping."""
    return yaml.safe_load((vault / "vault.yaml").read_text(encoding="utf-8")) or {}


def write_config(vault: Path, config: Mapping[str, Any]) -> None:
    """Replace vault.yaml with the mapping (never emits duplicate keys)."""
    (vault / "vault.yaml").write_text(
        yaml.safe_dump(dict(config), sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


_ABSENT = object()


def configure(
    vault: Path,
    *,
    labels: Any = _ABSENT,
    metadata_deadline: Any = _ABSENT,
    recall: Mapping[str, Any] | None = None,
) -> None:
    """Rewrite vault.yaml with the switches and ``runtime.recall`` settings.

    The whole ``runtime.recall`` block is replaced by ``recall`` (nothing of a
    previous call survives).  A switch left at the default sentinel is removed
    from the file, so "not written" really means the key is absent.
    """
    config = read_config(vault)
    mcp = dict(config.get("mcp") or {})
    mcp.pop("fleet_recall_labels", None)
    if labels is not _ABSENT:
        mcp["fleet_recall_labels"] = labels
    if mcp:
        config["mcp"] = mcp
    else:
        config.pop("mcp", None)
    runtime = dict(config.get("runtime") or {})
    recall_block = dict(recall or {})
    if metadata_deadline is not _ABSENT:
        recall_block["memory_metadata_deadline"] = metadata_deadline
    if recall_block:
        runtime["recall"] = recall_block
    else:
        runtime.pop("recall", None)
    if runtime:
        config["runtime"] = runtime
    else:
        config.pop("runtime", None)
    write_config(vault, config)


# ---------------------------------------------------------------------------
# The stdio MCP client
# ---------------------------------------------------------------------------


@dataclass
class Timed:
    """One tools/call answer with the client-side timings."""

    raw: str
    seconds: float
    gap_before: float


class McpSession:
    """A minimal JSON-RPC client for the public memfw-mcp stdio server."""

    def __init__(self, proc: subprocess.Popen[str]) -> None:
        self.proc = proc
        self._next_id = 100
        self.initialize_raw = ""

    def _send(self, message: Mapping[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _read(self, timeout: float) -> str:
        assert self.proc.stdout is not None
        readable, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not readable:
            raise AssertionError("MCP server did not answer within " + str(timeout) + "s")
        line = self.proc.stdout.readline()
        if not line:
            stderr = self.proc.stderr.read() if self.proc.stderr is not None else ""
            raise AssertionError("MCP server closed the pipe; stderr:\n" + stderr[-4000:])
        return line

    def _request_message(
        self, method: str, params: Mapping[str, Any] | None, request_id: int | None
    ) -> tuple[int, dict[str, Any]]:
        if request_id is None:
            self._next_id += 1
            request_id = self._next_id
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = dict(params)
        return request_id, message

    def _await(self, request_id: int, timeout: float) -> str:
        while True:
            raw = self._read(timeout)
            if json.loads(raw).get("id") == request_id:
                return raw

    def raw_request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        request_id: int | None = None,
        timeout: float = 600.0,
    ) -> str:
        """Send one request and return the raw response line."""
        request_id, message = self._request_message(method, params, request_id)
        self._send(message)
        return self._await(request_id, timeout)

    def initialize(self) -> str:
        """initialize with a fixed request id, returning the raw line."""
        raw = self.raw_request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "g5f-acceptance", "version": "1"},
            },
            request_id=1,
        )
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.initialize_raw = raw
        return raw

    def tools_list(self) -> str:
        """tools/list with a fixed request id, returning the raw line."""
        return self.raw_request("tools/list", {}, request_id=2)

    def call(self, name: str, arguments: Mapping[str, Any], *, timeout: float = 600.0) -> str:
        """One tools/call; returns the raw JSON-RPC response line."""
        return self.raw_request(
            "tools/call", {"name": name, "arguments": dict(arguments)}, timeout=timeout
        )

    def timed_call(
        self, name: str, arguments: Mapping[str, Any], *, timeout: float = 600.0
    ) -> Timed:
        """One tools/call with the wall time from send to the answer line."""
        request_id, message = self._request_message(
            "tools/call", {"name": name, "arguments": dict(arguments)}, None
        )
        start = time.monotonic()
        self._send(message)
        raw = self._await(request_id, timeout)
        return Timed(raw=raw, seconds=time.monotonic() - start, gap_before=0.0)

    def immediate_series(
        self, name: str, arguments: Mapping[str, Any], count: int, *, timeout: float = 600.0
    ) -> list[Timed]:
        """``count`` calls, each sent right after the previous answer arrived.

        The spec's "immediate retry": nothing is parsed or checked between an
        answer and the next request, so the gap stays well under 10 ms.  The
        gaps are measured and returned for the failure messages.
        """
        answers: list[Timed] = []
        previous_end: float | None = None
        for _ in range(count):
            request_id, message = self._request_message(
                "tools/call", {"name": name, "arguments": dict(arguments)}, None
            )
            start = time.monotonic()
            self._send(message)
            gap = 0.0 if previous_end is None else start - previous_end
            raw = self._await(request_id, timeout)
            previous_end = time.monotonic()
            answers.append(Timed(raw=raw, seconds=previous_end - start, gap_before=gap))
        return answers


def server_args(vault: Path, *, compat: bool, patched: bool = False) -> list[str]:
    """The command line of one stdio server on the vault."""
    if patched:
        args = [sys.executable, str(SUITE_DIR / "_g5f_patched_mcp.py")]
    else:
        args = [str(mcp_bin())]
    args += ["--root", str(vault)]
    if compat:
        args.append("--fleet-compat")
    return args


@contextmanager
def mcp_session(
    vault: Path,
    *,
    home: Path,
    compat: bool = True,
    patched: bool = False,
    env: Mapping[str, str] | None = None,
) -> Iterator[McpSession]:
    """Start a stdio server on the vault and yield an initialised session."""
    proc = subprocess.Popen(
        server_args(vault, compat=compat, patched=patched),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=child_env(home, env),
    )
    session = McpSession(proc)
    try:
        session.initialize()
        yield session
    finally:
        proc.kill()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            pass


# ---------------------------------------------------------------------------
# Reading the responses
# ---------------------------------------------------------------------------


def tool_text(raw: str) -> str:
    """content[0].text of a raw tools/call response line."""
    response = json.loads(raw)
    content = (response.get("result") or {}).get("content") or []
    for item in content:
        if item.get("type") == "text":
            return str(item.get("text", ""))
    raise AssertionError("tool result carries no text content: " + raw[:2000])


def is_tool_error(raw: str) -> bool:
    """Did the JSON-RPC layer or the tool flag this call as an error?"""
    response = json.loads(raw)
    if "error" in response:
        return True
    return bool((response.get("result") or {}).get("isError"))


def payload(raw: str) -> dict[str, Any]:
    """The parsed JSON payload of a tools/call answer."""
    value = json.loads(tool_text(raw))
    assert isinstance(value, dict), value
    return value


def normalize_elapsed(text: str) -> str:
    """The spec's normalised response: only the top-level elapsed_ms becomes 0.

    Every other byte of the server's own serialisation is kept, so two
    normalised texts are equal exactly when the server emitted the same bytes
    apart from the timing field.
    """
    value = json.loads(text)
    if not isinstance(value, dict) or "elapsed_ms" not in value:
        return text
    marker = '"elapsed_ms": ' + json.dumps(value["elapsed_ms"])
    index = text.find(marker)
    assert index >= 0, "elapsed_ms is not serialised the expected way: " + text[:500]
    return text[:index] + '"elapsed_ms": 0' + text[index + len(marker) :]


def memory_rows(value: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The ``source == memory`` rows of a recall payload, by id."""
    return {
        str(row["id"]): row
        for row in value.get("results", [])
        if isinstance(row, dict) and row.get("source") == "memory"
    }


def native_rows(value: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The rows of a native memory_search payload, by id."""
    return {str(row["id"]): row for row in value.get("results", []) if isinstance(row, dict)}


def open_question_labels(labels: Sequence[Any]) -> list[str]:
    """The open-question part of a recall_labels list, order preserved."""
    return [
        str(label)
        for label in labels
        if str(label).startswith("open_question:") or str(label) == "conflicted"
    ]


def row_labels(row: Mapping[str, Any]) -> list[str]:
    """The open-question labels of one row."""
    return open_question_labels(list(row.get("recall_labels") or []))


def degraded(value: Mapping[str, Any]) -> dict[str, Any]:
    """The degraded mapping of a recall payload (empty when absent)."""
    found = value.get("degraded") or {}
    assert isinstance(found, dict), found
    return found


def reasons(value: Mapping[str, Any]) -> list[str]:
    """retrieval_health.reasons of a recall payload."""
    return [str(item) for item in (value.get("retrieval_health") or {}).get("reasons") or []]


def is_busy(value: Mapping[str, Any]) -> bool:
    """The spec's "busy": any ``source_busy:`` code in degraded or the reasons."""
    codes = [str(code) for code in degraded(value).values()] + reasons(value)
    return any(code.startswith("source_busy:") for code in codes)


def series_summary(answers: Sequence[Timed]) -> list[dict[str, Any]]:
    """A compact per-call summary for assertion messages."""
    summary = []
    for answer in answers:
        value = payload(answer.raw)
        summary.append(
            {
                "s": round(answer.seconds, 3),
                "gap_ms": round(answer.gap_before * 1000, 2),
                "rows": len(memory_rows(value)),
                "degraded": degraded(value),
            }
        )
    return summary


def describe(answers: Sequence[Timed]) -> str:
    """Counts first (busy, calls without memory rows, load1), then every call."""
    values = [payload(answer.raw) for answer in answers]
    busy = sum(1 for value in values if is_busy(value))
    empty = sum(1 for value in values if not memory_rows(value))
    head = f"busy={busy}/{len(values)} no_memory_rows={empty} load1={load1():.1f}"
    return head + " calls=" + json.dumps(series_summary(answers), sort_keys=True)


def digest(text: str) -> str:
    """SHA-256 of the text as UTF-8."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load1() -> float:
    """The host's one-minute load average (recorded with timing results)."""
    return os.getloadavg()[0]
