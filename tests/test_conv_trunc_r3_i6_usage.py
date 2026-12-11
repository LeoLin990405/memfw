"""R3 / I6: a success body with no trustworthy usage is charged its reservation.

The 1 MiB read cap stays. Exactly 1048576 bytes posts the reported usage.
One byte more, a missing usage object, or an unparseable usage object charges
the same reservation as a timeout and does not stop the run. The next call on
that backend sees the charge.
"""

from __future__ import annotations

import json
import socket
import sys
from pathlib import Path
from typing import Any

import pytest

from memfw.conversations import SharePolicy
from memfw.conversations.adapter import SqliteStoreSource
from memfw.conversations.worker import Budgets, ConversationWorker, WorkState
from memfw.dream.claims import DreamClaimStager, DreamClaimVerifier
from memfw.ports.models import BackendBudgetExhausted, BackendUnavailable, render_tag_prompt
from tests.conversation_fixtures import isolated_home, standard_rows, turn, write_store  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-deepseek" / "src"
if str(ADAPTER_SRC) not in sys.path:
    sys.path.insert(0, str(ADAPTER_SRC))

from memfw_adapter_deepseek import DeepSeekBackend, DeepSeekError, Settings  # noqa: E402
from memfw_adapter_deepseek.backend import RESPONSE_BYTES, estimate_tokens  # noqa: E402
from memfw_adapter_deepseek.fake import FakeDeepSeek, tag_reply  # noqa: E402

TEST_KEY = "unit-test-key-0000-not-real"
_CONNECT = socket.socket.connect
_CONNECT_EX = socket.socket.connect_ex
_CREATE = socket.create_connection
_GETADDRINFO = socket.getaddrinfo
_LOOPBACK = {"127.0.0.1", "localhost"}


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


def _completion(size: int, *, tokens_in: int = 269, tokens_out: int = 300_000) -> bytes:
    content = json.dumps({"summary": "Short synthetic summary.", "tags": {"outcome": "done"}})
    head = '{"choices":[{"message":{"content":' + json.dumps(content) + ',"reasoning_content":"'
    tail = (
        '"},"finish_reason":"stop"}],"usage":{"prompt_tokens":'
        + str(tokens_in)
        + ',"completion_tokens":'
        + str(tokens_out)
        + "}}"
    )
    pad = size - len(head.encode()) - len(tail.encode())
    assert pad >= 0, pad
    raw = (head + ("q" * pad) + tail).encode()
    assert len(raw) == size
    if size <= RESPONSE_BYTES:
        parsed = json.loads(raw)
        assert parsed["usage"]["prompt_tokens"] == tokens_in
        assert parsed["usage"]["completion_tokens"] == tokens_out
    return raw


def _backend(fake: FakeDeepSeek, **settings: Any) -> DeepSeekBackend:
    return DeepSeekBackend(
        Settings(base_url=fake.url, price_in_per_mtok=1, price_out_per_mtok=1, **settings),
        key=TEST_KEY,
        sleep=lambda _seconds: None,
    )


def _reservation(max_tokens: int) -> int:
    system, user = render_tag_prompt("chunk_summary", {"turns": []})
    return estimate_tokens(system + user) + max_tokens


def test_exact_read_cap_charges_reported_usage() -> None:
    assert RESPONSE_BYTES == 1_048_576
    body = _completion(RESPONSE_BYTES)
    with FakeDeepSeek() as fake:
        fake.script = [(200, body)]
        backend = _backend(
            fake, max_output_tokens=393_216, max_run_tokens=800_000, max_run_cost_usd=10
        )
        reply = backend.run("chunk_summary", {"turns": []}, max_tokens=393_216)
    assert json.loads(reply.text)["summary"] == "Short synthetic summary."
    assert reply.tokens_in == 269 and reply.tokens_out == 300_000
    assert backend.usage()["requests"] == 1
    assert backend.usage()["tokens_in"] == 269
    assert backend.usage()["tokens_out"] == 300_000
    assert backend.usage()["cost_usd"] == round(300_269 / 1_000_000, 6)
    assert backend.usage()["stopped"] == ""


def test_one_extra_byte_charges_the_reservation_and_the_next_call_stops() -> None:
    cap = 393_216
    reserve = _reservation(cap)
    body = _completion(RESPONSE_BYTES + 1)
    with FakeDeepSeek() as fake:
        fake.script = [(200, body)]
        backend = _backend(
            fake,
            max_output_tokens=cap,
            max_run_tokens=reserve * 2 - 1,
            max_run_cost_usd=10,
        )
        with pytest.raises(DeepSeekError) as raised:
            backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        assert raised.value.code == "response_too_large"
        assert not isinstance(raised.value, BackendUnavailable)
        usage = backend.usage()
        assert usage["requests"] == 1
        assert usage["tokens_in"] + usage["tokens_out"] == reserve
        assert usage["stopped"] == ""
        assert usage["cost_usd"] == round(reserve / 1_000_000, 6)
        with pytest.raises(BackendBudgetExhausted) as budget:
            backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        assert budget.value.args[0] == "backend_tokens"
        assert len(fake.requests) == 1
        assert backend.usage()["stopped"] == "backend_tokens"


@pytest.mark.parametrize(
    "usage",
    (
        None,
        {},
        {"prompt_tokens": 1e999, "completion_tokens": 1},
        {"prompt_tokens": "many", "completion_tokens": 1},
        # An integer above 2^53-1 is not a trustworthy count. The reservation
        # is charged instead, and the number is not written to the summary.
        {"prompt_tokens": 10**309, "completion_tokens": 1},
        {"prompt_tokens": 1, "completion_tokens": -(10**309)},
    ),
)
def test_missing_or_unparseable_usage_charges_the_reservation(usage: Any) -> None:
    cap = 64
    reserve = _reservation(cap)
    payload = {
        "choices": [
            {
                "message": {
                    "content": json.dumps({"summary": "Kept.", "tags": {"outcome": "done"}})
                },
                "finish_reason": "stop",
            }
        ]
    }
    if usage is not None:
        payload["usage"] = usage
    with FakeDeepSeek() as fake:
        fake.script = [(200, payload)]
        backend = _backend(
            fake, max_output_tokens=cap, max_run_tokens=reserve * 2 - 1, max_run_cost_usd=10
        )
        reply = backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        assert reply.tokens_in + reply.tokens_out == reserve
        usage_now = backend.usage()
        # One reservation on the ledger. A second add would still exhaust the
        # next call, so the budget failure alone does not prove a single charge.
        assert usage_now["tokens_in"] + usage_now["tokens_out"] == reserve
        assert usage_now["cost_usd"] == round(reserve / 1_000_000, 6)
        assert usage_now["requests"] == 1
        assert usage_now["stopped"] == ""
        with pytest.raises(BackendBudgetExhausted):
            backend.run("chunk_summary", {"turns": []}, max_tokens=cap)
        assert len(fake.requests) == 1


def test_explicit_zero_usage_is_charged_as_reported() -> None:
    """0 is an in-range JSON integer, so it is trusted and is not replaced."""

    with FakeDeepSeek() as fake:
        fake.script = [(200, tag_reply(summary="ok", tokens_in=0, tokens_out=0))]
        backend = _backend(fake, max_output_tokens=64, max_run_tokens=800_000, max_run_cost_usd=10)
        reply = backend.run("chunk_summary", {"turns": []}, max_tokens=64)
    assert reply.tokens_in == 0
    assert reply.tokens_out == 0
    assert backend.usage()["tokens_in"] == 0
    assert backend.usage()["tokens_out"] == 0
    assert backend.usage()["cost_usd"] == 0.0


def test_worker_next_job_sees_the_oversize_reservation(tmp_path: Path) -> None:
    cap = 5_000
    rows = [
        *standard_rows(),
        turn("codex", "s-alpha", 4, "assistant", "Still local.", "2026-01-05T10:07:00Z"),
    ]
    store = tmp_path / "data" / "conversations.sqlite"
    write_store(store, rows)
    body = _completion(RESPONSE_BYTES + 1, tokens_in=11, tokens_out=12)
    with FakeDeepSeek() as fake:
        fake.script = [(200, body)]
        backend = _backend(
            fake,
            max_output_tokens=cap,
            max_run_tokens=8_000,
            max_run_cost_usd=10,
        )
        worker = ConversationWorker(
            SqliteStoreSource(store),
            WorkState(tmp_path / "data" / "work.sqlite"),
            backend=backend,
            policy=SharePolicy.from_config({}),
            budgets=Budgets(max_sessions=5, max_tokens=200_000, max_seconds=30),
            verifier=DreamClaimVerifier(),
            stager=DreamClaimStager(),
        )
        report = worker.run()
    assert len(fake.requests) == 1
    assert report.stopped == "backend_budget"
    assert backend.usage()["tokens_in"] + backend.usage()["tokens_out"] > 0
    assert backend.usage()["stopped"] == "backend_tokens"
