"""Opt-in lexical ontology recall over ``MEMFW_CATALOG_DB``.

Nothing imports this module on the default recall path. Operators must name
``memfw.recall.ontology_catalog:factory`` explicitly under
``runtime.recall.adapters``; the factory then reads ``MEMFW_CATALOG_DB``.
Missing, corrupt or stale state marks only this provider unavailable.

The provider emits memory-id and ``kh:`` path candidates without body text.
It rejects the same catalog's active memory/note tombstones before emitting;
a tombstone read error fails this provider closed. Live vault and note
resolvers plus recall policy still make the remaining final kind, tenant,
privacy, source, status and validity decisions. Coordinator fusion keeps the
memory and note lanes separate.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from memfw_catalog.query import MAX_QUERY_LIMIT, AboutHit, CatalogQuery, CatalogQueryError

from memfw.ports import Availability, Candidate, ProviderUnavailable, RecallBudget

NAME = "catalog-ontology"
#: Documented lexical approximations, also stable enough for diagnostics/tests.
APPROXIMATIONS = (
    "normalised_exact_labels",
    "ambiguous_aliases_fail_closed",
    "merged_targets_only_no_taxonomy_expansion",
)


def _reason(error: CatalogQueryError) -> str:
    return {
        "missing": "catalog_missing",
        "corrupt": "catalog_corrupt",
        "stale": "catalog_stale",
        "tombstones": "catalog_tombstones",
    }[error.reason]


class CatalogOntologyProvider:
    """Resolve query labels through catalog aliases and emit visible ``about`` sources."""

    lexical = True
    approximations = APPROXIMATIONS

    def __init__(
        self,
        database: str | os.PathLike[str] | None,
        *,
        name: str = NAME,
        scope: str = "",
    ) -> None:
        if not isinstance(name, str) or not name:
            raise ValueError("name must be a non-empty string")
        if not isinstance(scope, str):
            raise ValueError("scope must be a string")
        self.name = name
        self.scope = scope.strip()
        self.database = Path(database).expanduser().absolute() if database else None
        self.query = CatalogQuery(self.database) if self.database is not None else None
        self.projection_version = ""

    def available(self) -> Availability:
        if self.query is None:
            return Availability.missing("no_catalog")
        try:
            status = self.query.status()
        except (CatalogQueryError, OSError, ValueError) as exc:
            if isinstance(exc, CatalogQueryError):
                return Availability.missing(_reason(exc))
            return Availability.missing("catalog_corrupt")
        self.projection_version = status.authority_head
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
        del as_of  # temporal admission is intentionally left to the existing policy
        if self.query is None or self.database is None:
            raise ProviderUnavailable("no_catalog")
        bounded = min(limit, budget.max_candidates, MAX_QUERY_LIMIT)
        try:
            # One transaction covers status, the validated active tombstones and
            # about hits. Filtering precedes the page limit inside the query.
            result = self.query.about(
                query,
                tenant=tenant,
                scope=self.scope,
                limit=bounded,
                exclude_tombstoned=True,
            )
        except CatalogQueryError as exc:
            raise ProviderUnavailable(_reason(exc)) from None
        self.projection_version = result.authority_head
        candidates: list[Candidate] = []
        for hit in result.hits:
            ref, kind = _candidate_ref(hit)
            if ref is None or kind is None:
                continue  # malformed catalog refs cannot escape as another ref kind
            candidates.append(
                Candidate(
                    ref=ref,
                    ref_kind=kind,
                    score=hit.score,
                    provider=self.name,
                    rank=len(candidates) + 1,
                    extra={"why": "ontology:alias", "kind": hit.kind},
                )
            )
            if len(candidates) >= bounded:
                break
        return candidates


def _candidate_ref(
    hit: AboutHit,
) -> tuple[str | None, Literal["memory_id", "path"] | None]:
    if hit.kind == "memory" and hit.ref.startswith("mem:"):
        identifier = hit.ref[4:]
        return (identifier, "memory_id") if identifier else (None, None)
    if hit.kind == "note" and hit.ref.startswith("kh:"):
        path = hit.ref[3:]
        return (hit.ref, "path") if path else (None, None)
    return None, None


def factory(settings: Mapping[str, Any]) -> CatalogOntologyProvider:
    """Build cheaply from one explicit ``runtime.recall.adapters`` entry."""

    unknown = set(settings) - {"vault", "embedder", "name", "scope"}
    if unknown:
        raise ValueError("unknown catalog ontology settings")
    name = settings.get("name", NAME)
    scope = settings.get("scope", "")
    if not isinstance(name, str) or not isinstance(scope, str):
        raise ValueError("name and scope must be strings")
    database = os.environ.get("MEMFW_CATALOG_DB") or None
    return CatalogOntologyProvider(database, name=name, scope=scope)


__all__ = [
    "APPROXIMATIONS",
    "NAME",
    "CatalogOntologyProvider",
    "factory",
]
