"""Runtime/CLI write-gate wiring across all 6 candidate entry paths (M9)."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, cast

import yaml

from memfw.core.local_data import ensure_private_dir, projection_dir, vault_key
from memfw.history.transcripts import check_private_location
from memfw.ports.write_gate import (
    WRITE_GATE_ENV,
    WRITE_GATE_MODES,
    WriteGateMode,
    WriteGateOutcome,
    WriteGateRejectedError,
)

from .staging import CANDIDATES_DIR, StageResult, StagingError, count_quota_usage, stage_write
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
    coerce_write_request,
    noop_secret_scanner,
    normalize_source_app,
)

SHADOW_SCHEMA: Final[str] = "memory-write-shadow/1"
WIRED_ENTRY_PATHS: Final[tuple[EntryPath, ...]] = ENTRY_PATHS
_VAULT_KEY_RE: Final = re.compile(r"^[a-f0-9]{24}$")


def parse_write_gate_mode(raw: object) -> WriteGateMode:
    """Validate and normalize ``off | shadow | enforce`` (never fails open)."""

    if isinstance(raw, bool) or not isinstance(raw, str):
        raise ValueError("write_gate.mode must be one of: off, shadow, enforce")
    cleaned = raw.strip().lower()
    if cleaned not in WRITE_GATE_MODES:
        raise ValueError("write_gate.mode must be one of: off, shadow, enforce")
    return cast(WriteGateMode, cleaned)


def resolve_write_gate_mode(
    vault: Path | str | None = None,
    *,
    mode: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> WriteGateMode:
    """Resolve mode: arg > ``MEMFW_WRITE_GATE_MODE`` > ``vault.yaml`` > ``off``."""

    if mode is not None:
        return parse_write_gate_mode(mode)

    env = os.environ if environ is None else environ
    env_raw = env.get(WRITE_GATE_ENV)
    if env_raw is not None and env_raw.strip() != "":
        return parse_write_gate_mode(env_raw)

    if vault is not None:
        cfg_path = Path(vault).expanduser() / "vault.yaml"
        if cfg_path.is_symlink():
            raise ValueError("vault.yaml must not be a symlink")
        if cfg_path.is_file():
            try:
                loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
                raise ValueError("vault.yaml is unreadable") from exc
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
                            return parse_write_gate_mode(wg_sec["mode"])

    return "off"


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
    raw_hash = str(event.get("content_sha256") or "")
    hash_clean = (
        raw_hash
        if re.fullmatch(r"sha256:[a-f0-9]{16}", raw_hash)
        else "sha256:" + hashlib.sha256(b"").hexdigest()[:16]
    )

    payload_obj = {
        "schema": SHADOW_SCHEMA,
        "ts": _utc_iso(),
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
        ensure_private_dir(target.parent)
        flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(target, flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise StagingError("shadow log must not be a symlink") from None
        raise StagingError("shadow log cannot be opened") from exc

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise StagingError("shadow log is not a regular file")
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            os.chmod(target, 0o600)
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


def _safe_quota_usage(
    vault: Path,
    *,
    source_app: str,
    source_session: str,
    now: datetime,
) -> QuotaUsage:
    candidates_dir = vault / CANDIDATES_DIR
    if not candidates_dir.is_dir() or candidates_dir.is_symlink():
        return QuotaUsage()
    try:
        return count_quota_usage(
            vault, source_app=source_app, source_session=source_session, now=now
        )
    except StagingError:
        return QuotaUsage()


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
        self.gate = gate or WriteGate(
            secret_scanner=secret_scanner,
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
    ) -> WriteGateOutcome:
        if self.mode == "off":
            return WriteGateOutcome(mode="off", allowed=True)

        vault_root = Path(vault).expanduser()
        current = (self.now or datetime.now(UTC)).astimezone(UTC)
        source_app = normalize_source_app(self.context.source_app)
        effective_session = (source_session or self.context.source_session or "").strip()
        usage = _safe_quota_usage(
            vault_root,
            source_app=source_app,
            source_session=effective_session or f"local:{os.getpid()}",
            now=current,
        )

        decision: GateDecision | None = None
        validation_error = ""
        try:
            req = WriteRequest(
                entry_path=cast(EntryPath, entry_path),
                content=content,
                title=title,
                memory_type=memory_type,
                epistemic=epistemic,
                causal=causal,
                evidence=tuple(evidence),
                privacy=privacy,
                tags=tuple(tags),
                related=tuple(related),
                kh_refs=tuple(kh_refs),
                tenant=tenant,
                proposal_id=proposal_id,
                source_session=source_session,
                source_path=source_path,
            )
            decision = self.gate.evaluate(
                req, context=self.context, usage=usage, now=current
            )
        except WriteValidationError as exc:
            validation_error = str(exc)

        would_reject = bool(validation_error) or (
            decision is not None and decision.rejected
        )
        would_quarantine = decision is not None and decision.quarantined
        rule = "validation_error" if validation_error else (decision.rule if decision else "")
        rules = (
            ("validation_error",)
            if validation_error
            else (decision.rules if decision is not None else ())
        )
        quarantine_reasons = decision.quarantine_reasons if decision is not None else ()
        lint_flags = decision.lint_flags if decision is not None else ()
        reason = validation_error or (
            (decision.hint or decision.reason) if decision is not None else ""
        )

        if self.mode == "shadow":
            self._best_effort_shadow(
                vault_root,
                entry_path=entry_path,
                content=content,
                source_app=source_app,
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

        return WriteGateOutcome(
            mode="enforce",
            allowed=True,
            would_quarantine=would_quarantine,
            quarantined=would_quarantine,
            quarantine_reasons=quarantine_reasons,
            lint_flags=lint_flags,
            reason=reason,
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
        )

    if resolved_mode in ("off", "shadow"):
        # Neither 'off' nor 'shadow' enforces rejection/quarantine; preserve structural
        # server-side frontmatter rendering & symlink-safe staging under conversation-links/.
        passthrough_gate = WriteGate(
            secret_scanner=noop_secret_scanner,
            epistemic_validator=lambda *_args, **_kwargs: None,
            quota=QuotaConfig(
                session_limit=10**9,
                daily_app_limit=10**9,
                hard_quota_limit=None,
                long_content_chars=10**9,
            ),
        )
        return stage_write(
            vault_root, req, context=ctx, gate=passthrough_gate, now=now
        )

    result = stage_write(
        vault_root,
        req,
        context=ctx,
        gate=gate,
        quota=quota,
        secret_scanner=secret_scanner,
        epistemic_validator=epistemic_validator,
        now=now,
    )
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
