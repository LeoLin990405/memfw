"""Round-6 acceptance tests for ``fix-conv-summary-truncation`` (target 0.8.2).

The planning addendum "第 6 轮增补" (2026-12-07, Codex audit #5) added the
items this file checks, black box and offline:

- I9: prices and the cost limit read from the vault YAML on disk keep their
  lexical text before ``Decimal`` is built; no path goes through ``float``.
  Integer and decimal spellings mean the same.  M13 still holds: no limit on
  the number of decimal places, exact arithmetic on the text, an equal
  value is sent, only the display rounds.
- I10: cost arithmetic, the ledger and the budget comparison use the
  adapter's own fixed ``decimal.Context`` (enough precision, not affected by
  the caller's context or traps); one settlement updates the token counts
  and the cost together (all new values first, then one write); an
  exception never leaves a half-updated ledger.
- ``-0``: the JSON integer literal ``-0`` is judged by value, equals ``0``
  and is trusted.

How the files are driven
------------------------
- I9 writes ``vault.yaml`` as raw text (the literal spelled exactly as given,
  either plain or single-quoted) and lets the worker build the adapter from
  that file (``open_worker(vault, backend=None)``), the same path as the
  ``memfw conversations worker`` CLI.  Each case runs plain and quoted; the
  quoted spelling is the reference (the audit: "引号两侧行为一致").  A
  precondition reads the file back with ``yaml.safe_load`` and checks that
  the plain literal really is a lossy ``float`` there, so the case keeps
  discriminating.
- I10 is the embedded call: the test thread's ``decimal`` context (and
  ``decimal.DefaultContext``, for any thread the worker starts) is set to a
  low precision and/or traps before ``worker.run()``; the adapter is built
  through the public ``factory`` so the documented ``usage()`` can read the
  ledger after the run (``tokens_in``, ``tokens_out``, ``cost_usd`` shown
  to 6 decimal places).
- The cost reservation of one attempt is ``(E*in + M*out) / 1e6`` with
  ``M = 1024`` here.  Where a check needs no ``E`` it sets
  ``price_in_per_mtok: 0`` so the reservation is ``M * out / 1e6`` exactly.

Strict xfail
------------
Nodes that fail on the r5 delivery ``c6205456`` carry
``xfail(strict=True, raises=AssertionError, reason="closed by
fix-conv-summary-truncation r6 ...")``; on a delivery that closes them they
turn ``XPASS(strict)`` and the marker is to be removed.  Every other node
passes on ``c6205456`` and runs plain.

Everything is synthetic; the only sockets go to a loopback stand-in.
"""

from __future__ import annotations

import decimal
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import conv_truncation_support as support
import pytest
from test_conv_truncation_r4 import (  # noqa: F401 -- fixtures are used by name
    PROBE_USAGE,
    M,
    RawEndpoint,
    chunk_jobs,
    endpoints,
    make_setup,
    reply_body,
)


#: The marker of every node that fails on the r5 delivery ``c6205456``.
def _closed_by_r6(item: str) -> pytest.MarkDecorator:
    return pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason=f"closed by fix-conv-summary-truncation r6 ({item})",
    )


XFAIL_I9 = _closed_by_r6("I9: YAML price/limit literal goes through float on c6205456")
XFAIL_I10 = _closed_by_r6(
    "I10: adapter money arithmetic uses the caller's decimal context on c6205456"
)
XFAIL_NEG0 = _closed_by_r6("-0: the literal -0 is untrusted on c6205456")


class PreconditionError(Exception):
    """A broken test premise.  Not an ``AssertionError``, so a strict
    ``xfail(raises=AssertionError)`` never counts it as the expected failure."""


def _require(condition: object, detail: object) -> None:
    if not condition:
        raise PreconditionError(detail)


#: Four hundred decimal places: far below the smallest float (~4.9e-324).
_TINY_PLAIN = "0." + "0" * 399 + "1"


# ---------------------------------------------------------------------------
# Raw vault YAML on disk (I9)
# ---------------------------------------------------------------------------


def _quote(literal: str) -> str:
    """The YAML single-quoted spelling of ``literal`` (a string scalar)."""
    return "'" + literal.replace("'", "''") + "'"


def write_raw_vault(
    setup: support.WorkerSetup,
    url: str,
    literals: dict[str, str],
    *,
    quoted: bool,
    **options: Any,
) -> dict[str, Any]:
    """Write ``vault.yaml`` with ``literals`` spelled verbatim; return the
    options as ``yaml.safe_load`` reads them back (for preconditions).

    The rest of the file is ``yaml.safe_dump`` output (the same shape as
    ``support.write_vault``); each literal replaces a placeholder scalar.
    """
    import yaml

    placeholders = {key: f"__R6_RAW_{index}__" for index, key in enumerate(literals)}
    conversations = support.deepseek_conversations(url, **options, **placeholders)
    config = {
        "schema_version": 1,
        "conversation_share": {"enabled": True},
        "conversation_worker": {"idle_minutes": 0},
        "conversations": conversations,
    }
    text = yaml.safe_dump(config, sort_keys=True)
    for key, literal in literals.items():
        placeholder = placeholders[key]
        _require(text.count(placeholder) == 1, text)
        text = text.replace(placeholder, _quote(literal) if quoted else literal)
    path = setup.vault / "vault.yaml"
    path.write_text(text, encoding="utf-8")
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))["conversations"]["options"]
    for key, literal in literals.items():
        if quoted:
            _require(loaded[key] == literal, (key, loaded[key]))
    return loaded


def run_from_disk(setup: support.WorkerSetup) -> Any:
    """One worker pass that builds its backend from the vault file on disk."""
    from memfw.conversations import open_worker

    worker = open_worker(
        setup.vault,
        backend=None,
        store=setup.store,
        state=setup.state,
        ingest=False,
        idle_minutes=0,
        judge=support._judge,
        stager=support._Stager(),
    )
    try:
        return worker.run()
    except Exception as exc:  # noqa: BLE001 -- an escaping exception is a defect
        raise AssertionError(f"worker pass raised {type(exc).__name__}: {exc}") from exc


def _assert_lossy_plain(loaded: dict[str, Any], key: str, literal: str) -> None:
    """Precondition: the plain literal is a ``float`` whose shortest spelling
    is a different decimal number (so a float path changes the outcome)."""
    value = loaded[key]
    _require(isinstance(value, float), (key, value))
    _require(Decimal(repr(value)) != Decimal(literal), (key, value, literal))


def _assert_nothing_spent(setup: support.WorkerSetup) -> None:
    """No chunk job spent an attempt or failed; no summary was written.

    (A worker whose backend is unavailable may plan no job at all.)"""
    jobs = chunk_jobs(setup)
    for job in jobs:
        assert job["attempts"] == 0 and job["status"] != "failed", jobs
    assert support.summary_rows(setup) == []


QUOTING = pytest.mark.parametrize("quoted", [False, True], ids=["plain", "quoted"])


def _i9_param(*values: Any, plain_fails: bool, id: str) -> list[Any]:
    """The plain and quoted variants of one I9 case.

    ``plain_fails``: the plain spelling fails on ``c6205456`` (strict xfail);
    the quoted spelling never carries a marker.
    """
    return [
        pytest.param(*values, False, id=f"{id}-plain", marks=[XFAIL_I9] if plain_fails else []),
        pytest.param(*values, True, id=f"{id}-quoted"),
    ]


# ---------------------------------------------------------------------------
# I9: a price out of range only by its digits or sign is bad_option
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "literal", "quoted"),
    [
        *_i9_param(
            "price_in_per_mtok", "1000.00000000000001", plain_fails=True, id="in-over-1000-by-1e-14"
        ),
        *_i9_param(
            "price_out_per_mtok",
            "1000.00000000000001",
            plain_fails=True,
            id="out-over-1000-by-1e-14",
        ),
        *_i9_param("price_in_per_mtok", "-1.0e-400", plain_fails=True, id="in-negative-1e-400"),
        *_i9_param(
            "price_out_per_mtok", "-" + _TINY_PLAIN, plain_fails=True, id="out-negative-400-places"
        ),
    ],
)
def test_yaml_price_out_of_range_by_its_digits_is_bad_option(
    field: str,
    literal: str,
    quoted: bool,
    worker_setup: support.WorkerSetup,
    fake_endpoint: support.FakeEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """I9 + M14: the YAML text decides the range check, not its float.

    ``1000.00000000000001`` is above 1000 and ``-1.0e-400`` /
    ``-0.000...0001`` (400 places) are negative; as plain YAML floats they
    read ``1000.0`` and ``-0.0``, which are in range.  Three passes from the
    vault file on disk, each: ``unavailable:bad_option``, no request, the
    chunk job never spends an attempt; plain and quoted alike.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    loaded = write_raw_vault(
        worker_setup,
        fake_endpoint.url,
        {field: literal},
        quoted=quoted,
        max_output_tokens=M,
        max_run_cost_usd=10,
    )
    if not quoted:
        _assert_lossy_plain(loaded, field, literal)
    for attempt in range(3):
        report = run_from_disk(worker_setup)
        assert "unavailable:bad_option" in report.errors, (attempt, report)
        assert fake_endpoint.requests == [], attempt
        _assert_nothing_spent(worker_setup)


# ---------------------------------------------------------------------------
# I9: a positive price that underflows a float, zero cost limit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("price_in", "quoted"),
    [
        *_i9_param("1.0e-400", plain_fails=True, id="exponent"),
        *_i9_param(_TINY_PLAIN, plain_fails=True, id="400-places"),
    ],
)
def test_yaml_positive_price_under_a_zero_cost_limit_is_refused_before_sending(
    price_in: str,
    quoted: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I9 (零上限): a strictly positive input price with ``max_run_cost_usd: 0``.

    The rate is legal (finite, ``0 < p <= 1000``); every reservation
    ``E * p / 1e6`` is greater than 0, so the cost gate stops the run before
    the first request: no request, ``stopped: backend_budget``, the chunk job
    waits without spending an attempt.  As a plain YAML float the price reads
    ``0.0`` and both requests went out (audit #5).  The limit is written as
    a plain ``0`` (an integer, exact either way).
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body())
    loaded = write_raw_vault(
        setup,
        endpoint.url,
        {"price_in_per_mtok": price_in},
        quoted=quoted,
        max_output_tokens=M,
        max_run_tokens=10_000_000,
        price_out_per_mtok=0,
        max_run_cost_usd=0,
    )
    if not quoted:
        _assert_lossy_plain(loaded, "price_in_per_mtok", price_in)
    report = run_from_disk(setup)
    assert endpoint.requests == [], len(endpoint.requests)
    assert report.errors == {}, report
    assert report.stopped == "backend_budget", report
    _assert_nothing_spent(setup)


@pytest.mark.parametrize(
    "limit", ["0", "0.0", "0.00000000000000000000"], ids=["int", "decimal", "20-places"]
)
@QUOTING
def test_yaml_zero_prices_under_a_zero_cost_limit_are_sent(
    limit: str,
    quoted: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I9 / M13 positive control: zero prices cost exactly 0, equal to a zero
    limit, so both requests are sent; ``0``, ``0.0`` and twenty zero places
    are the same number (integer and decimal spellings, plain and quoted).
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body())
    write_raw_vault(
        setup,
        endpoint.url,
        {"price_in_per_mtok": "0", "price_out_per_mtok": "0.0", "max_run_cost_usd": limit},
        quoted=quoted,
        max_output_tokens=M,
        max_run_tokens=10_000_000,
    )
    report = run_from_disk(setup)
    assert report.errors == {}, report
    assert len(endpoint.requests) == 2, len(endpoint.requests)


# ---------------------------------------------------------------------------
# I9: the limit and the price compared to the last digit of their text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("price_out", "limit", "sent", "quoted"),
    [
        # Equal: 1024 * 0.42 / 1e6 = 0.00043008 -- sent (M13).
        *_i9_param("0.42", "0.00043008", True, plain_fails=False, id="equal"),
        # Limit 1e-22 below the reservation: refused.
        *_i9_param(
            "0.42", "0.0004300799999999999999", False, plain_fails=True, id="limit-1e-22-below"
        ),
        # Price 1e-20 above 0.42: the reservation is 1.024e-23 over the limit.
        *_i9_param(
            "0.42000000000000000001", "0.00043008", False, plain_fails=True, id="price-1e-20-above"
        ),
        # Integer and decimal spellings of the same price: equal, sent.
        *_i9_param("1", "0.001024", True, plain_fails=False, id="int-price-equal"),
        *_i9_param(
            "1.000000000000000000000",
            "0.001024",
            True,
            plain_fails=False,
            id="21-place-price-equal",
        ),
        *_i9_param(
            "1",
            "0.0010239999999999999999",
            False,
            plain_fails=True,
            id="int-price-limit-1e-22-below",
        ),
    ],
)
def test_yaml_cost_limit_and_price_are_compared_at_their_full_precision(
    price_out: str,
    limit: str,
    sent: bool,
    quoted: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I9 + M13: the first request's cost reservation against the limit, exact.

    ``price_in_per_mtok: 0``, so the reservation is ``M * out / 1e6`` with
    ``M = 1024`` (the request body's ``max_tokens``, checked when sent).

    - equal (``0.42`` / ``0.00043008``; ``1`` and ``1.000...0`` /
      ``0.001024``): the first request is sent;
    - a limit a few units of its last digit below the reservation, or a
      price a unit of its last digit above ``0.42``: the first request is not
      sent, ``stopped: backend_budget``, nothing spent.  As plain YAML floats
      these round to the equal pair and were sent (audit #5).

    The precondition checks that every non-equal case's decimal reservation
    really is greater than its limit and that the plain spelling is lossy.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    reservation = M * Decimal(price_out) / Decimal(1_000_000)
    _require((reservation <= Decimal(limit)) is sent, (reservation, limit))

    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body(usage=PROBE_USAGE))
    loaded = write_raw_vault(
        setup,
        endpoint.url,
        {"price_out_per_mtok": price_out, "max_run_cost_usd": limit},
        quoted=quoted,
        max_output_tokens=M,
        max_run_tokens=10_000_000,
        price_in_per_mtok=0,
    )
    if not quoted and not sent:
        lossy = [
            key
            for key, literal in (("price_out_per_mtok", price_out), ("max_run_cost_usd", limit))
            if isinstance(loaded[key], float) and Decimal(repr(loaded[key])) != Decimal(literal)
        ]
        _require(lossy, loaded)
    report = run_from_disk(setup)
    assert report.errors == {}, report
    if sent:
        assert len(endpoint.requests) >= 1, report
        import json

        assert json.loads(endpoint.requests[0])["max_tokens"] == M
    else:
        assert endpoint.requests == [], len(endpoint.requests)
        assert report.stopped == "backend_budget", report
        _assert_nothing_spent(setup)


# ---------------------------------------------------------------------------
# I9: a negative cost limit (sign kept)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("limit", "quoted"),
    [
        *_i9_param("-1.0e-400", plain_fails=True, id="exponent"),
        *_i9_param("-" + _TINY_PLAIN, plain_fails=True, id="400-places"),
    ],
)
def test_yaml_negative_cost_limit_never_sends(
    limit: str,
    quoted: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I9 (正负量值): a cost limit below zero by its last digit.

    With zero prices every reservation costs exactly 0, which is greater
    than a negative limit, so no request may go out.  The spec does not say
    whether a negative limit is refused at load (``bad_option``) or by the
    gate (``backend_budget``); either is accepted, as long as nothing is
    sent, nothing escapes and no attempt is spent.  As a plain YAML float the
    limit reads ``-0.0``, which equals the zero cost, and both requests went
    out.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body())
    loaded = write_raw_vault(
        setup,
        endpoint.url,
        {"max_run_cost_usd": limit},
        quoted=quoted,
        max_output_tokens=M,
        max_run_tokens=10_000_000,
        price_in_per_mtok=0,
        price_out_per_mtok=0,
    )
    if not quoted:
        _assert_lossy_plain(loaded, "max_run_cost_usd", limit)
    report = run_from_disk(setup)
    assert endpoint.requests == [], len(endpoint.requests)
    assert report.stopped == "backend_budget" or "unavailable:bad_option" in report.errors, report
    _assert_nothing_spent(setup)


# ---------------------------------------------------------------------------
# I10: the caller's decimal context
# ---------------------------------------------------------------------------


class HostDecimal:
    """The caller's decimal context: this thread's and ``DefaultContext``.

    ``install(prec, traps)`` sets both and returns the thread context it
    installed; ``restore()`` puts both back as they were before the test (it
    runs again at teardown).  ``decimal.Context()`` copies ``DefaultContext``,
    so a plain ``Context()`` is no way back.
    """

    def __init__(self) -> None:
        self._thread = decimal.getcontext().copy()
        self._prec = decimal.DefaultContext.prec
        self._traps = dict(decimal.DefaultContext.traps)
        self._flags = dict(decimal.DefaultContext.flags)

    def install(self, prec: int, traps: list[type[decimal.DecimalException]]) -> decimal.Context:
        on = set(traps)
        context = decimal.Context(prec=prec, traps=list(on), flags=[])
        decimal.setcontext(context)
        decimal.DefaultContext.prec = prec
        for signal in self._traps:
            decimal.DefaultContext.traps[signal] = signal in on
        return context

    def restore(self) -> None:
        decimal.DefaultContext.prec = self._prec
        for signal, value in self._traps.items():
            decimal.DefaultContext.traps[signal] = value
        for signal, value in self._flags.items():
            decimal.DefaultContext.flags[signal] = value
        decimal.setcontext(self._thread.copy())


@pytest.fixture
def host_decimal() -> Iterator[HostDecimal]:
    """A :class:`HostDecimal`; both contexts are restored after the test."""
    host = HostDecimal()
    try:
        yield host
    finally:
        host.restore()


#: Traps the default context already has (CPython): kept in every case.
DEFAULT_TRAPS = [decimal.InvalidOperation, decimal.DivisionByZero, decimal.Overflow]


def _build_backend(url: str, monkeypatch: pytest.MonkeyPatch, **options: Any) -> Any:
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    return support.build_adapter(url, **options)


def _embedded_run(setup: support.WorkerSetup, backend: Any) -> Any:
    try:
        return support.run_worker(setup, backend=backend)
    except Exception as exc:  # noqa: BLE001 -- an escaping exception is a defect
        raise AssertionError(f"worker pass raised {type(exc).__name__}: {exc}") from exc


def _expected_cost(
    requests: int, tokens_in: int, tokens_out: int, price_in: str, price_out: str
) -> Decimal:
    """The exact decimal cost of ``requests`` replies with the same usage."""
    with decimal.localcontext(decimal.Context(prec=200)):
        per = (tokens_in * Decimal(price_in) + tokens_out * Decimal(price_out)) / Decimal(1_000_000)
        return requests * per


def _assert_ledger(
    usage: dict[str, Any], requests: int, tokens_in: int, tokens_out: int, cost: Decimal
) -> None:
    """Both token counts and the cost hold every settlement (none is half done)."""
    assert usage["tokens_in"] == requests * tokens_in, usage
    assert usage["tokens_out"] == requests * tokens_out, usage
    shown = Decimal(str(usage["cost_usd"]))
    assert shown == cost.quantize(Decimal("0.000001"), context=decimal.Context(prec=200)), (
        usage,
        cost,
    )


#: The settlement case: reservation exact in 28 digits, settlement not.
#: ``E * 0.1234567890123456789012`` (22 digits, ``E`` up to four digits) is
#: at most 26 digits; ``9876543 * 0.1234567890123456789012`` is 29.
SETTLE_PRICE = "0.1234567890123456789012"
SETTLE_IN = 9_876_543
SETTLE_OUT = 5


@XFAIL_I10
@pytest.mark.parametrize("built", ["factory", "vault"])
def test_settlement_under_a_caller_inexact_trap_updates_tokens_and_cost_together(
    built: str,
    host_decimal: HostDecimal,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I10: the caller traps ``Inexact`` (precision 28, the default); the
    settlement is exact in the adapter's own context and atomic.

    Input price ``0.1234567890123456789012`` (22 digits), output price 0,
    cost limit 1000, every reply a legal body with trusted usage
    ``9876543/5``.  The reservation before the first request is exact in 28
    digits; the settlement ``9876543 * price`` needs 29, so a computation in
    the caller's context raises ``Inexact`` after the HTTP 200 (audit #5: the
    token ledger already counted, the cost ledger still 0, the job
    ``pending/1``).

    Required: nothing escapes, ``errors == {}``, the first chunk job is
    ``done`` with a summary, and -- adapter built by ``factory`` -- after the
    run ``usage()`` (read after the caller's context is restored; display
    under the caller's context is the next test) shows for every sent
    request both token counts and the exact cost (to 6 places).  Built from
    the vault file (quoted prices, so I9 is not involved) the job state alone
    is checked.  The caller's context keeps its precision and traps.
    """
    hostile = decimal.Context(prec=28, traps=[*DEFAULT_TRAPS, decimal.Inexact])
    for estimate in (1, 999, 9999):
        hostile.multiply(Decimal(estimate), Decimal(SETTLE_PRICE))  # exact: no trap
    with pytest.raises(decimal.Inexact):
        hostile.multiply(Decimal(SETTLE_IN), Decimal(SETTLE_PRICE))
    setup = make_setup(tmp_path / "run", monkeypatch)
    usage = {"prompt_tokens": SETTLE_IN, "completion_tokens": SETTLE_OUT, "total_tokens": 1}
    endpoint = endpoints(lambda _i: reply_body(usage=usage))
    options = {
        "max_output_tokens": M,
        "max_run_tokens": 1_000_000_000,
        "price_in_per_mtok": SETTLE_PRICE,
        "price_out_per_mtok": "0",
        "max_run_cost_usd": "1000",
    }
    backend = None
    if built == "factory":
        backend = _build_backend(endpoint.url, monkeypatch, **options)
    else:
        monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
        write_raw_vault(
            setup,
            endpoint.url,
            {key: str(value) for key, value in options.items() if isinstance(value, str)},
            quoted=True,
            **{key: value for key, value in options.items() if not isinstance(value, str)},
        )

    context = host_decimal.install(28, [*DEFAULT_TRAPS, decimal.Inexact])
    report = _embedded_run(setup, backend) if backend is not None else run_from_disk(setup)
    assert decimal.getcontext() is context and context.prec == 28, decimal.getcontext()
    assert context.traps[decimal.Inexact], context

    assert len(endpoint.requests) >= 1, report
    assert report.errors == {}, report
    jobs = chunk_jobs(setup)
    assert any(job["status"] == "done" for job in jobs), jobs
    assert support.summary_rows(setup), "no summary written"
    host_decimal.restore()
    if backend is not None:
        requests = len(endpoint.requests)
        cost = _expected_cost(requests, SETTLE_IN, SETTLE_OUT, SETTLE_PRICE, "0")
        _assert_ledger(backend.usage(), requests, SETTLE_IN, SETTLE_OUT, cost)


#: The low-precision case: 50000 input tokens at 123.4567891 USD/Mtok is
#: 6.172839455 USD per reply; two replies 12.34567891 (12.345679 shown).  In
#: a 6-digit context each charge would be 6.17284 and the sum 12.3457.
LOWP_PRICE = "123.4567891"
LOWP_IN = 50_000
LOWP_OUT = 0


@XFAIL_I10
@pytest.mark.parametrize(
    "traps",
    [
        pytest.param(DEFAULT_TRAPS, id="prec6-default-traps"),
        pytest.param(
            [*DEFAULT_TRAPS, decimal.Inexact, decimal.Rounded], id="prec6-inexact-rounded-traps"
        ),
    ],
)
def test_cost_arithmetic_ignores_a_low_caller_precision(
    traps: list[type[decimal.DecimalException]],
    host_decimal: HostDecimal,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I10: the caller's context has precision 6 (with or without
    ``Inexact``/``Rounded`` traps); the gate, the settlement and the ledger
    are still exact.

    Input price ``123.4567891``, output price 0, cost limit 1000, one session
    (chunk, then session summary), every reply trusted usage ``50000/0``.
    Required: both requests sent, nothing escapes, ``errors == {}``, the
    chunk summary written; ``usage()`` (read after the caller's context is
    restored) shows ``100000/0`` tokens and ``12.345679`` USD, the exact
    ``12.34567891`` to 6 places -- a 6-digit computation gives ``12.3457``.
    """
    setup = make_setup(tmp_path / "run", monkeypatch)
    usage = {"prompt_tokens": LOWP_IN, "completion_tokens": LOWP_OUT, "total_tokens": LOWP_IN}
    endpoint = endpoints(lambda _i: reply_body(usage=usage))
    backend = _build_backend(
        endpoint.url,
        monkeypatch,
        max_output_tokens=M,
        max_run_tokens=10_000_000,
        price_in_per_mtok=LOWP_PRICE,
        price_out_per_mtok="0",
        max_run_cost_usd="1000",
    )
    context = host_decimal.install(6, traps)
    report = _embedded_run(setup, backend)
    assert decimal.getcontext() is context and context.prec == 6, decimal.getcontext()
    host_decimal.restore()

    assert report.errors == {}, report
    assert len(endpoint.requests) == 2, (len(endpoint.requests), report)
    assert support.summary_rows(setup), "no summary written"
    cost = _expected_cost(2, LOWP_IN, LOWP_OUT, LOWP_PRICE, "0")
    _require(cost == Decimal("12.34567891"), cost)
    _assert_ledger(backend.usage(), 2, LOWP_IN, LOWP_OUT, cost)


@XFAIL_I10
def test_cost_gate_ignores_a_low_caller_precision(
    host_decimal: HostDecimal,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I10 (预算比较): the cost gate compares exactly under a 6-digit caller.

    ``price_in_per_mtok: 0``, output price ``0.4200001``, ``M = 1024``: the
    first reservation is ``0.0004300801024`` USD (13 significant digits).
    The limit ``0.0004300801`` is ``2.4e-14`` below it, so the first request
    must not go (``backend_budget``).  In a 6-digit context the reservation
    rounds to ``0.000430080`` and is let through.
    """
    reservation = M * Decimal("0.4200001") / Decimal(1_000_000)
    _require(reservation > Decimal("0.0004300801"), reservation)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body(usage=PROBE_USAGE))
    backend = _build_backend(
        endpoint.url,
        monkeypatch,
        max_output_tokens=M,
        max_run_tokens=10_000_000,
        price_in_per_mtok="0",
        price_out_per_mtok="0.4200001",
        max_run_cost_usd="0.0004300801",
    )
    host_decimal.install(6, DEFAULT_TRAPS)
    report = _embedded_run(setup, backend)
    assert endpoint.requests == [], len(endpoint.requests)
    assert report.errors == {}, report
    assert report.stopped == "backend_budget", report
    _assert_nothing_spent(setup)


def test_cost_gate_equal_under_a_low_caller_precision_control(
    host_decimal: HostDecimal,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Control for the gate test above: a limit equal to the exact
    reservation ``0.0004300801024`` sends the first request under the same
    6-digit caller with default traps (it passes on ``c6205456`` too, so the
    gate test's failure there is the precision, not the setup).
    """
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body(usage=PROBE_USAGE))
    backend = _build_backend(
        endpoint.url,
        monkeypatch,
        max_output_tokens=M,
        max_run_tokens=10_000_000,
        price_in_per_mtok="0",
        price_out_per_mtok="0.4200001",
        max_run_cost_usd="0.0004300801024",
    )
    host_decimal.install(6, DEFAULT_TRAPS)
    report = _embedded_run(setup, backend)
    assert len(endpoint.requests) >= 1, report
    assert report.errors == {}, report


def test_settlement_without_a_hostile_context_control(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Control for the I10 settlement checks: the same configuration and
    replies as the low-precision case, the caller's context left at the
    interpreter default; the ledger reads ``100000/0`` and ``12.345679``.
    It passes on ``c6205456``, so the I10 failures there come from the
    caller's context, not from the setup or ``usage()``.
    """
    setup = make_setup(tmp_path / "run", monkeypatch)
    usage = {"prompt_tokens": LOWP_IN, "completion_tokens": LOWP_OUT, "total_tokens": LOWP_IN}
    endpoint = endpoints(lambda _i: reply_body(usage=usage))
    backend = _build_backend(
        endpoint.url,
        monkeypatch,
        max_output_tokens=M,
        max_run_tokens=10_000_000,
        price_in_per_mtok=LOWP_PRICE,
        price_out_per_mtok="0",
        max_run_cost_usd="1000",
    )
    report = _embedded_run(setup, backend)
    assert report.errors == {}, report
    assert len(endpoint.requests) == 2, len(endpoint.requests)
    _assert_ledger(
        backend.usage(), 2, LOWP_IN, LOWP_OUT, _expected_cost(2, LOWP_IN, LOWP_OUT, LOWP_PRICE, "0")
    )


@XFAIL_I10
@pytest.mark.parametrize(
    "traps",
    [
        pytest.param(DEFAULT_TRAPS, id="prec6-default-traps"),
        pytest.param(
            [*DEFAULT_TRAPS, decimal.Inexact, decimal.Rounded], id="prec6-inexact-rounded-traps"
        ),
    ],
)
def test_usage_display_under_a_low_caller_precision(
    traps: list[type[decimal.DecimalException]],
    host_decimal: HostDecimal,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I10 + M13 (仅展示舍入): ``usage()`` called by a caller whose context
    has precision 6 still shows the exact ledger rounded to 6 places.

    The run itself uses the interpreter default context (the ledger is
    ``12.34567891`` USD, as in the control above); only the ``usage()``
    call is made under the 6-digit context.  Audit #5: a 6-digit caller got
    ``InvalidOperation`` from the display.  Required: no exception,
    ``100000/0`` tokens, ``12.345679``.
    """
    setup = make_setup(tmp_path / "run", monkeypatch)
    usage = {"prompt_tokens": LOWP_IN, "completion_tokens": LOWP_OUT, "total_tokens": LOWP_IN}
    endpoint = endpoints(lambda _i: reply_body(usage=usage))
    backend = _build_backend(
        endpoint.url,
        monkeypatch,
        max_output_tokens=M,
        max_run_tokens=10_000_000,
        price_in_per_mtok=LOWP_PRICE,
        price_out_per_mtok="0",
        max_run_cost_usd="1000",
    )
    report = _embedded_run(setup, backend)
    _require(report.errors == {} and len(endpoint.requests) == 2, report)
    host_decimal.install(6, traps)
    try:
        shown = backend.usage()
    except decimal.DecimalException as exc:
        raise AssertionError(
            f"usage() raised {type(exc).__name__} under the caller's context"
        ) from exc
    host_decimal.restore()
    _assert_ledger(
        shown, 2, LOWP_IN, LOWP_OUT, _expected_cost(2, LOWP_IN, LOWP_OUT, LOWP_PRICE, "0")
    )


# ---------------------------------------------------------------------------
# -0 is trusted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("prompt", "completion"),
    [
        pytest.param("-0", "19", id="prompt-minus-0", marks=XFAIL_NEG0),
        pytest.param("7", "-0", id="completion-minus-0", marks=XFAIL_NEG0),
        pytest.param("-0", "-0", id="both-minus-0", marks=XFAIL_NEG0),
        pytest.param("0", "19", id="plain-0-control"),
    ],
)
def test_minus_zero_literal_is_trusted_as_zero(
    prompt: str,
    completion: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """第 6 轮 ``-0`` 口径: ``-0`` is judged by value, equals ``0``, trusted.

    One session (chunk, then session summary), zero prices, a token budget
    of 10,000,000.  The first reply's ``usage`` carries the literal pair, the
    second a trusted ``10/5``.  Required: both sent, ``errors == {}``, the
    chunk summary written, and ``usage()`` shows exactly the reported counts
    summed (``-0`` as 0) -- not the reservation ``E + M`` (``M = 1024``) that
    an untrusted usage is charged.  ``0/19`` is the control.
    """
    raw = f'{{"prompt_tokens": {prompt}, "completion_tokens": {completion}, "total_tokens": 19}}'

    def reply(index: int) -> bytes:
        return reply_body(raw_usage=raw) if index == 0 else reply_body(usage=PROBE_USAGE)

    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(reply)
    backend = _build_backend(
        endpoint.url,
        monkeypatch,
        max_output_tokens=M,
        max_run_tokens=10_000_000,
        price_in_per_mtok=0,
        price_out_per_mtok=0,
        max_run_cost_usd=1,
    )
    report = _embedded_run(setup, backend)
    assert report.errors == {}, report
    assert len(endpoint.requests) == 2, len(endpoint.requests)
    assert support.summary_rows(setup), "no summary written"
    usage = backend.usage()
    assert usage["tokens_in"] == abs(int(prompt)) + PROBE_USAGE["prompt_tokens"], usage
    assert usage["tokens_out"] == abs(int(completion)) + PROBE_USAGE["completion_tokens"], usage
