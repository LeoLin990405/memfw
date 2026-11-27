"""Shared fixtures for the 0.8.0 acceptance suite (rev 27).

Scope of this suite:

* ``grok-E1``  -- stale-conflict scoring: the three scoring rules, a 30%
  held-out split and a per-source split report.
* ``M21``      -- the HTTP rerank adapter: timeout, reordering, a wrong id
  set and exceptions all fall back to the input order.
* ``M22``      -- embedder fingerprint: the new formula behind a switch, the
  old formula by default, ``embedder_mismatch`` on a mismatch.
* ``M23``      -- placement: the derived field is not called ``layer``, the
  recall result is byte-identical once it is switched on, the counts show up
  in status.

Discipline (the same as the rev 26 catalog suite):

* black box -- only contracts, design drafts and public APIs / CLI are read;
  no implementation source is read to decide what to assert;
* synthetic data only -- every vault, note, question and candidate is built in
  ``tmp_path``; no real vault, note, conversation store or private question
  bank is ever read;
* nothing is downloaded and nothing is installed beyond the repository's own
  declared ``.[dev]`` extra.

Two rules that the whole suite depends on:

1. A feature that does not exist on the ref under test must make the test
   **fail with a readable reason**, never skip.  A skip would turn "the
   feature is missing" into a silent pass.
2. Every assertion that cannot be pinned to a contract line carries the
   contract line it came from, or says explicitly that the contract does not
   fix it.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import subprocess
import sys
import threading
import unicodedata
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

import pytest

#: A fixed "now" so every digest in this suite is reproducible.
NOW = "2026-11-23T00:00:00.000000Z"
PAST = "2026-01-01T00:00:00.000000Z"

#: Markers that must never appear in a corpus; they are used to prove that a
#: report separates the sources instead of averaging them away.
MARK_ALPHA = "MARK-ALPHA-CORPUS"
MARK_BETA = "MARK-BETA-CORPUS"


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def canonical_json(document: Any) -> bytes:
    """The canonical JSON form the contracts fix (sorted keys, no spaces)."""
    import json

    return json.dumps(
        document, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


# ---------------------------------------------------------------------------
# existence probes
# ---------------------------------------------------------------------------


def module_available(name: str) -> bool:
    """True when ``name`` can be imported without importing it."""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def require_module(name: str, *, why: str) -> Any:
    """Import ``name`` or fail the test with a readable reason.

    ``pytest.fail`` (not ``skip``) on purpose: "the package does not exist on
    this ref" is a *result*, not a reason to stay silent.
    """
    try:
        return __import__(name, fromlist=["__name__"])
    except Exception as exc:  # pragma: no cover - depends on the ref
        pytest.fail(f"{name} 不可用：{why}\n{type(exc).__name__}: {exc}")


def require_attr(module: Any, name: str, *, why: str) -> Any:
    value = getattr(module, name, None)
    if value is None:
        pytest.fail(f"{module.__name__} 上没有 {name}：{why}")
    return value


# ---------------------------------------------------------------------------
# CLI driver
# ---------------------------------------------------------------------------

_CLI_BOOTSTRAP = "import sys; from memfw.cli import app; sys.exit(app())"


def run_cli(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess:
    """Run the published CLI in a child process.

    The child inherits ``PYTHONPATH``, so the run uses the code of the ref
    under test, exactly like ``run_at_ref.sh`` does.
    """
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, "-c", _CLI_BOOTSTRAP, *[str(a) for a in args]],
        cwd=None if cwd is None else str(cwd),
        env=full_env,
        capture_output=True,
        timeout=timeout,
    )


def cli_text(proc: subprocess.CompletedProcess, limit: int = 2000) -> str:
    raw = (proc.stdout + b"\n" + proc.stderr).decode("utf-8", "replace")
    return raw[-limit:]


# ---------------------------------------------------------------------------
# a synthetic corpus for the scoring suite
# ---------------------------------------------------------------------------


@dataclass
class CorpusItem:
    """One synthetic question with its gold answer and its source tag."""

    question: str
    answer: str
    source: str
    question_id: str
    #: Optional newer answer, for the "stale" cases.
    stale_answer: str | None = None
    #: Optional conflicting answer from another source.
    conflicting_answer: str | None = None
    conflicting_source: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def build_corpus() -> list[CorpusItem]:
    """A small synthetic corpus, all made up here.

    The corpus deliberately mixes three situations the scoring rules have to
    tell apart: a fresh answer, a stale answer that a newer source supersedes,
    and a genuine conflict between two sources.
    """
    items: list[CorpusItem] = []
    for index in range(6):
        source = "alpha" if index % 2 == 0 else "beta"
        marker = MARK_ALPHA if source == "alpha" else MARK_BETA
        items.append(
            CorpusItem(
                question=f"{marker} 问题 {index} 问的是什么？",
                answer=f"{marker} 答案 {index}",
                source=source,
                question_id=f"q-{index:02d}",
            )
        )
    # Two stale cases: the same question was answered earlier by the same
    # source and answered again later by the same source.
    items.append(
        CorpusItem(
            question=f"{MARK_ALPHA} 问题 90 最初的答案是什么？",
            answer=f"{MARK_ALPHA} 答案 90（旧）",
            source="alpha",
            question_id="q-90",
            stale_answer=f"{MARK_ALPHA} 答案 90（新）",
        )
    )
    items.append(
        CorpusItem(
            question=f"{MARK_BETA} 问题 91 最初的答案是什么？",
            answer=f"{MARK_BETA} 答案 91（旧）",
            source="beta",
            question_id="q-91",
            stale_answer=f"{MARK_BETA} 答案 91（新）",
        )
    )
    # Two genuine conflicts: two sources disagree about the same question.
    items.append(
        CorpusItem(
            question=f"{MARK_ALPHA} 问题 92 冲突题的答案是什么？",
            answer=f"{MARK_ALPHA} 答案 92",
            source="alpha",
            question_id="q-92",
            conflicting_answer=f"{MARK_BETA} 答案 92（另一种说法）",
            conflicting_source="beta",
        )
    )
    items.append(
        CorpusItem(
            question=f"{MARK_BETA} 问题 93 冲突题的答案是什么？",
            answer=f"{MARK_BETA} 答案 93",
            source="beta",
            question_id="q-93",
            conflicting_answer=f"{MARK_ALPHA} 答案 93（另一种说法）",
            conflicting_source="alpha",
        )
    )
    return items


# ---------------------------------------------------------------------------
# a fake rerank HTTP service
# ---------------------------------------------------------------------------


@dataclass
class FakeRerankReply:
    """What the fake service answers with.

    ``mode`` picks the behaviour under test:

    ``"ok"``          -- a well formed answer with the ids in the given order
    ``"wrong_ids"``   -- an answer whose id set does not match the input
    ``"duplicate"``   -- an answer that repeats an id
    ``"garbage"``     -- a body that is not a rerank answer at all
    ``"http_500"``    -- a server error
    ``"hang"``        -- never answers (to trigger the timeout)
    """

    mode: str = "ok"
    order: Sequence[int] | None = None
    delay: float = 0.0
    payload: Any = None


class FakeRerankServer:
    """A local HTTP service that speaks a TEI-like ``/rerank`` dialect.

    It is started on ``127.0.0.1`` with an ephemeral port; nothing leaves the
    machine and no model is downloaded.

    ``wire_format`` picks the dialect the fake speaks:

    ``"tei"``   -- a bare JSON array of ``{"index": n, "score": f}``
    ``"jina"``  -- an object with a ``results`` list of
                   ``{"index": n, "relevance_score": f}``
    """

    def __init__(self, wire_format: str = "jina") -> None:
        self.reply = FakeRerankReply()
        self.requests: list[dict[str, Any]] = []
        self.wire_format = wire_format
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> "FakeRerankServer":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # keep pytest quiet
                return

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = __import__("json").loads(raw.decode("utf-8") or "{}")
                except Exception:
                    body = {"_raw": raw.decode("utf-8", "replace")}
                outer.requests.append(body)

                reply = outer.reply
                if reply.delay:
                    import time

                    time.sleep(reply.delay)
                if reply.mode == "hang":
                    # Sleep far longer than any timeout the test uses.
                    import time

                    time.sleep(120)
                    return
                if reply.mode == "http_500":
                    payload = b'{"error":"boom"}'
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                if reply.payload is not None:
                    payload = __import__("json").dumps(
                        reply.payload, ensure_ascii=False
                    ).encode("utf-8")
                else:
                    payload = __import__("json").dumps(
                        outer._default_payload(body), ensure_ascii=False
                    ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:  # noqa: N802 - http.server API
                payload = b'{"status":"ok"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    # -- helpers -----------------------------------------------------------
    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("服务还没启动")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def _default_payload(self, body: dict[str, Any]) -> Any:
        import json

        docs = body.get("documents") or body.get("texts") or []
        n = len(docs)
        if self.reply.mode == "wrong_ids":
            results = [
                {"index": i, "document": {"text": docs[i] if i < n else ""},
                 "relevance_score": 1.0}
                for i in range(n + 1)
            ]
        elif self.reply.mode == "duplicate":
            results = [
                {"index": 0, "document": {"text": docs[0] if n else ""},
                 "relevance_score": 1.0},
                {"index": 0, "document": {"text": docs[0] if n else ""},
                 "relevance_score": 0.9},
            ]
        elif self.reply.mode == "garbage":
            return {"unexpected": "shape", "results": "not a list"}
        else:
            order = list(self.reply.order) if self.reply.order is not None else list(range(n))
            results = []
            for rank, idx in enumerate(order):
                results.append(
                    {
                        "index": idx,
                        "document": {"text": docs[idx] if idx < n else ""},
                        "relevance_score": max(0.0, 1.0 - 0.01 * rank),
                    }
                )
        if self.wire_format == "tei":
            # TEI answers with a bare array of {"index": n, "score": f}.
            return [
                {"index": row["index"], "score": row["relevance_score"]}
                for row in results
            ]
        return {"results": results}


@pytest.fixture
def fake_rerank_server() -> Iterator[FakeRerankServer]:
    """A fake ``/rerank`` service on localhost; nothing is downloaded."""
    server = FakeRerankServer().start()
    try:
        yield server
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# superseded cases (Leo 2026-11-25, MX18-1 / MX18-2)
# ---------------------------------------------------------------------------


def _load_superseded() -> Any:
    """Load ``_superseded.py`` next to this file, whatever the import mode."""
    path = Path(__file__).with_name("_superseded.py")
    spec = importlib.util.spec_from_file_location("_v08_superseded", path)
    if spec is None or spec.loader is None:  # pragma: no cover - file missing
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pytest_collection_modifyitems(config: Any, items: list[Any]) -> None:
    """Skip every case the registry lists; the test files stay unchanged."""
    registry = _load_superseded()
    here = Path(__file__).resolve().parent
    for item in items:
        path = Path(str(item.fspath)).resolve()
        if path.parent != here:  # only this suite's files
            continue
        function_name = getattr(item, "originalname", None) or item.name
        reason = registry.reason_for(path.name, function_name)
        if reason is not None:
            item.add_marker(pytest.mark.skip(reason=reason))
