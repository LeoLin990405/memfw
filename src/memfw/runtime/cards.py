"""Read-only lexical recall and source resolution for knowledge cards."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from memfw.core.errors import MemfwError, NotFoundError
from memfw.core.ops_config import resolve_concepts_dir
from memfw.core.repository import Repository
from memfw.core.vault_yaml import VaultYamlSnapshot, read_vault_yaml
from memfw.edges import concept_level
from memfw.knowledge import KnowledgeCard
from memfw.ontology.model import _walk, load_concepts
from memfw.ports.privacy import (
    PRIVACY_LEVELS,
    admits,
    effective_level,
    legacy_default_from_config,
    strictest,
)
from memfw.ports.refs import note_ref, parse_note_ref

if TYPE_CHECKING:
    from memfw.core.context import RepositoryHost

_MAX_LIMIT = 50


@dataclass(frozen=True)
class _ResolvedCardSource:
    canonical_ref: str
    kind: Literal["memory", "note", "concept"]
    tenant: str | None
    source: str | None
    privacy: str | None


class _CardSourceResolver:
    """Resolve real card sources without mutating cards, memories, notes or concepts."""

    def __init__(
        self,
        repository: RepositoryHost,
        *,
        vault_yaml: VaultYamlSnapshot,
        tenant: str | None = None,
        clearance: frozenset[str] | None = None,
        allowed_sources: frozenset[str] = frozenset(),
    ) -> None:
        self.repository = repository
        self.vault_yaml = vault_yaml
        self.tenant = tenant
        self.clearance = clearance
        self.allowed_sources = allowed_sources
        self._notes_loaded = False
        self._notes: Any = None
        self._concepts: dict[str, Any] | None = None

    def resolve(self, ref: str) -> _ResolvedCardSource | None:
        try:
            if ref.startswith("kh:"):
                found = self._note(ref)
            elif ref.startswith("concept:"):
                found = self._concept(ref)
            else:
                found = self._memory(ref)
        except Exception:  # noqa: BLE001 - malformed or unreadable sources fail closed
            return None
        if found is None:
            return None
        # ``tenant=None`` is high-level integrity resolution: check existence,
        # not a caller's retrieval scope. The low-level store never calls this.
        if self.tenant is None:
            return found
        # Every retrieved source needs explicit, consistent metadata. A concept
        # without scope may exist, but cannot expose a card to a scoped caller.
        if found.tenant is None or found.source is None or found.privacy is None:
            return None
        if found.tenant != self.tenant:
            return None
        if self.allowed_sources and found.source not in self.allowed_sources:
            return None
        if found.privacy == "unknown" or not admits(self.clearance, found.privacy):
            return None
        return found

    def _memory(self, ref: str) -> _ResolvedCardSource | None:
        try:
            document = self.repository.get(ref)
        except (NotFoundError, OSError, UnicodeError, ValueError):
            return None
        raw = self.vault_yaml.checked_config()
        legacy = legacy_default_from_config(
            Repository._validate_config_mapping(raw) if self.vault_yaml.generation else None
        )
        try:
            from memfw.core.catalog_admit import contract_privacy_band
        except ImportError:
            level = effective_level(
                document.privacy,
                document.tags,
                legacy=legacy,
                sensitivity=document.top_level_sensitivity,
            )
        else:
            level = contract_privacy_band(
                document.privacy,
                document.tags,
                legacy_privacy=legacy,
                sensitivity=document.top_level_sensitivity,
            )
        return _ResolvedCardSource(
            canonical_ref=document.id,
            kind="memory",
            tenant=document.tenant,
            source=document.source,
            privacy=level,
        )

    def _notes_resolver(self) -> Any:
        if self._notes_loaded:
            return self._notes
        self._notes_loaded = True
        config = Repository._validate_config_mapping(self.vault_yaml.checked_config())
        runtime = config.get("runtime")
        if runtime is None:
            return None
        if not isinstance(runtime, Mapping):
            raise ValueError("runtime must be a mapping")
        recall = runtime.get("recall")
        if recall is None:
            return None
        if not isinstance(recall, Mapping):
            raise ValueError("runtime.recall must be a mapping")
        raw = recall.get("notes")
        if raw is None:
            return None
        if not isinstance(raw, Mapping) or not set(raw) <= {
            "root",
            "index",
            "legacy_privacy",
            "tenant",
        }:
            raise ValueError("invalid notes resolver configuration")
        legacy = raw.get("legacy_privacy", "local-private")
        tenant = raw.get("tenant", "")
        if legacy not in PRIVACY_LEVELS or not isinstance(tenant, str):
            raise ValueError("invalid notes resolver configuration")

        def configured_path(key: str) -> Path:
            value = raw.get(key)
            if (
                not isinstance(value, str)
                or not value.strip()
                or len(value) > 4096
                or "\x00" in value
            ):
                raise ValueError("invalid notes resolver path")
            path = Path(value.strip()).expanduser()
            return path if path.is_absolute() else self.repository.root / path

        from memfw.recall.builtin import NotesSegmentResolver

        self._notes = NotesSegmentResolver(
            configured_path("root"),
            configured_path("index"),
            clearance=frozenset(PRIVACY_LEVELS) if self.clearance is None else self.clearance,
            legacy_privacy_default=legacy,
            tenant=tenant,
        )
        return self._notes

    def _note(self, ref: str) -> _ResolvedCardSource | None:
        parsed = parse_note_ref(ref)
        if parsed is None:
            return None
        canonical = note_ref(*parsed)
        resolver = self._notes_resolver()
        if resolver is None:
            return None
        resolved = resolver.resolve([canonical]).get(canonical)
        if resolved is None:
            return None
        return _ResolvedCardSource(
            canonical_ref=canonical,
            kind="note",
            tenant=resolved.tenant,
            source=resolved.source,
            privacy=resolved.privacy,
        )

    def _concept(self, ref: str) -> _ResolvedCardSource | None:
        if self._concepts is None:
            root = self.repository.root
            self._concepts = load_concepts(
                root, concepts_dir=resolve_concepts_dir(root, snapshot=self.vault_yaml),
            )
        concepts = self._concepts
        if ref not in concepts:
            return None
        status, chain = _walk(ref, concepts)
        # Cycles, excessive merge depth and dangling targets are conflicts,
        # not permission to fall back to an arbitrary chain member.
        if status != "ok" or not chain or chain[-1] not in concepts:
            return None
        tenants: set[str] = set()
        sources: set[str] = set()
        for oid in chain:
            extras = concepts[oid].extras
            for key, found in (("tenant", tenants), ("source", sources)):
                if key not in extras:
                    continue
                value = extras[key]
                if not isinstance(value, str):
                    return None
                found.add(value)
        if len(tenants) > 1 or len(sources) > 1:
            return None
        levels = [concept_level(concepts[oid]) for oid in chain]
        present_levels = [level for level in levels if level is not None]
        return _ResolvedCardSource(
            canonical_ref=chain[-1],
            kind="concept",
            tenant=next(iter(tenants), None),
            source=next(iter(sources), None),
            privacy=strictest(present_levels) if present_levels else None,
        )


def _resolve_card_sources(
    repository: RepositoryHost,
    source_refs: Sequence[str],
    *,
    vault_yaml: VaultYamlSnapshot,
    tenant: str | None = None,
    clearance: frozenset[str] | None = None,
    allowed_sources: frozenset[str] = frozenset(),
) -> tuple[_ResolvedCardSource | None, ...]:
    """Resolve real sources for read/search or an explicitly high-level integrity caller."""
    resolver = _CardSourceResolver(
        repository,
        vault_yaml=vault_yaml,
        tenant=tenant,
        clearance=clearance,
        allowed_sources=allowed_sources,
    )
    return tuple(resolver.resolve(ref) for ref in source_refs)


def _scope(
    tenant: str,
    clearance: frozenset[str] | None,
    allowed_sources: tuple[str, ...],
) -> tuple[frozenset[str] | None, frozenset[str]] | None:
    if not isinstance(tenant, str):
        return None
    try:
        sources = frozenset(allowed_sources)
        cleared = None if clearance is None else frozenset(clearance)
    except (TypeError, ValueError):
        return None
    if any(not isinstance(source, str) for source in sources):
        return None
    if cleared is not None and not cleared <= set(PRIVACY_LEVELS):
        return None
    return cleared, sources


def _payload(
    repository: Repository,
    card: KnowledgeCard,
    *,
    vault_yaml: VaultYamlSnapshot,
    tenant: str,
    clearance: frozenset[str] | None,
    allowed_sources: frozenset[str],
) -> dict[str, object] | None:
    if card.card_id is None or card.missing_source_refs:
        return None
    resolved = _resolve_card_sources(
        repository,
        card.source_refs,
        vault_yaml=vault_yaml,
        tenant=tenant,
        clearance=clearance,
        allowed_sources=allowed_sources,
    )
    if any(found is None for found in resolved):
        return None
    refs = tuple(found.canonical_ref for found in resolved if found is not None)
    if len(refs) != len(card.source_refs) or len(set(refs)) != len(refs):
        return None
    return {
        "kind": "card",
        "card_id": card.card_id,
        "statement": card.statement,
        "source_refs": list(refs),
    }


def search_cards(
    repository: Repository,
    query: str,
    *,
    tenant: str,
    clearance: frozenset[str] | None,
    allowed_sources: tuple[str, ...],
    limit: int = 20,
    vault_yaml: VaultYamlSnapshot | None = None,
) -> list[dict[str, Any]]:
    """Search only card ids and statements, with deterministic id ordering."""
    scope = _scope(tenant, clearance, allowed_sources)
    if scope is None or not isinstance(query, str):
        return []
    try:
        bounded = max(0, min(int(limit), _MAX_LIMIT))
    except (TypeError, ValueError, OverflowError):
        return []
    terms = query.casefold().split()
    if not terms or bounded == 0:
        return []
    cleared, sources = scope
    directory = repository.root / "knowledge" / "cards"
    if not directory.is_dir():
        return []
    vault_yaml = read_vault_yaml(repository.root) if vault_yaml is None else vault_yaml
    matches: list[dict[str, Any]] = []
    for path in sorted(Path(directory).glob("*.md")):
        try:
            card = repository.get_knowledge_card(path.stem)
        except (MemfwError, OSError, UnicodeError, ValueError):
            continue
        lexical = f"{card.card_id or ''}\n{card.statement}".casefold()
        if not all(term in lexical for term in terms):
            continue
        payload = _payload(
            repository,
            card,
            vault_yaml=vault_yaml,
            tenant=tenant,
            clearance=cleared,
            allowed_sources=sources,
        )
        if payload is not None:
            matches.append(payload)
    matches.sort(key=lambda row: str(row["card_id"]))
    return matches[:bounded]


def card_read(
    repository: Repository,
    card_id: str,
    *,
    tenant: str,
    clearance: frozenset[str] | None,
    allowed_sources: tuple[str, ...],
) -> dict[str, Any]:
    """Read one card through the same resolver and visibility rules as search."""
    scope = _scope(tenant, clearance, allowed_sources)
    if scope is None:
        raise NotFoundError(f"Knowledge card not found: {card_id}")
    card = repository.get_knowledge_card(card_id)
    cleared, sources = scope
    payload = _payload(
        repository,
        card,
        vault_yaml=read_vault_yaml(repository.root),
        tenant=tenant,
        clearance=cleared,
        allowed_sources=sources,
    )
    if payload is None:
        raise NotFoundError(f"Knowledge card not found: {card_id}")
    return payload


__all__ = ["card_read", "search_cards"]
