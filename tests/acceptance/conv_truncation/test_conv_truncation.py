"""Acceptance tests for ``fix-conv-summary-truncation`` (target 0.8.2).

Each spec scenario has one test; the docstring spells out its ``Requirement:``
and ``Scenario:``.  Tests for behaviour that already holds on baseline
``f834ba61`` pass there; tests for the new behaviour are strict xfail with a
``conv-trunc:`` reason until the change is delivered (T3 removes the marker).

Nothing here reads the implementation or talks to DeepSeek: the adapter posts
only to a ``127.0.0.1`` stand-in server, and the synthetic key is not a
credential.
"""

from __future__ import annotations

import json

import conv_truncation_support as support
import pytest
from golden_default_bodies import CHUNK_SUMMARY, SESSION_SUMMARY


@pytest.mark.xfail(
    strict=True,
    reason="conv-trunc: baseline worker passes 1024, not the backend's 4000 limit",
)
def test_configured_limit_is_used_for_every_model_call(
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 调用上限来自后端配置.

    Scenario: 配置 4000 时请求体上限为 4000.

    The adapter declares ``max_output_tokens: 4000``.  The worker must pass
    that limit, not its old hard-coded 1024, so every request body carries
    ``max_tokens: 4000``.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    report = support.run_worker(
        worker_setup,
        conversations=support.deepseek_conversations(
            fake_endpoint.url, max_output_tokens=4000
        ),
    )

    assert report.status == "ok", report
    assert report.errors == {}, report
    bodies = [json.loads(raw) for raw in fake_endpoint.requests]
    assert len(bodies) == 2, bodies
    assert [body["max_tokens"] for body in bodies] == [4000, 4000]


def test_backend_without_declared_limit_gets_1024(
    worker_setup: support.WorkerSetup,
) -> None:
    """Requirement: 调用上限来自后端配置.

    Scenario: 未声明上限的后端.

    ``RecordingBackend`` has no ``max_output_tokens`` attribute, so the worker
    must fall back to 1024 for both its chunk and its session call.  This
    already holds on the baseline (the old worker always passed 1024); it is
    kept as a regression guard for the fallback, not marked xfail.
    """
    backend = support.RecordingBackend()
    report = support.run_worker(worker_setup, backend=backend)

    assert report.status == "ok", report
    assert report.errors == {}, report
    assert [call["task"] for call in backend.calls] == ["chunk_summary", "session_summary"]
    assert [call["max_tokens"] for call in backend.calls] == [1024, 1024]


def test_default_configuration_request_body_is_byte_identical(
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 调用上限来自后端配置.

    Scenario: 默认配置请求体不变.

    The golden values are the raw HTTP bodies captured from the baseline with
    the adapter's default settings.  Both the chunk and the session request
    must reproduce them exactly, including key order and the ``max_tokens``
    value of 512.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    report = support.run_worker(
        worker_setup,
        conversations=support.deepseek_conversations(fake_endpoint.url),
    )

    assert report.status == "ok", report
    assert report.errors == {}, report
    assert fake_endpoint.requests == [CHUNK_SUMMARY, SESSION_SUMMARY]


@pytest.mark.xfail(
    strict=True,
    reason="conv-trunc: baseline has no reasoning setting and no disable-thinking field",
)
def test_reasoning_disabled_adds_only_the_verified_field(
    fake_endpoint: support.FakeEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 可关闭思考.

    Scenario: disabled.

    With ``reasoning: disabled`` the body must gain exactly one top-level
    field (the one D0 verified) and be otherwise identical to the default
    body.  The spec deliberately does not name that field here, so the test
    accepts one new switch whose name or value reads as a reasoning control
    and reports a spec gap in the delivery report.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    data = {"turns": [{"role": "user", "text": "synthetic question"}]}
    default = support.request_body(
        fake_endpoint.url, {}, "chunk_summary", data, max_tokens=4000
    )
    disabled = support.request_body(
        fake_endpoint.url,
        {"reasoning": "disabled"},
        "chunk_summary",
        data,
        max_tokens=4000,
    )

    added = [key for key in disabled if key not in default]
    removed = [key for key in default if key not in disabled]
    assert removed == [], f"disabled body dropped fields: {removed}"
    assert len(added) == 1, f"disabled body added fields: {added}"
    field = added[0]
    assert {
        key: value for key, value in disabled.items() if key != field
    } == default, "fields other than the new switch changed"
    switch = (field + " " + json.dumps(disabled[field], sort_keys=True)).lower()
    assert any(
        word in switch
        for word in ("think", "reason", "disabled", "enabled", "effort", "none", "false")
    ), f"new field does not look like a reasoning switch: {field}={disabled[field]!r}"


@pytest.mark.xfail(
    strict=True,
    reason="conv-trunc: baseline reports unavailable:bad_option, not config_error",
)
def test_illegal_reasoning_value_is_a_config_error_and_sends_nothing(
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 可关闭思考.

    Scenario: 非法取值.

    ``reasoning: off`` must fail while loading the backend configuration with
    ``config_error`` and must not send anything to the endpoint.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    conversations = support.deepseek_conversations(fake_endpoint.url, reasoning="off")

    try:
        report = support.run_worker(worker_setup, conversations=conversations)
    except Exception as exc:  # noqa: BLE001 -- the public surface may raise or degrade
        observed = f"{type(exc).__name__}: {exc} code={getattr(exc, 'code', '')}"
    else:
        observed = json.dumps(report.__dict__, default=str)

    assert "config_error" in observed.lower(), observed
    assert fake_endpoint.requests == []


def test_truncated_reply_is_recorded_not_summarised_and_retried(
    worker_setup: support.WorkerSetup,
) -> None:
    """Requirement (MODIFIED): 截断判定.

    Scenario: ``finish_reason == "length"``.

    Every attempt is recorded as ``truncated``, no summary is written, the
    job's attempts increase on each run, and the third attempt leaves it
    ``failed``.  This behaviour already holds on the baseline.
    """
    backend = support.RecordingBackend(finish_reason="length")

    for attempt in (1, 2, 3):
        report = support.run_worker(worker_setup, backend=backend)

        assert report.errors == {"truncated": 1}, (attempt, report.errors)
        assert support.stored_session_summary(worker_setup) is None
        assert support.summary_rows(worker_setup) == []
        assert [call["task"] for call in backend.calls] == ["chunk_summary"] * attempt

        rows = support.job_rows(worker_setup)
        assert len(rows) == 1, rows
        assert rows[0]["attempts"] == attempt, rows
        assert rows[0]["error"] == "truncated", rows
        if attempt < 3:
            assert rows[0]["status"] == "pending", rows
            assert report.jobs.get("chunk_summary:pending") == 1, report.jobs
        else:
            assert rows[0]["status"] == "failed", rows
            assert report.jobs.get("chunk_summary:failed") == 1, report.jobs


def test_truncated_http_reply_is_recorded_not_summarised(
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement (MODIFIED): 截断判定.

    Scenario: the stand-in endpoint answers ``finish_reason: length``.

    This is the T2 replay through the real adapter: the adapter must carry the
    server's ``finish_reason`` into its reply, and the worker must then record
    ``truncated``, write no summary, and leave the job retryable.  The
    behaviour already holds on the baseline.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    fake_endpoint.finish_reason = "length"
    fake_endpoint.reply_content = "partial summary that was cut"

    report = support.run_worker(
        worker_setup,
        conversations=support.deepseek_conversations(fake_endpoint.url),
    )

    assert report.errors == {"truncated": 1}, report.errors
    assert support.stored_session_summary(worker_setup) is None
    assert support.summary_rows(worker_setup) == []
    rows = support.job_rows(worker_setup)
    assert len(rows) == 1, rows
    assert rows[0]["attempts"] == 1, rows
    assert rows[0]["error"] == "truncated", rows
    assert rows[0]["status"] == "pending", rows
    assert len(fake_endpoint.requests) == 1


@pytest.mark.xfail(
    strict=True,
    reason="conv-trunc: baseline worker does not pass the backend's declared 4000 limit",
)
def test_truncation_with_raised_limit_keeps_attempts_and_failure(
    worker_setup: support.WorkerSetup,
) -> None:
    """Requirement (MODIFIED): 截断判定.

    Scenario: 上限提高后同样成立.

    A backend that declares ``max_output_tokens: 4000`` must receive 4000 on
    every attempt, and the truncated reply must still take exactly three
    attempts before the job fails.  The baseline passes 1024, so this is a
    new-behaviour test.
    """
    backend = support.RecordingBackend(finish_reason="length", declared_limit=4000)

    for attempt in (1, 2, 3):
        report = support.run_worker(worker_setup, backend=backend)

        assert [call["max_tokens"] for call in backend.calls] == [4000] * attempt
        assert report.errors == {"truncated": 1}, (attempt, report.errors)
        assert support.stored_session_summary(worker_setup) is None
        assert support.summary_rows(worker_setup) == []

        rows = support.job_rows(worker_setup)
        assert len(rows) == 1, rows
        assert rows[0]["attempts"] == attempt, rows
        assert rows[0]["error"] == "truncated", rows
        if attempt < 3:
            assert rows[0]["status"] == "pending", rows
        else:
            assert rows[0]["status"] == "failed", rows
