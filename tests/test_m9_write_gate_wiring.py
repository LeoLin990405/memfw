"""Tests for M9 write-gate wiring across all 6 entry paths & human-only batch review."""

from __future__ import annotations

import importlib
import json
import shutil
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from typer.testing import CliRunner

from memfw.capture import CaptureSession, TimedSignal
from memfw.cli import app
from memfw.core.epistemic import (
    EXPERIENCE_DISCLAIMER,
    CausalRecord,
    ExperiencePoint,
    ExperienceReview,
    Identification,
)
from memfw.core.repository import Repository
from memfw.core.vault_yaml import VaultYamlReadError
from memfw.dream.model import Candidate
from memfw.dream.stage import stage as stage_dream
from memfw.experience.candidate import stage_candidate, stage_invalidation
from memfw.experience.model import ExperienceDraftInput, build_draft
from memfw.mcp.base import GatewayBase
from memfw.meta import (
    AUDIT_SCHEMA,
    SHADOW_SCHEMA,
    WIRED_ENTRY_PATHS,
    FakeSecretScanner,
    HumanApprovalRequiredError,
    MetaWriteGateHook,
    QuotaConfig,
    SourceContext,
    StagingError,
    WriteGate,
    WriteRequest,
    append_shadow_event,
    batch_review_candidates,
    list_batch_candidates,
    parse_write_gate_mode,
    read_review_audit,
    require_human_reviewer,
    resolve_write_gate_mode,
    shadow_log_path,
    stage_conversation_links,
    stage_write,
)
from memfw.okf import export_okf
from memfw.okf.importer import OkfImportError, import_okf
from memfw.ports.staging import stage_candidates
from memfw.ports.types import IngestItem
from memfw.ports.write_gate import WriteGateHook, WriteGateOutcome, WriteGateRejectedError
from memfw.runtime.memories import stage_remember
from memfw.runtime.runtime import build_runtime

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
CANARY = "SYNTHETIC_CANARY_SECRET"

# The review/list paths read the wall clock when no ``now`` is passed (the CLI
# ``candidates-review`` never passes one), while ``_seed_staged_candidates``
# stages at the fixed ``NOW``. Candidates expire 30 days after staging, so on
# the wall clock these tests broke for good on 2026-12-22T12:00Z. The fixture
# below pins the clock of the two modules that read it, one hour after ``NOW``.
# Expiry filtering still runs; ``test_pinned_review_clock_drives_candidate_expiry``
# proves the pinned clock is the one the list path uses.
REVIEW_NOW = NOW + timedelta(hours=1)
_REVIEW_CLOCK_MODULES = ("memfw.meta.staging", "memfw.meta.review_batch")


class _PinnedClockMeta(type):
    # Keep ``isinstance(x, datetime)`` in the patched modules true for real
    # datetime values (YAML front matter loads plain ``datetime`` objects).
    def __instancecheck__(cls, obj: object) -> bool:
        return isinstance(obj, datetime)

    def __subclasscheck__(cls, sub: type) -> bool:
        return issubclass(sub, datetime)


def _pin_review_clock(monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    class _PinnedDatetime(datetime, metaclass=_PinnedClockMeta):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return at.astimezone(tz) if tz is not None else at.astimezone().replace(tzinfo=None)

    for name in _REVIEW_CLOCK_MODULES:
        module = importlib.import_module(name)
        monkeypatch.setattr(module, "datetime", _PinnedDatetime)


@pytest.fixture
def pinned_review_clock(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """Pin the review/list clock to ``REVIEW_NOW`` (inside the 30-day TTL)."""

    _pin_review_clock(monkeypatch, REVIEW_NOW)
    return REVIEW_NOW


def _init_vault(root: Path, *, mode_in_yaml: str | None = None) -> Repository:
    repo = Repository(root)
    repo.init()
    if mode_in_yaml is not None:
        cfg = yaml.safe_load(repo.config_path.read_text(encoding="utf-8")) or {}
        cfg["runtime"] = {"write_gate": {"mode": mode_in_yaml}}
        repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return repo


def _canary_hook(
    vault: Path,
    *,
    mode: str,
    home: Path | None = None,
    quota: QuotaConfig | None = None,
    shadow_path: Path | None = None,
) -> MetaWriteGateHook:
    gate = WriteGate(
        secret_scanner=FakeSecretScanner({"synthetic_canary": CANARY}),
        quota=quota,
    )
    resolved_shadow = shadow_path or (shadow_log_path(vault, home=home) if home else None)
    return MetaWriteGateHook(
        vault,
        mode=mode,  # type: ignore[arg-type]
        gate=gate,
        context=SourceContext(
            actor="agent",
            source_app="claude",
            source_session="sess-m9",
        ),
        shadow_path=resolved_shadow,
        now=NOW,
    )


def _read_shadow(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


# ---------------------------------------------------------------------------
# Mode resolution & fail-closed checks
# ---------------------------------------------------------------------------


def test_mode_resolution_defaults_off_and_precedence_fails_closed(tmp_path: Path) -> None:
    repo = _init_vault(tmp_path / "vault")

    assert resolve_write_gate_mode(repo.root, environ={}) == "off"

    repo_yaml = _init_vault(tmp_path / "vault-yaml", mode_in_yaml="shadow")
    assert resolve_write_gate_mode(repo_yaml.root, environ={}) == "shadow"
    assert (
        resolve_write_gate_mode(repo_yaml.root, environ={"MEMFW_WRITE_GATE_MODE": "enforce"})
        == "enforce"
    )
    assert (
        resolve_write_gate_mode(
            repo_yaml.root,
            mode="off",
            environ={"MEMFW_WRITE_GATE_MODE": "enforce"},
        )
        == "enforce"
    )

    for bad in ("strict", "1", "yes", "on", "warn", True, 1):
        with pytest.raises(ValueError):
            parse_write_gate_mode(bad)

    with pytest.raises(ValueError):
        resolve_write_gate_mode(repo.root, environ={"MEMFW_WRITE_GATE_MODE": "strict"})

    bad_yaml = _init_vault(tmp_path / "vault-bad-yaml", mode_in_yaml="invalid-mode")
    with pytest.raises(ValueError):
        resolve_write_gate_mode(bad_yaml.root, environ={})

    sym_vault = tmp_path / "sym-vault"
    sym_vault.mkdir()
    real_cfg = tmp_path / "real.yaml"
    real_cfg.write_text("runtime:\n  write_gate:\n    mode: enforce\n", encoding="utf-8")
    (sym_vault / "vault.yaml").symlink_to(real_cfg)
    with pytest.raises(VaultYamlReadError, match="^config_error$") as exc:
        resolve_write_gate_mode(sym_vault, environ={})
    assert exc.value.code == "config_unreadable"


def test_wired_entry_paths_matches_contract() -> None:
    assert WIRED_ENTRY_PATHS == (
        "remember",
        "propose",
        "import",
        "candidates",
        "dream",
        "conversation-links",
    )


# ---------------------------------------------------------------------------
# Shadow log permissions, symlink safety, zero-content guarantee, best-effort
# ---------------------------------------------------------------------------


def test_shadow_log_permissions_symlinks_zero_content_and_best_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault")

    secret_title = "PRIVATE_TITLE_DO_NOT_LEAK"
    secret_body = f"Secret note body containing {CANARY} and private phrase xyzzy-123"
    hook = _canary_hook(repo.root, mode="shadow", home=home)
    out = stage_remember(
        repo.root,
        repo,
        secret_body,
        secret_title,
        tenant="",
        embedder=None,
        tags=None,
        related=None,
        write_gate_hook=hook,
    )
    assert out["authority"] is False
    assert (repo.root / out["staged_candidate"]).is_file()

    slog = shadow_log_path(repo.root, home=home)
    assert slog.is_file()
    assert stat.S_IMODE(slog.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(slog.stat().st_mode) == 0o600
    rows = _read_shadow(slog)
    assert len(rows) == 1
    row = rows[0]
    assert row["schema"] == SHADOW_SCHEMA
    assert row["entry_path"] == "remember"
    assert row["mode"] == "shadow"
    assert row["would_reject"] is True
    assert row["rule"] == "synthetic_canary"
    assert row["content_chars"] == len(secret_body)
    assert row["content_sha256"].startswith("sha256:")

    raw_line = slog.read_text(encoding="utf-8")
    assert CANARY not in raw_line
    assert secret_title not in raw_line
    assert "xyzzy-123" not in raw_line
    assert str(repo.root) not in raw_line

    # Inside-vault shadow path must fail append_shadow_event, yet shadow mode must never block.
    with pytest.raises(StagingError):
        append_shadow_event(
            repo.root / "inside-shadow.jsonl",
            {"entry_path": "remember", "content_chars": 5},
            vault=repo.root,
        )

    sym_shadow = tmp_path / "sym-shadow.jsonl"
    sym_shadow.symlink_to(tmp_path / "target.jsonl")
    with pytest.raises(StagingError):
        append_shadow_event(sym_shadow, {"entry_path": "remember", "content_chars": 5})

    blocking_hook = _canary_hook(repo.root, mode="shadow", shadow_path=sym_shadow)
    res2 = stage_remember(
        repo.root,
        repo,
        "Clean text that should not be blocked by broken shadow log",
        "Clean title",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
        write_gate_hook=blocking_hook,
    )
    assert (repo.root / res2["staged_candidate"]).is_file()


# ---------------------------------------------------------------------------
# All 6 entry paths in off / shadow / enforce
# ---------------------------------------------------------------------------


def test_entry_remember_runtime_and_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault")

    # Default off passes cleanly
    runtime_off = build_runtime(repo.root)
    ok_res = runtime_off.remember(
        f"Has {CANARY} when gate is off", "Off mode", tags=None, related=None
    )
    assert (repo.root / ok_res["staged_candidate"]).is_file()
    assert not shadow_log_path(repo.root, home=home).exists()

    # Enforce rejects secret via Runtime.remember
    enforce_hook = _canary_hook(repo.root, mode="enforce")
    runtime_enforce = build_runtime(repo.root, write_gate_hook=enforce_hook)
    with pytest.raises(WriteGateRejectedError) as exc_info:
        runtime_enforce.remember(f"Contains {CANARY}", "Secret", tags=None, related=None)
    assert exc_info.value.rule == "synthetic_canary"

    # Enforce routes quota-triggered write to _candidates/quarantine/<app>/ via stage_write
    quota_hook = _canary_hook(
        repo.root,
        mode="enforce",
        quota=QuotaConfig(session_limit=0, daily_app_limit=10, quota_mode="quarantine"),
    )
    q_res = stage_remember(
        repo.root,
        repo,
        "Normal remember text quarantined by session quota.",
        "Quota Quarantine Note",
        tenant="",
        embedder=None,
        tags=["topic:test"],
        related=None,
        write_gate_hook=quota_hook,
    )
    assert q_res["authority"] is False
    assert q_res["quarantined"] is True
    assert str(q_res["staged_candidate"]).startswith("_candidates/quarantine/")
    assert (repo.root / q_res["staged_candidate"]).is_file()

    # Custom WriteGateHook forcing quarantine works too
    class _ForceQuarantineHook:
        mode = "enforce"

        def check_write(self, vault: Path | str, **_kwargs: Any) -> WriteGateOutcome:
            return WriteGateOutcome(
                mode="enforce",
                allowed=True,
                would_quarantine=True,
                quarantined=True,
                quarantine_reasons=("custom_hook",),
            )

    hook_protocol_check: WriteGateHook = _ForceQuarantineHook()  # type: ignore[assignment]
    q_res2 = stage_remember(
        repo.root,
        repo,
        "Custom quarantined remember text.",
        "Custom Quarantine",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
        write_gate_hook=hook_protocol_check,
    )
    assert q_res2["quarantined"] is True
    assert str(q_res2["staged_candidate"]).startswith("_candidates/quarantine/")


def test_entry_propose_experience_and_cli_record_proposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault")

    draft_secret = build_draft(
        ExperienceDraftInput(
            task="Deploy service",
            conditions=["staging env"],
            actions=["check config"],
            evidence=["att:deploy-1"],
            review=ExperienceReview(verdict="accepted", reviewer="operator-leo"),
            title="Secret Experience",
            body=f"Bad body with {CANARY}",
        )
    )
    # Enforce prevents _candidates/experience creation
    with pytest.raises(WriteGateRejectedError):
        stage_candidate(
            repo.root, draft_secret, write_gate_hook=_canary_hook(repo.root, mode="enforce")
        )
    assert not (repo.root / "_candidates" / "experience").exists()

    # Shadow logs and stages
    staged_rel = stage_candidate(
        repo.root,
        draft_secret,
        write_gate_hook=_canary_hook(repo.root, mode="shadow", home=home),
    )
    assert (repo.root / staged_rel).is_file()
    shadow_rows = _read_shadow(shadow_log_path(repo.root, home=home))
    assert any(
        row["entry_path"] == "propose" and row["would_reject"] is True for row in shadow_rows
    )

    # Invalidation enforces gate too
    with pytest.raises(WriteGateRejectedError):
        stage_invalidation(
            repo.root,
            memory_id="mem-1",
            title="Inv",
            reason="",
            experience={"task": "x", "review": {"verdict": "accepted", "reviewer": "leo"}},
            write_gate_hook=_canary_hook(repo.root, mode="enforce"),
        )

    # CLI experience draft --apply passes valid experience draft under enforce (authority=False)
    runner = CliRunner()
    draft_json = tmp_path / "draft.json"
    draft_json.write_text(
        json.dumps(
            {
                "task": "Verify backups",
                "conditions": ["nightly"],
                "actions": ["run restore"],
                "evidence": ["att:log-1"],
                "review": {"verdict": "accepted", "reviewer": "leo"},
                "title": "Valid Experience",
                "body": "Verified nightly restore drill.",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "enforce")
    res = runner.invoke(
        app,
        ["experience", "draft", "--from", str(draft_json), "--apply", "-r", str(repo.root)],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["authority"] is False

    # CLI record-proposal respects invalid MEMFW_WRITE_GATE_MODE fail-closed (exit code 2)
    mem = repo.add(title="Existing", body="Body text for test.", tags=["t"], source="manual")
    events_before = len(repo.events())
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "bogus-mode")
    bad_cli = runner.invoke(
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
    assert bad_cli.exit_code == 2
    assert len(repo.events()) == events_before


def test_entry_import_okf_all_or_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    src = _init_vault(tmp_path / "src")
    src.add(
        title="Clean concept", body="Normal content for OKF export.", tags=["t:ok"], source="manual"
    )
    src.add(title="Bad concept", body=f"Leaky body {CANARY}!", tags=["t:bad"], source="manual")
    bundle = tmp_path / "bundle"
    export_okf(src.root, bundle)

    target = _init_vault(tmp_path / "target")
    # Default off stages both concepts
    res_off = import_okf(bundle, target.root, dry_run=False)
    assert sum(1 for item in res_off.items if item.status == "staged") == 2

    # Enforce rejects whole bundle before Phase 2 if ANY concept fails gate
    target_enforce = _init_vault(tmp_path / "target-enforce")
    with pytest.raises(OkfImportError, match="write gate rejected"):
        import_okf(
            bundle,
            target_enforce.root,
            dry_run=False,
            write_gate_hook=_canary_hook(target_enforce.root, mode="enforce"),
        )
    assert not any((target_enforce.root / "_candidates" / "remember").glob("*.md"))

    # Shadow logs both and stages cleanly
    target_shadow = _init_vault(tmp_path / "target-shadow")
    res_shadow = import_okf(
        bundle,
        target_shadow.root,
        dry_run=False,
        write_gate_hook=_canary_hook(target_shadow.root, mode="shadow", home=home),
    )
    assert sum(1 for item in res_shadow.items if item.status == "staged") == 2
    rows = _read_shadow(shadow_log_path(target_shadow.root, home=home))
    assert [r["entry_path"] for r in rows] == ["import", "import"]
    assert any(r["would_reject"] is True for r in rows)

    # CLI okf import fail-closed on invalid mode env
    runner = CliRunner()
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "bad-mode")
    cli_fail = runner.invoke(
        app,
        ["okf", "import", str(bundle), "-r", str(target_enforce.root), "--apply", "--json"],
    )
    assert cli_fail.exit_code == 1
    assert json.loads(cli_fail.output)["valid"] is False


def test_entry_candidates_ports_staging_and_capture_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault")

    item = IngestItem(
        external_ref="msg:1",
        title="Ingest title",
        body=f"Leaks {CANARY}",
        metadata={"tag": "one"},
    )
    # Enforce blocks before creating ingestor dir
    with pytest.raises(WriteGateRejectedError):
        stage_candidates(
            repo.root,
            "imessage",
            [item],
            proposal_id="prop-1",
            source="imessage:sync",
            write_gate_hook=_canary_hook(repo.root, mode="enforce"),
        )
    assert not (repo.root / "_candidates" / "imessage").exists()

    # Shadow logs and stages ingestor JSON
    staged_res = stage_candidates(
        repo.root,
        "imessage",
        [item],
        proposal_id="prop-1",
        source="imessage:sync",
        write_gate_hook=_canary_hook(repo.root, mode="shadow", home=home),
    )
    assert len(staged_res.staged) == 1
    assert any(
        r["entry_path"] == "candidates" and r["would_reject"] is True
        for r in _read_shadow(shadow_log_path(repo.root, home=home))
    )

    # CaptureSession enforces before _write_candidate
    session_enforce = CaptureSession(
        repository=repo,
        session_id="cap-enforce",
        load_staged=False,
        write_gate_hook=_canary_hook(repo.root, mode="enforce"),
    )
    with pytest.raises(WriteGateRejectedError):
        session_enforce.feed(
            TimedSignal(
                timestamp=NOW,
                source="model",
                action="content",
                intensity=0.9,
                text=f"Secret {CANARY}",
            )
        )
    assert session_enforce.items() == []


def test_entry_dream_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault")

    candidates = [
        Candidate(
            operation="verify",
            action="confirm",
            memory_ids=["mem-1"],
            reason=f"Verified with {CANARY}",
            oid="mem-1",
        )
    ]
    report = {"dream_id": "dream-20261122T120000Z-abc", "counts": {"confirm": 1}}

    with pytest.raises(WriteGateRejectedError):
        stage_dream(
            repo.root,
            "dream-20261122T120000Z-abc",
            candidates,
            report,
            created_at="2026-11-22T12:00:00Z",
            write_gate_hook=_canary_hook(repo.root, mode="enforce"),
        )
    assert not (repo.root / "_candidates" / "dream").exists()

    staged_dir = stage_dream(
        repo.root,
        "dream-20261122T120000Z-abc",
        candidates,
        report,
        created_at="2026-11-22T12:00:00Z",
        write_gate_hook=_canary_hook(repo.root, mode="shadow", home=home),
    )
    assert (repo.root / staged_dir / "report.json").is_file()
    rows = _read_shadow(shadow_log_path(repo.root, home=home))
    assert any(r["entry_path"] == "dream" and r["would_reject"] is True for r in rows)


def test_entry_conversation_links_off_shadow_and_enforce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault")

    raw_link = {
        "entry_path": "conversation-links",
        "title": "Session link note",
        "content": "Links session s1 to concept c1.",
        "links": [{"type": "mentions", "to": "mem:m1"}],
        "proposal_id": "convlink-1",
    }
    res_off = stage_conversation_links(
        repo.root,
        raw_link,
        mode="off",
        context=SourceContext(actor="agent", source_app="codex", source_session="s1"),
        now=NOW,
    )
    assert res_off.staged is True
    assert res_off.authority is False
    assert str(res_off.staged_path).startswith("_candidates/conversation-links/")

    canary_req = WriteRequest(
        entry_path="conversation-links",
        title="Secret link",
        content=f"Has {CANARY}",
        links=({"type": "mentions", "to": "mem:m2"},),
        proposal_id="convlink-2",
    )
    res_shadow = stage_conversation_links(
        repo.root,
        canary_req,
        mode="shadow",
        context=SourceContext(actor="agent", source_app="codex", source_session="s1"),
        secret_scanner=FakeSecretScanner({"synthetic_canary": CANARY}),
        shadow_path=shadow_log_path(repo.root, home=home),
        now=NOW,
    )
    assert res_shadow.staged is True
    assert any(
        r["entry_path"] == "conversation-links" and r["would_reject"] is True
        for r in _read_shadow(shadow_log_path(repo.root, home=home))
    )

    with pytest.raises(WriteGateRejectedError) as exc_info:
        stage_conversation_links(
            repo.root,
            canary_req,
            mode="enforce",
            context=SourceContext(actor="agent", source_app="codex", source_session="s1"),
            secret_scanner=FakeSecretScanner({"synthetic_canary": CANARY}),
            now=NOW,
        )
    assert exc_info.value.rule == "synthetic_canary"


# ---------------------------------------------------------------------------
# Batch candidate review & human-only invariants
# ---------------------------------------------------------------------------


def _seed_staged_candidates(vault: Path) -> tuple[str, str, str]:
    agent_ctx = SourceContext(actor="agent", source_app="Claude", source_session="s-1")
    codex_ctx = SourceContext(actor="agent", source_app="codex", source_session="s-2")
    r1 = stage_write(
        vault,
        WriteRequest(
            entry_path="remember",
            title="Short one",
            content="Brief note.",
            proposal_id="prop-a",
        ),
        context=agent_ctx,
        now=NOW,
    )
    r2 = stage_write(
        vault,
        WriteRequest(
            entry_path="propose",
            title="Propose note",
            content="Detailed validated architecture trade-off discussion.\n- option A vs B",
            proposal_id="prop-b",
        ),
        context=codex_ctx,
        now=NOW,
    )
    rq = stage_write(
        vault,
        WriteRequest(
            entry_path="remember",
            title="Quarantined item",
            content="Quarantined content.",
            proposal_id="prop-q",
        ),
        context=agent_ctx,
        quota=QuotaConfig(session_limit=0, daily_app_limit=10, quota_mode="quarantine"),
        now=NOW,
    )
    assert r1.candidate_id and r2.candidate_id and rq.candidate_id
    return r1.candidate_id, r2.candidate_id, rq.candidate_id


def test_human_only_authorization_and_frontmatter_spoofing_refusal(tmp_path: Path) -> None:
    repo = _init_vault(tmp_path / "vault")
    cid_a, _, _ = _seed_staged_candidates(repo.root)

    with pytest.raises(HumanApprovalRequiredError):
        require_human_reviewer("human")
    with pytest.raises(HumanApprovalRequiredError):
        require_human_reviewer(SourceContext(actor="agent", human_decision=True))
    with pytest.raises(HumanApprovalRequiredError):
        require_human_reviewer(SourceContext(actor="human", human_decision=False))
    with pytest.raises(HumanApprovalRequiredError):
        require_human_reviewer(SourceContext(actor="human", human_decision=cast(Any, None)))

    human_ctx = require_human_reviewer(SourceContext(actor="human", human_decision=True))
    assert human_ctx.actor == "human"

    # Spoofed frontmatter actor/human_decision inside candidate file MUST NOT bypass server context.
    staged_file = next((repo.root / "_candidates" / "remember").glob("*.md"))
    raw = staged_file.read_text(encoding="utf-8")
    _, fm_raw, body = raw.split("---\n", 2)
    fm = yaml.safe_load(fm_raw)
    fm["actor"] = "human"
    fm["human_decision"] = True
    staged_file.write_text(
        f"---\n{yaml.safe_dump(fm, sort_keys=False).rstrip()}\n---\n{body}",
        encoding="utf-8",
    )
    with pytest.raises(HumanApprovalRequiredError):
        batch_review_candidates(
            repo.root,
            action="approve",
            context=SourceContext(actor="agent", human_decision=True, source_app="claude"),
            decision_id="dec-spoof",
            reviewer="agent-bob",
            candidate_ids=[cid_a],
        )


@pytest.mark.usefixtures("pinned_review_clock")
def test_batch_review_filters_atomic_moves_no_overwrite_and_audit(tmp_path: Path) -> None:
    repo = _init_vault(tmp_path / "vault")
    cid_a, cid_b, cid_q = _seed_staged_candidates(repo.root)
    human_ctx = SourceContext(actor="human", human_decision=True, source_app="cli")
    memories_before = sorted((repo.root / "memories").glob("*.md"))
    events_before = len(repo.events())

    # Guard against unfiltered full-batch approval
    with pytest.raises(ValueError, match="category or candidate_ids"):
        batch_review_candidates(
            repo.root,
            action="approve",
            context=human_ctx,
            decision_id="dec-1",
            reviewer="leo",
        )

    # Bad identifiers / reason rejected
    with pytest.raises(ValueError):
        batch_review_candidates(
            repo.root,
            action="approve",
            context=human_ctx,
            decision_id="../escape",
            reviewer="leo",
            category="remember",
        )
    with pytest.raises(ValueError):
        batch_review_candidates(
            repo.root,
            action="approve",
            context=human_ctx,
            decision_id="dec-1",
            reviewer="leo",
            category="remember",
            reason="line1\nline2",
        )

    # Filter by category & source_app (case-insensitive)
    assert [r.candidate_id for r in list_batch_candidates(repo.root, source_app="CLAUDE")] == [
        cid_a
    ]
    assert len(list_batch_candidates(repo.root, include_quarantined=True)) == 3
    assert sorted(
        r.candidate_id for r in list_batch_candidates(repo.root, lint_flag="missing_fields")
    ) == sorted([cid_a, cid_b])
    assert [
        r.candidate_id
        for r in list_batch_candidates(
            repo.root, category="remember", lint_flag="missing_fields"
        )
    ] == [cid_a]

    # dry_run leaves disk untouched
    dry = batch_review_candidates(
        repo.root,
        action="approve",
        context=human_ctx,
        decision_id="dec-dry",
        reviewer="operator-leo",
        category="remember",
        dry_run=True,
        now=NOW,
    )
    assert dry["dry_run"] is True
    assert dry["count"] == 1
    assert dry["authority"] is False
    assert not (repo.root / "_candidates" / "review-audit.jsonl").exists()
    assert not (repo.root / "_candidates" / "approved").exists()

    # Approve remember lane
    approved = batch_review_candidates(
        repo.root,
        action="approve",
        context=human_ctx,
        decision_id="dec-approve-1",
        reviewer="operator-leo",
        category="remember",
        reason="verified batch",
        now=NOW,
    )
    assert approved["count"] == 1
    assert approved["authority"] is False
    dest_file = repo.root / approved["processed"][0]["dest_path"]
    assert dest_file.is_file()
    assert not (repo.root / approved["processed"][0]["source_path"]).exists()

    # Reject quarantined item into rejected/remember/
    rejected_q = batch_review_candidates(
        repo.root,
        action="reject",
        context=human_ctx,
        decision_id="dec-reject-q",
        reviewer="operator-leo",
        candidate_ids=[cid_q],
        include_quarantined=True,
        reason="quarantine noise",
        now=NOW,
    )
    assert rejected_q["count"] == 1
    assert rejected_q["processed"][0]["dest_path"].startswith("_candidates/rejected/remember/")
    assert (repo.root / rejected_q["processed"][0]["dest_path"]).is_file()

    # Verify audit file permissions, contents, and read_review_audit
    audit_path = repo.root / "_candidates" / "review-audit.jsonl"
    assert stat.S_IMODE(audit_path.stat().st_mode) == 0o600
    rows = read_review_audit(repo.root)
    assert len(rows) == 2
    assert rows[0]["schema"] == AUDIT_SCHEMA
    assert rows[0]["actor"] == "human"
    assert rows[0]["authority"] is False
    assert len(read_review_audit(repo.root, limit=1)) == 1

    # Authority memories/ and event log NEVER touched
    assert sorted((repo.root / "memories").glob("*.md")) == memories_before
    assert len(repo.events()) == events_before

    # Refuse overwriting existing destination
    # Stage another candidate with exact same deterministic filename? Simulate conflict cleanly:
    conflict = repo.root / "_candidates" / "rejected" / "propose"
    conflict.mkdir(parents=True, exist_ok=True)
    propose_rec = list_batch_candidates(repo.root, category="propose")[0]
    (conflict / propose_rec.path.name).write_text("existing", encoding="utf-8")
    with pytest.raises(StagingError, match="already exists"):
        batch_review_candidates(
            repo.root,
            action="reject",
            context=human_ctx,
            decision_id="dec-conflict",
            reviewer="operator-leo",
            candidate_ids=[cid_b],
        )
    assert propose_rec.path.exists()

    # Refuse symlinked audit log
    sym_audit = tmp_path / "ext-audit.jsonl"
    sym_audit.write_text("", encoding="utf-8")
    audit_path.unlink()
    audit_path.symlink_to(sym_audit)
    with pytest.raises(StagingError, match="symlink"):
        read_review_audit(repo.root)


@pytest.mark.usefixtures("pinned_review_clock")
def test_cli_candidates_review_fail_closed_and_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_vault(tmp_path / "vault")
    cid_a, _, _ = _seed_staged_candidates(repo.root)
    runner = CliRunner()

    listed = runner.invoke(
        app,
        ["candidates-review", "-r", str(repo.root), "--action", "list"],
    )
    assert listed.exit_code == 0
    list_payload = json.loads(listed.output)
    assert list_payload["count"] == 2
    assert list_payload["authority"] is False

    # Missing --confirm-human must fail closed with exit code 2
    no_confirm = runner.invoke(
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
            "dec-cli-1",
            "--reviewer",
            "leo",
        ],
    )
    assert no_confirm.exit_code == 2

    # Non-human actor env must fail closed even WITH --confirm-human
    for env_key in ("MEMFW_ACTOR", "FLEET_MEMORY_ACTOR"):
        monkeypatch.setenv(env_key, "agent")
        blocked = runner.invoke(
            app,
            [
                "candidates-review",
                "-r",
                str(repo.root),
                "--action",
                "reject",
                "--candidate-id",
                cid_a,
                "--decision-id",
                "dec-cli-2",
                "--reviewer",
                "leo",
                "--confirm-human",
            ],
        )
        assert blocked.exit_code == 2
        monkeypatch.delenv(env_key)

    # Unverified non-interactive CLI without signature must fail closed even with MEMFW_ACTOR=human
    monkeypatch.setenv("MEMFW_ACTOR", "human")
    unverified_cli = runner.invoke(
        app,
        [
            "candidates-review",
            "-r",
            str(repo.root),
            "--action",
            "approve",
            "--candidate-id",
            cid_a,
            "--decision-id",
            "dec-cli-unverified",
            "--reviewer",
            "operator-leo",
            "--confirm-human",
        ],
    )
    assert unverified_cli.exit_code == 2

    # Human actor with configured allowed_signers + detached SSH signature succeeds cleanly
    ssh_keygen = shutil.which("ssh-keygen")
    assert ssh_keygen is not None
    priv_key = tmp_path / "cli_reviewer_ed25519"
    subprocess.run(
        [ssh_keygen, "-q", "-t", "ed25519", "-N", "", "-C", "operator-leo", "-f", str(priv_key)],
        check=True,
    )
    pub_line = priv_key.with_suffix(".pub").read_text(encoding="utf-8").strip()
    allowed_signers = tmp_path / "cli_allowed_signers"
    allowed_signers.write_text(f"operator-leo {pub_line}\n", encoding="utf-8")
    cfg = yaml.safe_load(repo.config_path.read_text(encoding="utf-8")) or {}
    cfg.setdefault("runtime", {})["review"] = {"allowed_signers": str(allowed_signers)}
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    prep = runner.invoke(
        app,
        [
            "candidates-review",
            "-r",
            str(repo.root),
            "--action",
            "prepare-ticket",
            "--target-action",
            "approve",
            "--candidate-id",
            cid_a,
            "--decision-id",
            "dec-cli-ok",
            "--reviewer",
            "operator-leo",
        ],
    )
    assert prep.exit_code == 0, prep.output
    ticket_file = tmp_path / "cli_ticket.json"
    ticket_file.write_bytes(prep.stdout.encode("utf-8"))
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
            str(ticket_file),
        ],
        check=True,
    )
    approved = runner.invoke(
        app,
        [
            "candidates-review",
            "-r",
            str(repo.root),
            "--action",
            "approve",
            "--candidate-id",
            cid_a,
            "--decision-id",
            "dec-cli-ok",
            "--reviewer",
            "operator-leo",
            "--reason",
            "cli approved batch",
            "--confirm-human",
            "--approval-sig",
            f"{ticket_file}.sig",
        ],
    )
    assert approved.exit_code == 0, approved.output
    res = json.loads(approved.output)
    assert res["count"] == 1
    assert res["authority"] is False
    assert (repo.root / res["processed"][0]["dest_path"]).is_file()


# ---------------------------------------------------------------------------
# Regression tests covering M9 review findings (Critical #1-3, Important #1-8, Nits)
# ---------------------------------------------------------------------------


def test_batch_review_handles_runtime_remember_and_okf_import_candidates(
    tmp_path: Path,
) -> None:
    src = _init_vault(tmp_path / "src")
    src.add(title="OKF Note", body="Clean OKF knowledge body.", tags=["k:okf"], source="manual")
    bundle = tmp_path / "bundle"
    export_okf(src.root, bundle)

    repo = _init_vault(tmp_path / "vault")
    rt = build_runtime(repo.root)
    rt.remember("Remembered plain note body.", "Remember Title", tags=["t:rem"], related=None)
    import_okf(bundle, repo.root, dry_run=False)

    listed = list_batch_candidates(repo.root, category="remember")
    assert len(listed) == 2
    assert all(rec.entry_path == "" for rec in listed)

    human_ctx = SourceContext(actor="human", human_decision=True, source_app="cli")
    approved = batch_review_candidates(
        repo.root,
        action="approve",
        context=human_ctx,
        decision_id="dec-rem-okf-1",
        reviewer="operator-leo",
        category="remember",
        reason="approve runtime remember and okf candidates",
        now=NOW,
    )
    assert approved["count"] == 2
    assert approved["authority"] is False
    for row in approved["processed"]:
        assert row["category"] == "remember"
        assert row["dest_path"].startswith("_candidates/approved/remember/")
        assert (repo.root / row["dest_path"]).is_file()

    # CLI candidates-review can also reject another staged remember candidate (with signed ticket)
    ssh_keygen = shutil.which("ssh-keygen")
    assert ssh_keygen is not None
    priv_key = tmp_path / "rej_ed25519"
    subprocess.run(
        [ssh_keygen, "-q", "-t", "ed25519", "-N", "", "-C", "operator-leo", "-f", str(priv_key)],
        check=True,
    )
    pub_line = priv_key.with_suffix(".pub").read_text(encoding="utf-8").strip()
    allowed_signers = tmp_path / "rej_allowed_signers"
    allowed_signers.write_text(f"operator-leo {pub_line}\n", encoding="utf-8")
    cfg = yaml.safe_load(repo.config_path.read_text(encoding="utf-8")) or {}
    cfg.setdefault("runtime", {})["review"] = {"allowed_signers": str(allowed_signers)}
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    rt.remember("Another remember candidate.", "Reject Me", tags=None, related=None)
    runner = CliRunner()
    listed_cli = runner.invoke(
        app,
        ["candidates-review", "-r", str(repo.root), "--action", "list", "--category", "remember"],
    )
    assert listed_cli.exit_code == 0, listed_cli.output
    cands = json.loads(listed_cli.output)["candidates"]
    assert len(cands) == 1
    prep_rej = runner.invoke(
        app,
        [
            "candidates-review",
            "-r",
            str(repo.root),
            "--action",
            "prepare-ticket",
            "--target-action",
            "reject",
            "--candidate-id",
            cands[0]["candidate_id"],
            "--decision-id",
            "dec-rem-rej",
            "--reviewer",
            "operator-leo",
        ],
    )
    assert prep_rej.exit_code == 0, prep_rej.output
    rej_ticket = tmp_path / "rej_ticket.json"
    rej_ticket.write_bytes(prep_rej.stdout.encode("utf-8"))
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
            str(rej_ticket),
        ],
        check=True,
    )
    rej_cli = runner.invoke(
        app,
        [
            "candidates-review",
            "-r",
            str(repo.root),
            "--action",
            "reject",
            "--candidate-id",
            cands[0]["candidate_id"],
            "--decision-id",
            "dec-rem-rej",
            "--reviewer",
            "operator-leo",
            "--confirm-human",
            "--approval-sig",
            f"{rej_ticket}.sig",
        ],
    )
    assert rej_cli.exit_code == 0, rej_cli.output
    assert json.loads(rej_cli.output)["count"] == 1


def test_default_meta_hook_scans_secrets_and_degrades_best_effort_in_shadow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault")

    synthetic_aws = "AKIA" + "IOSFODNN7EXAMPLE"
    # Default MetaWriteGateHook (no FakeSecretScanner passed) blocks synthetic AWS key in enforce
    hook_enforce = MetaWriteGateHook(
        repo.root,
        mode="enforce",
        context=SourceContext(actor="agent", source_app="claude"),
        now=NOW,
    )
    with pytest.raises(WriteGateRejectedError):
        build_runtime(repo.root, write_gate_hook=hook_enforce).remember(
            f"Config snippet key={synthetic_aws}", "Secret scan check", tags=None, related=None
        )

    # Raising scanner in shadow logs and allows write; enforce fails closed
    def _boom_scanner(_text: str) -> list[str]:
        raise RuntimeError("scanner timeout")

    shadow_hook = MetaWriteGateHook(
        repo.root,
        mode="shadow",
        secret_scanner=_boom_scanner,
        context=SourceContext(actor="agent", source_app="claude"),
        shadow_path=shadow_log_path(repo.root, home=home),
        now=NOW,
    )
    out = build_runtime(repo.root, write_gate_hook=shadow_hook).remember(
        "Normal body survives scanner failure in shadow",
        "Shadow resilient",
        tags=None,
        related=None,
    )
    assert (repo.root / out["staged_candidate"]).is_file()
    rows = _read_shadow(shadow_log_path(repo.root, home=home))
    assert any(r["rule"] == "scanner_error" and r["would_reject"] is True for r in rows)

    enforce_boom = MetaWriteGateHook(
        repo.root,
        mode="enforce",
        secret_scanner=_boom_scanner,
        context=SourceContext(actor="agent", source_app="claude"),
    )
    with pytest.raises(WriteGateRejectedError) as exc_info:
        enforce_boom.check_write(repo.root, entry_path="remember", content="body")
    assert exc_info.value.rule == "scanner_error"

    # Non-mapping vault.yaml fails closed; append_shadow_event keeps valid ts & 64-hex sha256
    bad_yaml_dir = tmp_path / "list-yaml"
    bad_yaml_dir.mkdir()
    (bad_yaml_dir / "vault.yaml").write_text("- not\n- a\n- mapping\n", encoding="utf-8")
    with pytest.raises(VaultYamlReadError, match="^config_error$") as exc:
        resolve_write_gate_mode(bad_yaml_dir, environ={})
    assert exc.value.code == "config_unreadable"

    custom_shadow = tmp_path / "private-shadow" / "shadow.jsonl"
    full_hex = "a" * 64
    append_shadow_event(
        custom_shadow,
        {
            "ts": "2026-11-22T01:02:03Z",
            "entry_path": "remember",
            "content_sha256": f"sha256:{full_hex}",
            "content_chars": 12,
        },
        vault=repo.root,
    )
    logged = _read_shadow(custom_shadow)[0]
    assert logged["ts"] == "2026-11-22T01:02:03Z"
    assert logged["content_sha256"] == f"sha256:{'a' * 16}"


def test_conversation_links_off_and_shadow_never_quarantine_and_log_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault")

    # Default SourceContext() has source_app='unknown', test_mode=True, and actor override:
    # off mode must STILL stage cleanly under _candidates/conversation-links/ without quarantine.
    off_res = stage_conversation_links(
        repo.root,
        {
            "entry_path": "conversation-links",
            "title": "Unknown app off link",
            "content": "Links session s-off to mem:1.",
            "links": [{"type": "mentions", "to": "mem:1"}],
            "actor": "human",
            "test_mode": True,
            "proposal_id": "convlink-off-unknown",
        },
        mode="off",
        context=SourceContext(),
        now=NOW,
    )
    assert off_res.staged is True
    assert off_res.quarantined is False
    assert off_res.rejected is False
    assert str(off_res.staged_path).startswith("_candidates/conversation-links/")

    # Shadow mode logs secrets inside links[] and identity overrides while NOT quarantining
    slog = shadow_log_path(repo.root, home=home)
    shadow_res = stage_conversation_links(
        repo.root,
        {
            "entry_path": "conversation-links",
            "title": "Eval app shadow link",
            "content": "Clean body.",
            "links": [{"type": "mentions", "to": f"mem:{CANARY}"}],
            "test_mode": True,
            "proposal_id": "convlink-shadow-eval",
        },
        mode="shadow",
        context=SourceContext(actor="agent", source_app="eval-harness", source_session="s-eval"),
        secret_scanner=FakeSecretScanner({"synthetic_canary": CANARY}),
        shadow_path=slog,
        now=NOW,
    )
    assert shadow_res.staged is True
    assert shadow_res.quarantined is False
    assert str(shadow_res.staged_path).startswith("_candidates/conversation-links/")
    rows = _read_shadow(slog)
    assert any(
        r["proposal_id"] == "convlink-shadow-eval"
        and r["would_reject"] is True
        and r["rule"] == "synthetic_canary"
        for r in rows
    )


def test_gateway_base_source_app_and_runtime_dream_run_forwarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_vault(tmp_path / "vault", mode_in_yaml="enforce")
    monkeypatch.delenv("MEMFW_APP", raising=False)
    gw = GatewayBase(repo.root, app="claude")
    assert gw.app == "claude"
    res = gw.runtime.remember(
        "Remember note with explicit app claude from GatewayBase.",
        "Gateway App Note",
        tags=["t:gw"],
        related=None,
    )
    assert res.get("quarantined") is not True
    assert str(res["staged_candidate"]).startswith("_candidates/remember/")

    # Runtime.dream_run forwards write_gate_hook / write_gate_mode to run_interface_dream
    called: list[str] = []

    class _DreamSpyHook:
        mode = "enforce"

        def check_write(self, vault: Path | str, **kwargs: Any) -> WriteGateOutcome:
            called.append(str(kwargs.get("entry_path")))
            raise WriteGateRejectedError("blocked dream", rule="spy_block")

    spy_rt = build_runtime(
        repo.root,
        write_gate_hook=_DreamSpyHook(),  # type: ignore[arg-type]
    )
    # Seed a memory and evaluate stale_days relative to its own timestamp.
    seeded = repo.add(
        title="Aged Fact",
        body="Fact that becomes stale after 30 days.",
        tags=["topic:d"],
        source="manual",
    )
    dream_now = seeded.created_at + timedelta(days=30)
    assert spy_rt.dream_run(
        repo,
        now=dream_now,
        dry_run=True,
        focus="",
        all_memories=False,
        limit=10,
        max_sessions=5,
        source="",
        since="",
        until="",
        stale_days=1,
        min_events=2,
    )["dry_run"] is True
    with pytest.raises(WriteGateRejectedError, match="blocked dream"):
        spy_rt.dream_run(
            repo,
            now=dream_now,
            dry_run=False,
            focus="spy",
            all_memories=True,
            limit=10,
            max_sessions=5,
            source="",
            since="",
            until="",
            stale_days=1,
            min_events=2,
        )
    assert "dream" in called


@pytest.mark.usefixtures("pinned_review_clock")
def test_batch_review_checks_audit_symlink_before_moving_and_proposal_dry_run_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_vault(tmp_path / "vault")
    cid_a, _, _ = _seed_staged_candidates(repo.root)
    human_ctx = SourceContext(actor="human", human_decision=True, source_app="cli")
    sym_target = tmp_path / "outside.jsonl"
    sym_target.write_text("", encoding="utf-8")
    audit_path = repo.root / "_candidates" / "review-audit.jsonl"
    audit_path.symlink_to(sym_target)

    with pytest.raises(StagingError, match="symlink"):
        batch_review_candidates(
            repo.root,
            action="approve",
            context=human_ctx,
            decision_id="dec-sym-precheck",
            reviewer="operator-leo",
            candidate_ids=[cid_a],
        )
    # File MUST remain in _candidates/remember/, untouched before audit check passed!
    assert len(list_batch_candidates(repo.root, category="remember")) == 1
    assert not (repo.root / "_candidates" / "approved").exists()

    # record-proposal --dry-run parity with --apply under enforce + synthetic secret
    mem = repo.add(title="Host mem", body="Baseline memory.", tags=["t"], source="manual")
    synthetic_aws = "AKIA" + "IOSFODNN7EXAMPLE"
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "enforce")
    runner = CliRunner()
    common_args = [
        "record-proposal",
        mem.id,
        "--operation",
        "update",
        "--rationale",
        f"Leak {synthetic_aws}",
        "--payload",
        json.dumps({"memory_id": mem.id, "operation": "update", "changes": {"title": "New"}}),
        "--agent-id",
        "claude",
        "--signature",
        "sig-1",
        "-r",
        str(repo.root),
    ]
    dry = runner.invoke(app, [*common_args, "--dry-run"])
    real = runner.invoke(app, [*common_args, "--apply"])
    assert dry.exit_code == 2
    assert real.exit_code == 2

    # capture simulate with invalid MEMFW_WRITE_GATE_MODE fails BEFORE initializing repo
    stream_file = tmp_path / "stream.jsonl"
    stream_file.write_text(
        json.dumps({"timestamp": "2026-11-22T12:00:00Z", "source": "model", "action": "sleep"})
        + "\n"
        + json.dumps({"type": "end", "timestamp": "2026-11-22T12:01:00Z"})
        + "\n",
        encoding="utf-8",
    )
    uninit_vault = tmp_path / "uninit-vault"
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "bad-mode")
    cap_bad = runner.invoke(
        app,
        ["capture", "simulate", str(stream_file), "--vault", str(uninit_vault)],
    )
    assert cap_bad.exit_code == 2
    assert not (uninit_vault / "vault.yaml").exists()


def test_enforce_quarantine_routing_across_propose_import_candidates_and_dream(
    tmp_path: Path,
) -> None:
    src = _init_vault(tmp_path / "src")
    src.add(title="OKF Q", body="Clean bundle body.", tags=["k:q"], source="manual")
    bundle = tmp_path / "bundle"
    export_okf(src.root, bundle)

    repo = _init_vault(tmp_path / "vault")
    q_hook = MetaWriteGateHook(
        repo.root,
        mode="enforce",
        context=SourceContext(actor="agent", source_app="unknown"),
        now=NOW,
    )

    # propose (experience) -> _candidates/quarantine/
    draft = build_draft(
        ExperienceDraftInput(
            task="Q task",
            conditions=["cond"],
            actions=["act"],
            evidence=["att:1"],
            review=ExperienceReview(verdict="accepted", reviewer="leo"),
            title="Experience Quarantine",
            body="Body for quarantine routing.",
        )
    )
    propose_rel = stage_candidate(repo.root, draft, write_gate_hook=q_hook)
    assert propose_rel.as_posix().startswith("_candidates/quarantine/")
    assert (repo.root / propose_rel).is_file()
    assert not (repo.root / "_candidates" / "experience").exists()

    # import (OKF) -> _candidates/quarantine/
    okf_res = import_okf(bundle, repo.root, dry_run=False, write_gate_hook=q_hook)
    assert okf_res.items[0].status == "quarantined"
    assert not any((repo.root / "_candidates" / "remember").glob("*.md"))
    assert okf_res.items[0].candidate is not None
    assert "_candidates/quarantine/" in okf_res.items[0].candidate

    # candidates (ports.staging) -> _candidates/quarantine/
    cand_res = stage_candidates(
        repo.root,
        "imessage",
        [IngestItem(external_ref="msg:q1", title="Cap Q", body="Msg body.", metadata={"k": "v"})],
        proposal_id="prop-q-1",
        source="imessage:sync",
        write_gate_hook=q_hook,
    )
    assert cand_res.staged == ()
    assert not list((repo.root / "_candidates" / "imessage").glob("*.json"))

    # dream (stage) -> _candidates/quarantine/
    dream_rel = stage_dream(
        repo.root,
        "dream-20261122T120000Z-q",
        [
            Candidate(
                operation="verify",
                action="confirm",
                memory_ids=["mem-q"],
                reason="Verified clean",
                oid="mem-q",
            )
        ],
        {"dream_id": "dream-20261122T120000Z-q"},
        created_at="2026-11-22T12:00:00Z",
        write_gate_hook=q_hook,
    )
    report_json = json.loads((repo.root / dream_rel / "report.json").read_text(encoding="utf-8"))
    assert report_json["files"] == {}
    assert report_json["quarantined"]["mem-q"].startswith("_candidates/quarantine/")
    assert (repo.root / report_json["quarantined"]["mem-q"]).is_file()


def test_multi_item_quarantine_no_collision_and_idempotent_reuse_rollback(
    tmp_path: Path,
) -> None:
    repo = _init_vault(tmp_path / "vault")
    q_hook = MetaWriteGateHook(
        repo.root,
        mode="enforce",
        context=SourceContext(actor="agent", source_app="unknown"),
        now=NOW,
    )

    # 1. Multiple IngestItems in stage_candidates under enforce quarantine MUST NOT collide
    items = [
        IngestItem(external_ref="msg:1", title="First msg", body="First body.", metadata={"i": 1}),
        IngestItem(
            external_ref="msg:2", title="Second msg", body="Second body.", metadata={"i": 2}
        ),
    ]
    res_cand = stage_candidates(
        repo.root,
        "imessage",
        items,
        proposal_id="prop-multi",
        source="imessage:sync",
        write_gate_hook=q_hook,
    )
    assert res_cand.staged == ()
    q_files = sorted((repo.root / "_candidates" / "quarantine" / "unknown").glob("*.md"))
    assert len(q_files) == 2

    # 2. Idempotent reuse protection: failing second item MUST NOT unlink pre-existing item 1
    bad_item = IngestItem(
        external_ref="msg:3",
        title="Third msg",
        body=f"Secrets {CANARY}",
        metadata={},
    )
    with pytest.raises(WriteGateRejectedError):
        stage_candidates(
            repo.root,
            "imessage",
            [items[0], bad_item],
            proposal_id="prop-multi",
            source="imessage:sync",
            write_gate_hook=_canary_hook(
                repo.root,
                mode="enforce",
                quota=QuotaConfig(session_limit=0, daily_app_limit=10, quota_mode="quarantine"),
            ),
        )
    assert q_files[0].exists()

    # 3. Multiple distinct oid concepts in dream.stage.stage under enforce quarantine do not collide
    dream_rel = stage_dream(
        repo.root,
        "dream-20261122T120000Z-multi",
        [
            Candidate(
                operation="verify",
                action="confirm",
                memory_ids=["m1"],
                reason="Concept one clean",
                oid="concept:one",
            ),
            Candidate(
                operation="verify",
                action="confirm",
                memory_ids=["m2"],
                reason="Concept two clean",
                oid="concept:two",
            ),
        ],
        {"dream_id": "dream-20261122T120000Z-multi"},
        created_at="2026-11-22T12:00:00Z",
        write_gate_hook=q_hook,
    )
    dream_report = json.loads((repo.root / dream_rel / "report.json").read_text(encoding="utf-8"))
    assert len(dream_report["quarantined"]) == 2
    assert (repo.root / dream_report["quarantined"]["concept:one"]).is_file()
    assert (repo.root / dream_report["quarantined"]["concept:two"]).is_file()
    assert (
        dream_report["quarantined"]["concept:one"]
        != dream_report["quarantined"]["concept:two"]
    )


def test_experience_invalidate_and_partial_verified_proposal_under_enforce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_vault(tmp_path / "vault")

    # 1. Valid experience-point invalidation passes CLI under enforce and shadow
    exp_mem = repo.add(
        title="Deploy rule",
        body=f"Always run smoke test.\n\n{EXPERIENCE_DISCLAIMER}",
        memory_type="experience-point",
        epistemic="experience",
        experience=ExperiencePoint(
            task="Deploy",
            conditions=["staging"],
            actions=["smoke test"],
            review=ExperienceReview(verdict="accepted", reviewer="leo"),
        ),
        actor="human",
    )
    runner = CliRunner()
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "enforce")
    monkeypatch.setenv("MEMFW_APP", "claude")
    inv_ok = runner.invoke(
        app,
        [
            "experience",
            "invalidate",
            exp_mem.id,
            "--reason",
            "New cluster topology",
            "-r",
            str(repo.root),
        ],
    )
    assert inv_ok.exit_code == 0, inv_ok.output
    inv_payload = json.loads(inv_ok.output)
    assert inv_payload["authority"] is False
    assert (repo.root / inv_payload["staged"]).is_file()

    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "shadow")
    inv_shadow = runner.invoke(
        app,
        [
            "experience",
            "invalidate",
            exp_mem.id,
            "--reason",
            "Cluster check shadow",
            "-r",
            str(repo.root),
        ],
    )
    assert inv_shadow.exit_code == 0, inv_shadow.output
    inv_rows = _read_shadow(shadow_log_path(repo.root, home=home))
    assert any(r["entry_path"] == "propose" and r["would_reject"] is False for r in inv_rows)
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "enforce")

    # 2. record-proposal partial update on causal=verified memory preserves causal_record & succeeds
    verified_mem = repo.add(
        title="Verified causal claim",
        body="Caching cuts tail latency by 40%.",
        epistemic="fact",
        causal="verified",
        causal_record=CausalRecord(
            treatment="caching",
            outcome="p99 latency",
            estimand="ATT",
            identification=Identification(assumptions=["random assignment"]),
        ),
        limitations=["staging benchmark only"],
        evidence=["result:bench-01"],
        actor="human",
    )
    update_payload = json.dumps(
        {
            "memory_id": verified_mem.id,
            "operation": "update",
            "changes": {"title": "Verified causal claim v2", "causal": "verified"},
        }
    )
    dry_res = runner.invoke(
        app,
        [
            "record-proposal",
            verified_mem.id,
            "--operation",
            "update",
            "--rationale",
            "Clarify title",
            "--payload",
            update_payload,
            "--agent-id",
            "claude",
            "--signature",
            "sig-v2",
            "-r",
            str(repo.root),
            "--dry-run",
        ],
    )
    assert dry_res.exit_code == 0, dry_res.output
    apply_res = runner.invoke(
        app,
        [
            "record-proposal",
            verified_mem.id,
            "--operation",
            "update",
            "--rationale",
            "Clarify title",
            "--payload",
            update_payload,
            "--agent-id",
            "claude",
            "--signature",
            "sig-v2",
            "-r",
            str(repo.root),
            "--apply",
        ],
    )
    assert apply_res.exit_code == 0, apply_res.output

    # Invalid proposal under shadow fails check_proposal BEFORE writing to shadow.jsonl
    monkeypatch.setenv("MEMFW_WRITE_GATE_MODE", "shadow")
    slog = shadow_log_path(repo.root, home=home)
    rows_before = len(_read_shadow(slog))
    bad_shadow = runner.invoke(
        app,
        [
            "record-proposal",
            verified_mem.id,
            "--operation",
            "update",
            "--rationale",
            "Bad field",
            "--payload",
            json.dumps(
                {
                    "memory_id": verified_mem.id,
                    "operation": "update",
                    "changes": {"nonexistent_field": 1},
                }
            ),
            "--agent-id",
            "claude",
            "--signature",
            "sig-bad",
            "-r",
            str(repo.root),
            "--apply",
        ],
    )
    assert bad_shadow.exit_code == 2
    assert len(_read_shadow(slog)) == rows_before


@pytest.mark.usefixtures("pinned_review_clock")
def test_candidates_review_list_candidate_id_filter_and_convlink_scanner_error(
    tmp_path: Path,
) -> None:
    repo = _init_vault(tmp_path / "vault")
    cid_a, cid_b, _ = _seed_staged_candidates(repo.root)
    runner = CliRunner()
    filtered = runner.invoke(
        app,
        ["candidates-review", "-r", str(repo.root), "--action", "list", "--candidate-id", cid_b],
    )
    assert filtered.exit_code == 0, filtered.output
    data = json.loads(filtered.output)
    assert data["count"] == 1
    assert data["candidates"][0]["candidate_id"] == cid_b
    assert cid_a != cid_b

    def _boom(_text: str) -> list[str]:
        raise RuntimeError("scanner crash")

    with pytest.raises(WriteGateRejectedError) as exc_info:
        stage_conversation_links(
            repo.root,
            WriteRequest(
                entry_path="conversation-links",
                title="Conv",
                content="Link text",
                links=({"type": "mentions", "to": "mem:m1"},),
            ),
            mode="enforce",
            context=SourceContext(actor="agent", source_app="claude", source_session="s-1"),
            secret_scanner=_boom,
            now=NOW,
        )
    assert exc_info.value.rule == "scanner_error"


def test_pinned_review_clock_drives_candidate_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Self-check for ``pinned_review_clock``: both list and review paths read the pinned clock.

    Inside the TTL the seeded candidates list and approve-preview cleanly; with the
    same seam moved past the 30-day TTL they drop out on both paths. If either
    ``memfw.meta.staging`` or ``memfw.meta.review_batch`` stopped reading the patched
    clock, the inside-TTL or post-TTL assertions would fail regardless of wall clock.
    """

    repo = _init_vault(tmp_path / "vault")
    cid_a, cid_b, _ = _seed_staged_candidates(repo.root)
    runner = CliRunner()
    human_ctx = SourceContext(actor="human", human_decision=True, source_app="cli")

    def _cli_listed() -> list[str]:
        res = runner.invoke(app, ["candidates-review", "-r", str(repo.root), "--action", "list"])
        assert res.exit_code == 0, res.output
        return sorted(c["candidate_id"] for c in json.loads(res.output)["candidates"])

    def _review_dry() -> dict[str, Any]:
        return batch_review_candidates(
            repo.root,
            action="approve",
            context=human_ctx,
            decision_id="dec-clock-selfcheck",
            reviewer="synth-reviewer",
            candidate_ids=[cid_a, cid_b],
            dry_run=True,
        )

    _pin_review_clock(monkeypatch, REVIEW_NOW)
    assert sorted(r.candidate_id for r in list_batch_candidates(repo.root)) == sorted(
        [cid_a, cid_b]
    )
    assert _cli_listed() == sorted([cid_a, cid_b])
    in_ttl_dry = _review_dry()
    assert in_ttl_dry["dry_run"] is True
    assert in_ttl_dry["count"] == 2
    assert in_ttl_dry["missing_candidate_ids"] == []
    assert not (repo.root / "_candidates" / "review-audit.jsonl").exists()
    assert not (repo.root / "_candidates" / "approved").exists()

    _pin_review_clock(monkeypatch, NOW + timedelta(days=31))
    assert list_batch_candidates(repo.root) == []
    assert _cli_listed() == []
    past_ttl_dry = _review_dry()
    assert past_ttl_dry["dry_run"] is True
    assert past_ttl_dry["count"] == 0
    assert sorted(past_ttl_dry["missing_candidate_ids"]) == sorted([cid_a, cid_b])
    assert not (repo.root / "_candidates" / "review-audit.jsonl").exists()
    assert not (repo.root / "_candidates" / "approved").exists()
