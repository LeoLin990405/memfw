"""Round-5 acceptance tests for ``fix-conv-summary-truncation`` (target 0.8.2).

The planning addendum "第 5 轮增补" (2026-12-06, Codex audit #4) added the
items this file checks, black box and offline:

- I8: parsing a reply never calls ``sys.set_int_max_str_digits`` (or any
  other interpreter-global setting).  Integer trust is decided per literal:
  ``0 <= n <= 2**53-1``; more than 16 digits is out of range without a
  big-integer conversion.  The 1 MiB read cap, the reservation charge and the
  legal summary stay.
- M13: prices, the cost ledger and the limit are ``Decimal`` built from the
  configuration text; a computed cost greater than the limit is refused, an
  equal one is sent.
- M14: a price that is not finite, negative or above 1000 USD per million
  tokens is a configuration error at load (``bad_option``), integer and float
  spellings alike; 0 and 1000 are accepted.
- M12: the explicit wheel release gate exits non-zero when ``uv`` is missing
  (a skip is not a pass).
- 验收侧: "解析回包全过程宿主设置器未被调用" -- the setter spy below.

How the ledgers are observed
----------------------------
As in round 4: the adapter checks, before every attempt, that the charges so
far plus the attempt's reservation ``E + M`` fit ``max_run_tokens`` /
``max_run_cost_usd``; "is the next request sent under budget B" therefore
reads the ledger.  ``E`` is measured with the round-4 bisection probes.  M11
(docs "Budget and retries") now publishes the comparison: refuse only when
the sum is *greater* than the limit, so a probed threshold is ``E + M`` plus
earlier charges, exactly.

Everything is synthetic; the only sockets go to a loopback stand-in.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import conv_truncation_support as support
import pytest
from test_conv_truncation_r4 import (  # noqa: F401 -- fixtures are used by name
    M,
    PROBE_S,
    SLACK,
    WIGGLE,
    Probe,
    RawEndpoint,
    chunk_jobs,
    cost_options,
    endpoints,
    make_setup,
    probe_one,
    probe_two,
    reply_body,
    run_pass,
    token_options,
)

#: Strict xfail for the nodes that fail on the baseline ``69ab1ef0`` (removed
#: once the delivery turns them ``XPASS(strict)``).
R5_XFAIL = pytest.mark.xfail(strict=True, raises=AssertionError, reason="fixed by conv-trunc r5")

#: The host's own digit limit while a test runs: the smallest legal value.
HOST_LIMIT = 640

#: The real setters, captured before any test can replace them.
_REAL_SETTER = getattr(sys, "set_int_max_str_digits", None)
_REAL_GETTER = getattr(sys, "get_int_max_str_digits", None)
_REAL_RECURSION_SETTER = sys.setrecursionlimit


def _digits(n: int) -> str:
    """A positive integer literal of exactly ``n`` digits, built as text."""
    return "1" + "0" * (n - 1)


def _usage(prompt: str, completion: str = "8888") -> str:
    """A raw ``usage`` object with the two literal counts spliced in."""
    return f'{{"prompt_tokens": {prompt}, "completion_tokens": {completion}, "total_tokens": 1}}'


# ---------------------------------------------------------------------------
# The setter spy (I8, 验收侧)
# ---------------------------------------------------------------------------


class SetterSpy:
    """Records every call that reaches the interpreter-global setters.

    Two independent recorders:

    - ``calls``: the ``sys.set_int_max_str_digits`` attribute is replaced by
      this object, so a call made through ``sys.`` lands here;
    - ``raw_calls``: a profile hook records every ``c_call`` whose callee *is*
      the real digit-limit setter or the real ``sys.setrecursionlimit``, so a
      call through an alias bound at import time is recorded too.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.raw_calls: list[str] = []
        self.recursion = sys.getrecursionlimit()

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(args + tuple(sorted(kwargs.items())))
        return _REAL_SETTER(*args, **kwargs)  # type: ignore[misc]

    def profile(self, frame: Any, event: str, arg: Any) -> None:
        if event != "c_call" or frame.f_code is SetterSpy.__call__.__code__:
            return
        if arg is _REAL_SETTER or arg is _REAL_RECURSION_SETTER:
            self.raw_calls.append(f"{arg.__name__} from {frame.f_code.co_filename}:{frame.f_lineno}")


def _install_profile(hook: Any) -> None:
    if hasattr(threading, "setprofile_all_threads"):
        threading.setprofile_all_threads(hook)
    else:
        sys.setprofile(hook)
        threading.setprofile(hook)


@pytest.fixture
def setter_spy(monkeypatch: pytest.MonkeyPatch) -> Iterator[SetterSpy]:
    """Host limit set to 640, the setters watched; everything restored after.

    The profile hook is the last thing installed and the first removed, so
    the fixture's own restoring calls are not recorded.
    """
    assert _REAL_SETTER is not None and _REAL_GETTER is not None, "interpreter lacks the setter"
    original = _REAL_GETTER()
    recursion = sys.getrecursionlimit()
    previous_profile = sys.getprofile()
    _REAL_SETTER(HOST_LIMIT)
    spy = SetterSpy()
    monkeypatch.setattr(sys, "set_int_max_str_digits", spy)
    _install_profile(spy.profile)
    try:
        yield spy
    finally:
        _install_profile(None)
        if previous_profile is not None:
            sys.setprofile(previous_profile)
        _REAL_SETTER(original)
        if sys.getrecursionlimit() != recursion:
            _REAL_RECURSION_SETTER(recursion)


def _assert_host_untouched(spy: SetterSpy) -> None:
    """No global setter was reached, and the host values are unchanged."""
    assert spy.calls == [], f"sys.set_int_max_str_digits was called: {spy.calls}"
    assert spy.raw_calls == [], f"an interpreter-global setter was reached: {spy.raw_calls}"
    assert _REAL_GETTER() == HOST_LIMIT, _REAL_GETTER()
    assert sys.getrecursionlimit() == spy.recursion, sys.getrecursionlimit()


def _token_columns(setup: support.WorkerSetup) -> list[list[Any]]:
    """The values of every summary column whose name mentions ``token``, per row."""
    with sqlite3.connect(setup.state) as db:
        cursor = db.execute("select * from summaries")
        names = [column[0] for column in cursor.description]
        rows = cursor.fetchall()
    index = [i for i, name in enumerate(names) if "token" in name.lower()]
    assert index, f"summaries has no token column: {names}"
    return [[row[i] for i in index] for row in rows]


def _assert_chunk_summary_with_legal_counts(
    setup: support.WorkerSetup, forbidden: set[int]
) -> None:
    """The chunk is done, a summary is stored, and every stored count is legal."""
    jobs = chunk_jobs(setup)
    assert len(jobs) == 1 and jobs[0]["status"] == "done", jobs
    rows = _token_columns(setup)
    assert rows, "no summary written"
    for values in rows:
        for value in values:
            if value is None:
                continue
            assert isinstance(value, int), values
            assert 0 <= value <= 2**53 - 1, values
            assert value not in forbidden, values


# ---------------------------------------------------------------------------
# I8: the setter is never called
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(_usage("10", "5"), id="normal"),
        pytest.param(_usage(_digits(17)), id="17-digits"),
        pytest.param(_usage(_digits(HOST_LIMIT + 60)), id="700-digits"),
        pytest.param(_usage(_digits(4301)), id="4301-digits"),
    ],
)
@R5_XFAIL
def test_parsing_a_reply_never_calls_the_host_digit_limit_setter(
    raw: str,
    setter_spy: SetterSpy,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I8 / 验收侧: 解析回包全过程宿主设置器未被调用.

    The host's limit is the legal minimum 640 and the setters are watched
    (attribute recorder and profile hook).  One worker pass (chunk, then
    session summary) over replies whose ``usage`` is normal, 17 digits, 700
    digits (over the host limit) or 4301 digits (over the default limit).
    After the pass: nothing escaped, ``errors == {}``, both requests sent, the
    chunk summary is stored with legal counts; then no setter was reached,
    the host limit is still 640 and the recursion limit unchanged.
    """

    def reply(index: int) -> bytes:
        return reply_body(raw_usage=raw) if index == 0 else reply_body()

    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(reply)
    report = run_pass(setup, endpoint, monkeypatch, **token_options(10_000_000))
    assert report.errors == {}, report
    assert len(endpoint.requests) == 2, len(endpoint.requests)
    _assert_chunk_summary_with_legal_counts(setup, forbidden=set())
    _assert_host_untouched(setter_spy)


#: An alias bound at import time, the way a compatibility shim would.
_ALIAS = _REAL_SETTER


def test_setter_spy_records_direct_and_aliased_calls(setter_spy: SetterSpy) -> None:
    """Positive control: both recorders see a setter call.

    A call through ``sys.set_int_max_str_digits`` is recorded by the
    attribute recorder and still takes effect; a call through an alias bound
    before the fixture ran is recorded by the profile hook; so is a call to
    ``sys.setrecursionlimit``.  The host check then fails on each.
    """
    sys.set_int_max_str_digits(HOST_LIMIT + 1)
    assert setter_spy.calls == [(HOST_LIMIT + 1,)]
    assert _REAL_GETTER() == HOST_LIMIT + 1
    with pytest.raises(AssertionError):
        _assert_host_untouched(setter_spy)

    setter_spy.calls.clear()
    _ALIAS(HOST_LIMIT)  # type: ignore[misc]
    assert setter_spy.calls == []
    assert any("set_int_max_str_digits" in call for call in setter_spy.raw_calls), setter_spy.raw_calls
    with pytest.raises(AssertionError):
        _assert_host_untouched(setter_spy)

    setter_spy.raw_calls.clear()
    sys.setrecursionlimit(setter_spy.recursion)
    assert any("setrecursionlimit" in call for call in setter_spy.raw_calls), setter_spy.raw_calls
    setter_spy.raw_calls.clear()
    _assert_host_untouched(setter_spy)


# ---------------------------------------------------------------------------
# I8: which literals are trusted
# ---------------------------------------------------------------------------

UNTRUSTED_LITERALS = pytest.mark.parametrize(
    ("raw", "forbidden"),
    [
        pytest.param(_usage("12345678901234567"), {8888}, id="17-digits"),
        pytest.param(_usage("7777", "12345678901234567"), {7777}, id="17-digits-completion"),
        pytest.param(_usage(_digits(HOST_LIMIT + 60)), {8888}, id="700-digits"),
        pytest.param(_usage(_digits(4301)), {8888}, id="4301-digits"),
        pytest.param(_usage("-1"), {1, 8888}, id="negative"),
        pytest.param(_usage("7777.0"), {7777, 8888}, id="float"),
        pytest.param(_usage("7.777e3"), {7777, 8888}, id="exponent"),
        pytest.param(_usage('"\\uff17\\uff17\\uff17\\uff17"'), {7777, 8888}, id="fullwidth-string"),
    ],
)


@UNTRUSTED_LITERALS
@R5_XFAIL
def test_untrusted_literals_are_charged_the_reservation_without_touching_the_host(
    raw: str,
    forbidden: set[int],
    setter_spy: SetterSpy,
    probe_one: Probe,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I8 + 可信 token 数: untrusted literals are charged the reservation.

    One session; the first reply is a legal body whose ``usage`` carries an
    untrusted count: more than 16 digits (on either side; 700 digits is over
    the host's limit of 640), negative (``-1`` next to ``8888``: accepting it
    would charge 8887), a float, an exponent, or full-width digits in a string
    (``int()`` would read them as 7777).  The attempt is charged ``E1 + M``,
    so the second request fits iff ``E1 + M + E2 + M <= budget``; with the
    probes' ``p1``, ``p2`` that threshold is ``p1 + p2 - S`` (round 4):

    - ``p1 + p2 - S - 2 - SLACK``: not sent, ``backend_budget`` (an uncharged
      or a usage-charged attempt with a small count lets it go);
    - ``p1 + p2 - S + SLACK``: sent (any accepted count of thousands stops
      it).

    Both runs: summary written, ``errors == {}``, no stored count is untrusted
    or out of range; then no setter reached, the host limit still 640.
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
        _assert_chunk_summary_with_legal_counts(setup, forbidden)
        assert len(endpoint.requests) == expected, (name, len(endpoint.requests))
        if expected == 1:
            assert report.stopped == "backend_budget", (name, report)
        _assert_host_untouched(setter_spy)


def _deep_body(_index: int) -> bytes:
    """A reply that is valid apart from 400,000 levels of nested arrays.

    400,000 is past the decoder's nesting limit on both 3.11 and 3.14 (3.14
    still decodes 100,000) and keeps the body under the 1 MiB read cap.
    """
    depth = 400_000
    body = reply_body(usage=PROBE_USAGE_FOR_DEPTH)
    body = body[:-1] + b', "extra": ' + b"[" * depth + b"]" * depth + b"}"
    assert len(body) < 1_048_576, len(body)
    return body


#: Trusted usage inside the deep body: decoding fails before it can be read.
PROBE_USAGE_FOR_DEPTH = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(lambda _i: reply_body(raw_usage=_usage("\u0661\u0667")), id="bare-non-ascii-digits"),
        pytest.param(_deep_body, id="nesting-depth"),
    ],
)
@R5_XFAIL
def test_undecodable_body_is_charged_the_reservation_without_touching_the_host(
    reply: Callable[[int], bytes],
    setter_spy: SetterSpy,
    probe_two: Probe,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """解码失败 path, kept under I8 ("保留 ... 深度错误入账").

    Two bodies that no JSON decoder reads as a whole: a bare number token of
    non-ASCII digits (JSON numbers are ASCII only, so this is a decode
    failure, not a parse-callback decision) and 400,000 levels of nested
    arrays (the interpreter's nesting-depth error).  第 4 轮澄清: charged
    the reservation, no summary.  Two sessions, every reply that body; the first
    attempt is charged ``E1 + M``, the other chunk fits iff
    ``p1 + E_B + M <= budget`` (round-4 read-cap bracket):

    - ``2*p1 - 2 - WIGGLE``: not sent, ``backend_budget`` (a charge of 0 lets
      it go);
    - ``2*p1 + WIGGLE``: sent.

    Every run: no summary, the sent chunks have a ``DeepSeekError``-form error,
    nothing escaped; then no global setter (digit limit or recursion limit)
    reached and both host values unchanged.
    """
    p1 = probe_two.p1
    for name, budget, expected in [
        ("low", 2 * p1 - 2 - WIGGLE, 1),
        ("high", 2 * p1 + WIGGLE, 2),
    ]:
        setup = make_setup(tmp_path / name, monkeypatch, sessions=2)
        endpoint = endpoints(reply)
        report = run_pass(setup, endpoint, monkeypatch, **token_options(budget))
        assert len(endpoint.requests) == expected, (name, len(endpoint.requests))
        assert support.summary_rows(setup) == [], name
        jobs = chunk_jobs(setup)
        assert sorted(job["attempts"] for job in jobs) == ([0, 1] if expected == 1 else [1, 1])
        for job in jobs:
            if job["attempts"]:
                assert "deepseekerror" in (job["error"] or "").lower(), jobs
        if expected == 1:
            assert report.stopped == "backend_budget", (name, report)
        _assert_host_untouched(setter_spy)


@pytest.mark.parametrize(
    ("prompt", "completion"),
    [
        pytest.param("0", "0", id="zero"),
        pytest.param("1234567890123456", "0", id="16-digits"),
        pytest.param(str(2**53 - 1), "0", id="2-53-minus-1"),
    ],
)
@R5_XFAIL
def test_counts_in_range_are_trusted_and_charged_as_reported(
    prompt: str,
    completion: str,
    setter_spy: SetterSpy,
    probe_one: Probe,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I8 + 可信 token 数: ``0 .. 2**53-1`` (up to 16 digits) is trusted.

    One session, the first reply's ``usage`` is the literal pair:

    - ``0/0`` at the budget where an untrusted reply already stops the second
      request (``p1 + p2 - S - 2 - SLACK``): the second request is sent (the
      attempt is charged 0, not the reservation) and a summary row stores 0
      in every token column.
    - a 16-digit count and ``2**53 - 1`` at a budget of 10,000,000 (where the
      reservation path sends both requests): the second request is not sent
      (taken as reported: the stop is ``backend_budget`` or the worker's own
      ``max_tokens`` input gate, which counts the reported tokens), and a
      summary row stores the count.

    Then no setter reached and the host limit still 640.
    """
    raw = _usage(prompt, completion)
    count = int(prompt)

    def reply(index: int) -> bytes:
        return reply_body(raw_usage=raw) if index == 0 else reply_body()

    if count == 0:
        budget, expected = probe_one.p1 + probe_one.p2 - PROBE_S - 2 - SLACK, 2
    else:
        budget, expected = 10_000_000, 1
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(reply)
    report = run_pass(setup, endpoint, monkeypatch, **token_options(budget))
    assert report.errors == {}, report
    assert len(endpoint.requests) == expected, len(endpoint.requests)
    if expected == 1:
        # The adapter's ledger (``backend_budget``) or the worker's own input
        # gate (``max_tokens``, which counts the reply's reported tokens)
        # stops the run; either one shows the count was taken as reported.
        assert report.stopped in {"backend_budget", "max_tokens"}, report
    rows = _token_columns(setup)
    if count == 0:
        assert any(all(value == 0 for value in values) for values in rows), rows
    else:
        assert any(count in values for values in rows), rows
    _assert_host_untouched(setter_spy)


# ---------------------------------------------------------------------------
# M13: decimal cost gate, equal is sent
# ---------------------------------------------------------------------------

#: The audit's example: placeholder prices, E = 266, M = 1024, two trusted
#: replies of 17/19, then a reservation.  Decimal sum: 0.00053004.
M13_PRICE_IN = 0.28
M13_PRICE_OUT = 0.42
M13_E = 266
M13_USAGE = {"prompt_tokens": 17, "completion_tokens": 19, "total_tokens": 36}
M13_S = 36
M13_WORDS = ("alpha", "bravo")


def _make_padded(base: Path, monkeypatch: pytest.MonkeyPatch, pad: int) -> support.WorkerSetup:
    """Two sessions of identical length, one short user turn each.

    The turn is the session word plus ``pad`` x's: the shortest text keeps
    the chunk estimate under 266 so padding can raise it to exactly 266.
    """
    base.mkdir(parents=True)
    home = base / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    vault = home / "vault"
    vault.mkdir()
    root = home / support.FAKE_ROOT
    root.mkdir(parents=True)
    for n, word in enumerate(M13_WORDS, start=1):
        session = f"sess-conv-trunc-{n}"
        turns = [{"role": "user", "text": word + "x" * pad, "ts": "2026-01-01T00:00:00Z"}]
        (root / f"{session}.jsonl").write_text(
            json.dumps({"session_id": session, "turns": turns}) + "\n", encoding="utf-8"
        )
    setup = support.WorkerSetup(
        home=home,
        vault=vault,
        source_root=root,
        store=base / "store.sqlite3",
        state=base / "work.sqlite3",
    )
    support._ingest(setup)
    support.write_vault(setup)
    return setup


def _request_shape(body: bytes) -> tuple[str, str]:
    """``(kind, word)`` of one request: a chunk carries ``turns``, a session
    summary carries ``first_user`` (the wire bodies, read as observed)."""
    user = "".join(
        m["content"] for m in json.loads(body)["messages"] if m.get("role") == "user"
    )
    kind = "chunk" if '"turns"' in user else "session" if '"first_user"' in user else "?"
    word = next((w for w in M13_WORDS if f'"{w}' in user), "?")
    return kind, word


def _assert_m13_order(requests: list[bytes]) -> None:
    """Request 1 is a chunk, 2 a session summary, 3 the other session's chunk."""
    shapes = [_request_shape(body) for body in requests[:3]]
    assert [kind for kind, _ in shapes] == ["chunk", "session", "chunk"][: len(shapes)], shapes
    if shapes:
        assert shapes[0][1] != "?", shapes
    if len(shapes) == 3:
        assert shapes[2][1] not in ("?", shapes[0][1]), shapes


def _sent_under_tokens(
    base: Path, monkeypatch: pytest.MonkeyPatch, pad: int, budget: int
) -> int:
    """Requests sent in one pass under ``max_run_tokens = budget`` (zero prices)."""
    setup = _make_padded(base, monkeypatch, pad)
    endpoint = RawEndpoint(lambda _i: reply_body(usage=M13_USAGE))
    try:
        run_pass(setup, endpoint, monkeypatch, **token_options(budget))
    finally:
        endpoint.close()
    _assert_m13_order(endpoint.requests)
    return len(endpoint.requests)


def _threshold(base: Path, monkeypatch: pytest.MonkeyPatch, pad: int, nth: int) -> int:
    """Smallest ``max_run_tokens`` that lets request ``nth`` go."""
    counter = 0

    def sent(budget: int) -> bool:
        nonlocal counter
        counter += 1
        return _sent_under_tokens(base / f"pad{pad}-n{nth}-{counter}", monkeypatch, pad, budget) >= nth

    low, high = M - 1, (nth - 1) * M13_S + M + 65_536
    assert not sent(low) and sent(high), (nth, low, high)
    while high - low > 1:
        mid = (low + high) // 2
        if sent(mid):
            high = mid
        else:
            low = mid
    return high


_M13_CACHE: dict[str, tuple[int, int]] = {}


def _m13_shape(base: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[int, int]:
    """``(pad, E_session)``: the padding that makes the third request's ``E`` 266.

    The third request is the second session's chunk; its threshold is
    ``2*S + E + M`` (M11: refuse only when greater), and it must be the
    binding one (the second request's threshold, ``S + E_session + M``, is
    lower).  ASCII padding moves ``E`` by about one per three characters; a
    few rounds of correction land on 266 exactly.
    """
    if "shape" in _M13_CACHE:
        return _M13_CACHE["shape"]
    pad, e = 0, -1
    for _round in range(6):
        p3 = _threshold(base, monkeypatch, pad, 3)
        e = p3 - 2 * M13_S - M
        if e == M13_E:
            p2 = _threshold(base, monkeypatch, pad, 2)
            assert p2 < p3, (p2, p3)
            _M13_CACHE["shape"] = (pad, p2 - M13_S - M)
            return _M13_CACHE["shape"]
        assert e < M13_E or pad > 0, f"unpadded E is already {e} > {M13_E}"
        pad = max(0, pad + 3 * (M13_E - e))
    raise AssertionError(f"could not tune E to {M13_E}; last E {e} at pad {pad}")


def _float_orders(u_in: int, u_out: int) -> list[float]:
    """The run's cost in five common binary-float evaluation orders."""
    pi, po, e = M13_PRICE_IN, M13_PRICE_OUT, M13_E
    per = (u_in * pi + u_out * po) / 1_000_000
    res = (e * pi + M * po) / 1_000_000
    ri, ro = pi / 1_000_000, po / 1_000_000
    return [
        per + per + res,
        ((2 * u_in + e) * pi + (2 * u_out + M) * po) / 1_000_000,
        (2 * (u_in * pi + u_out * po) + (e * pi + M * po)) / 1_000_000,
        (u_in * ri + u_out * ro) + (u_in * ri + u_out * ro) + (e * ri + M * ro),
        ((u_in * pi + u_out * po) + (u_in * pi + u_out * po) + (e * pi + M * po)) / 1_000_000,
    ]


@pytest.mark.parametrize(
    ("usage", "limit", "expected"),
    [
        pytest.param((17, 19), "0.00053004", 3, id="equal", marks=R5_XFAIL),
        pytest.param((17, 19), "0.00053003", 2, id="one-unit-below"),
        pytest.param((17, 19), "0.00053005", 3, id="one-unit-above"),
        pytest.param((2, 31), "0.00053172", 3, id="equal-every-float-order", marks=R5_XFAIL),
    ],
)
def test_cost_equal_to_the_limit_is_sent_in_exact_decimal(
    usage: tuple[int, int],
    limit: str,
    expected: int,
    tmp_path_factory: pytest.TempPathFactory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """M13: 金额按十进制精确计算, 等额放行.

    The audit's example: prices 0.28 / 0.42, ``M = 1024``, two sessions of the
    same length padded so a chunk's ``E`` is 266 (tuned by the token-gate
    probe).  The wire order is chunk A, session summary A, chunk B.  The first
    two replies carry trusted usage 17/19 (``0.00001274`` USD each); the third
    request reserves ``(266*0.28 + 1024*0.42)/1e6 = 0.00050456``.  Their
    decimal sum is ``0.00053004``; in binary floating point (per-request
    costs added) it is ``0.0005300400000000001`` (checked below), which a
    float gate refuses.

    - limit ``0.00053004`` (equal): the third request is sent;
    - limit ``0.00053003`` (one unit of the limit's last place below): two
      requests only, ``backend_budget``;
    - limit ``0.00053005`` (one unit above): the third request is sent.

    A second equal case (usage 2/31, decimal sum ``0.00053172``) is chosen so
    every one of five common float evaluation orders lands above the limit
    (checked), so a float gate fails it whichever order it adds in.

    Preconditions (checked): the decimal sum is the limit (or one unit off
    it); the second request fits with a unit to spare, so only the third is
    decided by the boundary.  Every run: ``errors == {}``, and the requests
    are in the order above.
    """
    from decimal import Decimal

    u_in, u_out = usage
    orders = _float_orders(u_in, u_out)
    if usage == (17, 19):
        assert orders[0] > 0.00053004, "the audit example no longer discriminates float"
    else:
        assert all(cost > float(limit) for cost in orders), orders

    pad, e_session = _m13_shape(tmp_path_factory.mktemp("m13-probe"), monkeypatch)
    din, dout, mtok = Decimal("0.28"), Decimal("0.42"), Decimal(1_000_000)
    unit = Decimal("0.00000001")
    charge = (u_in * din + u_out * dout) / mtok
    total = 2 * charge + (M13_E * din + M * dout) / mtok
    assert abs(Decimal(limit) - total) <= unit, (total, limit)
    assert charge + (e_session * din + M * dout) / mtok < Decimal(limit) - unit, e_session

    m13_usage = {"prompt_tokens": u_in, "completion_tokens": u_out, "total_tokens": u_in + u_out}
    setup = _make_padded(tmp_path / "run", monkeypatch, pad)
    endpoint = endpoints(lambda _i: reply_body(usage=m13_usage))
    report = run_pass(
        setup, endpoint, monkeypatch, **cost_options(float(limit), M13_PRICE_IN, M13_PRICE_OUT)
    )
    assert report.errors == {}, report
    assert json.loads(endpoint.requests[0])["max_tokens"] == M
    _assert_m13_order(endpoint.requests)
    if expected == 2:
        assert len(endpoint.requests) == 2, len(endpoint.requests)
        assert report.stopped == "backend_budget", report
    else:
        assert len(endpoint.requests) >= 3, len(endpoint.requests)


# ---------------------------------------------------------------------------
# M14: price range checked at load
# ---------------------------------------------------------------------------

FIELDS = pytest.mark.parametrize(
    "field", ["price_in_per_mtok", "price_out_per_mtok"], ids=["in", "out"]
)


@FIELDS
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(1000.0001, id="float-over-1000", marks=R5_XFAIL),
        pytest.param(1001, id="int-1001", marks=R5_XFAIL),
        pytest.param(10**306, id="int-10e306", marks=R5_XFAIL),
        pytest.param(1e306, id="float-1e306", marks=R5_XFAIL),
        pytest.param(10**309, id="int-10e309"),
        pytest.param(-1, id="int-negative"),
        pytest.param(-0.01, id="float-negative"),
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="inf"),
        pytest.param(float("-inf"), id="minus-inf"),
    ],
)
def test_out_of_range_price_is_bad_option_at_load(
    field: str,
    value: Any,
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M14: a price that is not finite, negative or above 1000 USD/Mtok is a
    configuration error at load.

    Three worker passes in a row (the audit saw the job pushed to failed/3
    by an ``OverflowError``).  Each: ``unavailable:bad_option``, nothing
    raised, no request sent, and the chunk job never spends an attempt nor
    becomes ``failed``.  Integer and float spellings behave alike.  The
    boundary test below (0 and 1000 accepted) is the positive control.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    conversations = support.deepseek_conversations(
        fake_endpoint.url, max_run_cost_usd=10, **{field: value}
    )
    for attempt in range(3):
        try:
            report = support.run_worker(worker_setup, conversations=conversations)
        except Exception as exc:  # noqa: BLE001 -- an escaping exception is the defect
            raise AssertionError(f"pass {attempt}: {type(exc).__name__}: {exc}") from exc
        assert "unavailable:bad_option" in report.errors, (attempt, report)
        assert fake_endpoint.requests == [], attempt
        for job in support.job_rows(worker_setup):
            assert job["attempts"] == 0 and job["status"] != "failed", (attempt, job)
    assert support.summary_rows(worker_setup) == []


@FIELDS
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(0, id="int-0"),
        pytest.param(0.0, id="float-0"),
        pytest.param(1000, id="int-1000"),
        pytest.param(1000.0, id="float-1000"),
    ],
)
def test_price_boundaries_0_and_1000_are_accepted(
    field: str,
    value: Any,
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M14: 0 and 1000 (int and float spellings) load; both calls are sent.

    The cost budget is 10 USD so a 1000 USD/Mtok price still fits both
    reservations (the gate is not under test here).
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    conversations = support.deepseek_conversations(
        fake_endpoint.url, max_run_cost_usd=10, **{field: value}
    )
    report = support.run_worker(worker_setup, conversations=conversations)
    assert report.errors == {}, report
    assert report.status == "ok", report
    assert len(fake_endpoint.requests) == 2


# ---------------------------------------------------------------------------
# M12: the explicit wheel release gate without uv
# ---------------------------------------------------------------------------

#: The gate the release doc names (docs/conversations-share.md).
GATE = Path("release_gates") / "test_conv_trunc_r3_i5_upgrade.py"


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _gate_env(tmp_path: Path) -> dict[str, str]:
    """A child environment whose PATH has no ``uv`` and whose HOME is empty."""
    home = tmp_path / "gate-home"
    home.mkdir(exist_ok=True)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("UV_", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"))
    }
    env.update({"PATH": "/usr/bin:/bin", "HOME": str(home)})
    return env


@R5_XFAIL
def test_release_gate_exits_non_zero_without_uv(tmp_path: Path) -> None:
    """M12: 显式 wheel 发布门禁缺 uv 时以非零前置错误退出.

    The gate is run the way a publisher runs it (``python -m pytest <gate>``)
    with a PATH that has no ``uv``.  Control: the same PATH really has no
    ``uv`` and the gate is collected (one node, exit 0), so a non-zero exit is
    the gate's own refusal, not a missing file.  The run must exit non-zero,
    must not report a pass, and its output must name ``uv`` (the missing
    prerequisite, not some unrelated crash).
    """
    root = _repo_root()
    env = _gate_env(tmp_path)
    assert (root / GATE).is_file(), f"no release gate at {GATE}"
    assert shutil.which("uv", path=env["PATH"]) is None

    base = [sys.executable, "-m", "pytest", str(GATE), "-p", "no:cacheprovider"]
    collect = subprocess.run(
        [*base, "--collect-only", "-q"],
        cwd=root, env=env, capture_output=True, text=True, timeout=300,
    )
    assert collect.returncode == 0, collect.stdout + collect.stderr
    assert "1 test collected" in collect.stdout, collect.stdout

    run = subprocess.run(
        [*base, "-q", "-rs"], cwd=root, env=env, capture_output=True, text=True, timeout=300
    )
    output = run.stdout + run.stderr
    tail = output.strip().splitlines()[-1:]
    assert run.returncode != 0, f"gate exited 0 without uv: {tail}"
    assert not any(" passed" in line for line in tail), tail
    assert re.search(r"\buv\b", output), f"the failure does not name uv: {output[-2000:]}"
