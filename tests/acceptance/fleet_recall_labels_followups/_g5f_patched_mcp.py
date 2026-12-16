"""The public memfw-mcp server with ``Repository.get`` replaced (spec M5 scenario).

Scenario "写事务在读失败后立即结束也报错" (tasks T1): the acceptance test
replaces the public repository entry ``Repository.get`` *in process*, and this
is the only in-process replacement the spec allows.  For the first call that
asks for the target memory (``G5F_PATCH_TARGET``) the replacement

1. writes the vault's pending transaction manifest ``.pending.json``,
2. calls the original ``Repository.get`` (which fails because a write
   transaction is pending),
3. removes ``.pending.json`` again, and
4. re-raises the original exception unchanged.

Every other call goes straight to the original.  What happened is appended to
``G5F_PATCH_LOG`` as one JSON line (whether the hook fired and whether the
original raised), so the test can check its own precondition; the exception's
type is deliberately not recorded.

The module then runs the console entry point of ``memfw-mcp``
(``memfw.mcp.server:main``, the script the package installs) with the
command line it was given.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any


def _mentions_target(value: Any, target: str) -> bool:
    if isinstance(value, str):
        return value == target
    if isinstance(value, os.PathLike):
        return Path(value).stem == target
    return False


def _install() -> None:
    from memfw.core.repository import Repository

    target = os.environ["G5F_PATCH_TARGET"]
    vault = Path(os.environ["G5F_PATCH_VAULT"])
    log = Path(os.environ["G5F_PATCH_LOG"])
    original = Repository.get
    lock = threading.Lock()
    state = {"fired": False}

    def _record(entry: dict[str, Any]) -> None:
        with log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")

    def patched_get(self: Any, *args: Any, **kwargs: Any) -> Any:
        wanted = any(_mentions_target(value, target) for value in (*args, *kwargs.values()))
        if wanted:
            with lock:
                fire = not state["fired"]
                state["fired"] = True
        else:
            fire = False
        if not fire:
            return original(self, *args, **kwargs)
        pending = vault / ".pending.json"
        pending.write_text("{}", encoding="utf-8")
        try:
            result = original(self, *args, **kwargs)
        except BaseException:
            pending.unlink()
            _record({"fired": True, "raised": True})
            raise
        pending.unlink()
        _record({"fired": True, "raised": False})
        return result

    Repository.get = patched_get  # type: ignore[method-assign]


def main() -> int:
    _install()
    from memfw.mcp.server import main as server_main

    sys.argv[0] = "memfw-mcp"
    result = server_main()
    return int(result or 0)


if __name__ == "__main__":
    sys.exit(main())
