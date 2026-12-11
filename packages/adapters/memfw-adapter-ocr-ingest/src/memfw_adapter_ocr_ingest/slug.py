"""Deterministic Unicode slug and NFC note relative path helpers."""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from typing import Final

MAX_SLUG_LENGTH: Final[int] = 80
FALLBACK_ID_PREFIX_LENGTH: Final[int] = 8


def make_slug(title: str, fallback_id: str) -> str:
    """Turn ``title`` into a deterministic slug per O2 spec.

    Rules:
    - NFKC-normalize ``title`` and apply full Unicode lowercase.
    - Replace any non-alphanumeric character with ``-`` and collapse runs of ``-``.
    - Strip leading and trailing ``-``.
    - Truncate to ``MAX_SLUG_LENGTH`` (80) characters and strip leading/trailing ``-`` again.
    - Fall back to ``f"note-{fallback_id[:8]}"`` when empty.
    """

    normalized = unicodedata.normalize("NFC", unicodedata.normalize("NFKC", title).lower())
    out: list[str] = []
    in_sep = False
    for ch in normalized:
        if ch.isalnum():
            out.append(ch)
            in_sep = False
        elif not in_sep:
            out.append("-")
            in_sep = True

    slug = "".join(out).strip("-")
    if len(slug) > MAX_SLUG_LENGTH:
        slug = slug[:MAX_SLUG_LENGTH].strip("-")
    if not slug:
        return f"note-{fallback_id[:FALLBACK_ID_PREFIX_LENGTH]}"
    return unicodedata.normalize("NFC", slug)


def note_rel_path(dest_segments: Sequence[str], slug: str) -> str:
    """Join validated destination segments with ``f'{slug}.md'`` in NFC form."""

    return unicodedata.normalize("NFC", "/".join([*dest_segments, f"{slug}.md"]))


__all__ = [
    "FALLBACK_ID_PREFIX_LENGTH",
    "MAX_SLUG_LENGTH",
    "make_slug",
    "note_rel_path",
]
