"""Round-4 acceptance tests for ``fix-conv-summary-truncation`` (target 0.8.2).

The planning addendum "第 4 轮增补" (2026-12-05, Codex audit #3 items I7,
M7-M10 and the planner decisions 1-3) added three requirements this file
checks, black box and offline:

- 每次收到的 HTTP 200 都结算一次: every HTTP 200 is settled once, before the
  body is validated.  Trusted ``usage`` is charged as reported even when the
  body is unusable (``stop``/``length`` with null content, empty
  ``choices``); a body over the 1 MiB read cap is charged the reservation,
  is ``response_too_large`` and writes no summary; exactly 1 MiB is read.
- 预留额的定义: the reservation of one attempt is ``E + M`` tokens and
  ``(E*in + M*out) / 1e6`` USD, where ``E`` is the input estimate and ``M``
  the body ``max_tokens``.
- 可信 token 数: only JSON integer literals in ``0..2**53-1`` are trusted;
  anything else (``1.0``, fractions, exponents, booleans, ``inf``, arrays,
  one bad side, out-of-range or over-long integers) makes the whole
  ``usage`` untrusted: the attempt is charged the reservation, a usable body
  still writes its summary, no untrusted number is stored, nothing escapes.

How the ledgers are observed
----------------------------
The adapter's ledgers are not public, but their effect is: before every
attempt the adapter checks that the attempt's worst case still fits the run
budget (``max_run_tokens`` / ``max_run_cost_usd``, docs/conversations-share.md
"Budget and retries"), and the worker stops with ``backend_budget`` when it
does not.  So "is the next request sent under budget B" tells whether the
earlier charges plus the next reservation fit B.

The input estimate ``E`` is not published.  It is derived from the same
public effect, by module-scoped probes (bisection over ``max_run_tokens``,
every reply usable with trusted usage ``S = 15``):

- ``p1``: the smallest budget that lets the first request go,
  ``E1 + M + c``;
- ``p2``: the smallest budget that lets the second request go,
  ``S + E2 + M + c``.

``c`` is 0 if the budget comparison is ``<=`` and 1 if it is ``<``; the
spec does not say, so every bracket below holds for both.  Where a check can
avoid ``E`` it does: with ``price_in_per_mtok: 0`` the cost reservation is
``M * out`` exactly.

Two-session runs have two independent chunk requests (session 1 says
"alpha ...", session 2 "bravo ...", same lengths), so an unusable first reply
still leaves a second request only the budget decides about.  The second
chunk's estimate is taken as the first one's ``+- WIGGLE`` tokens; the tests
check that the two requests are the two different chunks.

Everything is synthetic; the only sockets go to a loopback stand-in.
"""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import conv_truncation_support as support
import pytest

#: The nodes that fail on the baseline ``6e841d2c`` with an assertion and are
#: fixed by the round-4 delivery.
R4_FIX = pytest.mark.xfail(strict=True, raises=AssertionError, reason="fixed by conv-trunc r4")

#: The adapter's read cap (spec: 1 MiB).
READ_CAP = 1_048_576

#: The explicit upper limit of the read-boundary scenario.
UPPER_LIMIT = 393_216

#: ``max_output_tokens`` (and so the body ``max_tokens``) everywhere else.
M = 1024

#: The second invented session: same shape and lengths as the first.
SESSION_ID_2 = "sess-conv-trunc-2"
TURNS_2 = [
    {"role": "user", "text": "bravo synthetic question", "ts": "2026-01-01T00:00:00Z"},
    {"role": "assistant", "text": "bravo synthetic answer", "ts": "2026-01-01T00:01:00Z"},
]

#: The legal summary content every usable reply carries.
LEGAL_CONTENT = json.dumps({"summary": support.DEFAULT_SUMMARY, "tags": support.DEFAULT_TAGS})

#: The trusted usage of the probe replies.
PROBE_USAGE = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
PROBE_S = 15

#: The trusted usage of the settlement tests: far from any reservation
#: (``E + 1024``) on both ledgers, and a misleading ``total_tokens`` (the
#: spec charges the input and output counts, not the total).
SETTLE_IN = 5000
SETTLE_OUT = 300
SETTLE_USAGE = {"prompt_tokens": SETTLE_IN, "completion_tokens": SETTLE_OUT, "total_tokens": 1}

#: Margin (tokens) for the second chunk's estimate around the first chunk's.
WIGGLE = 100

#: Extra tokens of slack on each side of the exact token brackets.
SLACK = 2

#: Relative margin of the output-only cost brackets (float rounding).
DELTA = 1e-3

#: Placeholder for a raw JSON fragment spliced into a reply body.
_RAW = "__RAW_USAGE_FRAGMENT__"


# ---------------------------------------------------------------------------
# A loopback endpoint that answers with arbitrary bytes
# ---------------------------------------------------------------------------


class RawEndpoint:
    """A loopback ``POST /chat/completions`` stand-in that answers raw bytes.

    ``reply`` is called with the 0-based request index and returns the exact
    body of an HTTP 200 answer.
    """

    def __init__(self, reply: Callable[[int], bytes]) -> None:
        self.requests: list[bytes] = []
        self.reply = reply
        self._server = _RawServer(("127.0.0.1", 0), _RawHandler, self)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class _RawServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler: Any, endpoint: RawEndpoint):
        super().__init__(address, handler)
        self.endpoint = endpoint


class _RawHandler(BaseHTTPRequestHandler):
    server: _RawServer

    def do_POST(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler's name
        length = int(self.headers.get("content-length", "0"))
        endpoint = self.server.endpoint
        endpoint.requests.append(self.rfile.read(length))
        encoded = endpoint.reply(len(endpoint.requests) - 1)
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: Any) -> None:
        """Keep the test output clean."""


@pytest.fixture
def endpoints() -> Iterator[Callable[[Callable[[int], bytes]], RawEndpoint]]:
    """A factory of raw endpoints, all closed at teardown."""
    opened: list[RawEndpoint] = []

    def make(reply: Callable[[int], bytes]) -> RawEndpoint:
        endpoint = RawEndpoint(reply)
        opened.append(endpoint)
        return endpoint

    yield make
    for endpoint in opened:
        endpoint.close()


def reply_body(
    *,
    content: str | None = LEGAL_CONTENT,
    finish: str = "stop",
    usage: Any = PROBE_USAGE,
    raw_usage: str | None = None,
    empty_choices: bool = False,
    size: int | None = None,
) -> bytes:
    """An OpenAI-compatible chat-completion body.

    ``raw_usage`` is spliced in verbatim as the ``usage`` value (for number
    forms ``json.dumps`` cannot write as such, like ``1.0`` or a 4301-digit
    integer).  ``size`` pads the message with a ``reasoning_content`` string
    so the body is exactly ``size`` bytes.
    """
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if size is not None:
        message["reasoning_content"] = ""
    payload: dict[str, Any] = {
        "id": "chatcmpl-synthetic",
        "object": "chat.completion",
        "created": 0,
        "model": "deepseek-flash",
        "choices": []
        if empty_choices
        else [{"index": 0, "message": message, "finish_reason": finish}],
    }
    if raw_usage is not None:
        payload["usage"] = _RAW
    elif usage is not support.OMIT_USAGE:
        payload["usage"] = usage
    text = json.dumps(payload)
    if raw_usage is not None:
        text = text.replace(json.dumps(_RAW), raw_usage)
    encoded = text.encode("utf-8")
    if size is not None:
        pad = size - len(encoded)
        assert pad >= 0, (size, len(encoded))
        encoded = encoded.replace(
            b'"reasoning_content": ""', b'"reasoning_content": "' + b"r" * pad + b'"'
        )
        assert len(encoded) == size, (size, len(encoded))
    return encoded


# ---------------------------------------------------------------------------
# Worker setups with one or two sessions
# ---------------------------------------------------------------------------


def make_setup(
    base: Path, monkeypatch: pytest.MonkeyPatch, sessions: int = 1
) -> support.WorkerSetup:
    """A fresh synthetic home, vault, store and state under ``base``."""
    base.mkdir(parents=True)
    home = base / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    vault = home / "vault"
    vault.mkdir()
    source_root = home / support.FAKE_ROOT
    support._write_session(source_root)
    if sessions == 2:
        payload = {"session_id": SESSION_ID_2, "turns": TURNS_2}
        (source_root / f"{SESSION_ID_2}.jsonl").write_text(
            json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    setup = support.WorkerSetup(
        home=home,
        vault=vault,
        source_root=source_root,
        store=base / "store.sqlite3",
        state=base / "work.sqlite3",
    )
    support._ingest(setup)
    support.write_vault(setup)
    return setup


def run_pass(
    setup: support.WorkerSetup,
    endpoint: RawEndpoint,
    monkeypatch: pytest.MonkeyPatch,
    **options: Any,
) -> Any:
    """One worker pass against ``endpoint``; an escaping exception fails the test."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    conversations = support.deepseek_conversations(endpoint.url, **options)
    try:
        return support.run_worker(setup, conversations=conversations)
    except Exception as exc:  # noqa: BLE001 -- an escaping exception is a defect
        raise AssertionError(f"worker pass raised {type(exc).__name__}: {exc}") from exc


def chunk_jobs(setup: support.WorkerSetup) -> list[dict[str, Any]]:
    return support.job_rows(setup, kind="chunk_summary")


def token_options(max_run_tokens: int, max_output_tokens: int = M) -> dict[str, Any]:
    """Options where only the token budget can stop the run (zero rates)."""
    return {
        "max_output_tokens": max_output_tokens,
        "max_run_tokens": max_run_tokens,
        "price_in_per_mtok": 0,
        "price_out_per_mtok": 0,
        "max_run_cost_usd": 1.0,
    }


def cost_options(max_run_cost_usd: float, price_in: float, price_out: float) -> dict[str, Any]:
    """Options where only the cost budget can stop the run."""
    return {
        "max_output_tokens": M,
        "max_run_tokens": 10_000_000,
        "price_in_per_mtok": price_in,
        "price_out_per_mtok": price_out,
        "max_run_cost_usd": max_run_cost_usd,
    }


def assert_two_different_chunks(requests: list[bytes]) -> None:
    """The two requests are the two sessions' chunks, one each."""
    assert len(requests) == 2, len(requests)
    words = sorted(
        "alpha" if b"alpha synthetic" in body else "bravo" if b"bravo synthetic" in body else "?"
        for body in requests
    )
    assert words == ["alpha", "bravo"], words


# ---------------------------------------------------------------------------
# Probes for the unpublished input estimate (module-scoped)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Probe:
    """Budget thresholds of one setup shape (see the module docstring)."""

    m: int
    p1: int
    p2: int

    @property
    def e1(self) -> int:
        """``E1 + c``."""
        return self.p1 - self.m

    @property
    def e2(self) -> int:
        """``E2 + c``."""
        return self.p2 - PROBE_S - self.m


def _loopback_only(mp: pytest.MonkeyPatch) -> None:
    """Allow loopback sockets only (the probes run outside a test's own guard)."""

    def guard(address: object) -> None:
        if not support._loopback_address(address):
            raise AssertionError(f"probe tried a non-loopback connect: {address!r}")

    def connect(sock: socket.socket, address: object) -> None:
        guard(address)
        return support._REAL_CONNECT(sock, address)  # type: ignore[arg-type]

    def connect_ex(sock: socket.socket, address: object) -> int:
        guard(address)
        return support._REAL_CONNECT_EX(sock, address)  # type: ignore[arg-type]

    def create_connection(address: object, *args: Any, **kwargs: Any) -> Any:
        guard(address)
        return support._REAL_CREATE_CONNECTION(address, *args, **kwargs)  # type: ignore[arg-type]

    def getaddrinfo(host: object, port: object, *args: Any, **kwargs: Any) -> Any:
        if not support._is_loopback(host):
            raise AssertionError(f"probe tried to resolve a non-loopback host: {host!r}")
        return support._REAL_GETADDRINFO(host, port, *args, **kwargs)  # type: ignore[arg-type]

    mp.setattr(socket.socket, "connect", connect)
    mp.setattr(socket.socket, "connect_ex", connect_ex)
    mp.setattr(socket, "create_connection", create_connection)
    mp.setattr(socket, "getaddrinfo", getaddrinfo)


def _measure(base: Path, sessions: int, m: int) -> Probe:
    """Bisect ``p1`` and ``p2`` for ``sessions`` sessions and cap ``m``."""
    with pytest.MonkeyPatch.context() as mp:
        _loopback_only(mp)
        for name in support.PROXY_VARIABLES:
            mp.delenv(name, raising=False)
        counter = 0

        def sent(budget: int, nth: int) -> bool:
            nonlocal counter
            counter += 1
            setup = make_setup(base / f"probe-{counter}", mp, sessions)
            endpoint = RawEndpoint(lambda _i: reply_body())
            try:
                run_pass(setup, endpoint, mp, **token_options(budget, m))
            finally:
                endpoint.close()
            return len(endpoint.requests) >= nth

        def threshold(nth: int, low: int, high: int) -> int:
            assert not sent(low, nth), f"request {nth} already sent at {low}"
            assert sent(high, nth), f"request {nth} not sent even at {high}"
            while high - low > 1:
                mid = (low + high) // 2
                if sent(mid, nth):
                    high = mid
                else:
                    low = mid
            return high

        p1 = threshold(1, m - 1, m + 65_536)
        p2 = threshold(2, PROBE_S + m - 1, p1 + PROBE_S + m + 65_536)
    return Probe(m=m, p1=p1, p2=p2)


@pytest.fixture(scope="module")
def probe_one(tmp_path_factory: pytest.TempPathFactory) -> Probe:
    """One session (chunk, then session summary), cap ``M``."""
    return _measure(tmp_path_factory.mktemp("probe-one"), 1, M)


@pytest.fixture(scope="module")
def probe_two(tmp_path_factory: pytest.TempPathFactory) -> Probe:
    """Two sessions, cap ``M``."""
    return _measure(tmp_path_factory.mktemp("probe-two"), 2, M)


@pytest.fixture(scope="module")
def probe_cap(tmp_path_factory: pytest.TempPathFactory) -> Probe:
    """Two sessions, cap ``UPPER_LIMIT``."""
    return _measure(tmp_path_factory.mktemp("probe-cap"), 2, UPPER_LIMIT)


# ---------------------------------------------------------------------------
# Requirement: 每次收到的 HTTP 200 都结算一次
# ---------------------------------------------------------------------------

#: Bodies that are unusable but carry trusted usage, and whether the job
#: error must be the ``DeepSeekError`` form (Q43-1; a ``length`` finish is
#: ``truncated`` per round 2 instead).
UNUSABLE_BODIES = pytest.mark.parametrize(
    ("body", "deepseek_error"),
    [
        pytest.param({"content": None, "finish": "stop"}, True, id="stop-null", marks=R4_FIX),
        pytest.param({"empty_choices": True}, True, id="empty-choices", marks=R4_FIX),
        pytest.param({"content": None, "finish": "length"}, False, id="length-null"),
    ],
)


def _assert_unusable(setup: support.WorkerSetup, requests: int, deepseek_error: bool) -> None:
    """Each sent request was one chunk's single attempt; no chunk done, no summary.

    The two chunks have the same offsets, so which row went first is not
    asserted: with one request the attempts are ``[0, 1]``, with two
    ``[1, 1]``.
    """
    assert support.summary_rows(setup) == [], support.summary_rows(setup)
    jobs = chunk_jobs(setup)
    assert len(jobs) == 2, jobs
    assert sorted(job["attempts"] for job in jobs) == ([0, 1] if requests == 1 else [1, 1]), jobs
    for job in jobs:
        assert job["status"] != "done", jobs
        if job["attempts"]:
            assert job["error"], jobs
            if deepseek_error:
                assert "deepseekerror" in job["error"].lower(), jobs


def _settle_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
    reply: Callable[[int], bytes],
    runs: list[tuple[str, dict[str, Any], int]],
) -> list[tuple[support.WorkerSetup, RawEndpoint, Any]]:
    """Run each ``(name, options, expected requests)`` on a fresh two-session setup."""
    results = []
    for name, options, expected in runs:
        setup = make_setup(tmp_path / name, monkeypatch, sessions=2)
        endpoint = endpoints(reply)
        report = run_pass(setup, endpoint, monkeypatch, **options)
        assert len(endpoint.requests) == expected, (name, len(endpoint.requests))
        if expected == 1:
            assert report.stopped == "backend_budget", (name, report)
        results.append((setup, endpoint, report))
    return results


@UNUSABLE_BODIES
def test_trusted_usage_with_unusable_body_is_charged_on_the_cost_gate(
    body: dict[str, Any],
    deepseek_error: bool,
    probe_two: Probe,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Requirement: 每次收到的 HTTP 200 都结算一次 (cost gate).

    Scenario: 可信用量 + 正文不可用.  Two chunks; every reply is the unusable
    body with trusted usage 5000/300.  The token budget is out of the way.

    Output side, exact (rates 0 / 1 USD per Mtok): the cost reservation of
    the second attempt is exactly ``M``/1e6 and the first charge as reported
    is ``300``/1e6, so the second request fits iff the cap is at least
    ``(300 + M)``/1e6:

    - cap ``* (1 - DELTA)``: not sent, ``backend_budget`` (an uncharged
      attempt would let it go);
    - cap ``* (1 + DELTA)``: sent (charging the reservation ``M`` instead, or
      twice, would stop it).

    Input side (rates 1 / 2): charge ``5000 + 600``; the second reservation
    is ``E_B + 2M`` with ``E_B`` the second chunk's estimate, in
    ``[e1 - 1 - WIGGLE, e1 + WIGGLE]``:

    - cap ``5600 + 2M + e1 - WIGGLE - 2``: not sent (dropping the input
      side, or charging the reservation ``E + 2M`` instead, lets it go);
    - cap ``5600 + 2M + e1 + WIGGLE``: sent.

    Every run: no summary, the sent chunks each have one attempt and an
    error (``DeepSeekError`` form for ``stop``/empty ``choices``).
    """
    exact = (SETTLE_OUT + M) / 1_000_000
    charge = SETTLE_IN * 1 + SETTLE_OUT * 2
    e = probe_two.e1
    reply = lambda _i: reply_body(usage=SETTLE_USAGE, **body)  # noqa: E731
    results = _settle_runs(
        tmp_path,
        monkeypatch,
        endpoints,
        reply,
        [
            ("out-low", cost_options(exact * (1 - DELTA), 0, 1), 1),
            ("out-high", cost_options(exact * (1 + DELTA), 0, 1), 2),
            ("in-low", cost_options((charge + 2 * M + e - WIGGLE - 2) / 1e6, 1, 2), 1),
            ("in-high", cost_options((charge + 2 * M + e + WIGGLE) / 1e6, 1, 2), 2),
        ],
    )
    for setup, endpoint, _report in results:
        _assert_unusable(setup, len(endpoint.requests), deepseek_error)
        if len(endpoint.requests) == 2:
            assert_two_different_chunks(endpoint.requests)


@UNUSABLE_BODIES
def test_trusted_usage_with_unusable_body_is_charged_on_the_token_gate(
    body: dict[str, Any],
    deepseek_error: bool,
    probe_two: Probe,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Requirement: 每次收到的 HTTP 200 都结算一次 (token gate).

    Scenario: 可信用量 + 正文不可用, token gate only (zero rates).  The first
    attempt is charged ``S = 5300`` tokens as reported; the second request
    fits iff ``S + E_B + M + c <= budget``, i.e. a threshold in
    ``[S + e1 - WIGGLE + M, S + e1 + WIGGLE + M]``:

    - budget ``S + e1 - WIGGLE + M - 1``: not sent (an uncharged attempt, or a
      charge of the reservation ``E + M`` instead, lets it go);
    - budget ``S + e1 + WIGGLE + M``: sent (charging ``S`` plus the
      reservation stops it).
    """
    s = SETTLE_IN + SETTLE_OUT
    e = probe_two.e1
    reply = lambda _i: reply_body(usage=SETTLE_USAGE, **body)  # noqa: E731
    results = _settle_runs(
        tmp_path,
        monkeypatch,
        endpoints,
        reply,
        [
            ("low", token_options(s + e - WIGGLE + M - 1), 1),
            ("high", token_options(s + e + WIGGLE + M), 2),
        ],
    )
    for setup, endpoint, _report in results:
        _assert_unusable(setup, len(endpoint.requests), deepseek_error)
        if len(endpoint.requests) == 2:
            assert_two_different_chunks(endpoint.requests)


@pytest.mark.parametrize("gate", ["cost", "token"])
def test_trusted_usage_with_usable_body_is_charged_once(
    gate: str,
    probe_two: Probe,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Positive control: a usable body with trusted usage is charged once, as reported.

    The same two-session runs with a legal body (usage 5000/300).  The second
    request of this path is whatever the probe's second request was, so its
    estimate is ``probe_two.e2`` (up to ``c``) and the brackets are exact:

    - cost: the output-side pair as in the unusable-body test, and an
      input-side pair (rates 1 / 2) around ``5600 + e2 + 2M``;
    - token: a pair around ``S + p2 - PROBE_S`` (the ``c`` is inside ``p2``).

    Below: not sent, the first summary written, ``errors == {}``.  Above:
    sent.  A double charge, or the reservation instead of the usage, fails.
    """
    reply = lambda _i: reply_body(usage=SETTLE_USAGE)  # noqa: E731
    if gate == "cost":
        exact = (SETTLE_OUT + M) / 1_000_000
        charge = SETTLE_IN * 1 + SETTLE_OUT * 2
        e2 = probe_two.e2
        runs = [
            ("out-low", cost_options(exact * (1 - DELTA), 0, 1), 1),
            ("out-high", cost_options(exact * (1 + DELTA), 0, 1), 2),
            ("in-low", cost_options((charge + 2 * M + e2 - 2 - SLACK) / 1e6, 1, 2), 1),
            ("in-high", cost_options((charge + 2 * M + e2 + SLACK) / 1e6, 1, 2), 2),
        ]
    else:
        threshold = SETTLE_IN + SETTLE_OUT + probe_two.p2 - PROBE_S
        runs = [
            ("low", token_options(threshold - 1 - SLACK), 1),
            ("high", token_options(threshold + SLACK), 2),
        ]
    for setup, endpoint, report in _settle_runs(tmp_path, monkeypatch, endpoints, reply, runs):
        assert report.errors == {}, report
        assert len(support.summary_rows(setup)) == len(endpoint.requests)


# ---------------------------------------------------------------------------
# Scenario: 读入边界
# ---------------------------------------------------------------------------

#: Trusted usage of the read-boundary replies: far below the reservation
#: ``E + 393216``.
BOUNDARY_USAGE = {"prompt_tokens": 286, "completion_tokens": 3000, "total_tokens": 3286}
BOUNDARY_S = 3286


def test_body_of_exactly_the_read_cap_is_read_and_charged_its_usage(
    probe_cap: Probe,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Scenario: 读入边界 -- exactly 1,048,576 bytes.

    Explicit upper limit 393216, two sessions, every reply a short legal
    summary with trusted usage 286/3000 padded to exactly 1 MiB.  The body is
    read (summary written, ``errors == {}``) and charged its usage, so the
    second request fits iff ``3286 + p2 - PROBE_S <= budget`` (exact, the
    probe used the same reply sequence with small bodies):

    - one token (plus slack) below: not sent, ``backend_budget``, one summary
      (an uncharged attempt would let it go);
    - at it (plus slack): sent (a charge of the reservation would stop it).
    """
    threshold = BOUNDARY_S + probe_cap.p2 - PROBE_S
    assert threshold - 1 - SLACK >= probe_cap.p1, (threshold, probe_cap)
    for name, budget, expected in [
        ("low", threshold - 1 - SLACK, 1),
        ("high", threshold + SLACK, 2),
    ]:
        setup = make_setup(tmp_path / name, monkeypatch, sessions=2)
        endpoint = endpoints(lambda _i: reply_body(usage=BOUNDARY_USAGE, size=READ_CAP))
        report = run_pass(setup, endpoint, monkeypatch, **token_options(budget, UPPER_LIMIT))
        assert json.loads(endpoint.requests[0])["max_tokens"] == UPPER_LIMIT
        assert report.errors == {}, (name, report)
        assert len(endpoint.requests) == expected, (name, len(endpoint.requests))
        assert len(support.summary_rows(setup)) == expected, name
        if expected == 1:
            assert report.stopped == "backend_budget", (name, report)


def test_body_one_byte_over_the_read_cap_is_charged_the_reservation(
    probe_cap: Probe,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Scenario: 读入边界 -- 1,048,577 bytes.

    The same runs with every reply one byte longer.  The body is not read: no
    summary, the sent chunk has an error (Q43-1: ``DeepSeekError`` form), and
    the attempt is charged the reservation ``E1 + 393216``.  The second
    request (the other chunk) fits iff ``p1 + E_B + 393216 <= budget``, a
    threshold in ``[2*p1 - 1 - WIGGLE, 2*p1 + WIGGLE]``:

    - budget ``2*p1 - 2 - WIGGLE``: not sent, ``backend_budget`` (a charge of
      0 or of the usage lets it go);
    - budget ``2*p1 + WIGGLE``: sent (a double reservation stops it).
    """
    p1 = probe_cap.p1
    for name, budget, expected in [
        ("low", 2 * p1 - 2 - WIGGLE, 1),
        ("high", 2 * p1 + WIGGLE, 2),
    ]:
        setup = make_setup(tmp_path / name, monkeypatch, sessions=2)
        endpoint = endpoints(lambda _i: reply_body(usage=BOUNDARY_USAGE, size=READ_CAP + 1))
        report = run_pass(setup, endpoint, monkeypatch, **token_options(budget, UPPER_LIMIT))
        assert len(endpoint.requests) == expected, (name, len(endpoint.requests))
        _assert_unusable(setup, expected, deepseek_error=True)
        if expected == 1:
            assert report.stopped == "backend_budget", (name, report)
        else:
            assert_two_different_chunks(endpoint.requests)


def test_body_one_byte_over_the_read_cap_is_response_too_large(
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Scenario: 读入边界 -- the ``response_too_large`` reason.

    The worker records only the ``DeepSeekError`` form (Q43-1), so the named
    reason is read where the adapter reports it: the error its public
    ``run`` raises for a 1,048,577-byte body.  The exactly-1-MiB body instead
    returns a reply carrying the trusted usage.
    """
    adapter = support.require_module("memfw_adapter_deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    data = {"turns": [{"role": "user", "text": "alpha synthetic question"}]}

    endpoint = endpoints(lambda _i: reply_body(usage=BOUNDARY_USAGE, size=READ_CAP))
    backend = adapter.factory({"base_url": endpoint.url, "max_output_tokens": UPPER_LIMIT})
    reply = backend.run("chunk_summary", data, max_tokens=UPPER_LIMIT)
    assert (reply.tokens_in, reply.tokens_out) == (286, 3000), reply

    endpoint = endpoints(lambda _i: reply_body(usage=BOUNDARY_USAGE, size=READ_CAP + 1))
    backend = adapter.factory({"base_url": endpoint.url, "max_output_tokens": UPPER_LIMIT})
    with pytest.raises(Exception) as caught:
        backend.run("chunk_summary", data, max_tokens=UPPER_LIMIT)
    assert "response_too_large" in repr(caught.value) + str(caught.value), repr(caught.value)
    assert len(endpoint.requests) == 1


# ---------------------------------------------------------------------------
# Requirement: 预留额的定义 (non-zero input rate)
# ---------------------------------------------------------------------------

#: Input and output rates (USD per Mtok) of the reservation-formula test.
PRICE_IN = 2.0
PRICE_OUT = 3.0


def test_reservation_cost_is_input_estimate_and_cap_at_their_rates(
    probe_one: Probe,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Requirement: 预留额的定义.

    One session (a chunk request, then a session-summary request); the first
    reply is a legal body without ``usage``, so it is charged the
    reservation ``(E1*in + M*out) / 1e6`` with ``in = 2``, ``out = 3``.  The
    second request fits iff that charge plus its own reservation
    ``(E2*in + M*out) / 1e6`` is within the cap.  ``e1``, ``e2`` are the
    estimates up to ``c`` each:

    - a cap 4 + 2 input-token-prices under ``((e1 + e2)*in + 2M*out)/1e6``:
      not sent, the first summary written;
    - a cap 4 input-token-prices over it: sent.

    Leaving out the input side, swapping the rates or charging twice moves
    the charge by far more than these margins (checked: ``|2M - e1 - e2|`` is
    large enough for the swap to show).
    """
    e1, e2 = probe_one.e1, probe_one.e2
    assert abs(2 * M - e1 - e2) > 20, probe_one
    expected = ((e1 + e2) * PRICE_IN + 2 * M * PRICE_OUT) / 1_000_000
    unit = PRICE_IN / 1_000_000

    def reply(index: int) -> bytes:
        return reply_body(usage=support.OMIT_USAGE) if index == 0 else reply_body()

    for name, cap, expected_requests in [
        ("low", expected - 6 * unit, 1),
        ("high", expected + 4 * unit, 2),
    ]:
        setup = make_setup(tmp_path / name, monkeypatch)
        endpoint = endpoints(reply)
        report = run_pass(setup, endpoint, monkeypatch, **cost_options(cap, PRICE_IN, PRICE_OUT))
        assert len(endpoint.requests) == expected_requests, (name, len(endpoint.requests))
        assert report.errors == {}, (name, report)
        assert len(support.summary_rows(setup)) >= 1, name
        if expected_requests == 1:
            assert report.stopped == "backend_budget", (name, report)


# ---------------------------------------------------------------------------
# Requirement: 可信 token 数
# ---------------------------------------------------------------------------

#: Untrusted usage blocks and the numbers that must never be stored.  The
#: counts are distinctive (7777 / 8888): an implementation that accepted
#: them would charge about 16k tokens, far over the ~1.3k reservation.
UNTRUSTED_USAGE = pytest.mark.parametrize(
    ("raw", "sentinels"),
    [
        pytest.param(
            '{"prompt_tokens": [7777], "completion_tokens": 8888, "total_tokens": 16665}',
            {7777, 8888},
            id="array",
        ),
        pytest.param(
            '{"prompt_tokens": true, "completion_tokens": 8888, "total_tokens": 8889}',
            {1, 8888},
            id="bool",
        ),
        pytest.param(
            '{"prompt_tokens": 1.0, "completion_tokens": 8888, "total_tokens": 8889}',
            {1, 8888},
            id="one-point-zero",
            marks=R4_FIX,
        ),
        pytest.param(
            '{"prompt_tokens": 7777.5, "completion_tokens": 8888, "total_tokens": 16665.5}',
            {7777, 7778, 8888},
            id="fraction",
        ),
        pytest.param(
            '{"prompt_tokens": 7.777e3, "completion_tokens": 8888, "total_tokens": 16665}',
            {7777, 8888},
            id="exponent",
            marks=R4_FIX,
        ),
        pytest.param(
            '{"prompt_tokens": Infinity, "completion_tokens": 8888, "total_tokens": Infinity}',
            {8888},
            id="inf",
        ),
        pytest.param(
            '{"prompt_tokens": 7777, "completion_tokens": "8888", "total_tokens": 16665}',
            {7777, 8888},
            id="one-side",
        ),
        pytest.param(
            '{"prompt_tokens": 9007199254740992, "completion_tokens": 8888, '
            '"total_tokens": 9007199254749880}',
            {2**53, 8888},
            id="over-2-53",
            marks=R4_FIX,
        ),
        pytest.param(
            '{"prompt_tokens": 1' + "0" * 4300 + ', "completion_tokens": 8888, "total_tokens": 1}',
            {8888},
            id="4301-digits",
            marks=R4_FIX,
        ),
    ],
)


def _assert_summary_without_untrusted_numbers(
    setup: support.WorkerSetup, sentinels: set[int]
) -> None:
    """The chunk summary is written and no stored token count is untrusted.

    The summary record's token columns (any column whose name mentions
    ``token``) must hold integers in ``0..2**53-1`` and none of the untrusted
    numbers.
    """
    jobs = chunk_jobs(setup)
    assert len(jobs) == 1 and jobs[0]["status"] == "done", jobs
    with sqlite3.connect(setup.state) as db:
        cursor = db.execute("select * from summaries")
        names = [column[0] for column in cursor.description]
        rows = cursor.fetchall()
    assert rows, "no summary written"
    token_columns = [i for i, name in enumerate(names) if "token" in name.lower()]
    for row in rows:
        for i in token_columns:
            value = row[i]
            if value is None:
                continue
            assert isinstance(value, int), (names[i], value)
            assert 0 <= value <= 2**53 - 1, (names[i], value)
            assert value not in sentinels, (names[i], value)


@UNTRUSTED_USAGE
def test_untrusted_token_counts_are_charged_the_reservation(
    raw: str,
    sentinels: set[int],
    probe_one: Probe,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Requirement: 可信 token 数.

    One session; the first reply is a legal body whose ``usage`` is
    untrusted, the second a normal reply.  The first attempt must be charged
    the reservation ``E1 + M`` on the token ledger, so the second request
    fits iff ``E1 + M + E2 + M + c <= budget``.  With ``p1 = E1 + M + c`` and
    ``p2 = S + E2 + M + c`` that threshold is ``p1 + p2 - S - c``:

    - at ``p1 + p2 - S - 2 - SLACK`` the second request is not sent (an
      uncharged attempt lets it go);
    - at ``p1 + p2 - S + SLACK`` it is sent (accepting the untrusted counts,
      ~16k tokens, stops it).

    In both runs the first summary is written, ``errors == {}``, nothing
    escapes, and no stored token count is out of range or an untrusted value.
    """
    threshold = probe_one.p1 + probe_one.p2 - PROBE_S

    def reply(index: int) -> bytes:
        return reply_body(raw_usage=raw) if index == 0 else reply_body()

    for name, budget, expected in [
        ("low", threshold - 2 - SLACK, 1),
        ("high", threshold + SLACK, 2),
    ]:
        setup = make_setup(tmp_path / name, monkeypatch)
        endpoint = endpoints(reply)
        report = run_pass(setup, endpoint, monkeypatch, **token_options(budget))
        assert report.errors == {}, (name, report)
        _assert_summary_without_untrusted_numbers(setup, sentinels)
        assert len(endpoint.requests) == expected, (name, len(endpoint.requests))
        if expected == 1:
            assert report.stopped == "backend_budget", (name, report)
