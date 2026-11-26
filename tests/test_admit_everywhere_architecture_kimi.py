"""Architecture guard: only the catalog contract defines admission judgments."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JUDGMENT_NAMES = frozenset(
    {
        "classify_privacy",
        "normalize_privacy",
        "tag_privacy_class",
        "tags_privacy_class",
        "metadata_privacy",
        "privacy_level",
        "legacy_privacy",
        "vault_legacy_privacy",
        "forced_privacy",
        "privacy_value",
        "evaluate",
        "filter_decision",
        "_skip_reason",
        "is_change_event",
        "join_lifecycle",
        "_strict_lifecycle",
        "_visible",
        "_row_visible",
        "temporally_visible",
        "edge_visible",
        "visible_related",
        "_strongest_lifecycle",
        "_strictest_privacy",
        "load_lifecycle",
        "lifecycle_source_state",
    }
)
DEF_RE = re.compile(
    r"^[ \t]*(?:async[ \t]+)?def[ \t]+([A-Za-z_][A-Za-z0-9_]*)[ \t]*\(", re.MULTILINE
)


def test_no_independent_privacy_or_lifecycle_judgment_definitions() -> None:
    hits: list[str] = []
    for pattern in ("src/memfw", "packages/*/src", "packages/adapters/*/src"):
        for root in ROOT.glob(pattern):
            if not root.is_dir():
                continue
            for path in root.rglob("*.py"):
                if "memfw_catalog_contract" in path.parts:
                    continue
                for match in DEF_RE.finditer(path.read_text(encoding="utf-8")):
                    if match.group(1) in JUDGMENT_NAMES:
                        line = path.read_text(encoding="utf-8")[: match.start()].count("\n") + 1
                        hits.append(f"{path.relative_to(ROOT)}:{line}:{match.group(1)}")
    assert not hits, "independent admission judgments:\n" + "\n".join(hits)
