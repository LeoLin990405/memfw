"""State every MCP tool group shares: the vault root, tenant, sources and Runtime."""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from memfw.mcp.profiles import ToolsetSelection, resolve_toolset_selection
from memfw.ports.privacy import REMOTE_CLEARANCE
from memfw.ports.working import WorkingRequestError
from memfw.runtime import build_runtime, history_refresh_seconds, resolve_settings
from memfw.runtime.vault_yaml import VaultYamlReadError, VaultYamlSnapshot, read_vault_yaml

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
        vault_yaml: VaultYamlSnapshot | None = None,
        tool_profile: str | None = None,
        toolsets: str | Sequence[str] | None = None,
    ) -> None:
        self.root = Path(root).expanduser()
        self._toolset_selection: ToolsetSelection = resolve_toolset_selection(
            profile=tool_profile,
            toolsets=toolsets,
        )
        from memfw.runtime.fleet_compat import (
            fleet_compat_override,
            load_compat_app_aliases,
            parse_compat_clearance,
            resolve_compat_startup_app,
        )
        from memfw.runtime.notes_gateway_loader import (
            NotesGatewayState,
            load_notes_gateway_from_vault,
        )

        override = fleet_compat_override(fleet_compat)
        if vault_yaml is None:
            vault_yaml = VaultYamlSnapshot() if override is False else read_vault_yaml(self.root)
        self._fleet_compat = override if override is not None else (
            vault_yaml.mcp.get("fleet_compat") is True
        )
        self._fleet_startup_config_error = override is None and bool(vault_yaml.error_code)
        self._compat_app_aliases = None
        self._notes_gateway = notes_gateway
        self._notes_gateway_config = vault_yaml.mcp.get("notes_gateway")
        self._notes_gateway_state: NotesGatewayState | None = None
        self._notes_gateway_owned = False
        self._locked_caller_app = ""
        self._initialize_seen = False
        self._operator_init_rejected = False
        effective_clearance: str | frozenset[str] | None = clearance
        effective_app: str | None = app
        compat_clearance = REMOTE_CLEARANCE
        if self._fleet_compat:
            self._compat_app_aliases = load_compat_app_aliases(self.root, snapshot=vault_yaml)
            effective_app = resolve_compat_startup_app(
                app, self.root, aliases=self._compat_app_aliases,
            )
            raw_clearance = (
                clearance if clearance is not None else os.environ.get("MEMFW_MCP_CLEARANCE")
            )
            parsed_compat = parse_compat_clearance(raw_clearance)
            if parsed_compat is not None:
                compat_clearance = parsed_compat
            effective_clearance = compat_clearance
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
            working_graph=settings.working_graph,
            cjk_short_scoring=settings.cjk_short_scoring,
            cjk_short_scoring_max_sections=settings.cjk_short_scoring_max_sections,
        )
        if vault_yaml.generation is not None:
            self.runtime.vault_yaml_snapshot(self.root, startup_snapshot=vault_yaml)
        if self._fleet_compat:
            if vault_yaml.config is not None:
                try:
                    self.runtime.fleet_recall_wiring(
                        self.runtime.open_repository(), startup_snapshot=vault_yaml,
                    )
                except (OSError, ValueError, VaultYamlReadError):
                    # Invalid or replaced wiring is handled by the recall response.
                    pass
            if notes_gateway is None:
                gw_state = load_notes_gateway_from_vault(
                    self.root, active_clearance=compat_clearance, snapshot=vault_yaml,
                )
                self._notes_gateway_state = gw_state
                if gw_state.status == "ready":
                    self._notes_gateway = gw_state.gateway
                    self._notes_gateway_owned = True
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
    def _is_fleet_app_unpinned(self) -> bool:
        """True in fleet compat mode when no server-side app identity is pinned."""

        return bool(getattr(self, "_fleet_compat", False)) and not bool(self.app)

    def _working_caller_app(self) -> str:
        """Return server-pinned caller app for working graph; fail closed if unpinned in fleet."""

        if self._is_fleet_app_unpinned():
            raise WorkingRequestError("app_unpinned")
        return self.app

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
