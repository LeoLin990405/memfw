"""DeepSeek max_output_tokens bound: integers 1 through 393216.

No socket. Out-of-range values raise before a backend exists, so no opener
is built and no HTTP request is sent.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from memfw.conversations.backends import BackendRefused, load_backend
from memfw.ports.models import BackendUnavailable

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-deepseek" / "src"
if str(ADAPTER_SRC) not in sys.path:
    sys.path.insert(0, str(ADAPTER_SRC))

from memfw_adapter_deepseek import DeepSeekBackend, Settings, factory  # noqa: E402

TEST_KEY = "unit-test-key-0000-not-real"
DATA = {"turns": [{"role": "user", "text": "Fix the retry test."}]}
SPEC = "memfw_adapter_deepseek:factory"
TOP = 393216


def test_top_of_range_is_the_request_max_tokens() -> None:
    settings = Settings.from_options({"max_output_tokens": TOP})
    backend = DeepSeekBackend(settings, key=TEST_KEY)
    # request_body does not connect.
    exact = backend.request_body("chunk_summary", DATA, max_tokens=TOP)
    assert exact["max_tokens"] == TOP
    clamped = backend.request_body("chunk_summary", DATA, max_tokens=400000)
    assert clamped["max_tokens"] == TOP


def test_one_past_the_top_is_bad_option() -> None:
    # No opener is built: Settings rejects before a backend exists.
    with pytest.raises(BackendUnavailable) as raised:
        Settings.from_options({"max_output_tokens": 393217})
    assert raised.value.code == "bad_option"
    assert "393217" not in str(raised.value)


def _factory_rejects(monkeypatch: pytest.MonkeyPatch, value: int) -> None:
    # No opener is built: factory raises inside Settings, before a backend.
    monkeypatch.setenv("DEEPSEEK_API_KEY", TEST_KEY)
    with pytest.raises(BackendUnavailable) as raised:
        factory({"max_output_tokens": value})
    assert raised.value.code == "bad_option"


def test_factory_rejects_one_past_the_top(monkeypatch: pytest.MonkeyPatch) -> None:
    _factory_rejects(monkeypatch, 393217)


def test_factory_rejects_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    _factory_rejects(monkeypatch, 0)


def test_factory_rejects_top_plus_one(monkeypatch: pytest.MonkeyPatch) -> None:
    _factory_rejects(monkeypatch, 393216 + 1)


def test_load_backend_rejects_one_past_the_top_before_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No opener is built. Key is absent, so a key-first check would be missing_key.
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(BackendRefused) as raised:
        load_backend(
            SPEC,
            allow_cloud=True,
            options={"max_output_tokens": 393217},
        )
    assert raised.value.code == "unavailable:bad_option"


def test_load_backend_accepts_the_top(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", TEST_KEY)
    backend = load_backend(
        SPEC,
        allow_cloud=True,
        options={"max_output_tokens": TOP},
    )
    assert backend.settings.max_output_tokens == TOP
