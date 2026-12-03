"""Load and validate bundled or explicitly supplied capability declarations."""

from __future__ import annotations

import os
import re
import stat
from importlib.resources import files
from pathlib import Path
from typing import Any

import yaml

SCHEMA = "memfw-agent-capabilities/1"
BUILTIN_AGENTS = ("claude-code", "codex", "gemini-cli")
EVENT_COMMANDS = {
    "session_start": "session-start",
    "pre_compact": "closing",
    "session_end": "ingest-conversation",
}
RESOURCES = files("memfw_adapter_agent_native")
_MAX_DECLARATION_BYTES = 65_536
_AGENT = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")


class DeclarationError(ValueError):
    """The message is a fixed diagnostic code, safe to print."""


def _app_name(value: object) -> bool:
    return (
        isinstance(value, str)
        and value != "operator"
        and ".." not in value
        and _AGENT.fullmatch(value) is not None
    )


class _DeclarationLoader(yaml.SafeLoader):
    """YAML safe loader with unique string mapping keys and exact boolean values."""


def _mapping(loader: yaml.SafeLoader, node: yaml.nodes.MappingNode) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        if not isinstance(key, str) or key in result:
            raise DeclarationError("invalid_declaration")
        result[key] = loader.construct_object(value_node)
    return result


_BOOL_TAG = "tag:yaml.org,2002:bool"
_DeclarationLoader.yaml_implicit_resolvers = {
    prefix: [rule for rule in rules if rule[0] != _BOOL_TAG]
    for prefix, rules in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_DeclarationLoader.add_implicit_resolver(_BOOL_TAG, re.compile(r"^(true|false)$"), ["t", "f"])
_DeclarationLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _fields(value: object, required: set[str], optional: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DeclarationError("invalid_declaration")
    if value.keys() - required - (optional or set()):
        raise DeclarationError("unknown_field")
    if required - value.keys():
        raise DeclarationError("invalid_declaration")
    return value


def _nonblank(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _tri(value: object) -> None:
    if not isinstance(value, bool) and value != "unknown":
        raise DeclarationError("invalid_declaration")


def _string_list(value: object) -> None:
    if not isinstance(value, list) or not all(_nonblank(item) for item in value):
        raise DeclarationError("invalid_declaration")


def _nullable_name(value: object) -> None:
    if value is not None and not _nonblank(value):
        raise DeclarationError("invalid_declaration")


def _validate(data: object, agent: str) -> dict[str, Any]:
    declaration = _fields(
        data, {"schema", "agent", "verified", "source", "level", "capabilities"}, {"verify_note"}
    )
    if (
        declaration["schema"] != SCHEMA
        or declaration["agent"] != agent
        or not isinstance(declaration["verified"], bool)
        or not _nonblank(declaration["source"])
        or declaration["level"] not in ("L1", "L2", "L3")
    ):
        raise DeclarationError("invalid_declaration")
    if not declaration["verified"] and not _nonblank(declaration.get("verify_note")):
        raise DeclarationError("missing_verify_note")
    if "verify_note" in declaration and not isinstance(declaration["verify_note"], str):
        raise DeclarationError("invalid_declaration")

    caps = _fields(
        declaration["capabilities"], {"instruction_files", "subagents", "hooks", "skills"}
    )
    instructions = _fields(caps["instruction_files"], {"supported", "files"})
    subagents = _fields(caps["subagents"], {"supported"})
    hooks = _fields(caps["hooks"], {"supported", "config_format", "events"})
    skills = _fields(caps["skills"], {"supported", "dirs", "format"})
    for capability in (instructions, subagents, hooks, skills):
        _tri(capability["supported"])
    _string_list(instructions["files"])
    _string_list(skills["dirs"])
    _nullable_name(hooks["config_format"])
    _nullable_name(skills["format"])

    events = _fields(hooks["events"], set(), set(EVENT_COMMANDS))
    for event in events.values():
        details = _fields(event, {"name", "stdout_injects_context"})
        _nullable_name(details["name"])
        _tri(details["stdout_injects_context"])

    start = events.get("session_start", {})
    level = "L1"
    if hooks["supported"] is True and start.get("stdout_injects_context") is True:
        level = "L3"
    elif subagents["supported"] is True:
        level = "L2"
    if declaration["level"] != level:
        raise DeclarationError("level_mismatch")
    return declaration


def _parse(raw: bytes, agent: str) -> dict[str, Any]:
    if len(raw) > _MAX_DECLARATION_BYTES:
        raise DeclarationError("invalid_declaration")
    try:
        data = yaml.load(raw.decode("utf-8"), Loader=_DeclarationLoader)
    except DeclarationError:
        raise
    except (
        yaml.YAMLError,
        RecursionError,
        ValueError,
        TypeError,
        LookupError,
        OverflowError,
    ) as exc:
        raise DeclarationError("invalid_declaration") from exc
    return _validate(data, agent)


def bundled_declaration(agent: str) -> dict[str, Any]:
    if agent not in BUILTIN_AGENTS:
        raise DeclarationError("unknown_agent")
    try:
        raw = RESOURCES.joinpath("declarations", f"{agent}.yaml").read_bytes()
    except OSError as exc:
        raise DeclarationError("invalid_declaration") from exc
    return _parse(raw, agent)


def _read_extra(directory_fd: int, name: str) -> bytes:
    # Open relative to the authorized directory. Nonblocking open prevents a FIFO
    # from stalling on open, and only regular files reach the bounded read.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise DeclarationError("invalid_declaration")
        return stream.read(_MAX_DECLARATION_BYTES + 1)


def extra_declarations(
    directory: Path, agent_filter: str | None
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Load regular YAML files directly inside the supplied test directory."""
    declarations: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    try:
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name in sorted(os.listdir(directory_fd)):
                path = Path(name)
                agent = path.stem
                if path.suffix not in (".yaml", ".yml") or not _app_name(agent):
                    continue
                if agent_filter is not None and agent != agent_filter:
                    continue
                if agent in BUILTIN_AGENTS or agent in declarations or agent in errors:
                    errors[agent] = "duplicate_agent"
                    continue
                try:
                    declarations[agent] = _parse(_read_extra(directory_fd, name), agent)
                except DeclarationError as exc:
                    errors[agent] = str(exc)
                except OSError:
                    errors[agent] = "invalid_declaration"
        finally:
            os.close(directory_fd)
    except (OSError, ValueError) as exc:
        raise DeclarationError("invalid_declarations_dir") from exc
    return declarations, errors
