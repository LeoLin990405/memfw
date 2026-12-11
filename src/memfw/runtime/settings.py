"""Interface settings from arguments or the environment (moved from the MCP server, A3b).

``resolve_settings`` is what ``memfw.mcp`` used to do in ``Gateway.__init__``:
an explicit argument wins, otherwise the ``MEMFW_*`` variable is read.
``build_runtime`` takes the result.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from memfw import __version__
from memfw.core.ops_config import resolve_actor
from memfw.notes.cjk_scoring import (
    CjkShortScoring,
    env_cjk_short_scoring,
    env_max_sections,
    validate_cjk_short_scoring,
    validate_max_sections,
)
from memfw.ports.fts import (
    FTS_TERM_FALLBACK_ENV,
    FtsTermFallback,
    validate_fts_term_fallback,
)
from memfw.ports.privacy import parse_clearance

from .usage import env_switch

#: Privacy clearance of the MCP server (MM0): comma separated levels.
CLEARANCE_ENV = "MEMFW_MCP_CLEARANCE"
RELEASE_VERSION = __version__


@dataclass(frozen=True, slots=True)
class CallerScope:
    """Tenant, source allowlist, and privacy clearance for one caller."""

    tenant: str
    allowed_sources: tuple[str, ...]
    clearance: frozenset[str] | None


def resolve_caller_scope(
    *,
    tenant: str | None = None,
    allowed_sources: tuple[str, ...] | None = None,
    clearance: str | frozenset[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> CallerScope:
    """Resolve caller visibility without loading unrelated runtime settings."""
    env = os.environ if environ is None else environ
    if tenant is None:
        tenant = env.get("MEMFW_TENANT", "")
    if allowed_sources is None:
        configured_sources = env.get("MEMFW_ALLOWED_SOURCES", "")
        allowed_sources = tuple(
            item.strip() for item in configured_sources.split(",") if item.strip()
        )
    if clearance is None:
        clearance = env.get(CLEARANCE_ENV)
    resolved_clearance = (
        clearance if isinstance(clearance, frozenset) else parse_clearance(clearance)
    )
    return CallerScope(tenant, allowed_sources, resolved_clearance)


@dataclass(frozen=True, slots=True)
class RuntimeSettings:
    """What one interface instance runs with."""

    app: str
    tenant: str
    entity_enabled: bool
    allowed_sources: tuple[str, ...]
    #: An embedding provider, or None (no vectors: hybrid falls back to FTS).
    embedder: Any
    #: ``MEMFW_USAGE_SIGNAL`` (C5), or None: ``vault.yaml`` ``runtime.usage.enabled`` decides.
    usage_signal: bool | None = None
    #: ``MEMFW_RECORD_ACCESS`` (C6), or None: ``runtime.search.record_access`` decides.
    record_access: bool | None = None
    #: Privacy levels the interface may return; None filters nothing (MM0).
    clearance: frozenset[str] | None = None
    #: ``MEMFW_EMBEDDING_ALLOW_REMOTE``, or None: ``runtime.embedding.allow_remote`` decides.
    embedding_allow_remote: bool | None = None
    #: ``MEMFW_RECALL_FTS_TERM_FALLBACK`` (A2.19), or None: ``vault.yaml`` decides.
    fts_term_fallback: FtsTermFallback | None = None
    #: ``MEMFW_ACTOR`` (K3 P0-5), or None when unset/blank (zero personal default).
    actor: str | None = None
    #: ``MEMFW_WORKING_GRAPH`` (L3b), or None: ``vault.yaml`` ``runtime.working.enabled`` decides.
    working_graph: bool | None = None
    #: ``MEMFW_SEARCH_CJK_SHORT_SCORING``, or None: ``vault.yaml``
    #: ``search.fts.cjk_short_scoring`` decides (default ``off``).
    cjk_short_scoring: CjkShortScoring | None = None
    #: ``MEMFW_SEARCH_CJK_SHORT_SCORING_MAX_SECTIONS``, or None: ``vault.yaml``
    #: ``search.fts.cjk_short_scoring_max_sections`` decides (default 10,000).
    cjk_short_scoring_max_sections: int | None = None


def embedder_from_env(
    environ: Mapping[str, str], *, switch: str = "MEMFW_CATALOG_EMBEDDER_HYBRID"
) -> Any:
    """Delegate to the notes-layer embedder configuration for one projection view."""

    from memfw.notes.index import embedder_from_env as notes_embedder_from_env

    return notes_embedder_from_env(environ, switch=switch)


def resolve_settings(
    *,
    embedder: Any = None,
    tenant: str | None = None,
    entity_enabled: bool | None = None,
    allowed_sources: tuple[str, ...] | None = None,
    app: str | None = None,
    usage_signal: bool | None = None,
    record_access: bool | None = None,
    environ: Mapping[str, str] | None = None,
    clearance: str | frozenset[str] | None = None,
    embedding_allow_remote: bool | None = None,
    fts_term_fallback: str | None = None,
    actor: str | None = None,
    working_graph: bool | None = None,
    cjk_short_scoring: str | None = None,
    cjk_short_scoring_max_sections: int | None = None,
) -> RuntimeSettings:
    """Explicit values, else ``MEMFW_APP``, ``MEMFW_TENANT``, ``MEMFW_ENTITY_ENABLED``,
    ``MEMFW_ALLOWED_SOURCES`` (comma separated), ``MEMFW_EMBEDDING_*``,
    ``MEMFW_USAGE_SIGNAL`` and ``MEMFW_RECORD_ACCESS`` (booleans; unset or empty
    leaves the choice to ``vault.yaml``, see ``memfw.runtime.usage``) and
    ``MEMFW_MCP_CLEARANCE`` (comma separated privacy levels; unset filters
    nothing, a malformed value narrows to ``public``) and
    ``MEMFW_EMBEDDING_ALLOW_REMOTE`` (a boolean; unset leaves it to
    ``vault.yaml`` ``runtime.embedding.allow_remote``, default off)."""

    env = os.environ if environ is None else environ
    resolved_app = (app if app is not None else env.get("MEMFW_APP", "")).strip()
    resolved_entity = (
        entity_enabled
        if entity_enabled is not None
        else env.get("MEMFW_ENTITY_ENABLED", "").lower() in {"1", "true", "yes"}
    )
    scope = resolve_caller_scope(
        tenant=tenant, allowed_sources=allowed_sources, clearance=clearance, environ=env
    )
    if embedder is None:
        embedder = embedder_from_env(env)
    if usage_signal is None:
        usage_signal = env_switch(env, "MEMFW_USAGE_SIGNAL")
    if record_access is None:
        record_access = env_switch(env, "MEMFW_RECORD_ACCESS")
    if embedding_allow_remote is None:
        embedding_allow_remote = env_switch(env, "MEMFW_EMBEDDING_ALLOW_REMOTE")
    if working_graph is None:
        working_graph = env_switch(env, "MEMFW_WORKING_GRAPH")
    resolved_term_fallback: FtsTermFallback | None
    if fts_term_fallback is not None:
        resolved_term_fallback = validate_fts_term_fallback(fts_term_fallback)
    else:
        raw_fallback = env.get(FTS_TERM_FALLBACK_ENV)
        resolved_term_fallback = (
            validate_fts_term_fallback(raw_fallback)
            if raw_fallback is not None and raw_fallback != ""
            else None
        )
    resolved_cjk_short_scoring: CjkShortScoring | None = (
        validate_cjk_short_scoring(cjk_short_scoring)
        if cjk_short_scoring is not None
        else env_cjk_short_scoring(env)
    )
    resolved_max_sections: int | None = (
        validate_max_sections(cjk_short_scoring_max_sections)
        if cjk_short_scoring_max_sections is not None
        else env_max_sections(env)
    )
    resolved_actor = resolve_actor(actor, environ=env)
    return RuntimeSettings(
        app=resolved_app,
        tenant=scope.tenant,
        entity_enabled=resolved_entity,
        allowed_sources=scope.allowed_sources,
        embedder=embedder,
        usage_signal=usage_signal,
        record_access=record_access,
        clearance=scope.clearance,
        embedding_allow_remote=embedding_allow_remote,
        fts_term_fallback=resolved_term_fallback,
        actor=resolved_actor,
        working_graph=working_graph,
        cjk_short_scoring=resolved_cjk_short_scoring,
        cjk_short_scoring_max_sections=resolved_max_sections,
    )


def history_refresh_seconds(environ: Mapping[str, str] | None = None) -> float:
    """``MEMFW_HISTORY_REFRESH_SECONDS`` (default 30; empty means 0)."""

    env = os.environ if environ is None else environ
    return float(env.get("MEMFW_HISTORY_REFRESH_SECONDS", "30") or 0)


__all__ = [
    "CallerScope",
    "RuntimeSettings",
    "embedder_from_env",
    "history_refresh_seconds",
    "resolve_caller_scope",
    "resolve_settings",
]
