"""MCP tool mixin for ``working_update`` and ``working_read`` (L3b, opt-in)."""

from __future__ import annotations

from typing import Any

from memfw.mcp.base import GatewayBase
from memfw.ports.working import WorkingRequestError

__all__ = ["WorkingTools"]


class WorkingTools(GatewayBase):
    """``working_update`` and ``working_read`` (registered only when enabled)."""

    def working_enabled(self) -> bool:
        """Whether the session working graph is enabled (default off)."""

        return self.runtime.working_enabled()

    def working_update_call(self, args: dict[str, Any]) -> dict[str, Any]:
        """Validate ``app`` exclusion and delegate ``working_update`` to Runtime."""

        if "app" in args:
            raise WorkingRequestError("app_not_accepted")
        return self.runtime.working_update(
            session_ref=args.get("session_ref"),
            ops=args.get("ops"),
            app=self._effective_caller_app(),
        )

    def working_read_call(self, args: dict[str, Any]) -> dict[str, Any]:
        """Validate ``app`` exclusion and delegate ``working_read`` to Runtime."""

        if "app" in args:
            raise WorkingRequestError("app_not_accepted")
        include_removed = args["include_removed"] if "include_removed" in args else False
        return self.runtime.working_read(
            session_ref=args.get("session_ref"),
            include_removed=include_removed,
            app=self._effective_caller_app(),
        )
