"""The one module where the recall layer touches memfw internals.

Everything else in ``memfw.recall`` depends only on ``memfw.ports`` and its
own siblings, so the coordinator can be replaced or extracted; this module is
the adapter between it and today's vault and retrievers.

- ``VaultIdResolver`` / ``meta_from_document``: ``memory_id`` refs → the vault
  document's filter metadata (read-only), joined to the lifecycle meta-index
  (``join_lifecycle``) for documents that carry a ``fleet_path`` tag.
- ``NotesSegmentResolver``: ``kh:<path>#<heading>`` refs → a section of the
  built-in notes index (``memfw.notes``), with the ``notes_search`` privacy
  rules, as ``SegmentResolution``s.
- ``default_resolvers``: the id resolver plus ``MemoryPathResolver`` on top,
  behind a ``SchemePathResolver`` where ``kh:`` (and a future ``att:``)
  resolvers can be registered, plus ``extra`` ref kinds
  (``attachment_segment``: ``ProxySegmentResolver``, MM2b).
- ``FtsProvider``: the shared ``search_vault`` that MCP ``memory_search``
  ``mode=fts`` and HTTP ``/search`` use.
- ``HybridProvider``: ``MemoryHybridRetriever`` in ``hybrid`` or ``vector``
  mode, with ``record_access=False`` and ``autowarm=False``: it appends no
  ``memory_access`` event and warms no cold or stub hit
  (it may build the disposable ``.memory-hybrid.sqlite`` index on first use,
  which is a projection, not an event). Unavailable without an embedder or
  ``sqlite-vec``; when the retriever falls back to FTS internally the provider
  reports itself unavailable, so the FTS provider is the one that answers.
- ``MultihopProvider``: ``search_multihop``.
- ``open_question_index`` / ``open_question_labels_for``: the U2 labels
  (``open_question:<id>``, ``conflicted``) from the vault's visible,
  unresolved open questions (``memfw.recall.labels``).

None of them changes the code it wraps; index preparation is injected
(``prepare``) so the Runtime passes the same staleness check the MCP server
uses.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, closing, nullcontext
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from memfw.core.vault_yaml import VaultYamlSnapshot
    from memfw.index.readonly import CjkShortAdmission

    from .sag import StructureEdge

from memfw.core.epistemic import OPEN_QUESTION_TYPE
from memfw.core.errors import MemfwError, PendingTransactionError
from memfw.core.models import MemoryDocument
from memfw.core.repository import Repository
from memfw.core.status_sqlite import StatusDatabaseUnavailable, open_status_database
from memfw.ports.fts import resolve_fts_term_fallback
from memfw.ports.privacy import (
    LEGACY_PRIVACY_FALLBACK,
    PRIVACY_LEVELS,
    REMOTE_CLEARANCE,
    legacy_default,
    metadata_level,
    sensitivity_key_levels,
)
from memfw.ports.searchable import is_change_event
from memfw.ports.types import (
    MEMORY_ID_RE,
    Availability,
    Candidate,
    ExtraValue,
    ProviderUnavailable,
    RecallBudget,
    RefKind,
)
from memfw.projection import (
    DEFAULT_LIFECYCLE_SOURCE,
    Lifecycle,
    fleet_paths,
    join_meta,
    load_lifecycle,
)

from .labels import OpenQuestionIndex, open_question_labels
from .policy import (
    ACTIVE_LIFECYCLES,
    CHANGE_EVENT_MODES,
    FilterPolicy,
    MemoryMeta,
    classify_privacy,
    evaluate,
)
from .resolve import (
    AnyResolution,
    MemoryPathResolver,
    Resolution,
    Resolver,
    SchemePathResolver,
    SegmentResolution,
    parse_kh_ref,
)


def _has_active_sqlite_sidecar(path: Path) -> bool:
    for suffix in ("-wal", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        try:
            if sidecar.is_symlink() or (sidecar.exists() and sidecar.stat().st_size > 0):
                return True
        except OSError:
            return True
    return False


_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


_PRIVACY_RANK = {"none": 0, "local-private": 1, "unknown": 2}
# ``classify_privacy`` folds public and shared into ``none``. Shared (and its
# ``fleet`` spelling) is still the narrower audience: catalog-v1 §4 says it
# wins when both appear. The extra key keeps that choice independent of order
# without lifting shared up to local-private.
_SHARED_TOKENS = frozenset({"shared", "fleet"})


def _legacy__strictest_privacy(values: Sequence[str]) -> str | None:
    """Several declared privacy values: the strictest wins, never the first.

    Tag order must not decide visibility, so ``privacy:none`` next to
    ``privacy:local-private`` is ``local-private``, and ``public`` next to
    ``shared`` is ``shared``. The class of a tag is literal and is decided
    before this function sees the value.

    A non-empty whitespace-only value is ``unknown`` (catalog-v1 §4,
    070-N46). ``classify_privacy`` strips first and would call that ``none``,
    so the blank is ranked before that fold. The stored token is ``unknown``,
    which fails closed; the zero-length string is still the legacy public
    spelling and stays the weakest.
    """

    if not values:
        return None

    def rank(value: str) -> tuple[int, int]:
        if isinstance(value, str) and bool(value) and not value.strip():
            return (_PRIVACY_RANK["unknown"], 0)
        folded = classify_privacy(value)
        shared = 1 if str(value).strip().lower() in _SHARED_TOKENS else 0
        return (_PRIVACY_RANK[folded], shared)

    winner = max(values, key=rank)
    if isinstance(winner, str) and bool(winner) and not winner.strip():
        return "unknown"
    return winner

_strictest_privacy = _legacy__strictest_privacy


def _legacy__strongest_lifecycle(values: Sequence[str]) -> str | None:
    """Several ``lifecycle:`` tags: retired > superseded > any non-active > active."""

    if not values:
        return None

    def rank(value: str) -> int:
        cleaned = value.strip().lower()
        if cleaned == "retired":
            return 3
        if cleaned == "superseded":
            return 2
        if cleaned not in ACTIVE_LIFECYCLES:
            return 1
        return 0

    return max(values, key=rank)

_strongest_lifecycle = _legacy__strongest_lifecycle


def meta_from_document(document: MemoryDocument) -> MemoryMeta:
    """Filter metadata from a parsed vault document.

    Privacy comes from the ``privacy`` field and tags until the meta-index is
    joined: the field and every ``privacy:<value>`` tag are declared values
    (the strictest wins). A ``sensitivity:`` tag is trimmed, then its class
    is literal. ``private`` is ``local-private``. ``shared`` and ``fleet``
    are recorded as the privacy value ``shared`` when no stricter class
    already won, so a public field cannot hide them from catalog admission.
    ``public`` adds nothing. Anything else is ``unknown``. A hand-added
    top-level ``sensitivity`` key is folded in afterwards
    (:func:`memfw.ports.privacy.sensitivity_key_levels`): ``unknown`` forces
    this class to ``unknown``, ``local-private`` promotes a ``none`` class,
    and ``shared`` (including a ``fleet`` spelling already normalised to
    ``shared``) joins ``_strictest_privacy``. ``public`` does not. An empty
    or whitespace-only sensitivity value adds nothing.
    """

    privacy_values: list[str] = []
    lifecycle_values: list[str] = []
    for tag in document.tags:
        text = tag.strip()
        lowered = text.lower()
        if lowered.startswith("privacy:"):
            value = text[len("privacy:") :]
            if value in {"public", "none", "null"}:
                privacy_values.append("public")
            elif value in {"shared", "fleet"}:
                privacy_values.append("shared")
            elif value == "local-private":
                privacy_values.append("local-private")
            elif value.strip().lower() in {
                "",
                "public",
                "none",
                "null",
                "shared",
                "fleet",
                "local-private",
            }:
                # A case or spacing variant must not be folded back into a
                # real class by ``classify_privacy``.
                privacy_values.append("unknown")
            else:
                privacy_values.append(value)
        elif lowered.startswith("lifecycle:"):
            lifecycle_values.append(text[len("lifecycle:") :])
    # The ``privacy`` field (MM0) is one more declared value: the strictest of
    # it and the ``privacy:`` tags wins. A missing field adds nothing here, so
    # recall reads older memories exactly as before. A whitespace-only field
    # is unknown (070-N46); the empty string stays public.
    if document.privacy is not None:
        if (
            isinstance(document.privacy, str)
            and document.privacy != ""
            and not document.privacy.strip()
        ):
            privacy_values.append("unknown")
        else:
            privacy_values.append(document.privacy)
    declared = _strictest_privacy(privacy_values)
    lifecycle = _strongest_lifecycle(lifecycle_values)
    tag_class: Literal["none", "local-private", "unknown"] = "none"
    saw_sensitivity = False
    saw_shared_sensitivity = False
    for tag in document.tags:
        text = str(tag).strip()
        if len(text) < 12 or text[:12].lower() != "sensitivity:":
            continue
        saw_sensitivity = True
        sens_class = text[12:]
        if sens_class == "private":
            if tag_class == "none":
                tag_class = "local-private"
        elif sens_class in {"shared", "fleet"}:
            saw_shared_sensitivity = True
        elif sens_class != "public":
            tag_class = "unknown"
    if not saw_sensitivity:
        tag_class = "none"
    # Sensitivity tags are not inputs of ``_strictest_privacy``. A literal
    # shared or fleet sensitivity tag still has to replace a public value
    # here, including one that was already stored, or catalog admission
    # reads public. It must not replace local-private, unknown, or shared.
    if (
        saw_shared_sensitivity
        and tag_class != "unknown"
        and (
            declared is None
            or (
                classify_privacy(declared) == "none"
                and declared not in {"shared", "fleet"}
            )
        )
    ):
        declared = "shared"
    key_levels = sensitivity_key_levels(document.top_level_sensitivity)
    if "shared" in key_levels:
        candidates: list[str] = []
        if declared is not None:
            candidates.append(declared)
        candidates.append("shared")
        declared = _strictest_privacy(candidates)
    if "unknown" in key_levels:
        tag_class = "unknown"
    elif "local-private" in key_levels and tag_class == "none":
        tag_class = "local-private"
    return MemoryMeta(
        memory_id=document.id,
        tenant=document.tenant,
        source=document.source,
        privacy=declared,
        sensitivity_private=tag_class == "local-private",
        sensitivity_class=tag_class,
        status=document.status,
        lifecycle=lifecycle,
        superseded_by=document.superseded_by,
        valid_from=document.valid_from,
        valid_to=document.valid_to,
        valid_until=None,
        created_at=document.created_at,
        tier=document.tier.value,
        is_stub=document.is_stub,
        layer=document.layer.value,
        version=document.version,
        is_change_event=is_change_event(document),
    )


#: Stands in for a meta-index temporal value that is not a string: the strict
#: policy cannot parse it, so it fails closed (``expiry_unparsable``).
_UNPARSABLE = "unparsable"


def _temporal(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return value if isinstance(value, str) else _UNPARSABLE


def _declared(value: Any) -> str | None:
    """A meta-index ``privacy`` value as a declared value (non-string → unrecognised)."""

    if value is None:
        return None
    return value if isinstance(value, str) else _UNPARSABLE


def _legacy_join_lifecycle(
    meta: MemoryMeta, tags: Sequence[str], lifecycle: Lifecycle
) -> MemoryMeta:
    """``meta`` with the meta-index's lifecycle fields merged in (§3.8, §5.4).

    Only a document with a ``fleet_path`` tag is joined, and only when a
    meta-index is present; otherwise ``meta`` comes back unchanged. A failed
    join (no unique item for the path, an ``f``+12-hex id that does not match
    the path, an unreadable meta-index) sets ``lifecycle_join="unjoined"``,
    which the strict policy drops. A joined item adds, each only ever
    restricting:

    - ``lifecycle``, and ``lifecycle_override`` when it is a string: the
      strongest of them and the vault's ``lifecycle:`` tags (retired >
      superseded > other non-active > active). A boolean
      ``lifecycle_override`` (the real meta-index's flag that ``lifecycle``
      was set by hand) is not a lifecycle and is ignored, and so is a
      ``null`` one (absent, as before); any other non-string value fails
      closed;
    - ``superseded_by`` (non-empty): counts as ``lifecycle: superseded``;
    - ``valid_until`` and ``valid_to``: the strict expiry (the earlier of
      every end date; a value that does not parse fails closed);
    - ``privacy``: one more declared value (the strictest wins).

    These land in fields the ``compat_fts`` policy does not read
    (``lifecycle``, ``valid_until``, ``meta_valid_to``, ``lifecycle_join``,
    and ``privacy`` which it does not check), so its output is unchanged.
    The vault's own ``superseded_by`` and ``valid_to`` are left as they are.
    """

    if not fleet_paths(tags) or (lifecycle.meta is None and not lifecycle.unreadable):
        return meta
    if lifecycle.unreadable:
        return replace(meta, lifecycle_join="unjoined")
    join = join_meta(meta.memory_id, tags, lifecycle.meta)
    if join.status != "ok" or join.item is None:
        return replace(meta, lifecycle_join="unjoined")
    item = join.item
    lifecycles = [meta.lifecycle] if meta.lifecycle else []
    value = item.get("lifecycle")
    if value is not None:
        lifecycles.append(value if isinstance(value, str) else _UNPARSABLE)
    # In the real meta-index ``lifecycle_override`` is a boolean flag (the
    # ``lifecycle`` value was set by hand), not a lifecycle: only a string
    # one is ranked. Another non-boolean shape still fails closed.
    override = item.get("lifecycle_override")
    if isinstance(override, str):
        lifecycles.append(override)
    elif override is not None and not isinstance(override, bool):
        lifecycles.append(_UNPARSABLE)
    if item.get("superseded_by") not in (None, ""):
        lifecycles.append("superseded")
    privacy_values = [value for value in (meta.privacy, _declared(item.get("privacy"))) if value]
    return replace(
        meta,
        lifecycle=_strongest_lifecycle(lifecycles),
        privacy=_strictest_privacy(privacy_values) if privacy_values else meta.privacy,
        valid_until=_temporal(item.get("valid_until")),
        meta_valid_to=_temporal(item.get("valid_to")),
        lifecycle_join="ok",
    )

join_lifecycle = _legacy_join_lifecycle


def document_meta(document: MemoryDocument, lifecycle: Lifecycle | None = None) -> MemoryMeta:
    """``meta_from_document``, joined to ``lifecycle`` when one is given (``join_lifecycle``).

    ``None`` (no ``lifecycle_source`` configured) is the vault-only reading,
    exactly ``meta_from_document``. The Runtime's ``memory_context`` strict
    filter and the open-question queue and labels use it, so they read the
    same lifecycle as ``two_stage`` once the operator names a meta-index.
    """

    meta = meta_from_document(document)
    if lifecycle is not None and fleet_paths(document.tags):
        meta = join_lifecycle(meta, document.tags, lifecycle)
    return meta


class VaultIdResolver:
    """``memory_id`` refs → the vault document's metadata. Read-only.

    A document with a ``fleet_path`` tag is joined to the lifecycle
    meta-index (``lifecycle_source``, else the vault's default file; see
    :func:`load_lifecycle` and :func:`join_lifecycle`). The meta-index is
    read at most once per ``resolve`` call, and only when such a document is
    resolved, so a vault without imported documents never reads it.
    ``lifecycle`` (an already loaded meta-index) is used as given instead of
    reading one, so a caller can judge a whole call by one snapshot.
    """

    def __init__(
        self,
        root: Path | str,
        *,
        lifecycle_source: Path | str | None = None,
        lifecycle: Lifecycle | None = None,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        self.lifecycle_source = lifecycle_source
        self.lifecycle = lifecycle
        self._repository = Repository(self.root)

    def tier_resolvers(self, resolvers: Mapping[RefKind, Resolver]) -> dict[RefKind, Resolver]:
        """Guard every resolution route, including path aliases, on the resolver worker."""
        database = os.environ.get("MEMFW_CATALOG_DB")
        if not database:
            return dict(resolvers)

        class Guard:
            def __init__(self, inner: Resolver) -> None:
                self.inner = inner

            def resolve(self, refs: Sequence[str]) -> Mapping[str, AnyResolution]:
                from memfw.core.catalog_admit import active_tombstones

                found = self.inner.resolve(refs)
                assert database is not None
                markers = active_tombstones(database, strict_readonly=True)
                return {
                    ref: value
                    for ref, value in found.items()
                    if ref not in markers
                    and (
                        not isinstance(value, Resolution) or f"mem:{value.memory_id}" not in markers
                    )
                }

        return {kind: Guard(resolver) for kind, resolver in resolvers.items()}

    def structure_edges(
        self,
        seeds: tuple[str, ...],
        policy: FilterPolicy,
        expired: Callable[[], bool],
    ) -> Iterable[StructureEdge]:
        """Read a bounded Markdown sample. Never traverse a newly discovered id."""
        from datetime import UTC
        from itertools import islice

        import yaml

        from .sag import MAX_REFS, StructureEdge

        def sample(folder: str, cap: int) -> Iterable[Path]:
            directory = self.root / folder
            if directory.resolve() != directory or not directory.is_dir():
                return
            with os.scandir(directory) as entries:
                candidates = sorted(
                    (
                        entry
                        for entry in entries
                        if entry.name.endswith(".md") and entry.is_file(follow_symlinks=False)
                    ),
                    key=lambda entry: entry.name,
                )
            for entry in islice(candidates, cap):
                if expired():
                    return
                yield Path(entry.path)

        def visible(refs: tuple[str, ...]) -> bool:
            if expired() or not refs or len(refs) > MAX_REFS:
                return False
            resolver = self.tier_resolvers({"memory_id": self})["memory_id"]
            resolved = resolver.resolve(refs)
            now = datetime.now(UTC)
            for ref in refs:
                row = resolved.get(ref)
                if (
                    not isinstance(row, Resolution)
                    or row.memory_id != ref
                    or row.meta is None
                    or row.meta.memory_id != ref
                    or not evaluate(row.meta, policy, now=now).kept
                ):
                    return False
            return True

        markers = {}
        if database := os.environ.get("MEMFW_CATALOG_DB"):
            from memfw.core.catalog_admit import active_tombstones

            markers = active_tombstones(database, strict_readonly=True)
        concepts: dict[str, str] = {}
        for seed in seeds:
            if not visible((seed,)):
                continue
            document = self._repository.get(seed)
            for oid in document.about[:MAX_REFS]:
                if oid.startswith("concept:") and oid not in markers:
                    concepts.setdefault(oid, seed)
            yield StructureEdge(seed, "related", tuple(document.related[:MAX_REFS]))

        # "complete" describes integrity, not approval. Opt in only on an
        # explicit approval and require every citation to be visible.
        for folder, kind in (("knowledge/cards", "card"), ("wiki/concepts", "wiki")):
            for path in sample(folder, 16):
                try:
                    with path.open("rb") as stream:
                        raw = stream.read(65537)
                    if len(raw) > 65536 or not raw.startswith(b"---\n"):
                        continue
                    _, header, _ = raw.decode().split("---\n", 2)
                    data = yaml.safe_load(header)
                    if not isinstance(data, dict) or data.get("approved") is not True:
                        continue
                    if f"{kind}:{path.stem}" in markers or data.get("tombstone"):
                        continue
                    if "tenant" not in data or "privacy" not in data or not data["privacy"]:
                        continue
                    metadata = MemoryMeta(
                        memory_id=path.stem,
                        tenant=data["tenant"],
                        privacy=data["privacy"],
                        source=data.get("source", ""),
                        lifecycle=data.get("lifecycle"),
                        created_at=data.get("created_at"),
                        valid_from=data.get("valid_from"),
                        valid_to=data.get("valid_to"),
                        valid_until=data.get("valid_until"),
                        superseded_by=data.get("superseded_by"),
                    )
                    if not evaluate(metadata, policy, now=datetime.now(UTC)).kept:
                        continue
                    if kind == "card":
                        card = self._repository.get_knowledge_card(path.stem)
                        if card.status != "complete":
                            continue
                        refs = card.source_refs
                        seed = next((ref for ref in refs if ref in seeds), "")
                    else:
                        if data.get("status", "approved") != "approved":
                            continue
                        concept_key = data.get("concept")
                        seed = concepts.get(concept_key, "") if isinstance(concept_key, str) else ""
                        citations = data.get("source_refs")
                        if not isinstance(citations, list) or not all(
                            isinstance(ref, str) for ref in citations
                        ):
                            continue
                        refs = tuple(ref.removeprefix("mem:") for ref in citations)
                    if seed and visible(refs):
                        edge_kind: Literal["card", "wiki"] = "card" if kind == "card" else "wiki"
                        yield StructureEdge(seed, edge_kind, refs, approved=True)
                except (MemfwError, OSError, ValueError, TypeError, yaml.YAMLError):
                    continue

        if concepts:
            for path in sample("memories", 64):
                if path.stem in seeds or not _ID_RE.fullmatch(path.stem):
                    continue
                try:
                    other = self._repository.get(path.stem)
                except (MemfwError, OSError, ValueError):
                    continue
                for oid in other.about[:MAX_REFS]:
                    if oid in concepts:
                        yield StructureEdge(concepts[oid], "concept", (other.id,))
                        break

    def resolve(self, refs: Sequence[str]) -> Mapping[str, Resolution]:
        out: dict[str, Resolution] = {}
        memories = self.root / "memories"
        lifecycle: Lifecycle | None = self.lifecycle
        for ref in refs:
            if ref in out or not _ID_RE.fullmatch(ref):
                continue
            path = memories / f"{ref}.md"
            if path.is_symlink() or not path.is_file():
                continue
            try:
                document = self._repository.get(ref)
            except Exception:  # noqa: BLE001 - unreadable file fails closed
                out[ref] = Resolution(ref, None)
                continue
            meta = meta_from_document(document)
            if fleet_paths(document.tags):
                if lifecycle is None:
                    lifecycle = load_lifecycle(self.root, self.lifecycle_source)
                meta = join_lifecycle(meta, document.tags, lifecycle)
            out[ref] = Resolution(document.id, meta)
        return out


#: The ``SegmentResolution.source`` of a note section.
NOTES_SOURCE = "notes"


class NotesSegmentResolver:
    """``kh:<path>#<heading>`` refs → a section of the built-in notes index. Read-only.

    The notes index (``memfw.notes.NotesIndex``, ``db``) covers the Markdown
    tree at ``root``; the QMD notes and PageIndex providers name its sections
    as ``kh:`` refs. A ref resolves only when every check passes; otherwise
    it is left out (unresolved), the same answer whatever the reason, so a
    withheld note is indistinguishable from a missing one:

    - the ref parses (:func:`memfw.recall.resolve.parse_kh_ref`): a relative
      path without ``..``, absolute or backslash forms;
    - the file is a regular file under ``root`` with no symlink anywhere on
      its path and does not resolve outside it;
    - its privacy, read from the file itself like ``notes_search`` with a
      clearance does (``metadata_level``: frontmatter ``privacy``, missing →
      ``legacy_privacy_default``; ``privacy:``/``sensitivity:`` tags; strictest
      wins), is a known level inside ``clearance``; unreadable or bad
      frontmatter is withheld;
    - the index lists the note with the same content hash as the file now
      (a note edited since it was indexed is withheld until reindexed, so a
      removed line is never returned);
    - the note has a section with exactly that heading (the first, by
      position, when it has several); no heading means the note's first
      section. The ref grammar carries no line, so a bare ``kh:<path>``
      cannot name a later section: the QMD notes provider turns its hit's
      line hint into the heading above it and emits a bare ref only for a
      hit above the first heading (the preamble, which is the first
      section) or without a usable heading (no line, or one too long for a
      ref); only that last case may land on another section than the hit,
      which affects relevance, never visibility.

    The resolution carries the note's title, the section heading and the
    section text exactly as ``notes_search`` returns them (``title``,
    ``heading``, ``content``), plus the privacy level and ``tenant`` (the
    tenant the notes tree is bound to; the coordinator drops it for any
    other). Nothing else of the note is read into it.
    """

    def __init__(
        self,
        root: Path | str,
        db: Path | str,
        *,
        clearance: frozenset[str] = REMOTE_CLEARANCE,
        legacy_privacy_default: str = LEGACY_PRIVACY_FALLBACK,
        tenant: str = "",
        read_only: bool = False,
        diagnostic: bool = False,
    ) -> None:
        self.diagnostic = diagnostic
        cleared = frozenset(clearance)
        if not cleared <= set(PRIVACY_LEVELS):
            raise ValueError("clearance must list only public, shared, local-private")
        if not isinstance(tenant, str):
            raise ValueError("tenant must be a string")
        self.root = Path(root).expanduser().resolve()
        self.db = Path(db).expanduser()
        self.clearance = cleared
        self.legacy_privacy_default = legacy_default(legacy_privacy_default)
        self.tenant = tenant
        self.read_only = read_only

    def _level(self, text: str) -> str | None:
        from memfw.notes.index import NoteParseError, split_frontmatter

        try:
            frontmatter, _body, _offset = split_frontmatter(text)
        except NoteParseError:
            return None
        try:
            from memfw.core.catalog_admit import contract_privacy_band
        except ImportError:
            return metadata_level(frontmatter, self.legacy_privacy_default)
        raw_tags = frontmatter.get("tags")
        return contract_privacy_band(
            frontmatter.get("privacy"),
            raw_tags if isinstance(raw_tags, list) else (),
            legacy_privacy=self.legacy_privacy_default,
            sensitivity=frontmatter.get("sensitivity"),
        )

    def _read(self, rel: str) -> tuple[str, str] | None:
        """``(level, content hash)`` of the note at ``rel`` when it may be shown.

        The hash is the one the notes index stores (``sha256`` of the text as
        ``parse_markdown`` reads it). ``None`` when the note may not be shown.
        """

        from memfw.notes.index import note_file_inside_root

        path = self.root / rel
        if not note_file_inside_root(path, self.root):
            return None
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        level = self._level(text)
        if level is None or level not in self.clearance:
            return None
        return level, hashlib.sha256(text.encode("utf-8")).hexdigest()

    def resolve(self, refs: Sequence[str]) -> Mapping[str, AnyResolution]:
        wanted: dict[str, tuple[str, str]] = {}
        for ref in refs:
            parsed = parse_kh_ref(ref)
            if parsed is not None:
                wanted[ref] = parsed
        if not wanted or (not self.diagnostic and (self.db.is_symlink() or not self.db.is_file())):
            return {}
        has_sidecar = _has_active_sqlite_sidecar(self.db)
        if self.read_only and has_sidecar:
            return {}
        out: dict[str, AnyResolution] = {}
        reader: AbstractContextManager[sqlite3.Connection]
        try:
            if self.diagnostic:
                reader = open_status_database(self.db)
            else:
                suffix = "?mode=ro&immutable=1" if not has_sidecar else "?mode=ro"
                uri = f"{self.db.resolve().as_uri()}{suffix}"
                reader = closing(sqlite3.connect(uri, uri=True, timeout=5))
            with reader as connection:
                if not self.diagnostic:
                    connection.execute("PRAGMA query_only = ON")
                for ref, (rel, heading) in wanted.items():
                    found = self._resolve_one(connection, rel, heading)
                    if found is not None:
                        out[ref] = found
        except (OSError, sqlite3.Error):
            if self.diagnostic:
                raise
            return {}
        return out

    def _resolve_one(
        self, connection: sqlite3.Connection, rel: str, heading: str
    ) -> SegmentResolution | None:
        read = self._read(rel)
        if read is None:
            return None
        level, digest = read
        note = connection.execute(
            "SELECT id, title, content_hash FROM notes WHERE path = ?", (rel,)
        ).fetchone()
        if note is None or str(note[2]) != digest:
            return None
        if heading:
            section = connection.execute(
                "SELECT heading, content FROM sections WHERE note_id = ? AND heading = ? "
                "ORDER BY ordinal, id LIMIT 1",
                (note[0], heading),
            ).fetchone()
        else:
            section = connection.execute(
                "SELECT heading, content FROM sections WHERE note_id = ? "
                "ORDER BY ordinal, id LIMIT 1",
                (note[0],),
            ).fetchone()
        if section is None:
            return None
        return SegmentResolution(
            source=NOTES_SOURCE,
            path=rel,
            anchor=str(section[0]),
            title=str(note[1]),
            snippet=str(section[1]),
            privacy=level,
            tenant=self.tenant,
        )


def default_resolvers(
    root: Path | str,
    *,
    lifecycle_source: Path | str | None = None,
    schemes: Mapping[str, Resolver] | None = None,
    extra: Mapping[RefKind, Resolver] | None = None,
    lifecycle: Lifecycle | None = None,
) -> dict[RefKind, Resolver]:
    """The vault resolvers: ``memory_id`` and ``path`` (``memories/<id>.md``).

    ``schemes`` registers resolvers for scheme path refs: ``{"kh":
    NotesSegmentResolver(...)}`` for notes (and ``{"att": …}`` for a future
    ``att:<id>#<locator>`` path resolver). ``extra`` adds resolvers for other
    ref kinds: ``{"attachment_segment": ProxySegmentResolver(...)}`` for the
    MM2b proxy segments (``<prx-id>:<n>``); it may not replace ``memory_id``
    or ``path`` (``ValueError``). None by default, so ``kh:``/``att:`` and
    segment refs stay unresolved and the output is what it was without these
    arguments. ``lifecycle`` passes an already loaded meta-index to the id
    resolver (see ``VaultIdResolver``).
    """

    ids = VaultIdResolver(root, lifecycle_source=lifecycle_source, lifecycle=lifecycle)
    path = SchemePathResolver(MemoryPathResolver(ids), schemes)
    resolvers: dict[RefKind, Resolver] = {"memory_id": ids, "path": path}
    for kind, resolver in (extra or {}).items():
        if kind in resolvers:
            raise ValueError(f"ref kind {kind!r} is a vault resolver")
        resolvers[kind] = resolver
    return resolvers


def _indexed_question_ids(
    repository: Repository, tenant: str, deadline: float | None = None, *,
    strict_readonly: bool = False,
) -> list[str] | None:
    """Ids the search index lists as ``open-question`` in ``tenant``; None if unreadable.

    The index only narrows which files are read: each one is still parsed
    from the vault and judged by the call's policy. Callers run the index
    staleness check first (``Runtime.ensure_index``).

    ``deadline`` (a ``time.monotonic()`` instant) caps how long SQLite waits
    for a locked index (5 seconds without one); a lock that outlasts it reads
    as an unreadable index.
    """

    path = repository.index_path
    busy_timeout = 5.0 if deadline is None else max(0.0, deadline - time.monotonic())
    try:
        if strict_readonly:
            if path.is_symlink() or not path.is_file() or _has_active_sqlite_sidecar(path):
                return None
            resolved = path.resolve()
            if _has_active_sqlite_sidecar(resolved):
                return None
            uri = f"{resolved.as_uri()}?mode=ro&immutable=1"
        else:
            if not path.is_file():
                return None
            resolved = path.resolve()
            has_sidecar = _has_active_sqlite_sidecar(path) or _has_active_sqlite_sidecar(resolved)
            suffix = "?mode=ro" if has_sidecar else "?mode=ro&immutable=1"
            uri = f"{resolved.as_uri()}{suffix}"
        with closing(sqlite3.connect(uri, uri=True, timeout=busy_timeout)) as connection:
            connection.execute("PRAGMA query_only = ON")
            rows = connection.execute(
                "SELECT id FROM memory_access WHERE memory_type = ? AND tenant = ? ORDER BY id",
                (OPEN_QUESTION_TYPE, tenant),
            ).fetchall()
    except (OSError, sqlite3.Error):
        return None
    return [str(row[0]) for row in rows]


def _within_file_budget(path: Path, max_bytes: int | None) -> bool:
    """Return whether ``path`` may be read under an optional regular-file size cap."""

    if max_bytes is None:
        return not path.is_symlink()
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size <= max_bytes


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError


#: Bytes every open-question file contains (its ``type``): the fallback scan,
#: used only when the index cannot be read, parses only files that have them.
_OPEN_QUESTION_MARKER = OPEN_QUESTION_TYPE.encode("ascii")


def _scanned_question_ids(
    repository: Repository,
    deadline: float | None = None,
    *,
    max_bytes: int | None = None,
) -> list[str]:
    memories = repository.root / "memories"
    if memories.is_symlink() or not memories.is_dir():
        return []
    found: list[str] = []
    for path in sorted(memories.glob("*.md")):
        _check_deadline(deadline)
        if not _within_file_budget(path, max_bytes):
            continue
        try:
            if _OPEN_QUESTION_MARKER in path.read_bytes():
                found.append(path.stem)
        except OSError:
            continue
    return found


def _is_open(
    document: MemoryDocument,
    policy: FilterPolicy,
    now: datetime,
    lifecycle: Lifecycle | None = None,
) -> bool:
    """An unresolved, current open question that ``policy`` would keep.

    A question with ``valid_to`` set is never shown, even for an ``as_of``
    before that instant (conservative: ``valid_to`` on a question means it
    was resolved or withdrawn, and its file already names the answer).
    """

    block = document.open_question
    if document.type != OPEN_QUESTION_TYPE or block is None:
        return False
    if block.resolved_by or document.valid_to is not None or document.superseded_by:
        return False
    return evaluate(document_meta(document, lifecycle), policy, now=now).kept


def open_questions(
    repository: Repository,
    policy: FilterPolicy,
    *,
    now: datetime,
    lifecycle: Lifecycle | None = None,
    strict_readonly: bool = False,
    deadline: float | None = None,
    select: Callable[[MemoryDocument], bool] | None = None,
    prefilter: Callable[[bytes], bool] | None = None,
    raise_pending: bool = False,
    max_bytes: int | None = None,
) -> list[MemoryDocument]:
    """The unresolved open questions ``policy`` lets this caller see, by id.

    ``repository`` is the caller's open vault (resolved per call). Candidates
    come from the search index (``memory_access``: type ``open-question`` in
    the policy's tenant); without a readable index, from a scan of
    ``memories/``. Each candidate is read from the vault and listed only when
    it is unresolved (no ``resolved_by``, no ``valid_to``, not superseded; see
    ``_is_open``) and ``evaluate`` keeps it under ``policy`` (tenant, source,
    ``as_of``; for ``strict`` also privacy, status, lifecycle, archive): a
    question in another tenant, or one the policy drops, is never returned.
    An unreadable file is skipped. ``lifecycle`` (the configured meta-index,
    see :func:`document_meta`) joins imported questions to it; ``None``
    reads the vault alone.

    ``deadline`` (a ``time.monotonic()`` instant) raises ``TimeoutError``
    before each file and after each ``repository.get()`` once passed, so a
    worker stops instead of finishing the scan. ``select`` drops a parsed
    question before the policy runs. ``prefilter`` sees the raw file bytes
    first and skips the parse when it returns false; it must only reject files
    ``select`` would reject. ``max_bytes`` skips non-regular files and files
    larger than ``max_bytes`` via ``os.lstat`` before reading.
    ``raise_pending`` raises ``PendingTransactionError`` when a read is refused
    because the vault has a pending transaction (another process is writing),
    instead of skipping the file; any other unreadable file is still skipped.
    """

    _check_deadline(deadline)
    ids = _indexed_question_ids(
        repository, policy.tenant, deadline, strict_readonly=strict_readonly,
    )
    if ids is None:
        ids = _scanned_question_ids(repository, deadline, max_bytes=max_bytes)
    found: list[MemoryDocument] = []
    for memory_id in ids:
        _check_deadline(deadline)
        if not _ID_RE.fullmatch(memory_id):
            continue
        path = repository.root / "memories" / f"{memory_id}.md"
        if not _within_file_budget(path, max_bytes):
            continue
        if prefilter is not None:
            try:
                if not prefilter(path.read_bytes()):
                    continue
            except OSError:
                continue
        try:
            document = repository.get(memory_id)
        except PendingTransactionError:
            if raise_pending:
                raise
            continue
        except (MemfwError, OSError, UnicodeDecodeError, ValueError):
            continue
        _check_deadline(deadline)
        if document.open_question is None:
            continue
        if select is not None and not select(document):
            continue
        if not _is_open(document, policy, now, lifecycle):
            continue
        found.append(document)
    return found


def open_question_index(
    repository: Repository,
    policy: FilterPolicy,
    *,
    now: datetime,
    keep: Callable[[MemoryDocument], bool] | None = None,
    lifecycle: Lifecycle | None = None,
    strict_readonly: bool = False,
    deadline: float | None = None,
    select: Callable[[MemoryDocument], bool] | None = None,
    prefilter: Callable[[bytes], bool] | None = None,
    raise_pending: bool = False,
    max_bytes: int | None = None,
) -> OpenQuestionIndex:
    """The open questions ``policy`` lets this caller see, keyed for labelling.

    The questions are :func:`open_questions`'s, so a question in another
    tenant, or one the policy drops, contributes nothing and its id can never
    appear in a label. ``keep`` (the caller's privacy clearance, MM0) drops
    more: a question it refuses gives neither its id nor ``conflicted``.
    ``raise_pending`` and ``max_bytes`` are passed to :func:`open_questions`.
    """

    questions = open_questions(
        repository, policy, now=now, lifecycle=lifecycle, deadline=deadline, select=select,
        prefilter=prefilter, raise_pending=raise_pending, strict_readonly=strict_readonly,
        max_bytes=max_bytes,
    )
    kept: list[tuple[str, list[str], list[str]]] = []
    for document in questions:
        if document.open_question is None:
            continue
        _check_deadline(deadline)
        if keep is None or keep(document):
            kept.append(
                (document.id, list(document.about), list(document.open_question.conflicts))
            )
    return OpenQuestionIndex.build(kept)


def open_question_labels_for(
    repository: Repository,
    memory_ids: Sequence[str],
    policy: FilterPolicy,
    *,
    now: datetime,
    keep: Callable[[MemoryDocument], bool] | None = None,
    lifecycle: Lifecycle | None = None,
    strict_readonly: bool = False,
    deadline: float | None = None,
    relevant_only: bool = False,
    raise_pending: bool = False,
    max_bytes: int | None = None,
) -> dict[str, tuple[str, ...]]:
    """Open-question labels for each hit id that has any (others are absent).

    ``keep`` and ``lifecycle`` filter the questions as in :func:`open_question_index`.

    ``now`` is the instant the policy is evaluated at (the coordinator's, for
    ``two_stage``). The hit's ``about`` is read from the vault; a hit outside
    ``policy``'s tenant, or one that cannot be read, gets none. No hits, or no
    visible open question, means nothing else is read.

    ``deadline`` is passed to :func:`open_question_index` and also checked
    before and after each hit is read. ``relevant_only`` reads the hits first
    and keeps only questions that share a concept with one of them or list one
    in ``conflicts`` before ``policy`` and ``keep`` run: the labels are the
    same, with less work when most questions concern other hits. ``max_bytes``
    skips non-regular files and files exceeding ``max_bytes`` before reading.

    ``raise_pending`` raises ``PendingTransactionError`` when reading a hit or a
    question fails while the vault has a pending transaction (a concurrent
    write), instead of skipping that file, so a caller can report the step as
    failed rather than return fewer labels. The default skips, as before.
    """

    if not memory_ids:
        return {}

    def read_hits() -> dict[str, MemoryDocument]:
        hits: dict[str, MemoryDocument] = {}
        for memory_id in dict.fromkeys(memory_ids):
            _check_deadline(deadline)
            if not _ID_RE.fullmatch(memory_id):
                continue
            if max_bytes is not None and not _within_file_budget(
                repository.root / "memories" / f"{memory_id}.md", max_bytes
            ):
                continue
            try:
                document = repository.get(memory_id)
            except PendingTransactionError:
                if raise_pending:
                    raise
                continue
            except (MemfwError, OSError, UnicodeDecodeError, ValueError):
                continue
            _check_deadline(deadline)
            if document.tenant != policy.tenant:
                continue
            hits[memory_id] = document
        return hits

    select: Callable[[MemoryDocument], bool] | None = None
    prefilter: Callable[[bytes], bool] | None = None
    hits: dict[str, MemoryDocument] | None = None
    if relevant_only:
        hits = read_hits()
        if not hits:
            return {}
        concepts = {concept for document in hits.values() for concept in document.about}
        hit_ids = set(hits)

        def select(question: MemoryDocument) -> bool:
            block = question.open_question
            return bool(concepts.intersection(question.about)) or (
                block is not None and bool(hit_ids.intersection(block.conflicts))
            )

        needles = concepts | hit_ids
        # A relevant question's file holds one of these strings verbatim as UTF-8
        # (memfw writes YAML unescaped and never folds a value without spaces).
        # A value with whitespace may be folded: then every question is parsed.
        # A value with an apostrophe may be single-quoted with it doubled
        # (``'#concept:O''Brien'``): then every question is parsed too.
        # A file with a backslash may hold an escaped value, one with a YAML
        # directive (``%TAG``) may redefine tag prefixes, and one with a YAML
        # tag (``!!binary``, ``!<...>``) an encoded one: all are parsed too.
        # A needle UTF-8 cannot encode (a lone surrogate) turns the filter off.
        encoded: tuple[bytes, ...] | None = None
        if all(
            "'" not in needle and not any(ch.isspace() for ch in needle)
            for needle in needles
        ):
            try:
                encoded = tuple(needle.encode("utf-8") for needle in needles)
            except UnicodeEncodeError:
                encoded = None
        if encoded is not None:
            needles_utf8 = encoded

            def prefilter(raw: bytes) -> bool:
                return (
                    b"%TAG" in raw
                    or b"\\" in raw
                    or b"!!" in raw
                    or b"!<" in raw
                    or any(needle in raw for needle in needles_utf8)
                )

    index = open_question_index(
        repository, policy, now=now, keep=keep, lifecycle=lifecycle,
        deadline=deadline, select=select, prefilter=prefilter,
        raise_pending=raise_pending, strict_readonly=strict_readonly,
        max_bytes=max_bytes,
    )
    if not index:
        return {}
    if hits is None:
        hits = read_hits()
    out: dict[str, tuple[str, ...]] = {}
    for memory_id, document in hits.items():
        labels = open_question_labels(memory_id, document.about, index)
        if labels:
            out[memory_id] = labels
    return out


#: Same page cap as the MCP ``memory_search`` paths.
PAGE_CAP = 50

Prepare = Callable[[Repository], None]

#: ``observe(page_items, payloads)``: the raw rows behind the candidates and
#: the raw search payloads, for an in-process caller that builds its own rows
#: (the MCP server's freshness fields). Nothing of it enters a ``Candidate``.
Observe = Callable[[Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]]], None]


def _vault_ok(root: Path, vault_yaml: VaultYamlSnapshot | None = None) -> bool:
    if vault_yaml is None:
        return root.is_dir() and (root / "vault.yaml").is_file()
    return not vault_yaml.error_code and vault_yaml.generation is not None and root.is_dir()


def _page(limit: int) -> int:
    return max(1, min(int(limit), PAGE_CAP))


def _candidates(name: str, items: Sequence[dict[str, Any]], *, why: str) -> list[Candidate]:
    out: list[Candidate] = []
    for item in items:
        identifier = str(item.get("id") or "")
        if not identifier:
            continue
        extra: dict[str, ExtraValue] = {"why": str(item.get("why") or why)}
        out.append(
            Candidate(
                ref=identifier,
                ref_kind="memory_id",
                score=float(item.get("score") or 0.0),
                provider=name,
                rank=len(out) + 1,
                extra=extra,
            )
        )
    return out


def _validate_change_event_mode(mode: str) -> str:
    if not isinstance(mode, str) or mode not in CHANGE_EVENT_MODES:
        raise ValueError("change_event_mode must be exclude, only or include")
    return mode


def _normalise_change_event_mode(
    change_event_mode: str = "exclude",
    *,
    include_change_events: bool = False,
) -> str:
    if not isinstance(include_change_events, bool):
        raise ValueError("include_change_events must be a boolean")
    validated = _validate_change_event_mode(change_event_mode)
    if include_change_events and validated != "only":
        return "include"
    return validated


class FtsProvider:
    """Lexical recall through ``search_vault`` (the ``mode=fts`` path)."""

    lexical = True

    def __init__(
        self,
        root: Path | str,
        *,
        name: str = "fts",
        source: str = "",
        include_history: bool = False,
        scope: str = "",
        allowed_sources: tuple[str, ...] = (),
        prepare: Prepare | None = None,
        observe: Observe | None = None,
        change_event_mode: str = "exclude",
        include_change_events: bool = False,
        term_fallback: str | None = None,
        cjk_short_clearance: frozenset[str] | None = None,
        cjk_short_admission: CjkShortAdmission | None = None,
        admit_cjk_candidates: bool = False,
        vault_yaml: VaultYamlSnapshot | None = None,
        read_only: bool = False,
        diagnostic: bool = False,
    ) -> None:
        self.diagnostic = diagnostic
        self.term_fallback = resolve_fts_term_fallback(explicit=term_fallback)
        self.name = name
        self.root = Path(root).expanduser()
        self.source = source
        self.include_history = include_history
        self.scope = scope
        self.allowed_sources = tuple(allowed_sources)
        self.cjk_short_clearance = cjk_short_clearance
        self.cjk_short_admission = cjk_short_admission
        self.admit_cjk_candidates = admit_cjk_candidates
        self._vault_yaml = vault_yaml
        self.prepare = prepare
        self.observe = observe
        self.change_event_mode = _normalise_change_event_mode(
            change_event_mode, include_change_events=include_change_events
        )
        self.read_only = read_only
        self.projection_version = ""

    def with_change_event_mode(self, mode: str) -> FtsProvider:
        validated = _validate_change_event_mode(mode)
        if validated == self.change_event_mode:
            return self
        updated = FtsProvider(
            self.root,
            name=self.name,
            source=self.source,
            include_history=self.include_history,
            scope=self.scope,
            allowed_sources=self.allowed_sources,
            prepare=self.prepare,
            observe=self.observe,
            change_event_mode=validated,
            term_fallback=self.term_fallback,
            cjk_short_clearance=self.cjk_short_clearance,
            cjk_short_admission=self.cjk_short_admission,
            admit_cjk_candidates=self.admit_cjk_candidates,
            vault_yaml=self._vault_yaml,
            read_only=self.read_only,
            diagnostic=self.diagnostic,
        )
        updated.projection_version = self.projection_version
        return updated

    def available(self) -> Availability:
        if not _vault_ok(self.root, self._vault_yaml):
            return Availability.missing("no_vault")
        index_path = self.root / "index.sqlite3"
        if self.read_only:
            if (
                index_path.is_symlink()
                or not index_path.is_file()
                or _has_active_sqlite_sidecar(index_path)
            ):
                return Availability.missing("no_index")
        elif self.prepare is None and not index_path.is_file():
            return Availability.missing("no_index")
        try:
            import memfw.index.readonly  # noqa: F401
        except ImportError:
            return Availability.missing("readonly_service_missing")
        return Availability.ok()

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: datetime | None,
    ) -> Sequence[Candidate]:
        del budget  # one bounded SQLite read; the coordinator enforces the deadline
        from memfw.index import readonly

        if self.prepare is not None and not self.read_only:
            self.prepare(Repository(self.root))
        # Same shape as MCP ``memory_search`` ``mode=fts``: with an allow-list
        # and no explicit source, one read per allowed source so the SQL
        # filters by source before the page cap; then a stable score sort and
        # one cut to the page.
        page = _page(limit)
        if self.source or not self.allowed_sources:
            sources: tuple[str, ...] = (self.source,)
        else:
            sources = tuple(dict.fromkeys(self.allowed_sources))
        search_scope = "events" if self.change_event_mode == "only" else self.scope
        include_events = self.change_event_mode == "include"
        merged: list[dict[str, Any]] = []
        payloads: list[dict[str, Any]] = []
        snapshot_args: dict[str, Any] = (
            {"vault_yaml": self._vault_yaml} if self._vault_yaml is not None else {}
        )
        if self.read_only:
            snapshot_args["immutable"] = True
        for each in sources:
            try:
                payload = readonly.search_vault(
                    self.root,
                    query,
                    limit=page,
                    source=each,
                    tenant=tenant,
                    include_history=self.include_history,
                    as_of=as_of.isoformat() if as_of is not None else None,
                    scope=search_scope,
                    cjk_short_clearance=self.cjk_short_clearance,
                    cjk_short_admission=self.cjk_short_admission,
                    include_change_events=include_events,
                    diagnostic=self.diagnostic,
                    **snapshot_args,
                )
            except FileNotFoundError as exc:
                if self.read_only:
                    raise ProviderUnavailable("index_unavailable") from exc
                if self.diagnostic:
                    raise ProviderUnavailable("index_unavailable") from None
                raise
            except (OSError, sqlite3.Error, ValueError, StatusDatabaseUnavailable):
                if self.diagnostic:
                    raise ProviderUnavailable("index_unavailable") from None
                raise
            payloads.append(payload)
            merged.extend(
                item
                for item in payload["results"]
                if not self.allowed_sources or item["source"] in self.allowed_sources
            )
        if len(sources) > 1:
            merged.sort(key=lambda item: -float(item.get("score") or 0.0))
        if self.admit_cjk_candidates:
            # Alias rows can be appended after the lexical corpus admission.
            admit = readonly.cjk_id_admission(query, self.cjk_short_admission)
            if admit is not None:
                merged = [
                    item for item in merged
                    if isinstance(identifier := item.get("id"), str)
                    and MEMORY_ID_RE.fullmatch(identifier) and admit(identifier)
                ]
        page_items = merged[:page]
        if self.observe is not None:
            self.observe(page_items, payloads)
        return _candidates(self.name, page_items, why="lexical")


class HybridProvider:
    """Semantic recall through ``MemoryHybridRetriever`` (hybrid or vector)."""

    lexical = False

    def __init__(
        self,
        root: Path | str,
        *,
        embedder: Any,
        name: str = "hybrid",
        mode: Literal["hybrid", "vector"] = "hybrid",
        source: str = "",
        include_history: bool = False,
        allowed_sources: tuple[str, ...] = (),
        entity_enabled: bool = False,
        observe: Observe | None = None,
        embedding_allow_remote: bool = False,
        change_event_mode: str = "exclude",
        include_change_events: bool = False,
        cjk_short_admission: CjkShortAdmission | None = None,
        legacy_privacy_default: str | None = None,
        vault_yaml: VaultYamlSnapshot | None = None,
        read_only: bool = False,
        diagnostic: bool = False,
    ) -> None:
        self.diagnostic = diagnostic
        if mode not in {"hybrid", "vector"}:
            raise ValueError("mode must be hybrid or vector")
        self.name = name
        self.root = Path(root).expanduser()
        self.embedder = embedder
        self.mode = mode
        self.source = source
        self.include_history = include_history
        self.allowed_sources = tuple(allowed_sources)
        self.entity_enabled = entity_enabled
        self.observe = observe
        #: The memory embedding locality opt-in (``MemoryHybridRetriever``).
        self.embedding_allow_remote = embedding_allow_remote
        self.legacy_privacy_default = legacy_privacy_default
        self._vault_yaml = vault_yaml
        self.cjk_short_admission = cjk_short_admission
        self.change_event_mode = _normalise_change_event_mode(
            change_event_mode, include_change_events=include_change_events
        )
        self.read_only = read_only
        self.projection_version = ""

    @property
    def fail_closed_on_embedder_mismatch(self) -> bool:
        from memfw.notes.index import CATALOG_EMBEDDER_HYBRID_ENV

        return os.environ.get(CATALOG_EMBEDDER_HYBRID_ENV) == "1"

    def with_change_event_mode(self, mode: str) -> HybridProvider:
        validated = _validate_change_event_mode(mode)
        if validated == self.change_event_mode:
            return self
        updated = HybridProvider(
            self.root,
            embedder=self.embedder,
            name=self.name,
            mode=self.mode,
            source=self.source,
            include_history=self.include_history,
            allowed_sources=self.allowed_sources,
            entity_enabled=self.entity_enabled,
            observe=self.observe,
            embedding_allow_remote=self.embedding_allow_remote,
            legacy_privacy_default=self.legacy_privacy_default,
            vault_yaml=self._vault_yaml,
            change_event_mode=validated,
            cjk_short_admission=self.cjk_short_admission,
            read_only=self.read_only,
            diagnostic=self.diagnostic,
        )
        updated.projection_version = self.projection_version
        return updated

    def available(self) -> Availability:
        if not _vault_ok(self.root, self._vault_yaml):
            return Availability.missing("no_vault")
        if self.embedder is None:
            return Availability.missing("no_embedder")
        if self.diagnostic:
            if not (self.root / ".memory-hybrid.sqlite").is_file():
                return Availability.missing("no_index")
            if (
                os.environ.get("MEMFW_CATALOG_ADMIT_HYBRID") == "1"
                and os.environ.get("MEMFW_CATALOG_DB")
            ):
                return Availability.missing("catalog_admission_unavailable")
        if importlib.util.find_spec("sqlite_vec") is None:
            return Availability.missing("sqlite_vec_missing")
        return Availability.ok()

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: datetime | None,
    ) -> Sequence[Candidate]:
        del budget
        if self.embedder is None:
            raise ProviderUnavailable("no_embedder")
        from memfw.index.readonly import cjk_id_admission
        from memfw.memory_hybrid import MemoryHybridRetriever

        retriever = MemoryHybridRetriever(
            Repository(self.root),
            vault_yaml=self._vault_yaml,
            embedder=self.embedder,
            tenant=tenant,
            entity_enabled=self.entity_enabled,
            allowed_sources=self.allowed_sources,
            # Read-only provider: the coordinator filters these hits later, so
            # the Runtime records access only for the ones it returns.
            record_access=False,
            # Nor does it warm cold or stub hits: the Runtime warms the ones
            # it returns, after the filter.
            autowarm=False,
            embedding_allow_remote=self.embedding_allow_remote,
            legacy_privacy_default=self.legacy_privacy_default,
            read_only=self.read_only,
            diagnostic=self.diagnostic,
        )
        candidate_admit = cjk_id_admission(query, self.cjk_short_admission)
        admission_args = {"cjk_admit": candidate_admit} if candidate_admit is not None else {}
        reader: AbstractContextManager[sqlite3.Connection | None] = nullcontext()
        if self.diagnostic:
            reader = open_status_database(retriever.notes_index.db_path)
        try:
            with reader:
                result = retriever.search(
                    query,
                    limit=_page(limit),
                    mode=self.mode,
                    source=self.source,
                    include_history=self.include_history,
                    as_of=as_of,
                    tenant=tenant,
                    include_change_events=(self.change_event_mode == "include"),
                    only_change_events=(self.change_event_mode == "only"),
                    **admission_args,
                )
        except (OSError, sqlite3.Error, ValueError, StatusDatabaseUnavailable):
            if self.diagnostic:
                raise ProviderUnavailable("index_unavailable") from None
            raise
        if self.diagnostic and self.entity_enabled:
            result["degraded"] = True
        if "embedder_mismatch" in result.get("errors", []):
            raise ProviderUnavailable("embedder_mismatch")
        if result.get("mode") != self.mode:
            # The retriever answered from FTS. That is the FTS provider's job.
            raise ProviderUnavailable("fell_back_to_fts")
        fingerprint = str(getattr(self.embedder, "fingerprint", "") or "")
        self.projection_version = fingerprint
        if self.observe is not None:
            self.observe(result["results"], [result])
        return _candidates(self.name, result["results"], why="semantic")


class MultihopProvider:
    """Routed lexical search with query-time term expansion (``search_multihop``)."""

    lexical = False

    def __init__(
        self,
        root: Path | str,
        *,
        name: str = "multihop",
        source: str = "",
        include_history: bool = False,
        allowed_sources: tuple[str, ...] = (),
        rounds: int | None = None,
        prepare: Prepare | None = None,
        change_event_mode: str = "exclude",
        include_change_events: bool = False,
    ) -> None:
        self.name = name
        self.root = Path(root).expanduser()
        self.source = source
        self.include_history = include_history
        self.allowed_sources = tuple(allowed_sources)
        self.rounds = rounds
        self.prepare = prepare
        self.change_event_mode = _normalise_change_event_mode(
            change_event_mode, include_change_events=include_change_events
        )
        self.projection_version = ""

    def with_change_event_mode(self, mode: str) -> MultihopProvider:
        validated = _validate_change_event_mode(mode)
        if validated == self.change_event_mode:
            return self
        updated = MultihopProvider(
            self.root,
            name=self.name,
            source=self.source,
            include_history=self.include_history,
            allowed_sources=self.allowed_sources,
            rounds=self.rounds,
            prepare=self.prepare,
            change_event_mode=validated,
        )
        updated.projection_version = self.projection_version
        return updated

    def available(self) -> Availability:
        if not _vault_ok(self.root):
            return Availability.missing("no_vault")
        if self.prepare is None and not (self.root / "index.sqlite3").is_file():
            return Availability.missing("no_index")
        return Availability.ok()

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: datetime | None,
    ) -> Sequence[Candidate]:
        del budget
        from memfw.retrieval.multihop import search_multihop

        repository = Repository(self.root)
        if self.prepare is not None:
            self.prepare(repository)
        result = search_multihop(
            repository,
            query,
            limit=_page(limit),
            tenant=tenant,
            source=self.source,
            allowed_sources=self.allowed_sources,
            include_history=self.include_history,
            as_of=as_of,
            rounds=self.rounds,
            include_change_events=(self.change_event_mode == "include"),
            only_change_events=(self.change_event_mode == "only"),
        )
        return _candidates(self.name, result["results"], why="lexical")


class ProxyProvider:
    """Lexical recall over attachment proxies (``proxy_segments``, MM2b).

    Returns ``attachment_segment`` candidates (``<prx-id>:<n>``) with the
    segment's canonical locator and the proxy kind in ``extra``; never text.
    The index filters by tenant and by ``clearance`` (MM0 levels; ``None``
    admits every level). It is never part of the memory recall assembly: only
    ``memfw.runtime.attachments`` builds a coordinator with it, so memory
    search output does not change.
    """

    lexical = True

    def __init__(
        self,
        root: Path | str,
        *,
        name: str = "proxy",
        clearance: frozenset[str] | None = None,
        index_path: Path | None = None,
        vault_yaml: VaultYamlSnapshot | None = None,
    ) -> None:
        from memfw.index.proxies import proxy_index_path

        self.name = name
        self.root = Path(root).expanduser()
        self.clearance = clearance
        self._vault_yaml = vault_yaml
        #: The out-of-vault index file (``memfw.index.proxies.proxy_index_path``).
        self.index_path = index_path if index_path is not None else proxy_index_path(self.root)
        self.projection_version = ""

    def available(self) -> Availability:
        if not _vault_ok(self.root, self._vault_yaml):
            return Availability.missing("no_vault")
        if not self.index_path.is_file():
            return Availability.missing("no_proxy_index")
        return Availability.ok()

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: datetime | None,
    ) -> Sequence[Candidate]:
        del budget, as_of  # one bounded SQLite read; proxies have no validity window
        from memfw.index.proxies import ProxyIndex

        hits = ProxyIndex(self.index_path).search(
            query, tenant=tenant, clearance=self.clearance, limit=_page(limit)
        )
        out: list[Candidate] = []
        for rank, hit in enumerate(hits, start=1):
            extra: dict[str, Any] = {"kind": hit.kind, "why": "lexical"}
            if hit.locator and len(hit.locator) <= 64:
                extra["locator"] = hit.locator
            out.append(
                Candidate(
                    ref=hit.ref,
                    ref_kind="attachment_segment",
                    score=float(hit.score),
                    provider=self.name,
                    rank=rank,
                    extra=extra,
                )
            )
        return out


#: The ``SegmentResolution.source`` of an attachment proxy segment.
ATTACHMENTS_SOURCE = "attachments"


class ProxySegmentResolver:
    """``attachment_segment`` refs → ``SegmentResolution``s, not memory hits.

    Registered as ``resolvers["attachment_segment"]`` (or through
    ``default_resolvers(extra={"attachment_segment": ...})``). Each ref
    ``<prx-id>:<n>`` the proxy index holds resolves to
    ``SegmentResolution(source="attachments", path=<att-id>,
    anchor=<prx-id>:<n>, title=<proxy kind>, snippet="", privacy=<effective
    MM0 level>, tenant=<bound tenant>)``; the coordinator fuses these into
    ``RecallResult.segments`` and filters them by tenant and privacy class.

    ``tenant`` is the tenant the resolver is bound to (the caller's): a row of
    any other tenant is left unresolved, the same answer as a missing one, and
    every resolution carries the bound tenant. ``None`` (no binding) passes
    each row's own tenant on for the coordinator to check. The snippet stays
    empty: the caller reads the text from the proxy file after its own
    re-checks.
    """

    def __init__(self, index_path: Path, *, tenant: str | None = None) -> None:
        if tenant is not None and not isinstance(tenant, str):
            raise ValueError("tenant must be a string")
        self.index_path = Path(index_path)
        self.tenant = tenant

    def resolve(self, refs: Sequence[str]) -> Mapping[str, SegmentResolution]:
        from memfw.ports.proxies import SEGMENT_REF_RE

        wanted = [ref for ref in refs if isinstance(ref, str) and SEGMENT_REF_RE.fullmatch(ref)]
        if not wanted or not self.index_path.is_file():
            return {}
        out: dict[str, SegmentResolution] = {}
        try:
            uri = f"file:{self.index_path}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
                for ref in wanted:
                    row = connection.execute(
                        "SELECT attachment_id, kind, privacy, tenant FROM segment_rows "
                        "WHERE ref = ?",
                        (ref,),
                    ).fetchone()
                    if row is None:
                        continue
                    if self.tenant is not None and str(row[3]) != self.tenant:
                        continue  # withheld like a missing segment
                    out[ref] = SegmentResolution(
                        source=ATTACHMENTS_SOURCE,
                        path=str(row[0]),
                        anchor=ref,
                        title=str(row[1]),
                        snippet="",
                        privacy=str(row[2]),
                        tenant=str(row[3]) if self.tenant is None else self.tenant,
                    )
        except (OSError, sqlite3.Error):
            return {}
        return out


__all__ = [
    "DEFAULT_LIFECYCLE_SOURCE",
    "NOTES_SOURCE",
    "PAGE_CAP",
    "FtsProvider",
    "HybridProvider",
    "Lifecycle",
    "MultihopProvider",
    "NotesSegmentResolver",
    "Observe",
    "Prepare",
    "ProxyProvider",
    "ProxySegmentResolver",
    "ATTACHMENTS_SOURCE",
    "VaultIdResolver",
    "default_resolvers",
    "document_meta",
    "join_lifecycle",
    "load_lifecycle",
    "meta_from_document",
    "open_question_index",
    "open_questions",
    "open_question_labels_for",
]
