"""Worker output cap comes from the backend, else 1024."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.conversations import SharePolicy
from memfw.conversations.adapter import SqliteStoreSource
from memfw.conversations.backends import ExtractiveBackend, ModelReply
from memfw.conversations.worker import ConversationWorker, WorkState
from memfw.dream.claims import DreamClaimStager, DreamClaimVerifier
from tests.conversation_fixtures import (
    isolated_home,  # noqa: F401
    standard_rows,
    write_store,
)
from tests.real_home_guard import assert_real_home_untouched, guard_provenance

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-deepseek" / "src"
if str(ADAPTER_SRC) not in sys.path:
    sys.path.insert(0, str(ADAPTER_SRC))

from memfw_adapter_deepseek import DeepSeekBackend, Settings  # noqa: E402

NOW = datetime(2026, 1, 6, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def real_home_untouched(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    xdg_dirs = {
        "XDG_DATA_HOME": isolated_home / ".local" / "share",
        "XDG_CONFIG_HOME": isolated_home / ".config",
        "XDG_CACHE_HOME": isolated_home / ".cache",
        "XDG_STATE_HOME": isolated_home / ".local" / "state",
        "XDG_RUNTIME_DIR": isolated_home / ".runtime",
    }
    for name, path in xdg_dirs.items():
        monkeypatch.setenv(name, str(path))
    before = guard_provenance()
    yield
    assert Path.home() == isolated_home
    assert Path(os.environ["HOME"]) == isolated_home
    for name, path in xdg_dirs.items():
        assert Path(os.environ[name]) == path
        assert path.is_relative_to(isolated_home)
    assert_real_home_untouched(isolated_home, since=before)


class RecordingBackend:
    name = "recording"
    local = True

    def __init__(self, limit: int | None = None) -> None:
        self.seen: list[int] = []
        if limit is not None:
            self.max_output_tokens = limit

    def run(self, task: str, data: dict[str, Any], *, max_tokens: int) -> ModelReply:
        self.seen.append(max_tokens)
        if task == "chunk_summary":
            body: dict[str, Any] = {"summary": "recorded chunk"}
        elif task == "session_summary":
            body = {"summary": "recorded session", "intent": "record", "outcome": "unknown"}
        else:
            body = {"claims": []}
        return ModelReply(json.dumps(body), 4, 4)


class RecordingExtractive(ExtractiveBackend):
    def __init__(self) -> None:
        self.seen: list[int] = []

    def run(self, task: str, data: dict[str, Any], *, max_tokens: int) -> ModelReply:
        self.seen.append(max_tokens)
        return super().run(task, data, max_tokens=max_tokens)


def _worker(tmp_path: Path, backend: Any) -> ConversationWorker:
    store = tmp_path / "data" / "conversations.sqlite"
    write_store(store, standard_rows())
    return ConversationWorker(
        SqliteStoreSource(store),
        WorkState(tmp_path / "data" / "work.sqlite"),
        backend=backend,
        policy=SharePolicy.from_config({}),
        verifier=DreamClaimVerifier(),
        stager=DreamClaimStager(),
        now=lambda: NOW,
    )


def test_declared_limit_is_passed_to_the_backend(tmp_path: Path) -> None:
    backend = RecordingBackend(4000)
    report = _worker(tmp_path, backend).run()
    assert report.status == "ok"
    assert backend.seen
    assert set(backend.seen) == {4000}


def test_undeclared_backend_keeps_1024(tmp_path: Path) -> None:
    backend = RecordingBackend()
    report = _worker(tmp_path, backend).run()
    assert report.status == "ok"
    assert backend.seen
    assert set(backend.seen) == {1024}
    assert not hasattr(backend, "max_output_tokens")


def test_bool_limit_is_not_a_declaration(tmp_path: Path) -> None:
    backend = RecordingBackend()
    backend.max_output_tokens = True  # type: ignore[assignment]
    report = _worker(tmp_path, backend).run()
    assert report.status == "ok"
    assert set(backend.seen) == {1024}


def test_deepseek_declared_limit_is_what_the_request_body_sends() -> None:
    backend = DeepSeekBackend(
        Settings(max_output_tokens=4000), key="unit-test-key-0000-not-real"
    )
    body = backend.request_body(
        "chunk_summary",
        {"turns": [{"role": "user", "text": "Fix the retry test."}]},
        max_tokens=backend.max_output_tokens,
    )
    assert body["max_tokens"] == 4000
    assert "thinking" not in body


def test_extractive_still_receives_1024_and_stores_a_summary(tmp_path: Path) -> None:
    backend = RecordingExtractive()
    report = _worker(tmp_path, backend).run()
    assert report.status == "ok"
    assert backend.seen
    assert set(backend.seen) == {1024}
    with sqlite3.connect(tmp_path / "data" / "work.sqlite") as connection:
        stored = connection.execute("SELECT COUNT(*) FROM summaries").fetchone()[0]
    assert stored > 0
