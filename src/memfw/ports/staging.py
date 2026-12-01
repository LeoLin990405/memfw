"""Reference staging for ingestors: candidates only, idempotent, contained.

An ingestor may call ``stage_candidates`` instead of writing files itself.
It enforces the ingest contract: a proposal id and a source are required,
files land only under ``<vault>/_candidates/<ingestor>/``, and staging the
same record twice returns the same candidate id without writing again.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from .types import DerivedView, IngestItem, StageResult, check_name
from .write_gate import WriteGateHook, enforce_outcome_allowed, resolve_default_write_gate_hook

CANDIDATES_DIR = "_candidates"
TRASH_DIR = "_trash"
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

_PROPOSAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SOURCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


class StagingError(ValueError):
    """The ingest contract was not met; nothing was written."""


def content_sha256(item: IngestItem) -> str:
    """Digest of what an item says: title, body and metadata."""

    payload = json.dumps(
        {"title": item.title, "body": item.body, "metadata": dict(sorted(item.metadata.items()))},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def candidate_id(ingestor: str, source: str, item: IngestItem) -> str:
    """Stable id from who staged it, where it came from, its ref and its content.

    The content is part of the id: the same ``external_ref`` with changed
    content is a new candidate, never silently dropped as a duplicate.
    """

    key = "\x00".join((ingestor, source, item.external_ref, content_sha256(item)))
    return f"cand-{hashlib.sha256(key.encode('utf-8')).hexdigest()[:24]}"


def candidate_directory(vault: Path, ingestor: str) -> Path:
    """``<vault>/_candidates/<ingestor>``; refuses symlinks on the way."""

    check_name(ingestor, what="ingestor")
    root = Path(vault).expanduser().resolve()
    if not (root / "vault.yaml").is_file():
        raise StagingError("vault root does not exist")
    base = root / CANDIDATES_DIR
    target = base / ingestor
    for part in (base, target):
        if part.is_symlink():
            raise StagingError(f"{part.name} must not be a symlink")
    target.mkdir(parents=True, exist_ok=True)
    resolved = target.resolve()
    if resolved.parent != base.resolve() or base.resolve().parent != root:
        raise StagingError("candidate directory escapes the vault")
    return resolved


def check_ingest_args(proposal_id: str, source: str) -> None:
    """The ingest contract's required arguments. Raises ``StagingError``."""

    if not isinstance(proposal_id, str) or not _PROPOSAL_RE.fullmatch(proposal_id):
        raise StagingError("proposal_id required")
    if not isinstance(source, str) or not _SOURCE_RE.fullmatch(source):
        raise StagingError("source required")


def _item_proposal_id(proposal_id: str, identifier: str) -> str:
    if len(proposal_id) <= 80:
        return f"{proposal_id}:{identifier}"
    digest = hashlib.sha256(proposal_id.encode("utf-8")).hexdigest()[:12]
    return f"{proposal_id[:67]}-{digest}:{identifier}"


def _open_dir_nofollow(parent_fd: int, name: str, *, create: bool = False) -> int:
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise StagingError(f"{name} must not be a symlink") from None
        raise StagingError(f"cannot open directory {name}: {exc.strerror}") from exc


def trash_staged_file(vault: Path | str, target: Path | str) -> Path | None:
    """Safely move a staged file inside ``_candidates/`` to ``_candidates/_trash/``."""

    vault_dir = Path(vault).expanduser()
    resolved_vault = vault_dir.resolve()
    raw_target = Path(target).expanduser()
    candidate_path = raw_target if raw_target.is_absolute() else (vault_dir / raw_target)
    if candidate_path.is_symlink():
        return None
    try:
        rel = candidate_path.relative_to(vault_dir)
    except ValueError:
        try:
            rel = candidate_path.relative_to(resolved_vault)
        except ValueError:
            try:
                rel = candidate_path.resolve().relative_to(resolved_vault)
            except ValueError:
                return None
    parts = rel.parts
    if len(parts) < 3 or parts[0] != CANDIDATES_DIR:
        return None

    cursor = vault_dir
    for part in parts:
        cursor = cursor / part
        if cursor.is_symlink():
            return None

    opened: list[int] = []
    try:
        root_fd = os.open(resolved_vault, _DIR_FLAGS & ~getattr(os, "O_NOFOLLOW", 0))
        opened.append(root_fd)
        cand_fd = _open_dir_nofollow(root_fd, CANDIDATES_DIR, create=False)
        opened.append(cand_fd)
        src_fd = cand_fd
        for part in parts[1:-1]:
            src_fd = _open_dir_nofollow(src_fd, part, create=False)
            opened.append(src_fd)
        filename = parts[-1]
        try:
            st = os.stat(filename, dir_fd=src_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        trash_fd = _open_dir_nofollow(cand_fd, TRASH_DIR, create=True)
        opened.append(trash_fd)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        dest_name = f"{stamp}-{secrets.token_hex(6)}-{filename}"
        os.link(filename, dest_name, src_dir_fd=src_fd, dst_dir_fd=trash_fd)
        os.unlink(filename, dir_fd=src_fd)
        return Path(CANDIDATES_DIR) / TRASH_DIR / dest_name
    except (OSError, StagingError):
        return None
    finally:
        for fd in reversed(opened):
            os.close(fd)


def run_write_gate_for_items(
    vault: Path,
    *,
    proposal_id: str,
    prepared: Sequence[tuple[str, IngestItem]],
    source: str | None = None,
    write_gate_hook: WriteGateHook | None = None,
) -> tuple[set[str], list[Path]]:
    """Shared two-phase preflight + quarantine runner for stdlib ingestors (M9 #5, Nit #8)."""

    hook = (
        write_gate_hook
        if write_gate_hook is not None
        else resolve_default_write_gate_hook(vault)
    )
    if hook is None or hook.mode == "off":
        return set(), []
    if hook.mode == "enforce":
        for identifier, item in prepared:
            extra_meta = {"item_metadata": dict(item.metadata)} if item.metadata else None
            preflight = hook.check_write(
                vault,
                entry_path="candidates",
                content=item.body,
                title=item.title,
                proposal_id=_item_proposal_id(proposal_id, identifier),
                source_path=item.external_ref,
                source=source,
                extra=extra_meta,
                stage_on_quarantine=False,
            )
            enforce_outcome_allowed(preflight)

    quarantined_ids: set[str] = set()
    quarantined_paths: list[Path] = []
    vault_root = Path(vault).expanduser()
    try:
        for identifier, item in prepared:
            extra_meta = {"item_metadata": dict(item.metadata)} if item.metadata else None
            outcome = hook.check_write(
                vault,
                entry_path="candidates",
                content=item.body,
                title=item.title,
                proposal_id=_item_proposal_id(proposal_id, identifier),
                source_path=item.external_ref,
                source=source,
                extra=extra_meta,
                stage_on_quarantine=(hook.mode == "enforce"),
            )
            if hook.mode == "enforce":
                enforce_outcome_allowed(outcome)
            if outcome.quarantined:
                quarantined_ids.add(identifier)
                if outcome.staged_path and not outcome.idempotent_reuse:
                    quarantined_paths.append(vault_root / outcome.staged_path)
    except Exception:
        for q_path in quarantined_paths:
            trash_staged_file(vault_root, q_path)
        raise
    return quarantined_ids, quarantined_paths


def stage_candidates(
    vault: Path,
    ingestor: str,
    items: Sequence[IngestItem],
    *,
    proposal_id: str,
    source: str,
    write_gate_hook: WriteGateHook | None = None,
) -> StageResult:
    """Write one JSON candidate per item; identical existing candidates are reused.

    Every item is validated and serialised before anything is written, so a
    bad item leaves the directory untouched. Each file is written to a
    temporary name and linked into place, which fails if the name exists;
    an existing file counts as a duplicate only when its content digest
    matches, otherwise staging stops with ``StagingError``.
    """

    check_ingest_args(proposal_id, source)
    check_name(ingestor, what="ingestor")
    prepared: list[tuple[str, str, bytes, IngestItem]] = []
    batch: set[str] = set()
    duplicates: list[str] = []
    for item in items:
        if not isinstance(item, IngestItem):
            raise StagingError("items must be IngestItem values")
        try:
            digest = content_sha256(item)
            identifier = candidate_id(ingestor, source, item)
            record = {
                "candidate_id": identifier,
                "content_sha256": digest,
                "ingestor": ingestor,
                "proposal_id": proposal_id,
                "source": source,
                "external_ref": item.external_ref,
                "title": item.title,
                "body": item.body,
                "metadata": dict(sorted(item.metadata.items())),
                "status": "staged",
            }
            data = json.dumps(
                record, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise StagingError("item is not serialisable") from exc
        if identifier in batch:
            duplicates.append(identifier)
            continue
        batch.add(identifier)
        prepared.append((identifier, digest, data + b"\n", item))

    quarantined_ids, quarantined_paths = run_write_gate_for_items(
        vault,
        proposal_id=proposal_id,
        prepared=[(identifier, item) for identifier, _digest, _data, item in prepared],
        source=source,
        write_gate_hook=write_gate_hook,
    )

    staged: list[str] = []
    vault_root = Path(vault).expanduser()
    try:
        directory = candidate_directory(vault, ingestor)
        for identifier, digest, data, _item in prepared:
            if identifier in quarantined_ids:
                continue
            if _write_new(directory, identifier, data):
                staged.append(identifier)
                continue
            if _existing_digest(directory / f"{identifier}.json") != digest:
                raise StagingError("a different candidate already uses this id")
            duplicates.append(identifier)
        return StageResult(staged=tuple(staged), duplicates=tuple(duplicates))
    except Exception:
        for q_path in quarantined_paths:
            trash_staged_file(vault_root, q_path)
        raise


def _write_new(directory: Path, identifier: str, data: bytes) -> bool:
    """Atomically create ``<identifier>.json``. ``False`` when it already exists."""

    return create_exclusive(directory, identifier, ".json", data)


def create_exclusive(directory: Path, stem: str, suffix: str, data: bytes) -> bool:
    """Atomically create ``<stem><suffix>`` in ``directory``; ``False`` if it exists.

    The data is written and fsynced under a temporary name first and then
    linked into place, so a reader never sees a partial file and an existing
    file is never replaced.
    """

    temporary = directory / f".{stem}.{secrets.token_hex(8)}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, directory / f"{stem}{suffix}")
        except FileExistsError:
            return False
        return True
    finally:
        temporary.unlink(missing_ok=True)


def _existing_digest(path: Path) -> str:
    if path.is_symlink():
        return ""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    value = record.get("content_sha256") if isinstance(record, dict) else None
    return value if isinstance(value, str) else ""


def check_view_citations(view: DerivedView, exists: Callable[[str], bool]) -> DerivedView:
    """Reject a view that cites a memory the vault does not have.

    A citation that names no memory (empty ``memory_id``) or whose ``ref`` is
    not a ``mem:`` ref is refused before ``exists`` is asked (ports 0.4.0), so
    a path-based ``exists`` can never accept a ``kh:``/``att:``/``wiki:`` ref.
    """

    for citation in view.citations:
        if not citation.memory_id or citation.ref_kind not in (None, "memory"):
            raise ValueError("view cites something that is not a memory")
    missing = [memory_id for memory_id in view.cited_ids() if not exists(memory_id)]
    if missing:
        raise ValueError(f"view cites {len(missing)} unknown memory id(s)")
    return view


__all__ = [
    "CANDIDATES_DIR",
    "TRASH_DIR",
    "StagingError",
    "candidate_directory",
    "candidate_id",
    "check_ingest_args",
    "content_sha256",
    "create_exclusive",
    "check_view_citations",
    "run_write_gate_for_items",
    "stage_candidates",
    "trash_staged_file",
]
