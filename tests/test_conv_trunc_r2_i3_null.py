"""Null content with finish_reason length should be truncated, not bad_response.

Empty content with finish_reason length is already truncated. Null content with
finish_reason stop stays a bad_response. Loopback fake only.
"""

from __future__ import annotations

import socket
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from memfw_adapter_deepseek import DeepSeekBackend, DeepSeekError, Settings
from memfw_adapter_deepseek.fake import FakeDeepSeek

from memfw.conversations import SharePolicy
from memfw.conversations.adapter import SqliteStoreSource
from memfw.conversations.backends import reply_issue
from memfw.conversations.worker import Budgets, ConversationWorker, WorkState
from tests.conversation_fixtures import (
    isolated_home,  # noqa: F401  (fixture)
    turn,
    write_store,
)

NOW = datetime(2026, 1, 6, 12, 0, tzinfo=UTC)
TEST_KEY = "unit-test-key-0000-not-real"
_ASK = {"turns": [{"role": "user", "text": "Fix the retry test."}]}

_CONNECT = socket.socket.connect
_CONNECT_EX = socket.socket.connect_ex
_CREATE = socket.create_connection
_GETADDRINFO = socket.getaddrinfo
_LOOPBACK = {"127.0.0.1", "localhost"}

POLICY = {
    "conversation_share": {"apps": {"stepfun": {"process": False}}},
    "conversation_optout": {"agents": ["private"]},
}


@pytest.fixture(autouse=True)
def _home(isolated_home: Path) -> Path:  # noqa: F811
    return isolated_home


@pytest.fixture(autouse=True)
def loopback_only(disable_network: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Narrow the suite's no-network guard to the fake server: loopback only."""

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


@pytest.fixture
def fake() -> Any:
    with FakeDeepSeek() as server:
        yield server


def length_body(content: Any) -> dict[str, Any]:
    return {
        "id": "fake-1",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "length",
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
    }


def _backend(fake: FakeDeepSeek, **settings: Any) -> DeepSeekBackend:
    sleeps: list[float] = []
    backend = DeepSeekBackend(
        Settings(base_url=fake.url, **settings), key=TEST_KEY, sleep=sleeps.append
    )
    backend.sleeps = sleeps  # type: ignore[attr-defined]
    return backend


def _harbor_rows() -> list[dict[str, Any]]:
    return [
        turn(
            "codex",
            "s-harbor",
            0,
            "user",
            "给 Uploader 加一个 retry，中英都要测。",
            "2026-01-05T09:00:00Z",
        ),
        turn(
            "codex",
            "s-harbor",
            1,
            "assistant",
            "Use exponential backoff with jitter.",
            "2026-01-05T09:01:00Z",
        ),
    ]


def _worker(tmp_path: Path, backend: Any, *, now: datetime = NOW) -> ConversationWorker:
    store = tmp_path / "data" / "conversations.sqlite"
    if not store.exists():
        write_store(store, _harbor_rows())
    return ConversationWorker(
        SqliteStoreSource(store),
        WorkState(tmp_path / "data" / "work.sqlite"),
        backend=backend,
        policy=SharePolicy.from_config(POLICY),
        budgets=Budgets(),
        now=lambda: now,
    )


def _rows_of(tmp_path: Path, sql: str, *args: Any) -> list[dict[str, Any]]:
    with sqlite3.connect(tmp_path / "data" / "work.sqlite") as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(sql, args)]


def _chunk(fake: FakeDeepSeek, content: Any) -> Any:
    fake.script.append((200, length_body(content)))
    return _backend(fake).run("chunk_summary", _ASK, max_tokens=64)


def test_null_length_returns_empty_reply_marked_length(fake: FakeDeepSeek) -> None:
    reply = _chunk(fake, None)
    assert reply.text == ""
    assert reply.finish_reason == "length"
    assert reply_issue("chunk_summary", reply.text, finish_reason="length") == "truncated"


def test_empty_string_length_is_already_truncated(fake: FakeDeepSeek) -> None:
    reply = _chunk(fake, "")
    assert reply.text == ""
    assert reply.finish_reason == "length"
    assert reply_issue("chunk_summary", reply.text, finish_reason="length") == "truncated"


def test_null_stop_stays_bad_response(fake: FakeDeepSeek) -> None:
    body = length_body(None)
    body["choices"][0]["finish_reason"] = "stop"
    fake.script.append((200, body))
    with pytest.raises(DeepSeekError) as caught:
        _backend(fake).run("chunk_summary", _ASK, max_tokens=64)
    assert caught.value.code == "bad_response"


def test_three_null_length_replies_count_truncated_and_store_nothing(
    tmp_path: Path, fake: FakeDeepSeek
) -> None:
    write_store(tmp_path / "data" / "conversations.sqlite", _harbor_rows())
    fake.default = length_body(None)
    worker = _worker(tmp_path, _backend(fake))
    for _ in range(3):
        worker.run()
    jobs = _rows_of(
        tmp_path,
        "SELECT status, attempts, error FROM jobs WHERE kind = 'chunk_summary'",
    )
    assert len(jobs) == 1
    job = jobs[0]
    assert job["status"] == "failed"
    assert job["attempts"] == 3
    assert job["error"] == "truncated"
    assert job["error"] != "DeepSeekError"
    assert job["error"] != "bad_response"
    assert _rows_of(tmp_path, "SELECT summary FROM summaries") == []
    shown = WorkState(tmp_path / "data" / "work.sqlite").status(now=NOW)
    assert shown["recent_runs"]["reasons"]["truncated"] == 3
    assert len(fake.requests) == 3
