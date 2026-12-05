"""Shared fixtures for the conversation-summary-truncation acceptance suite.

Subject under test
------------------
The conversation worker's model-call limit and the DeepSeek adapter's request
body (``fix-conv-summary-truncation``, target 0.8.2).

Normative document
------------------
``$MEMFW_INBOX/openspec-draft/changes/fix-conv-summary-truncation/specs/
conversations/spec.md`` -- only its clauses are used here; the implementation
is never read.

Black-box entry points
----------------------
``memfw.conversations.open_worker`` (the public worker), the reader registry of
``memfw.history.sources`` (the same one the conversations-v3 suite uses), the
DeepSeek adapter's public ``factory``/``Settings`` and ``request_body``, and
the documented worker state file's ``jobs`` rows.

Everything is synthetic
-----------------------
The invented agent is ``conv-trunc-fake`` and its sessions are two short
ASCII turns.  The only network traffic is to a ``ThreadingHTTPServer`` bound
to ``127.0.0.1``.  Proxy variables are removed before the adapter can build an
opener, and the suite removes any inherited ``DEEPSEEK_API_KEY`` before each
test; it only ever sets the synthetic value below.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

#: The invented agent of this suite.
FAKE_AGENT = "conv-trunc-fake"

#: The invented agent's home-relative root.
FAKE_ROOT = ".conv-trunc-fake/sessions"

#: The invented session id.
SESSION_ID = "sess-conv-trunc-1"

#: The synthetic key the adapter receives.  It is not a credential.
SYNTHETIC_KEY = "synthetic-conv-trunc-key-not-a-credential"

#: Proxy variables that must not intercept the loopback request.
PROXY_VARIABLES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)

# The shell may export a proxy; a loopback request through it is not loopback.
for _name in PROXY_VARIABLES:
    os.environ.pop(_name, None)

# Save the real socket entry points.  ``tests/conftest.py`` denies every
# socket by default; this suite needs exactly one kind of connection, to a
# server it started on 127.0.0.1.  The wrappers below allow that and nothing
# else.
_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_CREATE_CONNECTION = socket.create_connection
_REAL_GETADDRINFO = socket.getaddrinfo


def _is_loopback(host: object) -> bool:
    """True for the literal loopback names and addresses only."""
    import ipaddress

    text = str(host)
    if text in {"localhost", "::1"}:
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def _loopback_address(address: object) -> bool:
    return isinstance(address, tuple) and bool(address) and _is_loopback(address[0])


@pytest.fixture(autouse=True)
def _allow_loopback_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-allow only loopback sockets, which the shared no-network guard blocks."""

    def connect(sock: socket.socket, address: object) -> None:
        if not _loopback_address(address):
            raise AssertionError(f"acceptance suite tried a non-loopback connect: {address!r}")
        return _REAL_CONNECT(sock, address)  # type: ignore[arg-type]

    def connect_ex(sock: socket.socket, address: object) -> int:
        if not _loopback_address(address):
            raise AssertionError(f"acceptance suite tried a non-loopback connect: {address!r}")
        return _REAL_CONNECT_EX(sock, address)  # type: ignore[arg-type]

    def create_connection(address: object, *args: Any, **kwargs: Any) -> Any:
        if not _loopback_address(address):
            raise AssertionError(f"acceptance suite tried a non-loopback connect: {address!r}")
        return _REAL_CREATE_CONNECTION(address, *args, **kwargs)  # type: ignore[arg-type]

    def getaddrinfo(host: object, port: object, *args: Any, **kwargs: Any) -> Any:
        if not _is_loopback(host):
            raise AssertionError(f"acceptance suite tried to resolve a non-loopback host: {host!r}")
        return _REAL_GETADDRINFO(host, port, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)

#: The two invented turns every session has.
TURNS = [
    {"role": "user", "text": "alpha synthetic question", "ts": "2026-01-01T00:00:00Z"},
    {"role": "assistant", "text": "alpha synthetic answer", "ts": "2026-01-01T00:01:00Z"},
]

#: The summary the fake endpoint returns; it becomes the session-summary input.
DEFAULT_SUMMARY = "Synthetic summary."

#: The tag object the fake endpoint returns.
DEFAULT_TAGS = {"task_type": "dev", "outcome": "done"}


@dataclass(frozen=True)
class WorkerSetup:
    """The files of one synthetic worker run."""

    home: Path
    vault: Path
    source_root: Path
    store: Path
    state: Path


class FakeReader:
    """A reader for the invented ``conv-trunc-fake`` agent.

    The format is one JSON object per file: ``{"session_id", "turns"}``.  It
    implements exactly the two methods of the public ``Reader`` protocol.
    """

    agent = FAKE_AGENT
    default_roots = [FAKE_ROOT]

    def sessions(self, root: Path) -> Iterator[Any]:
        """Yield one locator per JSONL file under ``root``."""
        from memfw.history.sources.base import SessionLocator

        for path in sorted(Path(root).glob("*.jsonl")):
            raw = json.loads(path.read_text(encoding="utf-8"))
            yield SessionLocator(
                agent=self.agent,
                path=path,
                key=f"{self.agent}:{raw['session_id']}",
                session_id=raw["session_id"],
                fingerprint=f"fp-{raw['session_id']}",
            )

    def read(self, locator: Any, *, after: int = -1) -> Iterator[Any]:
        """Yield the records after ``after``, in offset order."""
        from memfw.history.sources.base import ConversationRecord

        raw = json.loads(Path(locator.path).read_text(encoding="utf-8"))
        for offset, turn in enumerate(raw["turns"]):
            if offset <= after:
                continue
            yield ConversationRecord(
                agent=self.agent,
                session_id=raw["session_id"],
                offset=offset,
                turn=offset,
                role=turn["role"],
                text=turn["text"],
                timestamp=turn["ts"],
                cwd="/synthetic/project",
                project="synthetic",
                model="fake-model",
                origin="interactive",
                parent_session="",
            )


def require_module(dotted: str) -> Any:
    """Import ``dotted`` inside a test body, failing cleanly when absent."""
    import importlib

    try:
        return importlib.import_module(dotted)
    except ModuleNotFoundError as exc:
        pytest.fail(f"本 ref 没有该模块: {dotted} ({exc})")


#: Every registry write :func:`register_reader` made during the current test.
_MISSING = object()
_REGISTRY_WRITES: list[tuple[dict, str, Any]] = []


@pytest.fixture(autouse=True)
def _restore_reader_registry() -> Iterator[None]:
    """Undo the invented reader after each test."""
    yield
    while _REGISTRY_WRITES:
        registry, key, previous = _REGISTRY_WRITES.pop()
        if previous is _MISSING:
            registry.pop(key, None)
        else:
            registry[key] = previous


@pytest.fixture(autouse=True)
def _isolate_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never inherit a real key, and never use a proxy for a loopback call."""
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)


def register_reader(reader_class: Any) -> Any:
    """Register an invented reader in the public registry and return an instance."""
    sources = require_module("memfw.history.sources")

    _REGISTRY_WRITES.append(
        (sources.READERS, reader_class.agent, sources.READERS.get(reader_class.agent, _MISSING))
    )
    sources.READERS[reader_class.agent] = reader_class
    return reader_class()


def _write_session(root: Path) -> None:
    """Write the invented session file into ``root``."""
    root.mkdir(parents=True, exist_ok=True)
    payload = {"session_id": SESSION_ID, "turns": TURNS}
    (root / f"{SESSION_ID}.jsonl").write_text(
        json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def _ingest(setup: WorkerSetup) -> Any:
    """Ingest the invented session into a fresh store."""
    require_module("memfw.history.sources")
    history = require_module("memfw.history.conversations")
    base = require_module("memfw.history.sources.base")

    reader = register_reader(FakeReader)
    store = history.ConversationStore(setup.store)
    return store.ingest(reader, [base.StoreRoot(path=setup.source_root, origin="interactive")])


@pytest.fixture
def worker_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WorkerSetup:
    """The synthetic home, vault, store and worker state of one test."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    vault = home / "vault"
    vault.mkdir()
    source_root = home / FAKE_ROOT
    _write_session(source_root)

    setup = WorkerSetup(
        home=home,
        vault=vault,
        source_root=source_root,
        store=tmp_path / "store.sqlite3",
        state=tmp_path / "work.sqlite3",
    )
    _ingest(setup)
    write_vault(setup)
    return setup


def write_vault(setup: WorkerSetup, *, conversations: dict[str, Any] | None = None) -> None:
    """Write the vault configuration the worker reads."""
    import yaml

    config: dict[str, Any] = {
        "schema_version": 1,
        "conversation_share": {"enabled": True},
        "conversation_worker": {"idle_minutes": 0},
    }
    if conversations is not None:
        config["conversations"] = conversations
    (setup.vault / "vault.yaml").write_text(
        yaml.safe_dump(config, sort_keys=True), encoding="utf-8"
    )


def deepseek_conversations(url: str, **options: Any) -> dict[str, Any]:
    """The vault block that selects the DeepSeek adapter at ``url``."""
    return {
        "backend": "memfw_adapter_deepseek:factory",
        "cloud": True,
        "options": {"base_url": url, **options},
    }


class _Stager:
    """A no-op claim stager; the worker requires one when given a vault."""

    def stage_claims(
        self,
        vault: Path,
        batch_id: str,
        claims: Any,
        report: Any,
        *,
        created_at: str,
    ) -> bool:
        return True


def _judge(task: str, text: str) -> str:
    """A judge that accepts no claim."""
    return "[]"


def run_worker(
    setup: WorkerSetup,
    *,
    backend: Any = None,
    conversations: dict[str, Any] | None = None,
) -> Any:
    """Run one worker pass over the already ingested session."""
    write_vault(setup, conversations=conversations)
    from memfw.conversations import open_worker

    worker = open_worker(
        setup.vault,
        backend=backend,
        store=setup.store,
        state=setup.state,
        ingest=False,
        idle_minutes=0,
        judge=_judge,
        stager=_Stager(),
    )
    return worker.run()


def job_rows(setup: WorkerSetup, kind: str = "chunk_summary") -> list[dict[str, Any]]:
    """Return the worker state's rows for ``kind`` (documented state file)."""
    with sqlite3.connect(setup.state) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            "select kind, status, attempts, error from jobs where kind = ? "
            "order by chunk_start, chunk_end",
            (kind,),
        ).fetchall()
    return [dict(row) for row in rows]


def stored_session_summary(setup: WorkerSetup) -> str | None:
    """Return the stored session summary, if any, through the public state."""
    from memfw.conversations.worker import WorkState

    return WorkState(setup.state).session_summary(FAKE_AGENT, SESSION_ID)


def summary_rows(setup: WorkerSetup) -> list[dict[str, Any]]:
    """Return every stored summary row (the state file is documented)."""
    with sqlite3.connect(setup.state) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            "select app, session_id, chunk_start, chunk_end, summary from summaries"
        ).fetchall()
    return [dict(row) for row in rows]


class RecordingBackend:
    """A synthetic ``ModelBackend`` that records the ``max_tokens`` it receives.

    It declares ``max_output_tokens`` only when ``declared_limit`` is set, so it
    can stand in for both backend shapes of the spec.
    """

    name = "synthetic-conv-trunc-backend"
    local = False
    prompt_version = "conv-v2"
    tasks = ("chunk_summary", "session_summary")

    def __init__(
        self,
        *,
        finish_reason: str = "stop",
        declared_limit: int | None = None,
    ) -> None:
        if declared_limit is not None:
            self.max_output_tokens = declared_limit
        self.finish_reason = finish_reason
        self.calls: list[dict[str, Any]] = []

    def run(self, task: str, data: dict[str, Any], *, max_tokens: int) -> Any:
        """Record the call and return a synthetic reply."""
        from memfw.ports.models import ModelReply

        self.calls.append({"task": task, "max_tokens": max_tokens})
        if self.finish_reason == "length":
            return ModelReply(
                text="partial summary that was cut",
                tokens_in=10,
                tokens_out=max_tokens,
                finish_reason="length",
            )
        text = json.dumps({"summary": DEFAULT_SUMMARY, "tags": DEFAULT_TAGS})
        return ModelReply(text=text, tokens_in=10, tokens_out=5, finish_reason="stop")

    def limit_time(self, seconds: float) -> None:
        """Accept the worker's time budget."""


class FakeEndpoint:
    """A loopback-only stand-in for ``POST /chat/completions``."""

    def __init__(self) -> None:
        self.requests: list[bytes] = []
        self.finish_reason = "stop"
        self.reply_content = json.dumps({"summary": DEFAULT_SUMMARY, "tags": DEFAULT_TAGS})
        self.usage: Any = DEFAULT_USAGE
        self._server = _EndpointServer(("127.0.0.1", 0), _EndpointHandler, self)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def start(self) -> None:
        """Serve in a daemon thread."""
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Stop the server and join its thread."""
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


#: Sentinel: when ``FakeEndpoint.usage`` is set to this, the reply omits the
#: ``usage`` field entirely.
OMIT_USAGE = object()

#: The normal usage block the fake endpoint answers with.
DEFAULT_USAGE = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


class _EndpointServer(ThreadingHTTPServer):
    """A server carrying the endpoint state its handler records into."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler: Any, endpoint: FakeEndpoint):
        super().__init__(address, handler)
        self.endpoint = endpoint


class _EndpointHandler(BaseHTTPRequestHandler):
    """Answer one OpenAI-compatible chat completion."""

    server: _EndpointServer

    def do_POST(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler's name
        length = int(self.headers.get("content-length", "0"))
        body = self.rfile.read(length)
        self.server.endpoint.requests.append(body)
        endpoint = self.server.endpoint
        payload = {
            "id": "chatcmpl-synthetic",
            "object": "chat.completion",
            "created": 0,
            "model": "deepseek-flash",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": endpoint.reply_content},
                    "finish_reason": endpoint.finish_reason,
                }
            ],
        }
        if endpoint.usage is not OMIT_USAGE:
            payload["usage"] = endpoint.usage
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: Any) -> None:
        """Keep the test output clean."""


@pytest.fixture
def fake_endpoint() -> Iterator[FakeEndpoint]:
    """A loopback endpoint for the adapter's request bodies."""
    endpoint = FakeEndpoint()
    endpoint.start()
    try:
        yield endpoint
    finally:
        endpoint.close()


def build_adapter(url: str, **options: Any) -> Any:
    """Build the adapter through its public factory."""
    adapter = require_module("memfw_adapter_deepseek")
    return adapter.factory({"base_url": url, **options})


def request_body(
    url: str,
    options: dict[str, Any],
    task: str,
    data: dict[str, Any],
    *,
    max_tokens: int,
) -> dict[str, Any]:
    """Return the adapter's request body for ``task`` and ``data``."""
    backend = build_adapter(url, **options)
    return backend.request_body(task, data, max_tokens=max_tokens)
