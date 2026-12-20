"""Opt-in MCP toolset profiles (``--profile lean`` / ``--toolsets``).

Default behavior when neither ``profile`` nor ``toolsets`` is set (and
``MEMFW_MCP_PROFILE`` / ``MEMFW_MCP_TOOLSETS`` are unset) is completely
unfiltered so ``tools/list`` and ``tools/call`` remain byte-identical to
baseline ``memfw-mcp``.

Enabling ``lean`` exposes a 6-tool high-signal surface (dramatically shrinking
JSON schema token overhead in agent system prompts), while ``--toolsets``
composes explicit named groups. Calling a tool disabled by the active filter
fails closed with ``tool_not_enabled``.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Final

VALID_PROFILES: Final[tuple[str, ...]] = ("full", "lean")

#: Named toolset groups usable with ``--toolsets`` / ``MEMFW_MCP_TOOLSETS``.
TOOLSET_GROUPS: Final[dict[str, tuple[str, ...]]] = {
    "core": (
        "memory_search",
        "recall",
        "memory_context",
        "memory_get",
        "memory_remember",
        "conversations_handoff",
        "conversation_handoff",
    ),
    "memory": (
        "memory_search",
        "memory_explore",
        "memory_get",
        "memory_remember",
        "memory_propose",
        "memory_related",
        "memory_context",
        "memory_status",
        "memory_used",
        "memory_cited_by",
        "card_read",
        "recall",
    ),
    "conversations": (
        "conversations_search",
        "conversations_list",
        "conversations_get",
        "conversations_handoff",
        "conversation_search",
        "conversation_list",
        "conversation_get",
        "conversation_handoff",
    ),
    "history": (
        "history_list",
        "history_search",
        "history_read",
    ),
    "dream": (
        "dream_run",
        "dream_list",
    ),
    "notes": (
        "notes_search",
        "notes_explore",
    ),
    "wiki": (
        "wiki_list",
        "wiki_search",
        "wiki_get",
    ),
    "attachments": (
        "attachment_search",
        "attachment_get",
    ),
    "working": (
        "working_update",
        "working_read",
    ),
    "ops": (
        "memory_status",
        "candidates_stats",
        "okf_propose",
        "okf_status",
    ),
}

#: Six-tool lean profile for native mode (``fleet_compat=False``).
LEAN_NATIVE_TOOLS: Final[tuple[str, ...]] = (
    "memory_search",
    "memory_context",
    "memory_get",
    "memory_remember",
    "conversations_handoff",
    "memory_status",
)

#: Six-tool lean profile for Fleet compatibility mode (``fleet_compat=True``).
LEAN_FLEET_TOOLS: Final[tuple[str, ...]] = (
    "recall",
    "memory_context",
    "memory_get",
    "memory_remember",
    "conversation_handoff",
    "notes_search",
)


@dataclass(frozen=True, slots=True)
class ToolsetSelection:
    """Resolved MCP toolset filter configuration."""

    profile: str | None = None
    toolsets: tuple[str, ...] = ()

    @property
    def is_unfiltered(self) -> bool:
        """True when no profile/toolset restriction is active (baseline behavior)."""

        return (self.profile is None or self.profile == "full") and not self.toolsets

    def allowed_names(self, *, fleet_compat: bool) -> frozenset[str] | None:
        """Return the set of enabled tool names, or ``None`` if unfiltered."""

        if self.is_unfiltered:
            return None
        allowed: set[str] = set()
        if self.profile == "lean":
            allowed.update(LEAN_FLEET_TOOLS if fleet_compat else LEAN_NATIVE_TOOLS)
        for group in self.toolsets:
            allowed.update(TOOLSET_GROUPS[group])
        return frozenset(allowed)

    def allows(self, tool_name: str, *, fleet_compat: bool) -> bool:
        """Return True if ``tool_name`` is permitted by this selection."""

        allowed = self.allowed_names(fleet_compat=fleet_compat)
        return allowed is None or tool_name in allowed

    def filter_tools(
        self, tools: Sequence[dict[str, Any]], *, fleet_compat: bool
    ) -> list[dict[str, Any]]:
        """Filter ``tools/list`` entries without mutating any tool schema dict."""

        allowed = self.allowed_names(fleet_compat=fleet_compat)
        if allowed is None:
            return list(tools)
        return [
            tool
            for tool in tools
            if isinstance(tool, dict) and str(tool.get("name") or "") in allowed
        ]


def parse_toolsets(raw: str | Iterable[str] | None) -> tuple[str, ...]:
    """Parse and validate toolset names; fail closed on any unknown or empty item."""

    if raw is None:
        return ()
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            raise ValueError(
                "toolsets must name at least one group "
                f"(known: {', '.join(sorted(TOOLSET_GROUPS))})"
            )
        parts = [part.strip().lower() for part in stripped.split(",")]
    else:
        parts = [str(part).strip().lower() for part in raw]
        if not parts:
            return ()

    seen: list[str] = []
    unknown: list[str] = []
    for name in parts:
        if not name:
            raise ValueError(
                "toolsets contains an empty entry "
                f"(known: {', '.join(sorted(TOOLSET_GROUPS))})"
            )
        if name not in TOOLSET_GROUPS:
            unknown.append(name)
        elif name not in seen:
            seen.append(name)

    if unknown:
        raise ValueError(
            f"unknown MCP toolset: {', '.join(unknown)} "
            f"(known: {', '.join(sorted(TOOLSET_GROUPS))})"
        )
    return tuple(seen)


def resolve_toolset_selection(
    *,
    profile: str | None = None,
    toolsets: str | Sequence[str] | None = None,
    env: dict[str, str] | os._Environ[str] | None = None,
) -> ToolsetSelection:
    """Resolve explicit args + env vars into a validated :class:`ToolsetSelection`.

    Explicit arguments win over ``MEMFW_MCP_PROFILE`` / ``MEMFW_MCP_TOOLSETS``.
    Unset/blank environment variables are ignored; any invalid profile or
    toolset raises ``ValueError`` (fail-closed).
    """

    source_env = os.environ if env is None else env

    resolved_profile: str | None = profile
    if resolved_profile is None:
        env_profile = source_env.get("MEMFW_MCP_PROFILE")
        if env_profile is not None and env_profile.strip():
            resolved_profile = env_profile.strip().lower()
    else:
        resolved_profile = resolved_profile.strip().lower()
        if not resolved_profile:
            raise ValueError(
                f"unknown MCP profile: '' (expected: {', '.join(VALID_PROFILES)})"
            )

    if resolved_profile is not None and resolved_profile not in VALID_PROFILES:
        raise ValueError(
            f"unknown MCP profile: {resolved_profile!r} "
            f"(expected: {', '.join(VALID_PROFILES)})"
        )

    resolved_toolsets: tuple[str, ...]
    if toolsets is not None:
        resolved_toolsets = parse_toolsets(toolsets)
    else:
        env_toolsets = source_env.get("MEMFW_MCP_TOOLSETS")
        if env_toolsets is not None and env_toolsets.strip():
            resolved_toolsets = parse_toolsets(env_toolsets)
        else:
            resolved_toolsets = ()

    return ToolsetSelection(profile=resolved_profile, toolsets=resolved_toolsets)


__all__ = [
    "LEAN_FLEET_TOOLS",
    "LEAN_NATIVE_TOOLS",
    "TOOLSET_GROUPS",
    "VALID_PROFILES",
    "ToolsetSelection",
    "parse_toolsets",
    "resolve_toolset_selection",
]
