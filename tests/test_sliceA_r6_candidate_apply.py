"""Slice A round 6: candidate-apply tombstone read, redaction, override retry."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from memfw.capture.lifecycle import mark_candidate_applied
from memfw.cli import app
from memfw.core.content_tombstone import content_hash
from memfw.core.models import EventKind
from memfw.core.repository import Repository
from memfw.storage.candidate_files import read_candidate

RUNNER = CliRunner()
MARKER = "SLICEA-R6-MARKER-9c1e4b7a"
OVERRIDE = "--override-tombstone"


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


def _raw_hash(body: str) -> str:
    return "sha256:" + hashlib.sha256(body.encode()).hexdigest()


def _stage(
    root: Path,
    name: str,
    body: str,
    *,
    title: str = "Plain title",
    proposal_id: str = "proposal-r6",
    content_hash: str | None = "auto",
    related: list[str] | None = None,
    tombstoned: bool | None = None,
    metadata_tombstoned: bool | None = None,
) -> Path:
    path = root / "_candidates" / "remember" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        f"title: {title}",
        f"proposal_id: {proposal_id}",
        "source: synthetic",
    ]
    if tombstoned is not None:
        lines.append("tombstoned: true" if tombstoned else "tombstoned: false")
    if content_hash == "auto":
        lines.append(f"content_hash: {_raw_hash(body)}")
    elif content_hash is not None:
        lines.append(f"content_hash: {content_hash}")
    if related:
        lines.append("related:")
        lines.extend(f"  - {item}" for item in related)
    if metadata_tombstoned is not None:
        lines.append("metadata:")
        lines.append(
            "  tombstoned: true" if metadata_tombstoned else "  tombstoned: false"
        )
    lines.extend(["---", "", body])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _sidecar_directory(root: Path) -> None:
    sidecar = root / ".memfw" / "content-tombstones.jsonl"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    if sidecar.is_symlink() or sidecar.is_file():
        sidecar.unlink()
    sidecar.mkdir(exist_ok=True)


def _invoke(root: Path, candidate: Path, *extra: str):
    return RUNNER.invoke(
        app,
        ["candidate-apply", str(candidate), "--root", str(root), "--apply", *extra],
    )


def _file_bytes(root: Path) -> dict[str, bytes]:
    found: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.name != ".memfw.lock":
            found[path.relative_to(root).as_posix()] = path.read_bytes()
    return found


def _overrides(repository: Repository, memory_id: str):
    return [
        event
        for event in repository.events()
        if event.kind == EventKind.TOMBSTONE_OVERRIDE and event.memory_id == memory_id
    ]


def _assert_one_override(repository: Repository, memory_id: str, body: str) -> None:
    events = _overrides(repository, memory_id)
    assert len(events) == 1
    assert events[0].details == {
        "operation": "tombstone_override",
        "memory_id": memory_id,
        "content_hash": content_hash(body),
    }


def test_override_premarked_unreadable_sidecar_stores_nothing(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    _sidecar_directory(repository.root)
    body = "Synthetic premarked body that an unreadable store must not admit."
    path = _stage(repository.root, "cand-unreadable", body, tombstoned=True)
    result = _invoke(repository.root, path, OVERRIDE)
    combined = result.stdout + result.stderr
    assert result.exit_code == 1
    assert "Traceback" not in combined
    assert json.loads(result.stdout) == {
        "error": "tombstone_unreadable",
        "status": "tombstone_unreadable",
    }
    assert repository.list() == []


def test_metadata_tombstoned_true_counts_when_top_level_is_false(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    body = "Synthetic body for a metadata tombstone flag."
    path = _stage(
        repository.root,
        "cand-meta-flag",
        body,
        title="Metadata flag",
        proposal_id="proposal-meta-flag",
        tombstoned=False,
        metadata_tombstoned=True,
    )
    assert read_candidate(path).tombstoned is True
    result = _invoke(repository.root, path)
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {"error": "tombstoned", "status": "tombstoned"}
    assert repository.list() == []


def test_switch_off_applies_premarked_without_reading_sidecar(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    _switch(repository, False)
    _sidecar_directory(repository.root)
    body = "Synthetic closed-switch body that must still apply."
    path = _stage(repository.root, "cand-closed", body, tombstoned=True)
    result = _invoke(repository.root, path)
    assert result.exit_code == 0, result.stdout
    assert any(item.body.strip() == body for item in repository.list())


@pytest.mark.parametrize("mode", ["--dry-run", "--apply"])
def test_ordinary_missing_hash_omits_body_and_title(tmp_path: Path, mode: str) -> None:
    repository = _vault(tmp_path)
    title = "Q19-TITLE-TOKEN"
    body = "Q19-BODY-TOKEN-ordinary-lesson"
    path = _stage(
        repository.root,
        "cand-q19",
        body,
        title=title,
        proposal_id="proposal-q19",
        content_hash=None,
    )
    result = RUNNER.invoke(
        app,
        ["candidate-apply", str(path), "--root", str(repository.root), mode],
    )
    combined = result.stdout + result.stderr
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["error"] == "missing_content_hash"
    assert payload["status"] == "missing_content_hash"
    assert "body" not in payload
    assert "title" not in payload
    assert body not in combined
    assert title not in combined
    assert repository.list() == []


def test_matching_body_rejections_omit_marker_and_do_not_write(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    deleted = repository.add("Gone", MARKER, memory_id="gone-r6", privacy="public")
    repository.delete(deleted.id)
    assert repository.list() == []

    missing = _stage(
        repository.root,
        "cand-missing-hash",
        MARKER,
        proposal_id="proposal-missing-hash",
        content_hash=None,
    )
    before_missing = _file_bytes(repository.root)
    missing_result = _invoke(repository.root, missing)
    missing_text = missing_result.stdout + missing_result.stderr
    assert missing_result.exit_code == 1
    assert MARKER not in missing_text
    assert json.loads(missing_result.stdout) == {
        "error": "tombstoned",
        "status": "tombstoned",
    }
    assert _file_bytes(repository.root) == before_missing

    related = _stage(
        repository.root,
        "cand-related",
        MARKER,
        proposal_id="proposal-related",
        related=["missing-mem-r6"],
    )
    before_related = _file_bytes(repository.root)
    related_result = _invoke(repository.root, related)
    related_text = related_result.stdout + related_result.stderr
    assert related_result.exit_code == 1
    assert MARKER not in related_text
    assert json.loads(related_result.stdout) == {
        "error": "tombstoned",
        "status": "tombstoned",
    }
    assert _file_bytes(repository.root) == before_related

    applied = _stage(
        repository.root,
        "cand-applied",
        MARKER,
        proposal_id="proposal-applied",
    )
    admitted = _invoke(repository.root, applied, OVERRIDE)
    assert admitted.exit_code == 0, admitted.stdout
    stored = [item for item in repository.list() if item.body == MARKER]
    assert len(stored) == 1
    before_retry = _file_bytes(repository.root)
    again = _invoke(repository.root, applied)
    again_text = again.stdout + again.stderr
    assert again.exit_code == 1
    assert MARKER not in again_text
    assert json.loads(again.stdout) == {"error": "tombstoned", "status": "tombstoned"}
    assert _file_bytes(repository.root) == before_retry
    assert [item.id for item in repository.list() if item.body == MARKER] == [stored[0].id]


def test_retry_backfills_override_after_mark_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _vault(tmp_path)
    body = "SLICEA-R6-MARK-GAP-4e8a1c"
    path = _stage(
        repository.root,
        "cand-mark-gap",
        body,
        proposal_id="proposal-mark-gap",
        tombstoned=True,
    )
    calls = {"n": 0}

    def fail_mark(candidate, memory_id, *, expected_stat=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("injected mark failure")
        return mark_candidate_applied(candidate, memory_id, expected_stat=expected_stat)

    monkeypatch.setattr("memfw.capture.lifecycle.mark_candidate_applied", fail_mark)
    first = _invoke(repository.root, path, OVERRIDE)
    first_text = first.stdout + first.stderr
    assert first.exit_code == 1
    first_payload = json.loads(first.stdout)
    assert first_payload["error"] == "mark_failed"
    assert "body" not in first_payload
    assert "title" not in first_payload
    assert body not in first_text
    stored = [item for item in repository.list() if item.body == body]
    assert len(stored) == 1
    memory_id = stored[0].id
    assert _overrides(repository, memory_id) == []

    second = _invoke(repository.root, path, OVERRIDE)
    second_text = second.stdout + second.stderr
    assert second.exit_code == 1
    second_payload = json.loads(second.stdout)
    assert second_payload["status"] == "already_applied"
    assert second_payload["memory_id"] == memory_id
    assert "body" not in second_payload
    assert "title" not in second_payload
    assert body not in second_text
    _assert_one_override(repository, memory_id, body)

    third = _invoke(repository.root, path, OVERRIDE)
    assert third.exit_code == 1
    assert json.loads(third.stdout)["status"] == "already_applied"
    _assert_one_override(repository, memory_id, body)


def test_retry_backfills_override_after_event_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _vault(tmp_path)
    body = "SLICEA-R6-EVENT-GAP-b7d02e"
    deleted = repository.add("Gone", body, memory_id="gone-event", privacy="public")
    repository.delete(deleted.id)
    path = _stage(
        repository.root,
        "cand-event-gap",
        body,
        proposal_id="proposal-event-gap",
    )
    real = Repository.record_tombstone_override
    calls = {"n": 0}

    def boom(self, memory_id: str, content_digest: str):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("injected override failure")
        return real(self, memory_id, content_digest)

    monkeypatch.setattr(Repository, "record_tombstone_override", boom)
    first = _invoke(repository.root, path, OVERRIDE)
    assert first.exit_code != 0
    stored = [item for item in repository.list() if item.body == body]
    assert len(stored) == 1
    memory_id = stored[0].id
    assert _overrides(repository, memory_id) == []
    assert read_candidate(path).status == "applied"

    second = _invoke(repository.root, path, OVERRIDE)
    second_text = second.stdout + second.stderr
    assert second.exit_code == 1
    assert body not in second_text
    assert "Traceback" not in second_text
    _assert_one_override(repository, memory_id, body)

    third = _invoke(repository.root, path, OVERRIDE)
    assert third.exit_code == 1
    assert body not in third.stdout + third.stderr
    _assert_one_override(repository, memory_id, body)
    assert calls["n"] == 2
