"""R6 / I9, I10: YAML money text, pinned Decimal context, numeric -0.

Loopback only. No call reaches a real DeepSeek host.
"""

from __future__ import annotations

import json
import socket
import sqlite3
import sys
from datetime import UTC, datetime
from decimal import Context, Decimal, Inexact, localcontext
from pathlib import Path
from typing import Any

import pytest

from memfw.conversations.adapter import SqliteStoreSource
from memfw.conversations.backends import backend_status, configured_backend
from memfw.conversations.policy import SharePolicy
from memfw.conversations.service import read_config
from memfw.conversations.worker import Budgets, ConversationWorker, WorkState
from memfw.core.repository import Repository
from memfw.ports.models import BackendBudgetExhausted, render_tag_prompt
from tests.conversation_fixtures import isolated_home, turn, write_store  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-deepseek" / "src"
if str(ADAPTER_SRC) not in sys.path:
    sys.path.insert(0, str(ADAPTER_SRC))

from memfw_adapter_deepseek import DeepSeekBackend, Settings  # noqa: E402
from memfw_adapter_deepseek.backend import estimate_tokens  # noqa: E402
from memfw_adapter_deepseek.fake import FakeDeepSeek, tag_reply  # noqa: E402

TEST_KEY = "unit-test-key-0000-not-real"
_CONNECT = socket.socket.connect
_CONNECT_EX = socket.socket.connect_ex
_CREATE = socket.create_connection
_GETADDRINFO = socket.getaddrinfo
_LOOPBACK = {"127.0.0.1", "localhost"}
_TRUSTED_MAX = (1 << 53) - 1
_PRICE_IN = Decimal("0.28")
_PRICE_OUT = Decimal("0.42")
_CAP_UNDER_RESERVE = "0.0005101599999999999"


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


def _write_money(root: Path, base_url: str, money: str, *, max_output: int) -> None:
    """Append conversation prices as literal YAML. Do not dump them through float."""

    path = root / "vault.yaml"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "conversation_share:\n"
        + "  enabled: true\n"
        + "conversations:\n"
        + "  backend: memfw_adapter_deepseek:factory\n"
        + "  cloud: true\n"
        + "  options:\n"
        + f"    base_url: {base_url}\n"
        + f"    max_output_tokens: {max_output}\n"
        + "    max_run_tokens: 1000000\n"
        + money,
        encoding="utf-8",
    )


def _seed_job(state: Path) -> None:
    with WorkState(state).open():
        pass
    with sqlite3.connect(state) as connection:
        connection.execute(
            "INSERT INTO jobs (job_id, kind, app, session_id, fingerprint, chunk_start,"
            " chunk_end, status, attempts, error, created_at, updated_at, prompt_version)"
            " VALUES ('job-1', 'chunk_summary', 'codex', 's-harbor', 'fp', 0, 1,"
            " 'pending', 0, '', '2026-01-06T00:00:00+00:00', '2026-01-06T00:00:00+00:00',"
            " 'conv-v2')"
        )


def _jobs(state: Path) -> list[dict[str, Any]]:
    with sqlite3.connect(state) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute("SELECT status, attempts, error FROM jobs")]


def _run_from_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    money: str,
    *,
    max_output: int,
) -> tuple[Any, list[dict[str, Any]], int, dict[str, Any]]:
    monkeypatch.setenv("DEEPSEEK_API_KEY", TEST_KEY)
    rows = [
        turn("codex", "s-harbor", 0, "user", "Add a retry wrapper.", "2026-01-05T09:00:00Z"),
        turn("codex", "s-harbor", 1, "assistant", "Use jitter.", "2026-01-05T09:01:00Z"),
    ]
    store = tmp_path / "conversations.sqlite"
    state = tmp_path / "work.sqlite"
    write_store(store, rows)
    _seed_job(state)
    root = tmp_path / "vault"
    Repository(root).init()
    with FakeDeepSeek() as fake:
        fake.default = tag_reply(tokens_in=17, tokens_out=19)
        _write_money(root, fake.url, money, max_output=max_output)
        config, _vault = read_config(root)
        status = backend_status(config)
        report = ConversationWorker(
            SqliteStoreSource(store),
            WorkState(state),
            backend=configured_backend(config),
            policy=SharePolicy.from_config(config),
            budgets=Budgets(max_sessions=5, max_tokens=200_000, max_seconds=30),
            now=lambda: datetime(2026, 1, 6, 12, 0, tzinfo=UTC),
        ).run()
        sent = len(fake.requests)
    assert status is not None
    return report, _jobs(state), sent, status


@pytest.mark.parametrize(
    ("money", "spelling"),
    [
        (
            "    price_in_per_mtok: 1000.00000000000001\n"
            "    price_out_per_mtok: 0.42\n"
            "    max_run_cost_usd: 10\n",
            "1000.00000000000001",
        ),
        (
            "    price_in_per_mtok: -1.0e-400\n"
            "    price_out_per_mtok: 0\n"
            "    max_run_cost_usd: 0\n",
            "-1.0e-400",
        ),
    ],
)
def test_unquoted_out_of_range_rate_matches_the_quoted_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, money: str, spelling: str
) -> None:
    report, jobs, sent, status = _run_from_disk(tmp_path, monkeypatch, money, max_output=1)
    assert sent == 0
    assert status["state"] == "degraded"
    assert status["reason"] == "unavailable:bad_option"
    assert sent == 0
    assert report.status == "degraded"
    assert report.stopped == "backend_refused"
    assert jobs
    assert all(row["attempts"] == 0 and row["status"] == "pending" for row in jobs)
    config, _vault = read_config(tmp_path / "vault")
    loaded = config["conversations"]["options"]["price_in_per_mtok"]
    assert isinstance(loaded, str)
    assert loaded == spelling
    assert Decimal(loaded) < 0 or Decimal(loaded) > Decimal("1000")


def test_quoted_over_cap_rate_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    money = (
        '    price_in_per_mtok: "1000.00000000000001"\n'
        "    price_out_per_mtok: 0.42\n"
        "    max_run_cost_usd: 10\n"
    )
    report, jobs, sent, status = _run_from_disk(tmp_path, monkeypatch, money, max_output=1)
    assert status["reason"] == "unavailable:bad_option"
    assert sent == 0
    assert report.stopped == "backend_refused"
    assert all(row["attempts"] == 0 for row in jobs)


def test_positive_underflow_with_zero_cap_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    money = "    price_in_per_mtok: 1.0e-400\n    price_out_per_mtok: 0\n    max_run_cost_usd: 0\n"
    report, jobs, sent, status = _run_from_disk(tmp_path, monkeypatch, money, max_output=1)
    assert sent == 0
    assert status["state"] == "ready"
    assert sent == 0
    assert report.stopped == "backend_budget"
    assert jobs
    assert all(row["attempts"] == 0 for row in jobs)
    assert any(row["status"] == "pending" for row in jobs)
    config, _vault = read_config(tmp_path / "vault")
    loaded = config["conversations"]["options"]["price_in_per_mtok"]
    assert isinstance(loaded, str)
    assert Decimal(loaded) == Decimal("1.0e-400")


def test_cap_one_e_minus_19_under_the_reservation_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", TEST_KEY)
    money = (
        "    price_in_per_mtok: 0.28\n"
        "    price_out_per_mtok: 0.42\n"
        f"    max_run_cost_usd: {_CAP_UNDER_RESERVE}\n"
    )
    root = tmp_path / "vault"
    Repository(root).init()
    with FakeDeepSeek() as fake:
        _write_money(root, fake.url, money, max_output=1024)
        config, _vault = read_config(root)
        options = config["conversations"]["options"]
        reserve = (Decimal(286) * _PRICE_IN + Decimal(1024) * _PRICE_OUT) / Decimal(1_000_000)
        assert reserve - Decimal(_CAP_UNDER_RESERVE) == Decimal("1e-19")
        backend = configured_backend(config)
        assert getattr(backend, "refused", "") == ""
        try:
            backend.run("chunk_summary", _data_for_estimate(286), max_tokens=1024)
        except BackendBudgetExhausted as exc:
            assert exc.code == "backend_cost"
        else:
            raise AssertionError(f"reservation was sent: {len(fake.requests)}")
        assert fake.requests == []
        assert isinstance(options["max_run_cost_usd"], str)
        assert options["max_run_cost_usd"] == _CAP_UNDER_RESERVE


def test_low_precision_reservation_above_the_cap_does_not_send() -> None:
    price = "1.00000000000000000000000000001"
    cap = "0.000266"
    with localcontext(Context(prec=100)):
        exact = (Decimal(266) * Decimal(price)) / Decimal(1_000_000)
        assert exact - Decimal(cap) == Decimal("2.66E-33")
    with FakeDeepSeek() as fake:
        backend = DeepSeekBackend(
            Settings.from_options(
                {
                    "base_url": fake.url,
                    "price_in_per_mtok": price,
                    "price_out_per_mtok": "0",
                    "max_run_cost_usd": cap,
                    "max_output_tokens": 1024,
                    "max_run_tokens": 10**9,
                }
            ),
            key=TEST_KEY,
            sleep=lambda _seconds: None,
        )
        with pytest.raises(Exception, match="backend_cost"):
            backend.run("chunk_summary", _data_for_estimate(266), max_tokens=1024)
        assert fake.requests == []


def test_context_keeps_a_price_past_one_hundred_significant_digits() -> None:
    """A 101-digit price one unit past 1 must not round back to 1.

    The round-6 clarification defines enough precision as at least 1000
    digits. The spelling stays exact as a string, but a 100-digit multiply
    drops the last unit and the reservation equals ``1024 / 1_000_000``, so
    an equal cap would send. The caller context is precision 6; the extra
    digit has to survive inside the adapter's own context.
    """

    price = "1." + ("0" * 99) + "1"
    cap = "0.001024"
    # A string builds an exact Decimal. Precision applies to the multiply.
    with localcontext(Context(prec=100)):
        rounded = (Decimal(1024) * Decimal(price)) / Decimal(1_000_000)
        assert rounded == Decimal(cap)
    with localcontext(Context(prec=1000)):
        exact = (Decimal(1024) * Decimal(price)) / Decimal(1_000_000)
        assert exact > Decimal(cap)
    with localcontext(Context(prec=6)), FakeDeepSeek() as fake:
        backend = DeepSeekBackend(
            Settings.from_options(
                {
                    "base_url": fake.url,
                    "price_in_per_mtok": "0",
                    "price_out_per_mtok": price,
                    "max_run_cost_usd": cap,
                    "max_output_tokens": 1024,
                    "max_run_tokens": 10**9,
                }
            ),
            key=TEST_KEY,
            sleep=lambda _seconds: None,
        )
        with pytest.raises(Exception, match="backend_cost"):
            backend.run("chunk_summary", _data_for_estimate(286), max_tokens=1024)
        assert fake.requests == []


def test_caller_inexact_trap_does_not_leave_a_half_updated_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", TEST_KEY)
    price = Decimal("0.12345678901234567890")
    rows = [
        turn("codex", "s-harbor", 0, "user", "Add a retry wrapper.", "2026-01-05T09:00:00Z"),
        turn("codex", "s-harbor", 1, "assistant", "Use jitter.", "2026-01-05T09:01:00Z"),
    ]
    store = tmp_path / "conversations.sqlite"
    state = tmp_path / "work.sqlite"
    write_store(store, rows)
    _seed_job(state)
    root = tmp_path / "vault"
    Repository(root).init()
    with FakeDeepSeek() as fake:
        body = tag_reply(tokens_in=_TRUSTED_MAX, tokens_out=0)
        fake.default = body
        _write_money(
            root,
            fake.url,
            "    price_in_per_mtok: '0.12345678901234567890'\n"
            "    price_out_per_mtok: 0\n"
            "    max_run_cost_usd: 100000000000000\n",
            max_output=512,
        )
        config, _vault = read_config(root)
        backend = configured_backend(config)
        worker = ConversationWorker(
            SqliteStoreSource(store),
            WorkState(state),
            backend=backend,
            policy=SharePolicy.from_config(config),
            budgets=Budgets(max_sessions=5, max_tokens=200_000, max_seconds=30),
            now=lambda: datetime(2026, 1, 6, 12, 0, tzinfo=UTC),
        )
        with localcontext() as ctx:
            ctx.prec = 28
            ctx.traps[Inexact] = True
            report = worker.run()
        assert len(fake.requests) >= 1
        assert "Inexact" not in json.dumps(report.errors)
        assert backend.tokens_in > 0
        with localcontext(Context(prec=100)):
            expected = (Decimal(backend.tokens_in) * price) / Decimal(1_000_000)
        assert backend.cost_usd == expected


def test_display_quantize_ignores_a_six_digit_caller_context() -> None:
    with FakeDeepSeek() as fake:
        fake.default = tag_reply(tokens_in=1_000_000, tokens_out=0)
        backend = DeepSeekBackend(
            Settings.from_options(
                {
                    "base_url": fake.url,
                    "price_in_per_mtok": "2.000001",
                    "price_out_per_mtok": "0",
                    "max_run_cost_usd": "10",
                    "max_output_tokens": 16,
                    "max_run_tokens": 10**9,
                }
            ),
            key=TEST_KEY,
            sleep=lambda _seconds: None,
        )
        with localcontext() as ctx:
            ctx.prec = 6
            backend.run("chunk_summary", _data_for_estimate(266), max_tokens=16)
            shown = backend.usage()
        assert backend.cost_usd == Decimal("2.000001")
        assert shown["cost_usd"] == float(Decimal("2.000001"))


def test_json_negative_zero_is_a_trusted_zero() -> None:
    content = tag_reply()["choices"][0]["message"]["content"]
    raw = (
        '{"choices":[{"message":{"content":'
        + json.dumps(content)
        + '},"finish_reason":"stop"}],"usage":{"prompt_tokens":-0,"completion_tokens":19}}'
    ).encode()
    with FakeDeepSeek() as fake:
        fake.default = raw
        backend = DeepSeekBackend(
            Settings(
                base_url=fake.url,
                price_in_per_mtok=Decimal("0.28"),
                price_out_per_mtok=Decimal("0.42"),
                max_output_tokens=1024,
                max_run_tokens=10**9,
            ),
            key=TEST_KEY,
            sleep=lambda _seconds: None,
        )
        reply = backend.run("chunk_summary", _data_for_estimate(266), max_tokens=1024)
        assert reply.tokens_in == 0
        assert reply.tokens_out == 19
        assert backend.tokens_in == 0
        assert backend.tokens_out == 19
        assert backend.cost_usd == (Decimal(19) * Decimal("0.42")) / Decimal(1_000_000)
