"""Round-2 acceptance tests for ``fix-conv-summary-truncation`` (target 0.8.2).

The planning addendum (2026-12-04) added three requirements after the Codex
audit items I1/I3/I4: an upper bound on ``max_output_tokens``, truncation
recognition that does not depend on the content type, and finite rates.  This
file covers those three with the same black-box stand-in endpoint as the
round-1 file: the adapter posts only to a ``127.0.0.1`` server, and the
synthetic key is not a credential.

The new behaviour is marked ``xfail(strict=False)`` as the planner asked: on
the baseline ``f834ba61`` the tests go red (xfailed, some parametrizations
xpass where the baseline already enforces part of the rule), and once the
change lands they turn xpass without failing the run.  Both halves of the
stop-with-null control (the invariant half and the code-name half, which
asserts the ``DeepSeekError`` family form per the planner's Q43-1 ruling
appended to spec.md), the negative-rate rejection, and the zero rates (with
and without a zero cost budget) keep their behaviour on the baseline, so
those stay plain.
"""

from __future__ import annotations

import json

import conv_truncation_support as support
import pytest


def _load_failure_surface(
    setup: support.WorkerSetup, conversations: dict[str, object]
) -> str:
    """Run one worker pass and return the public text a load failure surfaces in.

    The public surface may be an exception (with an optional ``code``) or a
    degraded ``RunReport``; both are accepted, serialized, and lower-cased.
    """
    try:
        report = support.run_worker(setup, conversations=conversations)
    except Exception as exc:  # noqa: BLE001 -- the public surface may raise
        surface = f"{type(exc).__name__}: {exc} code={getattr(exc, 'code', '')}"
    else:
        surface = json.dumps(report.__dict__, default=str)
    return surface.lower()


def _with_job_rows(surface: str, setup: support.WorkerSetup) -> str:
    """Append the state file's job rows to ``surface`` so codes recorded there count."""
    rows = support.job_rows(setup)
    if rows:
        surface += " " + json.dumps(rows, default=str).lower()
    return surface


@pytest.mark.xfail(
    strict=False,
    reason="conv-trunc: baseline worker passes 1024, not the backend's declared 393216",
)
def test_upper_bound_is_passed_through_in_every_request(
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 输出上限有上界.

    Scenario: 上界与上界加一 (the in-bounds half).

    ``max_output_tokens: 393216`` -- the API's documented upper bound -- must
    load, and every request body must carry ``max_tokens: 393216``.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    report = support.run_worker(
        worker_setup,
        conversations=support.deepseek_conversations(
            fake_endpoint.url, max_output_tokens=393216
        ),
    )

    assert report.status == "ok", report
    assert report.errors == {}, report
    bodies = [json.loads(raw) for raw in fake_endpoint.requests]
    assert len(bodies) == 2, bodies
    assert [body["max_tokens"] for body in bodies] == [393216, 393216]


def test_lower_bound_one_is_accepted_and_passed_through(
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 输出上限有上界.

    Scenario: the requirement's range is 1..393216, so the lower bound 1 must
    load and every request body must carry ``max_tokens: 1``.  The baseline
    already satisfies this (its adapter clamps the body to the declared 1),
    so the test is plain.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    report = support.run_worker(
        worker_setup,
        conversations=support.deepseek_conversations(fake_endpoint.url, max_output_tokens=1),
    )

    assert report.status == "ok", report
    assert report.errors == {}, report
    bodies = [json.loads(raw) for raw in fake_endpoint.requests]
    assert len(bodies) == 2, bodies
    assert [body["max_tokens"] for body in bodies] == [1, 1]


@pytest.mark.parametrize(
    "bad_value", [393217, 0, 4000.5, "4000"], ids=["393217", "0", "4000.5", "str-4000"]
)
@pytest.mark.xfail(
    strict=False,
    reason="conv-trunc: baseline enforces only part of the 1..393216 bound (393217 loads)",
)
def test_out_of_range_limit_is_bad_option_and_sends_nothing(
    bad_value: object,
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 输出上限有上界.

    Scenario: 上界与上界加一 (the out-of-bounds half), 0, and a non-integer.

    A value above the bound, below it, or of the wrong type must fail while
    the backend configuration loads, publicly as ``bad_option``, and nothing
    may be sent to the endpoint.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    conversations = support.deepseek_conversations(
        fake_endpoint.url, max_output_tokens=bad_value
    )

    surface = _load_failure_surface(worker_setup, conversations)
    assert "unavailable:bad_option" in surface, surface
    assert fake_endpoint.requests == []


@pytest.mark.xfail(
    strict=False,
    reason="conv-trunc: baseline records DeepSeekError for a null-content reply, not truncated",
)
def test_truncated_null_content_reply_is_recorded_not_summarised(
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 截断判定不依赖正文类型.

    Scenario: 正文为 null 的截断回包.

    Three HTTP 200 replies with ``finish_reason="length"`` and ``content=null``
    must all count as truncated: each pass reports one truncated error (three
    in total), no summary is ever written, and the job retries until its third
    attempt fails with an error code that is not ``DeepSeekError``.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    fake_endpoint.finish_reason = "length"
    fake_endpoint.reply_content = None  # the handler serializes it as JSON null
    conversations = support.deepseek_conversations(fake_endpoint.url)

    truncated_total = 0
    for attempt in (1, 2, 3):
        report = support.run_worker(worker_setup, conversations=conversations)

        assert report.errors == {"truncated": 1}, (attempt, report.errors)
        truncated_total += report.errors["truncated"]
        assert support.stored_session_summary(worker_setup) is None
        assert support.summary_rows(worker_setup) == []

        rows = support.job_rows(worker_setup)
        assert len(rows) == 1, rows
        assert rows[0]["attempts"] == attempt, rows
        assert rows[0]["error"] == "truncated", rows
        assert "deepseek" not in rows[0]["error"].lower(), rows
        if attempt < 3:
            assert rows[0]["status"] == "pending", rows
        else:
            assert rows[0]["status"] == "failed", rows

    assert truncated_total == 3
    assert len(fake_endpoint.requests) == 3


def test_stop_reply_with_null_content_is_not_recorded_as_truncated(
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 截断判定不依赖正文类型 (control half, the invariant).

    Scenario: ``finish_reason="stop"`` with ``content=null``.  This scenario
    is not in spec.md: it comes from the dispatch card's control clause and
    design.md I3.

    The null-content handling must not swallow genuinely bad replies: a
    ``stop`` reply whose content is null stays a recorded failure (the job
    carries a non-empty error code that is not ``truncated``), never counts as
    truncated, and writes no summary.  This already holds on the baseline, so
    the test is plain.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    fake_endpoint.finish_reason = "stop"
    fake_endpoint.reply_content = None

    try:
        report = support.run_worker(
            worker_setup, conversations=support.deepseek_conversations(fake_endpoint.url)
        )
    except Exception:  # noqa: BLE001 -- a raise is also "not truncated", asserted below
        report = None

    rows = support.job_rows(worker_setup)
    assert support.summary_rows(worker_setup) == []
    assert len(rows) == 1, rows
    assert rows[0]["error"] not in ("truncated", ""), rows
    if report is not None:
        assert "truncated" not in report.errors, report.errors


def test_stop_reply_with_null_content_keeps_the_deepseek_error_form(
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 截断判定不依赖正文类型 (control half, the named code).

    Scenario: ``finish_reason="stop"`` with ``content=null``.  This scenario
    is not in spec.md: it comes from the dispatch card's control clause and
    design.md I3.

    Planner ruling Q43-1 (2026-12-04, appended to spec.md): the
    ``bad_response`` the addendum names is the adapter's internal reply-error
    reason, not a public code literal.  The worker publicly records the
    exception type name, the existing ``DeepSeekError`` form.  The job row
    must carry that form and the observed public surface (report errors and
    job rows) must contain it.  Measured directly from the raw DB and report,
    both refs record ``DeepSeekError`` (rev43's "baseline lower-cased" note
    was a misread of a lower-cased failure surface and has been corrected);
    the ruling keeps the case per the current implementation, so the
    assertions stay case-insensitive as a belt-and-braces measure.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    fake_endpoint.finish_reason = "stop"
    fake_endpoint.reply_content = None

    surface = _load_failure_surface(
        worker_setup, support.deepseek_conversations(fake_endpoint.url)
    )
    surface = _with_job_rows(surface, worker_setup)

    assert "deepseekerror" in surface, surface
    rows = support.job_rows(worker_setup)
    assert rows and rows[0]["error"].lower() == "deepseekerror", rows


@pytest.mark.parametrize(
    ("field", "rate"),
    [
        ("price_in_per_mtok", float("nan")),
        ("price_in_per_mtok", float("inf")),
        ("price_in_per_mtok", float("-inf")),
        ("price_out_per_mtok", float("nan")),
        ("price_out_per_mtok", float("inf")),
        ("price_out_per_mtok", float("-inf")),
    ],
    ids=["in-nan", "in+inf", "in-inf", "out-nan", "out+inf", "out-inf"],
)
@pytest.mark.xfail(
    strict=False,
    reason="conv-trunc: baseline enforces only part of the finite-rate rule (accepts NaN/+inf)",
)
def test_non_finite_rate_is_bad_option_and_sends_nothing(
    field: str,
    rate: float,
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 费率必须是有限数.

    Scenario: NaN 费率与零费用上限.

    A NaN or infinite price must fail while the backend configuration loads,
    publicly as ``bad_option``, and nothing may be sent.  The zero cost budget
    in the same GIVEN is valid, so the error can only come from the rate.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    conversations = support.deepseek_conversations(
        fake_endpoint.url, max_run_cost_usd=0, **{field: rate}
    )

    surface = _load_failure_surface(worker_setup, conversations)
    assert "unavailable:bad_option" in surface, surface
    assert fake_endpoint.requests == []


@pytest.mark.parametrize(
    "field", ["price_in_per_mtok", "price_out_per_mtok"], ids=["in", "out"]
)
def test_negative_rate_is_bad_option_and_sends_nothing(
    field: str,
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 费率必须是有限数.

    Scenario: a finite but negative price ("非负" half).

    The requirement says finite *non-negative*, so a negative finite rate
    fails loading like a non-finite one.  The baseline already rejects it, so
    the test is plain.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    conversations = support.deepseek_conversations(fake_endpoint.url, **{field: -1.5})

    surface = _load_failure_surface(worker_setup, conversations)
    assert "unavailable:bad_option" in surface, surface
    assert fake_endpoint.requests == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("price_in_per_mtok", 0),
        ("price_in_per_mtok", 0.0),
        ("price_out_per_mtok", 0),
        ("price_out_per_mtok", 0.0),
    ],
    ids=["in-0", "in-0.0", "out-0", "out-0.0"],
)
def test_zero_rate_is_allowed(
    field: str,
    value: int | float,
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 费率必须是有限数.

    Scenario: the valid half -- a finite non-negative price of 0 or 0.0.

    Zero (as an int or as a float) must keep loading, and the worker must run
    its chunk and session calls normally.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    conversations = support.deepseek_conversations(fake_endpoint.url, **{field: value})

    report = support.run_worker(worker_setup, conversations=conversations)
    assert report.status == "ok", report
    assert report.errors == {}, report
    assert len(fake_endpoint.requests) == 2


def test_zero_rate_with_zero_cost_budget_is_allowed(
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 费率必须是有限数.

    Scenario: NaN 费率与零费用上限 (the control half).

    The GIVEN of the NaN scenario couples a non-finite rate with
    ``max_run_cost_usd: 0``.  That budget must be valid on its own: zero rates
    with a zero budget load and the worker runs its two calls normally (the
    worst-case cost is zero, so it fits), proving a ``bad_option`` in the NaN
    scenario can only come from the rate.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    conversations = support.deepseek_conversations(
        fake_endpoint.url,
        max_run_cost_usd=0,
        price_in_per_mtok=0,
        price_out_per_mtok=0,
    )

    report = support.run_worker(worker_setup, conversations=conversations)
    assert report.status == "ok", report
    assert report.errors == {}, report
    assert len(fake_endpoint.requests) == 2
