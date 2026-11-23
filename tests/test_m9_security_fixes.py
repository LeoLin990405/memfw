"""TDD security regression tests for M9 write-gate wiring & batch review fixes (rev 23)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

import memfw.meta.review_batch as review_batch_mod
from memfw.capture import CaptureSession, TimedSignal
from memfw.cli import app
from memfw.core.repository import Repository
from memfw.dream.model import Candidate as DreamCandidate
from memfw.dream.skills.run import SkillCandidate
from memfw.dream.skills.run import stage_candidate as stage_skill_candidate
from memfw.dream.stage import DreamExistsError
from memfw.dream.stage import stage as stage_dream
from memfw.meta import (
    MetaWriteGateHook,
    QuotaConfig,
    SourceContext,
    WriteGate,
    batch_review_candidates,
    resolve_write_gate_mode,
)
from memfw.okf import export_okf
from memfw.okf.importer import OkfImportError, import_okf
from memfw.ports.reference import JsonIngestor, MarkdownIngestor
from memfw.ports.staging import StagingError as PortsStagingError
from memfw.ports.staging import stage_candidates
from memfw.ports.types import IngestItem
from memfw.ports.write_gate import WriteGateOutcome, WriteGateRejectedError
from memfw.runtime.memories import stage_remember

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def _init_vault(root: Path, *, mode_in_yaml: str | None = None) -> Repository:
    repo = Repository(root)
    repo.init()
    if mode_in_yaml is not None:
        cfg = yaml.safe_load(repo.config_path.read_text(encoding="utf-8")) or {}
        cfg["runtime"] = {"write_gate": {"mode": mode_in_yaml}}
        repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return repo


def _setup_ssh_reviewer(
    tmp_path: Path, repo: Repository, *, principal: str = "operator-leo"
) -> tuple[Path, Path]:
    """Create an ephemeral Ed25519 keypair + configure runtime.review.allowed_signers."""
    ssh_keygen = shutil.which("ssh-keygen")
    assert ssh_keygen is not None, "ssh-keygen required for signature tests"
    priv_key = tmp_path / "reviewer_ed25519"
    subprocess.run(
        [ssh_keygen, "-q", "-t", "ed25519", "-N", "", "-C", principal, "-f", str(priv_key)],
        check=True,
    )
    pub_key = priv_key.with_suffix(".pub").read_text(encoding="utf-8").strip()
    allowed_signers = tmp_path / "allowed_signers"
    allowed_signers.write_text(f"{principal} {pub_key}\n", encoding="utf-8")
    cfg = yaml.safe_load(repo.config_path.read_text(encoding="utf-8")) or {}
    cfg.setdefault("runtime", {})["review"] = {"allowed_signers": str(allowed_signers)}
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return priv_key, allowed_signers


def _sign_ticket(
    tmp_path: Path, priv_key: Path, ticket_bytes: bytes, *, name: str = "ticket"
) -> Path:
    ssh_keygen = shutil.which("ssh-keygen")
    assert ssh_keygen is not None
    payload_path = tmp_path / f"{name}.json"
    payload_path.write_bytes(ticket_bytes)
    subprocess.run(
        [
            ssh_keygen,
            "-q",
            "-Y",
            "sign",
            "-f",
            str(priv_key),
            "-n",
            "memfw-candidate-review",
            str(payload_path),
        ],
        check=True,
    )
    return Path(f"{payload_path}.sig")


# ---------------------------------------------------------------------------
# Important #1: candidate-apply must refuse rejected / quarantined / unreviewed
# ---------------------------------------------------------------------------


def test_p2_p3_candidate_apply_refuses_rejected_quarantined_and_tampered_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault")
    runner = CliRunner()

    # 1. Stage a candidate under off mode, then reject it via batch_review_candidates.
    staged = stage_remember(
        repo.root,
        repo,
        "synthetic rejected fact body",
        "Rejected thing",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
    )
    cid = Path(staged["staged_candidate"]).stem
    human_ctx = SourceContext(actor="human", human_decision=True, source_app="cli")
    rej = batch_review_candidates(
        repo.root,
        action="reject",
        context=human_ctx,
        decision_id="dec-rej-1",
        reviewer="operator-leo",
        candidate_ids=[cid],
    )
    rejected_file = repo.root / rej["processed"][0]["dest_path"]
    assert rejected_file.is_file()

    # p2: candidate-apply on _candidates/rejected/... MUST FAIL in both --dry-run and --apply
    for flag in ("--dry-run", "--apply"):
        res_rej = runner.invoke(
            app, ["candidate-apply", str(rejected_file), "-r", str(repo.root), flag]
        )
        assert res_rej.exit_code != 0
        assert repo.list() == []

    # Even copying the rejected file out of rejected/ into remember/ MUST still be blocked!
    copied_back = repo.root / "_candidates" / "remember" / rejected_file.name
    shutil.copy2(rejected_file, copied_back)
    res_copy = runner.invoke(
        app, ["candidate-apply", str(copied_back), "-r", str(repo.root), "--apply"]
    )
    assert res_copy.exit_code != 0
    assert repo.list() == []

    # 2. p3: Quarantine candidate under enforce MUST NOT apply!
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "enforce")
    monkeypatch.delenv("FLEET_MEMORY_APP", raising=False)
    monkeypatch.delenv("MEMFW_APP", raising=False)
    q_res = stage_remember(
        repo.root,
        repo,
        "synthetic quarantined body",
        "Quarantined thing",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
    )
    assert q_res["quarantined"] is True
    q_file = repo.root / q_res["staged_candidate"]
    res_q = runner.invoke(app, ["candidate-apply", str(q_file), "-r", str(repo.root), "--apply"])
    assert res_q.exit_code != 0
    assert repo.list() == []

    # Copying quarantined file into _candidates/approved/remember/ without audit MUST fail!
    forged_approved = repo.root / "_candidates" / "approved" / "remember" / q_file.name
    forged_approved.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(q_file, forged_approved)
    res_forged_q = runner.invoke(
        app, ["candidate-apply", str(forged_approved), "-r", str(repo.root), "--apply"]
    )
    assert res_forged_q.exit_code != 0
    assert repo.list() == []

    # 3. Unreviewed candidate in _candidates/remember/ under enforce MUST FAIL!
    monkeypatch.delenv("MEMFW_WRITE_GATE_MODE", raising=False)
    unrev = stage_remember(
        repo.root,
        repo,
        "synthetic unreviewed body",
        "Unreviewed thing",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
    )
    unrev_file = repo.root / unrev["staged_candidate"]
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "enforce")
    res_unrev = runner.invoke(
        app, ["candidate-apply", str(unrev_file), "-r", str(repo.root), "--apply"]
    )
    assert res_unrev.exit_code != 0
    assert repo.list() == []

    # 4. File placed directly in _candidates/approved/ without review-audit entry fails even off!
    monkeypatch.delenv("MEMFW_WRITE_GATE_MODE", raising=False)
    fake_approved = repo.root / "_candidates" / "approved" / "remember" / "forged.md"
    shutil.copy2(unrev_file, fake_approved)
    res_no_audit = runner.invoke(
        app, ["candidate-apply", str(fake_approved), "-r", str(repo.root), "--apply"]
    )
    assert res_no_audit.exit_code != 0
    assert repo.list() == []

    # 5. Properly approved candidate succeeds under enforce, unless body tampered after approval!
    app_res = batch_review_candidates(
        repo.root,
        action="approve",
        context=human_ctx,
        decision_id="dec-ok-1",
        reviewer="operator-leo",
        candidate_ids=[Path(unrev["staged_candidate"]).stem],
    )
    approved_file = repo.root / app_res["processed"][0]["dest_path"]
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "enforce")
    # Tamper body so actual body hash no longer matches audit content_hash
    tampered_text = approved_file.read_text(encoding="utf-8").replace(
        "synthetic unreviewed body", "tampered body"
    )
    fake_approved2 = repo.root / "_candidates" / "approved" / "remember" / "tampered-copy.md"
    fake_approved2.write_text(tampered_text, encoding="utf-8")
    res_tampered = runner.invoke(
        app, ["candidate-apply", str(fake_approved2), "-r", str(repo.root), "--apply"]
    )
    assert res_tampered.exit_code != 0

    res_ok = runner.invoke(
        app, ["candidate-apply", str(approved_file), "-r", str(repo.root), "--apply"]
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert [doc.title for doc in repo.list()] == ["Unreviewed thing"]


# ---------------------------------------------------------------------------
# Important #2: agent cannot spoof human reviewer via unset env + --confirm-human
# ---------------------------------------------------------------------------


def test_p2_candidates_review_blocks_spoofed_confirm_human_and_accepts_signed_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault")
    staged = stage_remember(
        repo.root,
        repo,
        "synthetic body for human identity test",
        "Human Identity Test",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
    )
    cid = Path(staged["staged_candidate"]).stem
    runner = CliRunner()

    # Bypass 1 (exact Claude p2 repro): unset actor vars + arbitrary --reviewer + --confirm-human
    monkeypatch.delenv("MEMFW_ACTOR", raising=False)
    monkeypatch.delenv("FLEET_MEMORY_ACTOR", raising=False)
    monkeypatch.delenv("MEMFW_APP", raising=False)
    monkeypatch.delenv("FLEET_MEMORY_APP", raising=False)
    res_spoof = runner.invoke(
        app,
        [
            "candidates-review",
            "-r",
            str(repo.root),
            "--action",
            "reject",
            "--category",
            "remember",
            "--decision-id",
            "dec-spoof-1",
            "--reviewer",
            "operator-leo",
            "--confirm-human",
        ],
    )
    assert res_spoof.exit_code == 2
    assert not (repo.root / "_candidates" / "rejected").exists()

    # Bypass 2: even with MEMFW_ACTOR=human, non-interactive CLI without signature fails closed
    monkeypatch.setenv("MEMFW_ACTOR", "human")
    res_env_only = runner.invoke(
        app,
        [
            "candidates-review",
            "-r",
            str(repo.root),
            "--action",
            "approve",
            "--candidate-id",
            cid,
            "--decision-id",
            "dec-spoof-2",
            "--reviewer",
            "operator-leo",
            "--confirm-human",
        ],
    )
    assert res_env_only.exit_code == 2
    assert not (repo.root / "_candidates" / "approved").exists()

    # Configure allowed_signers in vault.yaml
    priv_key, _allowed = _setup_ssh_reviewer(tmp_path, repo, principal="operator-leo")
    prep_reject = runner.invoke(
        app,
        [
            "candidates-review",
            "-r",
            str(repo.root),
            "--action",
            "prepare-ticket",
            "--target-action",
            "approve",
            "--decision-id",
            "dec-signed-1",
            "--reviewer",
            "operator-leo",
            "--candidate-id",
            cid,
        ],
    )
    assert prep_reject.exit_code == 0, prep_reject.output
    sig_file = _sign_ticket(tmp_path, priv_key, prep_reject.stdout.encode("utf-8"))

    # Agent env (MEMFW_APP=claude) MUST still be blocked even with a valid signature!
    monkeypatch.setenv("MEMFW_APP", "claude")
    blocked_agent = runner.invoke(
        app,
        [
            "candidates-review",
            "-r",
            str(repo.root),
            "--action",
            "approve",
            "--candidate-id",
            cid,
            "--decision-id",
            "dec-signed-1",
            "--reviewer",
            "operator-leo",
            "--confirm-human",
            "--approval-sig",
            str(sig_file),
        ],
    )
    assert blocked_agent.exit_code == 2
    monkeypatch.delenv("MEMFW_APP", raising=False)

    # Wrong reviewer principal MUST fail signature verification
    bad_principal = runner.invoke(
        app,
        [
            "candidates-review",
            "-r",
            str(repo.root),
            "--action",
            "approve",
            "--candidate-id",
            cid,
            "--decision-id",
            "dec-signed-1",
            "--reviewer",
            "attacker",
            "--confirm-human",
            "--approval-sig",
            str(sig_file),
        ],
    )
    assert bad_principal.exit_code == 2

    # Valid human signature succeeds
    monkeypatch.delenv("MEMFW_ACTOR", raising=False)
    ok_res = runner.invoke(
        app,
        [
            "candidates-review",
            "-r",
            str(repo.root),
            "--action",
            "approve",
            "--candidate-id",
            cid,
            "--decision-id",
            "dec-signed-1",
            "--reviewer",
            "operator-leo",
            "--confirm-human",
            "--approval-sig",
            str(sig_file),
        ],
    )
    assert ok_res.exit_code == 0, ok_res.output
    payload = json.loads(ok_res.output)
    assert payload["count"] == 1
    assert payload["processed"][0]["proof_kind"] == "ssh-sig"
    assert (repo.root / payload["processed"][0]["dest_path"]).is_file()

    # Replaying the exact same decision_id/signature fails closed
    replay_res = runner.invoke(
        app,
        [
            "candidates-review",
            "-r",
            str(repo.root),
            "--action",
            "approve",
            "--category",
            "remember",
            "--decision-id",
            "dec-signed-1",
            "--reviewer",
            "operator-leo",
            "--confirm-human",
            "--approval-sig",
            str(sig_file),
        ],
    )
    assert replay_res.exit_code == 2


# ---------------------------------------------------------------------------
# Important #3: CaptureSession must honor quarantine outcome under enforce
# ---------------------------------------------------------------------------


def test_p1_capture_session_honors_quarantine_and_does_not_stage_normal_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("FLEET_MEMORY_APP", raising=False)
    monkeypatch.delenv("MEMFW_APP", raising=False)
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "enforce")

    repo = _init_vault(tmp_path / "vault")
    hook = MetaWriteGateHook(repo.root)
    session = CaptureSession(
        repository=repo, session_id="cap1", load_staged=False, write_gate_hook=hook
    )
    session.feed(
        TimedSignal(
            timestamp=datetime.now(UTC),
            source="model",
            action="content",
            intensity=0.95,
            text="hello world capture text",
        )
    )
    assert session.items() == []
    assert not (repo.root / ".staging" / "capture-candidates.jsonl").exists()
    quarantined_files = list((repo.root / "_candidates" / "quarantine").rglob("*.md"))
    assert len(quarantined_files) == 1


# ---------------------------------------------------------------------------
# Important #4: record-proposal uses server SourceContext & honors quarantine
# ---------------------------------------------------------------------------


def test_p4_record_proposal_uses_server_identity_and_honors_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "enforce")
    monkeypatch.delenv("FLEET_MEMORY_APP", raising=False)
    monkeypatch.delenv("MEMFW_APP", raising=False)

    repo = _init_vault(tmp_path / "vault")
    mem = repo.add(title="Existing", body="Body text for test.", tags=["t"], source="manual")
    events_before = len(repo.events())

    # Server env has unknown app -> MUST quarantine and NOT append proposal event,
    # even when attacker claims --agent-id claude!
    res = CliRunner().invoke(
        app,
        [
            "record-proposal",
            mem.id,
            "--operation",
            "update",
            "--rationale",
            "Tighten details",
            "--payload",
            json.dumps({"memory_id": mem.id, "operation": "update", "changes": {"title": "New"}}),
            "--agent-id",
            "claude",
            "--signature",
            "sig-1",
            "-r",
            str(repo.root),
        ],
    )
    assert res.exit_code == 0, res.output
    out = json.loads(res.output)
    assert out["quarantined"] is True
    assert out["authority"] is False
    assert str(out["staged_candidate"]).startswith("_candidates/quarantine/")
    assert (repo.root / out["staged_candidate"]).is_file()
    assert len(Repository(repo.root).events()) == events_before


# ---------------------------------------------------------------------------
# Important #5: JsonIngestor, MarkdownIngestor, dream.skills bypass write gate
# ---------------------------------------------------------------------------


def test_p5_ingestors_and_dream_skills_enforce_write_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "enforce")
    monkeypatch.setenv("MEMFW_APP", "claude")

    repo = _init_vault(tmp_path / "vault")
    fake_tok = "ghp_" + "A" * 36
    item = IngestItem(external_ref="msg:1", title="t", body=f"token {fake_tok}", metadata={})

    for ingestor in (JsonIngestor(), MarkdownIngestor()):
        with pytest.raises(WriteGateRejectedError):
            ingestor.stage(repo.root, [item], proposal_id="p1", source="src:x")

    json_dir = repo.root / "_candidates" / "json"
    md_dir = repo.root / "_candidates" / "markdown"
    assert not list(json_dir.glob("*")) if json_dir.exists() else True
    assert not list(md_dir.glob("*")) if md_dir.exists() else True

    # dream.skills stage_candidate also must enforce write gate!
    bad_skill = SkillCandidate(
        candidate_id="skill-secret-1",
        procedure_key="proc-1",
        confidence=0.9,
        skill_md=f"---\nname: bad\n---\n\ntoken {fake_tok}\n",
        evidence={"sessions": ["s1", "s2", "s3"]},
        record={"candidate_id": "skill-secret-1", "status": "proposed", "approved": False},
    )
    with pytest.raises(WriteGateRejectedError):
        stage_skill_candidate(repo.root, bad_skill)
    assert not (repo.root / "_candidates" / "skills" / "skill-secret-1").exists()

    # Unknown server app triggers quarantine in dream.skills instead of staging under skills/
    monkeypatch.delenv("MEMFW_APP", raising=False)
    monkeypatch.delenv("FLEET_MEMORY_APP", raising=False)
    clean_skill = SkillCandidate(
        candidate_id="skill-clean-q",
        procedure_key="proc-2",
        confidence=0.9,
        skill_md="---\nname: clean\n---\n\nRun pytest cleanly.\n",
        evidence={"sessions": ["s1", "s2", "s3"]},
        record={"candidate_id": "skill-clean-q", "status": "proposed", "approved": False},
    )
    status, staged_ref = stage_skill_candidate(repo.root, clean_skill)
    assert status == "quarantined"
    assert staged_ref.startswith("_candidates/quarantine/")
    assert not (repo.root / "_candidates" / "skills" / "skill-clean-q").exists()


# ---------------------------------------------------------------------------
# Important #6: env / arg can only TIGHTEN write gate mode, never weaken
# ---------------------------------------------------------------------------


def test_p6_resolve_write_gate_mode_tighten_only(tmp_path: Path) -> None:
    repo = _init_vault(tmp_path / "vault", mode_in_yaml="enforce")
    assert resolve_write_gate_mode(repo.root, environ={}) == "enforce"
    assert resolve_write_gate_mode(repo.root, environ={"MEMFW_WRITE_GATE_MODE": "off"}) == "enforce"
    assert (
        resolve_write_gate_mode(repo.root, environ={"MEMFW_WRITE_GATE_MODE": "shadow"}) == "enforce"
    )
    assert (
        resolve_write_gate_mode(
            repo.root, mode="off", environ={"MEMFW_WRITE_GATE_MODE": "off"}
        )
        == "enforce"
    )

    repo_shadow = _init_vault(tmp_path / "vault-shadow", mode_in_yaml="shadow")
    assert (
        resolve_write_gate_mode(repo_shadow.root, environ={"MEMFW_WRITE_GATE_MODE": "off"})
        == "shadow"
    )
    assert (
        resolve_write_gate_mode(repo_shadow.root, environ={"MEMFW_WRITE_GATE_MODE": "enforce"})
        == "enforce"
    )

    with pytest.raises(ValueError):
        resolve_write_gate_mode(repo.root, environ={"MEMFW_WRITE_GATE_MODE": "strict"})
    with pytest.raises(ValueError):
        resolve_write_gate_mode(
            repo.root, mode="strict", environ={"MEMFW_WRITE_GATE_MODE": "enforce"}
        )


# ---------------------------------------------------------------------------
# Nit #7 & Nit #8: audit-before-move & dir_fd _trash rollback
# ---------------------------------------------------------------------------


def test_nit7_audit_written_before_move(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_vault(tmp_path / "vault")
    staged = stage_remember(
        repo.root,
        repo,
        "audit order check body",
        "Audit Order",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
    )
    cid = Path(staged["staged_candidate"]).stem
    audit_path = repo.root / "_candidates" / "review-audit.jsonl"

    seen_audit_before_move: list[bool] = []
    orig_move = review_batch_mod._atomic_move_candidate

    def _spy_move(vault_root: Path, src_parts: tuple[str, ...], dst_parts: tuple[str, ...]) -> None:
        seen_audit_before_move.append(
            audit_path.is_file() and cid in audit_path.read_text(encoding="utf-8")
        )
        orig_move(vault_root, src_parts, dst_parts)

    monkeypatch.setattr(review_batch_mod, "_atomic_move_candidate", _spy_move)
    human_ctx = SourceContext(actor="human", human_decision=True, source_app="cli")
    res = batch_review_candidates(
        repo.root,
        action="approve",
        context=human_ctx,
        decision_id="dec-order-1",
        reviewer="operator-leo",
        candidate_ids=[cid],
    )
    assert res["count"] == 1
    assert seen_audit_before_move == [True]


def test_nit8_rollback_moves_quarantined_files_to_trash_via_dir_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault")
    quota_hook = MetaWriteGateHook(
        repo.root,
        mode="enforce",
        gate=WriteGate(quota=QuotaConfig(session_limit=10, daily_app_limit=10)),
        context=SourceContext(actor="agent", source_app="unknown"),
        now=NOW,
    )

    # 1. Dream stage rollback moves quarantined files into _candidates/_trash/
    dream_items = [
        DreamCandidate(
            operation="curate",
            action="mark-stale",
            memory_ids=["m1"],
            reason="quarantine then fail on collision",
            oid="mem-a",
        )
    ]
    stage_dream(
        repo.root,
        "dream-dup",
        [],
        {"status": "seed"},
        created_at="2026-11-22T12:00:00Z",
    )
    # Fail mid-flight inside dream/stage after creating quarantine file
    import memfw.dream.stage as dream_stage_mod

    orig_rename = os.rename

    def _fail_once(src: str, dst: str, **kwargs: Any) -> None:
        raise OSError("simulated failure after quarantine")

    monkeypatch.setattr(dream_stage_mod.os, "rename", _fail_once)
    with pytest.raises(DreamExistsError):
        stage_dream(
            repo.root,
            "dream-rollback-1",
            dream_items,
            {"status": "run"},
            created_at="2026-11-22T12:00:00Z",
            write_gate_hook=quota_hook,
        )
    monkeypatch.setattr(dream_stage_mod.os, "rename", orig_rename)
    trash_files = list((repo.root / "_candidates" / "_trash").glob("*.md"))
    assert len(trash_files) >= 1
    assert not list((repo.root / "_candidates" / "quarantine").rglob("*.md"))

    # 2. ports/staging.py rollback
    conflict_dir = repo.root / "_candidates" / "json"
    conflict_dir.mkdir(parents=True, exist_ok=True)
    # Pre-plant conflicting candidate digest for second item so first item's quarantine rolls back
    bad_item = IngestItem(external_ref="ref:2", title="T2", body="other", metadata={})
    from memfw.ports.staging import candidate_id as ports_cand_id

    bad_id = ports_cand_id("json", "src:x", bad_item)
    (conflict_dir / f"{bad_id}.json").write_text(
        json.dumps({"content_sha256": "different"}), encoding="utf-8"
    )
    first_item = IngestItem(external_ref="ref:1", title="T1", body="first", metadata={})
    # Custom hook quarantines only first_item, passes second_item
    class _SelectiveQHook:
        mode = "enforce"

        def check_write(self, vault: Path | str, **kwargs: Any) -> WriteGateOutcome:
            if kwargs.get("title") == "T1" and kwargs.get("stage_on_quarantine"):
                return quota_hook.check_write(vault, **kwargs)
            return WriteGateOutcome(mode="enforce", allowed=True)

    trash_before = len(list((repo.root / "_candidates" / "_trash").glob("*")))
    with pytest.raises(PortsStagingError):
        stage_candidates(
            repo.root,
            "json",
            [first_item, bad_item],
            proposal_id="p-roll",
            source="src:x",
            write_gate_hook=_SelectiveQHook(),  # type: ignore[arg-type]
        )
    assert len(list((repo.root / "_candidates" / "_trash").glob("*"))) > trash_before
    assert not list((repo.root / "_candidates" / "quarantine").rglob("*.md"))

    # 3. okf/importer.py rollback
    src = _init_vault(tmp_path / "src-okf")
    src.add(title="C1", body="Clean first concept.", tags=["t"], source="manual")
    src.add(title="C2", body="Second concept collision.", tags=["t"], source="manual")
    bundle = tmp_path / "bundle-okf"
    export_okf(src.root, bundle)
    target_okf = _init_vault(tmp_path / "target-okf")
    import memfw.okf.importer as okf_imp_mod

    def _fail_second_pub(
        vault_root: Path, filename: str, doc: str, *, created: list[Any]
    ) -> None:
        raise OSError("simulated publish fail")

    class _FirstQHook:
        mode = "enforce"

        def check_write(self, vault: Path | str, **kwargs: Any) -> WriteGateOutcome:
            if kwargs.get("title") == "C1" and kwargs.get("stage_on_quarantine"):
                return quota_hook.check_write(vault, **kwargs)
            return WriteGateOutcome(mode="enforce", allowed=True)

    monkeypatch.setattr(okf_imp_mod, "publish_candidate", _fail_second_pub)
    with pytest.raises(OkfImportError):
        import_okf(bundle, target_okf.root, dry_run=False, write_gate_hook=_FirstQHook())  # type: ignore[arg-type]
    assert list((target_okf.root / "_candidates" / "_trash").glob("*.md"))
    assert not list((target_okf.root / "_candidates" / "quarantine").rglob("*.md"))
