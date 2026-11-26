"""Atomic vault staging, quota counting, review separation, and quarantine cleanup (W0)."""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import yaml
from filelock import FileLock

from .write_gate import (
    ENTRY_PATHS,
    QUARANTINE_TTL_DAYS,
    EntryPath,
    EpistemicValidator,
    QuotaConfig,
    QuotaUsage,
    SecretScanner,
    SourceContext,
    WriteGate,
    WriteRequest,
    body_content_hash,
    coerce_write_request,
    extract_kh_refs_from_text,
    normalize_source_app,
    render_candidate_markdown,
)

CANDIDATES_DIR: Final[str] = "_candidates"
QUARANTINE_DIR: Final[str] = "quarantine"
_LOCK_NAME: Final[str] = ".write-gate.lock"
_DIR_FLAGS: Final[int] = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
)
_ROOT_DIR_FLAGS: Final[int] = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


class StagingError(ValueError):
    """Raised when staging cannot safely open or write under ``_candidates/``."""


@dataclass(frozen=True, slots=True)
class StageResult:
    """Outcome of staging (or rejecting) one write request."""

    staged: bool
    rejected: bool
    quarantined: bool
    authority: bool
    entry_path: EntryPath
    candidate_id: str | None
    proposal_id: str | None
    staged_path: str | None
    reason: str
    rule: str
    hint: str
    quarantine_reasons: tuple[str, ...]
    lint_flags: tuple[str, ...]
    source_app: str
    source_session: str
    source_path: str
    lint_version: str
    validator_version: str
    created_at: str
    recorded_at: str
    expires_at: str | None = None
    idempotent_reuse: bool = False
    rules: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "staged": self.staged,
            "rejected": self.rejected,
            "quarantined": self.quarantined,
            "authority": self.authority,
            "entry_path": self.entry_path,
            "candidate_id": self.candidate_id,
            "proposal_id": self.proposal_id,
            "staged_path": self.staged_path,
            "reason": self.reason,
            "rule": self.rule,
            "rules": list(self.rules),
            "hint": self.hint,
            "quarantine_reasons": list(self.quarantine_reasons),
            "lint_flags": list(self.lint_flags),
            "source_app": self.source_app,
            "source_session": self.source_session,
            "source_path": self.source_path,
            "lint_version": self.lint_version,
            "validator_version": self.validator_version,
            "created_at": self.created_at,
            "recorded_at": self.recorded_at,
        }
        if self.expires_at is not None:
            payload["expires_at"] = self.expires_at
        if self.idempotent_reuse:
            payload["idempotent_reuse"] = True
        return payload


@dataclass(frozen=True, slots=True)
class StagedCandidateRecord:
    """Parsed view of one staged candidate Markdown file."""

    path: Path
    relative_path: str
    candidate_id: str
    proposal_id: str
    entry_path: str
    title: str
    body: str
    content_hash: str
    quarantined: bool
    quarantine_reason: str | None
    source_app: str
    source_session: str
    source_path: str
    lint_version: str
    validator_version: str
    created_at: str
    recorded_at: str
    expires_at: str | None
    expired: bool
    lint_flags: tuple[str, ...]
    kh_refs: tuple[str, ...]
    frontmatter: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "relative_path": self.relative_path,
            "candidate_id": self.candidate_id,
            "proposal_id": self.proposal_id,
            "entry_path": self.entry_path,
            "title": self.title,
            "body": self.body,
            "content_hash": self.content_hash,
            "quarantined": self.quarantined,
            "quarantine_reason": self.quarantine_reason,
            "source_app": self.source_app,
            "source_session": self.source_session,
            "source_path": self.source_path,
            "lint_version": self.lint_version,
            "validator_version": self.validator_version,
            "created_at": self.created_at,
            "recorded_at": self.recorded_at,
            "expires_at": self.expires_at,
            "expired": self.expired,
            "lint_flags": list(self.lint_flags),
            "kh_refs": list(self.kh_refs),
            "authority": False,
        }


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _unique_mapping(
    loader: yaml.SafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise StagingError(f"Duplicate frontmatter key: {key}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping
)


def _slug(text: str, *, fallback: str = "memory", limit: int = 48) -> str:
    cleaned = _SLUG_RE.sub("-", text.lower()).strip("-")
    return cleaned[:limit].strip("-") or fallback


def _safe_quarantine_app_dir(source_app: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", source_app.strip().lower()).strip("._-")
    return cleaned[:64] or "unknown"


def _parse_iso_instant(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt.astimezone(UTC)


def _format_iso(value: Any) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if value is None:
        return ""
    return str(value)


def _inside_directory(path: Path, base: Path) -> bool:
    try:
        path.resolve().relative_to(base.resolve())
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def _validate_vault_root(vault: Path | str) -> Path:
    root = Path(vault).expanduser()
    if not root.is_dir():
        raise StagingError(f"vault directory does not exist: {root}")
    return root


def _open_dir_chain(root: Path, parts: tuple[str, ...], *, create: bool) -> int:
    """Open ``root/<parts>`` via ``O_NOFOLLOW`` descriptors at every child step."""

    try:
        current = os.open(root, _ROOT_DIR_FLAGS)
    except OSError as exc:
        raise StagingError(f"cannot open vault root: {exc.strerror}") from exc

    for part in parts:
        if part in ("", ".", "..") or "/" in part or "\\" in part or "\x00" in part:
            os.close(current)
            raise StagingError(f"unsafe directory component: {part!r}")
        if create:
            try:
                os.mkdir(part, 0o700, dir_fd=current)
            except FileExistsError:
                pass
            except OSError as exc:
                os.close(current)
                raise StagingError(
                    f"cannot create staging directory {part!r}: {exc.strerror}"
                ) from exc
        try:
            next_fd = os.open(part, _DIR_FLAGS, dir_fd=current)
        except OSError as exc:
            os.close(current)
            raise StagingError(
                f"refusing to stage through unsafe path component {part!r}: {exc.strerror}"
            ) from exc
        os.close(current)
        current = next_fd
    return current


def _read_frontmatter_and_body(path: Path) -> tuple[dict[str, Any], str]:
    if path.is_symlink() or not path.is_file():
        raise StagingError(f"candidate must be a regular non-symlink file: {path}")
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise StagingError(f"cannot read candidate {path}: {exc}") from exc
    if not text.startswith("---\n"):
        raise StagingError(f"candidate missing frontmatter: {path}")
    pieces = text.split("---\n", 2)
    if len(pieces) != 3:
        raise StagingError(f"malformed candidate frontmatter: {path}")
    header_raw, body_raw = pieces[1], pieces[2]
    try:
        parsed = yaml.load(header_raw, Loader=_UniqueKeyLoader) or {}
    except yaml.YAMLError as exc:
        raise StagingError(f"invalid candidate YAML: {path}") from exc
    if not isinstance(parsed, dict):
        raise StagingError(f"candidate frontmatter must be a mapping: {path}")
    body = body_raw[1:] if body_raw.startswith("\n") else body_raw
    body = body[:-1] if body.endswith("\n") else body
    return dict(parsed), body


def _is_record_expired(
    frontmatter: Mapping[str, Any],
    *,
    quarantined: bool,
    now: datetime,
    ttl_days: int,
) -> bool:
    if frontmatter.get("applied") is True:
        return False
    if frontmatter.get("expired") is True or frontmatter.get("lifecycle") == "expired":
        return True
    if quarantined and ttl_days == QUARANTINE_TTL_DAYS:
        expires_dt = _parse_iso_instant(frontmatter.get("expires_at"))
        if expires_dt is not None:
            return now >= expires_dt
    base_dt = _parse_iso_instant(frontmatter.get("recorded_at")) or _parse_iso_instant(
        frontmatter.get("created_at")
    )
    if base_dt is None:
        return False
    return now >= base_dt + timedelta(days=ttl_days)


def read_staged_candidate(
    path: Path | str,
    *,
    vault: Path | str | None = None,
    now: datetime | None = None,
    ttl_days: int = QUARANTINE_TTL_DAYS,
) -> StagedCandidateRecord:
    """Parse and hash-verify one staged candidate Markdown file."""

    candidate_path = Path(path)
    current = (now or datetime.now(UTC)).astimezone(UTC)
    frontmatter, body = _read_frontmatter_and_body(candidate_path)
    expected_hash = frontmatter.get("content_hash")
    if not isinstance(expected_hash, str) or not expected_hash:
        raise StagingError(f"candidate missing content_hash: {candidate_path}")
    actual_hash = body_content_hash(body)
    if expected_hash != actual_hash:
        raise StagingError(f"candidate content_hash mismatch: {candidate_path}")

    quarantined = bool(frontmatter.get("quarantined") is True)
    expired = _is_record_expired(
        frontmatter, quarantined=quarantined, now=current, ttl_days=ttl_days
    )
    rel_path = candidate_path.name
    if vault is not None:
        vault_root = Path(vault).expanduser().resolve()
        if not _inside_directory(candidate_path, vault_root):
            raise StagingError(f"candidate resolves outside vault: {candidate_path}")
        rel_path = candidate_path.resolve().relative_to(vault_root).as_posix()

    raw_flags = frontmatter.get("lint_flags")
    lint_flags = (
        tuple(str(item) for item in raw_flags) if isinstance(raw_flags, list) else ()
    )
    raw_kh = frontmatter.get("kh_refs")
    kh_refs = tuple(str(item) for item in raw_kh) if isinstance(raw_kh, list) else ()

    return StagedCandidateRecord(
        path=candidate_path,
        relative_path=rel_path,
        candidate_id=str(frontmatter.get("candidate_id") or candidate_path.stem),
        proposal_id=str(frontmatter.get("proposal_id") or ""),
        entry_path=str(frontmatter.get("entry_path") or ""),
        title=str(frontmatter.get("title") or frontmatter.get("name") or ""),
        body=body,
        content_hash=actual_hash,
        quarantined=quarantined,
        quarantine_reason=(
            str(frontmatter["quarantine_reason"])
            if frontmatter.get("quarantine_reason") is not None
            else None
        ),
        source_app=str(frontmatter.get("source_app") or "unknown"),
        source_session=str(frontmatter.get("source_session") or ""),
        source_path=str(frontmatter.get("source_path") or ""),
        lint_version=str(frontmatter.get("lint_version") or ""),
        validator_version=str(frontmatter.get("validator_version") or ""),
        created_at=_format_iso(frontmatter.get("created_at")),
        recorded_at=_format_iso(frontmatter.get("recorded_at")),
        expires_at=(
            _format_iso(frontmatter.get("expires_at"))
            if frontmatter.get("expires_at") is not None
            else None
        ),
        expired=expired,
        lint_flags=lint_flags,
        kh_refs=kh_refs,
        frontmatter=frontmatter,
    )


def _iter_candidate_files(base_dir: Path, vault_root: Path) -> list[Path]:
    if (
        base_dir.is_symlink()
        or not base_dir.is_dir()
        or not _inside_directory(base_dir, vault_root)
    ):
        return []
    return sorted(base_dir.glob("*.md"))


def _scan_vault_state(
    vault_root: Path,
    *,
    source_app: str,
    source_session: str,
    current: datetime,
    exclude_proposal_id: str | None = None,
) -> tuple[QuotaUsage, list[str], list[str]]:
    """Compute live quota counts (including quarantine) and reviewable duplicate sets."""

    candidates_base = vault_root / CANDIDATES_DIR
    if candidates_base.is_symlink() or not candidates_base.is_dir():
        return QuotaUsage(), [], []

    today_utc = current.astimezone(UTC).date()
    session_count = 0
    daily_app_count = 0
    review_titles: list[str] = []
    review_kh_refs: list[str] = []

    def observe_frontmatter(
        fm: Mapping[str, Any], body: str, *, is_quarantine: bool
    ) -> None:
        nonlocal session_count, daily_app_count
        if exclude_proposal_id is not None and fm.get("proposal_id") == exclude_proposal_id:
            return
        fm_session = str(fm.get("source_session") or "")
        fm_app = str(fm.get("source_app") or "unknown")
        created_dt = _parse_iso_instant(fm.get("created_at")) or _parse_iso_instant(
            fm.get("recorded_at")
        )
        if source_session and fm_session == source_session:
            session_count += 1
        if fm_app == source_app and created_dt is not None and created_dt.date() == today_utc:
            daily_app_count += 1
        if not is_quarantine and not fm.get("quarantined"):
            if not _is_record_expired(
                fm, quarantined=False, now=current, ttl_days=QUARANTINE_TTL_DAYS
            ):
                title = fm.get("title") or fm.get("name")
                if isinstance(title, str) and title.strip():
                    review_titles.append(title.strip())
                raw_kh = fm.get("kh_refs")
                if isinstance(raw_kh, list):
                    for ref in raw_kh:
                        if isinstance(ref, str) and ref.strip():
                            review_kh_refs.append(ref.strip())
                raw_evidence = fm.get("evidence")
                if isinstance(raw_evidence, list):
                    for ref in raw_evidence:
                        if isinstance(ref, str) and ref.strip().lower().startswith("kh:"):
                            review_kh_refs.append(ref.strip())
                raw_links = fm.get("links")
                if isinstance(raw_links, list):
                    for link in raw_links:
                        if isinstance(link, Mapping):
                            target = str(link.get("to") or "").strip()
                            if target.lower().startswith("kh:"):
                                review_kh_refs.append(target)
                review_kh_refs.extend(extract_kh_refs_from_text(body))

    for lane in ENTRY_PATHS:
        lane_dir = candidates_base / lane
        for path in _iter_candidate_files(lane_dir, vault_root):
            try:
                fm, body = _read_frontmatter_and_body(path)
            except StagingError:
                continue
            observe_frontmatter(fm, body, is_quarantine=False)

    quarantine_root = candidates_base / QUARANTINE_DIR
    if (
        not quarantine_root.is_symlink()
        and quarantine_root.is_dir()
        and _inside_directory(quarantine_root, vault_root)
    ):
        for app_dir in sorted(quarantine_root.iterdir()):
            if app_dir.is_symlink() or not app_dir.is_dir():
                continue
            for path in _iter_candidate_files(app_dir, vault_root):
                try:
                    fm, body = _read_frontmatter_and_body(path)
                except StagingError:
                    continue
                observe_frontmatter(fm, body, is_quarantine=True)

    usage = QuotaUsage(session_count=session_count, daily_app_count=daily_app_count)
    return usage, review_titles, review_kh_refs


def count_quota_usage(
    vault: Path | str,
    *,
    source_app: str,
    source_session: str,
    now: datetime | None = None,
) -> QuotaUsage:
    """Count staged + quarantined candidates for ``source_session`` and ``source_app`` today."""

    vault_root = _validate_vault_root(vault)
    current = (now or datetime.now(UTC)).astimezone(UTC)
    usage, _, _ = _scan_vault_state(
        vault_root,
        source_app=normalize_source_app(source_app),
        source_session=source_session,
        current=current,
    )
    return usage


def _deterministic_filename(proposal_id: str) -> str:
    safe_pid = re.sub(r"[^A-Za-z0-9._-]+", "-", proposal_id).strip("-")[:64] or "cand"
    digest = hashlib.sha256(proposal_id.encode("utf-8")).hexdigest()[:8]
    return f"{safe_pid}-{digest}.md"


def _unique_filename(entry_path: EntryPath, title: str, proposal_id: str, stamp: str) -> str:
    title_slug = _slug(title, fallback=entry_path, limit=40)
    safe_pid = re.sub(r"[^A-Za-z0-9._-]+", "-", proposal_id).strip("-")[:32]
    return f"{stamp}-{title_slug}-{safe_pid}.md"


def _atomic_link_file(dir_fd: int, filename: str, text: str) -> None:
    tmp_name = f".{filename}.{uuid.uuid4().hex}.tmp"
    fd: int | None = None
    try:
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=dir_fd,
        )
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            fd = None
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    finally:
        if fd is not None:
            os.close(fd)
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass


def stage_write(
    vault: Path | str,
    raw_request: WriteRequest | Mapping[str, Any],
    *,
    context: SourceContext | None = None,
    gate: WriteGate | None = None,
    quota: QuotaConfig | None = None,
    secret_scanner: SecretScanner | None = None,
    epistemic_validator: EpistemicValidator | None = None,
    now: datetime | None = None,
) -> StageResult:
    """Evaluate and atomically stage one candidate under ``<vault>/_candidates/``."""

    vault_root = _validate_vault_root(vault)
    request = coerce_write_request(raw_request)
    effective_gate = gate or WriteGate(
        secret_scanner=secret_scanner,
        epistemic_validator=epistemic_validator,
        quota=quota,
    )

    ctx = context or SourceContext()
    # Server-only identity/authority fields: never accept overrides from request.
    source_app = normalize_source_app(ctx.source_app)
    current_clock = now or datetime.now(UTC)
    if current_clock.tzinfo is None or current_clock.utcoffset() is None:
        raise StagingError("now must include a timezone")
    current = current_clock.astimezone(UTC)

    if request.created_at is not None:
        if request.created_at.tzinfo is None or request.created_at.utcoffset() is None:
            raise StagingError("created_at must include a timezone")
        quota_clock = request.created_at.astimezone(UTC)
    else:
        quota_clock = current

    raw_session = (
        request.source_session
        if request.source_session is not None and request.source_session.strip()
        else ctx.source_session
    )
    session_key = raw_session.strip() if isinstance(raw_session, str) else ""
    if not session_key:
        session_key = f"local:{os.getpid()}:{quota_clock.strftime('%Y%m%dT%H%M%SZ')}"

    ctx_for_eval = SourceContext(
        source_app=ctx.source_app,
        source_session=session_key,
        source_path=ctx.source_path,
        test_mode=ctx.test_mode,
        actor=ctx.actor,
        human_decision=ctx.human_decision,
        previous_causal=ctx.previous_causal,
        provenance=ctx.provenance,
        validator_version=ctx.validator_version,
        lint_version=ctx.lint_version,
    )
    recorded_at = current.isoformat()

    def _rejected_stage_result(decision: Any) -> StageResult:
        return StageResult(
            staged=False,
            rejected=True,
            quarantined=False,
            authority=False,
            entry_path=decision.entry_path,
            candidate_id=None,
            proposal_id=None,
            staged_path=None,
            reason=decision.reason,
            rule=decision.rule,
            rules=decision.rules,
            hint=decision.hint,
            quarantine_reasons=(),
            lint_flags=(),
            source_app=decision.source_app,
            source_session=decision.source_session,
            source_path=decision.source_path,
            lint_version=decision.lint_version,
            validator_version=decision.validator_version,
            created_at=decision.created_at,
            recorded_at=recorded_at,
            expires_at=None,
        )

    candidates_dir = vault_root / CANDIDATES_DIR
    if not candidates_dir.is_symlink() and not candidates_dir.exists():
        # Pre-evaluate without creating _candidates/ on disk so hard-rejected requests
        # (identity override, secrets, epistemic failures) leave zero disk artifacts.
        pre_decision = effective_gate.evaluate(
            request,
            context=ctx_for_eval,
            usage=QuotaUsage(),
            now=current,
        )
        if pre_decision.rejected:
            return _rejected_stage_result(pre_decision)

    # Ensure _candidates is a safe plain directory before opening the file lock.
    candidates_fd = _open_dir_chain(vault_root, (CANDIDATES_DIR,), create=True)
    os.close(candidates_fd)
    lock = FileLock(str(candidates_dir / _LOCK_NAME))

    with lock:
        usage, existing_titles, existing_kh_refs = _scan_vault_state(
            vault_root,
            source_app=source_app,
            source_session=session_key,
            current=quota_clock,
            exclude_proposal_id=request.proposal_id,
        )
        decision = effective_gate.evaluate(
            request,
            context=ctx_for_eval,
            usage=usage,
            existing_titles=existing_titles,
            existing_kh_refs=existing_kh_refs,
            now=current,
        )
        if decision.rejected:
            return _rejected_stage_result(decision)

        proposal_id = str(decision.frontmatter["proposal_id"])
        if decision.quarantined:
            safe_app = _safe_quarantine_app_dir(decision.source_app)
            parts: tuple[str, ...] = (CANDIDATES_DIR, QUARANTINE_DIR, safe_app)
        else:
            parts = (CANDIDATES_DIR, decision.entry_path)

        if request.proposal_id is not None:
            filename = _deterministic_filename(proposal_id)
        else:
            stamp = current.strftime("%Y%m%dT%H%M%SZ")
            filename = _unique_filename(decision.entry_path, decision.title, proposal_id, stamp)
        candidate_id = filename[:-3]
        rel_staged = Path(*parts, filename).as_posix()
        target_path = vault_root / rel_staged

        dir_fd = _open_dir_chain(vault_root, parts, create=True)
        try:
            if request.proposal_id is not None and target_path.exists():
                existing = read_staged_candidate(target_path, vault=vault_root, now=current)
                if (
                    existing.proposal_id == proposal_id
                    and existing.content_hash == decision.content_hash
                ):
                    return StageResult(
                        staged=True,
                        rejected=False,
                        quarantined=existing.quarantined,
                        authority=False,
                        entry_path=decision.entry_path,
                        candidate_id=existing.candidate_id,
                        proposal_id=existing.proposal_id,
                        staged_path=existing.relative_path,
                        reason=decision.reason,
                        rule="",
                        rules=(),
                        hint="",
                        quarantine_reasons=decision.quarantine_reasons,
                        lint_flags=existing.lint_flags,
                        source_app=existing.source_app,
                        source_session=existing.source_session,
                        source_path=existing.source_path,
                        lint_version=existing.lint_version,
                        validator_version=existing.validator_version,
                        created_at=existing.created_at,
                        recorded_at=existing.recorded_at or recorded_at,
                        expires_at=existing.expires_at,
                        idempotent_reuse=True,
                    )
                raise StagingError(
                    f"candidate {filename} already exists with different content"
                )

            final_fm = dict(decision.frontmatter)
            final_fm["candidate_id"] = candidate_id
            final_fm["recorded_at"] = recorded_at
            rendered_markdown = render_candidate_markdown(final_fm, decision.rendered_body)
            _atomic_link_file(dir_fd, filename, rendered_markdown)
        except FileExistsError as exc:
            raise StagingError(f"candidate file already exists: {rel_staged}") from exc
        finally:
            os.close(dir_fd)

    return StageResult(
        staged=True,
        rejected=False,
        quarantined=decision.quarantined,
        authority=False,
        entry_path=decision.entry_path,
        candidate_id=candidate_id,
        proposal_id=proposal_id,
        staged_path=rel_staged,
        reason=decision.reason,
        rule="",
        rules=(),
        hint="",
        quarantine_reasons=decision.quarantine_reasons if decision.quarantined else (),
        lint_flags=decision.lint_flags,
        source_app=decision.source_app,
        source_session=decision.source_session,
        source_path=decision.source_path,
        lint_version=decision.lint_version,
        validator_version=decision.validator_version,
        created_at=decision.created_at,
        recorded_at=recorded_at,
        expires_at=decision.expires_at,
    )


def list_reviewable_candidates(
    vault: Path | str,
    *,
    entry_path: EntryPath | None = None,
    include_expired: bool = False,
    now: datetime | None = None,
    skipped: list[str] | None = None,
) -> list[StagedCandidateRecord]:
    """List reviewable staged candidates (strictly excluding ``quarantine/``)."""

    vault_root = _validate_vault_root(vault)
    resolved_vault = vault_root.resolve()
    current = (now or datetime.now(UTC)).astimezone(UTC)

    lanes: tuple[EntryPath, ...]
    if entry_path is not None:
        if entry_path not in ENTRY_PATHS:
            raise StagingError(f"entry_path must be one of: {', '.join(ENTRY_PATHS)}")
        lanes = (entry_path,)
    else:
        lanes = ENTRY_PATHS

    candidates_base = vault_root / CANDIDATES_DIR
    if candidates_base.is_symlink() or not candidates_base.is_dir():
        return []

    records: list[StagedCandidateRecord] = []
    for lane in lanes:
        lane_dir = candidates_base / lane
        if lane_dir.is_symlink() or not lane_dir.is_dir():
            continue
        if not _inside_directory(lane_dir, resolved_vault):
            continue
        for path in sorted(lane_dir.glob("*.md")):
            if (
                path.is_symlink()
                or not path.is_file()
                or not _inside_directory(path, resolved_vault)
            ):
                if skipped is not None:
                    skipped.append(path.stem)
                continue
            try:
                record = read_staged_candidate(path, vault=resolved_vault, now=current)
            except StagingError:
                if skipped is not None:
                    skipped.append(path.stem)
                continue
            if record.quarantined:
                continue
            if record.expired and not include_expired:
                continue
            records.append(record)
    return records


def list_quarantined_candidates(
    vault: Path | str,
    *,
    source_app: str | None = None,
    include_expired: bool = True,
    now: datetime | None = None,
    skipped: list[str] | None = None,
) -> list[StagedCandidateRecord]:
    """List candidates isolated under ``_candidates/quarantine/<app>/``."""

    vault_root = _validate_vault_root(vault)
    resolved_vault = vault_root.resolve()
    current = (now or datetime.now(UTC)).astimezone(UTC)

    quarantine_root = vault_root / CANDIDATES_DIR / QUARANTINE_DIR
    if quarantine_root.is_symlink() or not quarantine_root.is_dir():
        return []
    if not _inside_directory(quarantine_root, resolved_vault):
        return []

    target_app_dir: str | None = None
    if source_app is not None:
        target_app_dir = _safe_quarantine_app_dir(normalize_source_app(source_app))

    records: list[StagedCandidateRecord] = []
    for app_dir in sorted(quarantine_root.iterdir()):
        if app_dir.is_symlink() or not app_dir.is_dir():
            continue
        if target_app_dir is not None and app_dir.name != target_app_dir:
            continue
        if not _inside_directory(app_dir, resolved_vault):
            continue
        for path in sorted(app_dir.glob("*.md")):
            if (
                path.is_symlink()
                or not path.is_file()
                or not _inside_directory(path, resolved_vault)
            ):
                if skipped is not None:
                    skipped.append(path.stem)
                continue
            try:
                record = read_staged_candidate(path, vault=resolved_vault, now=current)
            except StagingError:
                if skipped is not None:
                    skipped.append(path.stem)
                continue
            if record.expired and not include_expired:
                continue
            records.append(record)
    return records


def cleanup_expired_quarantine(
    vault: Path | str,
    *,
    now: datetime | None = None,
    ttl_days: int = QUARANTINE_TTL_DAYS,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Delete expired files inside ``_candidates/quarantine/`` (never elsewhere)."""

    if ttl_days < 0:
        raise StagingError("ttl_days must be non-negative")
    vault_root = _validate_vault_root(vault)
    resolved_vault = vault_root.resolve()
    current = (now or datetime.now(UTC)).astimezone(UTC)
    if current.tzinfo is None or current.utcoffset() is None:
        raise StagingError("now must include a timezone")

    quarantine_root = vault_root / CANDIDATES_DIR / QUARANTINE_DIR
    if quarantine_root.is_symlink():
        raise StagingError("quarantine directory must not be a symlink")
    if not quarantine_root.is_dir():
        return {
            "ttl_days": ttl_days,
            "dry_run": dry_run,
            "deleted": [],
            "expired": [],
            "kept": [],
            "skipped": [],
        }

    candidates_fd = _open_dir_chain(vault_root, (CANDIDATES_DIR,), create=False)
    os.close(candidates_fd)
    lock = FileLock(str(vault_root / CANDIDATES_DIR / _LOCK_NAME))

    deleted: list[str] = []
    expired_list: list[str] = []
    kept: list[str] = []
    skipped: list[str] = []

    with lock:
        for app_dir in sorted(quarantine_root.iterdir()):
            if app_dir.is_symlink() or not app_dir.is_dir() or not _inside_directory(
                app_dir, resolved_vault
            ):
                skipped.append(app_dir.name)
                continue
            app_fd = _open_dir_chain(
                vault_root, (CANDIDATES_DIR, QUARANTINE_DIR, app_dir.name), create=False
            )
            try:
                for path in sorted(app_dir.glob("*.md")):
                    if (
                        path.is_symlink()
                        or not path.is_file()
                        or not _inside_directory(path, resolved_vault)
                    ):
                        skipped.append(path.name)
                        continue
                    try:
                        record = read_staged_candidate(
                            path, vault=resolved_vault, now=current, ttl_days=ttl_days
                        )
                    except StagingError:
                        skipped.append(path.name)
                        continue
                    if record.expired:
                        expired_list.append(record.relative_path)
                        if not dry_run:
                            os.unlink(path.name, dir_fd=app_fd)
                            deleted.append(record.relative_path)
                    else:
                        kept.append(record.relative_path)
            finally:
                os.close(app_fd)

    return {
        "ttl_days": ttl_days,
        "dry_run": dry_run,
        "deleted": deleted,
        "expired": expired_list,
        "kept": kept,
        "skipped": skipped,
    }


__all__ = [
    "CANDIDATES_DIR",
    "QUARANTINE_DIR",
    "StageResult",
    "StagedCandidateRecord",
    "StagingError",
    "cleanup_expired_quarantine",
    "count_quota_usage",
    "list_quarantined_candidates",
    "list_reviewable_candidates",
    "read_staged_candidate",
    "stage_write",
]
