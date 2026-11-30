"""Structural checks for one eval-bank-v1 question.

Error text is a reason code. Callers must not attach the question text.
"""

from __future__ import annotations

import re
from typing import Any

REQUIRED_FIELDS = frozenset(
    {
        "id",
        "category",
        "query",
        "intent",
        "gt_memory",
        "gt_notes",
        "gt_conversations",
        "gt_old",
        "tags",
    }
)

CATEGORIES = ("alias", "stale", "conflict", "superseded", "ordinary")
INTENTS = {
    "alias": "alias",
    "stale": "staleness",
    "conflict": "conflict",
    "superseded": "supersede",
    "ordinary": "lookup",
}
TEMPORAL = frozenset({"stale", "conflict", "superseded"})

_ID = re.compile(r"^[a-z]+-[0-9]{4}$")
_TAG = re.compile(r"^[a-z0-9:-]{1,40}$")
_MEM = re.compile(r"^mem:[a-z0-9]+(?:-[a-z0-9]+)*$")
_NOTE = re.compile(r"^kh:catalog/[a-z0-9-]+\.md#[A-Za-z][A-Za-z0-9 -]*$")
_CONV = re.compile(r"^conv:[a-z0-9-]+:[a-z0-9-]+@[0-9]+$")
_FORBIDDEN_QUERY = ("mem:", "kh:", "note:", "conv:")


def validate_question(question: Any) -> None:
    """Raise ``ValueError`` with a reason code when ``question`` is not a legal row."""

    if not isinstance(question, dict):
        raise ValueError("not_object")
    if "split" in question:
        raise ValueError("split_field_forbidden")
    if set(question) != REQUIRED_FIELDS:
        if REQUIRED_FIELDS - set(question):
            raise ValueError("missing_field")
        raise ValueError("unexpected_field")

    question_id = question["id"]
    category = question["category"]
    query = question["query"]
    if not isinstance(question_id, str) or _ID.fullmatch(question_id) is None:
        raise ValueError("invalid_id")
    if category not in INTENTS:
        raise ValueError("invalid_category")
    if question["intent"] != INTENTS[category]:
        raise ValueError("invalid_intent")
    if not isinstance(query, str) or any(ord(char) < 32 for char in query):
        raise ValueError("invalid_query")
    stripped = query.strip()
    if not 1 <= len(stripped) <= 400:
        raise ValueError("invalid_query")
    if any(token in query for token in _FORBIDDEN_QUERY):
        raise ValueError("query_mentions_id")

    lists = {
        "gt_memory": _MEM,
        "gt_notes": _NOTE,
        "gt_conversations": _CONV,
    }
    seen: set[str] = set()
    for name, pattern in lists.items():
        _take(question[name], pattern, seen, allow_empty=True)
    old_body = "|".join(pattern.pattern[1:-1] for pattern in (_MEM, _NOTE, _CONV))
    old_pattern = re.compile(rf"^(?:{old_body})$")
    old = _take(question["gt_old"], old_pattern, seen, allow_empty=True)
    current = (
        len(question["gt_memory"])
        + len(question["gt_notes"])
        + len(question["gt_conversations"])
    )
    if current < 1:
        raise ValueError("missing_gold")
    if category in TEMPORAL and not old:
        raise ValueError("missing_old")
    if category not in TEMPORAL and old:
        raise ValueError("unexpected_old")

    tags = question["tags"]
    if not isinstance(tags, list) or not tags:
        raise ValueError("invalid_tags")
    for tag in tags:
        if not isinstance(tag, str) or _TAG.fullmatch(tag) is None:
            raise ValueError("invalid_tags")
    if category not in tags:
        raise ValueError("missing_category_tag")


def _take(values: Any, pattern: re.Pattern[str], seen: set[str], *, allow_empty: bool) -> list[str]:
    if not isinstance(values, list):
        raise ValueError("invalid_field_type")
    if not values and not allow_empty:
        raise ValueError("missing_gold")
    taken: list[str] = []
    for value in values:
        if not isinstance(value, str) or value != value.strip() or pattern.fullmatch(value) is None:
            raise ValueError("invalid_gold_id")
        if value in seen:
            raise ValueError("duplicate_gold_id")
        seen.add(value)
        taken.append(value)
    return taken


__all__ = ["CATEGORIES", "INTENTS", "REQUIRED_FIELDS", "TEMPORAL", "validate_question"]
