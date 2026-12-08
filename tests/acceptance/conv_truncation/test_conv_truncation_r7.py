"""Round-7 acceptance tests for ``fix-conv-summary-truncation`` (target 0.8.2).

The planner rulings "依据 Claude 复审 #6" (2026-12-07,
``planner-rulings-conv-trunc-audit5-20261207.md``) add the items this file
checks, black box and offline:

- I11 (决定 3): when the vault YAML on disk is read, any of the three money
  keys (``price_in_per_mtok``, ``price_out_per_mtok``, ``max_run_cost_usd``)
  that is parsed as a ``float`` -- including a value brought into
  ``conversations.options`` by a YAML merge key ``<<:`` or through an
  anchor -- is refused as ``bad_option``: no request, no attempt spent.
- I12 (决定 1/2): the fixed money context rounds toward +infinity
  (``ROUND_CEILING``) with ``Emin = MIN_EMIN``; the number of decimal places
  stays unlimited (M14).  A price beyond the precision only ever costs more,
  never less, and a tiny strictly positive price never underflows to 0: a
  positive price under a zero cost limit sends nothing.
- M15: an empty or comment-only ``vault.yaml`` is an ``IntegrityError``
  again (not ``AttributeError``).
- M16: a recursive anchor anywhere in ``vault.yaml`` gives a controlled
  error (``IntegrityError``), never an escaping ``RecursionError``.
- M17: a key that shares an anchor with a money key keeps its own YAML type.

How the files are driven
------------------------
- I11 / I12 write ``vault.yaml`` as raw text and let the worker build the
  adapter from that file (``open_worker(vault, backend=None)``), the same
  path as the CLI worker (helpers shared with the round-6 file).  A
  precondition reads the file back with ``yaml.safe_load`` and checks that
  the merged / aliased money value really is a ``float`` there (so the case
  discriminates).
- M15-M17 call the public ``Repository(vault).read_config()`` and
  ``memfw.conversations.service.read_config(vault)``; M15 also runs the
  ``memfw conversations status`` CLI of the interpreter under test.
- Cost reservation of one attempt: ``(E*in + M*out) / 1e6`` with
  ``M = 1024``; ``price_in_per_mtok: 0`` where ``E`` must not matter.

Strict xfail
------------
Nodes that fail on the r6 delivery ``3104152c`` carry
``xfail(strict=True, raises=AssertionError, reason="closed by
fix-conv-summary-truncation r7 ...")``.  Every other node passes on
``3104152c`` and runs plain.  A broken premise raises ``PreconditionError``
(not an ``AssertionError``), which a strict xfail never swallows.

Everything is synthetic; the only sockets go to a loopback stand-in.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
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
from test_conv_truncation_r6 import (
    PreconditionError,
    _assert_nothing_spent,
    _require,
    run_from_disk,
)


def _closed_by_r7(item: str) -> pytest.MarkDecorator:
    return pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason=f"closed by fix-conv-summary-truncation r7 ({item})",
    )


XFAIL_I11 = _closed_by_r7(
    "I11: a money key merged in by '<<:' is a float and is accepted on 3104152c"
)
XFAIL_I12 = _closed_by_r7(
    "I12: _MONEY rounds half-even with Emin=-999999 on 3104152c (underflow / round-down)"
)
XFAIL_M15 = _closed_by_r7("M15: empty vault.yaml raises AttributeError on 3104152c")
XFAIL_M16 = _closed_by_r7("M16: a recursive anchor raises RecursionError on 3104152c")
XFAIL_M17 = _closed_by_r7("M17: a key sharing an anchor with a money key turns str on 3104152c")

MONEY_KEYS = ("price_in_per_mtok", "price_out_per_mtok", "max_run_cost_usd")


# ---------------------------------------------------------------------------
# Raw vault text with a header (anchors) and a merge line in options
# ---------------------------------------------------------------------------


def write_vault_text(
    setup: support.WorkerSetup,
    url: str,
    *,
    header: str = "",
    merge: str | None = None,
    literals: dict[str, str] | None = None,
    **options: Any,
) -> dict[str, Any]:
    """Write ``vault.yaml``: ``header`` (top-level YAML text, e.g. anchored
    mappings) first, then the usual ``safe_dump`` config whose
    ``conversations.options`` gets ``<<: {merge}`` as its first entry and
    each of ``literals`` spelled verbatim.  Returns the options as
    ``yaml.safe_load`` reads them back (for preconditions).
    """
    import yaml

    literals = literals or {}
    placeholders = {key: f"__R7_RAW_{index}__" for index, key in enumerate(literals)}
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
        text = text.replace(placeholder, literal)
    if merge is not None:
        _require(text.count("\n  options:\n") == 1, text)
        text = text.replace("\n  options:\n", f"\n  options:\n    <<: {merge}\n")
    text = header + text
    path = setup.vault / "vault.yaml"
    path.write_text(text, encoding="utf-8")
    return yaml.safe_load(path.read_text(encoding="utf-8"))["conversations"]["options"]


def _require_float(loaded: dict[str, Any], key: str) -> None:
    """Precondition: the YAML 1.1 reading of ``key`` is a ``float``."""
    _require(isinstance(loaded.get(key), float), (key, loaded.get(key)))


def _assert_refused_bad_option(report: Any, endpoint: RawEndpoint, setup: Any) -> None:
    assert endpoint.requests == [], len(endpoint.requests)
    assert "unavailable:bad_option" in report.errors, report
    _assert_nothing_spent(setup)


# ---------------------------------------------------------------------------
# I11: a money value merged in by '<<:' (or brought in by an anchor) is a float
# ---------------------------------------------------------------------------

_TIGHT_LIMIT = "0.0004300799999999999999"  # 1e-22 below 1024 * 0.42 / 1e6

I11_MERGED = [
    # Audit #6 trigger A: price 1e-14 above the M14 bound, reads 1000.0.
    pytest.param(
        "x-defaults: &d\n  price_in_per_mtok: 1000.00000000000001\n",
        "*d",
        "price_in_per_mtok",
        {"price_out_per_mtok": "0.42", "max_run_cost_usd": "10"},
        id="A-in-over-1000-merged",
        marks=XFAIL_I11,
    ),
    # Audit #6 trigger D: limit 1e-22 below the first reservation, reads equal.
    pytest.param(
        f"x-defaults: &d\n  max_run_cost_usd: {_TIGHT_LIMIT}\n",
        "*d",
        "max_run_cost_usd",
        {"price_in_per_mtok": "0", "price_out_per_mtok": "0.42"},
        id="D-limit-1e-22-below-merged",
        marks=XFAIL_I11,
    ),
    # 决定 3 for each key: an in-range float merged in is refused all the same.
    pytest.param(
        "x-defaults: &d\n  price_in_per_mtok: 0.28\n",
        "*d",
        "price_in_per_mtok",
        {"price_out_per_mtok": "0.42", "max_run_cost_usd": "10"},
        id="in-0.28-merged",
        marks=XFAIL_I11,
    ),
    pytest.param(
        "x-defaults: &d\n  price_out_per_mtok: 0.42\n",
        "*d",
        "price_out_per_mtok",
        {"price_in_per_mtok": "0.28", "max_run_cost_usd": "10"},
        id="out-0.42-merged",
        marks=XFAIL_I11,
    ),
    pytest.param(
        "x-defaults: &d\n  max_run_cost_usd: 10.5\n",
        "*d",
        "max_run_cost_usd",
        {"price_in_per_mtok": "0.28", "price_out_per_mtok": "0.42"},
        id="limit-10.5-merged",
        marks=XFAIL_I11,
    ),
    # Nested merge: the anchored mapping itself merges another one.
    pytest.param(
        "x-base: &b\n  price_out_per_mtok: 1000.00000000000001\nx-defaults: &d\n  <<: *b\n",
        "*d",
        "price_out_per_mtok",
        {"price_in_per_mtok": "0", "max_run_cost_usd": "10"},
        id="out-over-1000-nested-merge",
        marks=XFAIL_I11,
    ),
    # A merge list; the money value reaches the merged mapping via an anchor.
    pytest.param(
        f"x-limit: &c {_TIGHT_LIMIT}\n"
        "x-a: &a\n  max_run_cost_usd: *c\nx-b: &b\n  max_run_tokens: 10000000\n",
        "[*a, *b]",
        "max_run_cost_usd",
        {"price_in_per_mtok": "0", "price_out_per_mtok": "0.42"},
        id="limit-merge-list-via-anchor",
        marks=XFAIL_I11,
    ),
]


@pytest.mark.parametrize(("header", "merge", "field", "direct"), I11_MERGED)
def test_money_merged_in_as_a_float_is_bad_option(
    header: str,
    merge: str,
    field: str,
    direct: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I11 / 决定 3: a money key that reaches ``conversations.options`` as a
    YAML ``float`` through ``<<:`` is ``unavailable:bad_option``.

    The other money keys are written directly in options (plain).  Two
    passes from the vault file on disk, each: no request, ``bad_option``,
    the chunk job never spends an attempt.  On ``3104152c`` the merged float
    was accepted (``Decimal(str(float))``): trigger A sent 2 requests,
    trigger D 1, the in-range ones were sent.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body(usage=PROBE_USAGE))
    options: dict[str, Any] = {"max_output_tokens": M}
    if "max_run_tokens" not in header:
        options["max_run_tokens"] = 10_000_000
    loaded = write_vault_text(
        setup, endpoint.url, header=header, merge=merge, literals=direct, **options
    )
    _require_float(loaded, field)
    for _pass in range(2):
        report = run_from_disk(setup)
        _assert_refused_bad_option(report, endpoint, setup)


@pytest.mark.parametrize(
    ("header", "field", "direct"),
    [
        pytest.param(
            "x-defaults: &d\n  price_in_per_mtok: '0.28'\n",
            "price_in_per_mtok",
            {"price_out_per_mtok": "0.42", "max_run_cost_usd": "10"},
            id="in-quoted-string-merged",
        ),
        pytest.param(
            "x-defaults: &d\n  price_out_per_mtok: 0\n",
            "price_out_per_mtok",
            {"price_in_per_mtok": "0.28", "max_run_cost_usd": "10"},
            id="out-int-merged",
        ),
        pytest.param(
            "x-defaults: &d\n  max_run_cost_usd: '10'\n",
            "max_run_cost_usd",
            {"price_in_per_mtok": "0.28", "price_out_per_mtok": "0.42"},
            id="limit-quoted-string-merged",
        ),
    ],
)
def test_money_merged_in_as_text_or_int_is_accepted_control(
    header: str,
    field: str,
    direct: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Control for I11: 决定 3 refuses a merged *float*; a merged quoted
    string or integer is not a float (exact text either way) and the run is
    sent as usual (``errors == {}``, at least one request).  It also shows
    that the merge key itself is not what the I11 cases above refuse.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body(usage=PROBE_USAGE))
    loaded = write_vault_text(
        setup,
        endpoint.url,
        header=header,
        merge="*d",
        literals=direct,
        max_output_tokens=M,
        max_run_tokens=10_000_000,
    )
    _require(not isinstance(loaded.get(field), float), loaded)
    report = run_from_disk(setup)
    assert report.errors == {}, report
    assert len(endpoint.requests) >= 1, report


@pytest.mark.parametrize(
    ("header", "literals", "refusals"),
    [
        # An alias to a scalar anchored outside options; out of M14 range
        # whether read as the float 1000.0 (refused: float) or as its text.
        pytest.param(
            "x-anchor:\n  p: &p 1000.00000000000001\n",
            {
                "price_in_per_mtok": "*p",
                "price_out_per_mtok": "0.42",
                "max_run_cost_usd": "10",
            },
            ("bad_option",),
            id="alias-in-over-1000",
        ),
        # Explicit !!float tag directly in options: a float (refused), or its
        # text (out of range) -- bad_option either way.
        pytest.param(
            "",
            {
                "price_in_per_mtok": "!!float 1000.00000000000001",
                "price_out_per_mtok": "0.42",
                "max_run_cost_usd": "10",
            },
            ("bad_option",),
            id="explicit-float-tag-over-1000",
        ),
        # An alias to a limit 1e-22 below the reservation: refused as a float
        # (bad_option) or, read as its text, stopped by the gate.
        pytest.param(
            f"x-anchor:\n  c: &c {_TIGHT_LIMIT}\n",
            {
                "price_in_per_mtok": "0",
                "price_out_per_mtok": "0.42",
                "max_run_cost_usd": "*c",
            },
            ("bad_option", "backend_budget"),
            id="alias-limit-1e-22-below",
        ),
    ],
)
def test_money_brought_in_by_an_alias_never_sends(
    header: str,
    literals: dict[str, str],
    refusals: tuple[str, ...],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I11 (锚点带入) and the explicit ``!!float`` tag, written so that the two
    readings of the ruling agree: whether the implementation refuses the
    aliased float (``bad_option``) or keeps the anchored scalar's text, the
    value is out of range / over the limit, so no request is sent and no
    attempt is spent.  (Which of the two readings applies to a direct alias
    is left open; see the round-7 report.)
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body(usage=PROBE_USAGE))
    loaded = write_vault_text(
        setup,
        endpoint.url,
        header=header,
        literals=literals,
        max_output_tokens=M,
        max_run_tokens=10_000_000,
    )
    field = next(key for key, text in literals.items() if text.startswith(("*", "!!")))
    _require_float(loaded, field)
    report = run_from_disk(setup)
    assert endpoint.requests == [], len(endpoint.requests)
    outcome = (
        "bad_option"
        if "unavailable:bad_option" in report.errors
        else ("backend_budget" if report.stopped == "backend_budget" else None)
    )
    assert outcome in refusals, report
    _assert_nothing_spent(setup)


# ---------------------------------------------------------------------------
# I12: round toward +infinity, no underflow
# ---------------------------------------------------------------------------


def _i12_param(price: str, *, field: str, quoted: bool, id: str) -> Any:
    literal = "'" + price + "'" if quoted else price
    return pytest.param(field, literal, id=id, marks=XFAIL_I12)


@pytest.mark.parametrize(
    ("field", "literal"),
    [
        _i12_param(
            "1.0e-1001000", field="price_in_per_mtok", quoted=False, id="in-1e-1001000-plain"
        ),
        _i12_param(
            "1.0e-1001000", field="price_in_per_mtok", quoted=True, id="in-1e-1001000-quoted"
        ),
        _i12_param(
            "1.0e-1002000", field="price_in_per_mtok", quoted=False, id="in-1e-1002000-plain"
        ),
        _i12_param(
            "1.0e-1002000", field="price_in_per_mtok", quoted=True, id="in-1e-1002000-quoted"
        ),
        _i12_param(
            "1e-1001000", field="price_in_per_mtok", quoted=False, id="in-1e-1001000-yaml-str"
        ),
        _i12_param(
            "1.0e-1002000", field="price_out_per_mtok", quoted=False, id="out-1e-1002000-plain"
        ),
    ],
)
def test_tiny_positive_price_under_a_zero_cost_limit_sends_nothing(
    field: str,
    literal: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I12 / 决定 1: a strictly positive price far below ``1e-1000998`` and a
    zero cost limit.

    The exact reservation is greater than 0, so the cost gate must stop the
    run before the first request: no request, ``stopped: backend_budget``,
    ``errors == {}``, nothing spent.  On ``3104152c`` (half-even, Emin
    -999999) the reservation underflowed to 0 and both requests were sent.
    The other price is 0, the limit a plain integer ``0``.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    other = "price_out_per_mtok" if field == "price_in_per_mtok" else "price_in_per_mtok"
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body())
    loaded = write_vault_text(
        setup,
        endpoint.url,
        literals={field: literal, other: "0", "max_run_cost_usd": "0"},
        max_output_tokens=M,
        max_run_tokens=10_000_000,
    )
    _require(loaded[field] in (0.0, literal.strip("'")), loaded)
    report = run_from_disk(setup)
    assert endpoint.requests == [], len(endpoint.requests)
    assert report.errors == {}, report
    assert report.stopped == "backend_budget", report
    _assert_nothing_spent(setup)


def test_tiny_positive_price_under_a_positive_limit_is_sent_control(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Control for I12: the same tiny price under a limit of 1 USD is legal
    (``0 < p <= 1000``, M14 sets no exponent bound) and is sent; the I12
    cases above fail only because the limit is 0.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body())
    write_vault_text(
        setup,
        endpoint.url,
        literals={
            "price_in_per_mtok": "1.0e-1001000",
            "price_out_per_mtok": "0",
            "max_run_cost_usd": "1",
        },
        max_output_tokens=M,
        max_run_tokens=10_000_000,
    )
    report = run_from_disk(setup)
    assert report.errors == {}, report
    assert len(endpoint.requests) >= 1, report


#: ``1.`` then 1000 zeros then ``1``: 1002 significant digits, in M14 range.
_OVER_PRECISION_PRICE = "1." + "0" * 1000 + "1"
#: The same number of places, exactly 1.
_EXACT_ONE_LONG = "1." + "0" * 1001


@pytest.mark.parametrize(
    ("price_out", "sent"),
    [
        pytest.param(_OVER_PRECISION_PRICE, False, id="price-1e-1001-above-1", marks=XFAIL_I12),
        pytest.param(_EXACT_ONE_LONG, True, id="exact-1-with-1001-zeros-control"),
        pytest.param("1", True, id="int-1-control"),
    ],
)
def test_reservation_beyond_the_precision_rounds_up_at_the_gate(
    price_out: str,
    sent: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I12 / 决定 1 (超精度价格只多不少): the reservation ``1024 * out / 1e6``
    against the limit ``0.001024``, ``price_in_per_mtok: 0``.

    - ``out = 1.000...0001`` (1002 significant digits): the exact
      reservation is ``1.024e-1007`` above the limit.  Rounded half-even to
      1000 digits (``3104152c``) it equals the limit and was sent; rounded
      toward +infinity it stays above: not sent, ``backend_budget``.
    - Controls: ``1`` and ``1.`` with 1001 zeros are exactly 1, the
      reservation equals the limit and the first request is sent (rounding
      up never changes an exact value).
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    import decimal

    with decimal.localcontext(decimal.Context(prec=5000)):
        reservation = M * Decimal(price_out) / Decimal(1_000_000)
        _require((reservation <= Decimal("0.001024")) is sent, reservation)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body(usage=PROBE_USAGE))
    write_vault_text(
        setup,
        endpoint.url,
        literals={
            "price_in_per_mtok": "0",
            "price_out_per_mtok": price_out,
            "max_run_cost_usd": "0.001024",
        },
        max_output_tokens=M,
        max_run_tokens=10_000_000,
    )
    report = run_from_disk(setup)
    assert report.errors == {}, report
    if sent:
        assert len(endpoint.requests) >= 1, report
    else:
        assert endpoint.requests == [], len(endpoint.requests)
        assert report.stopped == "backend_budget", report
        _assert_nothing_spent(setup)


# ---------------------------------------------------------------------------
# M15-M17: reading vault.yaml
# ---------------------------------------------------------------------------


def _write(vault: Path, text: str) -> Path:
    vault.mkdir(parents=True, exist_ok=True)
    (vault / "vault.yaml").write_text(text, encoding="utf-8")
    return vault


def _read_both(vault: Path) -> list[tuple[str, Any]]:
    """``(reader, result-or-exception)`` for both public config readers."""
    from memfw.conversations.service import read_config
    from memfw.core.repository import Repository

    out: list[tuple[str, Any]] = []
    for name, call in (
        ("Repository.read_config", lambda: Repository(vault).read_config()),
        ("service.read_config", lambda: read_config(vault)),
    ):
        try:
            out.append((name, call()))
        except BaseException as exc:  # noqa: BLE001 -- the type is the check
            out.append((name, exc))
    return out


EMPTY_FILES = [
    pytest.param("", id="empty", marks=XFAIL_M15),
    pytest.param("# nothing here\n", id="comment-only", marks=XFAIL_M15),
    pytest.param("\n\n# a\n   \n# b\n", id="blank-and-comments", marks=XFAIL_M15),
]


@pytest.mark.parametrize("text", EMPTY_FILES)
def test_empty_vault_yaml_is_an_integrity_error(text: str, tmp_path: Path) -> None:
    """M15: an empty or comment-only ``vault.yaml`` raises ``IntegrityError``
    (a ``MemfwError``) from both public readers -- the controlled error that
    callers catching ``MemfwError`` degrade on -- never ``AttributeError``.
    """
    from memfw.core.errors import IntegrityError

    vault = _write(tmp_path / "vault", text)
    for name, result in _read_both(vault):
        assert isinstance(result, IntegrityError), (name, type(result).__name__, result)


def test_empty_document_marker_is_an_integrity_error_control(tmp_path: Path) -> None:
    """Control for M15: ``---`` alone (an explicit null document) was an
    ``IntegrityError`` before and stays one."""
    from memfw.core.errors import IntegrityError

    vault = _write(tmp_path / "vault", "---\n")
    for name, result in _read_both(vault):
        assert isinstance(result, IntegrityError), (name, type(result).__name__, result)


@XFAIL_M15
def test_empty_vault_yaml_cli_status_reports_cleanly(tmp_path: Path) -> None:
    """M15 at the CLI: ``memfw conversations status --root <vault>`` on an
    empty ``vault.yaml`` prints no traceback and no ``AttributeError``
    (audit #6 saw a traceback).  The exit code is not prescribed.
    """
    cli = Path(sys.executable).parent / "memfw"
    _require(cli.exists(), cli)
    home = tmp_path / "home"
    home.mkdir()
    vault = _write(home / "vault", "")
    env = {
        "HOME": str(home),
        "TMPDIR": str(tmp_path),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    }
    if "SYSTEMROOT" in os.environ:  # pragma: no cover - not on POSIX
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    proc = subprocess.run(
        [str(cli), "conversations", "status", "--root", str(vault)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    combined = proc.stdout + proc.stderr
    assert "Traceback" not in combined, combined[-2000:]
    assert "AttributeError" not in combined, combined[-2000:]


RECURSIVE = [
    pytest.param("schema_version: 1\nx-loop: &a [*a]\n", id="sequence-elsewhere", marks=XFAIL_M16),
    pytest.param(
        "schema_version: 1\nx-loop: &m\n  self: *m\n", id="mapping-elsewhere", marks=XFAIL_M16
    ),
    pytest.param(
        "schema_version: 1\nconversations:\n  options:\n    extra: &a [*a]\n",
        id="in-options",
        marks=XFAIL_M16,
    ),
    pytest.param(
        "schema_version: 1\nconversations:\n  options:\n    price_in_per_mtok: &a [*a]\n",
        id="on-a-money-key",
        marks=XFAIL_M16,
    ),
]


@pytest.mark.parametrize("text", RECURSIVE)
def test_recursive_anchor_is_a_controlled_error(text: str, tmp_path: Path) -> None:
    """M16: a recursive anchor anywhere in ``vault.yaml`` never lets a
    ``RecursionError`` (or any other non-``MemfwError``) escape from the
    public readers.  The ruling asks for a controlled error; an
    ``IntegrityError`` is required whenever the read fails.  (A successful
    read, as on ``c6205456`` for a loop outside the conversations block, is
    tolerated; see the round-7 report.)
    """
    from memfw.core.errors import IntegrityError

    vault = _write(tmp_path / "vault", text)
    for name, result in _read_both(vault):
        if isinstance(result, BaseException):
            assert isinstance(result, IntegrityError), (name, type(result).__name__)


def _other_value(config: dict[str, Any], path: tuple[str, ...]) -> Any:
    value: Any = config
    for part in path:
        value = value[part]
    return value


SHARED_ANCHOR = [
    pytest.param(
        "schema_version: 1\nconversations:\n  options:\n    price_in_per_mtok: &p 0.28\n"
        "retrieval_extra:\n  weight: *p\n",
        ("retrieval_extra", "weight"),
        0.28,
        id="anchor-on-money-alias-elsewhere",
        marks=XFAIL_M17,
    ),
    pytest.param(
        "schema_version: 1\nx-anchor:\n  weight: &p 0.28\nconversations:\n  options:\n"
        "    price_in_per_mtok: *p\n",
        ("x-anchor", "weight"),
        0.28,
        id="anchor-elsewhere-alias-on-money",
        marks=XFAIL_M17,
    ),
    pytest.param(
        "schema_version: 1\nconversations:\n  options:\n    max_run_cost_usd: &p 2.5\n"
        "    timeout_s: *p\n",
        ("conversations", "options", "timeout_s"),
        2.5,
        id="sibling-in-options",
        marks=XFAIL_M17,
    ),
    pytest.param(
        "schema_version: 1\nconversations:\n  options:\n    price_out_per_mtok: &p 3\n"
        "retrieval_extra:\n  count: *p\n",
        ("retrieval_extra", "count"),
        3,
        id="int-anchor-on-money-alias-elsewhere",
        marks=XFAIL_M17,
    ),
    pytest.param(
        "schema_version: 1\nx-defaults: &d\n  price_in_per_mtok: 0.28\n  weight: 0.5\n"
        "conversations:\n  options:\n    <<: *d\nretrieval_extra:\n  <<: *d\n",
        ("retrieval_extra", "price_in_per_mtok"),
        0.28,
        id="merge-source-shared-elsewhere",
    ),
    pytest.param(
        "schema_version: 1\nx-defaults: &d\n  price_in_per_mtok: 0.28\n  timeout_s: 1.5\n"
        "conversations:\n  options:\n    <<: *d\n",
        ("conversations", "options", "timeout_s"),
        1.5,
        id="merged-non-money-key",
    ),
]


@pytest.mark.parametrize(("text", "path", "expected"), SHARED_ANCHOR)
def test_key_sharing_an_anchor_with_a_money_key_keeps_its_type(
    text: str, path: tuple[str, ...], expected: Any, tmp_path: Path
) -> None:
    """M17: a key outside the three ``conversations.options`` money keys
    keeps the YAML type of its scalar even when the scalar node is shared
    with a money key (anchor/alias, merge source).  Checked on
    ``Repository(vault).read_config()``; the money key itself is not
    checked here (I11 decides that).
    """
    from memfw.core.repository import Repository

    vault = _write(tmp_path / "vault", text)
    try:
        config = Repository(vault).read_config()
    except Exception as exc:  # noqa: BLE001
        raise PreconditionError(f"read_config raised {type(exc).__name__}: {exc}") from exc
    value = _other_value(config, path)
    assert type(value) is type(expected) and value == expected, (path, value)
