"""Raw privacy from the same parse that produced the document body.

``MemoryDocument.privacy`` stringifies non-strings. Classification must use
the value captured here, not a second read of the file.
"""

from __future__ import annotations

import hashlib
from typing import Any

from memfw.core.models import MemoryDocument

_RAW = "_privacy_raw"
_PRESENT = "_privacy_present"
_DIGEST = "_source_sha256"


def bind_privacy_snapshot(
    document: MemoryDocument,
    metadata: dict[Any, Any],
    source: str,
) -> MemoryDocument:
    """Attach the privacy key from ``metadata`` and a digest of ``source``."""

    present = "privacy" in metadata
    raw = metadata.get("privacy") if present else None
    object.__setattr__(document, _PRESENT, present)
    object.__setattr__(document, _RAW, raw)
    object.__setattr__(
        document, _DIGEST, hashlib.sha256(source.encode("utf-8")).hexdigest()
    )
    return document


def privacy_inputs(document: MemoryDocument) -> tuple[Any, bool | None]:
    """``(raw privacy, key present)``. ``present`` is ``None`` when unbound.

    Callers must not open the file again to fill a missing snapshot.
    """

    if hasattr(document, _PRESENT):
        return getattr(document, _RAW), bool(getattr(document, _PRESENT))
    return document.privacy, None


def source_digest(document: MemoryDocument) -> str | None:
    """Digest of the text this document was parsed from, if one was bound."""

    value = getattr(document, _DIGEST, None)
    return value if isinstance(value, str) else None
