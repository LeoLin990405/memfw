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

from memfw.core.errors import IntegrityError
from memfw.core.markdown_parse import parse_memory_markdown
from memfw.core.privacy_snapshot import privacy_inputs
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


def _mapping_record(text: str) -> tuple[Any, bool, list[Any], Any] | None:
    """Privacy from a non-document mapping. No closer or a bad mapping is not absent."""

    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return None
    closing = normalized.find("\n---\n", 3)
    if closing < 0:
        return None
    import yaml

    try:
        parsed = yaml.safe_load(normalized[4 : closing + 1])
    except yaml.YAMLError:
        return None
    if not isinstance(parsed, dict):
        return None
    tags = parsed.get("tags")
    return (
        parsed.get("privacy"),
        "privacy" in parsed,
        tags if isinstance(tags, list) else [],
        parsed.get("sensitivity"),
    )


def _frontmatter(path: Path) -> tuple[Any, bool, list[Any], Any] | None:
    """Raw privacy, presence, tags, and sensitivity. ``None`` is not a missing key."""

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError):
        return None
    try:
        document = parse_memory_markdown(text)
    except IntegrityError as exc:
        if not str(exc).startswith("Invalid memory document"):
            return None
        return _mapping_record(text)
    raw, present = privacy_inputs(document)
    if present is None:
        return None
    return raw, present, list(document.tags), document.top_level_sensitivity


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
            parsed = _frontmatter(path)
        except (OSError, UnicodeError, ValueError):
            continue
        if parsed is None:
            continue
        privacy, present, tags, sensitivity = parsed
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
