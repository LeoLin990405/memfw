"""Compatibility re-export; the shared implementation lives in :mod:`memfw.ports`.

Keeping this module as the import surface preserves the QMD, BM25, Qdrant and
long-note callers while making the same chunker available to standalone wheels.
"""

from __future__ import annotations

from ..ports.note_chunks import (
    MAX_CHUNK_CHARS,
    MIN_CHUNK_CHARS,
    PAGEINDEX_MIN_CHARS,
    Bm25Input,
    ChunkedNote,
    NoteChunk,
    PageIndexNode,
    QdrantInput,
    QmdInput,
    bm25_inputs,
    chunk_note,
    qdrant_inputs,
    qmd_inputs,
)

__all__ = [
    "MAX_CHUNK_CHARS",
    "MIN_CHUNK_CHARS",
    "PAGEINDEX_MIN_CHARS",
    "Bm25Input",
    "ChunkedNote",
    "NoteChunk",
    "PageIndexNode",
    "QdrantInput",
    "QmdInput",
    "bm25_inputs",
    "chunk_note",
    "qdrant_inputs",
    "qmd_inputs",
]
