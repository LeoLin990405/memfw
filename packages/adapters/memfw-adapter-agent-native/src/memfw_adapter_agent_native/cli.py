"""CLI implementations imported by memfw only for the hook tools."""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path
from typing import Any, NoReturn

import yaml

from .declarations import (
    BUILTIN_AGENTS,
    EVENT_COMMANDS,
    RESOURCES,
    DeclarationError,
    bundled_declaration,
    extra_declarations,
)


class _ArgumentError(ValueError):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _ArgumentError


def _parse_args(parser: _Parser, argv: list[str]) -> tuple[argparse.Namespace | None, int]:
    try:
        return parser.parse_args(argv), 0
    except _ArgumentError:
        print("error: bad_args", file=sys.stderr)
        return None, 2
    except SystemExit as exc:
        # argparse exits after writing --help. These functions are also callable.
        return None, int(exc.code or 0)


def capabilities(argv: list[str]) -> int:
    parser = _Parser(prog="memfw hook capabilities", allow_abbrev=False)
    parser.add_argument("--agent")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--extra-declarations-dir")
    args, code = _parse_args(parser, argv)
    if args is None:
        return code

    declarations: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    anonymous = 0
    if args.extra_declarations_dir is not None:
        if not args.extra_declarations_dir.strip():
            print("error: bad_args", file=sys.stderr)
            return 2
        try:
            declarations, errors, anonymous = extra_declarations(Path(args.extra_declarations_dir))
        except DeclarationError as exc:
            token = str(exc)
            if token == "invalid_declarations_dir":
                print("error: invalid_declarations_dir", file=sys.stderr)
                return 2
            print(f"error: {token}", file=sys.stderr)
            return 1

    for agent in BUILTIN_AGENTS:
        try:
            declarations[agent] = bundled_declaration(agent)
        except DeclarationError as exc:
            token = str(exc)
            if token == "invalid_agent_name":
                anonymous += 1
            else:
                errors[agent] = token
    if errors or anonymous:
        for agent, reason in sorted(errors.items()):
            print(f"error: {reason} agent={agent}", file=sys.stderr)
        for _ in range(anonymous):
            print("error: invalid_declaration", file=sys.stderr)
        return 1
    if args.agent is not None:
        declarations = {
            name: item for name, item in declarations.items() if name == args.agent
        }
    if not declarations:
        print("error: unknown_agent", file=sys.stderr)
        return 2

    output = [declarations[agent] for agent in sorted(declarations)]
    if args.json:
        print(json.dumps(output, ensure_ascii=False, indent=2))
    else:
        print(yaml.safe_dump_all(output, allow_unicode=True, sort_keys=False), end="")
    return 0


def _config(declaration: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    hook_capabilities = declaration["capabilities"]["hooks"]
    template_name = hook_capabilities["config_format"]
    if declaration["level"] != "L3" or template_name not in BUILTIN_AGENTS:
        raise DeclarationError("no_hooks")

    template_file = RESOURCES.joinpath("templates", f"{template_name}.json")
    template = json.loads(template_file.read_text("utf-8"))
    config: dict[str, Any] = template["merge"] if args.example == "merge" else {"hooks": {}}
    events = hook_capabilities["events"]
    root_args = [f"--root={args.root}"] if args.root.startswith("-") else ["--root", args.root]
    executable = shlex.quote(args.memfw_bin)
    if executable == args.memfw_bin and executable != "memfw":
        # Also quote shell keywords and assignment words in command position.
        executable = f"'{executable}'"
    for kind, subcommand in EVENT_COMMANDS.items():
        if kind == "session_end" and not args.include_unverified:
            continue
        event = events.get(kind, {})
        injects = event.get("stdout_injects_context")
        if event.get("name") is None or not (
            injects is True or (args.include_unverified and injects == "unknown")
        ):
            continue
        arguments = shlex.join(
            [
                "hook",
                subcommand,
                "--agent",
                declaration["agent"],
                *root_args,
                "--timeout",
                "2",
                "--session-from-stdin",
                "session_id",
            ]
        )
        handler = {**template["handler"], "command": f"{executable} {arguments}"}
        config["hooks"].setdefault(event["name"], []).append({"hooks": [handler]})
    return config


def print_config(argv: list[str]) -> int:
    parser = _Parser(prog="memfw hook print-config", allow_abbrev=False)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--root", default="<vault>")
    parser.add_argument("--memfw-bin", default="memfw")
    parser.add_argument("--example", choices=("snippet", "merge"), default="snippet")
    parser.add_argument("--include-unverified", action="store_true")
    args, code = _parse_args(parser, argv)
    if args is None:
        return code
    if any(not value.strip() or "\x00" in value for value in (args.root, args.memfw_bin)):
        print("error: bad_args", file=sys.stderr)
        return 2

    try:
        declaration = bundled_declaration(args.agent)
        config = _config(declaration, args)
    except DeclarationError as exc:
        token = "invalid_declaration" if str(exc) == "invalid_agent_name" else str(exc)
        print(f"error: {token}", file=sys.stderr)
        return 2 if token == "unknown_agent" else 1
    except (OSError, UnicodeError, json.JSONDecodeError):
        print("error: invalid_template", file=sys.stderr)
        return 1
    print(json.dumps(config, ensure_ascii=False, indent=2))
    if not declaration["verified"]:
        print("note: unverified capabilities (本机版本待 L0 核对)", file=sys.stderr)
    return 0
