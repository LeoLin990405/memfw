"""CLI argument parsing and subcommand dispatch for ``memfw-ocr-ingest``."""

from __future__ import annotations

import argparse
import importlib
import shlex
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final

from memfw_mcp_stdio import McpStdioError

from .errors import (
    INTERNAL_ERROR,
    INVALID_CONFIG,
    NOT_IMPLEMENTED,
    REASON_EXIT_CODES,
    UNSAFE_DEST,
    UNSAFE_VAULT,
    OcrIngestError,
)

KNOWN_ADD_OPTIONS: Final[frozenset[str]] = frozenset(
    {
        "--candidates-dir",
        "--config",
        "--privacy",
        "--title",
        "--async-pages",
        "--poll-seconds",
        "--job-timeout",
        "--min-chars-per-page",
        "--ocr-engine",
        "--ocr-lang",
        "--force",
        "--json",
        "--server-command",
        "-h",
        "--help",
    }
)

_COMMAND_MODULES: Final[dict[str, str]] = {
    "add": "ingest",
    "list": "listing",
    "approve": "approve",
    "reject": "reject",
}


def _is_known_add_option(token: str) -> bool:
    if token in KNOWN_ADD_OPTIONS:
        return True
    if token.startswith("--") and "=" in token:
        return token.split("=", 1)[0] in KNOWN_ADD_OPTIONS
    return False


def extract_server_command(tokens: Sequence[str]) -> tuple[list[str], tuple[str, ...]]:
    """Pre-parse ``--server-command`` tokens for the ``add`` subcommand.

    Supports:
    - Multi-token values up to the next known ``add`` option, ``--``, or end of argv.
    - Repeated ``--server-command`` flags (each occurrence contributes its tokens).
    - ``--server-command=<value>`` equals syntax.
    - Single token containing whitespace that is not an existing file path
      (split via ``shlex.split``).
    """

    remaining: list[str] = []
    groups: list[list[str]] = []
    index = 0
    total = len(tokens)

    while index < total:
        token = tokens[index]
        if token == "--":
            remaining.extend(tokens[index:])
            break
        if token == "--server-command":
            index += 1
            group: list[str] = []
            while index < total:
                nxt = tokens[index]
                if nxt == "--" or _is_known_add_option(nxt):
                    break
                group.append(nxt)
                index += 1
            if not group:
                raise OcrIngestError(INVALID_CONFIG, exit_code=2)
            groups.append(group)
            continue
        if token.startswith("--server-command="):
            value = token.split("=", 1)[1]
            if not value:
                raise OcrIngestError(INVALID_CONFIG, exit_code=2)
            groups.append([value])
            index += 1
            continue
        remaining.append(token)
        index += 1

    if not groups:
        return remaining, ()

    if len(groups) == 1 and len(groups[0]) == 1:
        single = groups[0][0]
        if any(ch.isspace() for ch in single) and not Path(single).exists():
            try:
                parts = shlex.split(single)
            except ValueError:
                raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None
            if not parts:
                raise OcrIngestError(INVALID_CONFIG, exit_code=2)
            return remaining, tuple(parts)
        return remaining, (single,)

    flattened = tuple(tok for group in groups for tok in group)
    return remaining, flattened


def _non_empty_path(error_code: str) -> Callable[[str], Path]:
    exit_code = REASON_EXIT_CODES.get(error_code, 2)

    def _parse(raw: str) -> Path:
        if not raw or not raw.strip() or "\x00" in raw:
            raise OcrIngestError(error_code, exit_code=exit_code)
        return Path(raw)

    return _parse


def build_parser() -> argparse.ArgumentParser:
    """Build the ``memfw-ocr-ingest`` CLI parser for all four subcommands."""

    parser = argparse.ArgumentParser(prog="memfw-ocr-ingest")
    subparsers = parser.add_subparsers(dest="command", required=True)

    add_parser = subparsers.add_parser("add", help="stage a local PDF or image via OCR")
    add_parser.add_argument(
        "source",
        type=_non_empty_path(INVALID_CONFIG),
        help="local PDF or image file to ingest",
    )
    add_parser.add_argument(
        "--candidates-dir", type=_non_empty_path(INVALID_CONFIG), default=None
    )
    add_parser.add_argument(
        "--server-command",
        nargs="+",
        default=None,
        metavar="ARGV",
        help="local MCP stdio OCR server command and arguments",
    )
    add_parser.add_argument("--config", type=_non_empty_path(INVALID_CONFIG), default=None)
    add_parser.add_argument("--privacy", default=None)
    add_parser.add_argument("--title", default=None)
    add_parser.add_argument("--async-pages", type=int, default=None)
    add_parser.add_argument("--poll-seconds", type=float, default=None)
    add_parser.add_argument("--job-timeout", type=float, default=None)
    add_parser.add_argument("--min-chars-per-page", type=int, default=None)
    add_parser.add_argument("--ocr-engine", default=None)
    add_parser.add_argument("--ocr-lang", default=None)
    add_parser.add_argument("--force", action="store_true", default=False)
    add_parser.add_argument("--json", dest="as_json", action="store_true", default=False)

    list_parser = subparsers.add_parser("list", help="list pending candidates")
    list_parser.add_argument(
        "--candidates-dir", type=_non_empty_path(INVALID_CONFIG), default=None
    )
    list_parser.add_argument("--config", type=_non_empty_path(INVALID_CONFIG), default=None)
    list_parser.add_argument("--json", dest="as_json", action="store_true", default=False)

    approve_parser = subparsers.add_parser("approve", help="approve one pending candidate")
    approve_parser.add_argument("candidate_id", help="16-char lowercase hex candidate id")
    approve_parser.add_argument(
        "--candidates-dir", type=_non_empty_path(INVALID_CONFIG), default=None
    )
    approve_parser.add_argument("--notes-root", type=_non_empty_path(UNSAFE_DEST), default=None)
    approve_parser.add_argument("--vault", type=_non_empty_path(UNSAFE_VAULT), default=None)
    approve_parser.add_argument("--dest", default=None, help="relative destination subdirectory")
    approve_parser.add_argument(
        "--allow-supersede",
        action="store_true",
        default=False,
        help="allow replacing an existing note from a different source when supersedes matches",
    )
    approve_parser.add_argument("--config", type=_non_empty_path(INVALID_CONFIG), default=None)
    approve_parser.add_argument("--json", dest="as_json", action="store_true", default=False)

    reject_parser = subparsers.add_parser("reject", help="reject one pending candidate")
    reject_parser.add_argument("candidate_id", help="16-char lowercase hex candidate id")
    reject_parser.add_argument(
        "--candidates-dir", type=_non_empty_path(INVALID_CONFIG), default=None
    )
    reject_parser.add_argument("--config", type=_non_empty_path(INVALID_CONFIG), default=None)
    reject_parser.add_argument("--json", dest="as_json", action="store_true", default=False)

    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments, applying ``--server-command`` pre-parsing for ``add``."""

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()

    if raw_argv and raw_argv[0] == "add":
        remaining, server_command = extract_server_command(raw_argv[1:])
        ns = parser.parse_args(["add", *remaining])
        ns.server_command = server_command
        return ns

    ns = parser.parse_args(raw_argv)
    if ns.command == "add" and not hasattr(ns, "server_command"):
        ns.server_command = ()
    return ns


def _dispatch(ns: argparse.Namespace) -> int:
    command = getattr(ns, "command", None)
    module_name = _COMMAND_MODULES.get(str(command)) if isinstance(command, str) else None
    if module_name is None:
        raise OcrIngestError(NOT_IMPLEMENTED, exit_code=2)

    full_name = f"{__package__}.{module_name}"
    try:
        mod = importlib.import_module(full_name)
    except ModuleNotFoundError as exc:
        if exc.name == full_name:
            raise OcrIngestError(NOT_IMPLEMENTED, exit_code=2) from None
        raise

    handler = getattr(mod, "run_cli", None)
    if not callable(handler):
        raise OcrIngestError(NOT_IMPLEMENTED, exit_code=2)
    return int(handler(ns))


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for ``memfw-ocr-ingest``."""

    try:
        ns = parse_args(argv)
        return _dispatch(ns)
    except OcrIngestError as exc:
        print(exc.format_stderr_line(), file=sys.stderr)
        return exc.exit_code
    except McpStdioError as exc:
        wrapped = OcrIngestError(
            exc.code,
            exit_code=1,
            tool=getattr(exc, "tool", None),
            rpc_code=getattr(exc, "rpc_code", None),
        )
        print(wrapped.format_stderr_line(), file=sys.stderr)
        return 1
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        return 1
    except Exception:
        print(f"error: {INTERNAL_ERROR}", file=sys.stderr)
        return 1


__all__ = [
    "KNOWN_ADD_OPTIONS",
    "build_parser",
    "extract_server_command",
    "main",
    "parse_args",
]
