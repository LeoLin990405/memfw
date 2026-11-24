"""Thin L5 MCP adapter for Fleet-memory compatibility (``mcp-fleet-compat-v1``, S4).

Off by default. Delegates all tool execution, privacy clearance enforcement,
caller-app locking, path-traversal/symlink guards, retrieval health, and
non-authoritative candidate staging to
:class:`memfw.runtime.fleet_compat.FleetCompatEngine`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from memfw.mcp.base import GatewayBase
from memfw.mcp.protocol import _client_message
from memfw.runtime.fleet_compat import (
    FLEET_COMPAT_ENV,
    SESSION_ID_ENV,
    FleetCompatEngine,
    compat_clearance_is_valid,
    parse_compat_clearance,
    resolve_fleet_compat,
    validate_compat_app_name,
)

__all__ = [
    "FLEET_COMPAT_ENV",
    "SESSION_ID_ENV",
    "FleetCompatTools",
    "compat_clearance_is_valid",
    "parse_compat_clearance",
    "resolve_fleet_compat",
    "validate_compat_app_name",
]


class FleetCompatTools(GatewayBase):
    """Fleet-memory compatibility tools mixed into ``memfw.mcp.server.Gateway``."""

    _compat_engine: FleetCompatEngine | None = None

    def _engine(self) -> FleetCompatEngine:
        engine = self._compat_engine
        if engine is None:
            engine = FleetCompatEngine(self, client_message=_client_message)
            self._compat_engine = engine
        return engine

    def fleet_compat_enabled(self) -> bool:
        """Whether Fleet compatibility mode is active on this gateway."""

        return bool(getattr(self, "_fleet_compat", False))

    def compat_initialize(self, params: Mapping[str, Any]) -> None:
        """Lock ``caller_app`` on first ``initialize`` when server ``app`` is unset."""

        self._engine().compat_initialize(params)

    def effective_caller_app(self) -> str:
        """Return the effective caller app (configured ``app`` or locked client name)."""

        return self._engine().effective_caller_app()

    def compat_handlers(self) -> dict[str, Callable[[dict[str, Any]], Any]]:
        """Return handlers for all 16 Fleet tools plus the 4 plural conversation tools."""

        return self._engine().handlers()
