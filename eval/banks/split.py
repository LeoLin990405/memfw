"""Held-out assignment for eval-bank-v1.

The split is a pure function of the question id. It does not read the question
text and it does not draw a random number.
"""

from __future__ import annotations

import hashlib

SPLIT_SALT = "eval-bank-v1"
THRESHOLD = 0x4CCCCCCC


def split_of(question_id: str) -> str:
    """Return ``held-out`` or ``dev`` for one question id."""

    material = f"{SPLIT_SALT}:{question_id}".encode()
    digest = hashlib.sha256(material).hexdigest()
    if int(digest[:8], 16) < THRESHOLD:
        return "held-out"
    return "dev"


__all__ = ["SPLIT_SALT", "THRESHOLD", "split_of"]
