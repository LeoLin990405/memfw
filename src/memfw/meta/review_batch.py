"""Human-only batch candidate review and audit logging (M9)."""

from __future__ import annotations

import base64
import binascii
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

import yaml
from filelock import FileLock

from memfw.core.local_data import vault_key
from memfw.ports.staging import TRASH_DIR

from .staging import (
    _LOCK_NAME,
    CANDIDATES_DIR,
    QUARANTINE_DIR,
    StagedCandidateRecord,
    StagingError,
    _inside_directory,
    _open_dir_chain,
    _UniqueKeyLoader,
    _validate_vault_root,
    list_quarantined_candidates,
    list_reviewable_candidates,
)
from .wiring import resolve_write_gate_mode
from .write_gate import ENTRY_PATHS, SourceContext, body_content_hash, normalize_source_app

AUDIT_SCHEMA: Final[str] = "candidate-review-decision/1"
APPROVAL_TICKET_SCHEMA: Final[str] = "candidate-approval-ticket/1"
APPROVAL_SIG_NAMESPACE: Final[str] = "memfw-candidate-review"
APPROVED_DIR: Final[str] = "approved"
REJECTED_DIR: Final[str] = "rejected"
REVIEW_AUDIT_FILENAME: Final[str] = "review-audit.jsonl"
SIGNER_ISOLATION_AUDIT_SCHEMA: Final[str] = "signer-isolation-audit/1"
WARN_SIGNER_ISOLATION_ENV: Final[str] = "MEMFW_WRITE_GATE_WARN_SIGNER_ISOLATION"

_SAFE_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$")
_O_NOFOLLOW: Final[int] = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK: Final[int] = getattr(os, "O_NONBLOCK", 0)
_MAX_SIG_BYTES: Final[int] = 16_384
_MAX_ALLOWED_SIGNERS_BYTES: Final[int] = 1_048_576
_MAX_PRIVATE_KEY_HEADER_BYTES: Final[int] = 512
_MAX_SSH_DIR_SCAN_ENTRIES: Final[int] = 64
_MAX_RAW_SCANDIR_ITERATIONS: Final[int] = 1024
_B64_TOKEN_RE: Final = re.compile(r"^[A-Za-z0-9+/]+=*$")
_LEGACY_PEM_PRIVATE_KEY_RE: Final = re.compile(
    rb"-----BEGIN (?:RSA |EC |DSA )PRIVATE KEY-----"
)
_KNOWN_SSH_KEY_TYPES: Final[frozenset[str]] = frozenset(
    {
        "ssh-ed25519",
        "ssh-ed25519-cert-v01@openssh.com",
        "ssh-rsa",
        "ssh-rsa-cert-v01@openssh.com",
        "rsa-sha2-256",
        "rsa-sha2-512",
        "rsa-sha2-256-cert-v01@openssh.com",
        "rsa-sha2-512-cert-v01@openssh.com",
        "ssh-dss",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "ecdsa-sha2-nistp256-cert-v01@openssh.com",
        "ecdsa-sha2-nistp384-cert-v01@openssh.com",
        "ecdsa-sha2-nistp521-cert-v01@openssh.com",
        "sk-ssh-ed25519@openssh.com",
        "sk-ssh-ed25519-cert-v01@openssh.com",
        "sk-ecdsa-sha2-nistp256@openssh.com",
        "sk-ecdsa-sha2-nistp256-cert-v01@openssh.com",
    }
)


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


def _read_regular_file_nofollow(path: Path, *, max_bytes: int = 1_048_576, what: str) -> bytes:
    """Open and read a regular non-symlink file via ``O_NOFOLLOW``."""

    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK)
    except FileNotFoundError as exc:
        raise StagingError(f"{what} does not exist: {path}") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise StagingError(f"{what} must not be a symlink: {path}") from None
        raise StagingError(f"cannot open {what}: {exc.strerror}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise StagingError(f"{what} must be a regular file: {path}")
        if info.st_size > max_bytes:
            raise StagingError(f"{what} exceeds {max_bytes} bytes")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise StagingError(f"{what} exceeds {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _refuse_symlink_ancestors(base: Path, rel_parts: tuple[str, ...], *, what: str) -> None:
    """Reject any symlink along ``base / rel_parts`` using lstat on each segment."""

    cursor = base
    for part in rel_parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise StagingError(f"{what} must not traverse a symlink ({part})")


def resolve_review_allowed_signers(vault: Path | str) -> Path | None:
    """Read ``runtime.review.allowed_signers`` strictly from ``vault.yaml`` (no overrides)."""

    vault_root = _validate_vault_root(vault)
    cfg_path = vault_root / "vault.yaml"
    if not cfg_path.exists() and not cfg_path.is_symlink():
        return None
    raw = _read_regular_file_nofollow(cfg_path, what="vault.yaml")
    try:
        loaded = yaml.safe_load(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise StagingError("vault.yaml is unreadable") from exc
    if loaded is None:
        return None
    if not isinstance(loaded, Mapping):
        raise StagingError("vault.yaml must contain a mapping")
    runtime_sec = loaded.get("runtime")
    if runtime_sec is None:
        return None
    if not isinstance(runtime_sec, Mapping):
        raise StagingError("runtime section in vault.yaml must be a mapping")
    review_sec = runtime_sec.get("review")
    if review_sec is None:
        return None
    if not isinstance(review_sec, Mapping):
        raise StagingError("runtime.review in vault.yaml must be a mapping")
    raw_signers = review_sec.get("allowed_signers")
    if raw_signers is None:
        return None
    if not isinstance(raw_signers, str) or not raw_signers.strip():
        raise StagingError("runtime.review.allowed_signers must be a non-empty path string")
    try:
        raw_path = Path(raw_signers.strip()).expanduser()
    except RuntimeError as exc:
        raise StagingError("allowed_signers home directory cannot be resolved") from exc
    signers_path = raw_path if raw_path.is_absolute() else (vault_root / raw_path)
    candidates_dir = vault_root / CANDIDATES_DIR
    resolved_candidates = candidates_dir.resolve()
    try:
        signers_path.relative_to(candidates_dir)
        in_cand_unresolved = True
    except ValueError:
        in_cand_unresolved = False
    if (
        in_cand_unresolved
        or _inside_directory(signers_path, candidates_dir)
        or _inside_directory(signers_path.resolve(), resolved_candidates)
    ):
        raise StagingError("allowed_signers must not reside inside _candidates/")

    if not raw_path.is_absolute():
        _refuse_symlink_ancestors(vault_root, raw_path.parts, what="allowed_signers")
    else:
        for base in (vault_root, vault_root.resolve()):
            try:
                rel = signers_path.relative_to(base)
            except ValueError:
                continue
            _refuse_symlink_ancestors(base, rel.parts, what="allowed_signers")
    # Also ensure an outside parent directory itself is not a direct symlink redirecting into vault.
    if signers_path.parent.is_symlink():
        resolved_parent = signers_path.parent.resolve()
        if _inside_directory(resolved_parent, resolved_candidates) or _inside_directory(
            resolved_parent, vault_root.resolve()
        ):
            raise StagingError("allowed_signers parent must not be a symlink into vault")

    # §4.5 item 1: refuse resolution through a symlinked parent (any ancestor
    # directory). Each segment is opened with O_NOFOLLOW | O_DIRECTORY; the only
    # tolerated alias is the OS-managed macOS top-level /var, /tmp, /etc link
    # (same rule as the isolation audit).
    if "\x00" in str(signers_path):
        raise StagingError("allowed_signers path must not contain NUL bytes")
    if not os.path.lexists(signers_path):
        _read_regular_file_nofollow(signers_path, what="allowed_signers")  # raises "does not exist"
    parent_fd = _open_safe_dir_nofollow(signers_path.parent, allow_non_symlink_dotdot=True)
    if parent_fd is None:
        raise StagingError(
            "allowed_signers parent directory must not traverse a symlink "
            f"(or is not accessible): {signers_path.parent}"
        )
    try:
        _check_regular_file_in_dir_fd(parent_fd, signers_path.name, what="allowed_signers")
    finally:
        os.close(parent_fd)

    # Verify readability, regular file, non-symlink
    _read_regular_file_nofollow(signers_path, what="allowed_signers")
    return signers_path


def _check_regular_file_in_dir_fd(dir_fd: int, name: str, *, what: str) -> None:
    """Open ``name`` relative to a verified ``dir_fd`` with ``O_NOFOLLOW``; must be regular."""

    if not name or name in (".", "..") or "\x00" in name:
        raise StagingError(f"{what} must name a regular file")
    try:
        fd = os.open(name, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError as exc:
        raise StagingError(f"{what} does not exist: {name}") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise StagingError(f"{what} must not be a symlink: {name}") from None
        raise StagingError(f"cannot open {what}: {exc.strerror}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise StagingError(f"{what} must be a regular file: {name}")
    finally:
        os.close(fd)


def resolve_signer_isolation_warn_enabled(vault: Path | str) -> bool:
    """Resolve opt-in signer isolation warning flag from ``vault.yaml`` and env (default off)."""

    raw_env = os.environ.get(WARN_SIGNER_ISOLATION_ENV)
    env_cleaned = (raw_env or "").strip().lower()
    if env_cleaned in ("", "0", "false", "no"):
        env_enabled = False
    elif env_cleaned in ("1", "true", "yes"):
        env_enabled = True
    else:
        raise ValueError(f"invalid {WARN_SIGNER_ISOLATION_ENV} boolean value")

    vault_root = _validate_vault_root(vault)
    cfg_path = vault_root / "vault.yaml"
    yaml_enabled = False
    if cfg_path.exists() or cfg_path.is_symlink():
        raw = _read_regular_file_nofollow(cfg_path, what="vault.yaml")
        try:
            loaded = yaml.safe_load(raw.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            raise StagingError("vault.yaml is unreadable") from exc
        if loaded is not None:
            if not isinstance(loaded, Mapping):
                raise StagingError("vault.yaml must contain a mapping")
            runtime_sec = loaded.get("runtime")
            if runtime_sec is not None:
                if not isinstance(runtime_sec, Mapping):
                    raise StagingError("runtime section in vault.yaml must be a mapping")
                review_sec = runtime_sec.get("review")
                if review_sec is not None:
                    if not isinstance(review_sec, Mapping):
                        raise StagingError("runtime.review in vault.yaml must be a mapping")
                    if "warn_signer_isolation" in review_sec:
                        raw_warn = review_sec["warn_signer_isolation"]
                        # §4.7: present but not a strict bool (explicit null /
                        # empty value included) fails closed.
                        if type(raw_warn) is not bool:
                            raise ValueError(
                                "runtime.review.warn_signer_isolation must be a boolean"
                            )
                        yaml_enabled = raw_warn

    return bool(yaml_enabled or env_enabled)


def _is_ssh_key_type(token: str) -> bool:
    return token in _KNOWN_SSH_KEY_TYPES


def _split_outside_double_quotes(text: str, *, split_commas: bool) -> list[str]:
    """Split ``text`` on unquoted whitespace (and optionally commas), keeping quotes."""

    parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_quotes:
            if ch == "\\":
                buf.append(ch)
                escaped = True
            elif ch == '"':
                buf.append(ch)
                in_quotes = False
            else:
                buf.append(ch)
            continue
        if ch == '"':
            buf.append(ch)
            in_quotes = True
        elif ch.isspace() or (split_commas and ch == ","):
            if buf:
                parts.append("".join(buf))
                buf.clear()
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))
    return parts


def _tokenize_ssh_line(line: str) -> list[str]:
    return _split_outside_double_quotes(line, split_commas=False)


def _split_unquoted_options(opt_text: str) -> list[str]:
    return _split_outside_double_quotes(opt_text, split_commas=True)


def _parse_allowed_signers_text(text: str) -> tuple[set[tuple[str, str]], bool]:
    """Extract trusted ``(key_type, key_b64)`` entries and ``sk-*`` no-touch option flags."""

    trusted_keys: set[tuple[str, str]] = set()
    has_sk_no_touch_required = False
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        tokens = _tokenize_ssh_line(stripped)
        if len(tokens) < 3:
            continue
        key_idx: int | None = None
        for idx in range(1, len(tokens) - 1):
            if _is_ssh_key_type(tokens[idx]) and _B64_TOKEN_RE.fullmatch(tokens[idx + 1]):
                key_idx = idx
                break
        if key_idx is None:
            continue
        key_type = tokens[key_idx]
        key_b64 = tokens[key_idx + 1]
        trusted_keys.add((key_type, key_b64))
        if key_type.startswith("sk-"):
            for opt_field in tokens[1:key_idx]:
                for raw_opt in _split_unquoted_options(opt_field):
                    if raw_opt.strip().lower() == "no-touch-required":
                        has_sk_no_touch_required = True
    return trusted_keys, has_sk_no_touch_required


def _parse_ssh_pubkey_lines(text: str) -> list[tuple[str, str]]:
    """Extract ``(key_type, key_b64)`` pairs from ``.pub`` files or ``ssh-add -L`` output."""

    keys: list[tuple[str, str]] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        tokens = _tokenize_ssh_line(stripped)
        if len(tokens) < 2:
            continue
        for idx in range(0, len(tokens) - 1):
            if _is_ssh_key_type(tokens[idx]) and _B64_TOKEN_RE.fullmatch(tokens[idx + 1]):
                keys.append((tokens[idx], tokens[idx + 1]))
                break
    return keys


def _read_bounded_fd(fd: int, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while total < max_bytes:
        chunk = os.read(fd, min(65_536, max_bytes - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _inspect_private_key_header(raw_bytes: bytes) -> tuple[bool, bool]:
    """Identify whether leading bytes look like a private key and whether it is encrypted."""

    openssh_marker = b"-----BEGIN OPENSSH PRIVATE KEY-----"
    if openssh_marker in raw_bytes:
        after_begin = raw_bytes.split(openssh_marker, 1)[1]
        body_lines: list[bytes] = []
        for line in after_begin.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith(b"-----END "):
                break
            body_lines.append(stripped)
        b64_blob = b"".join(body_lines)
        usable_len = (len(b64_blob) // 4) * 4
        if usable_len > 0:
            try:
                decoded = base64.b64decode(b64_blob[:usable_len], validate=True)
            except (binascii.Error, ValueError):
                decoded = b""
            magic = b"openssh-key-v1\x00"
            if decoded.startswith(magic):
                offset = len(magic)
                if len(decoded) >= offset + 4:
                    cipher_len = int.from_bytes(decoded[offset : offset + 4], "big")
                    offset += 4
                    if len(decoded) >= offset + cipher_len:
                        ciphername = decoded[offset : offset + cipher_len]
                        if ciphername != b"none":
                            return True, True
                        offset += cipher_len
                        if len(decoded) >= offset + 4:
                            kdf_len = int.from_bytes(decoded[offset : offset + 4], "big")
                            offset += 4
                            if len(decoded) >= offset + kdf_len:
                                kdfname = decoded[offset : offset + kdf_len]
                                return True, kdfname != b"none"
        return True, True

    if b"-----BEGIN ENCRYPTED PRIVATE KEY-----" in raw_bytes:
        return True, True
    if b"-----BEGIN PRIVATE KEY-----" in raw_bytes:
        return True, False
    if _LEGACY_PEM_PRIVATE_KEY_RE.search(raw_bytes):
        is_encrypted = (
            b"Proc-Type: 4,ENCRYPTED" in raw_bytes or b"DEK-Info:" in raw_bytes
        )
        return True, is_encrypted
    return False, False


def _inspect_candidate_key_in_dir(
    dir_fd: int,
    filename: str,
    *,
    seen_inodes: set[tuple[int, int]],
    add_warning: Callable[[str, str], None],
    containing_ssh_dir_mode: int | None = None,
) -> bool:
    """Safely inspect one candidate private key via ``dir_fd`` without following symlinks.

    ``containing_ssh_dir_mode`` is the mode of the ``.ssh`` directory holding the
    key (when known); an over-permissive one is reported as code 7 (§4.7).
    """

    if not filename or "\x00" in filename:
        return False
    try:
        lstat_info = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
    except (OSError, ValueError):
        return False
    if stat.S_ISLNK(lstat_info.st_mode) or not stat.S_ISREG(lstat_info.st_mode):
        return False
    try:
        fd = os.open(filename, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK, dir_fd=dir_fd)
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return False
        inode_key = (info.st_dev, info.st_ino)
        if inode_key in seen_inodes:
            return False
        seen_inodes.add(inode_key)
        header = _read_bounded_fd(fd, _MAX_PRIVATE_KEY_HEADER_BYTES)
    finally:
        os.close(fd)

    is_priv, is_encrypted = _inspect_private_key_header(header)
    if not is_priv:
        return True

    safe_name = Path(filename).name or "private-key"
    if is_encrypted:
        add_warning(
            "signer_private_key_readable_by_process",
            f"private key is readable by the current process ({safe_name})",
        )
    else:
        add_warning(
            "signer_unencrypted_private_key_readable",
            f"unencrypted private key is readable by the current process ({safe_name})",
        )
    if (stat.S_IMODE(info.st_mode) & 0o077) != 0:
        add_warning(
            "signer_private_key_overly_permissive",
            f"readable private key has overly permissive file mode ({safe_name})",
        )
    elif (
        containing_ssh_dir_mode is not None
        and (stat.S_IMODE(containing_ssh_dir_mode) & 0o077) != 0
    ):
        add_warning(
            "signer_private_key_overly_permissive",
            f"readable private key sits in an overly permissive .ssh directory ({safe_name})",
        )
    return True


def _open_safe_dir_nofollow(
    directory: Path, *, allow_non_symlink_dotdot: bool = False
) -> int | None:
    """Open ``directory`` step-by-step via ``O_NOFOLLOW | O_DIRECTORY``.

    By default ``..`` segments are rejected outright. When ``allow_non_symlink_dotdot``
    is ``True`` (used for legitimate vault-external relative ``allowed_signers`` paths),
    each step opens with ``O_NOFOLLOW`` so any symlink along the path still fails with
    ``ELOOP``, while non-symlink ``..`` pops the verified directory FD stack safely.
    """

    if "\x00" in str(directory):
        return None
    if not allow_non_symlink_dotdot and ".." in directory.parts:
        return None
    target = directory if directory.is_absolute() else (Path.cwd() / directory)
    if not allow_non_symlink_dotdot and ".." in target.parts:
        return None
    parts = target.parts
    if not parts or not target.anchor or parts[0] != target.anchor:
        return None

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _O_NOFOLLOW | _O_NONBLOCK
    anchor = Path(target.anchor)
    try:
        fd_stack: list[int] = [os.open(anchor, dir_flags)]
    except OSError:
        return None

    def _close_stack() -> None:
        while fd_stack:
            try:
                os.close(fd_stack.pop())
            except OSError:
                pass

    start_idx = 1
    segments_prefix: tuple[str, ...] = ()
    try:
        if (
            sys.platform == "darwin"
            and target.anchor == "/"
            and len(parts) >= 2
            and parts[1] in ("var", "tmp", "etc")
        ):
            top_alias = anchor / parts[1]
            if top_alias.is_symlink():
                real_top = Path(os.path.realpath(top_alias))
                if real_top.anchor != "/" or ".." in real_top.parts:
                    _close_stack()
                    return None
                segments_prefix = real_top.parts[1:]
                start_idx = 2

        for seg in segments_prefix:
            if not seg or seg == ".":
                continue
            fd_stack.append(os.open(seg, dir_flags, dir_fd=fd_stack[-1]))

        for seg in parts[start_idx:]:
            if not seg or seg == ".":
                continue
            if seg == "..":
                if not allow_non_symlink_dotdot:
                    _close_stack()
                    return None
                if len(fd_stack) > 1:
                    os.close(fd_stack.pop())
                continue
            fd_stack.append(os.open(seg, dir_flags, dir_fd=fd_stack[-1]))

        result_fd = fd_stack.pop()
        _close_stack()
        return result_fd
    except (OSError, ValueError):
        _close_stack()
        return None
    except BaseException:
        _close_stack()
        raise


def _collect_regular_filenames_in_dir(
    dir_fd: int, include_name: Callable[[str], bool]
) -> list[str]:
    """Collect regular non-symlink entry names from a verified ``dir_fd``."""

    names: list[str] = []
    try:
        scan_fd = os.dup(dir_fd)
    except OSError:
        return names
    try:
        try:
            with os.scandir(scan_fd) as it:
                for raw_idx, entry in enumerate(it):
                    if raw_idx >= _MAX_RAW_SCANDIR_ITERATIONS:
                        break
                    name = entry.name
                    if not include_name(name):
                        continue
                    try:
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    names.append(name)
        except OSError:
            return []
    finally:
        try:
            os.close(scan_fd)
        except OSError:
            pass
    return names


def audit_signer_key_isolation(
    vault: Path | str,
    *,
    candidate_key_paths: Sequence[Path | str] | None = None,
    ssh_dir: Path | str | None = None,
    check_ssh_agent: bool = False,
) -> dict[str, Any]:
    """Read-only, non-blocking audit of signer key isolation relative to this process."""

    allowed_signers = resolve_review_allowed_signers(vault)
    if allowed_signers is None:
        return {
            "schema": SIGNER_ISOLATION_AUDIT_SCHEMA,
            "ok": False,
            "configured": False,
            "warnings": [
                {
                    "code": "allowed_signers_not_configured",
                    "message": "runtime.review.allowed_signers is not configured in vault.yaml",
                }
            ],
            "details": {
                "allowed_signers_configured": False,
                "trusted_key_count": 0,
                "checked_agent": bool(check_ssh_agent),
            },
        }

    try:
        signers_fd = os.open(allowed_signers, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK)
    except FileNotFoundError as exc:
        raise StagingError(f"allowed_signers does not exist: {allowed_signers}") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise StagingError(
                f"allowed_signers must not be a symlink: {allowed_signers}"
            ) from None
        raise StagingError(f"cannot open allowed_signers: {exc.strerror}") from exc

    try:
        signers_stat = os.fstat(signers_fd)
        if not stat.S_ISREG(signers_stat.st_mode):
            raise StagingError(f"allowed_signers must be a regular file: {allowed_signers}")
        if signers_stat.st_size > _MAX_ALLOWED_SIGNERS_BYTES:
            raise StagingError(f"allowed_signers exceeds {_MAX_ALLOWED_SIGNERS_BYTES} bytes")
        signers_bytes = _read_bounded_fd(signers_fd, _MAX_ALLOWED_SIGNERS_BYTES + 1)
        if len(signers_bytes) > _MAX_ALLOWED_SIGNERS_BYTES:
            raise StagingError(f"allowed_signers exceeds {_MAX_ALLOWED_SIGNERS_BYTES} bytes")
    finally:
        os.close(signers_fd)

    warnings: list[dict[str, str]] = []
    seen_codes: set[str] = set()

    def add_warning(code: str, message: str) -> None:
        if code in seen_codes:
            return
        seen_codes.add(code)
        warnings.append({"code": code, "message": message})

    if (stat.S_IMODE(signers_stat.st_mode) & 0o022) != 0:
        add_warning(
            "allowed_signers_writable_by_others",
            "allowed_signers file is writable by group or others",
        )

    signers_text = signers_bytes.decode("utf-8", errors="replace")
    trusted_keys, has_sk_no_touch = _parse_allowed_signers_text(signers_text)
    if has_sk_no_touch:
        add_warning(
            "signer_sk_no_touch_required",
            "allowed_signers contains an sk-* hardware key with no-touch-required",
        )
    if not trusted_keys:
        add_warning(
            "allowed_signers_empty",
            "allowed_signers file contains no valid trusted public keys",
        )

    seen_inodes: set[tuple[int, int]] = {(signers_stat.st_dev, signers_stat.st_ino)}
    inspected_key_files = 0

    # Location 1: co-located files inside allowed_signers.parent (never follow symlinks)
    parent_dir_fd = _open_safe_dir_nofollow(
        allowed_signers.parent, allow_non_symlink_dotdot=True
    )
    if parent_dir_fd is not None:
        try:
            parent_stat = os.fstat(parent_dir_fd)
            if (stat.S_IMODE(parent_stat.st_mode) & 0o022) != 0:
                add_warning(
                    "allowed_signers_writable_by_others",
                    "allowed_signers parent directory is writable by group or others",
                )
            candidate_names = _collect_regular_filenames_in_dir(
                parent_dir_fd,
                lambda name: (
                    not name.startswith(".")
                    and name != allowed_signers.name
                    and not name.endswith((".pub", ".sig"))
                ),
            )
            for name in sorted(candidate_names)[:_MAX_SSH_DIR_SCAN_ENTRIES]:
                if _inspect_candidate_key_in_dir(
                    parent_dir_fd,
                    name,
                    seen_inodes=seen_inodes,
                    add_warning=add_warning,
                ):
                    inspected_key_files += 1
        finally:
            os.close(parent_dir_fd)

    # Location 2: matching .pub siblings inside target_ssh_dir (default ~/.ssh)
    target_ssh_dir: Path | None = None
    if ssh_dir is None or not (isinstance(ssh_dir, str) and not ssh_dir.strip()):
        try:
            target_ssh_dir = (
                Path(ssh_dir).expanduser() if ssh_dir is not None else (Path.home() / ".ssh")
            )
        except RuntimeError:
            target_ssh_dir = None
    ssh_dir_fd = _open_safe_dir_nofollow(target_ssh_dir) if target_ssh_dir is not None else None
    if ssh_dir_fd is not None:
        try:
            ssh_dir_stat = os.fstat(ssh_dir_fd)
            if (stat.S_IMODE(ssh_dir_stat.st_mode) & 0o077) != 0:
                add_warning(
                    "signer_private_key_overly_permissive",
                    "ssh directory has overly permissive file mode",
                )
            pub_names = _collect_regular_filenames_in_dir(
                ssh_dir_fd,
                lambda name: name.endswith(".pub") and len(name) > 4,
            )

            for pub_name in sorted(pub_names)[:_MAX_SSH_DIR_SCAN_ENTRIES]:
                try:
                    pub_fd = os.open(
                        pub_name, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK, dir_fd=ssh_dir_fd
                    )
                except OSError:
                    continue
                try:
                    pub_info = os.fstat(pub_fd)
                    if not stat.S_ISREG(pub_info.st_mode) or pub_info.st_size > 65_536:
                        continue
                    pub_raw = _read_bounded_fd(pub_fd, 65_536)
                finally:
                    os.close(pub_fd)

                pub_text = pub_raw.decode("utf-8", errors="replace")
                parsed_pub_keys = _parse_ssh_pubkey_lines(pub_text)
                if not any(pair in trusted_keys for pair in parsed_pub_keys):
                    continue

                sibling_name = pub_name[:-4]
                if _inspect_candidate_key_in_dir(
                    ssh_dir_fd,
                    sibling_name,
                    seen_inodes=seen_inodes,
                    add_warning=add_warning,
                ):
                    inspected_key_files += 1
        finally:
            os.close(ssh_dir_fd)

    # Location 3: explicit candidate_key_paths (never follow symlinks, '..' or symlinked ancestors)
    if candidate_key_paths is not None:
        for raw_candidate in candidate_key_paths:
            if "\x00" in str(raw_candidate):
                continue
            try:
                cand_path = Path(raw_candidate).expanduser()
            except RuntimeError:
                continue
            if (
                "\x00" in str(cand_path)
                or ".." in cand_path.parts
                or not cand_path.name
                or cand_path.name in (".", "..")
            ):
                continue
            cand_dir_fd = _open_safe_dir_nofollow(cand_path.parent)
            if cand_dir_fd is None:
                continue
            try:
                ssh_dir_mode: int | None = None
                if cand_path.parent.name == ".ssh":
                    try:
                        ssh_dir_mode = os.fstat(cand_dir_fd).st_mode
                    except OSError:
                        ssh_dir_mode = None
                if _inspect_candidate_key_in_dir(
                    cand_dir_fd,
                    cand_path.name,
                    seen_inodes=seen_inodes,
                    add_warning=add_warning,
                    containing_ssh_dir_mode=ssh_dir_mode,
                ):
                    inspected_key_files += 1
            finally:
                os.close(cand_dir_fd)

    # Optional non-blocking SSH agent check
    ssh_auth_sock = (os.environ.get("SSH_AUTH_SOCK") or "").strip()
    checked_agent = False
    agent_key_count = 0
    if check_ssh_agent and ssh_auth_sock:
        checked_agent = True
        clean_env = {k: v for k, v in os.environ.items() if k != "SSH_ASKPASS"}
        clean_env["SSH_ASKPASS_REQUIRE"] = "never"
        ssh_add_bin = shutil.which("ssh-add") or "ssh-add"
        try:
            proc = subprocess.run(
                [ssh_add_bin, "-L"],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=2,
                env=clean_env,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and proc.returncode == 0 and proc.stdout:
            stdout_text = (
                proc.stdout.decode("utf-8", errors="replace")
                if isinstance(proc.stdout, bytes)
                else proc.stdout
            )
            agent_keys = _parse_ssh_pubkey_lines(stdout_text)
            agent_key_count = len(agent_keys)
            for ktype, kb64 in agent_keys:
                if (ktype, kb64) in trusted_keys and not ktype.startswith("sk-"):
                    add_warning(
                        "signer_key_exposed_in_ssh_agent",
                        "trusted non-hardware signing key is loaded in SSH_AUTH_SOCK agent",
                    )
                    break

    return {
        "schema": SIGNER_ISOLATION_AUDIT_SCHEMA,
        "ok": len(warnings) == 0,
        "configured": True,
        "warnings": warnings,
        "details": {
            "allowed_signers_configured": True,
            "trusted_key_count": len(trusted_keys),
            "checked_agent": checked_agent,
            "inspected_key_files": inspected_key_files,
            "agent_key_count": agent_key_count,
        },
    }


def plan_batch_review_candidates(
    vault: Path | str,
    *,
    category: str | None = None,
    candidate_ids: Sequence[str] | None = None,
    source_app: str | None = None,
    lint_flag: str | None = None,
    include_quarantined: bool = False,
    include_expired: bool = False,
    now: datetime | None = None,
) -> list[StagedCandidateRecord]:
    """Select exact reviewable candidates matching batch filters (deterministic order)."""

    if category is not None and category not in ENTRY_PATHS:
        raise ValueError(f"unknown candidate category: {category!r}")
    id_filter: set[str] = set()
    if candidate_ids is not None:
        for raw_id in candidate_ids:
            id_filter.add(_validate_identifier(raw_id, field_name="candidate_id"))
    if category is None and not id_filter:
        raise ValueError("must specify at least one of category or candidate_ids")

    matched = list_batch_candidates(
        vault,
        category=category,
        source_app=source_app,
        lint_flag=lint_flag,
        include_quarantined=include_quarantined,
        include_expired=include_expired,
        now=now,
    )
    if id_filter:
        matched = [rec for rec in matched if rec.candidate_id in id_filter]
    return sorted(matched, key=lambda rec: (rec.candidate_id, rec.relative_path))


def build_approval_ticket_payload(
    vault: Path | str,
    *,
    action: Literal["approve", "reject"],
    decision_id: str,
    reviewer: str,
    candidates: Sequence[StagedCandidateRecord],
) -> bytes:
    """Build deterministic canonical JSON bytes bound to vault, decision, reviewer & hashes."""

    if action not in ("approve", "reject"):
        raise ValueError("action must be 'approve' or 'reject'")
    clean_decision_id = _validate_identifier(decision_id, field_name="decision_id")
    clean_reviewer = _validate_identifier(reviewer, field_name="reviewer")
    vault_root = _validate_vault_root(vault)
    entries = sorted(
        (
            {
                "candidate_id": rec.candidate_id,
                "content_hash": rec.content_hash,
                "relative_path": rec.relative_path,
            }
            for rec in candidates
        ),
        key=lambda item: (item["candidate_id"], item["relative_path"], item["content_hash"]),
    )
    ticket = {
        "action": action,
        "candidates": entries,
        "decision_id": clean_decision_id,
        "reviewer": clean_reviewer,
        "schema": APPROVAL_TICKET_SCHEMA,
        "vault_key": vault_key(vault_root),
    }
    return json.dumps(ticket, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def verify_ssh_approval_signature(
    allowed_signers: Path | str,
    *,
    principal: str,
    payload_bytes: bytes,
    signature_path: Path | str,
) -> dict[str, str]:
    """Verify an OpenSSH detached signature over canonical ticket bytes."""

    clean_principal = _validate_identifier(principal, field_name="reviewer")
    if clean_principal.startswith("-"):
        raise HumanApprovalRequiredError("reviewer principal must not start with '-'")
    signers_bytes = _read_regular_file_nofollow(
        Path(allowed_signers).expanduser(), what="allowed_signers"
    )
    sig_bytes = _read_regular_file_nofollow(
        Path(signature_path).expanduser(), max_bytes=_MAX_SIG_BYTES, what="approval signature"
    )
    ssh_keygen = shutil.which("ssh-keygen")
    if not ssh_keygen:
        raise HumanApprovalRequiredError("ssh-keygen is required to verify approval signatures")

    with tempfile.TemporaryDirectory(prefix="memfw-sig-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        tmp_signers = tmp_root / "allowed_signers"
        tmp_sig = tmp_root / "ticket.sig"
        tmp_signers.write_bytes(signers_bytes)
        tmp_sig.write_bytes(sig_bytes)
        os.chmod(tmp_signers, 0o600)
        os.chmod(tmp_sig, 0o600)
        proc = subprocess.run(
            [
                ssh_keygen,
                "-Y",
                "verify",
                "-f",
                str(tmp_signers),
                "-I",
                clean_principal,
                "-n",
                APPROVAL_SIG_NAMESPACE,
                "-s",
                str(tmp_sig),
            ],
            input=payload_bytes,
            capture_output=True,
            timeout=10,
            check=False,
        )
    if proc.returncode != 0:
        raise HumanApprovalRequiredError(
            "invalid_human_approval_signature: detached signature failed allowed_signers check"
        )
    return {
        "proof_kind": "ssh-sig",
        "signer_principal": clean_principal,
        "ticket_sha256": "sha256:" + hashlib.sha256(payload_bytes).hexdigest(),
    }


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
    expected_hashes: Mapping[str, str] | None = None,
    proof_kind: str = "server-context",
    signer_principal: str | None = None,
    ticket_sha256: str | None = None,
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
            if not dry_run:
                prior_rows = read_review_audit(vault_root)
                if any(row.get("decision_id") == clean_decision_id for row in prior_rows):
                    raise HumanApprovalRequiredError(
                        f"duplicate_decision_id: decision_id {clean_decision_id!r} was already used"
                    )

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
            if expected_hashes is not None:
                matched = [rec for rec in matched if rec.relative_path in expected_hashes]
                by_rel = {rec.relative_path: rec.content_hash for rec in matched}
                if (
                    len(matched) != len(expected_hashes)
                    or set(by_rel) != set(expected_hashes)
                    or any(by_rel[rel] != expected_hashes[rel] for rel in expected_hashes)
                ):
                    raise HumanApprovalRequiredError(
                        "approval_ticket_mismatch: candidates changed after ticket preparation"
                    )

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
                entry: dict[str, Any] = {
                    "schema": AUDIT_SCHEMA,
                    "decision_id": clean_decision_id,
                    "action": action,
                    "reviewer": clean_reviewer,
                    "actor": human_ctx.actor,
                    "proof_kind": proof_kind,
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
                if signer_principal is not None:
                    entry["signer_principal"] = signer_principal
                if ticket_sha256 is not None:
                    entry["ticket_sha256"] = ticket_sha256
                planned.append((record, src_parts, dst_parts, entry))

            if not dry_run and planned:
                # Validate all source & destination handles first before writing audit (Nit #7).
                for _record, src_parts, dst_parts, _entry in planned:
                    s_fd = _open_dir_chain(vault_root, src_parts[:-1], create=False)
                    try:
                        f_fd = os.open(src_parts[-1], os.O_RDONLY | _O_NOFOLLOW, dir_fd=s_fd)
                        try:
                            if not stat.S_ISREG(os.fstat(f_fd).st_mode):
                                raise StagingError(
                                    f"candidate is not a regular file: {src_parts[-1]}"
                                )
                        finally:
                            os.close(f_fd)
                    except OSError as exc:
                        raise StagingError(
                            f"cannot pre-verify candidate {src_parts[-1]}: {exc.strerror}"
                        ) from exc
                    finally:
                        os.close(s_fd)
                    d_fd = _open_dir_chain(vault_root, dst_parts[:-1], create=True)
                    try:
                        try:
                            os.stat(dst_parts[-1], dir_fd=d_fd, follow_symlinks=False)
                        except FileNotFoundError:
                            pass
                        else:
                            dest_str = Path(*dst_parts).as_posix()
                            raise StagingError(
                                f"destination candidate already exists: {dest_str}"
                            )
                    finally:
                        os.close(d_fd)

                audit_fd = _open_audit_fd(cand_fd)
                try:
                    for _record, src_parts, dst_parts, entry in planned:
                        _write_audit_fd(audit_fd, cand_fd, [entry])
                        _atomic_move_candidate(vault_root, src_parts, dst_parts)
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


def _read_regular_file_nofollow_with_stat(
    path: Path, *, max_bytes: int = 10_485_760, what: str
) -> tuple[bytes, int, int]:
    """Open and read a regular non-symlink file via ``dir_fd`` + ``O_NOFOLLOW``."""

    if ".." in path.parts:
        raise StagingError(f"{what} path must not contain '..': {path}")
    if path.parent.is_symlink():
        raise StagingError(f"{what} parent directory must not be a symlink: {path}")
    parent_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _O_NOFOLLOW
    try:
        dir_fd = os.open(path.parent, parent_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP or path.parent.is_symlink():
            raise StagingError(f"{what} parent directory must not be a symlink: {path}") from None
        raise StagingError(f"cannot open {what} directory: {exc.strerror}") from exc
    try:
        try:
            fd = os.open(path.name, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK, dir_fd=dir_fd)
        except FileNotFoundError as exc:
            raise StagingError(f"{what} does not exist: {path}") from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise StagingError(f"{what} must not be a symlink: {path}") from None
            raise StagingError(f"cannot open {what}: {exc.strerror}") from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise StagingError(f"{what} must be a regular file: {path}")
            if info.st_size > max_bytes:
                raise StagingError(f"{what} exceeds {max_bytes} bytes")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(fd, 65_536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise StagingError(f"{what} exceeds {max_bytes} bytes")
                chunks.append(chunk)
            return b"".join(chunks), info.st_dev, info.st_ino
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)


def verify_candidate_for_apply(
    vault: Path | str,
    candidate_path: Path | str,
    *,
    mode: str | None = None,
) -> dict[str, Any]:
    """Fail-closed gate checked before ``candidate-apply`` reads/applies a staged file."""

    vault_root = _validate_vault_root(vault)
    resolved_vault = vault_root.resolve()
    effective_mode = resolve_write_gate_mode(vault_root, mode=mode)

    raw_cand = Path(candidate_path).expanduser()
    if raw_cand.is_absolute():
        cand_abs = raw_cand
    else:
        cwd_cand = Path.cwd() / raw_cand
        vault_rel = vault_root / raw_cand
        # Never verify one target and later apply another: prefer existing CWD path when present.
        if cwd_cand.is_symlink() or cwd_cand.exists():
            cand_abs = cwd_cand
        elif vault_rel.is_symlink() or vault_rel.exists():
            cand_abs = vault_rel
        else:
            cand_abs = cwd_cand

    if cand_abs.is_symlink():
        raise StagingError("candidate_symlink: candidate must not be a symlink")

    candidates_base = vault_root / CANDIDATES_DIR
    if candidates_base.is_symlink():
        raise StagingError("candidate_outside_vault: _candidates must not be a symlink")

    # Check unresolved path against vault_root or resolved_vault (catch symlinked parents).
    vault_rel_base: Path | None = None
    rel_parts: tuple[str, ...] | None = None
    for base in (vault_root, resolved_vault):
        try:
            rel_parts = cand_abs.relative_to(base).parts
            vault_rel_base = base
            break
        except ValueError:
            continue

    if vault_rel_base is not None and rel_parts is not None:
        _refuse_symlink_ancestors(vault_rel_base, rel_parts, what="candidate")

    inside_candidates = bool(
        rel_parts is not None and len(rel_parts) >= 3 and rel_parts[0] == CANDIDATES_DIR
    )
    if not inside_candidates and effective_mode == "enforce":
        raise StagingError(
            "candidate_outside_vault: candidate file must reside inside <vault>/_candidates/"
        )

    # Also resolve target path to detect symlinked outside parents landing inside _candidates/.
    resolved_bucket = ""
    resolved_rel_posix = ""
    try:
        resolved_rel_parts = cand_abs.resolve().relative_to(resolved_vault).parts
    except ValueError:
        resolved_rel_parts = ()
    if len(resolved_rel_parts) >= 3 and resolved_rel_parts[0] == CANDIDATES_DIR:
        resolved_bucket = resolved_rel_parts[1]
        resolved_rel_posix = Path(*resolved_rel_parts).as_posix()

    if inside_candidates and rel_parts is not None and vault_rel_base is not None:
        bucket = rel_parts[1]
        parent_fd = _open_dir_chain(vault_rel_base, rel_parts[:-1], create=False)
        try:
            raw_fd: int | None = None
            try:
                raw_fd = os.open(rel_parts[-1], os.O_RDONLY | _O_NOFOLLOW, dir_fd=parent_fd)
            except FileNotFoundError as exc:
                raise StagingError(
                    f"candidate_missing: candidate file does not exist: {rel_parts[-1]}"
                ) from exc
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise StagingError(
                        "candidate_symlink: candidate must not be a symlink"
                    ) from None
                raise StagingError(f"candidate_unreadable: {exc.strerror}") from exc
            try:
                info = os.fstat(raw_fd)
                if not stat.S_ISREG(info.st_mode):
                    raise StagingError("candidate_not_regular: candidate must be a regular file")
                st_dev = info.st_dev
                st_ino = info.st_ino
                owned_fd = raw_fd
                raw_fd = None
                with os.fdopen(owned_fd, "rb") as handle:
                    raw_bytes = handle.read()
            finally:
                if raw_fd is not None:
                    os.close(raw_fd)
        finally:
            os.close(parent_fd)
        rel_posix = Path(*rel_parts).as_posix()
        cand_stem = Path(rel_parts[-1]).stem
        verified_abs = vault_rel_base.joinpath(*rel_parts)
    else:
        raw_bytes, st_dev, st_ino = _read_regular_file_nofollow_with_stat(
            cand_abs, what="candidate"
        )
        parts_any = cand_abs.parts
        bucket = ""
        if CANDIDATES_DIR in parts_any:
            idx = parts_any.index(CANDIDATES_DIR)
            if len(parts_any) > idx + 1:
                bucket = parts_any[idx + 1]
        rel_posix = resolved_rel_posix or str(cand_abs)
        cand_stem = cand_abs.stem
        verified_abs = cand_abs

    effective_bucket = resolved_bucket or bucket
    if bucket == REJECTED_DIR or effective_bucket == REJECTED_DIR:
        raise HumanApprovalRequiredError(
            "candidate_rejected: candidate is in _candidates/rejected/"
        )
    if bucket == QUARANTINE_DIR or effective_bucket == QUARANTINE_DIR:
        raise HumanApprovalRequiredError(
            "candidate_quarantined: candidate is in _candidates/quarantine/"
        )
    if bucket == TRASH_DIR or effective_bucket == TRASH_DIR:
        raise HumanApprovalRequiredError("candidate_trashed: candidate is in _candidates/_trash/")

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StagingError("invalid_candidate: non-UTF-8 bytes") from exc

    fm: dict[str, Any] = {}
    fm_meta: dict[str, Any] = {}
    actual_hash = ""
    if text.startswith("---\n"):
        pieces = text.split("---\n", 2)
        if len(pieces) == 3:
            try:
                parsed = yaml.load(pieces[1], Loader=_UniqueKeyLoader) or {}
            except yaml.YAMLError as exc:
                raise StagingError("invalid_candidate: malformed frontmatter YAML") from exc
            if isinstance(parsed, Mapping):
                fm = dict(parsed)
                raw_meta = fm.get("metadata")
                if isinstance(raw_meta, Mapping):
                    fm_meta = dict(raw_meta)
            body = pieces[2][1:] if pieces[2].startswith("\n") else pieces[2]
            body = body[:-1] if body.endswith("\n") else body
            actual_hash = body_content_hash(body)

    if (
        fm.get("quarantined") is True
        or fm_meta.get("quarantined") is True
        or bool(fm.get("quarantine_reasons"))
        or bool(fm_meta.get("quarantine_reasons"))
        or str(fm.get("lifecycle") or "").strip().lower() == "quarantined"
        or str(fm_meta.get("lifecycle") or "").strip().lower() == "quarantined"
        or str(fm.get("status") or "").strip().lower() in {"rejected", "quarantined"}
        or str(fm_meta.get("status") or "").strip().lower() in {"rejected", "quarantined"}
    ):
        raise HumanApprovalRequiredError(
            "candidate_quarantined_or_rejected: frontmatter indicates quarantined or rejected state"
        )

    raw_cand_id = fm["candidate_id"] if "candidate_id" in fm else fm_meta.get("candidate_id")
    cand_id = str(raw_cand_id or "").strip() or cand_stem
    raw_prop_id = fm["proposal_id"] if "proposal_id" in fm else fm_meta.get("proposal_id")
    fm_proposal_id = (
        raw_prop_id.strip() if isinstance(raw_prop_id, str) and raw_prop_id.strip() else None
    )

    audit_rows = read_review_audit(vault_root)
    latest_for_cand: dict[str, Any] | None = None
    latest_for_stem: dict[str, Any] | None = None
    latest_for_prop: dict[str, Any] | None = None
    matching_approve: dict[str, Any] | None = None
    for row in audit_rows:
        row_cid = str(row.get("candidate_id") or "").strip()
        row_pid = str(row.get("proposal_id") or "").strip() or None
        if row_cid == cand_id:
            latest_for_cand = row
        if row_cid == cand_stem:
            latest_for_stem = row
        if fm_proposal_id is not None and row_pid == fm_proposal_id:
            latest_for_prop = row
        if row.get("dest_path") == rel_posix:
            if row.get("action") == "approve":
                matching_approve = row
            elif row.get("action") == "reject":
                matching_approve = None

    if latest_for_cand is not None and latest_for_cand.get("action") == "reject":
        raise HumanApprovalRequiredError(
            f"candidate_rejected: candidate {cand_id!r} was rejected by review-audit.jsonl"
        )
    if latest_for_stem is not None and latest_for_stem.get("action") == "reject":
        raise HumanApprovalRequiredError(
            f"candidate_rejected: candidate {cand_stem!r} was rejected by review-audit.jsonl"
        )
    if latest_for_prop is not None and latest_for_prop.get("action") == "reject":
        raise HumanApprovalRequiredError(
            f"candidate_rejected: proposal {fm_proposal_id!r} was rejected by review-audit.jsonl"
        )

    if effective_bucket == APPROVED_DIR or effective_mode == "enforce":
        if not inside_candidates or bucket != APPROVED_DIR:
            raise HumanApprovalRequiredError(
                "candidate_unreviewed: enforce mode requires candidate in _candidates/approved/"
            )
        if matching_approve is None or matching_approve.get("actor") != "human" or not str(
            matching_approve.get("decision_id") or ""
        ).strip():
            raise HumanApprovalRequiredError(
                "missing_approval_audit: approved candidate lacks human approve audit record"
            )
        audit_hash = str(matching_approve.get("content_hash") or "").strip()
        fm_hash_val = fm["content_hash"] if "content_hash" in fm else fm_meta.get("content_hash")
        fm_hash = str(fm_hash_val or "").strip()
        if not actual_hash or not audit_hash or audit_hash != actual_hash or fm_hash != actual_hash:
            raise HumanApprovalRequiredError(
                "approval_hash_mismatch: content_hash does not match approved review-audit entry"
            )
        row_cid = str(matching_approve.get("candidate_id") or "").strip()
        if row_cid and row_cid != cand_id and cand_stem != row_cid:
            raise HumanApprovalRequiredError(
                "approval_candidate_mismatch: candidate_id mismatches approved audit entry"
            )
        return {
            "status": "approved",
            "mode": effective_mode,
            "relative_path": rel_posix,
            "verified_path": str(verified_abs),
            "raw_bytes": raw_bytes,
            "st_dev": st_dev,
            "st_ino": st_ino,
            "decision_id": matching_approve["decision_id"],
            "reviewer": matching_approve.get("reviewer"),
        }

    return {
        "status": "unreviewed_off_or_shadow",
        "mode": effective_mode,
        "relative_path": rel_posix,
        "verified_path": str(verified_abs),
        "raw_bytes": raw_bytes,
        "st_dev": st_dev,
        "st_ino": st_ino,
    }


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
                raise StagingError("review-audit.jsonl must be a regular file")
        except Exception:
            os.close(fd)
            raise
        try:
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            raise StagingError("cannot read review-audit.jsonl") from exc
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
    "APPROVAL_SIG_NAMESPACE",
    "APPROVAL_TICKET_SCHEMA",
    "APPROVED_DIR",
    "AUDIT_SCHEMA",
    "REJECTED_DIR",
    "REVIEW_AUDIT_FILENAME",
    "SIGNER_ISOLATION_AUDIT_SCHEMA",
    "WARN_SIGNER_ISOLATION_ENV",
    "HumanApprovalRequiredError",
    "audit_signer_key_isolation",
    "batch_review_candidates",
    "build_approval_ticket_payload",
    "list_batch_candidates",
    "plan_batch_review_candidates",
    "read_review_audit",
    "require_human_reviewer",
    "resolve_review_allowed_signers",
    "resolve_signer_isolation_warn_enabled",
    "verify_candidate_for_apply",
    "verify_ssh_approval_signature",
]
