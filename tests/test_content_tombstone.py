"""Content tombstones: hash, delete record, write refusal, override."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from memfw_catalog.store import SCHEMA_VERSION, ensure_tombstone_hashes
from typer.testing import CliRunner

from memfw.cli import app
from memfw.conversations.worker import ConversationWorker
from memfw.core.content_tombstone import (
    content_hash,
    is_tombstoned,
    normalize_tombstone_text,
    tombstoned_spans,
)
from memfw.core.models import EventKind
from memfw.core.repository import Repository
from memfw.dream.dedup_lsh import normalize_dedup_text

BODY = "The synthetic uploader timed out because the retry backoff was missing."
RUNNER = CliRunner()


@pytest.fixture(autouse=True)
def _no_external_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)


def _vault(tmp_path: Path) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    return repository


def _switch(repository: Repository, enabled: bool) -> None:
    config = repository.read_config()
    config["write"] = {"tombstone_check": enabled}
    repository.configure(config)


def test_normalize_matches_the_dream_dedup_function() -> None:
    samples = [
        "  Hello   World ",
        "ＡＢＣ",
        "中 文 间 隙",
        "MiXeD\tCase\n",
    ]
    for sample in samples:
        assert normalize_tombstone_text(sample) == normalize_dedup_text(sample)


def test_delete_records_the_hash_and_blocks_readd(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    document = repository.add("Synthetic timeout", BODY, memory_id="gone1", privacy="public")
    repository.delete(document.id)
    deleted = [event for event in repository.events() if event.kind == EventKind.DELETE]
    assert deleted[-1].details["content_hash"] == content_hash(BODY)
    sidecar = repository.root / ".memfw" / "content-tombstones.jsonl"
    line = json.loads(sidecar.read_text(encoding="utf-8").splitlines()[-1])
    assert line["hash"] == content_hash(BODY)
    assert line["memory_id"] == "gone1"
    assert "body" not in line
    assert is_tombstoned(repository.root, "  " + BODY.upper() + "\n")
    result = RUNNER.invoke(
        app,
        ["add", "--apply", "--root", str(repository.root), "--title", "Again", "--body", BODY],
    )
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload == {"error": "tombstoned", "status": "tombstoned"}
    assert BODY not in result.stdout


def test_switch_off_does_not_record_or_block(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    _switch(repository, False)
    document = repository.add("Synthetic timeout", BODY, memory_id="gone2", privacy="public")
    repository.delete(document.id)
    deleted = [event for event in repository.events() if event.kind == EventKind.DELETE]
    assert "content_hash" not in deleted[-1].details
    assert not (repository.root / ".memfw" / "content-tombstones.jsonl").exists()
    assert is_tombstoned(repository.root, BODY) is False
    result = RUNNER.invoke(
        app,
        ["add", "--apply", "--root", str(repository.root), "--title", "Again", "--body", BODY],
    )
    assert result.exit_code == 0


def test_compacted_delete_still_blocks_when_the_sidecar_is_gone(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    document = repository.add("Synthetic timeout", BODY, memory_id="gone4", privacy="public")
    repository.delete(document.id)
    repository.add("Keep", "unrelated synthetic body", memory_id="keep1", privacy="public")
    sidecar = repository.root / ".memfw" / "content-tombstones.jsonl"
    sidecar.unlink()
    repository.compact_log(keep_recent=1)
    assert content_hash(BODY) not in repository.events_path.read_text(encoding="utf-8")
    assert is_tombstoned(repository.root, BODY)
    result = RUNNER.invoke(
        app,
        ["add", "--apply", "--root", str(repository.root), "--title", "Again", "--body", BODY],
    )
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {"error": "tombstoned", "status": "tombstoned"}


def test_override_records_an_event_without_the_body(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    repository.record_tombstone_override("mem1", content_hash(BODY))
    event = [item for item in repository.events() if item.kind == EventKind.TOMBSTONE_OVERRIDE][-1]
    assert event.details["operation"] == "tombstone_override"
    assert event.details["content_hash"] == content_hash(BODY)
    assert event.details["memory_id"] == "mem1"
    assert BODY not in json.dumps(event.details)


def test_worker_marks_a_verbatim_span_without_verify(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    document = repository.add("Synthetic timeout", BODY, memory_id="gone3", privacy="public")
    repository.delete(document.id)
    turn = object()
    text = f"Noted earlier.\n\n{BODY}\n\nNext step."
    found = ConversationWorker._tombstoned_claims(  # type: ignore[arg-type]
        type("Box", (), {"vault": repository.root})(),
        [(turn, (text, False))],
    )
    assert found is not None
    assert BODY in [claim for claim, _turn in found]
    assert found[0][1] is turn
    assert BODY in tombstoned_spans(repository.root, text)


def test_catalog_table_does_not_bump_schema() -> None:
    assert SCHEMA_VERSION == 3
    connection = sqlite3.connect(":memory:")
    ensure_tombstone_hashes(connection)
    names = {
        row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "tombstone_hashes" in names
    assert SCHEMA_VERSION == 3
