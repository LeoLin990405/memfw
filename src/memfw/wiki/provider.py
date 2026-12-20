"""``WikiRecallProvider``: approved wiki entries as a unified-recall provider.

Enable it with ``runtime.recall.adapters: [{factory: "memfw.wiki.provider:factory"}]``.
Hits are references to the *source memory* (never wiki text), so a reader gets
the authoritative Markdown. An entry is returned only when its own privacy,
the source memory's current privacy and its content hash all still pass.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from memfw.core.repository import Repository
from memfw.ports.privacy import admits, parse_clearance
from memfw.ports.types import Availability, Candidate, RecallBudget

from .job_builder import DEFAULT_CLEARANCE
from .read import score as entry_score
from .read import servable_source, tokens
from .store import WikiStore


class WikiRecallProvider:
    name = "wiki"

    def __init__(self, vault: Path | str, *, clearance: frozenset[str] | None = None) -> None:
        self.store = WikiStore(vault)
        self.clearance = DEFAULT_CLEARANCE if clearance is None else clearance

    def available(self) -> Availability:
        return Availability.ok()

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: datetime | None,
    ) -> Sequence[Candidate]:
        del budget, as_of
        wanted = tokens(query)
        if not wanted or limit <= 0:
            return []
        scored: list[tuple[float, str, str, str, str]] = []
        for row in self.store.index_rows(readonly=True):
            entry_id, source_id, row_tenant, privacy, digest, title, text = row
            if row_tenant != tenant or not admits(self.clearance, privacy):
                continue
            score = entry_score(wanted, title, text)
            if score > 0:
                scored.append((score, entry_id, source_id, privacy, digest))
        scored.sort(key=lambda item: (-item[0], item[1]))
        repository = Repository(self.store.root)
        legacy = repository.legacy_privacy_default()
        unified = repository.privacy_missing_unified()
        found: list[Candidate] = []
        seen: set[str] = set()
        for score, entry_id, source_id, privacy, digest in scored:
            if source_id in seen:
                continue
            document = servable_source(
                repository,
                source_id,
                privacy=privacy,
                digest=digest,
                tenant=tenant,
                clearance=self.clearance,
                legacy=legacy,
                unified=unified,
            )
            if document is None:
                continue
            seen.add(source_id)
            found.append(
                Candidate(
                    ref=source_id,
                    ref_kind="memory_id",
                    score=score,
                    provider=self.name,
                    rank=len(found) + 1,
                    extra={"kind": "wiki", "locator": entry_id},
                )
            )
            if len(found) >= limit:
                break
        return found


def factory(settings: Mapping[str, Any]) -> WikiRecallProvider:
    """Adapter factory: ``options.clearance`` (default ``public,shared``)."""

    raw = settings.get("clearance")
    clearance = parse_clearance(raw) if raw is not None else None
    return WikiRecallProvider(str(settings["vault"]), clearance=clearance)
