"""Human-only batch candidate review and audit logging (M9)."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from filelock import FileLock

from .staging import (
    _LOCK_NAME,
    CANDIDATES_DIR,
    StagedCandidateRecord,
    StagingError,
    _inside_directory,
    _open_dir_chain,
    _validate_vault_root,
    list_quarantined_candidates,
    list_reviewable_candidates,
)
from .write_gate import ENTRY_PATHS, SourceContext, normalize_source_app

AUDIT_SCHEMA: Final[str] = "candidate-review-decision/1"
APPROVED_DIR: Final[str] = "approved"
REJECTED_DIR: Final[str] = "rejected"
REVIEW_AUDIT_FILENAME: Final[str] = "review-audit.jsonl"

_SAFE_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$")
_O_NOFOLLOW: Final[int] = getattr(os, "O_NOFOLLOW", 0)


class HumanApprovalRequiredError(PermissionError):
    """Raised when a batch review action lacks verified human authorization."""


def require_human_reviewer(context: object) -> SourceContext:
    """Enforce server-constructed ``SourceContext(actor='human', human_decision=True)``.

    Never trusts candidate frontmatter fields to escalate privileges.
    """

    if not isinstance(context, SourceContext):
        raise HumanApprovalRequiredError(
            "batch candidate review requires a SourceContext(actor='human', human_decision=True)"
        )
    if context.actor != "human" or context.human_decision is not True:
        raise HumanApprovalRequiredError(
            "batch candidate review is human-only: agent or unconfirmed actors are forbidden"
        )
    return context


def _validate_identifier(value: object, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a non-empty string")
    if any(ch in value for ch in ("\n", "\r", "/", "\\", "\x00")):
        raise ValueError(f"{field_name} contains forbidden control or path characters")
    cleaned = value.strip()
    if not cleaned or ".." in cleaned or len(cleaned) > 128 or not _SAFE_ID_RE.fullmatch(cleaned):
        raise ValueError(
            f"{field_name} must match identifier rules (1-128 safe chars, no slashes or '..')"
        )
    return cleaned


def _validate_reason(reason: object) -> str:
    if reason is None:
        return ""
    if not isinstance(reason, str):
        raise ValueError("reason must be a string")
    if any(ch in reason for ch in ("\n", "\r", "\x00")):
        raise ValueError("reason must be single-line text without control characters")
    return reason.strip()[:512]


def _utc_iso(now: datetime | None = None) -> str:
    current = (now or datetime.now(UTC)).astimezone(UTC)
    return current.isoformat().replace("+00:00", "Z")


def _fsync_dir_fd(dir_fd: int) -> None:
    try:
        os.fsync(dir_fd)
    except OSError:
        pass


def _effective_entry_path(record: StagedCandidateRecord) -> str:
    """Resolve candidate category from frontmatter or ``_candidates/<lane>/`` parent dir."""

    if record.entry_path in ENTRY_PATHS:
        return record.entry_path
    parts = Path(record.relative_path).parts
    if len(parts) >= 3 and parts[0] == CANDIDATES_DIR and parts[1] in ENTRY_PATHS:
        return parts[1]
    return record.entry_path


def list_batch_candidates(
    vault: Path | str,
    *,
    category: str | None = None,
    source_app: str | None = None,
    lint_flag: str | None = None,
    include_quarantined: bool = False,
    include_expired: bool = False,
    now: datetime | None = None,
) -> list[StagedCandidateRecord]:
    """List verified staged candidates filtered by category, app, or lint flag."""

    if category is not None and category not in ENTRY_PATHS:
        raise ValueError(f"unknown candidate category: {category!r}")

    records = list_reviewable_candidates(
        vault,
        entry_path=category,
        include_expired=include_expired,
        now=now,
    )
    if include_quarantined:
        quarantined = list_quarantined_candidates(
            vault,
            source_app=source_app,
            include_expired=include_expired,
            now=now,
        )
        if category is not None:
            quarantined = [
                rec for rec in quarantined if _effective_entry_path(rec) == category
            ]
        records.extend(quarantined)

    target_app = (
        normalize_source_app(source_app).casefold() if source_app is not None else None
    )
    flag_filter = lint_flag.strip() if isinstance(lint_flag, str) and lint_flag.strip() else None

    filtered: list[StagedCandidateRecord] = []
    for record in records:
        if (
            target_app is not None
            and normalize_source_app(record.source_app).casefold() != target_app
        ):
            continue
        if flag_filter is not None and flag_filter not in record.lint_flags:
            continue
        filtered.append(record)
    return filtered


def _safe_relative_parts(record: StagedCandidateRecord, vault_root: Path) -> tuple[str, ...]:
    if record.path.is_symlink():
        raise StagingError(f"refusing symlinked candidate: {record.relative_path}")
    resolved_vault = vault_root.resolve()
    if not _inside_directory(record.path, resolved_vault):
        raise StagingError(f"candidate escapes vault root: {record.relative_path}")
    try:
        rel = record.path.relative_to(vault_root)
    except ValueError:
        try:
            rel = record.path.resolve().relative_to(resolved_vault)
        except ValueError as exc:
            raise StagingError(f"candidate path is outside vault: {record.relative_path}") from exc
    parts = rel.parts
    if len(parts) < 3 or parts[0] != CANDIDATES_DIR:
        raise StagingError(f"candidate is outside _candidates/: {record.relative_path}")
    if parts[1] in (APPROVED_DIR, REJECTED_DIR):
        raise StagingError(f"candidate is already reviewed: {record.relative_path}")
    return parts


def _open_audit_fd(cand_fd: int) -> int:
    try:
        fd = os.open(
            REVIEW_AUDIT_FILENAME,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | _O_NOFOLLOW,
            0o600,
            dir_fd=cand_fd,
        )
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise StagingError("review-audit.jsonl must not be a symlink") from None
        raise StagingError(f"cannot open review-audit.jsonl: {exc.strerror}") from exc

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise StagingError("review-audit.jsonl must be a regular file")
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
    except Exception:
        os.close(fd)
        raise
    return fd


def _write_audit_fd(fd: int, cand_fd: int, records: Sequence[dict[str, Any]]) -> None:
    if not records:
        return
    lines = [
        json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n" for entry in records
    ]
    payload = "".join(lines).encode("utf-8")
    try:
        view = memoryview(payload)
        written = 0
        while written < len(payload):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise StagingError("short write to review-audit.jsonl")
            written += n
        os.fsync(fd)
    except OSError as exc:
        raise StagingError(f"cannot write review-audit.jsonl: {exc.strerror}") from exc
    _fsync_dir_fd(cand_fd)


def _atomic_move_candidate(
    vault_root: Path,
    src_parts: tuple[str, ...],
    dst_parts: tuple[str, ...],
) -> None:
    """Move a regular non-symlink candidate atomically without overwriting existing destinations."""

    src_dir_parts = src_parts[:-1]
    src_name = src_parts[-1]
    dst_dir_parts = dst_parts[:-1]
    dst_name = dst_parts[-1]

    src_dir_fd = _open_dir_chain(vault_root, src_dir_parts, create=False)
    try:
        try:
            file_fd = os.open(src_name, os.O_RDONLY | _O_NOFOLLOW, dir_fd=src_dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise StagingError(f"refusing symlinked candidate: {src_name}") from None
            raise StagingError(f"cannot open candidate {src_name}: {exc.strerror}") from exc
        try:
            if not stat.S_ISREG(os.fstat(file_fd).st_mode):
                raise StagingError(f"candidate is not a regular file: {src_name}")
        finally:
            os.close(file_fd)

        dst_dir_fd = _open_dir_chain(vault_root, dst_dir_parts, create=True)
        try:
            try:
                os.link(src_name, dst_name, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            except FileExistsError as exc:
                dest_rel = Path(*dst_parts).as_posix()
                raise StagingError(
                    f"destination candidate already exists (refusing overwrite): {dest_rel}"
                ) from exc
            except OSError as exc:
                raise StagingError(
                    f"cannot stage reviewed candidate {dst_name}: {exc.strerror}"
                ) from exc

            try:
                os.unlink(src_name, dir_fd=src_dir_fd)
            except OSError as exc:
                # Best-effort rollback of newly created destination hardlink.
                try:
                    os.unlink(dst_name, dir_fd=dst_dir_fd)
                except OSError:
                    pass
                raise StagingError(
                    f"cannot finalize candidate move for {src_name}: {exc.strerror}"
                ) from exc

            _fsync_dir_fd(dst_dir_fd)
            _fsync_dir_fd(src_dir_fd)
        finally:
            os.close(dst_dir_fd)
    finally:
        os.close(src_dir_fd)


def batch_review_candidates(
    vault: Path | str,
    *,
    action: Literal["approve", "reject"],
    context: object,
    decision_id: str,
    reviewer: str,
    category: str | None = None,
    candidate_ids: Sequence[str] | None = None,
    source_app: str | None = None,
    lint_flag: str | None = None,
    include_quarantined: bool = False,
    include_expired: bool = False,
    reason: str = "",
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Approve or reject staged candidates in bulk into non-authoritative buckets."""

    human_ctx = require_human_reviewer(context)
    if action not in ("approve", "reject"):
        raise ValueError("action must be 'approve' or 'reject'")

    clean_decision_id = _validate_identifier(decision_id, field_name="decision_id")
    clean_reviewer = _validate_identifier(reviewer, field_name="reviewer")
    clean_reason = _validate_reason(reason)

    if category is not None and category not in ENTRY_PATHS:
        raise ValueError(f"unknown candidate category: {category!r}")

    id_filter: set[str] = set()
    if candidate_ids is not None:
        for raw_id in candidate_ids:
            id_filter.add(_validate_identifier(raw_id, field_name="candidate_id"))

    if category is None and not id_filter:
        raise ValueError("must specify at least one of category or candidate_ids")

    vault_root = _validate_vault_root(vault)
    current = (now or datetime.now(UTC)).astimezone(UTC)
    decided_at = _utc_iso(current)

    candidates_path = vault_root / CANDIDATES_DIR
    if candidates_path.is_symlink():
        raise StagingError("_candidates must not be a symlink")
    if dry_run and not candidates_path.exists():
        return {
            "schema": AUDIT_SCHEMA,
            "action": action,
            "decision_id": clean_decision_id,
            "reviewer": clean_reviewer,
            "actor": human_ctx.actor,
            "decided_at": decided_at,
            "dry_run": True,
            "authority": False,
            "count": 0,
            "processed": [],
            "missing_candidate_ids": sorted(id_filter),
        }

    cand_fd = _open_dir_chain(vault_root, (CANDIDATES_DIR,), create=not dry_run)
    try:
        dest_bucket = APPROVED_DIR if action == "approve" else REJECTED_DIR

        def _execute() -> dict[str, Any]:
            matched = list_batch_candidates(
                vault_root,
                category=category,
                source_app=source_app,
                lint_flag=lint_flag,
                include_quarantined=include_quarantined,
                include_expired=include_expired,
                now=current,
            )
            if id_filter:
                matched = [rec for rec in matched if rec.candidate_id in id_filter]

            matched_ids = {rec.candidate_id for rec in matched}
            missing_ids = sorted(id_filter - matched_ids) if id_filter else []

            planned: list[
                tuple[StagedCandidateRecord, tuple[str, ...], tuple[str, ...], dict[str, Any]]
            ] = []
            seen_dests: set[tuple[str, ...]] = set()
            for record in matched:
                effective_category = _effective_entry_path(record)
                if effective_category not in ENTRY_PATHS:
                    raise StagingError(
                        f"unsupported candidate entry_path: {record.entry_path!r}"
                    )
                src_parts = _safe_relative_parts(record, vault_root)
                dst_parts: tuple[str, ...] = (
                    CANDIDATES_DIR,
                    dest_bucket,
                    effective_category,
                    src_parts[-1],
                )
                if dst_parts in seen_dests:
                    raise StagingError(
                        f"duplicate destination filename in batch: {Path(*dst_parts).as_posix()}"
                    )
                seen_dests.add(dst_parts)
                dst_candidate = vault_root / Path(*dst_parts)
                if dst_candidate.is_symlink() or dst_candidate.exists():
                    raise StagingError(
                        f"destination candidate already exists: {Path(*dst_parts).as_posix()}"
                    )
                entry = {
                    "schema": AUDIT_SCHEMA,
                    "decision_id": clean_decision_id,
                    "action": action,
                    "reviewer": clean_reviewer,
                    "actor": human_ctx.actor,
                    "decided_at": decided_at,
                    "category": effective_category,
                    "candidate_id": record.candidate_id,
                    "proposal_id": record.proposal_id,
                    "content_hash": record.content_hash,
                    "source_app": record.source_app,
                    "source_path": Path(*src_parts).as_posix(),
                    "dest_path": Path(*dst_parts).as_posix(),
                    "authority": False,
                    "reason": clean_reason,
                }
                planned.append((record, src_parts, dst_parts, entry))

            if not dry_run and planned:
                audit_fd = _open_audit_fd(cand_fd)
                audit_entries: list[dict[str, Any]] = []
                try:
                    try:
                        for _record, src_parts, dst_parts, entry in planned:
                            _atomic_move_candidate(vault_root, src_parts, dst_parts)
                            audit_entries.append(entry)
                    finally:
                        if audit_entries:
                            _write_audit_fd(audit_fd, cand_fd, audit_entries)
                finally:
                    os.close(audit_fd)

            return {
                "schema": AUDIT_SCHEMA,
                "action": action,
                "decision_id": clean_decision_id,
                "reviewer": clean_reviewer,
                "actor": human_ctx.actor,
                "decided_at": decided_at,
                "dry_run": bool(dry_run),
                "authority": False,
                "count": len(planned),
                "processed": [entry for _rec, _sp, _dp, entry in planned],
                "missing_candidate_ids": missing_ids,
            }

        if dry_run:
            return _execute()
        lock_path = candidates_path / _LOCK_NAME
        if lock_path.is_symlink():
            raise StagingError(f"write gate lock must not be a symlink: {lock_path}")
        lock = FileLock(str(lock_path))
        with lock:
            return _execute()
    finally:
        os.close(cand_fd)


def read_review_audit(
    vault: Path | str,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Read verified ``candidate-review-decision/1`` rows from review-audit JSONL."""

    if limit is not None and limit < 0:
        raise ValueError("limit must be non-negative")

    vault_root = _validate_vault_root(vault)
    candidates_path = vault_root / CANDIDATES_DIR
    if candidates_path.is_symlink():
        raise StagingError("_candidates must not be a symlink")
    if not candidates_path.exists():
        return []

    cand_fd = _open_dir_chain(vault_root, (CANDIDATES_DIR,), create=False)
    try:
        try:
            fd = os.open(REVIEW_AUDIT_FILENAME, os.O_RDONLY | _O_NOFOLLOW, dir_fd=cand_fd)
        except FileNotFoundError:
            return []
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise StagingError("review-audit.jsonl must not be a symlink") from None
            raise StagingError(f"cannot open review-audit.jsonl: {exc.strerror}") from exc

        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                os.close(fd)
                raise StagingError("review-audit.jsonl must be a regular file")
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        except OSError as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            raise StagingError(f"cannot read review-audit.jsonl: {exc.strerror}") from exc
    finally:
        os.close(cand_fd)

    entries: list[dict[str, Any]] = []
    for lineno, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise StagingError(f"corrupt review-audit.jsonl line {lineno}") from exc
        if not isinstance(parsed, dict) or parsed.get("schema") != AUDIT_SCHEMA:
            raise StagingError(f"invalid schema in review-audit.jsonl line {lineno}")
        entries.append(parsed)

    if limit is None:
        return entries
    if limit == 0:
        return []
    return entries[-limit:]


__all__ = [
    "APPROVED_DIR",
    "AUDIT_SCHEMA",
    "REJECTED_DIR",
    "REVIEW_AUDIT_FILENAME",
    "HumanApprovalRequiredError",
    "batch_review_candidates",
    "list_batch_candidates",
    "read_review_audit",
    "require_human_reviewer",
]
