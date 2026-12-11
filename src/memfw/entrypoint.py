"""Dispatch native hooks without loading the unrelated CLI command families."""

from __future__ import annotations

import sys
import time
import warnings


def main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["hook"]:
        started = time.monotonic()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            if len(args) >= 2 and args[1] in {"session-start", "closing", "ingest-conversation"}:
                from .hook_runtime import run

                run(args[1], args[2:], started)
            else:
                from .hook_cli import app

                app(args=args[1:], prog_name="memfw hook")
        return

    from .cli import app

    app()
