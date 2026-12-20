"""Read-only wiki tools for the MCP server: list, search and read approved wiki pages.

The Runtime does the work so ``memfw.mcp`` never imports ``memfw.wiki``. The
three tools exist only with ``mcp.wiki: true`` in ``vault.yaml`` (default off,
like ``mcp.attachments``); with the switch off, every call here is refused.

Every answer is fail closed:

* only ``approved`` entries are read, straight from the Markdown files (no
  derived index is built, so nothing is written to the vault);
* an entry is served only when its tenant is the caller's, its recorded
  privacy is ``public`` or ``shared`` *and* the caller's clearance admits it,
  and its source memory still passes ``memfw.wiki.read.servable_source``
  (same tenant, same hash, same current privacy) and the Runtime's own
  ``visible`` rule (tenant, allowed sources, clearance);
* an entry that fails any check reads as missing: ``wiki_get`` raises the same
  ``NotFoundError`` for an unknown id and a withheld one, and ``wiki_list`` /
  ``wiki_search`` never count or name what was withheld. Their ``truncated``
  flag reports only whether the approved-file scan exceeded ``MAX_SCANNED``.

``text`` is the verbatim extract of the source memory; ``source_id`` names the
authoritative Markdown memory. A wiki page is derived data, never authority.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from memfw.core.errors import MemfwError, NotFoundError
from memfw.core.models import MemoryDocument
from memfw.core.repository import Repository
from memfw.ports.privacy import admits
from memfw.wiki.job_builder import DEFAULT_CLEARANCE
from memfw.wiki.read import score, servable_source, tokens
from memfw.wiki.store import ENTRY_ID_RE, WikiEntry, WikiStore

if TYPE_CHECKING:
    from memfw.core.vault_yaml import VaultYamlSnapshot

    from .runtime import Runtime

MCP_SECTION: Final = "mcp"
WIKI_SWITCH: Final = "wiki"
MAX_LIMIT: Final = 50
MAX_QUERY_CHARS: Final = 512
#: Most approved entry files one call reads.
MAX_SCANNED: Final = 2000
DISABLED_MESSAGE: Final = "wiki tools are not enabled for this vault"


def tools_enabled(runtime: Runtime, *, vault_yaml: VaultYamlSnapshot | None = None) -> bool:
    """``mcp.wiki`` is exactly ``true``; missing, unreadable or anything else is off."""

    snapshot = runtime.vault_yaml_snapshot() if vault_yaml is None else vault_yaml
    if snapshot.error_code:
        return False
    section = snapshot.mcp.get(WIKI_SWITCH)
    return section is True


def clearance_for(runtime: Runtime) -> frozenset[str]:
    """``public``/``shared`` at most, and never above the caller's own clearance."""

    if runtime.clearance is None:
        return DEFAULT_CLEARANCE
    return DEFAULT_CLEARANCE & frozenset(runtime.clearance)


def _checked_limit(limit: object) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    return limit


def _open(
    runtime: Runtime, vault_yaml: VaultYamlSnapshot | None
) -> tuple[Repository, WikiStore, VaultYamlSnapshot]:
    snapshot = runtime.vault_yaml_snapshot() if vault_yaml is None else vault_yaml
    if not tools_enabled(runtime, vault_yaml=snapshot):
        raise ValueError(DISABLED_MESSAGE)
    repository = runtime.open_repository(vault_yaml=snapshot)
    return repository, WikiStore(repository.root), snapshot


def _served(
    runtime: Runtime,
    repository: Repository,
    entry: WikiEntry,
    *,
    clearance: frozenset[str],
    legacy: str,
    unified: bool,
    snapshot: VaultYamlSnapshot,
) -> MemoryDocument | None:
    if entry.status != "approved" or entry.tenant != runtime.tenant:
        return None
    if entry.privacy not in DEFAULT_CLEARANCE or not admits(clearance, entry.privacy):
        return None
    document = servable_source(
        repository,
        entry.source_id,
        privacy=entry.privacy,
        digest=entry.source_hash,
        tenant=runtime.tenant,
        clearance=clearance,
        legacy=legacy,
        unified=unified,
    )
    if document is None:
        return None
    try:
        if not runtime.visible(document, vault_yaml=snapshot):
            return None
    except (MemfwError, OSError, ValueError):
        return None
    return document


def _servable_entries(
    runtime: Runtime, repository: Repository, store: WikiStore, snapshot: VaultYamlSnapshot
) -> tuple[list[WikiEntry], bool]:
    clearance = clearance_for(runtime)
    legacy = repository.legacy_privacy_default()
    unified = repository.privacy_missing_unified()
    approved = store.list("approved")
    # Report only whether the approved-file scan was cut off. In particular, do
    # not derive this flag from (or expose a count of) policy-withheld entries.
    truncated = len(approved) > MAX_SCANNED
    found: list[WikiEntry] = []
    for entry in approved[:MAX_SCANNED]:
        document = _served(
            runtime,
            repository,
            entry,
            clearance=clearance,
            legacy=legacy,
            unified=unified,
            snapshot=snapshot,
        )
        if document is not None:
            found.append(entry)
    return found, truncated


def _row(entry: WikiEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "title": entry.title,
        "privacy": entry.privacy,
        "source_id": entry.source_id,
    }


def wiki_list(
    runtime: Runtime,
    limit: int = 20,
    offset: int = 0,
    *,
    vault_yaml: VaultYamlSnapshot | None = None,
) -> dict[str, Any]:
    """Approved wiki pages this caller may read, ordered by id."""

    limit = _checked_limit(limit)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be >= 0")
    repository, store, snapshot = _open(runtime, vault_yaml)
    entries, truncated = _servable_entries(runtime, repository, store, snapshot)
    page = entries[offset : offset + limit]
    return {
        "entries": [_row(entry) for entry in page],
        "next_offset": offset + limit if offset + limit < len(entries) else None,
        "authority": False,
        "truncated": truncated,
    }


def wiki_search(
    runtime: Runtime,
    query: str,
    limit: int = 10,
    *,
    vault_yaml: VaultYamlSnapshot | None = None,
) -> dict[str, Any]:
    """Approved wiki pages matching ``query`` (title hits count double), best first."""

    if not isinstance(query, str) or not query.strip() or "\x00" in query:
        raise ValueError("query required")
    if len(query) > MAX_QUERY_CHARS:
        raise ValueError("query too long")
    limit = _checked_limit(limit)
    repository, store, snapshot = _open(runtime, vault_yaml)
    wanted = tokens(query)
    scored: list[tuple[float, WikiEntry]] = []
    entries, truncated = _servable_entries(runtime, repository, store, snapshot)
    if wanted:
        for entry in entries:
            value = score(wanted, entry.title, entry.text)
            if value > 0:
                scored.append((value, entry))
    scored.sort(key=lambda item: (-item[0], item[1].id))
    rows = []
    for value, entry in scored[:limit]:
        row = _row(entry)
        row["score"] = value
        row["text"] = entry.text
        rows.append(row)
    return {"entries": rows, "authority": False, "truncated": truncated}


def wiki_get(
    runtime: Runtime, entry_id: str, *, vault_yaml: VaultYamlSnapshot | None = None
) -> dict[str, Any]:
    """One approved wiki page. Unknown and withheld read the same: not found."""

    if not isinstance(entry_id, str) or ENTRY_ID_RE.fullmatch(entry_id) is None:
        raise ValueError("bad wiki entry id")
    repository, store, snapshot = _open(runtime, vault_yaml)
    entry = store.get(entry_id)
    if entry is not None:
        document = _served(
            runtime,
            repository,
            entry,
            clearance=clearance_for(runtime),
            legacy=repository.legacy_privacy_default(),
            unified=repository.privacy_missing_unified(),
            snapshot=snapshot,
        )
        if document is not None:
            row = _row(entry)
            row["text"] = entry.text
            row["authority"] = False
            return row
    raise NotFoundError(f"Wiki entry not found: {entry_id}")
