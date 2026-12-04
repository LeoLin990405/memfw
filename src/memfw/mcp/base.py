"""State every MCP tool group shares: the vault root, tenant, sources and Runtime."""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from memfw.ports.privacy import REMOTE_CLEARANCE
from memfw.runtime import build_runtime, history_refresh_seconds, resolve_settings

__all__ = ["GatewayBase"]


class GatewayBase:
    """The bound vault and caller; ``memfw.mcp.server.Gateway`` composes the tool groups.

    Settings (explicit arguments, else ``MEMFW_*``) are resolved by the
    runtime (``memfw.runtime.resolve_settings``); ``tenant``,
    ``allowed_sources``, ``embedder`` and ``entity_enabled`` are read-only
    views of ``self.runtime``'s values. Every capability, the vault opener
    included, comes from ``self.runtime``.
    """

    def __init__(
        self,
        root: Path | str,
        *,
        embedder: Any = None,
        tenant: str | None = None,
        entity_enabled: bool | None = None,
        allowed_sources: tuple[str, ...] | None = None,
        app: str | None = None,
        clearance: str | frozenset[str] | None = None,
        fleet_compat: bool | None = None,
        notes_gateway: Any = None,
    ) -> None:
        self.root = Path(root).expanduser()
        from memfw.runtime.fleet_compat import (
            parse_compat_clearance,
            resolve_compat_startup_app,
            resolve_fleet_compat,
        )
        from memfw.runtime.notes_gateway_loader import (
            NotesGatewayState,
            load_notes_gateway_from_vault,
        )

        self._fleet_compat = resolve_fleet_compat(fleet_compat, self.root)
        self._notes_gateway = notes_gateway
        self._notes_gateway_state: NotesGatewayState | None = None
        self._notes_gateway_owned = False
        self._locked_caller_app = ""
        self._initialize_seen = False
        self._operator_init_rejected = False
        effective_clearance: str | frozenset[str] | None = clearance
        effective_app: str | None = app
        if self._fleet_compat:
            effective_app = resolve_compat_startup_app(app, self.root)
            raw_clearance = (
                clearance if clearance is not None else os.environ.get("MEMFW_MCP_CLEARANCE")
            )
            parsed_compat = parse_compat_clearance(raw_clearance)
            effective_clearance = REMOTE_CLEARANCE if parsed_compat is None else parsed_compat
            if notes_gateway is None:
                gw_state = load_notes_gateway_from_vault(
                    self.root,
                    active_clearance=effective_clearance,
                )
                self._notes_gateway_state = gw_state
                if gw_state.status == "ready":
                    self._notes_gateway = gw_state.gateway
                    self._notes_gateway_owned = True
        settings = resolve_settings(
            embedder=embedder,
            tenant=tenant,
            entity_enabled=entity_enabled,
            allowed_sources=allowed_sources,
            app=effective_app,
            clearance=effective_clearance,
        )
        self.app = settings.app
        # The composition root owns the recall wiring and the index check: one
        # Runtime per Gateway, one InflightRegistry per Runtime. Every
        # ``mode=two_stage`` call shares it, so a hung provider holds at most
        # ``max_inflight`` worker threads per Runtime, not one per call.
        self.runtime = build_runtime(
            self.root,
            tenant=settings.tenant,
            allowed_sources=settings.allowed_sources,
            embedder=settings.embedder,
            entity_enabled=settings.entity_enabled,
            usage_signal=settings.usage_signal,
            record_access=settings.record_access,
            clearance=settings.clearance,
            embedding_allow_remote=settings.embedding_allow_remote,
            source_app=settings.app or None,
            fts_term_fallback=settings.fts_term_fallback,
        )
        if self._fleet_compat:
            try:
                self.runtime.fleet_recall_wiring(self.runtime.open_repository())
            except (OSError, ValueError):
                # Report invalid wiring through the recall response. Other tools can start.
                pass
        self.dream_clock: Callable[[], datetime] = lambda: datetime.now(UTC)
        self._last_staged: float | None = None
        self.history_refresh_seconds = history_refresh_seconds()

    def close_notes_gateway(self) -> None:
        """Close the notes gateway constructed from ``vault.yaml``, if any."""

        from memfw.runtime.notes_gateway_loader import close_notes_gateway

        state = self._notes_gateway_state
        if self._notes_gateway_owned and state is not None:
            self._notes_gateway_owned = False
            close_notes_gateway(state.close)

    def _effective_caller_app(self) -> str:
        """Return effective caller app, honoring compat-locked ``clientInfo.name``."""

        if not getattr(self, "_fleet_compat", False):
            return self.app
        if getattr(self, "_operator_init_rejected", False):
            raise ValueError("'operator' is reserved; caller identity rejected")
        if self.app:
            return self.app
        return str(getattr(self, "_locked_caller_app", "") or "")

    # Read-only views of the Runtime's settings: one source of truth.

    @property
    def tenant(self) -> str:
        return self.runtime.tenant

    @property
    def allowed_sources(self) -> tuple[str, ...]:
        return self.runtime.allowed_sources

    @property
    def embedder(self) -> Any:
        return self.runtime.embedder

    @property
    def entity_enabled(self) -> bool:
        return self.runtime.entity_enabled

    def _repo(self) -> Any:
        """Open an existing vault (``Runtime.open_repository``): never init one.

        Opened per call from the configured root, so a symlinked or relative
        root is followed per call.
        """
        return self.runtime.open_repository()

    def _legacy__visible(self, document: Any) -> bool:
        """In the bound tenant and, when ``MEMFW_ALLOWED_SOURCES`` is set, an allowed source."""

        return self.runtime.visible(document)

    _visible = _legacy__visible
