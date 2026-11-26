"""Stdlib-only authority-content and embedder fingerprints."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

_AUTHORITY_CONTENT_DOMAIN = "memfw-authority-content-v1"


def authority_content_head(
    files: Sequence[tuple[str, bytes]], meta_items_sha256: str | None = None
) -> str:
    """Return the exact QMD content head for files and joined meta-index items."""

    digest = hashlib.sha256()
    digest.update(f"{_AUTHORITY_CONTENT_DOMAIN}\n".encode())
    for memory_id, raw in sorted(files, key=lambda pair: pair[0]):
        digest.update(f"{memory_id}\t{hashlib.sha256(raw).hexdigest()}\n".encode())
    meta_hash = meta_items_sha256 if meta_items_sha256 is not None else "unavailable"
    digest.update(f"meta\t{meta_hash}\n".encode())
    return digest.hexdigest()


def embedder_fingerprint(
    model: str,
    version: str,
    dimension: int,
    query_instr: str = "",
    doc_instr: str = "",
) -> str:
    """Fingerprint every embedder setting that can change vector semantics."""

    value = f"{model}|{version}|{dimension}|{query_instr}|{doc_instr}"
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def check_embedder(query: str, collection: str) -> str | None:
    """Return the stable mismatch reason, or ``None`` when settings agree."""

    if query != collection:
        return "embedder_mismatch"
    return None


__all__ = ["authority_content_head", "check_embedder", "embedder_fingerprint"]
