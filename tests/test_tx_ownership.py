"""Transaction recovery must prove ownership before it unlinks anything.

Covers three defects in one area (P0-1): a memory id that collides with an
internal directory name (``.history/bodies``), recovery that deleted any
unregistered Markdown file it found in ``memories/``, and an approved proposal
whose DELETE left recovery no target to reconcile or to replay the derived-store
cascade for. Crashes are real: a subprocess calls ``os._exit`` at a chosen step.
Synthetic data only; every path is under ``tmp_path``.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from memfw.core.errors import IntegrityError
from memfw.core.models import EventKind
from memfw.core.repository import Repository
from memfw.curation.residue import projection_residue
from memfw.related import RelatedIndex
from memfw.storage import cascade

_PROXY_VARIABLES = ("http_proxy", "https_proxy", "all_proxy")
_FIXED_NOW = datetime(2026, 2, 3, tzinfo=UTC)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.delenv("MEMFW_CACHE_DIR", raising=False)
    return path


def _vault(tmp_path: Path) -> Repository:
    repository = Repository(tmp_path / "vault", clock=lambda: _FIXED_NOW)
    repository.init()
    return repository


def _crash(home: Path, body: str, *args: str) -> None:
    """Run ``body`` (which receives ``sys.argv[1:]``) in a child that dies mid-write."""

    script = "import os, sys\n" + textwrap.dedent(body)
    env = {k: v for k, v in os.environ.items() if k.lower() not in _PROXY_VARIABLES}
    env["HOME"] = str(home)
    crashed = subprocess.run(
        [sys.executable, "-c", script, *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert crashed.returncode == 9, crashed.stderr


def _external_memory(tmp_path: Path, memory_id: str) -> bytes:
    """Valid Markdown for ``memory_id`` written by some other tool, never registered."""

    scratch = Repository(tmp_path / f"scratch-{memory_id}", clock=lambda: _FIXED_NOW)
    scratch.init()
    scratch.add("External", "written by another tool", memory_id=memory_id)
    return (scratch.memories_dir / f"{memory_id}.md").read_bytes()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- reserved internal names -----------------------------------------------------


@pytest.mark.parametrize("name", ["bodies", "Bodies", "BODIES"])
def test_ids_that_collide_with_internal_directories_are_rejected(
    tmp_path: Path, name: str
) -> None:
    repository = _vault(tmp_path)
    repository.add("Keeper", "keeper body", memory_id="keeper")
    body_store = repository.history_dir / "bodies"
    body_store.mkdir(parents=True, exist_ok=True)
    body_object = body_store / f"{'a' * 64}.txt"
    body_object.write_bytes(b"shared body bytes")
    before = sorted(p.relative_to(repository.root).as_posix() for p in repository.root.rglob("*"))

    with pytest.raises(IntegrityError, match="reserved"):
        repository.add("Collides", "body", memory_id=name)
    with pytest.raises(IntegrityError, match="reserved"):
        repository.add_many([{"title": "Collides", "body": "body", "memory_id": name}])
    with pytest.raises(IntegrityError, match="reserved"):
        repository.record_proposal(
            memory_id=name,
            operation="delete",
            changes={},
            rationale="r",
            agent_id="writer",
            signature="opaque",
        )
    with pytest.raises(IntegrityError, match="reserved"):
        repository._history_path(name, "0" * 64)

    assert not repository.pending_path.exists()
    assert body_object.read_bytes() == b"shared body bytes"
    after = sorted(p.relative_to(repository.root).as_posix() for p in repository.root.rglob("*"))
    assert after == before


def test_fsck_keeps_the_bytes_of_an_external_bodies_file_in_quarantine(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    raw = b"---\nid: bodies\n---\n\nnot ours to register\n"
    (repository.memories_dir / "bodies.md").write_bytes(raw)

    issues = repository.fsck()

    assert [i["kind"] for i in issues if i["memory_id"] == "bodies"] == ["invalid_file_quarantined"]
    assert not (repository.memories_dir / "bodies.md").exists()
    assert (repository.root / ".quarantine" / f"bodies-{_sha(raw)}.md").read_bytes() == raw
    assert "bodies" not in {doc.id for doc in repository.list()}


# --- ownership: recovery of an interrupted add ------------------------------------

_ADD_THEN_DIE = """
    from datetime import UTC, datetime
    from memfw.core.repository import Repository
    repo = Repository(sys.argv[1], clock=lambda: datetime(2026, 2, 3, tzinfo=UTC))
    repo._append_event = lambda *a, **k: os._exit(9)
    repo.add("Partial", "body", memory_id=sys.argv[2])
"""


def test_crash_between_file_write_and_event_removes_exactly_what_the_add_created(
    tmp_path: Path, home: Path
) -> None:
    repository = _vault(tmp_path)
    repository.add("Keeper", "keeper body", memory_id="keeper")
    keeper = (repository.memories_dir / "keeper.md").read_bytes()

    _crash(home, _ADD_THEN_DIE, str(repository.root), "partial")

    manifest = json.loads(repository.pending_path.read_text(encoding="utf-8"))
    assert manifest["claims"] == ["partial"]
    assert (repository.memories_dir / "partial.md").exists()
    assert (repository.history_dir / "partial").exists()

    cleaned = repository.recover_pending()

    assert cleaned == ["partial"]
    assert not repository.pending_path.exists()
    assert not (repository.memories_dir / "partial.md").exists()
    assert not (repository.history_dir / "partial").exists()
    assert (repository.memories_dir / "keeper.md").read_bytes() == keeper
    assert set(repository.replay()) == {"keeper"}
    assert [i for i in repository.fsck() if i["kind"] != "external_delete_registered"] == []


def test_recovery_keeps_an_unregistered_file_that_appeared_during_the_crashed_add(
    tmp_path: Path, home: Path
) -> None:
    repository = _vault(tmp_path)
    _crash(home, _ADD_THEN_DIE, str(repository.root), "partial")
    # Another tool drops a perfectly valid memory while the vault sits half-written.
    # It is "new since before_ids", which used to be treated as the add's own.
    dropped = _external_memory(tmp_path, "dropped")
    (repository.memories_dir / "dropped.md").write_bytes(dropped)

    repository.recover_pending()

    assert not (repository.memories_dir / "partial.md").exists()
    assert (repository.memories_dir / "dropped.md").read_bytes() == dropped
    kinds = {(i["memory_id"], i["kind"]) for i in repository.fsck()}
    assert ("dropped", "untracked_file_registered") in kinds
    assert (repository.memories_dir / "dropped.md").read_bytes() == dropped


def test_add_many_stopped_by_an_existing_external_file_leaves_that_file_alone(
    tmp_path: Path,
) -> None:
    repository = _vault(tmp_path)
    external = _external_memory(tmp_path, "external")
    (repository.memories_dir / "external.md").write_bytes(external)

    with pytest.raises(IntegrityError, match="already used"):
        repository.add_many(
            [
                {"title": "Fresh", "body": "fresh body", "memory_id": "fresh"},
                {"title": "Clash", "body": "clash body", "memory_id": "external"},
            ]
        )
    # ``external`` is a declared target of the batch but was never claimed.
    manifest = json.loads(repository.pending_path.read_text(encoding="utf-8"))
    assert "external" in manifest["targets"]
    assert manifest["claims"] == ["fresh"]

    repository.recover_pending()

    assert (repository.memories_dir / "external.md").read_bytes() == external
    assert not (repository.memories_dir / "fresh.md").exists()
    assert not (repository.history_dir / "fresh").exists()


def test_a_manifest_without_claims_removes_no_unregistered_file(tmp_path: Path, home: Path) -> None:
    """A manifest from before claims existed has no ownership evidence, so nothing is guessed."""

    repository = _vault(tmp_path)
    _crash(home, _ADD_THEN_DIE, str(repository.root), "partial")
    manifest = json.loads(repository.pending_path.read_text(encoding="utf-8"))
    del manifest["claims"]
    repository.pending_path.write_text(json.dumps(manifest), encoding="utf-8")
    partial = (repository.memories_dir / "partial.md").read_bytes()

    repository.recover_pending()

    assert not repository.pending_path.exists()
    assert (repository.memories_dir / "partial.md").read_bytes() == partial
    kinds = {(i["memory_id"], i["kind"]) for i in repository.fsck()}
    assert ("partial", "untracked_file_registered") in kinds


# --- ownership: an interrupted fsck ------------------------------------------------

_FSCK_THEN_DIE = """
    from datetime import UTC, datetime
    from memfw.core.repository import Repository
    repo = Repository(sys.argv[1], clock=lambda: datetime(2026, 2, 3, tzinfo=UTC))
    repo._append_event = lambda *a, **k: os._exit(9)
    repo.fsck()
"""


def test_crash_during_fsck_does_not_delete_unregistered_external_files(
    tmp_path: Path, home: Path
) -> None:
    repository = _vault(tmp_path)
    external = _external_memory(tmp_path, "external")
    (repository.memories_dir / "external.md").write_bytes(external)

    _crash(home, _FSCK_THEN_DIE, str(repository.root))

    manifest = json.loads(repository.pending_path.read_text(encoding="utf-8"))
    assert manifest["operation"] == "fsck"
    assert "external" in manifest["targets"]  # fsck lists every file; listing is not owning

    repository.recover_pending()

    assert not repository.pending_path.exists()
    assert (repository.memories_dir / "external.md").read_bytes() == external
    kinds = {(i["memory_id"], i["kind"]) for i in repository.fsck()}
    assert ("external", "untracked_file_registered") in kinds


# --- a deleted object: only bytes the log knows are removed -------------------------


def test_recovery_unlinks_a_deleted_memorys_file_only_when_the_log_knows_its_bytes(
    tmp_path: Path, home: Path
) -> None:
    repository = _vault(tmp_path)
    repository.add("Doomed", "doomed body", memory_id="doomed")
    erased = (repository.memories_dir / "doomed.md").read_bytes()
    _crash(
        home,
        """
        from datetime import UTC, datetime
        from memfw.core.repository import Repository
        repo = Repository(sys.argv[1], clock=lambda: datetime(2026, 2, 3, tzinfo=UTC))
        repo._preserve_shared_body_before_erasure = lambda memory_id: os._exit(9)
        repo.delete("doomed")
        """,
        str(repository.root),
    )
    # The DELETE is committed; its file is still there and is the bytes the DELETE erased.
    assert (repository.memories_dir / "doomed.md").read_bytes() == erased
    # Someone put different bytes under the tombstoned id before recovery ran.
    replacement = _external_memory(tmp_path, "doomed")
    assert replacement != erased
    (repository.memories_dir / "doomed.md").write_bytes(replacement)

    repository.recover_pending()

    assert (repository.memories_dir / "doomed.md").read_bytes() == replacement
    assert not (repository.history_dir / "doomed").exists()
    kinds = {(i["memory_id"], i["kind"]) for i in repository.fsck()}
    assert ("doomed", "tombstone_file_present") in kinds


def test_deleting_a_memory_does_not_erase_a_neighbours_quarantine_copy(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    repository.add("A", "a body", memory_id="a")
    repository.add("A dash B", "ab body", memory_id="a-b")
    quarantine = repository.root / ".quarantine"
    quarantine.mkdir()
    own = quarantine / f"a-{'1' * 64}.md"
    neighbour = quarantine / f"a-b-{'2' * 64}.md"
    own.write_bytes(b"a")
    neighbour.write_bytes(b"a-b")

    repository.delete("a")

    assert not own.exists()
    assert neighbour.read_bytes() == b"a-b"


# --- an approved proposal's DELETE -------------------------------------------------

_PROPOSAL_DELETE_THEN_DIE = """
    from datetime import UTC, datetime
    from memfw.core.repository import Repository
    repo = Repository(sys.argv[1], clock=lambda: datetime(2026, 2, 3, tzinfo=UTC))
    # The DELETE event is committed; nothing after it (erasure, cascade) has run.
    repo._preserve_shared_body_before_erasure = lambda memory_id: os._exit(9)
    repo.apply_proposal(sys.argv[2], payload={
        "memory_id": sys.argv[3], "operation": "delete", "changes": {}
    })
"""


def _count(path: Path, memory_id: str) -> int:
    with closing(sqlite3.connect(path)) as connection, connection:
        row = connection.execute(
            "SELECT COUNT(*) FROM related_items WHERE id = ?", (memory_id,)
        ).fetchone()
    return int(row[0])


def test_interrupted_proposal_delete_is_reconciled_and_leaves_no_residue(
    tmp_path: Path, home: Path
) -> None:
    repository = _vault(tmp_path)
    repository.add("Target", "target body zebrafinquokka", memory_id="target")
    repository.add("Other", "other body", memory_id="other")
    related = repository.root / cascade.RELATED_DEFAULT
    RelatedIndex(related).rebuild_memory(repository)
    assert _count(related, "target") == 1
    # A quarantined copy and a history copy of the target, to be erased with it.
    repository.update("target", body="target body edited zebrafinquokka")
    quarantine = repository.root / ".quarantine"
    quarantine.mkdir()
    (quarantine / f"target-{'3' * 64}.md").write_bytes(b"old invalid bytes")
    proposal = repository.record_proposal(
        memory_id="target",
        operation="delete",
        changes={},
        rationale="obsolete",
        agent_id="writer",
        signature="opaque",
    )
    payload = {"memory_id": "target", "operation": "delete", "changes": {}}
    digest = _sha(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    )
    repository.capture_event(
        EventKind.HUMAN_DECISION,
        actor="human",
        details={
            "memory_id": "target",
            "proposal_id": proposal.event_id,
            "decision": "approve",
            "target_hash": digest,
        },
    )

    _crash(home, _PROPOSAL_DELETE_THEN_DIE, str(repository.root), proposal.event_id, "target")

    manifest = json.loads(repository.pending_path.read_text(encoding="utf-8"))
    assert manifest["operation"] == "apply_proposal"
    assert manifest["targets"] == ["target"]  # was [] : recovery had nothing to act on
    # ``events()`` refuses while a transaction is pending; read the committed log directly.
    logged = [json.loads(line) for line in repository.events_path.read_text().splitlines()]
    assert any(item["kind"] == EventKind.DELETE.value for item in logged)
    assert (repository.memories_dir / "target.md").exists()
    assert _count(related, "target") == 1

    repository.recover_pending()

    assert not repository.pending_path.exists()
    assert not (repository.memories_dir / "target.md").exists()
    assert not (repository.history_dir / "target").exists()
    assert not list(quarantine.glob("target-*.md"))
    assert _count(related, "target") == 0
    assert _count(related, "other") == 1
    assert projection_residue(repository.root, "target", home=home)["clean"] is True
    assert (repository.memories_dir / "other.md").exists()
    assert [i for i in repository.fsck() if i["memory_id"] == "target"] == []


def test_interrupted_proposal_delete_clears_dangling_superseded_by(
    tmp_path: Path, home: Path
) -> None:
    """Recovery replays the rest of a real ``delete``: no ``superseded_by`` is left dangling."""

    repository = _vault(tmp_path)
    repository.add("Old", "old body", memory_id="old")
    repository.supersede("old", "New", "new body", memory_id_new="target")
    assert repository.get("old").superseded_by == "target"
    proposal = repository.record_proposal(
        memory_id="target",
        operation="delete",
        changes={},
        rationale="obsolete",
        agent_id="writer",
        signature="opaque",
    )
    payload = {"memory_id": "target", "operation": "delete", "changes": {}}
    digest = _sha(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    )
    repository.capture_event(
        EventKind.HUMAN_DECISION,
        actor="human",
        details={
            "memory_id": "target",
            "proposal_id": proposal.event_id,
            "decision": "approve",
            "target_hash": digest,
        },
    )

    _crash(home, _PROPOSAL_DELETE_THEN_DIE, str(repository.root), proposal.event_id, "target")
    assert "superseded_by: target" in (repository.memories_dir / "old.md").read_text()

    repository.recover_pending()

    assert not repository.pending_path.exists()
    assert not (repository.memories_dir / "target.md").exists()
    assert repository.get("old").superseded_by is None
    last = [e for e in repository.events() if e.memory_id == "old"][-1]
    assert last.kind == EventKind.UPDATE
    assert not [i for i in repository.fsck() if i["kind"] == "dangling_superseded_by"]


@pytest.mark.parametrize("claims", ["partial", ["partial", 7], {"partial": "x"}, 5])
def test_malformed_claims_in_manifest_are_an_invalid_manifest(
    tmp_path: Path, home: Path, claims: object
) -> None:
    repository = _vault(tmp_path)
    _crash(home, _ADD_THEN_DIE, str(repository.root), "partial")
    manifest = json.loads(repository.pending_path.read_text(encoding="utf-8"))
    manifest["claims"] = claims
    repository.pending_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(IntegrityError, match="Pending transaction manifest is invalid"):
        repository.recover_pending()

    # Nothing was erased on a manifest that cannot be trusted.
    assert repository.pending_path.exists()
    assert (repository.memories_dir / "partial.md").exists()


def test_recovery_keeps_external_replacement_of_claimed_path(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    _crash(home, _ADD_THEN_DIE, str(repository.root), "partial")
    replacement = _external_memory(tmp_path, "partial")
    path = repository.memories_dir / "partial.md"
    path.write_bytes(replacement)
    history = repository.history_dir / "partial" / "external.txt"
    history.write_bytes(b"unrelated")

    repository.recover_pending()

    assert path.exists(), "recovery removed an external replacement of a claimed file"
    assert path.read_bytes() == replacement
    assert history.read_bytes() == b"unrelated"


def test_fsck_can_run_again_after_quarantining_reserved_id(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    (repository.memories_dir / "bodies.md").write_bytes(b"external")
    repository.fsck()
    assert repository.fsck() == []


def test_fsck_recovery_skips_reserved_id(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    (repository.memories_dir / "Bodies.md").write_bytes(b"external")
    _crash(home, _FSCK_THEN_DIE, str(repository.root))

    repository.recover_pending()

    assert not repository.pending_path.exists()
    assert (repository.root / ".quarantine" / f"Bodies-{_sha(b'external')}.md").exists()


def test_external_delete_does_not_authorize_unlink_of_returned_bytes(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    repository.add("Original", "body", memory_id="returned")
    path = repository.memories_dir / "returned.md"
    raw = path.read_bytes()
    path.unlink()
    assert repository.fsck()[0]["kind"] == "external_delete_registered"
    path.write_bytes(raw)
    repository.pending_path.write_text(
        json.dumps({"operation": "fsck", "targets": ["returned"]}), encoding="utf-8"
    )

    repository.recover_pending()

    assert path.read_bytes() == raw


@pytest.mark.parametrize("replace", [False, True])
def test_card_rollback_only_removes_the_claimed_bytes(
    tmp_path: Path, home: Path, replace: bool
) -> None:
    repository = _vault(tmp_path)
    repository.add("Source", "body", memory_id="source")
    _crash(
        home,
        """
        from memfw.core.repository import Repository
        repo = Repository(sys.argv[1])
        repo._append_event = lambda *a, **k: os._exit(9)
        repo.create_knowledge_card("card", "insight", "statement", ["source"])
        """,
        str(repository.root),
    )
    path = repository.root / "knowledge" / "cards" / "card.md"
    assert path.is_file()
    if replace:
        path.write_bytes(b"external card")

    repository.recover_pending()

    if replace:
        assert path.read_bytes() == b"external card"
    else:
        assert not path.exists()


def test_post_recovery_cleanup_failure_preserves_pending_manifest(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If post-recovery ``_clear_superseded_by_refs`` fails mid-transaction,
    ``_recovering`` is already False so ``validate_knowledge_cards`` must not
    clobber the new ``.pending.json`` and recovery must raise loudly."""

    repository = _vault(tmp_path)
    repository.add("Old", "old body", memory_id="old-mem")
    repository.add("New", "new body", memory_id="new-mem")
    repository.update("old-mem", superseded_by="new-mem")
    proposal = repository.record_proposal(
        memory_id="new-mem",
        operation="delete",
        changes={},
        rationale="obsolete",
        agent_id="writer",
        signature="opaque",
    )
    payload = {"memory_id": "new-mem", "operation": "delete", "changes": {}}
    digest = _sha(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    )
    repository.capture_event(
        EventKind.HUMAN_DECISION,
        actor="human",
        details={
            "memory_id": "new-mem",
            "proposal_id": proposal.event_id,
            "decision": "approve",
            "target_hash": digest,
        },
    )
    _crash(home, _PROPOSAL_DELETE_THEN_DIE, str(repository.root), proposal.event_id, "new-mem")

    real_append = repository._append_event

    def fail_on_update(kind: object, *args: object, **kwargs: object) -> object:
        if getattr(kind, "value", str(kind)) == "update":
            raise RuntimeError("injected mid-cleanup failure")
        return real_append(kind, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(repository, "_append_event", fail_on_update)

    with pytest.raises(IntegrityError, match="pending transaction"):
        repository.recover_pending()
    assert repository.pending_path.exists()
    # Recovering the preserved pending manifest restores consistency cleanly.
    monkeypatch.setattr(repository, "_append_event", real_append)
    repository.recover_pending()
    assert not repository.pending_path.exists()
