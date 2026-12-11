"""R4 / I7, M7–M10: settle each HTTP 200 once, then validate the body.

Trusted usage is two JSON integer literals in ``0 .. 2**53 - 1``. Any other
usage is billed as the reservation (input estimate plus the request
``max_tokens``). Stop/null and empty choices stay task errors. Length/null
stays an empty reply so the worker can record ``truncated``. Loopback only.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.conversations import SharePolicy
from memfw.conversations.adapter import SqliteStoreSource
from memfw.conversations.worker import Budgets, ConversationWorker, WorkState
from memfw.ports.models import BackendBudgetExhausted, render_tag_prompt
from tests.conversation_fixtures import isolated_home, turn, write_store  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-deepseek" / "src"
if str(ADAPTER_SRC) not in sys.path:
    sys.path.insert(0, str(ADAPTER_SRC))

from memfw_adapter_deepseek import DeepSeekBackend, DeepSeekError, Settings  # noqa: E402
from memfw_adapter_deepseek.backend import estimate_tokens  # noqa: E402
from memfw_adapter_deepseek.fake import FakeDeepSeek, tag_reply  # noqa: E402

TEST_KEY = "unit-test-key-0000-not-real"
_MAX_TRUSTED = (1 << 53) - 1
_CONNECT = socket.socket.connect
_CONNECT_EX = socket.socket.connect_ex
_CREATE = socket.create_connection
_GETADDRINFO = socket.getaddrinfo
_LOOPBACK = {"127.0.0.1", "localhost"}
_KEPT = json.dumps({"summary": "Kept.", "tags": {"outcome": "done"}})


@pytest.fixture(autouse=True)
def _home(isolated_home: Path) -> Path:  # noqa: F811
    return isolated_home


@pytest.fixture(autouse=True)
def loopback_only(disable_network: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def host_of(address: Any) -> str:
        return str(address[0]) if isinstance(address, tuple) and address else str(address)

    def guard(real: Any, address_index: int) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            if host_of(args[address_index]) not in _LOOPBACK:
                raise AssertionError("Tests must not open network sockets")
            return real(*args, **kwargs)

        return call

    monkeypatch.setattr(socket.socket, "connect", guard(_CONNECT, 1))
    monkeypatch.setattr(socket.socket, "connect_ex", guard(_CONNECT_EX, 1))
    monkeypatch.setattr(socket, "create_connection", guard(_CREATE, 0))
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, *a, **k: guard(_GETADDRINFO, 0)(host, *a, **k)
    )


def _bounds(max_tokens: int, data: dict[str, Any] | None = None) -> tuple[int, int]:
    system, user = render_tag_prompt("chunk_summary", data if data is not None else {"turns": []})
    return estimate_tokens(system + user), max_tokens


def _backend(
    fake: FakeDeepSeek,
    *,
    max_tokens: int,
    max_run_tokens: int,
    max_run_cost_usd: float,
    price: float = 1,
) -> DeepSeekBackend:
    return DeepSeekBackend(
        Settings(
            base_url=fake.url,
            max_output_tokens=max_tokens,
            max_run_tokens=max_run_tokens,
            max_run_cost_usd=max_run_cost_usd,
            price_in_per_mtok=price,
            price_out_per_mtok=price,
        ),
        key=TEST_KEY,
        sleep=lambda _seconds: None,
    )


def _raw(usage_json: str, content: str = _KEPT, *, finish: str = "stop") -> bytes:
    return (
        '{"choices":[{"message":{"content":'
        + json.dumps(content)
        + '},"finish_reason":"'
        + finish
        + '"}],"usage":'
        + usage_json
        + "}"
    ).encode()


def _stop_null(tokens_in: int, tokens_out: int) -> dict[str, Any]:
    return {
        "choices": [{"message": {"role": "assistant", "content": None}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": tokens_in, "completion_tokens": tokens_out},
    }


def _assert_second_request_blocked(backend: DeepSeekBackend, fake: FakeDeepSeek, cap: int) -> None:
    with pytest.raises(BackendBudgetExhausted):
        backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
    assert len(fake.requests) == 1


def test_token_gate_charges_stop_null_once() -> None:
    cap = 1024
    estimate, limit = _bounds(cap)
    with FakeDeepSeek() as fake:
        fake.script = [(200, _stop_null(estimate, limit)), (200, _stop_null(estimate, limit))]
        backend = _backend(
            fake,
            max_tokens=cap,
            max_run_tokens=estimate + limit,
            max_run_cost_usd=10,
            price=0,
        )
        with pytest.raises(DeepSeekError) as raised:
            backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        assert raised.value.code == "bad_response"
        usage = backend.usage()
        assert usage["tokens_in"] == estimate
        assert usage["tokens_out"] == limit
        assert usage["cost_usd"] == 0.0
        assert usage["requests"] == 1
        assert usage["stopped"] == ""
        with pytest.raises(BackendBudgetExhausted) as budget:
            backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        assert budget.value.args[0] == "backend_tokens"
        assert len(fake.requests) == 1


def test_cost_gate_charges_stop_null_once() -> None:
    cap = 1024
    estimate, limit = _bounds(cap)
    one = (estimate + limit) / 1_000_000
    with FakeDeepSeek() as fake:
        fake.script = [(200, _stop_null(estimate, limit)), (200, _stop_null(estimate, limit))]
        backend = _backend(
            fake,
            max_tokens=cap,
            max_run_tokens=10_000_000,
            max_run_cost_usd=one,
        )
        with pytest.raises(DeepSeekError) as raised:
            backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        assert raised.value.code == "bad_response"
        usage = backend.usage()
        assert usage["tokens_in"] == estimate
        assert usage["tokens_out"] == limit
        assert usage["cost_usd"] == round(one, 6)
        assert usage["requests"] == 1
        with pytest.raises(BackendBudgetExhausted) as budget:
            backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        assert budget.value.args[0] == "backend_cost"
        assert len(fake.requests) == 1


def test_legal_body_charges_reported_usage_once() -> None:
    cap = 64
    estimate, limit = _bounds(cap)
    reported = 17 + 19
    reserve = estimate + limit
    assert reported != reserve
    with FakeDeepSeek() as fake:
        fake.script = [(200, tag_reply(summary="ok", tokens_in=17, tokens_out=19))]
        backend = _backend(
            fake,
            max_tokens=cap,
            max_run_tokens=reported + reserve - 1,
            max_run_cost_usd=10,
        )
        reply = backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        assert "ok" in reply.text
        assert reply.tokens_in == 17 and reply.tokens_out == 19
        assert backend.usage()["tokens_in"] == 17
        assert backend.usage()["tokens_out"] == 19
        assert backend.usage()["cost_usd"] == round(reported / 1_000_000, 6)
        _assert_second_request_blocked(backend, fake, cap)


def test_length_null_charges_once_and_stays_an_empty_length_reply() -> None:
    cap = 64
    estimate, limit = _bounds(cap)
    body = {
        "choices": [{"message": {"content": None}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": estimate, "completion_tokens": limit},
    }
    with FakeDeepSeek() as fake:
        fake.script = [(200, body)]
        backend = _backend(
            fake,
            max_tokens=cap,
            max_run_tokens=(estimate + limit) * 2 - 1,
            max_run_cost_usd=10,
        )
        reply = backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        assert reply.text == ""
        assert reply.finish_reason == "length"
        assert backend.usage()["tokens_in"] == estimate
        assert backend.usage()["tokens_out"] == limit
        _assert_second_request_blocked(backend, fake, cap)


def test_empty_choices_charge_once_and_stay_a_task_error() -> None:
    cap = 64
    estimate, limit = _bounds(cap)
    body = {"choices": [], "usage": {"prompt_tokens": estimate, "completion_tokens": limit}}
    with FakeDeepSeek() as fake:
        fake.script = [(200, body), (200, body)]
        backend = _backend(
            fake,
            max_tokens=cap,
            max_run_tokens=estimate + limit,
            max_run_cost_usd=10,
            price=0,
        )
        with pytest.raises(DeepSeekError) as raised:
            backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        assert raised.value.code == "bad_response"
        assert backend.usage()["tokens_in"] == estimate
        assert backend.usage()["tokens_out"] == limit
        assert len(fake.requests) == 1
        with pytest.raises(BackendBudgetExhausted):
            backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        assert len(fake.requests) == 1


def test_explicit_zero_is_trusted_and_does_not_spend_the_reservation() -> None:
    cap = 64
    estimate, limit = _bounds(cap)
    with FakeDeepSeek() as fake:
        fake.script = [
            (200, tag_reply(summary="ok", tokens_in=0, tokens_out=0)),
            (200, tag_reply(summary="ok", tokens_in=0, tokens_out=0)),
        ]
        backend = _backend(
            fake,
            max_tokens=cap,
            max_run_tokens=estimate + limit,
            max_run_cost_usd=10,
            price=0,
        )
        reply = backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        assert reply.tokens_in == 0 and reply.tokens_out == 0
        assert backend.usage()["tokens_in"] == 0
        assert backend.usage()["tokens_out"] == 0
        second = backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        assert second.tokens_in == 0
        assert len(fake.requests) == 2


def test_max_trusted_integer_is_charged_as_reported() -> None:
    cap = 64
    body = {
        "choices": [
            {
                "message": {"content": _KEPT},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": _MAX_TRUSTED, "completion_tokens": 0},
    }
    with FakeDeepSeek() as fake:
        fake.script = [(200, body)]
        backend = _backend(fake, max_tokens=cap, max_run_tokens=10**16, max_run_cost_usd=10)
        reply = backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
    assert json.loads(reply.text)["summary"] == "Kept."
    assert reply.tokens_in == _MAX_TRUSTED
    assert reply.tokens_out == 0
    assert backend.usage()["tokens_in"] == _MAX_TRUSTED


@pytest.mark.parametrize(
    "usage_json",
    (
        '{"prompt_tokens": 1.0, "completion_tokens": 2}',
        '{"prompt_tokens": 1.0000000000000001, "completion_tokens": 2}',
        '{"prompt_tokens": -1e-324, "completion_tokens": -1e-324}',
        '{"prompt_tokens": ' + str(_MAX_TRUSTED + 1) + ', "completion_tokens": 1}',
        '{"prompt_tokens": ' + str(2**63) + ', "completion_tokens": 1}',
        '{"prompt_tokens": ' + ("9" * 4301) + ', "completion_tokens": 1}',
        '{"prompt_tokens": true, "completion_tokens": 1}',
        '{"prompt_tokens": "12", "completion_tokens": 1}',
        '{"prompt_tokens": -1, "completion_tokens": 1}',
        '{"prompt_tokens": [1], "completion_tokens": 1}',
        '{"prompt_tokens": 1, "completion_tokens": 1.0}',
        '{"prompt_tokens": NaN, "completion_tokens": Infinity}',
    ),
)
def test_untrusted_usage_keeps_the_summary_and_charges_the_reservation(usage_json: str) -> None:
    cap = 64
    estimate, limit = _bounds(cap)
    raw = _raw(usage_json)
    assert len(raw) <= 1_048_576
    with FakeDeepSeek() as fake:
        fake.script = [(200, raw), (200, raw)]
        backend = _backend(
            fake,
            max_tokens=cap,
            max_run_tokens=(estimate + limit) * 2 - 1,
            max_run_cost_usd=10,
        )
        reply = backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        assert json.loads(reply.text)["summary"] == "Kept."
        assert reply.tokens_in == estimate
        assert reply.tokens_out == limit
        assert reply.tokens_in <= _MAX_TRUSTED
        assert backend.usage()["tokens_in"] + backend.usage()["tokens_out"] == estimate + limit
        assert 2**63 not in {reply.tokens_in, reply.tokens_out}
        _assert_second_request_blocked(backend, fake, cap)


def test_deep_usage_nesting_charges_the_reservation_once() -> None:
    """1010-deep usage metadata: 3.11 raises RecursionError, 3.14 parses it."""

    cap = 64
    estimate, limit = _bounds(cap)
    raw = _raw("[" * 1010 + "0" + "]" * 1010)
    with FakeDeepSeek() as fake:
        fake.script = [(200, raw), (200, raw)]
        backend = _backend(
            fake,
            max_tokens=cap,
            max_run_tokens=(estimate + limit) * 2 - 1,
            max_run_cost_usd=10,
        )
        try:
            reply = backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        except DeepSeekError as exc:
            assert exc.code == "bad_response"
        else:
            assert json.loads(reply.text)["summary"] == "Kept."
            assert reply.tokens_in == estimate and reply.tokens_out == limit
        usage = backend.usage()
        assert usage["requests"] == 1
        assert usage["tokens_in"] + usage["tokens_out"] == estimate + limit
        _assert_second_request_blocked(backend, fake, cap)


def test_two_chunk_tasks_stop_after_one_trusted_bad_body(tmp_path: Path) -> None:
    text_user = "Fix the retry test."
    text_assistant = "Use jitter."
    data = {
        "turns": [
            {"role": "user", "text": text_user},
            {"role": "assistant", "text": text_assistant},
        ]
    }
    estimate, limit = _bounds(1024, data)
    rows = [
        turn("codex", "s1", 0, "user", text_user, "2026-01-05T09:00:00Z"),
        turn("codex", "s1", 1, "assistant", text_assistant, "2026-01-05T09:01:00Z"),
        turn("codex", "s2", 0, "user", text_user, "2026-01-05T09:02:00Z"),
        turn("codex", "s2", 1, "assistant", text_assistant, "2026-01-05T09:03:00Z"),
    ]
    store = tmp_path / "data" / "conversations.sqlite"
    write_store(store, rows)
    with FakeDeepSeek() as fake:
        fake.default = _stop_null(estimate, limit)
        backend = _backend(
            fake,
            max_tokens=1024,
            max_run_tokens=estimate + limit,
            max_run_cost_usd=10,
            price=0,
        )
        report = ConversationWorker(
            SqliteStoreSource(store),
            WorkState(tmp_path / "data" / "work.sqlite"),
            backend=backend,
            policy=SharePolicy.from_config({}),
            budgets=Budgets(max_sessions=5, max_tokens=200_000, max_seconds=30),
            now=lambda: datetime(2026, 1, 6, 12, 0, tzinfo=UTC),
        ).run()
    assert len(fake.requests) == 1
    assert report.stopped == "backend_budget"
    assert backend.usage()["tokens_in"] == estimate
    assert backend.usage()["tokens_out"] == limit
    with sqlite3.connect(tmp_path / "data" / "work.sqlite") as connection:
        connection.row_factory = sqlite3.Row
        summaries = connection.execute("SELECT summary FROM summaries").fetchall()
        jobs = [
            dict(row)
            for row in connection.execute(
                "SELECT kind, status, attempts, error FROM jobs ORDER BY kind, session_id"
            )
        ]
    assert summaries == []
    chunks = [row for row in jobs if row["kind"] == "chunk_summary"]
    assert any(row["error"] == "DeepSeekError" and row["attempts"] == 1 for row in chunks)
    assert any(row["attempts"] == 0 for row in chunks)


def test_sqlite_does_not_store_an_untrusted_token_count(tmp_path: Path) -> None:
    content = tag_reply(summary="Kept synthetic.")["choices"][0]["message"]["content"]
    raw = _raw('{"prompt_tokens": ' + str(2**63) + ', "completion_tokens": 1}', content)
    rows = [
        turn("codex", "s-harbor", 0, "user", "Add a retry wrapper.", "2026-01-05T09:00:00Z"),
        turn("codex", "s-harbor", 1, "assistant", "Use jitter.", "2026-01-05T09:01:00Z"),
    ]
    store = tmp_path / "data" / "conversations.sqlite"
    write_store(store, rows)
    with FakeDeepSeek() as fake:
        fake.default = raw
        backend = _backend(fake, max_tokens=512, max_run_tokens=800_000, max_run_cost_usd=10)
        report = ConversationWorker(
            SqliteStoreSource(store),
            WorkState(tmp_path / "data" / "work.sqlite"),
            backend=backend,
            policy=SharePolicy.from_config({}),
            budgets=Budgets(max_sessions=5, max_tokens=200_000, max_seconds=30),
        ).run()
    assert "OverflowError" not in json.dumps(report.errors)
    with sqlite3.connect(tmp_path / "data" / "work.sqlite") as connection:
        connection.row_factory = sqlite3.Row
        stored = [
            dict(row)
            for row in connection.execute("SELECT summary, tokens_in, tokens_out FROM summaries")
        ]
    assert stored
    assert all(row["summary"] == "Kept synthetic." for row in stored)
    assert all(0 <= row["tokens_in"] <= _MAX_TRUSTED for row in stored)
    assert all(row["tokens_in"] != 2**63 for row in stored)


def test_worker_stores_trusted_zero_instead_of_an_estimate(tmp_path: Path) -> None:
    rows = [
        turn("codex", "s-harbor", 0, "user", "Add a retry wrapper.", "2026-01-05T09:00:00Z"),
        turn("codex", "s-harbor", 1, "assistant", "Use jitter.", "2026-01-05T09:01:00Z"),
    ]
    store = tmp_path / "data" / "conversations.sqlite"
    write_store(store, rows)
    with FakeDeepSeek() as fake:
        fake.default = tag_reply(summary="Kept synthetic.", tokens_in=0, tokens_out=0)
        backend = _backend(fake, max_tokens=512, max_run_tokens=800_000, max_run_cost_usd=10)
        report = ConversationWorker(
            SqliteStoreSource(store),
            WorkState(tmp_path / "data" / "work.sqlite"),
            backend=backend,
            policy=SharePolicy.from_config({}),
            budgets=Budgets(max_sessions=5, max_tokens=200_000, max_seconds=30),
        ).run()
    assert report.tokens == 0
    assert backend.usage()["tokens_in"] == 0
    assert backend.usage()["tokens_out"] == 0
    with sqlite3.connect(tmp_path / "data" / "work.sqlite") as connection:
        connection.row_factory = sqlite3.Row
        stored = [
            dict(row) for row in connection.execute("SELECT tokens_in, tokens_out FROM summaries")
        ]
    assert stored
    assert all(row["tokens_in"] == 0 and row["tokens_out"] == 0 for row in stored)


def test_m9_docs_give_uv_pip_and_keep_pip() -> None:
    doc = (ROOT / "docs" / "conversations-share.md").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    command = "uv pip install --python <venv>/bin/python --no-deps"
    assert command in doc
    assert command in readme
    assert "python -m pip install --no-deps" in doc
    install = doc[doc.index("Install it") : doc.index("The tag schema")]
    assert "--force-reinstall" not in install
    assert "--upgrade" not in install


def test_m10_upgrade_test_is_outside_default_collection() -> None:
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["tool"]["pytest"]["ini_options"]["testpaths"] == ["tests"]
    assert not (ROOT / "tests" / "test_conv_trunc_r3_i5_upgrade.py").exists()
    gate = ROOT / "release_gates" / "test_conv_trunc_r3_i5_upgrade.py"
    text = gate.read_text(encoding="utf-8")
    assert "def test_documented_upgrade_loads_the_new_adapter" in text
    assert "f834ba61d3ad0433ce74e515925c73f261126f1f" in text
    assert "memfw_adapter_deepseek-0.1.2-" in text
    env = os.environ.copy()
    env.pop("PYTEST_ADDOPTS", None)
    collected = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            "release_gates/test_conv_trunc_r3_i5_upgrade.py",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert collected.returncode == 0
    assert "test_documented_upgrade_loads_the_new_adapter" in collected.stdout
