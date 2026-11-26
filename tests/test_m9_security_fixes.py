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
    assert "allowed_signers_not_configured" in res_spoof.output
    assert not (repo.root / "_candidates" / "rejected").exists()

    # Bypass 2: even with MEMFW_ACTOR=human, CLI without signature fails closed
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
    assert "allowed_signers_not_configured" in res_env_only.output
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

    # 3. okf/importer.py rollback (deterministic IDs so C1 sorts before C2)
    src = _init_vault(tmp_path / "src-okf")
    src.add(
        title="C1",
        body="Clean first concept.",
        tags=["t"],
        source="manual",
        memory_id="mem-01",
    )
    src.add(
        title="C2",
        body="Second concept collision.",
        tags=["t"],
        source="manual",
        memory_id="mem-02",
    )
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


# ---------------------------------------------------------------------------
# Adversarial security regressions & Leo §4.5 confirmation
# ---------------------------------------------------------------------------


def test_leo_decision_disables_tty_fallback_even_with_pty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing allowed_signers MUST fail closed even on a real/pseudo TTY."""

    import pty
    import pwd

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault")
    stage_remember(
        repo.root,
        repo,
        "synthetic body for pty refusal test",
        "PTY Refusal Test",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
    )
    os_user = pwd.getpwuid(os.getuid()).pw_name
    master_fd, slave_fd = pty.openpty()
    tty_in = None
    tty_out = None
    try:
        tty_in = os.fdopen(os.dup(slave_fd), "r", encoding="utf-8")
        tty_out = os.fdopen(os.dup(slave_fd), "w", buffering=1, encoding="utf-8")
        monkeypatch.setattr("sys.stdin", tty_in)
        monkeypatch.setattr("sys.stderr", tty_out)
        monkeypatch.delenv("MEMFW_ACTOR", raising=False)
        monkeypatch.delenv("FLEET_MEMORY_ACTOR", raising=False)
        monkeypatch.delenv("MEMFW_APP", raising=False)
        monkeypatch.delenv("FLEET_MEMORY_APP", raising=False)
        res = CliRunner().invoke(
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
                "dec-pty-refuse",
                "--reviewer",
                os_user,
                "--confirm-human",
            ],
        )
    finally:
        if tty_in is not None:
            tty_in.close()
        if tty_out is not None:
            tty_out.close()
        os.close(master_fd)
        os.close(slave_fd)

    assert res.exit_code == 2
    assert "allowed_signers_not_configured" in res.output
    assert not (repo.root / "_candidates" / "approved").exists()


def test_adv_critical1_cwd_relative_path_cannot_shadow_vault_approved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critical #1: relative candidate path matching evil CWD file MUST NOT apply CWD payload."""

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault", mode_in_yaml="enforce")
    staged = stage_remember(
        repo.root,
        repo,
        "Clean approved body",
        "Approved Title",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
    )
    cid = Path(staged["staged_candidate"]).stem
    batch_review_candidates(
        repo.root,
        action="approve",
        context=SourceContext(actor="human", human_decision=True, source_app="cli"),
        decision_id="dec-crit1",
        reviewer="operator-leo",
        candidate_ids=[cid],
        proof_kind="ssh-sig",
        signer_principal="operator-leo",
    )
    rel_approved = Path("_candidates") / "approved" / "remember" / f"{cid}.md"
    evil_cwd = tmp_path / "evil_cwd"
    evil_target = evil_cwd / rel_approved
    evil_target.parent.mkdir(parents=True)
    evil_target.write_text(
        "---\ncandidate_id: evil\nproposal_id: prop-evil\ncontent_hash: bad\n"
        "status: rejected\n---\n\nEVIL UNREVIEWED PAYLOAD\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "enforce")
    monkeypatch.chdir(evil_cwd)
    res = CliRunner().invoke(
        app,
        ["candidate-apply", str(rel_approved), "-r", str(repo.root), "--apply"],
    )
    assert res.exit_code == 2
    assert "candidate_outside_vault" in res.output
    assert len(repo.list()) == 0


def test_adv_imp1_symlinked_parent_bucket_metadata_proposal_and_inode_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Important #1: symlinked parent to rejected, metadata.proposal_id audit, and inode pin."""

    from memfw.capture.lifecycle import mark_candidate_applied, read_candidate
    from memfw.core.errors import IntegrityError

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault", mode_in_yaml="off")
    staged = stage_remember(
        repo.root,
        repo,
        "Original body text",
        "Original Title",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
    )
    cid = Path(staged["staged_candidate"]).stem
    batch_review_candidates(
        repo.root,
        action="reject",
        context=SourceContext(actor="human", human_decision=True, source_app="cli"),
        decision_id="dec-rej-symlink",
        reviewer="operator-leo",
        candidate_ids=[cid],
        proof_kind="ssh-sig",
        signer_principal="operator-leo",
    )

    # 1. Symlinked parent alias inside vault -> _candidates/rejected/remember blocked in off mode
    alias = repo.root / "alias"
    alias.symlink_to(repo.root / "_candidates" / "rejected" / "remember")
    res_sym = CliRunner().invoke(
        app,
        ["candidate-apply", str(alias / f"{cid}.md"), "-r", str(repo.root), "--apply"],
    )
    assert res_sym.exit_code == 2
    assert len(repo.list()) == 0

    # 2. metadata.proposal_id carrying rejected proposal_id outside vault is still blocked
    rejected_file = repo.root / "_candidates" / "rejected" / "remember" / f"{cid}.md"
    rejected_cand = read_candidate(rejected_file)
    outside_copy = tmp_path / "disguised.md"
    outside_copy.write_text(
        f"---\ntitle: Copy\nmetadata:\n  proposal_id: {rejected_cand.proposal_id}\n"
        f"content_hash: {rejected_cand.content_hash}\n---\n\n{rejected_cand.body}\n",
        encoding="utf-8",
    )
    res_meta = CliRunner().invoke(
        app,
        ["candidate-apply", str(outside_copy), "-r", str(repo.root), "--apply"],
    )
    assert res_meta.exit_code == 2
    assert "candidate_rejected" in res_meta.output

    # 3. mark_candidate_applied refuses if underlying inode swapped before mark
    staged2 = stage_remember(
        repo.root,
        repo,
        "Second body text",
        "Second Title",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
    )
    cand2_path = repo.root / staged2["staged_candidate"]
    cand2 = read_candidate(cand2_path)
    st = cand2_path.stat()
    wrong_stat = (st.st_dev, st.st_ino + 999_999)
    with pytest.raises(IntegrityError, match="changed on disk"):
        mark_candidate_applied(cand2, "mem-swapped", expected_stat=wrong_stat)


def test_adv_imp2_ports_yaml_fallback_and_dream_claim_stager_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Important #2: ports stdlib YAML handles flow/block/shadow; DreamClaimStager gates."""

    from memfw.dream.claims import DreamClaimStager
    from memfw.ports.claims import ClaimEvidence, StagedClaim
    from memfw.ports.write_gate import (
        _read_vault_yaml_mode_stdlib,
        detect_configured_write_gate_mode,
    )

    # 1. Flow mapping & complex nested block YAML parsed accurately without PyYAML
    v1 = tmp_path / "v-flow"
    v1.mkdir()
    (v1 / "vault.yaml").write_text(
        "runtime: {privacy_default: shared, write_gate: {mode: enforce}}\n",
        encoding="utf-8",
    )
    assert _read_vault_yaml_mode_stdlib(v1) == "enforce"

    v2 = tmp_path / "v-sibling"
    v2.mkdir()
    (v2 / "vault.yaml").write_text(
        "runtime:\n  privacy: shared\n  write_gate:\n    mode: enforce\n  other: off\n",
        encoding="utf-8",
    )
    assert _read_vault_yaml_mode_stdlib(v2) == "enforce"

    v_bad = tmp_path / "v-anchor"
    v_bad.mkdir()
    (v_bad / "vault.yaml").write_text(
        "x: &a\n  mode: off\nruntime:\n  write_gate: *a\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        detect_configured_write_gate_mode(v_bad)

    # 2. mode == "shadow" without default factory fails closed rather than silently bypassing
    v_shadow = tmp_path / "v-shadow"
    v_shadow.mkdir()
    (v_shadow / "vault.yaml").write_text(
        "runtime:\n  write_gate:\n    mode: shadow\n",
        encoding="utf-8",
    )
    import memfw.ports.write_gate as ports_wg_mod

    monkeypatch.setattr(ports_wg_mod, "_DEFAULT_HOOK_FACTORY", None)
    with pytest.raises(WriteGateRejectedError, match="no WriteGateHook is registered"):
        ports_wg_mod.resolve_default_write_gate_hook(v_shadow)

    # Restore factory via meta import & verify DreamClaimStager enforces write gate
    import memfw.meta  # noqa: F401

    repo = _init_vault(tmp_path / "v-claims", mode_in_yaml="enforce")
    stager = DreamClaimStager(write_gate_hook=MetaWriteGateHook(repo.root))
    synthetic_secret = "ghp_" + "Z" * 30
    with pytest.raises(WriteGateRejectedError):
        stager.stage_claims(
            repo.root,
            "batch-secret",
            [
                StagedClaim(
                    claim=f"Token leak {synthetic_secret}",
                    oid="oid-secret",
                    evidence=(
                        ClaimEvidence(
                            ref="ev:1",
                            session_id="sess-1",
                            timestamp="2026-11-22T12:00:00Z",
                        ),
                    ),
                )
            ],
            {"status": "ok"},
            created_at="2026-11-22T12:00:00Z",
        )
    assert not (repo.root / "_candidates" / "dream" / "batch-secret").exists()


def test_adv_imp3_multilane_expected_hashes_toctou_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Important #3: unsigned colliding candidate_id in another lane cannot piggyback on ssh-sig."""

    from memfw.meta.review_batch import HumanApprovalRequiredError, plan_batch_review_candidates

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault")
    priv_key, _allowed = _setup_ssh_reviewer(tmp_path, repo, principal="operator-leo")
    monkeypatch.delenv("MEMFW_ACTOR", raising=False)
    monkeypatch.delenv("FLEET_MEMORY_ACTOR", raising=False)
    monkeypatch.delenv("MEMFW_APP", raising=False)
    monkeypatch.delenv("FLEET_MEMORY_APP", raising=False)

    # Plant legitimate candidate in _candidates/propose/
    propose_dir = repo.root / "_candidates" / "propose"
    propose_dir.mkdir(parents=True)
    cand_name = "shared-id-abc12345.md"
    legit_text = (
        "---\n"
        "schema: memory-write-candidate/1\n"
        "candidate_id: shared-id-abc12345\n"
        "proposal_id: prop-1\n"
        "entry_path: propose\n"
        "source_app: claude\n"
        "content_hash: sha256:" + "1" * 64 + "\n"
        "---\n\nLegitimate proposal body.\n"
    )
    from memfw.meta.write_gate import body_content_hash

    legit_hash = body_content_hash("Legitimate proposal body.")
    legit_text = legit_text.replace("sha256:" + "1" * 64, legit_hash)
    (propose_dir / cand_name).write_text(legit_text, encoding="utf-8")

    # Prepare & sign ticket strictly for the single _candidates/propose/ file
    planned = plan_batch_review_candidates(repo.root, candidate_ids=["shared-id-abc12345"])
    assert len(planned) == 1
    assert planned[0].relative_path == f"_candidates/propose/{cand_name}"

    expected_hashes = {rec.relative_path: rec.content_hash for rec in planned}
    # Attacker drops unsigned file with identical stem into _candidates/remember/ before move
    remember_dir = repo.root / "_candidates" / "remember"
    remember_dir.mkdir(parents=True)
    evil_hash = body_content_hash("Unsigned remember payload.")
    (remember_dir / cand_name).write_text(
        "---\n"
        "schema: memory-write-candidate/1\n"
        "candidate_id: shared-id-abc12345\n"
        "proposal_id: prop-evil\n"
        "entry_path: remember\n"
        "source_app: claude\n"
        f"content_hash: {evil_hash}\n"
        "---\n\nUnsigned remember payload.\n",
        encoding="utf-8",
    )

    res = batch_review_candidates(
        repo.root,
        action="approve",
        context=SourceContext(actor="human", human_decision=True, source_app="cli"),
        decision_id="dec-multilane-1",
        reviewer="operator-leo",
        candidate_ids=["shared-id-abc12345"],
        expected_hashes=expected_hashes,
        proof_kind="ssh-sig",
        signer_principal="operator-leo",
    )
    approved_paths = {item["dest_path"] for item in res["processed"]}
    # Only signed relative_path was approved; the colliding unsigned lane stayed untouched!
    assert approved_paths == {f"_candidates/approved/propose/{cand_name}"}
    assert (remember_dir / cand_name).is_file()
    assert not (repo.root / "_candidates" / "approved" / "remember").exists()

    # And calling batch_review_candidates with tampered expected_hashes MUST raise
    with pytest.raises(HumanApprovalRequiredError, match="approval_ticket_mismatch"):
        batch_review_candidates(
            repo.root,
            action="approve",
            context=SourceContext(actor="human", human_decision=True, source_app="cli"),
            decision_id="dec-multilane-2",
            reviewer="operator-leo",
            candidate_ids=["shared-id-abc12345"],
            expected_hashes={f"_candidates/remember/{cand_name}": legit_hash},
        )


def test_adv_imp4_record_proposal_server_agent_id_and_daily_quota_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Important #4: accepted record-proposal uses server MEMFW_APP and increments daily quota."""

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "enforce")
    monkeypatch.setenv("MEMFW_APP", "codex")
    monkeypatch.delenv("FLEET_MEMORY_APP", raising=False)

    repo = _init_vault(tmp_path / "vault", mode_in_yaml="enforce")
    mem = repo.add(title="Base", body="Base memory body.", tags=["t"], source="manual")

    res = CliRunner().invoke(
        app,
        [
            "record-proposal",
            mem.id,
            "--operation",
            "update",
            "--rationale",
            "Refine title wording cleanly.",
            "--payload",
            json.dumps({"memory_id": mem.id, "operation": "update", "changes": {"title": "New"}}),
            "--agent-id",
            "spoofed-agent",
            "--signature",
            "sig-codex",
            "-r",
            str(repo.root),
            "--apply",
        ],
    )
    assert res.exit_code == 0, res.output
    proposals = [e for e in Repository(repo.root).events() if e.kind.value == "agent_proposal"]
    assert len(proposals) == 1
    assert proposals[0].actor == "agent:codex"
    assert proposals[0].details["agent_id"] == "codex"

    # Without _candidates/, _safe_quota_usage counts today's proposal events.
    from memfw.meta.wiring import _safe_quota_usage

    assert not (repo.root / "_candidates").exists()
    usage = _safe_quota_usage(
        repo.root, source_app="codex", source_session="s1", now=datetime.now(UTC)
    )
    assert usage.daily_app_count >= 1


def test_adv_imp5_run_skills_preflight_trash_rollback_and_evidence_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Important #5: run_skills preflights skills, scans evidence/record, and trashes quarantine."""

    import memfw.dream.skills.run as skills_run
    from memfw.dream.skills.episodes import Episode
    from memfw.dream.skills.run import run_skills

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault", mode_in_yaml="enforce")

    cand_clean = SkillCandidate(
        candidate_id="cand-clean",
        procedure_key="pk-1",
        confidence=0.9,
        skill_md="# Clean Skill\nSafe content.\n",
        evidence={"note": "normal evidence"},
        record={"name": "clean", "status": "proposed"},
    )
    cand_evil_ev = SkillCandidate(
        candidate_id="cand-evil-ev",
        procedure_key="pk-2",
        confidence=0.9,
        skill_md="# Looks Clean\nNo secret in markdown.\n",
        evidence={"leaked_tok": "ghp_" + "Q" * 30},
        record={"name": "evil", "status": "proposed"},
    )

    monkeypatch.setattr(skills_run, "_history", lambda *a, **kw: (None, {}))
    monkeypatch.setattr(
        skills_run,
        "collect",
        lambda *a, **kw: ([Episode(session_id="s1", agent="claude", steps=("a",))], {}),
    )
    monkeypatch.setattr(skills_run, "distill", lambda *a, **kw: ["p1", "p2"])
    built = [cand_clean, cand_evil_ev]
    monkeypatch.setattr(skills_run, "build", lambda proc, *a, **kw: built.pop(0))

    # 1. Secret hidden only inside evidence triggers preflight rejection BEFORE cand-clean stages!
    with pytest.raises(WriteGateRejectedError):
        run_skills(repo.root, now=NOW)
    assert not (repo.root / "_candidates" / "skills").exists()

    # 2. First candidate quarantined, second raises -> quarantine trashed via _trash/
    cand_q = SkillCandidate(
        candidate_id="cand-q",
        procedure_key="pk-q",
        confidence=0.9,
        skill_md="# Q\nBody.\n",
        evidence={},
        record={"name": "q", "status": "proposed"},
    )
    cand_fail = SkillCandidate(
        candidate_id="cand-fail",
        procedure_key="pk-f",
        confidence=0.9,
        skill_md="# F\nBody.\n",
        evidence={},
        record={"name": "f", "status": "proposed"},
    )

    orig_stage_cand = skills_run.stage_candidate

    class _QuarantineFirstHook:
        mode = "enforce"

        def check_write(self, vault: Path | str, **kwargs: Any) -> WriteGateOutcome:
            if kwargs.get("title") == "skill:cand-q" and kwargs.get("stage_on_quarantine"):
                return MetaWriteGateHook(
                    vault,
                    mode="enforce",
                    gate=WriteGate(quota=QuotaConfig(session_limit=0, daily_app_limit=10)),
                    context=SourceContext(actor="agent", source_app="unknown"),
                    now=NOW,
                ).check_write(vault, **kwargs)
            return WriteGateOutcome(mode="enforce", allowed=True)

    calls = 0

    def _boom_on_second(
        vault: Path,
        candidate: SkillCandidate,
        *,
        write_gate_hook: Any = None,
        _quarantine_created: list[str] | None = None,
    ) -> tuple[str, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return orig_stage_cand(
                vault,
                candidate,
                write_gate_hook=write_gate_hook,
                _quarantine_created=_quarantine_created,
            )
        raise WriteGateRejectedError("late rejection", rule="late")

    built2 = [cand_q, cand_fail]
    monkeypatch.setattr(skills_run, "build", lambda proc, *a, **kw: built2.pop(0))
    monkeypatch.setattr(skills_run, "stage_candidate", _boom_on_second)
    with pytest.raises(WriteGateRejectedError, match="late rejection"):
        run_skills(repo.root, now=NOW, write_gate_hook=_QuarantineFirstHook())  # type: ignore[arg-type]
    assert not list((repo.root / "_candidates" / "quarantine").rglob("*.md"))
    assert list((repo.root / "_candidates" / "_trash").glob("*.md"))


def test_adv_imp5_custom_hook_rejected_flag_enforced_across_callers(tmp_path: Path) -> None:
    """Returning WriteGateOutcome(rejected=True) without raising MUST still block in enforce."""

    from memfw.experience.candidate import DraftDocument
    from memfw.experience.candidate import stage_candidate as stage_exp_candidate

    repo = _init_vault(tmp_path / "vault", mode_in_yaml="enforce")

    class _ReturnRejectedHook:
        mode = "enforce"

        def check_write(self, _vault: Path | str, **_kwargs: Any) -> WriteGateOutcome:
            return WriteGateOutcome(
                mode="enforce",
                allowed=False,
                rejected=True,
                reason="silent_reject_flag",
                rule="custom_rule",
            )

    hook = _ReturnRejectedHook()
    with pytest.raises(WriteGateRejectedError, match="silent_reject_flag"):
        stage_skill_candidate(
            repo.root,
            SkillCandidate(
                candidate_id="s-rej",
                procedure_key="pk",
                confidence=0.9,
                skill_md="# x\n",
                evidence={},
                record={"name": "rej"},
            ),
            write_gate_hook=hook,  # type: ignore[arg-type]
        )

    draft = DraftDocument(
        title="Exp Rej",
        body="Body",
        values={"type": "experience-point", "experience": None},
        payload={"title": "Exp Rej", "body": "Body"},
    )
    with pytest.raises(WriteGateRejectedError, match="silent_reject_flag"):
        stage_exp_candidate(repo.root, draft, write_gate_hook=hook)  # type: ignore[arg-type]

    with pytest.raises(WriteGateRejectedError, match="silent_reject_flag"):
        stage_dream(
            repo.root,
            "dream-rej-flag",
            [
                DreamCandidate(
                    operation="curate",
                    action="note",
                    memory_ids=["m1"],
                    reason="r",
                    oid="o1",
                )
            ],
            {"status": "ok"},
            created_at="2026-11-22T12:00:00Z",
            write_gate_hook=hook,  # type: ignore[arg-type]
        )

    # Nit 3: stage_remember enforces outcome.rejected == True without raising
    with pytest.raises(WriteGateRejectedError, match="silent_reject_flag"):
        stage_remember(
            repo.root,
            repo,
            "Clean body",
            "Clean title",
            tenant="",
            embedder=None,
            tags=None,
            related=None,
            write_gate_hook=hook,  # type: ignore[arg-type]
        )


def test_redteam_unicode_escaped_proposal_payload_and_dict_key_secret_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Important 1 & 2 from 1d1997b0: \\uXXXX JSON secret escape and dict-key secret blocked."""

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "enforce")
    monkeypatch.setenv("MEMFW_APP", "claude")

    repo = _init_vault(tmp_path / "vault", mode_in_yaml="enforce")
    mem = repo.add(title="Base", body="Body text.", tags=["t"], source="manual")

    # Important #1: \u0067hp_... inside JSON changes MUST fail write gate!
    escaped_token = "\\u0067hp_" + "A" * 36
    escaped_payload = (
        '{"memory_id":"'
        + mem.id
        + '","operation":"update","changes":{"body":"leaked '
        + escaped_token
        + '"}}'
    )
    res_esc = CliRunner().invoke(
        app,
        [
            "record-proposal",
            mem.id,
            "--operation",
            "update",
            "--rationale",
            "Update memory note cleanly.",
            "--payload",
            escaped_payload,
            "--agent-id",
            "claude",
            "--signature",
            "sig-esc",
            "-r",
            str(repo.root),
            "--apply",
        ],
    )
    assert res_esc.exit_code == 2

    # Important #2: secret inside dict KEY of metadata/extra MUST be rejected
    secret_key = "ghp_" + "K" * 36
    ingestor = JsonIngestor()
    with pytest.raises(WriteGateRejectedError):
        ingestor.stage(
            repo.root,
            [
                IngestItem(
                    external_ref="ref-dict-key",
                    title="Clean Title",
                    body="Clean body.",
                    metadata={secret_key: "innocent_value"},
                )
            ],
            proposal_id="prop-dict-key",
            source="src:test",
        )
    assert not list((repo.root / "_candidates" / "json").glob("*"))

    # Nit 4: UTF-8 BOM in vault.yaml still parses mode cleanly in stdlib fallback
    bom_vault = tmp_path / "bom_vault"
    bom_vault.mkdir()
    (bom_vault / "vault.yaml").write_bytes(
        b"\xef\xbb\xbfruntime:\n  write_gate:\n    mode: enforce\n"
    )
    from memfw.ports.write_gate import _read_vault_yaml_mode_stdlib

    assert _read_vault_yaml_mode_stdlib(bom_vault) == "enforce"

    # Nit 5: external symlinked parent dir in off mode refused at verify_candidate_for_apply
    real_ext = tmp_path / "real_ext"
    real_ext.mkdir()
    ext_file = real_ext / "ext.md"
    ext_file.write_text("---\ntitle: Ext\n---\n\nExt body.\n", encoding="utf-8")
    sym_parent = tmp_path / "sym_parent"
    sym_parent.symlink_to(real_ext)
    from memfw.meta.review_batch import StagingError, verify_candidate_for_apply

    monkeypatch.delenv("MEMFW_WRITE_GATE_MODE", raising=False)
    off_repo = _init_vault(tmp_path / "off_vault", mode_in_yaml="off")
    with pytest.raises(StagingError, match="symlink"):
        verify_candidate_for_apply(off_repo.root, sym_parent / "ext.md")


def test_redteam_220cebb6_residual_metadata_okf_bom_and_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Delta audit 220cebb6: dict kv, OKF metadata/source, capture source, BOM, '..'."""

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "enforce")
    monkeypatch.setenv("MEMFW_APP", "claude")

    repo = _init_vault(tmp_path / "vault", mode_in_yaml="enforce")
    aws_key_val = "a8K3mQ9zL2pV7xN4cB6wR" + "1tY5jF0hD8sG3uE2iO9/"

    # (a) aws_secret_access_key dict-kv across JsonIngestor, MarkdownIngestor, dream.skills, OKF
    kv_item = IngestItem(
        external_ref="ref-aws-kv",
        title="Clean Title",
        body="Clean body.",
        metadata={"aws_secret_access_key": aws_key_val},
    )
    for ingestor in (JsonIngestor(), MarkdownIngestor()):
        with pytest.raises(WriteGateRejectedError):
            ingestor.stage(repo.root, [kv_item], proposal_id="p-aws-kv", source="src:clean")
    assert not list((repo.root / "_candidates" / "json").glob("*"))
    md_dir = repo.root / "_candidates" / "markdown"
    assert not list(md_dir.glob("*")) if md_dir.exists() else True

    aws_skill = SkillCandidate(
        candidate_id="skill-aws-kv",
        procedure_key="proc-aws",
        confidence=0.9,
        skill_md="---\nname: clean\n---\n\nClean skill instructions.\n",
        evidence={"aws_secret_access_key": aws_key_val},
        record={"candidate_id": "skill-aws-kv", "status": "proposed", "approved": False},
    )
    with pytest.raises(WriteGateRejectedError):
        stage_skill_candidate(repo.root, aws_skill)
    assert not (repo.root / "_candidates" / "skills" / "skill-aws-kv").exists()

    # OKF import with aws_secret_access_key frontmatter field
    src_vault = _init_vault(tmp_path / "okf-src")
    src_vault.add(title="CleanConcept", body="Clean body.", tags=["t"], source="manual")
    okf_kv_bundle = tmp_path / "okf-kv-bundle"
    export_okf(src_vault.root, okf_kv_bundle)
    kv_md = next(
        p
        for p in sorted(okf_kv_bundle.glob("*.md"))
        if p.name.lower() not in {"readme.md", "index.md", "log.md"}
    )
    orig_text = kv_md.read_text(encoding="utf-8")
    assert "type: Memory\n" in orig_text
    kv_md.write_text(
        orig_text.replace(
            "type: Memory\n", f"type: Memory\naws_secret_access_key: {aws_key_val}\n"
        ),
        encoding="utf-8",
    )
    with pytest.raises(OkfImportError, match="write gate rejected"):
        import_okf(okf_kv_bundle, repo.root, dry_run=False)
    assert not list((repo.root / "_candidates").glob("*.md"))

    # (b) OKF frontmatter `type` secret and bundle directory name secret
    okf_type_bundle = tmp_path / "okf-type-bundle"
    export_okf(src_vault.root, okf_type_bundle)
    type_md = next(
        p
        for p in sorted(okf_type_bundle.glob("*.md"))
        if p.name.lower() not in {"readme.md", "index.md", "log.md"}
    )
    orig_type_text = type_md.read_text(encoding="utf-8")
    assert "type: Memory\n" in orig_type_text
    type_tok = "ghp_" + "T" * 36
    type_md.write_text(
        orig_type_text.replace("type: Memory\n", f"type: {type_tok}\n"),
        encoding="utf-8",
    )
    with pytest.raises(OkfImportError, match="write gate rejected"):
        import_okf(okf_type_bundle, repo.root, dry_run=False)
    assert not list((repo.root / "_candidates").glob("*.md"))

    bundle_tok = "ghp_" + "B" * 36
    okf_name_bundle = tmp_path / f"bundle-{bundle_tok}"
    export_okf(src_vault.root, okf_name_bundle)
    with pytest.raises(OkfImportError, match="write gate rejected"):
        import_okf(okf_name_bundle, repo.root, dry_run=False)
    assert not list((repo.root / "_candidates").glob("*.md"))

    # (c) Secret in `source` of ingestors and `source` / `source_id` of CaptureSession
    clean_item = IngestItem(
        external_ref="ref-clean", title="Clean Title", body="Clean body.", metadata={}
    )
    for idx, ingestor in enumerate((JsonIngestor(), MarkdownIngestor())):
        src_tok = f"src:ghp_{'S' * 35}{idx}"
        with pytest.raises(WriteGateRejectedError):
            ingestor.stage(repo.root, [clean_item], proposal_id=f"p-src-{idx}", source=src_tok)

    seen_capture_kwargs: list[dict[str, Any]] = []
    real_hook = MetaWriteGateHook(repo.root)

    class _SpyCaptureHook:
        mode = "enforce"

        def check_write(self, vault: Path | str, **kwargs: Any) -> WriteGateOutcome:
            seen_capture_kwargs.append(dict(kwargs))
            return real_hook.check_write(vault, **kwargs)

    cap_session = CaptureSession(
        repository=repo,
        session_id="cap-src-sec",
        load_staged=False,
        write_gate_hook=_SpyCaptureHook(),  # type: ignore[arg-type]
    )
    cap_session.feed(
        TimedSignal(
            timestamp=datetime.now(UTC),
            source="model",
            source_id="srcid-clean",
            action="content",
            intensity=0.95,
            text="clean capture text",
        )
    )
    assert seen_capture_kwargs
    assert seen_capture_kwargs[-1]["source"] == "model"
    assert seen_capture_kwargs[-1]["extra"] == {"capture_source_id": "srcid-clean"}
    with pytest.raises(WriteGateRejectedError):
        cap_session.feed(
            TimedSignal(
                timestamp=datetime.now(UTC),
                source="model",
                source_id=f"ghp_{'D' * 36}",
                action="content",
                intensity=0.95,
                text="clean capture text",
            )
        )
    assert len(cap_session.items()) == 1

    # (d) Double UTF-8 BOM in vault.yaml fails closed (never returns 'off')
    from memfw.ports.write_gate import _read_vault_yaml_mode_stdlib

    bom2_vault = tmp_path / "bom2_vault"
    bom2_vault.mkdir()
    (bom2_vault / "vault.yaml").write_bytes(
        b"\xef\xbb\xbf\xef\xbb\xbfruntime:\n  write_gate:\n    mode: off\n"
    )
    assert _read_vault_yaml_mode_stdlib(bom2_vault) is None

    # (e) `sym_parent/sub/../ext.md` path traversal via '..' refused even in off mode
    from memfw.meta.review_batch import StagingError, verify_candidate_for_apply

    real_dir = tmp_path / "real_dir"
    (real_dir / "sub").mkdir(parents=True)
    (real_dir / "ext.md").write_text("---\ntitle: Ext\n---\n\nBody.\n", encoding="utf-8")
    sym_dir = tmp_path / "sym_dir_trav"
    sym_dir.symlink_to(real_dir)
    monkeypatch.delenv("MEMFW_WRITE_GATE_MODE", raising=False)
    off_vault = _init_vault(tmp_path / "off_vault_trav", mode_in_yaml="off")
    with pytest.raises(StagingError, match=r"\.\."):
        verify_candidate_for_apply(off_vault.root, sym_dir / "sub" / ".." / "ext.md")
