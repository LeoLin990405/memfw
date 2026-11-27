# ruff: noqa: E501  (fixture data and spec quotes are kept on one line)
"""Environment helpers shared by the relax-fts acceptance tests.

A plain module (not ``conftest``) so test files can import it without picking
up another directory's ``conftest`` from ``sys.path``.
"""

from __future__ import annotations

import os
from pathlib import Path

#: The environment variable the spec names for the setting.
SETTING_ENV = "MEMFW_RECALL_FTS_TERM_FALLBACK"

#: Proxy variables are cleared for every test: nothing here talks to a network
#: and a LAN proxy must not be picked up by a subprocess.
PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


def subprocess_env(root: Path) -> dict[str, str]:
    """Environment for a child Python process that must see the checkout's code.

    ``PYTHONPATH`` gets the checkout root (for ``eval``), its ``src`` and every
    ``packages/*/src`` -- the same layout ``run_at_ref.sh`` uses.  Proxy
    variables and the setting variable are removed.
    """
    env = {k: v for k, v in os.environ.items() if k not in PROXY_VARS and k != SETTING_ENV}
    parts = [str(root), str(root / "src")]
    for pattern in ("packages/*/src", "packages/adapters/*/src"):
        parts.extend(str(p) for p in sorted(root.glob(pattern)) if p.is_dir())
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env
