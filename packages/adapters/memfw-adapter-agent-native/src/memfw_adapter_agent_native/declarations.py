"""Load and validate bundled or explicitly supplied capability declarations."""

from __future__ import annotations

import os
import re
import stat
from importlib.resources import files
from pathlib import Path
from typing import Any

import yaml

from memfw.ports.usage import validate_compat_app_name

SCHEMA = "memfw-agent-capabilities/1"
BUILTIN_AGENTS = ("claude-code", "codex", "gemini-cli")
EVENT_COMMANDS = {
    "session_start": "session-start",
    "pre_compact": "closing",
    "session_end": "ingest-conversation",
}
RESOURCES = files("memfw_adapter_agent_native")
_MAX_DECLARATION_BYTES = 65_536
_RESERVED_AGENTS = frozenset({"operator", "any"})
_SKILL_FORMATS = frozenset({"SKILL.md"})


def _resource_stems(folder: str, suffix: str) -> frozenset[str]:
    root = RESOURCES.joinpath(folder)
    return frozenset(
        item.name[: -len(suffix)] for item in root.iterdir() if item.name.endswith(suffix)
    )


_TEMPLATE_NAMES = _resource_stems("templates", ".json")


class DeclarationError(ValueError):
    """The message is a fixed diagnostic code, safe to print."""


def _canonical_agent(value: object) -> str:
    """The server app-name rule, plus the reserved name ``any``.

    The value must already be canonical: the server helper strips and
    lowercases, and a name that changes under that helper is rejected so
    spaces and uppercase are not silently rewritten. ``operator`` is rejected
    by the helper. An invalid value raises ``invalid_agent_name``, which the
    CLI prints as ``invalid_declaration`` without echoing the text.
    """

    if not isinstance(value, str):
        raise DeclarationError("invalid_agent_name")
    try:
        canonical = validate_compat_app_name(value)
    except ValueError:
        raise DeclarationError("invalid_agent_name") from None
    if not canonical or canonical != value or canonical in _RESERVED_AGENTS:
        raise DeclarationError("invalid_agent_name")
    return canonical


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


def _nullable_choice(value: object, allowed: frozenset[str]) -> None:
    if value is None:
        return
    if not isinstance(value, str) or value not in allowed:
        raise DeclarationError("invalid_declaration")


def _validate(data: object, agent: str) -> dict[str, Any]:
    declaration = _fields(
        data, {"schema", "agent", "verified", "source", "level", "capabilities"}, {"verify_note"}
    )
    try:
        token = _canonical_agent(declaration["agent"])
    except DeclarationError:
        raise DeclarationError("invalid_agent_name") from None
    if (
        declaration["schema"] != SCHEMA
        or token != agent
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
    _nullable_choice(hooks["config_format"], _TEMPLATE_NAMES)
    _nullable_choice(skills["format"], _SKILL_FORMATS)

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
    directory: Path,
) -> tuple[dict[str, dict[str, Any]], dict[str, str], int]:
    """Load every regular YAML file directly inside the supplied directory.

    The third value counts declarations whose agent token is not a canonical
    server app name. Those are reported without echoing the token. Every
    other file is validated; the caller filters by ``--agent`` only after that.
    """

    declarations: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    anonymous = 0
    try:
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name in sorted(os.listdir(directory_fd)):
                path = Path(name)
                if path.suffix not in (".yaml", ".yml"):
                    continue
                try:
                    agent = _canonical_agent(path.stem)
                except DeclarationError:
                    anonymous += 1
                    continue
                if agent in BUILTIN_AGENTS or agent in declarations or agent in errors:
                    errors[agent] = "duplicate_agent"
                    continue
                try:
                    declarations[agent] = _parse(_read_extra(directory_fd, name), agent)
                except DeclarationError as exc:
                    if str(exc) == "invalid_agent_name":
                        anonymous += 1
                    else:
                        errors[agent] = str(exc)
                except OSError:
                    errors[agent] = "invalid_declaration"
        finally:
            os.close(directory_fd)
    except (OSError, ValueError) as exc:
        raise DeclarationError("invalid_declarations_dir") from exc
    return declarations, errors, anonymous
