"""Force a named component onto its fallback. Standard library only.

``MEMFW_FORCE_FALLBACK`` is read on every call. Unset or empty forces nothing.
See ``contracts/fallback-switch-v1.md``.
"""

from __future__ import annotations

import os

ENV = "MEMFW_FORCE_FALLBACK"
KNOWN = frozenset({"simple", "qmd", "reranker", "ranx", "datasketch"})


def forced(name: str) -> bool:
    """True when ``name`` is a known component and the environment forces it.

    ``all`` forces every known name. An unknown name is never forced, even
    when the variable lists that word. Matching is exact and case-sensitive.
    """

    if name not in KNOWN:
        return False
    tokens = [part.strip() for part in os.environ.get(ENV, "").split(",")]
    chosen = {part for part in tokens if part}
    return "all" in chosen or name in chosen
