"""Runtime/CLI write-gate wiring across all 6 candidate entry paths (M9)."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, cast

import yaml
from filelock import FileLock

from memfw.core.epistemic import EvidenceClass
from memfw.core.local_data import (
    ensure_private_dir,
    open_private_projection_directory,
    projection_dir,
    vault_key,
)
from memfw.core.ops_config import PathInsideVaultError
from memfw.history.redact import make_mature_secret_scanner
from memfw.history.transcripts import check_private_location
from memfw.ports.privacy import privacy_value
from memfw.ports.write_gate import (
    WRITE_GATE_ENV,
    WRITE_GATE_MODE_RANK,
    WriteGateHook,
    WriteGateMode,
    WriteGateOutcome,
    WriteGateRejectedError,
    parse_write_gate_mode_literal,
    register_default_write_gate_factory,
)

from .staging import (
    _LOCK_NAME,
    CANDIDATES_DIR,
    StageResult,
    StagingError,
    _atomic_link_file,
    _deterministic_filename,
    _open_dir_chain,
    _unique_filename,
    _validate_vault_root,
    count_quota_usage,
    read_staged_candidate,
    stage_write,
)
from .write_gate import (
    ENTRY_PATHS,
    EntryPath,
    EpistemicValidator,
    GateDecision,
    QuotaConfig,
    QuotaUsage,
    SecretScanner,
    SourceContext,
    WriteGate,
    WriteRequest,
    WriteValidationError,
    body_content_hash,
    coerce_write_request,
    normalize_source_app,
    render_candidate_body,
    render_candidate_markdown,
)

SHADOW_SCHEMA: Final[str] = "memory-write-shadow/1"
WIRED_ENTRY_PATHS: Final[tuple[EntryPath, ...]] = ENTRY_PATHS
_VAULT_KEY_RE: Final = re.compile(r"^[a-f0-9]{24}$")


def parse_write_gate_mode(raw: object) -> WriteGateMode:
    """Validate and normalize ``off | shadow | enforce`` (never fails open)."""

    return parse_write_gate_mode_literal(raw)


def resolve_write_gate_mode(
    vault: Path | str | None = None,
    *,
    mode: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> WriteGateMode:
    """Resolve effective mode strictly tighten-only: ``max(vault.yaml, env, arg)``."""

    candidates: list[WriteGateMode] = ["off"]
    if mode is not None:
        candidates.append(parse_write_gate_mode(mode))

    env = os.environ if environ is None else environ
    env_raw = env.get(WRITE_GATE_ENV)
    if env_raw is not None and env_raw.strip() != "":
        candidates.append(parse_write_gate_mode(env_raw))

    if vault is not None:
        cfg_path = Path(vault).expanduser() / "vault.yaml"
        try:
            fd = os.open(cfg_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            fd = -1
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError("vault.yaml must not be a symlink") from None
            raise ValueError("vault.yaml is unreadable") from exc
        if fd >= 0:
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("vault.yaml must be a regular file")
                with os.fdopen(fd, "r", encoding="utf-8") as handle:
                    raw_yaml = handle.read()
                loaded = yaml.safe_load(raw_yaml)
            except (OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
                raise ValueError("vault.yaml is unreadable") from exc
            if loaded is not None and not isinstance(loaded, Mapping):
                raise ValueError("vault.yaml must contain a mapping")
            if isinstance(loaded, Mapping):
                runtime_sec = loaded.get("runtime")
                if runtime_sec is not None:
                    if not isinstance(runtime_sec, Mapping):
                        raise ValueError("runtime section in vault.yaml must be a mapping")
                    wg_sec = runtime_sec.get("write_gate")
                    if wg_sec is not None:
                        if not isinstance(wg_sec, Mapping):
                            raise ValueError(
                                "runtime.write_gate in vault.yaml must be a mapping"
                            )
                        if "mode" in wg_sec:
                            candidates.append(parse_write_gate_mode(wg_sec["mode"]))

    return max(candidates, key=lambda item: WRITE_GATE_MODE_RANK[item])


def shadow_log_path(vault: Path | str, *, home: Path | None = None) -> Path:
    """Default private location of ``shadow.jsonl`` outside the vault/git tree."""

    return projection_dir("write-gate", home=home) / vault_key(vault) / "shadow.jsonl"


def _utc_iso(now: datetime | None = None) -> str:
    value = now if now is not None else datetime.now(UTC)
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _refuse_symlink(path: Path) -> Path:
    expanded = path.expanduser()
    try:
        info = os.lstat(expanded)
    except FileNotFoundError:
        return expanded
    except OSError as exc:
        raise StagingError("shadow log path is unreadable") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise StagingError("shadow log must be a regular file, not a symlink")
    return expanded


def append_shadow_event(
    path: Path | str,
    event: Mapping[str, Any],
    *,
    vault: Path | None = None,
) -> None:
    """Append one zero-content ``memory-write-shadow/1`` JSON line (0700 dir / 0600 file)."""

    raw = _refuse_symlink(Path(path))
    try:
        target = check_private_location(raw, vault=vault)
    except Exception as exc:
        raise StagingError("shadow log location is unsafe or unreadable") from exc

    vk = str(event.get("vault_key") or "").strip().lower()
    vk_clean = vk if (vk == "" or _VAULT_KEY_RE.fullmatch(vk)) else ""
    ep = str(event.get("entry_path") or "")
    entry_clean = ep if ep in WIRED_ENTRY_PATHS else "remember"
    pid = str(event.get("proposal_id") or "").strip()[:128]
    if "\n" in pid or "\r" in pid or "/" in pid:
        pid = ""
    raw_hash = str(event.get("content_sha256") or "").strip().lower()
    hash_match = re.fullmatch(r"sha256:([a-f0-9]{16,64})", raw_hash)
    hash_clean = (
        f"sha256:{hash_match.group(1)[:16]}"
        if hash_match is not None
        else "sha256:" + hashlib.sha256(b"").hexdigest()[:16]
    )
    raw_ts = str(event.get("ts") or "").strip()
    ts_clean = (
        raw_ts
        if raw_ts
        and "\n" not in raw_ts
        and "\r" not in raw_ts
        and len(raw_ts) <= 64
        and re.fullmatch(r"\d{4}-\d{2}-\d{2}T[0-9:.+-]+Z?", raw_ts)
        else _utc_iso()
    )

    payload_obj = {
        "schema": SHADOW_SCHEMA,
        "ts": ts_clean,
        "vault_key": vk_clean,
        "entry_path": entry_clean,
        "mode": "shadow",
        "source_app": normalize_source_app(str(event.get("source_app") or "unknown")),
        "proposal_id": pid,
        "content_sha256": hash_clean,
        "content_chars": max(0, int(event.get("content_chars") or 0)),
        "would_reject": bool(event.get("would_reject")),
        "would_quarantine": bool(event.get("would_quarantine")),
        "rule": str(event.get("rule") or "")[:64],
        "rules": [str(item)[:64] for item in (event.get("rules") or ())][:16],
        "quarantine_reasons": [
            str(item)[:64] for item in (event.get("quarantine_reasons") or ())
        ][:16],
        "lint_flags": [str(item)[:64] for item in (event.get("lint_flags") or ())][:16],
    }
    encoded = (json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
        "utf-8"
    )

    try:
        flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        if vault is None:
            ensure_private_dir(target.parent)
            fd = os.open(target, flags, 0o600)
        else:
            with open_private_projection_directory(target.parent, vault) as directory_fd:
                fd = os.open(target.name, flags, 0o600, dir_fd=directory_fd)
    except PathInsideVaultError as exc:
        raise StagingError("shadow log location is inside the vault") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise StagingError("shadow log must not be a symlink") from None
        raise StagingError("shadow log cannot be opened") from exc

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise StagingError("shadow log is not a regular file")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            view = memoryview(encoded)
            written = 0
            while written < len(encoded):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise StagingError("short write to shadow log")
                written += n
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError as exc:
        raise StagingError("shadow log could not be written") from exc
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _count_today_proposal_events(
    vault: Path,
    *,
    source_app: str,
    now: datetime,
) -> int:
    """Count accepted ``agent_proposal`` events recorded today for ``source_app``."""

    events_path = vault / "events.jsonl"
    if events_path.is_symlink():
        return 0
    try:
        fd = os.open(events_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return 0
    owned = True
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 33_554_432:
            return 0
        owned = False
        with os.fdopen(fd, "rb") as handle:
            raw_bytes = handle.read()
    except OSError:
        return 0
    finally:
        if owned:
            try:
                os.close(fd)
            except OSError:
                pass

    norm_app = normalize_source_app(source_app)
    today = now.astimezone(UTC).date()
    count = 0
    for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            row = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, Mapping) or row.get("kind") != "agent_proposal":
            continue
        raw_ts = row.get("timestamp")
        if not isinstance(raw_ts, str):
            continue
        try:
            ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            if ts.astimezone(UTC).date() != today:
                continue
        except ValueError:
            continue
        details = row.get("details")
        if not isinstance(details, Mapping):
            continue
        raw_agent = details.get("agent_id")
        if isinstance(raw_agent, str) and normalize_source_app(raw_agent) == norm_app:
            count += 1
    return count


def _safe_quota_usage(
    vault: Path,
    *,
    source_app: str,
    source_session: str,
    now: datetime,
) -> QuotaUsage:
    base_usage = QuotaUsage()
    candidates_dir = vault / CANDIDATES_DIR
    if candidates_dir.is_dir() and not candidates_dir.is_symlink():
        try:
            base_usage = count_quota_usage(
                vault, source_app=source_app, source_session=source_session, now=now
            )
        except StagingError:
            base_usage = QuotaUsage()
    proposal_today = _count_today_proposal_events(vault, source_app=source_app, now=now)
    return QuotaUsage(
        session_count=base_usage.session_count,
        daily_app_count=base_usage.daily_app_count + proposal_today,
    )


class MetaWriteGateHook:
    """Adapter connecting :class:`WriteGate` + ``shadow`` logging to :class:`WriteGateHook`."""

    def __init__(
        self,
        vault: Path | str | None = None,
        *,
        mode: WriteGateMode | None = None,
        environ: Mapping[str, str] | None = None,
        context: SourceContext | None = None,
        gate: WriteGate | None = None,
        quota: QuotaConfig | None = None,
        secret_scanner: SecretScanner | None = None,
        epistemic_validator: EpistemicValidator | None = None,
        shadow_path: Path | None = None,
        now: datetime | None = None,
    ) -> None:
        self.vault = Path(vault).expanduser() if vault is not None else None
        self.mode: WriteGateMode = resolve_write_gate_mode(
            self.vault, mode=mode, environ=environ
        )
        self.context = context or SourceContext.from_env(environ)
        effective_scanner = (
            secret_scanner if secret_scanner is not None else make_mature_secret_scanner()
        )
        self.gate = gate or WriteGate(
            secret_scanner=effective_scanner,
            epistemic_validator=epistemic_validator,
            quota=quota,
        )
        self.shadow_path = shadow_path
        self.now = now

    def check_write(
        self,
        vault: Path | str,
        *,
        entry_path: str,
        content: str,
        title: str | None = None,
        tags: Sequence[str] = (),
        related: Sequence[str] = (),
        privacy: str | None = None,
        tenant: str = "",
        proposal_id: str | None = None,
        memory_type: str | None = None,
        epistemic: str | None = None,
        causal: str = "none",
        evidence: Sequence[str] = (),
        kh_refs: Sequence[str] = (),
        source_session: str | None = None,
        source_path: str | None = None,
        links: Sequence[Mapping[str, Any]] = (),
        target_ids: Sequence[str] = (),
        operation: str | None = None,
        source: str | None = None,
        causal_record: Mapping[str, Any] | None = None,
        limitations: Sequence[str] = (),
        experience: Mapping[str, Any] | None = None,
        open_question: Mapping[str, Any] | None = None,
        valid_to: str | None = None,
        evidence_classes: Mapping[str, Any] | None = None,
        extra: Mapping[str, Any] | None = None,
        actor: str | None = None,
        human_decision: bool | None = None,
        previous_causal: str | None = None,
        provenance: str | None = None,
        source_app: str | None = None,
        test_mode: bool | None = None,
        stage_on_quarantine: bool = False,
    ) -> WriteGateOutcome:
        if self.mode == "off":
            return WriteGateOutcome(mode="off", allowed=True)

        vault_root = Path(vault).expanduser()
        current = (self.now or datetime.now(UTC)).astimezone(UTC)
        compact_ts = current.strftime("%Y%m%dT%H%M%SZ")
        ctx_source_app = normalize_source_app(self.context.source_app)
        raw_session = (source_session or self.context.source_session or "").strip()
        effective_session = raw_session or f"local:{os.getpid()}:{compact_ts}"
        usage = _safe_quota_usage(
            vault_root,
            source_app=ctx_source_app,
            source_session=effective_session,
            now=current,
        )

        decision: GateDecision | None = None
        req: WriteRequest | None = None
        validation_error = ""
        scanner_error = ""
        try:
            typed_evidence_classes = (
                cast(Mapping[str, EvidenceClass], evidence_classes)
                if evidence_classes is not None
                else None
            )
            req = WriteRequest(
                entry_path=cast(EntryPath, entry_path),
                content=content,
                title=title,
                memory_type=memory_type,
                epistemic=epistemic,
                causal=causal,
                causal_record=causal_record,
                limitations=tuple(limitations),
                experience=experience,
                open_question=open_question,
                evidence=tuple(evidence),
                privacy=privacy,
                tags=tuple(tags),
                related=tuple(related),
                kh_refs=tuple(kh_refs),
                links=tuple(links),
                tenant=tenant,
                valid_to=valid_to,
                proposal_id=proposal_id,
                target_ids=tuple(target_ids),
                operation=operation,
                source=source,
                provenance=provenance,
                previous_causal=previous_causal,
                evidence_classes=typed_evidence_classes,
                actor=actor,
                human_decision=human_decision,
                source_app=source_app,
                source_session=effective_session,
                source_path=source_path,
                test_mode=test_mode,
                extra=dict(extra) if extra is not None else {},
            )
            decision = self.gate.evaluate(
                req, context=self.context, usage=usage, now=current
            )
        except WriteValidationError as exc:
            validation_error = str(exc)
        except Exception as exc:
            scanner_error = str(exc) or "write gate evaluation failed"

        would_reject = (
            bool(validation_error)
            or bool(scanner_error)
            or (decision is not None and decision.rejected)
        )
        would_quarantine = decision is not None and decision.quarantined
        if validation_error:
            rule = "validation_error"
            rules: tuple[str, ...] = ("validation_error",)
        elif scanner_error:
            rule = "scanner_error"
            rules = ("scanner_error",)
        elif decision is not None:
            rule = decision.rule
            rules = decision.rules
        else:
            rule = ""
            rules = ()
        quarantine_reasons = decision.quarantine_reasons if decision is not None else ()
        lint_flags = decision.lint_flags if decision is not None else ()
        reason = (
            validation_error
            or scanner_error
            or ((decision.hint or decision.reason) if decision is not None else "")
        )

        if self.mode == "shadow":
            self._best_effort_shadow(
                vault_root,
                entry_path=entry_path,
                content=content,
                source_app=ctx_source_app,
                proposal_id=proposal_id or "",
                would_reject=would_reject,
                would_quarantine=would_quarantine,
                rule=rule,
                rules=rules,
                quarantine_reasons=quarantine_reasons,
                lint_flags=lint_flags,
            )
            return WriteGateOutcome(
                mode="shadow",
                allowed=True,
                would_reject=would_reject,
                would_quarantine=would_quarantine,
                rejected=False,
                quarantined=False,
                rule=rule,
                rules=rules,
                quarantine_reasons=quarantine_reasons,
                lint_flags=lint_flags,
                reason=reason,
            )

        # enforce
        if would_reject:
            outcome = WriteGateOutcome(
                mode="enforce",
                allowed=False,
                would_reject=True,
                rejected=True,
                rule=rule,
                rules=rules,
                lint_flags=lint_flags,
                reason=reason,
            )
            raise WriteGateRejectedError(
                f"write gate rejected ({rule or 'policy'}): {reason}",
                rule=rule,
                outcome=outcome,
            )

        staged_path: str | None = None
        idempotent_reuse = False
        final_quarantined = would_quarantine
        final_q_reasons = quarantine_reasons
        final_lint = lint_flags
        final_reason = reason
        if would_quarantine and stage_on_quarantine and req is not None:
            stage_res = stage_write(
                vault_root,
                req,
                context=self.context,
                gate=self.gate,
                now=current,
            )
            if stage_res.rejected:
                rej_outcome = WriteGateOutcome(
                    mode="enforce",
                    allowed=False,
                    would_reject=True,
                    rejected=True,
                    rule=stage_res.rule,
                    rules=stage_res.rules,
                    lint_flags=stage_res.lint_flags,
                    reason=stage_res.hint or stage_res.reason,
                )
                raise WriteGateRejectedError(
                    f"write gate rejected ({stage_res.rule or stage_res.reason})",
                    rule=stage_res.rule,
                    outcome=rej_outcome,
                )
            staged_path = stage_res.staged_path
            idempotent_reuse = stage_res.idempotent_reuse
            final_quarantined = stage_res.quarantined
            final_q_reasons = stage_res.quarantine_reasons
            final_lint = stage_res.lint_flags
            final_reason = stage_res.hint or stage_res.reason

        return WriteGateOutcome(
            mode="enforce",
            allowed=True,
            would_quarantine=would_quarantine,
            quarantined=final_quarantined,
            quarantine_reasons=final_q_reasons,
            lint_flags=final_lint,
            reason=final_reason,
            staged_path=staged_path,
            idempotent_reuse=idempotent_reuse,
        )

    def _best_effort_shadow(
        self,
        vault_root: Path,
        *,
        entry_path: str,
        content: str,
        source_app: str,
        proposal_id: str,
        would_reject: bool,
        would_quarantine: bool,
        rule: str,
        rules: Sequence[str],
        quarantine_reasons: Sequence[str],
        lint_flags: Sequence[str],
    ) -> None:
        try:
            target = self.shadow_path or shadow_log_path(vault_root)
            digest = hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()[:16]
            append_shadow_event(
                target,
                {
                    "schema": SHADOW_SCHEMA,
                    "ts": _utc_iso(self.now),
                    "vault_key": vault_key(vault_root),
                    "entry_path": entry_path,
                    "source_app": source_app,
                    "proposal_id": proposal_id,
                    "content_sha256": f"sha256:{digest}",
                    "content_chars": len(content),
                    "would_reject": would_reject,
                    "would_quarantine": would_quarantine,
                    "rule": rule,
                    "rules": list(rules),
                    "quarantine_reasons": list(quarantine_reasons),
                    "lint_flags": list(lint_flags),
                },
                vault=vault_root,
            )
        except Exception:
            pass  # best-effort: shadow logging must never block writes


def _stage_conversation_links_passthrough(
    vault: Path,
    req: WriteRequest,
    *,
    context: SourceContext,
    now: datetime | None = None,
) -> StageResult:
    """Stage conversation-links directly into ``_candidates/conversation-links/`` without
    quarantine or write-gate rejection (preserving structural/path/idempotency guarantees).
    """

    vault_root = _validate_vault_root(vault)
    current = (req.created_at or now or datetime.now(UTC)).astimezone(UTC)
    compact_ts = current.strftime("%Y%m%dT%H%M%SZ")
    created_iso = current.isoformat()
    recorded_at = datetime.now(UTC).isoformat()

    raw_title = req.title.strip() if isinstance(req.title, str) and req.title.strip() else None
    title = " ".join(raw_title.split()) if raw_title is not None else "conversation-links candidate"
    rendered_body, _ = render_candidate_body(title, req.content)
    content_hash = body_content_hash(rendered_body)

    source_app = normalize_source_app(context.source_app)
    raw_session = (
        req.source_session
        if req.source_session is not None and req.source_session.strip()
        else context.source_session
    )
    source_session = (raw_session or "").strip() or f"local:{os.getpid()}:{compact_ts}"
    raw_path = (
        req.source_path
        if req.source_path is not None and req.source_path.strip()
        else context.source_path
    )
    source_path = (raw_path or "").strip() or "entry:conversation-links"
    proposal_id = req.proposal_id or f"wg-{uuid.uuid4().hex}"
    resolved_privacy = privacy_value(req.privacy) or "local-private"
    actor = (context.actor or "agent").strip() or "agent"
    provenance = context.provenance or ("human-authored" if actor == "human" else "agent")

    parts = (CANDIDATES_DIR, "conversation-links")
    if req.proposal_id is not None:
        filename = _deterministic_filename(proposal_id)
    else:
        filename = _unique_filename("conversation-links", title, proposal_id, compact_ts)
    candidate_id = filename[:-3]
    rel_staged = Path(*parts, filename).as_posix()

    frontmatter: dict[str, Any] = {
        "name": title,
        "title": title,
        "type": "candidate",
        "lifecycle": "staged",
        "status": "pending",
        "entry_path": "conversation-links",
        "proposal_id": proposal_id,
        "source": req.source or "conversation-links",
        "provenance": provenance,
        "source_app": source_app,
        "source_session": source_session,
        "source_path": source_path,
        "lint_version": context.lint_version,
        "validator_version": context.validator_version,
        "created_at": created_iso,
        "recorded_at": recorded_at,
        "content_hash": content_hash,
        "authority": False,
        "quarantined": False,
        "privacy": resolved_privacy,
        "tenant": req.tenant,
        "tags": list(req.tags),
        "related": list(req.related),
        "links": [dict(link) for link in req.links],
        "kh_refs": list(req.kh_refs),
        "lint_flags": [],
        "candidate_id": candidate_id,
    }

    cand_fd = _open_dir_chain(vault_root, (CANDIDATES_DIR,), create=True)
    os.close(cand_fd)
    lock_path = vault_root / CANDIDATES_DIR / _LOCK_NAME
    if lock_path.is_symlink():
        raise StagingError(f"write gate lock must not be a symlink: {lock_path}")

    with FileLock(str(lock_path)):
        dir_fd = _open_dir_chain(vault_root, parts, create=True)
        try:
            target_path = vault_root / rel_staged
            if req.proposal_id is not None and target_path.exists():
                existing = read_staged_candidate(target_path, vault=vault_root, now=current)
                if (
                    existing.proposal_id == proposal_id
                    and existing.content_hash == content_hash
                ):
                    return StageResult(
                        staged=True,
                        rejected=False,
                        quarantined=False,
                        authority=False,
                        entry_path="conversation-links",
                        candidate_id=existing.candidate_id,
                        proposal_id=existing.proposal_id,
                        staged_path=existing.relative_path,
                        reason="",
                        rule="",
                        rules=(),
                        hint="",
                        quarantine_reasons=(),
                        lint_flags=(),
                        source_app=existing.source_app,
                        source_session=existing.source_session,
                        source_path=existing.source_path,
                        lint_version=existing.lint_version,
                        validator_version=existing.validator_version,
                        created_at=existing.created_at,
                        recorded_at=existing.recorded_at,
                        expires_at=existing.expires_at,
                        idempotent_reuse=True,
                    )
            markdown = render_candidate_markdown(frontmatter, rendered_body)
            _atomic_link_file(dir_fd, filename, markdown)
        except FileExistsError as exc:
            raise StagingError(f"candidate file already exists: {rel_staged}") from exc
        finally:
            os.close(dir_fd)

    return StageResult(
        staged=True,
        rejected=False,
        quarantined=False,
        authority=False,
        entry_path="conversation-links",
        candidate_id=candidate_id,
        proposal_id=proposal_id,
        staged_path=rel_staged,
        reason="",
        rule="",
        rules=(),
        hint="",
        quarantine_reasons=(),
        lint_flags=(),
        source_app=source_app,
        source_session=source_session,
        source_path=source_path,
        lint_version=context.lint_version,
        validator_version=context.validator_version,
        created_at=created_iso,
        recorded_at=recorded_at,
    )


def stage_conversation_links(
    vault: Path | str,
    raw_request: WriteRequest | Mapping[str, Any],
    *,
    mode: WriteGateMode | None = None,
    environ: Mapping[str, str] | None = None,
    context: SourceContext | None = None,
    gate: WriteGate | None = None,
    quota: QuotaConfig | None = None,
    secret_scanner: SecretScanner | None = None,
    epistemic_validator: EpistemicValidator | None = None,
    shadow_path: Path | None = None,
    now: datetime | None = None,
) -> StageResult:
    """Wired entry point for ``conversation-links`` respecting ``off|shadow|enforce``."""

    vault_root = Path(vault).expanduser()
    resolved_mode = resolve_write_gate_mode(vault_root, mode=mode, environ=environ)
    req = coerce_write_request(raw_request)
    if req.entry_path != "conversation-links":
        raise WriteValidationError(
            "stage_conversation_links requires entry_path='conversation-links'"
        )

    ctx = context or SourceContext.from_env(environ)
    if resolved_mode == "shadow":
        hook = MetaWriteGateHook(
            vault_root,
            mode="shadow",
            environ=environ,
            context=ctx,
            gate=gate,
            quota=quota,
            secret_scanner=secret_scanner,
            epistemic_validator=epistemic_validator,
            shadow_path=shadow_path,
            now=now,
        )
        hook.check_write(
            vault_root,
            entry_path=req.entry_path,
            content=req.content,
            title=req.title,
            tags=req.tags,
            related=req.related,
            privacy=req.privacy,
            tenant=req.tenant,
            proposal_id=req.proposal_id,
            memory_type=req.memory_type,
            epistemic=req.epistemic,
            causal=req.causal,
            evidence=req.evidence,
            kh_refs=req.kh_refs,
            source_session=req.source_session,
            source_path=req.source_path,
            links=req.links,
            target_ids=req.target_ids,
            operation=req.operation,
            source=req.source,
            causal_record=req.causal_record,
            limitations=req.limitations,
            experience=req.experience,
            open_question=req.open_question,
            valid_to=req.valid_to,
            evidence_classes=req.evidence_classes,
            extra=req.extra,
            actor=req.actor,
            human_decision=req.human_decision,
            previous_causal=req.previous_causal,
            provenance=req.provenance,
            source_app=req.source_app,
            test_mode=req.test_mode,
        )

    if resolved_mode in ("off", "shadow"):
        return _stage_conversation_links_passthrough(
            vault_root, req, context=ctx, now=now
        )

    effective_scanner = (
        secret_scanner if secret_scanner is not None else make_mature_secret_scanner()
    )
    try:
        result = stage_write(
            vault_root,
            req,
            context=ctx,
            gate=gate,
            quota=quota,
            secret_scanner=effective_scanner,
            epistemic_validator=epistemic_validator,
            now=now,
        )
    except (WriteValidationError, WriteGateRejectedError, StagingError):
        raise
    except Exception as exc:
        err_outcome = WriteGateOutcome(
            mode="enforce",
            allowed=False,
            would_reject=True,
            rejected=True,
            rule="scanner_error",
            rules=("scanner_error",),
            reason=str(exc) or "write gate evaluation failed",
        )
        raise WriteGateRejectedError(
            f"write gate rejected (scanner_error): {err_outcome.reason}",
            rule="scanner_error",
            outcome=err_outcome,
        ) from exc
    if result.rejected:
        outcome = WriteGateOutcome(
            mode="enforce",
            allowed=False,
            would_reject=True,
            rejected=True,
            rule=result.rule,
            rules=result.rules,
            lint_flags=result.lint_flags,
            reason=result.hint or result.reason,
        )
        raise WriteGateRejectedError(
            f"write gate rejected ({result.rule or result.reason})",
            rule=result.rule,
            outcome=outcome,
        )
    return result


def _default_hook_for_vault(vault: Path | str) -> WriteGateHook:
    return MetaWriteGateHook(vault)


register_default_write_gate_factory(_default_hook_for_vault)


__all__ = [
    "SHADOW_SCHEMA",
    "WIRED_ENTRY_PATHS",
    "MetaWriteGateHook",
    "append_shadow_event",
    "parse_write_gate_mode",
    "resolve_write_gate_mode",
    "shadow_log_path",
    "stage_conversation_links",
]
