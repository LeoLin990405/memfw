"""Content tombstones: hash, delete record, write refusal, override."""

from __future__ import annotations

import json
import re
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


def test_switch_off_apply_ignores_tombstoned_flag(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    _switch(repository, False)
    sidecar = repository.root / ".memfw" / "content-tombstones.jsonl"
    sidecar.parent.mkdir(parents=True)
    sidecar.write_text("{not-json\n", encoding="utf-8")
    assert is_tombstoned(repository.root, BODY) is False
    body = "Synthetic candidate body that the closed switch must accept."
    digest = "sha256:" + __import__("hashlib").sha256(body.encode()).hexdigest()
    path = repository.root / "_candidates" / "remember" / "cand-closed.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        "---\n"
        "title: Closed switch\n"
        "proposal_id: proposal-closed\n"
        "source: synthetic\n"
        "tombstoned: true\n"
        f"content_hash: {digest}\n"
        "---\n\n"
        f"{body}\n",
        encoding="utf-8",
    )
    result = RUNNER.invoke(
        app,
        ["candidate-apply", str(path), "--root", str(repository.root), "--apply"],
    )
    assert result.exit_code == 0, result.stdout
    assert body in result.stdout or repository.list()
    assert any(item.body.strip() == body for item in repository.list())


def test_worker_marks_only_claims_that_pass_verify(tmp_path: Path) -> None:
    from memfw.conversations.policy import SharePolicy
    from memfw.conversations.worker import RunReport, WorkState
    from memfw.dream.claims import DreamClaimStager
    from memfw.history.transcripts import Turn
    from memfw.ports.models import ModelReply
    from memfw.ports.testing import check_model_backend

    sentence = "Retry backoff was missing."
    assert len(sentence) <= 30

    class DeterministicClaims:
        name = "deterministic-claims"
        local = True
        prompt_version = "conv-v1"
        tasks = ("memory_claims",)

        def __init__(self, claim: str) -> None:
            self.claim = claim

        def run(self, task: str, data: dict, *, max_tokens: int) -> ModelReply:
            del data, max_tokens
            if task != "memory_claims":
                raise RuntimeError(task)
            return ModelReply(text=json.dumps({"claims": [self.claim]}))

    short = DeterministicClaims(sentence)
    assert check_model_backend(short)

    def stage(
        repository: Repository, backend: DeterministicClaims, turn_text: str, name: str
    ) -> str:
        worker = ConversationWorker(
            type("Source", (), {})(),
            WorkState(tmp_path / "state" / f"{name}.sqlite"),
            backend=backend,
            policy=SharePolicy.from_config({}),
            vault=repository.root,
            judge=lambda claim, text: "support",
            stager=DreamClaimStager(),
            lock_path=tmp_path / "state" / "lock",
        )
        turn = Turn(
            app="grok",
            session_id="s-synthetic",
            offset=0,
            turn=0,
            role="user",
            ts="",
            text=turn_text,
        )
        worker._session_row = lambda job: {"summary": "synthetic summary"}  # type: ignore[method-assign]
        worker._session_turns = lambda job: [turn]  # type: ignore[method-assign]
        job = {"app": "grok", "session_id": "s-synthetic", "fingerprint": backend.claim}
        status, code = worker._memory_claims(job, RunReport())  # type: ignore[arg-type]
        assert (status, code) == ("done", "") or code == "no_verified_claims"
        chunks: list[str] = []
        root = repository.root / "_candidates"
        if root.exists():
            for path in root.rglob("*"):
                if path.is_file():
                    chunks.append(path.read_text(encoding="utf-8"))
        return "\n".join(chunks)

    fresh = _vault(tmp_path / "fresh")
    positive = stage(fresh, short, f"Noted. {sentence} Next.", "positive")
    assert sentence in positive
    assert "tombstoned" not in positive

    blocked = _vault(tmp_path / "blocked")
    document = blocked.add("Synthetic", sentence, memory_id="gone3", privacy="public")
    blocked.delete(document.id)
    marked = stage(blocked, short, f"Noted. {sentence} Next.", "blocked")
    assert sentence in marked
    assert '"tombstoned": true' in marked or "tombstoned: true" in marked
    # The acceptance observation point is the candidate file's frontmatter
    # top level (or metadata), not a nested candidate object.
    assert re.search(r"(?m)^tombstoned: true$", marked), marked

    copied = "X" * 80
    verbatim = DeterministicClaims(copied)
    refused = _vault(tmp_path / "refused")
    deleted = refused.add("Synthetic", copied, memory_id="gone5", privacy="public")
    refused.delete(deleted.id)
    absent = stage(refused, verbatim, f"prefix {copied} suffix", "refused")
    assert copied not in absent


def test_unreadable_tombstone_returns_json_and_does_not_admit(tmp_path: Path) -> None:
    """A corrupt sidecar is a JSON refusal, not a traceback, and nothing is stored."""

    repository = _vault(tmp_path)
    sidecar = repository.root / ".memfw" / "content-tombstones.jsonl"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text("{not-json\n", encoding="utf-8")
    result = RUNNER.invoke(
        app,
        ["add", "--apply", "--root", str(repository.root), "--title", "Again", "--body", BODY],
    )
    combined = result.stdout + result.stderr
    assert result.exit_code == 1
    assert "Traceback" not in combined
    assert "Usage:" not in combined
    payload = json.loads(result.stdout)
    assert payload == {"error": "tombstone_unreadable", "status": "tombstone_unreadable"}
    assert "tombstone" in result.stdout
    assert BODY not in combined
    assert repository.list() == []

    body = "Synthetic candidate body that an unreadable tombstone must not admit."
    digest = "sha256:" + __import__("hashlib").sha256(body.encode()).hexdigest()
    path = repository.root / "_candidates" / "remember" / "cand-unreadable.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        "---\n"
        "title: Unreadable sidecar\n"
        "proposal_id: proposal-unreadable\n"
        "source: synthetic\n"
        f"content_hash: {digest}\n"
        "---\n\n"
        f"{body}\n",
        encoding="utf-8",
    )
    applied = RUNNER.invoke(
        app,
        ["candidate-apply", str(path), "--root", str(repository.root), "--apply"],
    )
    applied_text = applied.stdout + applied.stderr
    assert applied.exit_code == 1
    assert "Traceback" not in applied_text
    assert "Usage:" not in applied_text
    assert json.loads(applied.stdout) == {
        "error": "tombstone_unreadable",
        "status": "tombstone_unreadable",
    }
    assert body not in applied_text
    assert repository.list() == []


def test_refusal_json_names_tombstone(tmp_path: Path) -> None:
    """The public refusal is a structured code whose text contains ``tombstone``."""

    repository = _vault(tmp_path)
    document = repository.add("Synthetic timeout", BODY, memory_id="gone6", privacy="public")
    repository.delete(document.id)
    result = RUNNER.invoke(
        app,
        ["add", "--apply", "--root", str(repository.root), "--title", "Again", "--body", BODY],
    )
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["status"] == "tombstoned"
    assert payload["error"] == "tombstoned"
    assert "tombstone" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr
    assert BODY not in result.stdout


def test_catalog_table_does_not_bump_schema() -> None:
    assert SCHEMA_VERSION == 3
    connection = sqlite3.connect(":memory:")
    ensure_tombstone_hashes(connection)
    names = {
        row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "tombstone_hashes" in names
    assert SCHEMA_VERSION == 3
