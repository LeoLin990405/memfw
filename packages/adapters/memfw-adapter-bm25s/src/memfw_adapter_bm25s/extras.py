"""Opt-in Markdown path candidates. Only admitted memory sources confer scope."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ._ports import admits, effective_level, read_memory


def extra_paths(vault: Path, cards: bool, wiki: bool) -> Iterator[Path]:
    for enabled, name in ((cards, "knowledge/cards"), (wiki, "wiki")):
        directory = vault / name
        if not enabled or directory.is_symlink() or directory.parent.is_symlink():
            continue
        for path in sorted(directory.glob("*.md")):
            if not path.is_symlink() and path.is_file():
                yield path


def _metadata(block: str) -> dict[str, Any]:
    import yaml

    class Unique(yaml.SafeLoader):
        def construct_mapping(self, node: Any, deep: bool = False) -> Any:
            result = super().construct_mapping(node, deep)
            if len(result) != len(node.value) or not all(type(k) is str for k in result):
                raise ValueError("ambiguous metadata")
            return result

    try:
        data = yaml.load(block, Loader=Unique)
    except (yaml.YAMLError, RecursionError, OverflowError) as exc:
        raise ValueError("invalid metadata") from exc
    if not isinstance(data, dict):
        raise ValueError("missing metadata")
    return data


_MAX_EXTRA_BYTES = 65536


def _source_unchanged(vault: Path, data: dict[str, Any]) -> bool:
    """An LLM Wiki page stands only while its source body still hashes to ``source_hash``.

    This is the same rule as ``memfw.wiki.read.servable_source``: the digest is
    ``sha256:`` plus the hex SHA-256 of the source memory body, read from the
    Markdown file as core reads it. A page without a string ``source_hash`` is not
    a valid entry, so it is refused too.
    """

    source_id, digest = data["source_id"], data.get("source_hash")
    if type(source_id) is not str or type(digest) is not str:
        return False
    source = read_memory(vault, source_id.removeprefix("mem:"))
    if source is None:
        return False
    current = "sha256:" + hashlib.sha256(source.body.encode("utf-8")).hexdigest()
    return digest == current


def read_extra(
    path: Path, owners: dict[str, str], clearance: frozenset[str]
) -> tuple[str, str] | None:
    try:
        if path.is_symlink() or path.stat().st_size > _MAX_EXTRA_BYTES:
            return None
        text = path.read_text(encoding="utf-8")
        header, separator, body = text.partition("\n---\n")
        if not separator or not header.startswith("---\n"):
            return None
        data = _metadata(header[4:])
    except (OSError, ValueError):
        return None
    wiki = path.parent.name == "wiki"
    if wiki:
        if "approved" not in data and "status" not in data:
            return None
        if data.get("approved", True) is not True or data.get("status", "approved") != "approved":
            return None
    elif data.get("status", "complete") != "complete" or data.get("missing_source_refs", []):
        return None
    if wiki and "source_id" in data and not _source_unchanged(path.parent.parent, data):
        return None
    if wiki and "source_refs" not in data and "source_id" in data:
        # An LLM Wiki entry names its one source memory as ``source_id``. Treat it
        # as the evidence ref, so a missing, withheld or other-tenant source drops
        # the page here too.
        data = {**data, "source_refs": [data["source_id"]]}
    refs = data.get("source_refs", [])
    if not isinstance(refs, list) or ("source_refs" in data and not refs):
        return None
    if any(type(ref) is not str or ref.removeprefix("mem:") not in owners for ref in refs):
        return None
    tenants = {owners[ref.removeprefix("mem:")] for ref in refs}
    tenant = data.get("tenant", next(iter(tenants), None))
    if not isinstance(tenant, str) or (refs and tenants != {tenant}):
        return None
    tags = data.get("tags", [])
    if not isinstance(tags, list) or any(type(tag) is not str for tag in tags):
        return None
    # Native cards carry only source_refs. Every source must already be admitted.
    if "privacy" in data or not refs or wiki or tags or "sensitivity" in data:
        level = effective_level(
            data.get("privacy"), tags, present=True, sensitivity=data.get("sensitivity")
        )
        if not admits(clearance, level):
            return None
    return tenant, f"{data.get('title', '')}\n{body}"
