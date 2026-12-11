"""DeepSeek reasoning setting.

No socket: request_body and Settings do not connect.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from memfw.conversations.backends import BackendRefused, load_backend
from memfw.ports.models import BackendUnavailable, render_tag_prompt

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-deepseek" / "src"
if str(ADAPTER_SRC) not in sys.path:
    sys.path.insert(0, str(ADAPTER_SRC))

from memfw_adapter_deepseek import DeepSeekBackend, Settings, factory  # noqa: E402

TEST_KEY = "unit-test-key-0000-not-real"
DATA = {"turns": [{"role": "user", "text": "Fix the retry test."}]}


def _body(settings: Settings, max_tokens: int = 1024) -> dict:
    backend = DeepSeekBackend(settings, key=TEST_KEY)
    return backend.request_body("chunk_summary", DATA, max_tokens=max_tokens)


def _bytes(body: dict) -> bytes:
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def test_omitted_reasoning_matches_explicit_default_and_adds_no_field() -> None:
    omitted = _body(Settings())
    explicit = _body(Settings.from_options({"reasoning": "default"}))
    assert omitted == explicit
    assert "thinking" not in omitted
    assert "reasoning" not in omitted
    assert "reasoning_effort" not in omitted
    assert omitted["max_tokens"] == 512
    assert omitted["temperature"] == 0
    assert omitted["stream"] is False
    system, user = render_tag_prompt("chunk_summary", DATA)
    assert omitted["messages"] == [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def test_disabled_adds_only_the_verified_thinking_field() -> None:
    default = _body(Settings())
    disabled = _body(Settings.from_options({"reasoning": "disabled"}))
    assert disabled["thinking"] == {"type": "disabled"}
    rest = {key: value for key, value in disabled.items() if key != "thinking"}
    assert rest == default
    # The new key is last, so the default bytes are a prefix of the disabled
    # bytes up to the final brace.
    default_raw = _bytes(default)
    disabled_raw = _bytes(disabled)
    assert disabled_raw.startswith(default_raw[:-1])
    assert disabled_raw.endswith(b'}')
    assert b'"thinking": {"type": "disabled"}' in disabled_raw


def test_reasoning_off_is_config_error_and_sends_nothing() -> None:
    with pytest.raises(BackendUnavailable) as raised:
        Settings.from_options({"reasoning": "off"})
    assert raised.value.code == "config_error"
    assert "off" not in str(raised.value)


def test_non_string_reasoning_is_config_error() -> None:
    with pytest.raises(BackendUnavailable) as raised:
        Settings.from_options({"reasoning": True})
    assert raised.value.code == "config_error"


def test_load_backend_reports_config_error_without_building_a_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(BackendRefused) as raised:
        load_backend(
            "memfw_adapter_deepseek:factory",
            allow_cloud=True,
            options={"reasoning": "off"},
        )
    assert raised.value.code == "unavailable:config_error"
    assert "off" not in str(raised.value)


def test_factory_disabled_does_not_require_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", TEST_KEY)
    backend = factory({"reasoning": "disabled"})
    body = backend.request_body("chunk_summary", DATA, max_tokens=4000)
    assert body["thinking"] == {"type": "disabled"}
    assert body["max_tokens"] == 512
