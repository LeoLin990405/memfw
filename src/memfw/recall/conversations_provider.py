"""Conversation recall through the public share search. This package is not edited.

The query is segmented with the shared simple helper first. If that cannot run,
the original query is sent and ``tokenizer_reason`` is ``simple_unavailable``.
Hits are references only. Snippets are not copied into the candidate.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from ._ports import (
    PATH_REF_RE,
    Availability,
    Candidate,
    ProviderUnavailable,
    RecallBudget,
    forced,
)
from .simple_fts import prepare_query, segment_with_library


class ConversationRecallProvider:
    name = "conversations"
    lexical = True

    def __init__(
        self,
        share: Any,
        *,
        segment: Callable[[str], str] | None = None,
    ) -> None:
        self.share = share
        self.segment = segment if segment is not None else segment_with_library
        self.tokenizer_reason = ""

    def available(self) -> Availability:
        return Availability.ok()

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: Any,
    ) -> Sequence[Candidate]:
        del budget, tenant, as_of
        if forced("simple"):
            # This provider's own fallback is the original query, not jieba.
            prepared, reason = query, "fallback_forced"
        else:
            prepared, reason = prepare_query(query, self.segment)
        self.tokenizer_reason = reason
        try:
            payload = self.share.search(prepared, limit=limit)
        except Exception as exc:
            raise ProviderUnavailable("conversations_unavailable") from exc
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            return []
        found: list[Candidate] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            ref = item.get("ref")
            if not isinstance(ref, str) or PATH_REF_RE.fullmatch(ref) is None:
                continue
            found.append(
                Candidate(
                    ref=ref,
                    ref_kind="path",
                    score=1.0 / (len(found) + 1),
                    provider=self.name,
                    rank=len(found) + 1,
                    extra={"kind": "conversation"},
                )
            )
            if len(found) >= limit:
                break
        return found
