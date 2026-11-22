"""Rule-only conversation links, produced exclusively as review candidates."""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml

from memfw.history.redact import has_secret
from memfw.history.sources.base import ConversationRecord

LinkKind = Literal["cite", "relate"]
_MEMORY = re.compile(r"\bmemory:([A-Za-z0-9][A-Za-z0-9_.-]{0,127})")
_NOTE = re.compile(r"\bnote:([^\s\]]+\.md)", re.IGNORECASE)
_WIKI_NOTE = re.compile(r"\[\[([^\[\]\n\r\t]+\.md)\]\]", re.IGNORECASE)
_PROJECT = re.compile(
    r"\bproject[:=]([A-Za-z0-9][A-Za-z0-9_.-]{0,63})(?![A-Za-z0-9_./-])",
    re.IGNORECASE,
)
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_BATCH_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")
_UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]+")
_DREAM_DIR = Path("_candidates") / "dream"
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_FORBIDDEN_CANDIDATE_KEYS = frozenset({"text", "raw_text", "snippet", "transcript", "body"})


@dataclass(frozen=True)
class LinkEvidenceRef:
    """Opaque pointer to a conversation turn: never a file path or raw text."""

    ref: str
    polarity: Literal["support", "contradict", "neutral"]
    session_id: str = ""
    timestamp: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LinkCandidate:
    """Candidate representation compatible with dream candidate staging."""

    operation: Literal["verify", "curate", "distill", "promote", "link"]
    action: str
    memory_ids: list[str]
    reason: str
    oid: str = ""
    evidence: list[LinkEvidenceRef] = field(default_factory=list)
    changes: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "action": self.action,
            "memory_ids": list(self.memory_ids),
            "oid": self.oid,
            "reason": self.reason,
            "evidence": [item.as_dict() for item in self.evidence],
            "changes": dict(self.changes),
        }


@dataclass(frozen=True)
class ConversationLinkCandidate:
    kind: LinkKind
    target: str
    app: str
    session_id: str
    offset: int
    project: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_candidate(self) -> LinkCandidate:
        return LinkCandidate(
            operation="link",
            action=self.kind,
            memory_ids=[self.target],
            reason=f"conversation-{self.kind}-candidate",
            oid=self.project,
            evidence=[
                LinkEvidenceRef(
                    ref=f"{self.app}:{self.session_id}@{self.offset}",
                    polarity="support",
                    session_id=self.session_id,
                )
            ],
            changes={"edge": self.as_dict()},
        )


def _safe_note(value: str) -> str:
    text = value.strip().strip("\"'")
    if (
        not text
        or len(text) > 300
        or text.startswith(("/", "~", "\\"))
        or any(ch in text for ch in ("\x00", "\n", "\r", "\t"))
        or "://" in text
        or "\\" in text
    ):
        return ""
    path = PurePosixPath(text)
    if ".." in path.parts or has_secret(text):
        return ""
    return text


def _safe_slug(value: str) -> str:
    cleaned = value.strip()
    if not _SLUG.fullmatch(cleaned) or has_secret(cleaned):
        return ""
    return cleaned


def _safe_memory_id(value: str) -> str:
    cleaned = value.strip()
    if not cleaned or ".." in cleaned or has_secret(cleaned):
        return ""
    return cleaned


def extract_conversation_links(record: ConversationRecord) -> list[ConversationLinkCandidate]:
    """Extract bounded refs from one record; source text is never retained."""

    found: list[ConversationLinkCandidate] = []
    project_slug = _safe_slug(record.project)

    def add(kind: LinkKind, target: str) -> None:
        if not target or has_secret(target):
            return
        candidate = ConversationLinkCandidate(
            kind=kind,
            target=target,
            app=record.agent,
            session_id=record.session_id,
            offset=record.offset,
            project=project_slug,
        )
        if candidate not in found:
            found.append(candidate)

    for match in _MEMORY.finditer(record.text):
        memory_id = _safe_memory_id(match.group(1))
        if memory_id:
            add("cite", f"memory:{memory_id}")
    for pattern in (_NOTE, _WIKI_NOTE):
        for match in pattern.finditer(record.text):
            path = _safe_note(match.group(1))
            if path:
                add("cite", f"note:{path}")
    for match in _PROJECT.finditer(record.text):
        slug = _safe_slug(match.group(1))
        if slug:
            add("relate", f"project:{slug}")
    if project_slug:
        add("relate", f"project:{project_slug}")
    return found


def _validate_candidate_payload(candidate: LinkCandidate) -> None:
    payload = candidate.as_dict()
    stack: list[Any] = [payload]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for key, value in current.items():
                if str(key) in _FORBIDDEN_CANDIDATE_KEYS:
                    raise ValueError(f"forbidden raw-text key in link candidate: {key}")
                stack.append(value)
        elif isinstance(current, list):
            stack.extend(current)
        elif isinstance(current, str):
            if has_secret(current) or "\x00" in current:
                raise ValueError("unsafe string in serialized link candidate")
    for target in candidate.memory_ids:
        if target.startswith(("note:/", "note:~", "note:\\", "memory:/", "memory:~")):
            raise ValueError("refused target path in link candidate")
        if ".." in target or "://" in target:
            raise ValueError("refused target path in link candidate")


def _candidate_filename(oid: str) -> str:
    cleaned = _UNSAFE_FILENAME.sub("_", oid).strip("._") or "unnamed"
    return f"{cleaned[:120]}.md"


def _render_concept(
    dream_id: str,
    oid: str,
    candidates: list[LinkCandidate],
    created_at: str,
    recorded_at: str,
) -> str:
    front: dict[str, Any] = {
        "dream_id": dream_id,
        "oid": oid,
        "created_at": created_at,
        "recorded_at": recorded_at,
        "authority": False,
        "candidates": [candidate.as_dict() for candidate in candidates],
    }
    lines = [f"# Dream candidates for {oid}", ""]
    for candidate in candidates:
        targets = ", ".join(candidate.memory_ids) or "-"
        lines.append(
            f"- **{candidate.action}** ({candidate.operation}) {targets}: {candidate.reason}"
        )
        if candidate.evidence:
            refs = ", ".join(f"{item.ref} ({item.polarity})" for item in candidate.evidence)
            lines.append(f"  - evidence: {refs}")
    lines += [
        "",
        "These are proposals. Nothing here has changed the vault; a human decides.",
        "Evidence refs point into the transcript index (`memfw history read REF`).",
    ]
    dumped = yaml.safe_dump(front, allow_unicode=True, sort_keys=False).rstrip()
    return f"---\n{dumped}\n---\n\n" + "\n".join(lines) + "\n"


def _child_dir(parent: int, name: str, *, create: bool) -> int:
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=parent)
    except OSError as exc:
        raise ValueError(
            f"refusing to stage link candidates: {name} is not a plain directory ({exc.strerror})"
        ) from exc


def _write_new(directory: int, name: str, text: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(name, flags, 0o600, dir_fd=directory)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())


def _exists(directory: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _stage_atomic(
    vault: Path,
    batch_id: str,
    candidates: list[LinkCandidate],
    report: dict[str, Any],
    *,
    created_at: str,
) -> bool:
    if not _BATCH_ID.match(batch_id):
        raise ValueError("dream id must be 1-96 characters of letters, digits, '.', '_' or '-'")
    recorded_at = datetime.now(UTC).isoformat()
    grouped: dict[str, list[LinkCandidate]] = defaultdict(list)
    for candidate in candidates:
        grouped[candidate.oid or "unlinked"].append(candidate)
    ordered_groups = dict(sorted(grouped.items()))

    opened: list[int] = []
    try:
        root = os.open(Path(vault), _DIR_FLAGS & ~getattr(os, "O_NOFOLLOW", 0))
        opened.append(root)
        candidates_dir = _child_dir(root, _DREAM_DIR.parts[0], create=True)
        opened.append(candidates_dir)
        base = _child_dir(candidates_dir, _DREAM_DIR.parts[1], create=True)
        opened.append(base)
        if _exists(base, batch_id):
            return False
        temporary = f".tmp-{batch_id}-{os.getpid()}-{os.urandom(4).hex()}"
        try:
            os.mkdir(temporary, 0o700, dir_fd=base)
        except OSError as exc:
            raise ValueError(f"cannot create staging directory: {exc.strerror}") from exc
        work = _child_dir(base, temporary, create=False)
        opened.append(work)
        written: list[str] = []
        try:
            names: dict[str, str] = {}
            for oid, items in ordered_groups.items():
                name = _candidate_filename(oid)
                if name in names.values():
                    stem = name[:-3]
                    counter = 2
                    while f"{stem}-{counter}.md" in names.values():
                        counter += 1
                    name = f"{stem}-{counter}.md"
                names[oid] = name
                rendered = _render_concept(batch_id, oid, items, created_at, recorded_at)
                _write_new(work, name, rendered)
                written.append(name)
            full_report = {**report, "files": names, "recorded_at": recorded_at}
            _write_new(
                work,
                "report.json",
                json.dumps(full_report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            )
            written.append("report.json")
            if _exists(base, batch_id):
                return False
            try:
                os.rename(temporary, batch_id, src_dir_fd=base, dst_dir_fd=base)
            except OSError:
                return False
        except BaseException:
            for name in written:
                try:
                    os.unlink(name, dir_fd=work)
                except OSError:
                    pass
            try:
                os.rmdir(temporary, dir_fd=base)
            except OSError:
                pass
            raise
    except NotADirectoryError as exc:
        raise ValueError(f"refusing to stage link candidates: {exc.strerror}") from exc
    finally:
        for descriptor in reversed(opened):
            os.close(descriptor)
    return True


def stage_conversation_links(
    vault: Path,
    batch_id: str,
    links: list[ConversationLinkCandidate],
    *,
    created_at: str,
) -> bool:
    """Stage only candidates; repeat publication of one batch is idempotent."""

    candidates = [link.to_candidate() for link in links]
    for candidate in candidates:
        _validate_candidate_payload(candidate)
    report = {
        "kind": "conversation-links-v1",
        "authority": False,
        "count": len(candidates),
        "counts_by_kind": {
            kind: sum(link.kind == kind for link in links) for kind in ("cite", "relate")
        },
    }
    return _stage_atomic(vault, batch_id, candidates, report, created_at=created_at)


__all__ = [
    "ConversationLinkCandidate",
    "LinkCandidate",
    "LinkEvidenceRef",
    "extract_conversation_links",
    "stage_conversation_links",
]
