"""Rule-only conversation links, produced exclusively as review candidates."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from memfw.dream.model import Candidate, EvidenceRef
from memfw.dream.stage import DreamExistsError, stage
from memfw.history.sources.base import ConversationRecord

LinkKind = Literal["cite", "relate"]
_MEMORY = re.compile(r"\bmemory:([A-Za-z0-9][A-Za-z0-9_.-]{0,127})")
_NOTE = re.compile(r"\bnote:([^\s\]]+\.md)", re.IGNORECASE)
_WIKI_NOTE = re.compile(r"\[\[([^\[\]\n]+\.md)\]\]", re.IGNORECASE)
_PROJECT = re.compile(
    r"\bproject[:=]([A-Za-z0-9][A-Za-z0-9_.-]{0,63})(?![A-Za-z0-9_./-])",
    re.IGNORECASE,
)
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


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

    def to_candidate(self) -> Candidate:
        return Candidate(
            operation="link",
            action=self.kind,
            memory_ids=[self.target],
            reason=f"conversation-{self.kind}-candidate",
            oid=self.project,
            evidence=[
                EvidenceRef(
                    ref=f"{self.app}:{self.session_id}@{self.offset}",
                    polarity="support",
                    session_id=self.session_id,
                )
            ],
            changes={"edge": self.as_dict()},
        )


def _safe_note(value: str) -> str:
    text = value.strip().strip("\"'")
    path = PurePosixPath(text)
    if (
        not text
        or len(text) > 300
        or text.startswith(("/", "~", "\\"))
        or ".." in path.parts
        or "\x00" in text
        or "://" in text
        or "\\" in text
    ):
        return ""
    return text


def _safe_slug(value: str) -> str:
    return value if _SLUG.fullmatch(value) else ""


def extract_conversation_links(record: ConversationRecord) -> list[ConversationLinkCandidate]:
    """Extract bounded refs from one record; source text is never retained."""

    found: list[ConversationLinkCandidate] = []

    def add(kind: LinkKind, target: str) -> None:
        if not target:
            return
        candidate = ConversationLinkCandidate(
            kind=kind,
            target=target,
            app=record.agent,
            session_id=record.session_id,
            offset=record.offset,
            project=record.project if _safe_slug(record.project) else "",
        )
        if candidate not in found:
            found.append(candidate)

    for match in _MEMORY.finditer(record.text):
        add("cite", f"memory:{match.group(1)}")
    for pattern in (_NOTE, _WIKI_NOTE):
        for match in pattern.finditer(record.text):
            path = _safe_note(match.group(1))
            if path:
                add("cite", f"note:{path}")
    for match in _PROJECT.finditer(record.text):
        slug = _safe_slug(match.group(1))
        if slug:
            add("relate", f"project:{slug}")
    if _safe_slug(record.project):
        add("relate", f"project:{record.project}")
    return found


def stage_conversation_links(
    vault: Path,
    batch_id: str,
    links: list[ConversationLinkCandidate],
    *,
    created_at: str,
) -> bool:
    """Stage only candidates; repeat publication of one batch is idempotent."""

    candidates = [link.to_candidate() for link in links]
    report = {
        "kind": "conversation-links-v1",
        "authority": False,
        "count": len(candidates),
        "counts_by_kind": {
            kind: sum(link.kind == kind for link in links) for kind in ("cite", "relate")
        },
    }
    try:
        stage(vault, batch_id, candidates, report, created_at=created_at)
    except DreamExistsError:
        return False
    return True


__all__ = [
    "ConversationLinkCandidate",
    "extract_conversation_links",
    "stage_conversation_links",
]
