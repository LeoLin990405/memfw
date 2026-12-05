"""``memory_used`` (C5): a usage signal, off unless the vault or environment enables it."""

from __future__ import annotations

from typing import Any

from memfw.mcp.base import GatewayBase
from memfw.mcp.schema import MEMORY_USED_TOOL, TOOLS
from memfw.runtime.usage import RuntimeOptions
from memfw.runtime.vault_yaml import VaultYamlSnapshot


class UsageTools(GatewayBase):
    """``memory_used`` and the tool list it may extend."""

    def usage_enabled(self) -> bool:
        """``memory_used`` is listed and callable (the Runtime decides, default off)."""

        return self.runtime.usage_enabled()

    def tools(self) -> list[dict[str, Any]]:
        """``tools/list``: exactly ``TOOLS`` unless the usage signal is enabled."""

        return self._tools_with_options(self.runtime.options())

    def _tools_with_options(self, options: RuntimeOptions) -> list[dict[str, Any]]:
        if not options.usage_enabled:
            return TOOLS
        return [*TOOLS, MEMORY_USED_TOOL]

    def memory_used(
        self, ids: object, session_ref: object, *, vault_yaml: VaultYamlSnapshot | None = None,
    ) -> dict[str, Any]:
        """Record one signal (the Runtime checks and filters the ids); ``{"ok": true}``."""

        return self.runtime.memory_used(
            ids, session_ref, app=self._effective_caller_app(), vault_yaml=vault_yaml,
        )
