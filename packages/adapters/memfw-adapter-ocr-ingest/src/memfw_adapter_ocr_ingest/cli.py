"""CLI argument parsing and subcommand dispatch for ``memfw-ocr-ingest``."""

from __future__ import annotations

import argparse
import importlib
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

_COMMAND_MODULES: Final[dict[str, str]] = {
    "add": "ingest",
    "list": "listing",
    "approve": "approve",
    "reject": "reject",
}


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
        "--notes-root",
        dest="notes_roots",
        action="append",
        type=_non_empty_path(UNSAFE_DEST),
        default=None,
        help="optional notes root to check for queue overlap (repeatable)",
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
    add_parser.add_argument(
        "--server-command",
        nargs=argparse.REMAINDER,
        default=None,
        metavar="ARGV",
        help="local MCP stdio OCR server argv (must appear last; consumed verbatim)",
    )

    list_parser = subparsers.add_parser("list", help="list pending candidates")
    list_parser.add_argument(
        "--candidates-dir", type=_non_empty_path(INVALID_CONFIG), default=None
    )
    list_parser.add_argument(
        "--notes-root",
        dest="notes_roots",
        action="append",
        type=_non_empty_path(UNSAFE_DEST),
        default=None,
        help="optional notes root to check for queue overlap (repeatable)",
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
    reject_parser.add_argument(
        "--notes-root",
        dest="notes_roots",
        action="append",
        type=_non_empty_path(UNSAFE_DEST),
        default=None,
        help="optional notes root to check for queue overlap (repeatable)",
    )
    reject_parser.add_argument("--config", type=_non_empty_path(INVALID_CONFIG), default=None)
    reject_parser.add_argument("--json", dest="as_json", action="store_true", default=False)

    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments using ``argparse.REMAINDER`` for ``add --server-command``."""

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    # Everything after the first ``--server-command`` is the server argv, taken
    # verbatim (a literal ``--`` included); argparse alone drops or rejects it (M-7).
    verbatim_cmd: list[str] | None = None
    if "--server-command" in raw_argv:
        cut = raw_argv.index("--server-command")
        verbatim_cmd = raw_argv[cut + 1 :]
        raw_argv = raw_argv[: cut + 1]
    ns = parser.parse_args(raw_argv)

    if ns.command == "add":
        raw_cmd = getattr(ns, "server_command", None)
        if verbatim_cmd is not None:
            raw_cmd = verbatim_cmd
        if raw_cmd is None:
            ns.server_command = ()
        else:
            tokens = list(raw_cmd)
            if (
                not tokens
                or not isinstance(tokens[0], str)
                or not tokens[0].strip()
                or any(not isinstance(tok, str) or "\x00" in tok for tok in tokens)
            ):
                raise OcrIngestError(INVALID_CONFIG, exit_code=2)
            ns.server_command = tuple(tokens)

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
    "build_parser",
    "main",
    "parse_args",
]
