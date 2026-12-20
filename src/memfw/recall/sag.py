"""One-hop structure retrieval. The structure reader has no authority to return text.

Readers expose bounded edges from admitted seeds. Only a complete, approved
card or wiki page may link its evidence. Candidate ids go through Coordinator
again, just like hits from a search index.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from typing import Literal

from ._ports import MEMORY_ID_RE, Availability, Candidate, RecallBudget
from .policy import FilterPolicy

MAX_SEEDS = 8
MAX_EDGES = 64
MAX_REFS = 16


@dataclass(frozen=True, slots=True)
class StructureEdge:
    seed: str
    kind: Literal["related", "concept", "card", "wiki"]
    targets: tuple[str, ...]
    approved: bool = False


StructureReader = Callable[
    [tuple[str, ...], FilterPolicy, Callable[[], bool]], Iterable[StructureEdge]
]


@dataclass(frozen=True, slots=True)
class SagProvider:
    seeds: tuple[str, ...]
    policy: FilterPolicy
    reader: StructureReader
    expired: Callable[[], bool]
    name = "sag"
    lexical = True

    def available(self) -> Availability:
        return Availability.ok()

    def search(
        self, query: str, *, limit: int, budget: RecallBudget, tenant: str, as_of: datetime | None
    ) -> list[Candidate]:
        if tenant != self.policy.tenant or as_of != self.policy.as_of or self.expired():
            return []
        seeds = self.seeds[:MAX_SEEDS]
        seen = set(self.seeds)
        candidates: list[Candidate] = []
        for edge in islice(self.reader(seeds, self.policy, self.expired), MAX_EDGES):
            if self.expired():
                break
            if edge.seed not in seeds or len(edge.targets) > MAX_REFS:
                continue
            if edge.kind in ("wiki", "card"):
                if edge.approved is not True:
                    continue
            elif edge.kind not in ("concept", "related"):
                continue
            for ref in edge.targets:
                if not isinstance(ref, str) or not MEMORY_ID_RE.fullmatch(ref) or ref in seen:
                    continue
                seen.add(ref)
                rank = len(candidates) + 1
                candidates.append(
                    Candidate(
                        ref=ref,
                        ref_kind="memory_id",
                        provider=self.name,
                        rank=rank,
                        score=1 / rank,
                        extra={"why": edge.kind},
                    )
                )
                if rank >= min(limit, budget.max_candidates, MAX_EDGES):
                    return candidates
        return candidates
