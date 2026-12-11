"""R5 / I8, M13, M14: local integer parse, decimal costs, rate cap at load.

Loopback only. No call reaches a real DeepSeek host.
"""

from __future__ import annotations

import json
import socket
import sqlite3
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.conversations import SharePolicy
from memfw.conversations.adapter import SqliteStoreSource
from memfw.conversations.backends import backend_status, configured_backend
from memfw.conversations.worker import Budgets, ConversationWorker, WorkState
from memfw.ports.models import BackendBudgetExhausted, BackendUnavailable, render_tag_prompt
from tests.conversation_fixtures import isolated_home, turn, write_store  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-deepseek" / "src"
if str(ADAPTER_SRC) not in sys.path:
    sys.path.insert(0, str(ADAPTER_SRC))

from memfw_adapter_deepseek import DeepSeekBackend, Settings  # noqa: E402
from memfw_adapter_deepseek.backend import estimate_tokens  # noqa: E402
from memfw_adapter_deepseek.fake import FakeDeepSeek, tag_reply  # noqa: E402

TEST_KEY = "unit-test-key-0000-not-real"
_FACTORY = "memfw_adapter_deepseek:factory"
_CONNECT = socket.socket.connect
_CONNECT_EX = socket.socket.connect_ex
_CREATE = socket.create_connection
_GETADDRINFO = socket.getaddrinfo
_LOOPBACK = {"127.0.0.1", "localhost"}
_PRICE_IN = Decimal("0.28")
_PRICE_OUT = Decimal("0.42")
_ONE = (Decimal(17) * _PRICE_IN + Decimal(19) * _PRICE_OUT) / Decimal(1_000_000)
_RESERVE = (Decimal(266) * _PRICE_IN + Decimal(1024) * _PRICE_OUT) / Decimal(1_000_000)
_THREE = _ONE + _ONE + _RESERVE
_HUGE_INT = "1" + "0" * 306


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


def _data_for_estimate(target: int) -> dict[str, Any]:
    text = "a"
    data: dict[str, Any] = {"turns": [{"role": "user", "text": text}]}
    for _ in range(8):
        system, user = render_tag_prompt("chunk_summary", data)
        got = estimate_tokens(system + user)
        if got == target:
            return data
        if got > target:
            raise AssertionError(f"prompt estimate {got} overshot {target}")
        text += "a" * (3 * (target - got))
        data = {"turns": [{"role": "user", "text": text}]}
    raise AssertionError(f"could not reach estimate {target}")


def _backend(fake: FakeDeepSeek, limit: Decimal) -> DeepSeekBackend:
    options = yaml.safe_load(
        "price_in_per_mtok: 0.28\n"
        "price_out_per_mtok: 0.42\n"
        f"max_run_cost_usd: {limit}\n"
        "max_output_tokens: 1024\n"
        "max_run_tokens: 1000000\n"
    )
    options["base_url"] = fake.url
    return DeepSeekBackend(Settings.from_options(options), key=TEST_KEY, sleep=lambda _s: None)


def _reply() -> dict[str, Any]:
    return tag_reply(tokens_in=17, tokens_out=19)


class _DigitCapSpy:
    def __init__(self) -> None:
        self.calls: list[int] = []
        self._real = sys.set_int_max_str_digits

    def install(self, monkeypatch: pytest.MonkeyPatch, limit: int) -> int:
        previous = sys.get_int_max_str_digits()
        self._real(limit)

        def spy(value: int) -> None:
            self.calls.append(value)
            self._real(value)

        monkeypatch.setattr(sys, "set_int_max_str_digits", spy)
        return previous

    def restore(self, monkeypatch: pytest.MonkeyPatch, previous: int) -> None:
        monkeypatch.undo()
        self._real(previous)


def test_audit_amounts_match_the_decimal_ledger() -> None:
    assert _ONE == Decimal("0.00001274")
    assert _RESERVE == Decimal("0.00050456")
    assert _THREE == Decimal("0.00053004")


@pytest.mark.parametrize(
    ("limit", "sent"),
    (
        (_RESERVE, 1),
        (_ONE + _RESERVE, 2),
        (_THREE, 3),
        (_THREE - Decimal("0.00000001"), 2),
        (_THREE + Decimal("0.00000001"), 3),
    ),
)
def test_equal_decimal_cost_is_sent_and_one_ulp_is_not(limit: Decimal, sent: int) -> None:
    data = _data_for_estimate(266)
    system, user = render_tag_prompt("chunk_summary", data)
    assert estimate_tokens(system + user) == 266
    with FakeDeepSeek() as fake:
        fake.script = [(200, _reply()) for _ in range(sent)]
        backend = _backend(fake, limit)
        for _ in range(sent):
            reply = backend.run("chunk_summary", data, max_tokens=1024)
            assert reply.tokens_in == 17 and reply.tokens_out == 19
        with pytest.raises(BackendBudgetExhausted) as raised:
            backend.run("chunk_summary", data, max_tokens=1024)
    assert raised.value.code == "backend_cost"
    assert len(fake.requests) == sent
    assert all(request["body"]["max_tokens"] == 1024 for request in fake.requests)
    assert backend.cost_usd == _ONE * sent


def test_normal_counts_do_not_call_the_digit_setter(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = _DigitCapSpy()
    previous = spy.install(monkeypatch, 640)
    try:
        with FakeDeepSeek() as fake:
            fake.script = [(200, tag_reply(tokens_in=2, tokens_out=3))]
            backend = _backend(fake, Decimal("1"))
            reply = backend.run("chunk_summary", {"turns": []}, max_tokens=64)
        assert reply.tokens_in == 2 and reply.tokens_out == 3
        assert spy.calls == []
        assert sys.get_int_max_str_digits() == 640
    finally:
        spy.restore(monkeypatch, previous)


def test_4301_digit_usage_stores_the_summary_and_leaves_the_digit_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spy = _DigitCapSpy()
    previous = spy.install(monkeypatch, 640)
    content = tag_reply(summary="Kept synthetic.")["choices"][0]["message"]["content"]
    usage = '{"prompt_tokens": ' + ("9" * 4301) + ', "completion_tokens": 1}'
    raw = (
        '{"choices":[{"message":{"content":'
        + json.dumps(content)
        + '},"finish_reason":"stop"}],"usage":'
        + usage
        + "}"
    ).encode()
    assert len(raw) <= 1_048_576
    rows = [
        turn("codex", "s-harbor", 0, "user", "Add a retry wrapper.", "2026-01-05T09:00:00Z"),
        turn("codex", "s-harbor", 1, "assistant", "Use jitter.", "2026-01-05T09:01:00Z"),
    ]
    store = tmp_path / "data" / "conversations.sqlite"
    write_store(store, rows)
    try:
        with FakeDeepSeek() as fake:
            fake.default = raw
            backend = DeepSeekBackend(
                Settings(base_url=fake.url, max_output_tokens=512, max_run_tokens=800_000),
                key=TEST_KEY,
                sleep=lambda _seconds: None,
            )
            report = ConversationWorker(
                SqliteStoreSource(store),
                WorkState(tmp_path / "data" / "work.sqlite"),
                backend=backend,
                policy=SharePolicy.from_config({}),
                budgets=Budgets(max_sessions=5, max_tokens=200_000, max_seconds=30),
                now=lambda: datetime(2026, 1, 6, 12, 0, tzinfo=UTC),
            ).run()
        assert spy.calls == []
        assert sys.get_int_max_str_digits() == 640
        assert "OverflowError" not in json.dumps(report.errors)
        with sqlite3.connect(tmp_path / "data" / "work.sqlite") as connection:
            connection.row_factory = sqlite3.Row
            stored = list(
                connection.execute("SELECT summary, tokens_in, tokens_out FROM summaries")
            )
        assert stored
        assert all(row["summary"] == "Kept synthetic." for row in stored)
        assert all(0 <= row["tokens_in"] <= (1 << 53) - 1 for row in stored)
        assert all(row["tokens_in"] < 4301 for row in stored)
    finally:
        spy.restore(monkeypatch, previous)


@pytest.mark.parametrize("spelling", (_HUGE_INT, "1e306", "1.0e306"))
def test_ten_to_the_306_is_a_config_error_for_both_spellings(spelling: str) -> None:
    options = yaml.safe_load(
        f"price_in_per_mtok: {spelling}\nprice_out_per_mtok: 0.42\nmax_run_cost_usd: 0.50\n"
    )
    with pytest.raises(BackendUnavailable) as raised:
        Settings.from_options(options)
    assert raised.value.code == "bad_option"
    status = backend_status(
        {"conversations": {"backend": _FACTORY, "cloud": True, "options": options}}
    )
    assert status is not None
    assert status["state"] == "degraded"
    assert status["reason"] == "unavailable:bad_option"


def test_float_spelling_of_ten_to_the_306_matches_the_integer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", TEST_KEY)
    for value in (int(_HUGE_INT), float("1e306")):
        with pytest.raises(BackendUnavailable) as raised:
            Settings.from_options({"price_in_per_mtok": value, "price_out_per_mtok": "0.42"})
        assert raised.value.code == "bad_option"


def test_rate_at_1000_loads_and_1001_does_not() -> None:
    for value in (1000, 1000.0, "1000", "1000.0"):
        settings = Settings.from_options({"price_in_per_mtok": value, "price_out_per_mtok": value})
        assert settings.price_in_per_mtok == Decimal("1000")
    for value in (1001, 1000.0001, "1001"):
        with pytest.raises(BackendUnavailable) as raised:
            Settings.from_options({"price_in_per_mtok": value})
        assert raised.value.code == "bad_option"


def test_over_cap_rate_does_not_fail_a_pending_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", TEST_KEY)
    options = yaml.safe_load(
        f"price_in_per_mtok: {_HUGE_INT}\nprice_out_per_mtok: 0.42\nmax_run_cost_usd: 0.50\n"
    )
    config = {"conversations": {"backend": _FACTORY, "cloud": True, "options": options}}
    backend = configured_backend(config)
    assert getattr(backend, "refused", "") == "unavailable:bad_option"
    rows = [
        turn("codex", "s-harbor", 0, "user", "Add a retry wrapper.", "2026-01-05T09:00:00Z"),
        turn("codex", "s-harbor", 1, "assistant", "Use jitter.", "2026-01-05T09:01:00Z"),
    ]
    store = tmp_path / "data" / "conversations.sqlite"
    write_store(store, rows)
    state = WorkState(tmp_path / "data" / "work.sqlite")
    with state.open() as connection:
        connection.execute(
            "INSERT INTO jobs (job_id, kind, app, session_id, fingerprint, chunk_start,"
            " chunk_end, status, attempts, error, created_at, updated_at)"
            " VALUES ('job-1', 'chunk_summary', 'codex', 's-harbor', 'fp', 0, 1,"
            " 'pending', 0, '', '2026-01-06T00:00:00+00:00', '2026-01-06T00:00:00+00:00')"
        )
    report = ConversationWorker(
        SqliteStoreSource(store),
        state,
        backend=backend,
        policy=SharePolicy.from_config({}),
        budgets=Budgets(max_sessions=5, max_tokens=200_000, max_seconds=30),
        now=lambda: datetime(2026, 1, 6, 12, 0, tzinfo=UTC),
    ).run()
    assert report.status == "degraded"
    assert report.stopped == "backend_refused"
    with sqlite3.connect(tmp_path / "data" / "work.sqlite") as connection:
        connection.row_factory = sqlite3.Row
        job = connection.execute("SELECT status, attempts, error FROM jobs").fetchone()
    assert dict(job) == {"status": "pending", "attempts": 0, "error": ""}
