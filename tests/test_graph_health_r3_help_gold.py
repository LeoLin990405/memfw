"""Closed-state gold for ``memfw graph --help`` (planner R5).

The approved difference from the pre-health help is one command row.
``graph-help.allowed-delta.txt`` records that row. ``graph-help.stdout`` is
the full help rendered at 160 columns. Trailing spaces in that fixture are
Rich's own padding and stay byte-for-byte; ``.gitattributes`` turns whitespace
checks off for the file.
"""

from __future__ import annotations

import fcntl
import os
import select
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "graph-health-closed"
HELP_WIDTH = 160
HELP_LINES = 40


def _graph_help(home: Path) -> tuple[int, str, str]:
    """Run ``memfw graph --help`` on a 160-column tty and return rc, stdout, stderr."""
    memfw = Path(sys.executable).parent / "memfw"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "COLUMNS": str(HELP_WIDTH),
        "LINES": str(HELP_LINES),
        "NO_COLOR": "1",
        "TERM": "dumb",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "PYTHONWARNINGS": "ignore::SyntaxWarning",
        "PYTHONPYCACHEPREFIX": str(home / "pyc"),
        "XDG_DATA_HOME": str(home / "xdg"),
        "XDG_CACHE_HOME": str(home / "cache"),
    }
    master, slave = os.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", HELP_LINES, HELP_WIDTH, 0, 0))
    proc = subprocess.Popen(
        [str(memfw), "graph", "--help"],
        stdin=slave,
        stdout=slave,
        stderr=subprocess.PIPE,
        env=env,
        close_fds=True,
    )
    os.close(slave)
    chunks: list[bytes] = []
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        ready, _, _ = select.select([master], [], [], 0.2)
        if ready:
            try:
                data = os.read(master, 65536)
            except OSError:
                break
            if not data:
                break
            chunks.append(data)
        if proc.poll() is not None and not ready:
            try:
                data = os.read(master, 65536)
            except OSError:
                data = b""
            if data:
                chunks.append(data)
            break
    os.close(master)
    stderr = proc.stderr.read() if proc.stderr is not None else b""
    code = proc.wait(timeout=10)
    text = b"".join(chunks).replace(b"\r\n", b"\n").replace(b"\r", b"\n").decode()
    return code, text, stderr.decode()


def test_graph_help_gold_records_the_one_health_line(tmp_path: Path) -> None:
    code, stdout, stderr = _graph_help(tmp_path / "home")
    gold = (FIXTURE / "graph-help.stdout").read_text(encoding="utf-8")
    delta = (FIXTURE / "graph-help.allowed-delta.txt").read_text(encoding="utf-8")
    assert code == 0
    assert stderr == ""
    assert stdout == gold
    assert delta.endswith("\n") and delta.count("\n") == 1
    line = delta[:-1]
    assert line.startswith("│ health    ")
    sentence = (
        "Read-only health report of the memory graph across related and typed-edge projections."
    )
    assert sentence in line
    assert gold.count(line) == 1
    assert "health" not in gold.replace(line, "", 1)
