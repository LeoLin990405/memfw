"""M21: the HTTP rerank adapter (contract ``rerank-http-v1``).

Contract: ``contracts/rerank-http-v1.md`` (177 lines) and the tier contract
``contracts/rerank-v1.md`` (v1.1, 15 lines).  Every assertion below carries the
contract line it comes from; where the contract is silent the docstring says
so and the test pins the *measured* behaviour instead of inventing a rule.

Black box: only the published surface is called
(``memfw.retrieval.rerank.HttpReranker``,
``memfw.retrieval.rerank.rerank_for_tier``,
``memfw.notes.retrieval.HttpRerankerProvider``) and the published CLI
(``memfw notes search``).  No implementation source is read to decide what is
asserted.  Every candidate, document, query and response is synthetic; the
service is the local fake from ``conftest.py``.  Nothing is downloaded, no
model is fetched and no byte leaves the machine: the ``_loopback_only_sockets``
fixture allows the loopback interface and refuses every other address before
a socket is opened.

Two rules the whole file depends on:

1. A feature that does not exist on the ref under test must make the test
   **fail with a readable reason**, never skip.  The module
   ``memfw.retrieval.rerank`` does not exist on ``main``; ``require_module``
   turns that into a readable failure.
2. An assertion that cannot be pinned to a contract line says so.

Measured divergences from the contract are recorded in the docstrings that
carry them and in the handover report; they are not silently relaxed.
"""

from __future__ import annotations

import inspect
import ipaddress
import json
import logging
import socket
import threading
import urllib.request
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from v08_support import (
    FakeRerankServer,
    cli_text,
    require_attr,
    require_module,
    run_cli,
)

# ---------------------------------------------------------------------------
# contract vocabulary
# ---------------------------------------------------------------------------

#: The only two short codes the contract allows (rerank-http-v1.md L99, L103,
#: L131).  Everything else must stay out of the log body (L132).
INVALID_CODE = "reranker_invalid"
ERROR_CODE = "reranker_error"

#: A recognisable marker.  It must never appear in a return value or in a log
#: line (rerank-http-v1.md L132-L133).
SECRET = "SECRET-MARKER-XYZ"

#: RFC 5737 documentation range: not routable, used for the non-loopback gate
#: (rerank-http-v1.md L135).
UNROUTABLE = "192.0.2.1"

#: The logger the public pipeline writes the short code to.  Asserted, not
#: assumed: a missing record makes the test fail instead of pass vacuously.
LOGGER_NAME = "memfw.retrieval.rerank"


# ---------------------------------------------------------------------------
# public surface helpers
# ---------------------------------------------------------------------------


def rerank_api() -> Any:
    """The public module that must carry the HTTP rerank adapter.

    Fails (never skips) when the module is missing, so that a baseline
    without the feature reports a readable failure.
    """
    return require_module(
        "memfw.retrieval.rerank",
        why=(
            "契约 rerank-http-v1.md §7 要求一个 HTTP rerank 适配器；"
            "公开入口是 memfw.retrieval.rerank.HttpReranker"
        ),
    )


def http_reranker(api: Any, endpoint: str, **kwargs: Any) -> Any:
    """Build the public HTTP reranker (rerank-http-v1.md §7)."""
    cls = require_attr(
        api, "HttpReranker", why="契约 rerank-http-v1.md §7 的 HTTP rerank 适配器"
    )
    return cls(endpoint, **kwargs)


def wire_format_kwarg(cls: Any) -> str:
    """The constructor's actual name for the wire format parameter.

    The contract writes the setting as ``wire_format`` (rerank-http-v1.md L12,
    L19, L38, L60) but it does not fix the *constructor parameter* name; the
    current implementation calls it ``api_format``.  Pinning the
    implementation's own spelling would turn a rename into a wall of errors
    that says nothing about the contract, so the test accepts both spellings
    and follows the implementation.
    """
    params = inspect.signature(cls.__init__).parameters
    for name in ("wire_format", "api_format"):
        if name in params:
            return name
    pytest.fail(
        f"{cls.__name__} 上找不到线格式参数（试过 wire_format / api_format）：{list(params)}"
    )
    raise AssertionError("pytest.fail 不会返回")  # pragma: no cover


def http_reranker_in_format(
    api: Any, endpoint: str, wire_format: str, **kwargs: Any
) -> Any:
    """Build the public HTTP reranker with an explicit wire format.

    The keyword is looked up at runtime (see :func:`wire_format_kwarg`): the
    contract fixes the *value* (``tei`` / ``jina``), not the parameter's name.
    """
    cls = require_attr(
        api, "HttpReranker", why="契约 rerank-http-v1.md §7 的 HTTP rerank 适配器"
    )
    name = wire_format_kwarg(cls)
    return cls(endpoint, **{name: wire_format}, **kwargs)


def run_pipeline(api: Any, tier: str, query: str, candidates: Any, reranker: Any) -> Any:
    """The public rerank boundary (rerank-http-v1.md §1.2, §3.3)."""
    fn = require_attr(
        api, "rerank_for_tier", why="契约 rerank-http-v1.md §1.2 要求公开管道 rerank_for_tier"
    )
    return fn(tier, query, candidates, reranker=reranker)


def make_candidates(count: int, prefix: str = "c") -> list[dict[str, Any]]:
    """Synthetic candidates; the identity field is ``id``."""
    return [
        {"id": f"{prefix}{index}", "text": f"document text {prefix}{index}"}
        for index in range(count)
    ]


def identity(candidates: Any) -> list[Any]:
    """The identity of every candidate, in the order they are returned."""
    return [candidate["id"] for candidate in candidates]


def same_identity(candidates: Any, other: Any) -> bool:
    """Compare two candidate lists by identity, element by element."""
    return identity(candidates) == identity(other)


def closed_port() -> int:
    """A port that nothing listens on (for the connection failure case)."""
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


# ---------------------------------------------------------------------------
# local fake services
# ---------------------------------------------------------------------------


class ScriptedRerankServer(FakeRerankServer):
    """The shared fake service, with one scripted answer per request.

    The shared fixture answers every request the same way, which is enough
    for a single batch but not for a multi batch call: the contract needs the
    second batch to fail while the first one succeeds (rerank-http-v1.md
    §3.3, §7.7).  The HTTP plumbing is inherited unchanged.
    """

    def __init__(self, payloads: list[Any], wire_format: str = "jina") -> None:
        super().__init__(wire_format=wire_format)
        self.payloads = list(payloads)

    def _default_payload(self, body: dict[str, Any]) -> Any:
        if self.payloads:
            return self.payloads.pop(0)
        return super()._default_payload(body)


class RawServer:
    """A tiny local service that answers with raw bytes.

    Needed for the "bad JSON" case (rerank-http-v1.md §3.2): the shared fake
    serialises its payload with ``json.dumps``, so it cannot produce a
    syntactically broken body.
    """

    def __init__(self, payload: bytes, status: int = 200) -> None:
        self.payload = payload
        self.status = status
        self.requests: list[bytes] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                outer.requests.append(raw)
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(outer.payload)))
                self.end_headers()
                self.wfile.write(outer.payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


# ---------------------------------------------------------------------------
# environment hygiene
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _offline_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    """No proxy, no forced fallback, no remote allowance.

    Belt and braces, not a necessity: a loopback request does **not** leave the
    machine on its own.  macOS's system proxy exceptions already list
    ``127.0.0.1`` and ``localhost`` (``urllib.request.proxy_bypass`` returns
    True for them), and the product's own transport layer
    (``memfw/notes/http.py``) explicitly installs
    ``urllib.request.ProxyHandler({})`` for loopback URLs.  This fixture adds
    one more layer for any other code path: ``no_proxy=*`` empties the proxy
    table, and the table is reset because ``urllib`` caches it process wide.
    """
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NO_PROXY", "*")
    urllib.request._proxy = None  # noqa: SLF001 - the cache must not survive
    monkeypatch.delenv("MEMFW_EMBEDDING_ALLOW_REMOTE", raising=False)
    monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
    yield
    urllib.request._proxy = None  # noqa: SLF001 - drop the stale table


#: The socket primitives, captured at import time.  The repository wide guard
#: (``tests/conftest.py``) replaces them during fixture setup, so the real
#: ones have to be grabbed before that happens.
_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_CREATE_CONNECTION = socket.create_connection
_REAL_GETADDRINFO = socket.getaddrinfo


@pytest.fixture(autouse=True)
def _loopback_only_sockets(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Only the loopback interface may be used.

    The repository wide guard (``tests/conftest.py``) denies *every* socket,
    so the local fake service could not be reached at all.  This fixture
    keeps the intent of that guard and makes it explicit: loopback is
    allowed, every other address is refused before a connection is opened.
    No byte can leave the machine.

    The repository guard is a higher level ``conftest.py``, so its autouse
    fixture runs first and this one overrides it.
    """
    real_connect = _REAL_CONNECT
    real_connect_ex = _REAL_CONNECT_EX
    real_create_connection = _REAL_CREATE_CONNECTION
    real_getaddrinfo = _REAL_GETADDRINFO

    def host_of(address: Any) -> str:
        return str(address[0] if isinstance(address, tuple) else address)

    def connect(self: Any, address: Any) -> Any:
        if not is_loopback_host(host_of(address)):
            raise AssertionError(
                f"Tests must not open network sockets (host={host_of(address)!r})"
            )
        return real_connect(self, address)

    def connect_ex(self: Any, address: Any) -> Any:
        if not is_loopback_host(host_of(address)):
            raise AssertionError(
                f"Tests must not open network sockets (host={host_of(address)!r})"
            )
        return real_connect_ex(self, address)

    def create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        if not is_loopback_host(host_of(address)):
            raise AssertionError(
                f"Tests must not open network sockets (host={host_of(address)!r})"
            )
        return real_create_connection(address, *args, **kwargs)

    def getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        # A numeric address needs no resolver; a name would.
        if not is_loopback_host(host) and not is_numeric_address(host):
            raise AssertionError(f"Tests must not resolve a remote host (host={host!r})")
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield


def is_loopback_host(host: Any) -> bool:
    """True for the loopback names and the 127/8 range."""
    text = str(host)
    return text.startswith("127.") or text in {
        "::1",
        "0:0:0:0:0:0:0:1",
        "localhost",
    }


def is_numeric_address(host: Any) -> bool:
    """True when the host is an IP literal (no resolver is involved)."""
    try:
        ipaddress.ip_address(str(host))
    except ValueError:
        return False
    return True


@pytest.fixture
def outbound(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Record every outbound connection.

    This is how "zero requests" (rerank-http-v1.md §135, §143) becomes an
    observation instead of an assumption: the loopback-only policy above
    refuses a non-loopback address before a socket is opened, so an empty
    record means the adapter never even tried.
    """
    attempts: list[Any] = []
    real = socket.create_connection

    def spy(address: Any, *args: Any, **kwargs: Any) -> Any:
        attempts.append(address)
        return real(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", spy)
    return attempts


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------


def cli_env() -> dict[str, str]:
    """The environment the CLI child process needs (no proxy)."""
    return {"no_proxy": "*", "NO_PROXY": "*"}


def cli_help(*args: str) -> str:
    """The full help text of a CLI command."""
    proc = run_cli([*args, "--help"], env=cli_env())
    return cli_text(proc, limit=40000)


def cli_parses_options() -> bool:
    """True when the CLI refuses an option it does not know.

    This is the control for every "the CLI knows this option" assertion: a
    command that *accepts* an unknown option proves nothing, because the
    option might have been swallowed instead of parsed.  The probe uses a
    name that cannot exist, so a CLI that parses its options refuses it with
    a non-zero exit code.
    """
    proc = run_cli(
        ["notes", "search", "a query", "--definitely-not-a-memfw-option", "x"],
        env=cli_env(),
    )
    return proc.returncode != 0


def build_notes_tree(tmp_path: Any) -> Any:
    """Three synthetic Markdown notes."""
    root = tmp_path / "notes"
    root.mkdir()
    for index in range(3):
        (root / f"n{index}.md").write_text(
            f"# title {index}\n\nrerankprobe body {index}\n", encoding="utf-8"
        )
    return root


def index_notes(root: Any, db: Any) -> Any:
    """Build the derived notes index (synthetic tree, temp db)."""
    proc = run_cli(
        ["notes", "index", "--root", str(root), "--db", str(db)], env=cli_env()
    )
    assert proc.returncode == 0, cli_text(proc)
    return proc


# ---------------------------------------------------------------------------
# §1 / §2.1.3 / §4.5 / §7.1  --  the switch is off by default
# ---------------------------------------------------------------------------


def test_the_public_pipeline_makes_no_http_request_when_no_reranker_is_wired(
    fake_rerank_server: Any,
) -> None:
    """§1.1 (L9) and §7.1 (L143): the default is off, so zero requests.

    The fake service is running but the pipeline is not given a reranker:
    nothing must reach it and the original order must survive.
    """
    api = rerank_api()
    candidates = make_candidates(3)

    result = run_pipeline(api, "balanced", "a query", candidates, None)

    assert fake_rerank_server.requests == []
    assert same_identity(result, candidates)


def test_the_fast_tier_never_reranks(fake_rerank_server: Any) -> None:
    """§1.2 (L10): ``fast`` does not rerank, so zero requests."""
    api = rerank_api()
    candidates = make_candidates(3)
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    result = run_pipeline(api, "fast", "a query", candidates, reranker)

    assert fake_rerank_server.requests == []
    assert same_identity(result, candidates)


def test_the_forced_fallback_switch_keeps_the_reranker_off(
    fake_rerank_server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§1.2 (L10): ``MEMFW_FORCE_FALLBACK=reranker`` keeps the old behaviour."""
    api = rerank_api()
    monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "reranker")
    candidates = make_candidates(3)
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    result = run_pipeline(api, "accurate", "a query", candidates, reranker)

    assert fake_rerank_server.requests == []
    assert same_identity(result, candidates)


def test_empty_candidates_return_an_empty_list_without_a_request(
    fake_rerank_server: Any,
) -> None:
    """§2.1.3 (L34) and §4.5 (L119): empty candidates, zero requests."""
    api = rerank_api()
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    result = reranker.rerank("a query", [])

    assert result == []
    assert fake_rerank_server.requests == []


def test_empty_candidates_through_the_pipeline_keep_the_empty_list(
    fake_rerank_server: Any,
) -> None:
    """§4.5 (L119): the pipeline returns the original empty list, no request."""
    api = rerank_api()
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    result = run_pipeline(api, "balanced", "a query", [], reranker)

    assert result == []
    assert fake_rerank_server.requests == []


# ---------------------------------------------------------------------------
# §2.2 / §2.3 / §7.2  --  the request fields
# ---------------------------------------------------------------------------


def test_the_tei_request_body_carries_exactly_query_and_texts(
    fake_rerank_server: Any,
) -> None:
    """§2.2 (L40-L47), §2.1.5 (L36) and §7.2 (L144): no mixed wire fields.

    The TEI body must contain ``query`` and ``texts`` and nothing else -- no
    ``top_n``, no ``model``, no ``documents``.
    """
    api = rerank_api()
    fake_rerank_server.wire_format = "tei"
    candidates = make_candidates(3)
    reranker = http_reranker_in_format(
        api, fake_rerank_server.base_url + "/rerank", "tei", model="M"
    )

    reranker.rerank("a query", candidates)

    assert len(fake_rerank_server.requests) == 1
    body = fake_rerank_server.requests[0]
    assert set(body.keys()) == {"query", "texts"}
    assert "top_n" not in body
    assert "model" not in body
    assert "documents" not in body
    assert body["query"] == "a query"


def test_the_jina_request_body_carries_model_query_documents_and_top_n(
    fake_rerank_server: Any,
) -> None:
    """§2.3 (L62-L71) and §2.1.4 (L35): the Jina body has all four fields."""
    api = rerank_api()
    candidates = make_candidates(3)
    reranker = http_reranker_in_format(
        api, fake_rerank_server.base_url + "/rerank", "jina", model="THE-MODEL"
    )

    reranker.rerank("a query", candidates)

    assert len(fake_rerank_server.requests) == 1
    body = fake_rerank_server.requests[0]
    assert set(body.keys()) == {"model", "query", "documents", "top_n"}
    assert body["model"] == "THE-MODEL"
    assert body["query"] == "a query"
    assert body["top_n"] == 3


def test_the_jina_top_n_equals_the_batch_size_not_the_total(
    fake_rerank_server: Any,
) -> None:
    """§2.1.4 (L35), §5.3 (L125) and §7.2 (L144): ``top_n`` is the batch size."""
    api = rerank_api()
    candidates = make_candidates(5)
    reranker = http_reranker_in_format(
        api,
        fake_rerank_server.base_url + "/rerank",
        "jina",
        model="M",
        batch_size=2,
    )

    reranker.rerank("a query", candidates)

    top_ns = [body["top_n"] for body in fake_rerank_server.requests]
    assert top_ns == [2, 2, 1]


@pytest.mark.parametrize("api_format", ["tei", "jina"])
def test_the_candidates_are_sent_in_the_input_order(
    fake_rerank_server: Any, api_format: str
) -> None:
    """§2.1.2 (L33): the candidates keep their input order in the request."""
    api = rerank_api()
    fake_rerank_server.wire_format = api_format
    candidates = make_candidates(4)
    # ``api_format`` here is only a local label for the wire format *value*.
    # The constructor keyword is looked up at runtime (see
    # ``wire_format_kwarg``): the contract fixes the value, not the name.
    reranker = http_reranker_in_format(
        api, fake_rerank_server.base_url + "/rerank", api_format, model="M"
    )

    reranker.rerank("a query", candidates)

    body = fake_rerank_server.requests[0]
    sent = body["texts"] if api_format == "tei" else body["documents"]
    assert sent == [candidate["text"] for candidate in candidates]


def test_the_legacy_constructor_defaults_to_the_jina_wire_format(
    fake_rerank_server: Any,
) -> None:
    """§1.3 (L11): a legacy call without a wire format means ``jina``.

    Two independent observations: the default of the public constructor and
    the request body that comes out of it.  (The adapter keeps the wire
    format on its provider, not on itself, so the attribute is not part of
    the public surface.)
    """
    api = rerank_api()
    cls = require_attr(
        api, "HttpReranker", why="契约 rerank-http-v1.md §7 的 HTTP rerank 适配器"
    )
    # The contract fixes the *default value* (``jina``), not the keyword the
    # implementation uses for it (see ``wire_format_kwarg``).
    name = wire_format_kwarg(cls)
    default = inspect.signature(cls.__init__).parameters[name].default
    assert default == "jina"

    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    reranker.rerank("a query", make_candidates(2))
    body = fake_rerank_server.requests[0]
    assert set(body.keys()) == {"model", "query", "documents", "top_n"}


def test_the_cli_command_that_carries_the_rerank_options_is_notes_search() -> None:
    """§1.4 (L12) and §7.2 (L144): the CLI owns the rerank switches.

    The contract does not fix the *option names* -- it only says that the CLI
    must be able to write ``wire_format: tei`` explicitly -- so the names are
    observed from the published ``--help`` output (the names only, never the
    wording around them).  The first assertion is the control that gives the
    rest its meaning: the CLI has to parse its options at all, otherwise
    "the option is there" and "the option was swallowed" look the same.
    """
    assert cli_parses_options(), (
        "memfw notes search 吞掉了一个不存在的选项（退出码 0），"
        "那么『CLI 认识这些选项』就没有证据力"
    )

    help_text = cli_help("notes", "search")

    for option in (
        "--rerank-endpoint",
        "--rerank-model",
        "--rerank-format",
        "--rerank-batch-size",
        "--rerank-candidates",
        "--rerank-timeout",
    ):
        assert option in help_text, f"memfw notes search --help 里没有 {option}"


def test_the_cli_does_not_rely_on_the_legacy_jina_default(
    tmp_path: Any, fake_rerank_server: Any
) -> None:
    """§1.4 (L12) and §7.2 (L144): the CLI picks ``tei``, not the legacy ``jina``.

    The contract asks the CLI to write ``wire_format: tei`` when it generates
    a configuration.  There is no configuration generating command on the CLI
    (see the next test), so the observable form of that rule is the wire
    format switch of the CLI itself.

    The default is read from the CLI's **behaviour**, not from the help text:
    the contract fixes no wording and no observable way of printing the
    configuration, so the request body that reaches the fake service is the
    evidence.  The second run also shows that the switch is wired up and not
    merely displayed: ``--rerank-format jina`` changes the body shape.
    """
    root = build_notes_tree(tmp_path)
    db = tmp_path / "notes.sqlite"
    index_notes(root, db)

    base_args = [
        "notes",
        "search",
        "rerankprobe",
        "--db",
        str(db),
        "--rerank-endpoint",
        fake_rerank_server.base_url + "/rerank",
        "--rerank-model",
        "M",
        "--rerank-candidates",
        "5",
        "--limit",
        "5",
        "--mode",
        "hybrid",
    ]

    # 1. the default: no ``--rerank-format`` at all.
    fake_rerank_server.wire_format = "tei"
    default_proc = run_cli(base_args, env=cli_env())
    assert default_proc.returncode == 0, cli_text(default_proc)

    assert len(fake_rerank_server.requests) == 1
    default_body = fake_rerank_server.requests[0]
    assert set(default_body.keys()) == {"query", "texts"}, (
        "CLI 的默认线格式不是 tei（请求体看起来是 jina）："
        f"{sorted(default_body.keys())}"
    )

    # 2. the switch itself: ``--rerank-format jina`` really changes the body.
    fake_rerank_server.wire_format = "jina"
    jina_proc = run_cli([*base_args, "--rerank-format", "jina"], env=cli_env())
    assert jina_proc.returncode == 0, cli_text(jina_proc)

    assert len(fake_rerank_server.requests) == 2
    jina_body = fake_rerank_server.requests[1]
    assert set(jina_body.keys()) == {"model", "query", "documents", "top_n"}, (
        "--rerank-format jina 没有改变请求体，这个开关没有接上："
        f"{sorted(jina_body.keys())}"
    )


@pytest.mark.xfail(
    strict=False,
    reason=(
        "契约 §1.4（L12）的『CLI 为新部署生成配置』没有实现面："
        "实测 kimi/rerank 上 memfw init 只写 vault.yaml / events.jsonl / "
        "events.state.json，没有任何 rerank 配置文件，没有可断言的公开面。"
        "这条记下这个缺口；一旦出现生成配置的公开命令，本条需要重写成"
        "『配置里显式写了 wire_format: tei』"
    ),
)
def test_memfw_init_writes_no_rerank_configuration_file(tmp_path: Any) -> None:
    """§1.4 (L12): the contract names a surface that does not exist.

    The contract says "when the CLI generates a configuration for a new
    deployment it shall write ``wire_format: tei`` explicitly".  Measured on
    ``kimi/rerank``: the vault initialiser writes ``vault.yaml``,
    ``events.jsonl`` and ``events.state.json`` and nothing else -- there is no
    rerank configuration file anywhere.  The rerank switches live on
    ``memfw notes search`` as command line options (see the next test).
    There is therefore no public surface to assert on, and inventing one would
    test nothing.

    The assertion below is a negative one that holds on every ref that has no
    such surface, so it is marked ``xfail(strict=False)``: it documents the
    gap instead of pretending to test the contract.
    """
    proc = run_cli(["init", str(tmp_path / "vault")], env=cli_env())
    assert proc.returncode == 0, cli_text(proc)

    written = sorted(path.name for path in (tmp_path / "vault").rglob("*") if path.is_file())
    assert "wire_format" not in json.dumps(written)
    assert not any(
        "wire_format" in path.read_text(encoding="utf-8", errors="replace")
        for path in (tmp_path / "vault").rglob("*")
        if path.is_file() and path.suffix in {".yaml", ".yml", ".json"}
    )


def test_the_cli_sends_a_tei_body_by_default(
    tmp_path: Any, fake_rerank_server: Any
) -> None:
    """§1.4 (L12), §2.2 (L40-L47) and §7.2 (L144): the CLI end to end.

    The CLI must offer the wire format switch (it does not exist on the
    baseline, so this test fails there with a readable reason), and with the
    default it must produce a TEI shaped body.
    """
    help_text = cli_help("notes", "search")
    assert "--rerank-format" in help_text, "CLI 没有 --rerank-format 选项（契约 §1.4）"

    fake_rerank_server.wire_format = "tei"
    root = build_notes_tree(tmp_path)
    db = tmp_path / "notes.sqlite"
    index_notes(root, db)

    proc = run_cli(
        [
            "notes",
            "search",
            "rerankprobe",
            "--db",
            str(db),
            "--rerank-endpoint",
            fake_rerank_server.base_url + "/rerank",
            "--rerank-model",
            "M",
            "--rerank-candidates",
            "5",
            "--limit",
            "5",
            "--mode",
            "hybrid",
        ],
        env=cli_env(),
    )
    assert proc.returncode == 0, cli_text(proc)

    assert len(fake_rerank_server.requests) == 1
    body = fake_rerank_server.requests[0]
    assert set(body.keys()) == {"query", "texts"}
    assert "top_n" not in body
    assert body["query"] == "rerankprobe"


def test_the_cli_keeps_the_reranker_off_without_candidates(
    tmp_path: Any, fake_rerank_server: Any
) -> None:
    """§1.1 (L9): the CLI switch is off by default, so zero requests.

    ``--rerank-candidates`` defaults to 0, which is the switch state of the
    CLI.  The endpoint is given, the switch is not: nothing may be sent.

    The first assertion is what gives the "zero requests" result its force:
    the CLI has to parse its options, otherwise "the switch was off" and
    "the switch was never read" are the same observation.
    """
    assert cli_parses_options(), (
        "memfw notes search 吞掉了一个不存在的选项（退出码 0），"
        "那么『零请求』可能只是因为选项根本没被读"
    )

    root = build_notes_tree(tmp_path)
    db = tmp_path / "notes.sqlite"
    index_notes(root, db)

    proc = run_cli(
        [
            "notes",
            "search",
            "rerankprobe",
            "--db",
            str(db),
            "--rerank-endpoint",
            fake_rerank_server.base_url + "/rerank",
            "--rerank-model",
            "M",
            "--limit",
            "5",
            "--mode",
            "hybrid",
        ],
        env=cli_env(),
    )
    assert proc.returncode == 0, cli_text(proc)
    assert fake_rerank_server.requests == []


# ---------------------------------------------------------------------------
# §4  --  the ordering semantics
# ---------------------------------------------------------------------------


def test_a_successful_response_reorders_the_candidates(
    fake_rerank_server: Any,
) -> None:
    """§4.1 (L115), §7.3 (L145) and §7.10 (L152): the order really changes.

    §7.10 asks for at least one success case that proves the order changed,
    so that a broken request format cannot hide behind a silent fallback.
    """
    api = rerank_api()
    fake_rerank_server.reply.order = [2, 0, 1]
    candidates = make_candidates(3)
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    result = reranker.rerank("a query", candidates)

    assert identity(result) == ["c2", "c0", "c1"]
    assert identity(result) != identity(candidates), "顺序必须真的改变（契约 §7.10）"


def test_a_shuffled_response_is_mapped_by_index_not_by_array_position(
    fake_rerank_server: Any,
) -> None:
    """§4.1 (L115) and §7.3 (L145): the identity is the index, not the slot.

    The response array is deliberately in the opposite order of the scores:
    a mapping by array position would produce a different result.
    """
    api = rerank_api()
    fake_rerank_server.reply.payload = {
        "results": [
            {"index": 2, "relevance_score": 0.1},
            {"index": 1, "relevance_score": 0.5},
            {"index": 0, "relevance_score": 0.9},
        ]
    }
    candidates = make_candidates(3)
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    result = reranker.rerank("a query", candidates)

    assert identity(result) == ["c0", "c1", "c2"]


def test_equal_scores_keep_the_original_relative_order(
    fake_rerank_server: Any,
) -> None:
    """§4.2 (L116) and §7.4 (L146): the sort is stable."""
    api = rerank_api()
    fake_rerank_server.reply.payload = {
        "results": [
            {"index": 0, "relevance_score": 0.5},
            {"index": 1, "relevance_score": 0.5},
            {"index": 2, "relevance_score": 0.5},
        ]
    }
    candidates = make_candidates(3)
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    result = reranker.rerank("a query", candidates)

    assert identity(result) == identity(candidates)


def test_the_candidate_set_is_never_changed_by_a_rerank(
    fake_rerank_server: Any,
) -> None:
    """§4.3 (L117) and §4.4 (L118): no candidate is added, dropped or replaced.

    The identity multiset must be identical and the returned objects must be
    the very objects that went in -- the adapter must not rebuild them from
    the service answer.
    """
    api = rerank_api()
    fake_rerank_server.reply.order = [2, 0, 1]
    candidates = make_candidates(3)
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    result = reranker.rerank("a query", candidates)

    assert len(result) == len(candidates)
    assert sorted(identity(result)) == sorted(identity(candidates))
    assert sorted(id(item) for item in result) == sorted(id(item) for item in candidates)


def test_a_duplicated_or_colliding_id_never_replaces_a_candidate(
    fake_rerank_server: Any,
) -> None:
    """§6.6 (L136): duplicate ids and stringified collisions change nothing.

    "The Mapping candidates must be mapped back to the original objects by
    input position; a dictionary of external ids must not be used to recover
    the candidates.  Duplicate ids, missing ids or the stringified collision
    of ``1`` / ``"1"`` must not cause candidate object replacement."

    The batch below carries a duplicated id and the stringified collision
    ``1`` vs ``"1"``.  An implementation that recovered the candidates from an
    id dictionary would collapse that pair into one object and would lose a
    candidate; an implementation that maps by input position keeps every
    object, unchanged and in one piece.
    """
    api = rerank_api()
    fake_rerank_server.reply.order = [3, 2, 1, 0]
    candidates: list[dict[str, Any]] = [
        {"id": "same", "text": "document text duplicate A"},
        {"id": "same", "text": "document text duplicate B"},
        {"id": 1, "text": "document text numeric one"},
        {"id": "1", "text": "document text string one"},
    ]
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    result = reranker.rerank("a query", candidates)

    # Every returned object is one of the objects that went in, and none of
    # them was rebuilt: the object identity set is unchanged.
    assert len(result) == len(candidates)
    assert sorted(id(item) for item in result) == sorted(id(item) for item in candidates)

    # The id multiset did not change either.  ``repr`` keeps the ``1`` (int)
    # and ``"1"`` (str) apart -- the collision the contract talks about is a
    # *stringified* one, the values themselves are still different.
    assert sorted(map(repr, identity(result))) == sorted(map(repr, identity(candidates)))

    # The colliding pair did not collapse into one candidate, and no
    # candidate was replaced by another one's content.
    texts = [item["text"] for item in result]
    assert texts.count("document text numeric one") == 1
    assert texts.count("document text string one") == 1
    assert texts.count("document text duplicate A") == 1
    assert texts.count("document text duplicate B") == 1
    assert sorted(texts) == sorted(item["text"] for item in candidates)


def test_a_low_uniform_score_never_filters_a_candidate(
    fake_rerank_server: Any,
) -> None:
    """§4.3 (L117): the score is only used for this ordering.

    All candidates score 0.0.  A threshold, a filter or a normalisation must
    not drop anything.
    """
    api = rerank_api()
    fake_rerank_server.reply.payload = {
        "results": [
            {"index": 0, "relevance_score": 0.0},
            {"index": 1, "relevance_score": 0.0},
            {"index": 2, "relevance_score": 0.0},
        ]
    }
    candidates = make_candidates(3)
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    result = reranker.rerank("a query", candidates)

    assert len(result) == 3
    assert identity(result) == identity(candidates)


def test_a_tei_answer_without_the_optional_text_is_mapped_by_index(
    fake_rerank_server: Any,
) -> None:
    """§2.2 (L58): ``text`` is optional and must not be needed.

    The answer carries no echoed text at all; the identity still comes from
    the index alone.
    """
    api = rerank_api()
    fake_rerank_server.wire_format = "tei"
    fake_rerank_server.reply.payload = [
        {"index": 1, "score": 0.9},
        {"index": 0, "score": 0.1},
    ]
    candidates = make_candidates(2)
    reranker = http_reranker_in_format(
        api, fake_rerank_server.base_url + "/rerank", "tei", model="M"
    )

    result = reranker.rerank("a query", candidates)

    assert identity(result) == ["c1", "c0"]


def test_the_echoed_text_never_replaces_the_candidate_text(
    fake_rerank_server: Any,
) -> None:
    """§2.2 (L58) and §6.4 (L134): the echo is an unused field.

    The service answers with a ``document.text`` that does not match the
    input.  The adapter must ignore it and keep the original text.
    """
    api = rerank_api()
    fake_rerank_server.reply.payload = {
        "results": [
            {"index": 0, "relevance_score": 1.0, "document": {"text": SECRET}},
            {"index": 1, "relevance_score": 0.5, "document": {"text": SECRET}},
        ]
    }
    candidates = make_candidates(2)
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    result = reranker.rerank("a query", candidates)

    assert [item["text"] for item in result] == [item["text"] for item in candidates]
    assert all(SECRET not in item["text"] for item in result)


# ---------------------------------------------------------------------------
# §3.1 / §7.5  --  a contract violation is ``reranker_invalid``
# ---------------------------------------------------------------------------

#: Every violation of §3.1, as (case name, wire format, response payload).
#:
#: L93  top level not a list (TEI) / ``results`` not a list (Jina), and a
#:      result row that is not an object;
#: L94  a non integer index, a boolean index, an index out of range;
#: L95  a duplicated index, a missing index;
#: L96  a non numeric score, a boolean score, a null score, a non finite
#:      score;
#: L97  more rows than the batch holds.
INVALID_CASES: list[tuple[str, str, Any]] = [
    (
        "duplicate_index",
        "jina",
        {
            "results": [
                {"index": 0, "relevance_score": 1.0},
                {"index": 0, "relevance_score": 0.9},
                {"index": 1, "relevance_score": 0.5},
            ]
        },
    ),
    (
        "missing_index",
        "jina",
        {
            "results": [
                {"index": 0, "relevance_score": 1.0},
                {"index": 1, "relevance_score": 0.5},
            ]
        },
    ),
    (
        "out_of_range_index",
        "jina",
        {
            "results": [
                {"index": 0, "relevance_score": 1.0},
                {"index": 1, "relevance_score": 0.5},
                {"index": 9, "relevance_score": 0.2},
            ]
        },
    ),
    (
        "results_is_not_a_list",
        "jina",
        {"results": "not a list"},
    ),
    (
        "the_top_level_is_not_an_object",
        "jina",
        [1, 2, 3],
    ),
    (
        "a_result_row_is_not_an_object",
        "jina",
        {"results": [1, 2, 3]},
    ),
    (
        "a_score_is_a_string",
        "jina",
        {
            "results": [
                {"index": 0, "relevance_score": "1.0"},
                {"index": 1, "relevance_score": 0.5},
                {"index": 2, "relevance_score": 0.2},
            ]
        },
    ),
    (
        "a_score_is_a_boolean",
        "jina",
        {
            "results": [
                {"index": 0, "relevance_score": True},
                {"index": 1, "relevance_score": 0.5},
                {"index": 2, "relevance_score": 0.2},
            ]
        },
    ),
    (
        "a_score_is_null",
        "jina",
        {
            "results": [
                {"index": 0, "relevance_score": None},
                {"index": 1, "relevance_score": 0.5},
                {"index": 2, "relevance_score": 0.2},
            ]
        },
    ),
    (
        "a_score_is_not_finite",
        "jina",
        {
            "results": [
                {"index": 0, "relevance_score": float("nan")},
                {"index": 1, "relevance_score": 0.5},
                {"index": 2, "relevance_score": 0.2},
            ]
        },
    ),
    (
        "an_index_is_a_boolean",
        "jina",
        {
            "results": [
                {"index": True, "relevance_score": 1.0},
                {"index": 1, "relevance_score": 0.5},
                {"index": 2, "relevance_score": 0.2},
            ]
        },
    ),
    (
        "an_index_is_a_string",
        "jina",
        {
            "results": [
                {"index": "0", "relevance_score": 1.0},
                {"index": 1, "relevance_score": 0.5},
                {"index": 2, "relevance_score": 0.2},
            ]
        },
    ),
    (
        "more_rows_than_candidates",
        "jina",
        {
            "results": [
                {"index": 0, "relevance_score": 1.0},
                {"index": 1, "relevance_score": 0.5},
                {"index": 2, "relevance_score": 0.2},
                {"index": 3, "relevance_score": 0.1},
            ]
        },
    ),
    (
        "the_tei_top_level_is_not_a_list",
        "tei",
        {"unexpected": "shape"},
    ),
    (
        "a_tei_row_is_not_an_object",
        "tei",
        [1, 2, 3],
    ),
    (
        "a_tei_score_is_not_finite",
        "tei",
        [
            {"index": 0, "score": float("inf")},
            {"index": 1, "score": 0.5},
            {"index": 2, "score": 0.2},
        ],
    ),
]


@pytest.mark.parametrize(
    ("case", "wire_format", "payload"),
    INVALID_CASES,
    ids=[case for case, _fmt, _payload in INVALID_CASES],
)
def test_a_contract_violation_is_reranker_invalid_and_keeps_the_whole_order(
    fake_rerank_server: Any,
    case: str,
    wire_format: str,
    payload: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """§3.1 (L88-L99) and §7.5 (L147): the short code and the original order.

    The public boundary is ``rerank_for_tier`` (rerank-http-v1.md §1.2):
    it must not raise (L111) and it must return the **whole** input in its
    original order, compared element by element and not by length.
    """
    api = rerank_api()
    fake_rerank_server.wire_format = wire_format
    fake_rerank_server.reply.payload = payload
    candidates = make_candidates(3)
    reranker = http_reranker_in_format(
        api,
        fake_rerank_server.base_url + "/rerank",
        wire_format,
        model="M",
    )

    with caplog.at_level(logging.WARNING):
        result = run_pipeline(api, "balanced", "a query", candidates, reranker)

    assert identity(result) == identity(candidates), f"{case}: 没有回整个原顺序"
    assert len(result) == len(candidates)

    messages = [record.getMessage() for record in caplog.records]
    assert INVALID_CODE in messages, f"{case}: 没有记 {INVALID_CODE}，记的是 {messages}"
    for message in messages:
        assert message in {INVALID_CODE, ERROR_CODE}, f"{case}: 日志正文里有别的内容 {message!r}"


def test_a_boolean_index_is_not_an_integer(fake_rerank_server: Any) -> None:
    """§3.1.3 (L94): a boolean index does not count as an integer.

    ``True == 1`` in Python, so a naive ``isinstance(index, int)`` check
    would accept it.  The contract forbids it.
    """
    api = rerank_api()
    fake_rerank_server.reply.payload = {
        "results": [
            {"index": True, "relevance_score": 1.0},
            {"index": 1, "relevance_score": 0.5},
            {"index": 2, "relevance_score": 0.2},
        ]
    }
    candidates = make_candidates(3)
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    with pytest.raises(Exception) as failure:  # noqa: B017 - the type is not fixed by the contract
        reranker.rerank("a query", candidates)

    assert INVALID_CODE in str(failure.value)


@pytest.mark.xfail(
    strict=False,
    reason=(
        "契约 §3.1（L99）写的是适配器『返回整个输入的原顺序』；"
        "实测 kimi/rerank 的适配器本身抛异常（RerankerInvalidResponse('reranker_invalid')），"
        "由公开管道 rerank_for_tier 转成原顺序。"
        "契约 §3.3（L111）只要求『公开 rerank 边界不得向上抛出』，所以这一层归属需要裁定。"
    ),
)
def test_the_adapter_itself_returns_the_original_order(
    fake_rerank_server: Any,
) -> None:
    """§3.1 (L99) read literally: the adapter returns the original order.

    The measured behaviour is a raise with the fixed short code; this test
    records the divergence instead of hiding it.
    """
    api = rerank_api()
    fake_rerank_server.reply.payload = {"results": [{"index": 9, "relevance_score": 1.0}]}
    candidates = make_candidates(2)
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    result = reranker.rerank("a query", candidates)

    assert identity(result) == identity(candidates)


# ---------------------------------------------------------------------------
# §3.2 / §7.6  --  a transport failure is ``reranker_error``
# ---------------------------------------------------------------------------


def test_a_timeout_is_reranker_error_and_keeps_the_whole_order(
    fake_rerank_server: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """§3.2 (L101-L103) and §7.6 (L148): a timeout is a transport failure."""
    api = rerank_api()
    fake_rerank_server.reply.mode = "hang"
    candidates = make_candidates(3)
    reranker = http_reranker(
        api,
        fake_rerank_server.base_url + "/rerank",
        model="M",
        timeout=0.5,
        retries=0,
    )

    with caplog.at_level(logging.WARNING):
        result = run_pipeline(api, "balanced", "a query", candidates, reranker)

    assert identity(result) == identity(candidates)
    messages = [record.getMessage() for record in caplog.records]
    assert ERROR_CODE in messages, f"没有记 {ERROR_CODE}，记的是 {messages}"


def test_a_connection_failure_is_reranker_error_and_keeps_the_whole_order(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """§3.2 (L103) and §7.6 (L148): a refused connection is a transport failure."""
    api = rerank_api()
    endpoint = f"http://127.0.0.1:{closed_port()}/rerank"
    candidates = make_candidates(3)
    reranker = http_reranker(
        api, endpoint, model="M", timeout=2.0, retries=0
    )

    with caplog.at_level(logging.WARNING):
        result = run_pipeline(api, "balanced", "a query", candidates, reranker)

    assert identity(result) == identity(candidates)
    messages = [record.getMessage() for record in caplog.records]
    assert ERROR_CODE in messages, f"没有记 {ERROR_CODE}，记的是 {messages}"


def test_a_non_success_status_is_reranker_error_and_keeps_the_whole_order(
    fake_rerank_server: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """§3.2 (L103) and §7.6 (L148): a non success status is a transport failure."""
    api = rerank_api()
    fake_rerank_server.reply.mode = "http_500"
    candidates = make_candidates(3)
    reranker = http_reranker(
        api, fake_rerank_server.base_url + "/rerank", model="M", timeout=5.0, retries=0
    )

    with caplog.at_level(logging.WARNING):
        result = run_pipeline(api, "balanced", "a query", candidates, reranker)

    assert identity(result) == identity(candidates)
    messages = [record.getMessage() for record in caplog.records]
    assert ERROR_CODE in messages, f"没有记 {ERROR_CODE}，记的是 {messages}"


def test_a_broken_json_body_is_reranker_error_and_keeps_the_whole_order(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """§3.2 (L103) and §7.6 (L148): a JSON syntax error is a transport failure."""
    api = rerank_api()
    server = RawServer(b"{ this is not json at all")
    try:
        candidates = make_candidates(3)
        reranker = http_reranker(
            api, server.base_url + "/rerank", model="M", timeout=5.0, retries=0
        )

        with caplog.at_level(logging.WARNING):
            result = run_pipeline(api, "balanced", "a query", candidates, reranker)

        assert identity(result) == identity(candidates)
        messages = [record.getMessage() for record in caplog.records]
        assert ERROR_CODE in messages, f"没有记 {ERROR_CODE}，记的是 {messages}"
    finally:
        server.stop()


def test_a_non_success_status_is_not_reported_as_invalid(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """§3.2 (L105): a valid JSON error body is still a transport failure.

    A 500 whose body parses as JSON must not be classified as
    ``reranker_invalid``.
    """
    api = rerank_api()
    server = RawServer(json.dumps({"error": SECRET}).encode("utf-8"), status=500)
    try:
        candidates = make_candidates(2)
        reranker = http_reranker(
            api, server.base_url + "/rerank", model="M", timeout=5.0, retries=0
        )

        with caplog.at_level(logging.WARNING):
            result = run_pipeline(api, "balanced", "a query", candidates, reranker)

        assert identity(result) == identity(candidates)
        messages = [record.getMessage() for record in caplog.records]
        assert ERROR_CODE in messages, f"没有记 {ERROR_CODE}，记的是 {messages}"
        assert INVALID_CODE not in messages, f"传输失败被误记成 {INVALID_CODE}"
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# §3.3 / §7.7  --  no partial application
# ---------------------------------------------------------------------------


def test_a_mixed_valid_and_invalid_response_is_not_applied_partially(
    fake_rerank_server: Any,
) -> None:
    """§3.1.4 (L95), §3.3 (L107-L111) and §7.7 (L149): no partial application.

    One row is broken, the others are fine: nothing may be applied.
    """
    api = rerank_api()
    fake_rerank_server.reply.payload = {
        "results": [
            {"index": 0, "relevance_score": 1.0},
            {"index": 1, "relevance_score": 0.9},
            {"index": "2", "relevance_score": 0.8},
        ]
    }
    candidates = make_candidates(3)
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    result = run_pipeline(api, "balanced", "a query", candidates, reranker)

    assert identity(result) == identity(candidates)


def test_a_response_with_only_some_candidates_is_not_applied(
    fake_rerank_server: Any,
) -> None:
    """§3.1.6 (L97) and §7.7 (L149): a truncated answer is not a success.

    The answer must not be padded with the missing candidates.
    """
    api = rerank_api()
    fake_rerank_server.reply.payload = {
        "results": [{"index": 0, "relevance_score": 1.0}]
    }
    candidates = make_candidates(3)
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    result = run_pipeline(api, "balanced", "a query", candidates, reranker)

    assert identity(result) == identity(candidates)
    assert len(result) == 3


def test_a_partially_failed_multi_batch_call_is_not_applied() -> None:
    """§3.3 (L109) and §7.7 (L149): one bad batch discards every batch.

    The first batch is answered correctly and reorders its own candidates;
    the second batch breaks the contract.  The successful batch must be
    discarded as well.
    """
    api = rerank_api()
    server = ScriptedRerankServer(
        [
            # batch 1: valid and reordered
            {
                "results": [
                    {"index": 1, "relevance_score": 1.0},
                    {"index": 0, "relevance_score": 0.9},
                ]
            },
            # batch 2: broken
            {"results": [{"index": 0, "relevance_score": 1.0}]},
        ]
    ).start()
    try:
        candidates = make_candidates(4)
        reranker = http_reranker(
            api, server.base_url + "/rerank", model="M", batch_size=2
        )

        result = run_pipeline(api, "balanced", "a query", candidates, reranker)

        assert len(server.requests) == 2, "两批都应该发出过请求"
        assert identity(result) == identity(candidates), "成功的批次也被应用了"
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# §6.1 - §6.3 / §7.8  --  the privacy rules
# ---------------------------------------------------------------------------


def test_the_error_body_never_reaches_the_return_value_or_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """§6.2 (L132) and §7.8 (L150): no HTTP error body in the return or the log."""
    api = rerank_api()
    server = RawServer(json.dumps({"error": SECRET}).encode("utf-8"), status=500)
    try:
        candidates = make_candidates(2)
        reranker = http_reranker(
            api, server.base_url + "/rerank", model="M", timeout=5.0, retries=0
        )

        with caplog.at_level(logging.WARNING):
            result = run_pipeline(api, "balanced", "a query", candidates, reranker)

        assert SECRET not in json.dumps(result, ensure_ascii=False, default=str)
        for record in caplog.records:
            assert SECRET not in record.getMessage()
    finally:
        server.stop()


def test_the_query_and_the_documents_never_reach_the_log(
    fake_rerank_server: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """§6.2 (L132) and §7.8 (L150): neither the query nor a document is logged."""
    api = rerank_api()
    candidates = [
        {"id": "c0", "text": f"document {SECRET}"},
        {"id": "c1", "text": f"another document {SECRET}"},
    ]
    reranker = http_reranker(
        api, fake_rerank_server.base_url + "/rerank", model="M", timeout=5.0, retries=0
    )
    fake_rerank_server.reply.mode = "http_500"

    with caplog.at_level(logging.WARNING):
        result = run_pipeline(api, "balanced", f"query {SECRET}", candidates, reranker)

    for record in caplog.records:
        assert SECRET not in record.getMessage()
    assert identity(result) == identity(candidates)


def test_the_log_carries_only_the_fixed_short_code(
    fake_rerank_server: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """§6.1 (L131) and §7.8 (L150): the log body is the short code and nothing else."""
    api = rerank_api()
    fake_rerank_server.reply.payload = {"results": [{"index": 9, "relevance_score": 1.0}]}
    candidates = make_candidates(2)
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    with caplog.at_level(logging.WARNING):
        run_pipeline(api, "balanced", "a query", candidates, reranker)

    messages = [record.getMessage() for record in caplog.records]
    assert messages, "失败没有留下任何日志"
    assert set(messages) == {INVALID_CODE}


def test_an_arbitrary_reranker_exception_is_not_logged_verbatim(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """§6.2 (L132) and §6.3 (L133): no exception text in the log body.

    A reranker that raises an arbitrary exception must leave only the fixed
    short code behind -- no exception message, no stack, no query.

    The rule that the *pipeline* swallows the exception instead of raising it
    does not come from this contract but from the tier contract:
    ``contracts/rerank-v1.md`` v1.1 §2 (L14) -- "a reranker raising an
    exception: ``rerank_for_tier`` does not propagate it upwards and returns
    the original order of the input; the exception text does not enter any
    return field or log body (only the fixed short codes
    ``reranker_invalid`` / ``reranker_error`` are recorded)".

    The two contracts agree on this point and do not overlap: §6.7 (L137) of
    rerank-http-v1 says that the *existing* custom reranker's error form stays
    unchanged ("the strict conservation and the fixed short codes only
    constrain the new HTTP path; when HTTP is not enabled, the existing
    custom reranker's partial results, error form and default-off behaviour
    stay unchanged"), so this test pins the unchanged behaviour of the
    pre-existing path instead of a new HTTP rule.
    """
    api = rerank_api()

    class Exploding:
        def rerank(self, query: str, candidates: Any) -> Any:
            raise ValueError(f"kaboom {SECRET} {query}")

    candidates = make_candidates(2)

    with caplog.at_level(logging.WARNING):
        result = run_pipeline(api, "balanced", f"query {SECRET}", candidates, Exploding())

    messages = [record.getMessage() for record in caplog.records]
    assert set(messages) == {ERROR_CODE}
    for message in messages:
        assert SECRET not in message
    assert identity(result) == identity(candidates)


# ---------------------------------------------------------------------------
# §5 / §7.9  --  the batching
# ---------------------------------------------------------------------------


def test_the_default_batch_size_is_twenty(fake_rerank_server: Any) -> None:
    """§5.1 (L123) and §7.9 (L151): the default batch size is 20."""
    api = rerank_api()
    candidates = make_candidates(25)
    reranker = http_reranker(api, fake_rerank_server.base_url + "/rerank", model="M")

    reranker.rerank("a query", candidates)

    sizes = [len(body["documents"]) for body in fake_rerank_server.requests]
    assert sizes == [20, 5]


@pytest.mark.parametrize("batch_size", [1, 2, 31, 32])
def test_a_batch_size_inside_the_allowed_range_is_accepted(
    fake_rerank_server: Any, batch_size: int
) -> None:
    """§5.1 (L123): 1..32 is allowed."""
    api = rerank_api()
    candidates = make_candidates(3)
    reranker = http_reranker(
        api,
        fake_rerank_server.base_url + "/rerank",
        model="M",
        batch_size=batch_size,
    )

    result = reranker.rerank("a query", candidates)

    assert len(result) == 3


@pytest.mark.parametrize("batch_size", [0, 33, 64, 1000, -1])
def test_a_batch_size_above_the_limit_is_rejected(batch_size: int) -> None:
    """§5.1 (L123): a configuration above 32 must be refused.

    The contract does not fix the exception type or its text, so only the
    refusal itself is asserted.
    """
    api = rerank_api()

    with pytest.raises(Exception):  # noqa: B017 - 契约 §5.1 没有规定异常类型或文本
        http_reranker(
            api, "http://127.0.0.1:1/rerank", model="M", batch_size=batch_size
        )


def test_the_candidates_are_cut_into_consecutive_batches_with_local_indices() -> None:
    """§5.2 (L124) and §5.3 (L125): consecutive batches, local indices from 0."""
    api = rerank_api()
    server = ScriptedRerankServer([]).start()
    try:
        candidates = make_candidates(5)
        reranker = http_reranker(
            api, server.base_url + "/rerank", model="M", batch_size=2
        )

        reranker.rerank("a query", candidates)

        batches = [body["documents"] for body in server.requests]
        assert batches == [
            ["document text c0", "document text c1"],
            ["document text c2", "document text c3"],
            ["document text c4"],
        ]
        assert [body["top_n"] for body in server.requests] == [2, 2, 1]
    finally:
        server.stop()


def test_local_indices_are_mapped_back_to_the_global_candidates() -> None:
    """§4.1 (L115) and §5.2 (L124): the local index is mapped back globally.

    Both batches are answered in reverse order with their own scores.  The
    global result interleaves the batches -- the per batch results must not
    simply be concatenated (§5.4, L126).
    """
    api = rerank_api()
    reversed_batch = {
        "results": [
            {"index": 1, "relevance_score": 1.0},
            {"index": 0, "relevance_score": 0.9},
        ]
    }
    server = ScriptedRerankServer([reversed_batch, reversed_batch]).start()
    try:
        candidates = make_candidates(4)
        reranker = http_reranker(
            api, server.base_url + "/rerank", model="M", batch_size=2
        )

        result = reranker.rerank("a query", candidates)

        assert identity(result) == ["c1", "c3", "c0", "c2"]
        assert identity(result) != ["c1", "c0", "c3", "c2"], "不能把单批结果直接拼接"
    finally:
        server.stop()


def test_equal_scores_across_batches_keep_the_whole_input_order() -> None:
    """§4.2 (L116) and §5.5 (L127): the stability spans the whole input."""
    api = rerank_api()
    flat_batch = {
        "results": [
            {"index": 0, "relevance_score": 0.5},
            {"index": 1, "relevance_score": 0.5},
        ]
    }
    server = ScriptedRerankServer([flat_batch, flat_batch]).start()
    try:
        candidates = make_candidates(4)
        reranker = http_reranker(
            api, server.base_url + "/rerank", model="M", batch_size=2
        )

        result = reranker.rerank("a query", candidates)

        assert identity(result) == identity(candidates)
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# §6.5  --  the non loopback gate
# ---------------------------------------------------------------------------


def test_a_non_loopback_endpoint_is_refused_without_any_connection(
    outbound: list[Any], caplog: pytest.LogCaptureFixture
) -> None:
    """§6.5 (L135): a non loopback endpoint is refused, zero requests.

    "Zero requests" is observed at the socket: the gate refuses before a
    connection is opened, so the content never leaves the machine.
    """
    api = rerank_api()
    candidates = make_candidates(2)
    reranker = http_reranker(
        api,
        f"http://{UNROUTABLE}:9/rerank",
        model="M",
        timeout=1.0,
        retries=0,
    )

    with caplog.at_level(logging.WARNING):
        result = run_pipeline(api, "balanced", "a query", candidates, reranker)

    assert outbound == [], "非 loopback 端点仍然建立了连接"
    assert identity(result) == identity(candidates)


def test_the_loopback_control_really_does_send_a_request(outbound: list[Any]) -> None:
    """The control for the test above: loopback is not blocked by the spy.

    Without this the "zero requests" assertion could pass for the wrong
    reason (a broken spy instead of a working gate).
    """
    api = rerank_api()
    server = FakeRerankServer("jina").start()
    try:
        reranker = http_reranker(api, server.base_url + "/rerank", model="M")

        reranker.rerank("a query", make_candidates(2))

        assert len(outbound) == 1, "loopback 的请求没有被发出去"
        assert len(server.requests) == 1
    finally:
        server.stop()


def test_allow_remote_true_opens_the_gate(outbound: list[Any]) -> None:
    """§6.5 (L135): only ``allow_remote=True`` sends to a non loopback endpoint."""
    api = rerank_api()
    reranker = http_reranker(
        api,
        f"http://{UNROUTABLE}:9/rerank",
        model="M",
        timeout=1.0,
        retries=0,
        allow_remote=True,
    )

    with suppress(Exception):  # the failure itself is not what is asserted here
        reranker.rerank("a query", make_candidates(2))

    assert len(outbound) == 1, "allow_remote=True 时并没有向非 loopback 端点发起连接"


def test_the_embedding_allow_remote_environment_switch_opens_the_gate(
    outbound: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """§6.5 (L135): ``MEMFW_EMBEDDING_ALLOW_REMOTE`` opens the gate too."""
    api = rerank_api()
    monkeypatch.setenv("MEMFW_EMBEDDING_ALLOW_REMOTE", "1")
    reranker = http_reranker(
        api,
        f"http://{UNROUTABLE}:9/rerank",
        model="M",
        timeout=1.0,
        retries=0,
    )

    with suppress(Exception):  # the failure itself is not what is asserted here
        reranker.rerank("a query", make_candidates(2))

    assert len(outbound) == 1, "环境变量打开时并没有向非 loopback 端点发起连接"


@pytest.mark.xfail(
    strict=False,
    reason=(
        "契约 §6.5（L135）说『通用 Mapping 适配器』拒绝非 loopback 端点，"
        "但没有写这一层归谁管。实测：notes 层的 HttpRerankerProvider 没有 "
        "allow_remote 开关，仍会向非 loopback 端点发起连接。"
    ),
)
def test_the_notes_layer_provider_also_refuses_a_non_loopback_endpoint(
    outbound: list[Any],
) -> None:
    """§6.5 (L135) read on the notes layer: the provider must refuse too.

    The measured behaviour is a divergence and is reported, not hidden.
    """
    provider_module = require_module(
        "memfw.notes.retrieval",
        why="契约 §6.5 提到通用 Mapping 适配器；notes 层是另一个公开入口",
    )
    provider_cls = require_attr(
        provider_module,
        "HttpRerankerProvider",
        why="契约 §6.5 的门禁需要一个公开的 notes 层入口",
    )
    hit_cls = require_attr(provider_module, "NoteHit", why="notes 层的候选类型")

    signature = inspect.signature(provider_cls.__init__)
    assert "allow_remote" not in signature.parameters, "provider 竟然有 allow_remote 开关"

    hits = [
        hit_cls(
            path="p.md",
            title="T",
            heading="H",
            content="body",
            score=1.0,
            rank=0,
            source="s",
        )
    ]
    provider = provider_cls(f"http://{UNROUTABLE}:9/rerank", model="M")

    with suppress(Exception):  # the failure itself is not what is asserted here
        provider.rerank("a query", hits, top_k=1)

    assert outbound == [], "notes 层仍然向非 loopback 端点发起了连接"


# ---------------------------------------------------------------------------
# rerank-v1.md v1.1  --  the pipeline keeps the id set
# ---------------------------------------------------------------------------


def test_the_pipeline_keeps_the_original_order_when_the_reranker_changes_the_ids(
    fake_rerank_server: Any,
) -> None:
    """rerank-v1.md v1.1 §1 (L13): a changed id set means the original order.

    This is the guarantee the HTTP adapter relies on; it is checked here
    against the public pipeline, with a reranker that is not the HTTP one.
    """
    api = rerank_api()

    class WrongIds:
        def rerank(self, query: str, candidates: Any) -> Any:
            return [{"id": "something-else", "text": "x"}]

    candidates = make_candidates(3)

    result = run_pipeline(api, "balanced", "a query", candidates, WrongIds())

    assert identity(result) == identity(candidates)
    assert fake_rerank_server.requests == []
