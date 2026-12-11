"""Round-8 acceptance tests for ``fix-conv-summary-truncation`` (target 0.8.2).

Written from the planner rulings 「依据复审 #7（Claude，2026-12-08，FAIL
fe4e3b1f）与验收 r7」 in ``planner-rulings-conv-trunc-audit5-20261207.md``,
black box and offline:

- I13 (Important) -> 一律拒绝: a value of one of the three money keys
  (``price_in_per_mtok``, ``price_out_per_mtok``, ``max_run_cost_usd``)
  that reaches ``conversations.options`` through a ``<<:`` merge key or an
  anchor/alias is refused as ``bad_option`` with no request -- whatever YAML
  reads it as: int, float, (quoted) string or ``!!float``.  A money value
  written directly keeps the existing rules (exact text; ``017`` is 17,
  ``0x10`` is ``bad_option``).
- M18: ``read_config`` caps alias expansion; over the cap it is a
  ``bad_option`` error, it never hangs.  The 470-byte, 7-level, fan-out-10
  sample ("billion laughs" shape, not recursive) finishes in under 1 s.
- M19: deep nesting without any anchor reports 「嵌套过深」, not a
  recursive anchor.
- 验收口径 (3): a cost limit spelled exactly equal to a reservation with more
  than 1000 significant digits is refused (the reservation is rounded up,
  决定 1); this file documents it.

The "merged quoted string / integer is sent" controls of round 7 and the
mandatory M16 ``IntegrityError`` (验收口径 (2)) live in the round-7 file,
which round 8 edited in place.  No node carries an xfail marker
(验收口径 (4)).

Paths that "bring in" a money value (I13), all written to ``vault.yaml`` on
disk and run through ``open_worker(vault, backend=None)``:

- ``merge``: ``x-defaults: &d {KEY: VALUE}`` and ``<<: *d`` in options;
- ``alias``: ``x-anchor: {v: &v VALUE}`` and ``KEY: *v`` in options;
- ``shared-anchor``: ``KEY: &v VALUE`` in options and a second top-level
  key ``zz-ref: *v`` (the money node is shared with another key; audit #7's
  I13 trigger for the r7 regression).

Everything is synthetic; the only sockets go to a loopback stand-in.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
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
from test_conv_truncation_r6 import _assert_nothing_spent, _require, run_from_disk
from test_conv_truncation_r7 import (
    _assert_refused_bad_option,
    _read_both,
    _write,
    write_vault_text,
)

#: The money keys and the values the other two get when written directly.
DIRECT_DEFAULTS = {
    "price_in_per_mtok": "0.28",
    "price_out_per_mtok": "0.42",
    "max_run_cost_usd": "10",
}

#: In-range spellings per YAML type: (price spelling, limit spelling, type
#: ``yaml.safe_load`` reads).  Each one, written directly, is sent.
TYPES: dict[str, tuple[str, str, type]] = {
    "int": ("3", "10", int),
    "float": ("0.28", "10.5", float),
    "quoted-str": ("'0.28'", "'10'", str),
    "tagged-float": ("!!float 0.28", "!!float 10.5", float),
}

#: YAML 1.1 integer spellings that a merge/alias would read as an int other
#: than the text (017 -> 15, 0x10 -> 16, 1:30 -> 90); all in range.
YAML11_INTS: dict[str, tuple[str, int]] = {
    "octal-017": ("017", 15),
    "hex-0x10": ("0x10", 16),
    "sexagesimal-1:30": ("1:30", 90),
}

PATHS = ("merge", "alias", "shared-anchor")


def _spelling(key: str, kind: str) -> str:
    price, limit, _type = TYPES[kind]
    return limit if key == "max_run_cost_usd" else price


def write_brought_in(
    setup: support.WorkerSetup, url: str, *, path: str, key: str, spelling: str
) -> dict[str, Any]:
    """Write ``vault.yaml`` with ``key`` brought in by ``path`` and the other
    two money keys written directly; returns options as ``safe_load`` reads
    them back."""
    import yaml

    others = {k: v for k, v in DIRECT_DEFAULTS.items() if k != key}
    common: dict[str, Any] = {"max_output_tokens": M, "max_run_tokens": 10_000_000}
    if path == "merge":
        return write_vault_text(
            setup,
            url,
            header=f"x-defaults: &d\n  {key}: {spelling}\n",
            merge="*d",
            literals=others,
            **common,
        )
    if path == "alias":
        return write_vault_text(
            setup,
            url,
            header=f"x-anchor:\n  v: &v {spelling}\n",
            literals={**others, key: "*v"},
            **common,
        )
    if path == "shared-anchor":
        write_vault_text(setup, url, literals={**others, key: f"&v {spelling}"}, **common)
        vault_file = setup.vault / "vault.yaml"
        text = vault_file.read_text(encoding="utf-8")
        _require(text.endswith("\n") and "\nzz-ref:" not in text, text[-200:])
        vault_file.write_text(text + "zz-ref: *v\n", encoding="utf-8")
        loaded = yaml.safe_load(vault_file.read_text(encoding="utf-8"))
        _require(loaded["zz-ref"] == loaded["conversations"]["options"][key], loaded)
        return loaded["conversations"]["options"]
    raise AssertionError(path)


# ---------------------------------------------------------------------------
# I13: every type, every key, merge / alias / shared anchor -> bad_option
# ---------------------------------------------------------------------------

I13_CASES = [
    pytest.param(path, key, kind, id=f"{path}-{key}-{kind}")
    for path in PATHS
    for key in DIRECT_DEFAULTS
    for kind in TYPES
]


@pytest.mark.parametrize(("path", "key", "kind"), I13_CASES)
def test_money_brought_in_by_merge_or_alias_is_bad_option_for_every_type(
    path: str,
    key: str,
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I13: a money value brought in by ``<<:`` or an anchor/alias is
    ``unavailable:bad_option`` whatever its YAML type; two passes from disk,
    each with no request and nothing spent.

    The values are in range and are sent when written directly
    (``test_money_written_directly_is_sent_control``), so only the way the
    value reaches options can explain the refusal.  On ``fe4e3b1f`` the
    float and ``!!float`` cases were already refused (I11), the int and
    quoted-string ones were sent.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body(usage=PROBE_USAGE))
    loaded = write_brought_in(
        setup, endpoint.url, path=path, key=key, spelling=_spelling(key, kind)
    )
    _require(type(loaded.get(key)) is TYPES[kind][2], (key, loaded.get(key)))
    for _pass in range(2):
        report = run_from_disk(setup)
        _assert_refused_bad_option(report, endpoint, setup)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("spelling", list(YAML11_INTS), ids=list(YAML11_INTS))
def test_yaml11_integer_brought_in_is_bad_option(
    spelling: str,
    path: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I13, audit #7's trigger: ``017`` / ``0x10`` / ``1:30`` brought into
    ``price_out_per_mtok`` by a merge, an alias or a shared anchor would be
    the YAML 1.1 int 15 / 16 / 90 -- a different number from the text (17)
    or no number at all.  Refused as ``bad_option``, no request.  (On
    ``fe4e3b1f`` the merge and shared-anchor cases were sent.)
    """
    literal, yaml11_value = YAML11_INTS[spelling]
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body(usage=PROBE_USAGE))
    loaded = write_brought_in(
        setup, endpoint.url, path=path, key="price_out_per_mtok", spelling=literal
    )
    _require(loaded.get("price_out_per_mtok") == yaml11_value, loaded)
    for _pass in range(2):
        report = run_from_disk(setup)
        _assert_refused_bad_option(report, endpoint, setup)


# ---------------------------------------------------------------------------
# I13 controls: money written directly keeps the existing rules
# ---------------------------------------------------------------------------

DIRECT_CASES = [
    pytest.param(key, kind, id=f"{key}-{kind}")
    for key in DIRECT_DEFAULTS
    for kind in ("int", "float", "quoted-str")
]


@pytest.mark.parametrize(("key", "kind"), DIRECT_CASES)
def test_money_written_directly_is_sent_control(
    key: str,
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Control for I13: the same in-range int, float and quoted-string
    spellings written directly on the money key are sent as before
    (``errors == {}``, at least one request).  (A direct ``!!float`` is not
    part of this control; see the round-8 report.)
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body(usage=PROBE_USAGE))
    literals = {**DIRECT_DEFAULTS, key: _spelling(key, kind)}
    loaded = write_vault_text(
        setup, endpoint.url, literals=literals, max_output_tokens=M, max_run_tokens=10_000_000
    )
    _require(type(loaded.get(key)) is TYPES[kind][2], (key, loaded.get(key)))
    report = run_from_disk(setup)
    assert report.errors == {}, report
    assert len(endpoint.requests) >= 1, report


@pytest.mark.parametrize(
    ("limit", "sent"),
    [
        # 1024 * 16 / 1e6: between the YAML 1.1 reading (15) and the text (17).
        pytest.param("0.016384", False, id="limit-between-15-and-17"),
        # 1024 * 17 / 1e6: equal to the reservation at the text value 17.
        pytest.param("0.017408", True, id="limit-equal-at-17"),
    ],
)
def test_direct_octal_looking_price_is_its_decimal_text_control(
    limit: str,
    sent: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Control for I13 (直接写的金额按现有规则): ``price_out_per_mtok: 017``
    written directly is the decimal 17 (its text), not the YAML 1.1 octal 15.
    With ``price_in_per_mtok: 0`` the first reservation is ``1024 * 17 /
    1e6 = 0.017408``: a limit of ``0.016384`` stops the run before any
    request (it would pass at 15); a limit of exactly ``0.017408`` is sent.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body(usage=PROBE_USAGE))
    loaded = write_vault_text(
        setup,
        endpoint.url,
        literals={"price_in_per_mtok": "0", "price_out_per_mtok": "017", "max_run_cost_usd": limit},
        max_output_tokens=M,
        max_run_tokens=10_000_000,
    )
    _require(loaded["price_out_per_mtok"] == 15, loaded)  # YAML 1.1 reads octal
    report = run_from_disk(setup)
    assert report.errors == {}, report
    if sent:
        assert len(endpoint.requests) >= 1, report
    else:
        assert endpoint.requests == [], len(endpoint.requests)
        assert report.stopped == "backend_budget", report
        _assert_nothing_spent(setup)


@pytest.mark.parametrize("literal", ["0x10", "1:30"], ids=["hex-0x10", "sexagesimal-1:30"])
def test_direct_non_decimal_integer_is_bad_option_control(
    literal: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Control for I13 (直接写的金额按现有规则, the r7 CHANGELOG wording):
    ``0x10`` and ``1:30`` written directly are not decimal text and are
    ``bad_option``, no request."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body(usage=PROBE_USAGE))
    write_vault_text(
        setup,
        endpoint.url,
        literals={**DIRECT_DEFAULTS, "price_out_per_mtok": literal},
        max_output_tokens=M,
        max_run_tokens=10_000_000,
    )
    report = run_from_disk(setup)
    _assert_refused_bad_option(report, endpoint, setup)


# ---------------------------------------------------------------------------
# 验收口径 (3): a limit exactly equal to a >1000-digit reservation is refused
# ---------------------------------------------------------------------------

#: ``1.`` then 1000 zeros then ``1``: 1002 significant digits, in M14 range.
_LONG_PRICE = "1." + "0" * 1000 + "1"


def _exact_reservation(price_out: str) -> str:
    import decimal

    with decimal.localcontext(decimal.Context(prec=5000)):
        exact = M * Decimal(price_out) / Decimal(1_000_000)
        _require(len(exact.as_tuple().digits) > 1000, exact)
        return format(exact, "f")


def test_limit_equal_to_an_over_precision_reservation_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """验收口径 (3), a documenting case: the cost limit is spelled exactly
    equal to the exact first reservation ``1024 * out / 1e6``, which has more
    than 1000 significant digits.  The adapter computes it in its fixed
    1000-digit context rounding toward +infinity (决定 1), so the reservation
    ends above the limit and the run is refused before any request
    (``backend_budget``) -- the accepted consequence of 决定 1, even though
    the exact values are equal (M13 等额放行 holds only within the precision).
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    limit = _exact_reservation(_LONG_PRICE)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body(usage=PROBE_USAGE))
    write_vault_text(
        setup,
        endpoint.url,
        literals={
            "price_in_per_mtok": "0",
            "price_out_per_mtok": _LONG_PRICE,
            "max_run_cost_usd": limit,
        },
        max_output_tokens=M,
        max_run_tokens=10_000_000,
    )
    report = run_from_disk(setup)
    assert report.errors == {}, report
    assert endpoint.requests == [], len(endpoint.requests)
    assert report.stopped == "backend_budget", report
    _assert_nothing_spent(setup)


# ---------------------------------------------------------------------------
# M18: alias expansion is capped, never hangs
# ---------------------------------------------------------------------------


def fanout_yaml(depth: int, fan: int) -> str:
    """``x0: &a0 [1, ...]`` then ``x{i}: &a{i} [*a{i-1}, ...]`` -- each level
    ``fan`` aliases to the previous one, no recursion."""
    lines = ["schema_version: 1", "x0: &a0 [" + ", ".join(["1"] * fan) + "]"]
    for level in range(1, depth + 1):
        lines.append(f"x{level}: &a{level} [" + ", ".join([f"*a{level - 1}"] * fan) + "]")
    return "\n".join(lines) + "\n"


_CHILD = textwrap.dedent(
    """
    import json, sys, time
    from pathlib import Path
    from memfw.conversations.service import read_config
    from memfw.core.repository import Repository
    vault = Path(sys.argv[1])
    out = []
    for name, call in (
        ("Repository.read_config", lambda: Repository(vault).read_config()),
        ("service.read_config", lambda: read_config(vault)),
    ):
        start = time.perf_counter()
        try:
            call()
            kind, message = None, ""
        except BaseException as exc:
            from memfw.core.errors import IntegrityError
            kind = "IntegrityError" if isinstance(exc, IntegrityError) else type(exc).__name__
            message = str(exc)
        out.append({"reader": name, "error": kind, "message": message[:500],
                    "seconds": time.perf_counter() - start})
    print(json.dumps(out))
    """
)

#: Wall-clock guard for the child: a hang (78 s on fe4e3b1f for depth 7,
#: exponential beyond) is a failure, not a stuck test session.
_CHILD_TIMEOUT_S = 30


def read_in_child(vault: Path, tmp_path: Path) -> list[dict[str, Any]]:
    """Both public readers on ``vault`` in a child interpreter (the one under
    test), each timed around the call only."""
    script = tmp_path / "read_child.py"
    script.write_text(_CHILD, encoding="utf-8")
    env = {
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if "SYSTEMROOT" in os.environ:  # pragma: no cover - not on POSIX
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    try:
        proc = subprocess.run(
            [sys.executable, "-I", str(script), str(vault)],
            capture_output=True,
            text=True,
            env=env,
            timeout=_CHILD_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise AssertionError(f"read_config still running after {_CHILD_TIMEOUT_S}s") from exc
    _require(proc.returncode == 0 and proc.stdout.strip(), proc.stderr[-2000:])
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize(
    ("depth", "fan", "size"),
    [
        pytest.param(7, 10, 470, id="audit7-470-bytes-7-levels"),
        pytest.param(9, 10, None, id="9-levels"),
    ],
)
def test_alias_fanout_is_capped_bad_option_under_a_second(
    depth: int, fan: int, size: int | None, tmp_path: Path
) -> None:
    """M18: a non-recursive "billion laughs" alias tree is refused by both
    public readers as ``IntegrityError`` whose message is ``bad_option``,
    each in under 1 s, in a child process with a wall-clock guard.  The
    470-byte, 7-level, fan-out-10 file is audit #7's sample (78 s on
    ``fe4e3b1f``); deeper trees must not take longer.
    """
    text = fanout_yaml(depth, fan)
    if size is not None:
        _require(len(text.encode()) == size, len(text.encode()))
    vault = _write(tmp_path / "vault", text)
    for row in read_in_child(vault, tmp_path):
        assert row["error"] == "IntegrityError", row
        assert "bad_option" in row["message"], row
        assert row["seconds"] < 1.0, row


def test_small_alias_reuse_still_reads_control(tmp_path: Path) -> None:
    """Control for M18: ordinary alias reuse (one anchor used three times,
    and a 2-level fan-out of 10 = 1000 expanded leaves) is far below any cap
    and reads as before, quickly, in both readers."""
    text = fanout_yaml(2, 10) + "y-reuse: [*a0, *a0, *a0]\n"
    vault = _write(tmp_path / "vault", text)
    for row in read_in_child(vault, tmp_path):
        assert row["error"] is None, row
        assert row["seconds"] < 1.0, row
    for name, result in _read_both(vault):
        _require(not isinstance(result, BaseException), (name, result))
        if isinstance(result, tuple):  # service.read_config: (config, vault_root)
            result = result[0]
        assert result["x2"] == [[[1] * 10] * 10] * 10, name
        assert result["y-reuse"] == [[1] * 10] * 3, name


# ---------------------------------------------------------------------------
# M19: deep nesting without an anchor says 「嵌套过深」
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("schema_version: 1\nx: " + "[" * 3000 + "]" * 3000 + "\n", id="seq-3000"),
        pytest.param(
            "schema_version: 1\nx: " + "{a: " * 3000 + "1" + "}" * 3000 + "\n", id="map-3000"
        ),
        pytest.param(
            "schema_version: 1\nconversations:\n  options:\n    extra: "
            + "[" * 3000
            + "]" * 3000
            + "\n",
            id="seq-3000-in-options",
        ),
    ],
)
def test_deep_nesting_without_anchor_says_too_deeply_nested(text: str, tmp_path: Path) -> None:
    """M19: a file with no anchor at all, nested deeper than the parser can
    follow, is an ``IntegrityError`` from both public readers whose message
    contains 「嵌套过深」 and does not mention a recursive anchor."""
    from memfw.core.errors import IntegrityError

    _require("&" not in text and "*" not in text, "no anchor/alias")
    vault = _write(tmp_path / "vault", text)
    for name, result in _read_both(vault):
        assert isinstance(result, IntegrityError), (name, type(result).__name__, result)
        message = str(result)
        assert "嵌套过深" in message, (name, message)
        assert "recursive" not in message.lower(), (name, message)
        assert "anchor" not in message.lower(), (name, message)
