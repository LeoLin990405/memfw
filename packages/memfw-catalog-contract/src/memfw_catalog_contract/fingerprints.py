"""Stdlib-only authority-content and embedder fingerprints."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

_AUTHORITY_CONTENT_DOMAIN = "memfw-authority-content-v1"


def authority_content_head_from_hashes(
    files: Sequence[tuple[str, str]], meta_items_sha256: str | None = None
) -> str:
    """Return the QMD content head from ``(id, sha256_hex)`` pairs."""

    digest = hashlib.sha256()
    digest.update(f"{_AUTHORITY_CONTENT_DOMAIN}\n".encode())
    for memory_id, content_hash in sorted(files, key=lambda pair: pair[0]):
        digest.update(f"{memory_id}\t{content_hash}\n".encode())
    meta_hash = meta_items_sha256 if meta_items_sha256 is not None else "unavailable"
    digest.update(f"meta\t{meta_hash}\n".encode())
    return digest.hexdigest()


def authority_content_head(
    files: Sequence[tuple[str, bytes]], meta_items_sha256: str | None = None
) -> str:
    """Return the exact QMD content head for files and joined meta-index items."""

    hashed = [(memory_id, hashlib.sha256(raw).hexdigest()) for memory_id, raw in files]
    return authority_content_head_from_hashes(hashed, meta_items_sha256)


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


def check_embedder(query: object, collection: object) -> str | None:
    """Return the stable mismatch reason, or ``None`` when settings agree."""

    if (
        not isinstance(query, str)
        or not isinstance(collection, str)
        or not query.strip()
        or not collection.strip()
    ):
        return "embedder_mismatch"
    if query != collection:
        return "embedder_mismatch"
    return None


__all__ = [
    "authority_content_head",
    "authority_content_head_from_hashes",
    "check_embedder",
    "embedder_fingerprint",
]
