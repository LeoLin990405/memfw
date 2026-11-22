"""Public path for :func:`prepare_note_query`.

The function lives in :mod:`memfw.note_keywords` so the notes index can call
the planner without importing this package. This module re-exports the same
objects. Do not change the function's results here.
"""

from __future__ import annotations

from memfw.note_keywords import MAX_KEYWORDS as MAX_KEYWORDS
from memfw.note_keywords import PreparedQuery as PreparedQuery
from memfw.note_keywords import prepare_note_query as prepare_note_query

__all__ = ["MAX_KEYWORDS", "PreparedQuery", "prepare_note_query"]
