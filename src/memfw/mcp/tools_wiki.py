"""``wiki_list`` / ``wiki_search`` / ``wiki_get``: read-only, listed only with ``mcp.wiki: true``.

With the switch off (the default) ``tools/list`` and every handler are exactly
what they were. The Runtime does the work (``Runtime.wiki_*``): it reads only
approved entries and checks tenant, privacy clearance and the source memory
(fail closed). This module imports no wiki code; ``memfw.mcp`` reaches the wiki
only through the Runtime.
"""

from __future__ import annotations

from typing import Any

from memfw.mcp.base import GatewayBase
from memfw.runtime.vault_yaml import VaultYamlSnapshot

WIKI_TOOL_NAMES: tuple[str, ...] = ("wiki_list", "wiki_search", "wiki_get")

WIKI_TOOLS: list[dict[str, Any]] = [
    {
        "name": "wiki_list",
        "description": (
            "List approved LLM Wiki pages (derived, cited extracts of memories). Read-only. "
            "Filtered by tenant and privacy clearance; a page whose source memory changed or "
            "is withheld is not listed. Each row names its source memory, which stays the "
            "authority."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
        },
    },
    {
        "name": "wiki_search",
        "description": (
            "Search approved LLM Wiki pages by title and text. Read-only. Same tenant, "
            "privacy and source checks as wiki_list."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "wiki_get",
        "description": (
            "Read one approved LLM Wiki page by id. A missing page and a withheld page both "
            "read as not found."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
    },
]


def _int_argument(args: dict[str, Any], key: str, default: int) -> int:
    value = args.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{key} must be an integer")
    return value


class WikiTools(GatewayBase):
    """The three read-only wiki tools and the switch that lists them."""

    def wiki_tools_enabled(self, *, vault_yaml: VaultYamlSnapshot | None = None) -> bool:
        return self.runtime.wiki_tools_enabled(vault_yaml=vault_yaml)

    def wiki_handlers(self, *, vault_yaml: VaultYamlSnapshot | None = None) -> dict[str, Any]:
        runtime = self.runtime
        return {
            "wiki_list": lambda args: runtime.wiki_list(
                _int_argument(args, "limit", 20),
                _int_argument(args, "offset", 0),
                vault_yaml=vault_yaml,
            ),
            "wiki_search": lambda args: runtime.wiki_search(
                str(args.get("query") or ""),
                _int_argument(args, "limit", 10),
                vault_yaml=vault_yaml,
            ),
            "wiki_get": lambda args: runtime.wiki_get(
                str(args.get("id") or ""), vault_yaml=vault_yaml
            ),
        }


__all__ = ["WIKI_TOOLS", "WIKI_TOOL_NAMES", "WikiTools"]
