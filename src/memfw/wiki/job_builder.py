"""Wiki Job Builder: candidate entries extracted from the Markdown memories.

Extraction is deterministic and extractive: a candidate's text is a verbatim
prefix of one section of one memory, so ``check`` can prove it by substring.
Memories outside the clearance (``local-private`` and ``unknown`` by default)
contribute nothing; they are only counted.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from memfw.core.catalog_admit import document_privacy_class
from memfw.core.models import MemoryDocument
from memfw.core.repository import Repository
from memfw.ports.privacy import admits

DEFAULT_CLEARANCE: Final[frozenset[str]] = frozenset({"public", "shared"})
MIN_TEXT_CHARS: Final = 20
MAX_TEXT_CHARS: Final = 1000
_HEADING: Final = re.compile(r"^#{2,3}[ \t]+(.+?)[ \t]*#*[ \t]*$", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class WikiCandidate:
    id: str
    source_id: str
    source_hash: str
    privacy: str
    tenant: str
    title: str
    text: str


@dataclass(slots=True)
class WikiJobPlan:
    candidates: list[WikiCandidate] = field(default_factory=list)
    withheld: int = 0  # memories outside the clearance (never listed by id)
    skipped: int = 0  # in clearance but with no usable section


def source_hash(document: MemoryDocument) -> str:
    return "sha256:" + hashlib.sha256(document.body.encode("utf-8")).hexdigest()


def candidate_id(source_id: str, ordinal: int, heading: str) -> str:
    raw = f"{source_id}\0{ordinal}\0{heading}".encode()
    return "w-" + hashlib.sha256(raw).hexdigest()[:16]


def sections(document: MemoryDocument) -> list[tuple[str, str]]:
    """``(heading, body)`` pairs; a memory with no ``##`` heading is one section."""

    body = document.body
    marks = list(_HEADING.finditer(body))
    if not marks:
        return [(document.title, body.strip())]
    found: list[tuple[str, str]] = []
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(body)
        found.append((mark.group(1).strip(), body[mark.end() : end].strip()))
    return found


def section_text(body: str) -> str:
    return body[:MAX_TEXT_CHARS].strip()


def build_jobs(
    root: Path | str,
    *,
    clearance: frozenset[str] = DEFAULT_CLEARANCE,
    tenant: str = "",
    source_ids: frozenset[str] | None = None,
) -> WikiJobPlan:
    """Candidates from every admitted, current memory of ``tenant`` (exact match)."""

    repository = Repository(Path(root))
    legacy = repository.legacy_privacy_default()
    unified = repository.privacy_missing_unified()
    plan = WikiJobPlan()
    for document in repository.list():
        if document.tenant != tenant or document.is_stub or document.superseded_by:
            continue
        if source_ids is not None and document.id not in source_ids:
            continue
        level = document_privacy_class(document, legacy=legacy, unified=unified)
        if not admits(clearance, level):
            plan.withheld += 1
            continue
        before = len(plan.candidates)
        for ordinal, (heading, body) in enumerate(sections(document)):
            text = section_text(body)
            if len(text) < MIN_TEXT_CHARS:
                continue
            plan.candidates.append(
                WikiCandidate(
                    id=candidate_id(document.id, ordinal, heading),
                    source_id=document.id,
                    source_hash=source_hash(document),
                    privacy=level,
                    tenant=document.tenant,
                    title=heading,
                    text=text,
                )
            )
        if len(plan.candidates) == before:
            plan.skipped += 1
    return plan
