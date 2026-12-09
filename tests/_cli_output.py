"""Make CLI output in tests independent of the CI terminal.

Typer's ``rich_utils`` decides ``FORCE_TERMINAL`` when it is imported, from
``GITHUB_ACTIONS`` / ``FORCE_COLOR`` / ``PY_COLORS`` (and ``TTY_COMPATIBLE``
for Rich itself). On GitHub Actions that turns on ANSI styles even when output
goes to a pipe or to ``CliRunner``. A style code can then sit in the middle of
``--root`` or ``VaultYamlReadError: config_error``.

Two tools, used together:

* ``plain_env`` for child processes: drop the variables that force a terminal
  and ask for no color, so the child renders like a developer shell does.
* ``strip_ansi`` for any captured text: remove escape sequences before
  comparing. This only normalizes the text; it removes no words, so every
  assertion still checks the same content.

``CliRunner`` runs in this process, where the Typer decision is already made,
so tests that use it rely on ``strip_ansi``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

# CSI sequences (colors, bold, cursor) and OSC sequences (hyperlinks).
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

FORCE_TERMINAL_KEYS = (
    "GITHUB_ACTIONS",
    "FORCE_COLOR",
    "PY_COLORS",
    "CLICOLOR_FORCE",
    "TTY_COMPATIBLE",
    "TTY_INTERACTIVE",
)


def strip_ansi(text: str) -> str:
    """Return ``text`` without ANSI escape sequences."""

    return _ANSI.sub("", text)


def plain_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of ``env`` that asks a child process for plain output."""

    out = dict(env)
    for key in FORCE_TERMINAL_KEYS:
        out.pop(key, None)
    out["NO_COLOR"] = "1"
    out["TERM"] = "dumb"
    return out
