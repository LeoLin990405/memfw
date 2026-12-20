"""The one read-side rule for approved wiki entries.

Both readers of the wiki (``WikiRecallProvider`` and the Runtime's read-only
wiki tools) call ``servable_source``, so they cannot disagree about who may see
an entry. An entry is served only when its own tenant and privacy, the source
memory's current tenant and privacy, and the source's content hash all still
pass. Anything that cannot be read or proven is not served (fail closed).
"""

from __future__ import annotations

import re
from typing import Final

from memfw.core.catalog_admit import document_privacy_class
from memfw.core.models import MemoryDocument
from memfw.core.repository import Repository
from memfw.ports.privacy import admits

from .job_builder import source_hash

_TOKEN: Final = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]", re.IGNORECASE)


def tokens(text: str) -> set[str]:
    return {t.lower() for t in _TOKEN.findall(text)}


def score(wanted: set[str], title: str, text: str) -> float:
    """Title hits count double; ``0`` means no hit."""

    return len(wanted & tokens(title)) * 2.0 + len(wanted & tokens(text))


def servable_source(
    repository: Repository,
    source_id: str,
    *,
    privacy: str,
    digest: str,
    tenant: str,
    clearance: frozenset[str],
    legacy: str,
    unified: bool,
) -> MemoryDocument | None:
    """The source memory when the entry may be served, else ``None``.

    ``privacy`` and ``digest`` are the entry's recorded privacy and source
    hash. The source's *current* level must be admitted by ``clearance`` and
    equal ``privacy``, so a source that became stricter (or looser) withdraws
    the entry.
    """

    try:
        document = repository.get(source_id)
    except Exception:  # noqa: BLE001 - a bad source is simply not served
        return None
    if document is None or document.tenant != tenant or source_hash(document) != digest:
        return None
    level = document_privacy_class(document, legacy=legacy, unified=unified)
    if not admits(clearance, level) or level != privacy:
        return None
    return document
