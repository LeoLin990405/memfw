"""R7 / I11, I12, M15–M17. Loopback only. No call reaches a real provider."""

from __future__ import annotations

import socket
import sqlite3
import sys
from datetime import UTC, datetime
from decimal import MIN_EMIN, ROUND_CEILING, ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

import pytest

from memfw.conversations.adapter import SqliteStoreSource
from memfw.conversations.backends import backend_status, configured_backend
from memfw.conversations.policy import SharePolicy
from memfw.conversations.service import read_config
from memfw.conversations.worker import Budgets, ConversationWorker, WorkState
from memfw.core.errors import IntegrityError
from memfw.core.repository import Repository
from memfw.ports.models import BackendBudgetExhausted, render_tag_prompt
from tests.conversation_fixtures import isolated_home, turn, write_store  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-deepseek" / "src"
if str(ADAPTER_SRC) not in sys.path:
    sys.path.insert(0, str(ADAPTER_SRC))

from memfw_adapter_deepseek import DeepSeekBackend, Settings  # noqa: E402
from memfw_adapter_deepseek.backend import _MONEY, estimate_tokens  # noqa: E402
from memfw_adapter_deepseek.fake import FakeDeepSeek, tag_reply  # noqa: E402

TEST_KEY = "unit-test-key-0000-not-real"
_CONNECT = socket.socket.connect
_CONNECT_EX = socket.socket.connect_ex
_CREATE = socket.create_connection
_GETADDRINFO = socket.getaddrinfo
_LOOPBACK = {"127.0.0.1", "localhost"}
_LONG_PRICE = "1." + ("0" * 1000) + "1"
_LONG_CAP = "0.000286"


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


def _header(url: str, *, max_output: int) -> str:
    return (
        "conversation_share:\n"
        "  enabled: true\n"
        "conversations:\n"
        "  backend: memfw_adapter_deepseek:factory\n"
        "  cloud: true\n"
        "  options:\n"
        f"    base_url: {url}\n"
        f"    max_output_tokens: {max_output}\n"
        "    max_run_tokens: 1000000\n"
    )


def _run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, document: str
) -> tuple[Any, list[dict[str, Any]], int, dict[str, Any], Path]:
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
        path = root / "vault.yaml"
        body = path.read_text(encoding="utf-8") + document.replace("{{URL}}", fake.url)
        path.write_text(body, encoding="utf-8")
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
    return report, _jobs(state), sent, status, root


def _assert_refused(
    report: Any, jobs: list[dict[str, Any]], sent: int, status: dict[str, Any]
) -> None:
    assert sent == 0
    assert status["state"] == "degraded"
    assert status["reason"] == "unavailable:bad_option"
    assert report.status == "degraded"
    assert report.stopped == "backend_refused"
    assert jobs
    assert all(row["attempts"] == 0 and row["status"] == "pending" for row in jobs)


def test_i11_merge_key_price_is_bad_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A price brought in with ``<<:`` is a float and must not be sent."""

    document = (
        "x-defaults: &d\n"
        "  price_in_per_mtok: 1000.00000000000001\n"
        "  price_out_per_mtok: 0.42\n"
        "  max_run_cost_usd: 10\n" + _header("{{URL}}", max_output=1) + "    <<: *d\n"
    )
    report, jobs, sent, status, _root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)


def test_i11_merge_key_cap_is_bad_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A merged cost cap is a float even when the two prices are plain scalars."""

    document = (
        "x-defaults: &d\n"
        "  max_run_cost_usd: 0.0005101599999999999\n"
        + _header("{{URL}}", max_output=1024)
        + "    price_in_per_mtok: 0.28\n"
        + "    price_out_per_mtok: 0.42\n"
        + "    <<: *d\n"
    )
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)
    raw = Repository(root).read_config()
    options = raw["conversations"]["options"]
    assert isinstance(options["price_in_per_mtok"], float)
    assert options["price_in_per_mtok"] == 0.28
    config, _vault = read_config(root)
    assert config["conversations"]["options"]["price_in_per_mtok"] == "0.28"
    assert config["conversations"]["options"]["max_run_cost_usd"] == "bad-float"


def test_i11_alias_into_a_money_key_is_bad_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An alias that fills a money key is a float. The anchor's other key stays a float."""

    document = (
        "x-anchor:\n"
        "  weight: &p 0.28\n"
        + _header("{{URL}}", max_output=1)
        + "    price_in_per_mtok: *p\n"
        + "    price_out_per_mtok: 0\n"
        + "    max_run_cost_usd: 1\n"
    )
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)
    raw = Repository(root).read_config()
    assert raw["x-anchor"]["weight"] == 0.28
    assert isinstance(raw["x-anchor"]["weight"], float)


def test_m17_alias_out_of_a_money_key_keeps_the_other_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retagging the money scalar must not change a second key that shares the anchor."""

    document = (
        _header("{{URL}}", max_output=1)
        + "    price_in_per_mtok: &p 0.28\n"
        + "    price_out_per_mtok: 0\n"
        + "    max_run_cost_usd: 1\n"
        + "retrieval_extra:\n"
        + "  weight: *p\n"
    )
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)
    raw = Repository(root).read_config()
    assert isinstance(raw["retrieval_extra"]["weight"], float)
    assert raw["retrieval_extra"]["weight"] == 0.28


def test_i12_tiny_positive_price_and_zero_cap_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``1.0e-1001000`` stays a positive price. A zero cap sends no request."""

    document = (
        _header("{{URL}}", max_output=1)
        + "    price_in_per_mtok: 1.0e-1001000\n"
        + "    price_out_per_mtok: 0\n"
        + "    max_run_cost_usd: 0\n"
    )
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, document)
    assert sent == 0
    assert status["state"] == "ready"
    assert report.stopped == "backend_budget"
    assert jobs
    assert all(row["attempts"] == 0 for row in jobs)
    config, _vault = read_config(root)
    loaded = config["conversations"]["options"]["price_in_per_mtok"]
    assert isinstance(loaded, str)
    assert loaded == "1.0e-1001000"


def test_i12_price_past_one_thousand_digits_rounds_up() -> None:
    """A product past 1000 digits must not round down onto an equal cap."""

    with FakeDeepSeek() as fake:
        backend = DeepSeekBackend(
            Settings.from_options(
                {
                    "base_url": fake.url,
                    "price_in_per_mtok": _LONG_PRICE,
                    "price_out_per_mtok": "0",
                    "max_run_cost_usd": _LONG_CAP,
                    "max_output_tokens": 1024,
                    "max_run_tokens": 10**9,
                }
            ),
            key=TEST_KEY,
            sleep=lambda _seconds: None,
        )
        with pytest.raises(BackendBudgetExhausted) as caught:
            backend.run("chunk_summary", _data_for_estimate(286), max_tokens=1024)
        assert caught.value.code == "backend_cost"
        assert fake.requests == []


def test_i12_money_context_uses_ceiling_and_min_emin() -> None:
    assert _MONEY.rounding == ROUND_CEILING
    assert _MONEY.Emin == MIN_EMIN
    assert _MONEY.prec >= 1000
    assert not any(_MONEY.traps.values())


def test_display_quantize_stays_half_even() -> None:
    """Six-digit display stays half-even. The r6 acceptance oracle depends on it."""

    with FakeDeepSeek() as fake:
        backend = DeepSeekBackend(
            Settings.from_options(
                {
                    "base_url": fake.url,
                    "price_in_per_mtok": "0",
                    "price_out_per_mtok": "0",
                    "max_run_cost_usd": "10",
                }
            ),
            key=TEST_KEY,
            sleep=lambda _seconds: None,
        )
        backend.cost_usd = Decimal("1.219326285322359628531894552")
        shown = backend.usage()["cost_usd"]
    assert shown == float(Decimal("1.219326285322359628531894552").quantize(Decimal("0.000001")))
    assert shown == 1.219326
    assert ROUND_HALF_EVEN != ROUND_CEILING


def test_m15_empty_vault_yaml_is_an_integrity_error(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "vault.yaml").write_text("", encoding="utf-8")
    with pytest.raises(IntegrityError, match="YAML mapping"):
        Repository(root).read_config()


def test_m15_comment_only_vault_yaml_is_an_integrity_error(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "vault.yaml").write_text("# nothing\n", encoding="utf-8")
    with pytest.raises(IntegrityError, match="YAML mapping"):
        Repository(root).read_config()


def test_m16_recursive_anchor_is_an_integrity_error(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "vault.yaml").write_text("schema_version: 1\nx-loop: &a [*a]\n", encoding="utf-8")
    with pytest.raises(IntegrityError, match="recursive YAML anchor"):
        Repository(root).read_config()
