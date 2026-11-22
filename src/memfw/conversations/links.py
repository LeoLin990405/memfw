"""Rule-only conversation links, produced exclusively as review candidates."""

from __future__ import annotations

import json
import os
import re
import stat
import unicodedata
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml

from memfw.history.redact import has_secret
from memfw.history.sources.base import ConversationRecord

LinkKind = Literal["cite", "relate"]
_TOKEN_LOOKBEHIND = r"(?<![A-Za-z0-9_.:/\\-])"
_SAFE_DELIMITER = (
    r"(?=\Z|[ \t\r\n、，。；：！？（【《「『]"
    r"|(?<![./])(?:[)\]}>\"'）】》」』]+[.,;!?]?|[.,;!?][)\]}>\"'）】》」』]*)"
    r"(?=[ \n\r\t、，。；：！？]|\Z))"
)
_MEMORY = re.compile(
    rf"{_TOKEN_LOOKBEHIND}memory:(?![ \t\r\n])(.+?){_SAFE_DELIMITER}",
    re.DOTALL,
)
_NOTE = re.compile(
    rf"{_TOKEN_LOOKBEHIND}(?i:note:)(?![ \t\r\n])(.+?){_SAFE_DELIMITER}",
    re.DOTALL,
)
_WIKI_NOTE = re.compile(r"\[\[([^\[\]]+)\]\]")
_PROJECT = re.compile(
    rf"{_TOKEN_LOOKBEHIND}(?i:project[:=])(?![ \t\r\n])(.+?){_SAFE_DELIMITER}",
    re.DOTALL,
)
_UNSAFE_UNICODE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp", "Zs"})
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_MEMORY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@+=-]{0,199}$")
_BATCH_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")
_WINDOWS_DRIVE_PATH = re.compile(r"^[A-Za-z]:(?:[/\\]|$)")
_URL_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]+")
_DREAM_DIR = Path("_candidates") / "dream"
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_FORBIDDEN_CANDIDATE_KEYS = frozenset(
    {"text", "raw_text", "snippet", "transcript", "body", "content", "prompt"}
)
_ALLOWED_REASONS = frozenset({"conversation-cite-candidate", "conversation-relate-candidate"})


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
            changes={
                "edge": {
                    "kind": self.kind,
                    "target": self.target,
                    "app": self.app,
                    "session_id": self.session_id,
                    "offset": self.offset,
                }
            },
        )


def _has_control_or_backslash(value: str) -> bool:
    for ch in value:
        if ord(ch) < 32 or ord(ch) == 127 or ch == "\\":
            return True
        if ch != " " and unicodedata.category(ch) in _UNSAFE_UNICODE_CATEGORIES:
            return True
    return False


def _is_allowed_note_char(ch: str) -> bool:
    return ch.isalnum() or ch in {"/", ".", "-", "_", " "}


def _has_parent_traversal(value: str) -> bool:
    parts = PurePosixPath(value).parts
    return ".." in parts or any(part.strip() == ".." for part in parts)


def _safe_note(value: str, *, require_md: bool = False) -> str:
    if _has_control_or_backslash(value):
        return ""
    text = value.strip(" ")
    if (
        not text
        or not text.strip("./")
        or len(text) > 300
        or ".." in text
        or ":" in text
        or text.startswith(("/", "~"))
        or "://" in text
        or _WINDOWS_DRIVE.match(text)
        or _URL_SCHEME.match(text)
        or _has_parent_traversal(text)
        or not all(_is_allowed_note_char(ch) for ch in text)
        or any(part in {"", ".", ".."} or part.strip(" ") != part for part in text.split("/"))
        or (require_md and not text.lower().endswith(".md"))
    ):
        return ""
    if has_secret(text) or has_secret(f"note:{text}"):
        return ""
    return text


def _safe_slug(value: str) -> str:
    if _has_control_or_backslash(value):
        return ""
    cleaned = value.strip(" ")
    if (
        not cleaned
        or ".." in cleaned
        or cleaned.startswith(("/", "~"))
        or "://" in cleaned
        or _WINDOWS_DRIVE.match(cleaned)
        or not _SLUG.fullmatch(cleaned)
        or has_secret(cleaned)
        or has_secret(f"project:{cleaned}")
    ):
        return ""
    return cleaned


def _safe_memory_id(value: str) -> str:
    if _has_control_or_backslash(value):
        return ""
    cleaned = value.strip(" ")
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or cleaned.startswith(("/", "~"))
        or "://" in cleaned
        or _WINDOWS_DRIVE.match(cleaned)
        or not _MEMORY_ID.fullmatch(cleaned)
        or has_secret(cleaned)
        or has_secret(f"memory:{cleaned}")
    ):
        return ""
    return cleaned


def extract_conversation_links(record: ConversationRecord) -> list[ConversationLinkCandidate]:
    """Extract bounded refs from one record; source text is never retained."""

    found: list[ConversationLinkCandidate] = []
    seen_keys: set[tuple[LinkKind, str, str, str, int]] = set()
    project_slug = _safe_slug(record.project)

    def add(kind: LinkKind, target: str) -> None:
        if not target or has_secret(target):
            return
        dedup_key = (kind, target, record.agent, record.session_id, record.offset)
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        found.append(
            ConversationLinkCandidate(
                kind=kind,
                target=target,
                app=record.agent,
                session_id=record.session_id,
                offset=record.offset,
                project=project_slug,
            )
        )

    for match in _MEMORY.finditer(record.text):
        memory_id = _safe_memory_id(match.group(1))
        if memory_id:
            add("cite", f"memory:{memory_id}")
    for match in _NOTE.finditer(record.text):
        path = _safe_note(match.group(1), require_md=False)
        if path:
            add("cite", f"note:{path}")
    for match in _WIKI_NOTE.finditer(record.text):
        path = _safe_note(match.group(1), require_md=True)
        if path:
            add("cite", f"note:{path}")
    for match in _PROJECT.finditer(record.text):
        slug = _safe_slug(match.group(1))
        if slug:
            add("relate", f"project:{slug}")
    if project_slug:
        add("relate", f"project:{project_slug}")
    return found


def _validate_target(target: str, *, expected_action: str | None = None) -> None:
    if not isinstance(target, str) or _has_control_or_backslash(target) or has_secret(target):
        raise ValueError("unsafe target in link candidate")
    prefix, sep, rest = target.partition(":")
    if sep != ":" or not rest:
        raise ValueError(f"disallowed target format in link candidate: {target}")
    if prefix == "memory":
        if expected_action is not None and expected_action != "cite":
            raise ValueError("memory target must use action='cite'")
        if _safe_memory_id(rest) != rest:
            raise ValueError(f"disallowed memory target in link candidate: {target}")
        return
    if prefix == "note":
        if expected_action is not None and expected_action != "cite":
            raise ValueError("note target must use action='cite'")
        if _safe_note(rest, require_md=False) != rest:
            raise ValueError(f"disallowed note target in link candidate: {target}")
        return
    if prefix == "project":
        if expected_action is not None and expected_action != "relate":
            raise ValueError("project target must use action='relate'")
        if _safe_slug(rest) != rest:
            raise ValueError(f"disallowed project target in link candidate: {target}")
        return
    raise ValueError(f"disallowed target scheme in link candidate: {target}")


def _validate_serialized_tree(payload: Any) -> None:
    stack: list[Any] = [payload]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for key, value in current.items():
                if str(key).strip().lower() in _FORBIDDEN_CANDIDATE_KEYS:
                    raise ValueError(f"forbidden raw-text key in link candidate: {key}")
                stack.append(value)
        elif isinstance(current, (list, tuple)):
            stack.extend(current)
        elif isinstance(current, str):
            if (
                _has_control_or_backslash(current)
                or has_secret(current)
                or current.startswith(("/", "~"))
                or "://" in current
                or _WINDOWS_DRIVE_PATH.match(current)
                or _has_parent_traversal(current)
            ):
                raise ValueError("unsafe string in serialized link candidate")


def _validate_serialized_candidate(payload: dict[str, Any]) -> None:
    _validate_serialized_tree(payload)
    if payload.get("operation") != "link":
        raise ValueError("link candidate operation must be 'link'")
    action = payload.get("action")
    if action not in ("cite", "relate"):
        raise ValueError(f"disallowed link candidate action: {action}")
    reason = payload.get("reason")
    if reason not in _ALLOWED_REASONS:
        raise ValueError(f"disallowed link candidate reason: {reason}")
    oid = payload.get("oid", "")
    if not isinstance(oid, str) or (oid != "" and _safe_slug(oid) != oid):
        raise ValueError("disallowed oid in serialized link candidate")
    targets = payload.get("memory_ids")
    if not isinstance(targets, list) or not targets:
        raise ValueError("link candidate must carry non-empty memory_ids")
    for target in targets:
        _validate_target(target, expected_action=action)
    changes = payload.get("changes")
    if not isinstance(changes, dict):
        raise ValueError("link candidate changes must be a mapping")
    edge = changes.get("edge")
    if not isinstance(edge, dict):
        raise ValueError("link candidate changes must carry an edge mapping")
    if set(edge.keys()) != {"kind", "target", "app", "session_id", "offset"}:
        raise ValueError("edge must contain exact keys: kind, target, app, session_id, offset")
    if edge.get("kind") != action:
        raise ValueError("edge kind mismatch in serialized link candidate")
    edge_target = edge.get("target")
    if not isinstance(edge_target, str) or edge_target not in targets:
        raise ValueError("edge target mismatch in serialized link candidate")
    _validate_target(edge_target, expected_action=action)
    edge_app = edge.get("app")
    if not isinstance(edge_app, str) or not edge_app or _safe_slug(edge_app) != edge_app:
        raise ValueError("disallowed edge app in serialized link candidate")
    edge_session_id = edge.get("session_id")
    if (
        not isinstance(edge_session_id, str)
        or not edge_session_id
        or _has_control_or_backslash(edge_session_id)
        or edge_session_id.strip(" ") != edge_session_id
        or len(edge_session_id) > 200
        or ".." in edge_session_id
        or "/" in edge_session_id
        or not _SESSION_ID.fullmatch(edge_session_id)
        or has_secret(edge_session_id)
    ):
        raise ValueError("disallowed edge session_id in serialized link candidate")
    edge_offset = edge.get("offset")
    if not isinstance(edge_offset, int) or isinstance(edge_offset, bool) or edge_offset < 0:
        raise ValueError("disallowed edge offset in serialized link candidate")
    evidence = payload.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("link candidate must carry non-empty evidence")


def _validate_candidate_payload(candidate: LinkCandidate) -> None:
    _validate_serialized_candidate(candidate.as_dict())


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
    serialized_candidates = [candidate.as_dict() for candidate in candidates]
    for item in serialized_candidates:
        _validate_serialized_candidate(item)
    front: dict[str, Any] = {
        "dream_id": dream_id,
        "oid": oid,
        "created_at": created_at,
        "recorded_at": recorded_at,
        "authority": False,
        "candidates": serialized_candidates,
    }
    _validate_serialized_tree(front)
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
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"refusing to stage link candidates: {name} is a symlink")
    return True


def _cleanup_temp(work: int, temporary: str, base: int, written: list[str]) -> None:
    for name in written:
        try:
            os.unlink(name, dir_fd=work)
        except OSError:
            pass
    try:
        os.rmdir(temporary, dir_fd=base)
    except OSError:
        pass


def _stage_atomic(
    vault: Path,
    batch_id: str,
    candidates: list[LinkCandidate],
    report: dict[str, Any],
    *,
    created_at: str,
) -> bool:
    if not _BATCH_ID.fullmatch(batch_id):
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
            _validate_serialized_tree(full_report)
            _write_new(
                work,
                "report.json",
                json.dumps(full_report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            )
            written.append("report.json")
            if _exists(base, batch_id):
                _cleanup_temp(work, temporary, base, written)
                return False
            try:
                os.rename(temporary, batch_id, src_dir_fd=base, dst_dir_fd=base)
            except OSError:
                _cleanup_temp(work, temporary, base, written)
                return False
        except BaseException:
            _cleanup_temp(work, temporary, base, written)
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

    deduped: list[ConversationLinkCandidate] = []
    seen_keys: set[tuple[LinkKind, str, str, str, int]] = set()
    for link in links:
        key = (link.kind, link.target, link.app, link.session_id, link.offset)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(link)

    candidates = [link.to_candidate() for link in deduped]
    for candidate in candidates:
        _validate_candidate_payload(candidate)
    report = {
        "kind": "conversation-links-v1",
        "authority": False,
        "count": len(candidates),
        "counts_by_kind": {
            kind: sum(link.kind == kind for link in deduped) for kind in ("cite", "relate")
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
