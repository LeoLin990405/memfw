"""Deterministic, QMD-handelize-stable slug and note relative path helpers."""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from typing import Final

MAX_SLUG_LENGTH: Final[int] = 80


def make_slug(title: str, fallback_id: str) -> str:
    """Turn ``title`` into a deterministic slug that is a fixed point of ``handelize``.

    Rules:
    - NFC-normalize ``title``.
    - Keep characters whose Unicode category starts with ``L`` or ``N``; lowercase
      ASCII letters while preserving non-ASCII case.
    - Collapse any run of non-kept characters into a single ``-``.
    - Strip outer ``-``, truncate to ``MAX_SLUG_LENGTH``, and strip trailing ``-``.
    - Fall back to ``f"note-{fallback_id}"`` when empty.
    """

    normalized = unicodedata.normalize("NFC", title)
    out: list[str] = []
    in_sep = False
    for ch in normalized:
        if unicodedata.category(ch)[0] in ("L", "N"):
            out.append(ch.lower() if ch.isascii() else ch)
            in_sep = False
        elif not in_sep:
            out.append("-")
            in_sep = True

    slug = "".join(out).strip("-")
    if len(slug) > MAX_SLUG_LENGTH:
        slug = slug[:MAX_SLUG_LENGTH].rstrip("-")
    if not slug:
        return f"note-{fallback_id}"
    return slug


def note_rel_path(dest_segments: Sequence[str], slug: str) -> str:
    """Join validated destination segments with ``f'{slug}.md'`` in NFC form."""

    return unicodedata.normalize("NFC", "/".join([*dest_segments, f"{slug}.md"]))


__all__ = [
    "MAX_SLUG_LENGTH",
    "make_slug",
    "note_rel_path",
]
