"""Operator recall wiring in ``vault.yaml``: the lifecycle meta-index and the notes index.

Both keys are off by default; without them every output is what it was::

    runtime:
      recall:
        # The lifecycle meta-index (``memfw.projection.load_lifecycle``). In
        # production it lives outside the vault, at ``<base>/status/``.
        lifecycle_source: /srv/memfw/status/memory-meta-index.json
        # The built-in notes index: ``kh:<path>#<heading>`` refs (QMD notes,
        # PageIndex) resolve to its sections in ``mode=two_stage``.
        notes:
          root: /srv/notes               # the Markdown tree the index covers
          index: /srv/notes/.notes.sqlite3
          legacy_privacy: local-private  # level of notes without ``privacy``
          tenant: ""                     # the tenant the notes are bound to

``lifecycle_source``
    Unset: ``two_stage`` reads ``<vault>/status/memory-meta-index.json`` when
    it exists (as before), and ``memory_context`` ``strict`` and the
    open-question queue and labels read the vault alone (as before). Set:
    every one of them joins documents with a ``fleet_path`` tag to that file
    (a missing or unreadable one fails closed: those documents are dropped by
    the strict policy).

``notes``
    Unset: no ``kh:`` resolver; ``kh:`` refs stay unresolved (as before).
    Set: ``memfw.recall.builtin.NotesSegmentResolver`` over ``index`` and
    ``root``; its clearance is the server's (``MEMFW_MCP_CLEARANCE``), else
    ``public,shared``. Sections come back under ``notes`` in the
    ``two_stage`` payload, apart from memory hits.

A ``vault.yaml`` that exists but cannot be read or parsed fails closed
(``Runtime.recall_wiring`` raises ``bad_config``). Relative paths are
relative to the vault root; ``~`` is expanded. A
malformed runtime recall value raises ``RecallConfigError`` (``bad_lifecycle_source``,
``bad_notes``, or ``bad_config`` for a ``runtime``/``recall`` that is not a
mapping), so the call fails instead of silently running without it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from memfw.ports.fts import (
    FTS_TERM_FALLBACK_ERROR,
    FtsTermFallback,
    validate_fts_term_fallback,
)
from memfw.ports.privacy import PRIVACY_LEVELS
from memfw.projection import ProjectionError, lifecycle_source_from_config
from memfw.recall.coordinator import MAX_WAIT_SECONDS
from memfw.recall.fusion import DEFAULT_FUSION_MODE, FusionConfig

from .recall_adapters import RecallAdapterError

_NOTES_KEYS: Final = frozenset({"root", "index", "legacy_privacy", "tenant"})
_FUSION_KEYS: Final = frozenset({"mode", "memory_reserved_slots", "primary_providers"})
_MAX_PATH = 4096
#: Same numbers as ``TWO_STAGE_PROVIDER_TIMEOUT`` / ``TWO_STAGE_TOTAL_TIMEOUT``.
_DEFAULT_PROVIDER_TIMEOUT = 3.0
_DEFAULT_TOTAL_TIMEOUT = 4.0
_ADAPTER_MODES: Final = frozenset({"off", "shadow", "on"})
_SOURCE_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_MEMORY_PROVIDERS: Final = frozenset({"fts", "hybrid"})


class RecallConfigError(RecallAdapterError):
    """An operator setting that failed validation before recall started."""

    public_code: Final = "config_error"


@dataclass(frozen=True, slots=True)
class NotesWiring:
    """``runtime.recall.notes``: the notes tree and index ``kh:`` refs resolve against."""

    root: Path
    index: Path
    legacy_privacy: str = "local-private"
    tenant: str = ""


@dataclass(frozen=True, slots=True)
class RecallWiring:
    """The checked ``runtime.recall`` and top-level ``recall`` wiring keys."""

    lifecycle_source: Path | None = None
    notes: NotesWiring | None = None
    fusion: FusionConfig | None = None
    fts_term_fallback: FtsTermFallback | None = None
    #: Defaults match the hardcoded two-stage waits. Flags stay false until
    #: ``vault.yaml`` sets the key, so an absent ``runtime.recall`` is unchanged.
    provider_timeout_seconds: float = _DEFAULT_PROVIDER_TIMEOUT
    total_timeout_seconds: float = _DEFAULT_TOTAL_TIMEOUT
    source_timeouts: tuple[tuple[str, float], ...] = ()
    max_inflight: int = 1
    adapter_mode: str = "off"
    shadow_log: Path | None = None
    provider_timeout_set: bool = False
    total_timeout_set: bool = False
    max_inflight_set: bool = False
    adapter_mode_set: bool = False

    @property
    def adapters_in_primary(self) -> bool:
        """Preserve pre-mode adapters when the vault has no explicit mode."""
        return self.adapter_mode == "on" or (
            self.adapter_mode == "off" and not self.adapter_mode_set
        )

    def timeout_for(self, name: str, default: float) -> float:
        """Per-source wait, else ``memory`` for the built-in providers, else ``default``."""

        table = dict(self.source_timeouts)
        if name in table:
            return table[name]
        if name in _MEMORY_PROVIDERS and "memory" in table:
            return table["memory"]
        return default


def _finite_positive(value: Any, code: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 < value <= MAX_WAIT_SECONDS
    ):
        raise RecallConfigError(code)
    return float(value)


def _source_timeouts(raw: Any) -> tuple[tuple[str, float], ...]:
    if not isinstance(raw, Mapping):
        raise RecallConfigError("bad_source_timeouts")
    items: list[tuple[str, float]] = []
    for key, value in raw.items():
        if not isinstance(key, str) or _SOURCE_NAME.fullmatch(key) is None:
            raise RecallConfigError("bad_source_timeouts")
        items.append((key, _finite_positive(value, "bad_source_timeouts")))
    return tuple(items)


def _shadow_log(raw: Any, root: Path) -> Path:
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw or len(raw) > _MAX_PATH:
        raise RecallConfigError("bad_shadow_log")
    from .recall_shadow import validate_shadow_path

    try:
        return validate_shadow_path(Path(raw.strip()), root)
    except RecallAdapterError as exc:
        raise RecallConfigError(exc.code) from exc


def _optional_limits(recall: Mapping[str, Any], root: Path) -> dict[str, Any]:
    """Keys absent stay at the baseline defaults. Bad values fail closed."""

    out: dict[str, Any] = {}
    if "provider_timeout_seconds" in recall:
        out["provider_timeout_seconds"] = _finite_positive(
            recall["provider_timeout_seconds"], "bad_provider_timeout"
        )
        out["provider_timeout_set"] = True
    if "total_timeout_seconds" in recall:
        out["total_timeout_seconds"] = _finite_positive(
            recall["total_timeout_seconds"], "bad_total_timeout"
        )
        out["total_timeout_set"] = True
    if "source_timeouts" in recall:
        out["source_timeouts"] = _source_timeouts(recall["source_timeouts"])
    if "max_inflight" in recall:
        raw = recall["max_inflight"]
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise RecallConfigError("bad_max_inflight")
        out["max_inflight"] = raw
        out["max_inflight_set"] = True
    if "adapter_mode" in recall:
        mode = recall["adapter_mode"]
        if not isinstance(mode, str) or mode not in _ADAPTER_MODES:
            raise RecallConfigError("bad_adapter_mode")
        out["adapter_mode"] = mode
        out["adapter_mode_set"] = True
    shadow_log = recall.get("shadow_log")
    if shadow_log is not None or out.get("adapter_mode") == "shadow":
        out["shadow_log"] = _shadow_log(shadow_log, root)
    return out


def _path(value: Any, root: Path, code: str) -> Path:
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_PATH:
        raise RecallConfigError(code)
    if "\x00" in value:
        raise RecallConfigError(code)
    try:
        path = Path(value.strip()).expanduser()
    except (OSError, RuntimeError):
        raise RecallConfigError(code) from None
    return path if path.is_absolute() else Path(root) / path


def _notes(raw: Any, root: Path) -> NotesWiring | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or not set(raw) <= _NOTES_KEYS:
        raise RecallConfigError("bad_notes")
    legacy = raw.get("legacy_privacy", "local-private")
    if not isinstance(legacy, str) or legacy not in PRIVACY_LEVELS:
        raise RecallConfigError("bad_notes")
    tenant = raw.get("tenant", "")
    if not isinstance(tenant, str):
        raise RecallConfigError("bad_notes")
    return NotesWiring(
        root=_path(raw.get("root"), root, "bad_notes"),
        index=_path(raw.get("index"), root, "bad_notes"),
        legacy_privacy=str(legacy),
        tenant=tenant,
    )


def _fusion(raw: Any) -> FusionConfig | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or not set(raw) <= _FUSION_KEYS:
        raise RecallConfigError("bad_fusion")
    mode = raw.get("mode", DEFAULT_FUSION_MODE)
    if not isinstance(mode, str) or mode not in ("rrf", "fill"):
        raise RecallConfigError("bad_fusion")
    reserved = raw.get("memory_reserved_slots")
    if reserved is not None and (isinstance(reserved, bool) or not isinstance(reserved, int)):
        raise RecallConfigError("bad_fusion")
    raw_primary = raw.get("primary_providers")
    primary: tuple[str, ...] | None = None
    if raw_primary is not None:
        if (
            isinstance(raw_primary, str | bytes)
            or not isinstance(raw_primary, Sequence)
            or len(raw_primary) == 0
        ):
            raise RecallConfigError("bad_fusion")
        for item in raw_primary:
            if not isinstance(item, str):
                raise RecallConfigError("bad_fusion")
        primary = tuple(raw_primary)
    try:
        return FusionConfig(
            mode=mode,  # type: ignore[arg-type]
            memory_reserved_slots=reserved,
            primary_providers=primary,
        )
    except ValueError as exc:
        raise RecallConfigError("bad_fusion") from exc


def _fts_term_fallback(raw: Any) -> FtsTermFallback | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise RecallAdapterError("bad_fts_term_fallback", message=FTS_TERM_FALLBACK_ERROR)
    fts = raw.get("fts")
    if fts is None:
        return None
    if not isinstance(fts, Mapping):
        raise RecallAdapterError("bad_fts_term_fallback", message=FTS_TERM_FALLBACK_ERROR)
    term_fallback = fts.get("term_fallback")
    if term_fallback is None:
        return None
    try:
        return validate_fts_term_fallback(term_fallback)
    except ValueError as exc:
        raise RecallAdapterError("bad_fts_term_fallback", message=str(exc)) from exc


def parse_wiring(config: Mapping[str, Any], *, root: Path) -> RecallWiring:
    """The ``runtime.recall`` and ``recall.fts`` wiring of a parsed ``vault.yaml``."""

    term_fallback = _fts_term_fallback(config.get("recall"))
    section = config.get("runtime")
    if section is None:
        return RecallWiring(fts_term_fallback=term_fallback)
    if not isinstance(section, Mapping):
        raise RecallConfigError("bad_config")
    recall = section.get("recall")
    if recall is None:
        return RecallWiring(fts_term_fallback=term_fallback)
    if not isinstance(recall, Mapping):
        raise RecallConfigError("bad_config")
    try:
        lifecycle = lifecycle_source_from_config(config, root)
    except (ProjectionError, OSError, RuntimeError):
        raise RecallConfigError("bad_lifecycle_source") from None
    return RecallWiring(
        lifecycle_source=lifecycle,
        notes=_notes(recall.get("notes"), root),
        fusion=_fusion(recall.get("fusion")),
        fts_term_fallback=term_fallback,
        **_optional_limits(recall, root),
    )


def lint_knowledge_links(repository: Any) -> list[dict[str, str]]:
    """Read-only broken-``kh:`` review over the edges K3 already collects.

    Reason codes are stable: ``malformed_kh``, ``noncanonical_kh``,
    ``note_root_unconfigured`` and ``missing_note``. No fsck, external-edit
    registration, quarantine, index rebuild or event append is performed.
    """

    from memfw.edges import collect_edges
    from memfw.ports.refs import canonical_ref
    from memfw.recall.builtin import NotesSegmentResolver

    config = repository.read_config() if repository.config_path.exists() else {}
    notes = parse_wiring(config, root=repository.root).notes
    checked = {"cites", "promoted_from", "answered_by", "explains"}
    edges = [
        edge
        for edge in collect_edges(repository)
        if edge.relation in checked and edge.source_kind == "memory" and edge.target_kind == "note"
    ]
    resolver = None
    if notes is not None:
        resolver = NotesSegmentResolver(
            notes.root,
            notes.index,
            # Lint checks structural resolvability, not the caller's recall clearance.
            clearance=frozenset(PRIVACY_LEVELS),
            legacy_privacy_default=notes.legacy_privacy,
            tenant=notes.tenant,
        )
    candidates: set[str] = set()
    for edge in edges:
        canonical = canonical_ref(edge.target)
        if canonical is not None and canonical == edge.target and canonical.startswith("kh:"):
            candidates.add(canonical)
    resolved: Mapping[str, Any] = (
        {} if resolver is None else resolver.resolve(sorted(candidates))
    )

    issues: list[dict[str, str]] = []
    for edge in edges:
        raw = edge.target
        canonical = canonical_ref(raw)
        if canonical is None or not canonical.startswith("kh:"):
            reason = "malformed_kh"
        elif canonical != raw:
            reason = "noncanonical_kh"
        elif notes is None:
            reason = "note_root_unconfigured"
        elif canonical not in resolved:
            # One fixed code for missing files/headings, symlinks, root escapes,
            # unreadable notes and stale/missing indexes: unresolved is withheld.
            reason = "missing_note"
        else:
            continue
        issues.append({"reason": reason, "memory_id": edge.source, "kh": raw})
    return issues


__all__ = ["NotesWiring", "RecallWiring", "lint_knowledge_links", "parse_wiring"]
