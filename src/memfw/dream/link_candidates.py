"""Knowledge write-back is unavailable without a verifiable L0 usage record.

``memory_used`` records memory ids, a session token, an app and a timestamp. It
has neither question/conclusion text nor the knowledge notes actually used by
an answer. Caller-supplied text and refs are therefore not evidence of use, and
a canonical or existing ``kh:`` ref alone cannot make them evidence.

There is intentionally no candidate publisher in this module. The legacy entry
point remains only to fail closed with a stable reason instead of publishing
self-reported data. A future positive path must consume a verifiable L0 record
that binds the answer to its used notes and resolve every note through the real
note resolver; no such record is currently available.
"""

from __future__ import annotations

from typing import Final, NoReturn

KNOWLEDGE_USAGE_UNAVAILABLE: Final = "knowledge_usage_unavailable"


class KnowledgeWritebackError(ValueError):
    """Knowledge write-back cannot be justified by a verifiable usage record."""


def write_knowledge_candidates(*args: object, **kwargs: object) -> NoReturn:
    """Reject every legacy self-report call without reading or writing a vault."""

    raise KnowledgeWritebackError(KNOWLEDGE_USAGE_UNAVAILABLE)


__all__ = [
    "KNOWLEDGE_USAGE_UNAVAILABLE",
    "KnowledgeWritebackError",
    "write_knowledge_candidates",
]
