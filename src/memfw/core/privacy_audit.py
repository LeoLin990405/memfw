"""Read-only estimate of memories a remote clearance loses under the unified rule.

The count is not a live before/after of today's ``effective_level`` path. That
path already hides a missing key. The estimate compares the historical
fail-open reading (a missing-like field counts as ``public`` unless a tag or
sensitivity is stricter) with ``unified_read_level``. Every remote entrance
reports that one number.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from memfw.ports.privacy import (
    REMOTE_CLEARANCE,
    admits,
    field_level,
    missing_like,
    sensitivity_key_levels,
    strictest,
    tag_levels,
    unified_read_level,
)

REMOTE_ENTRANCES: tuple[str, ...] = (
    "cli_search",
    "cli_recall",
    "mcp_memory_search",
    "mcp_memory_search_two_stage",
    "fleet_memory_search",
    "fleet_memory_explore",
    "fleet_recall",
)


def _frontmatter(path: Path) -> tuple[Any, bool, list[Any], Any]:
    text = path.read_text(encoding="utf-8")
    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return None, False, [], None
    lines = normalized.split("\n")
    end: int | None = None
    for index in range(1, min(len(lines), 220)):
        if lines[index].strip() == "---":
            end = index
            break
    if end is None:
        return None, False, [], None
    import yaml

    try:
        parsed = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError:
        return None, False, [], None
    if not isinstance(parsed, dict):
        return None, False, [], None
    tags = parsed.get("tags")
    return (
        parsed.get("privacy"),
        "privacy" in parsed,
        tags if isinstance(tags, list) else [],
        parsed.get("sensitivity"),
    )


def _fail_open_level(
    privacy: Any,
    tags: list[Any],
    sensitivity: Any,
    *,
    present: bool,
) -> str:
    base = "public" if missing_like(privacy, present=present) else field_level(privacy)
    return strictest([base, *tag_levels(tags), *sensitivity_key_levels(sensitivity)])


def impact_count(root: Path, legacy: str) -> int:
    """How many memories remote clearance would stop returning."""

    directory = root / "memories"
    if not directory.is_dir():
        return 0
    count = 0
    for path in sorted(directory.glob("*.md")):
        if not path.is_file():
            continue
        try:
            privacy, present, tags, sensitivity = _frontmatter(path)
        except (OSError, UnicodeError, ValueError):
            continue
        opened = _fail_open_level(privacy, tags, sensitivity, present=present)
        unified = unified_read_level(
            privacy,
            tags,
            present=present,
            legacy=legacy,
            sensitivity=sensitivity,
            unified=True,
        )
        if admits(REMOTE_CLEARANCE, opened) and not admits(REMOTE_CLEARANCE, unified):
            count += 1
    return count


def audit_report(root: Path, legacy: str) -> dict[str, Any]:
    """JSON object: entrance name → count. No ids, titles, bodies, or paths."""

    count = impact_count(root, legacy)
    return {"entries": {name: count for name in REMOTE_ENTRANCES}}
