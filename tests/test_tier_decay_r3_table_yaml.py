"""r3: ``tiers plan --table`` reads the table file with the vault.yaml checks.

Planner ruling 2026-12-07 (tiered r3 on 0.8.1): a YAML syntax error or a
duplicate key in the table file fails like a bad ``vault.yaml`` does on 0.8.1,
with the fixed last line ``VaultYamlReadError: config_error``. Duplicate keys
no longer resolve to the later value.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from tests._cli_output import plain_env, strip_ansi

_PROXY_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)

_MARKER = "SYNTH_TABLE_MARKER"

_TABLES = {
    "duplicate_nested": (
        "by_type:\n"
        f"  {_MARKER}:\n"
        "    idle_days: 10\n"
        "    idle_days: 20\n"
    ),
    "duplicate_top": (
        f"by_type:\n  {_MARKER}: {{idle_days: 10}}\n"
        f"by_type:\n  {_MARKER}: {{idle_days: 20}}\n"
    ),
    "syntax_error": f"by_type: [{_MARKER}\n",
}


def _plan(root: Path, table: Path) -> subprocess.CompletedProcess[str]:
    code = (
        "import sys\n"
        "from memfw.cli import app\n"
        "sys.argv = ['memfw', 'tiers', 'plan', '--json', '--root', sys.argv[1],"
        " '--table', sys.argv[2]]\n"
        "app()\n"
    )
    home = root.parent / "home"
    for name in ("cache", "config", "data", "state"):
        (home / name).mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    for key in _PROXY_KEYS:
        env.pop(key, None)
    env.update(
        {
            "HOME": str(home),
            "XDG_CACHE_HOME": str(home / "cache"),
            "XDG_CONFIG_HOME": str(home / "config"),
            "XDG_DATA_HOME": str(home / "data"),
            "XDG_STATE_HOME": str(home / "state"),
        }
    )
    completed = subprocess.run(
        [sys.executable, "-c", code, str(root), str(table)],
        check=False,
        capture_output=True,
        text=True,
        env=plain_env(env),
    )
    # Stderr carries Typer's Rich error text; compare it without style codes
    # (GitHub Actions forces a terminal). Stdout stays raw.
    return subprocess.CompletedProcess(
        completed.args, completed.returncode, completed.stdout, strip_ansi(completed.stderr)
    )


def _collapsed(text: str) -> str:
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text).replace("│", "")
    return "".join(text.split())


@pytest.mark.parametrize("name", sorted(_TABLES))
def test_table_file_fails_like_vault_yaml(tmp_path: Path, name: str) -> None:
    root = tmp_path / "vault"
    Repository(root).init()
    table = tmp_path / "table.yaml"
    table.write_text(_TABLES[name], encoding="utf-8")

    completed = _plan(root, table)

    assert completed.returncode == 1
    assert completed.stdout == ""
    assert completed.stderr.rstrip().splitlines()[-1] == "VaultYamlReadError: config_error"
    assert _MARKER not in completed.stderr
    collapsed = _collapsed(completed.stderr)
    assert str(root) not in collapsed
    assert str(table) not in collapsed


def test_vault_yaml_duplicate_key_fails_the_same_way(tmp_path: Path) -> None:
    """The reference behavior the table file now matches (0.8.1 baseline)."""

    root = tmp_path / "vault"
    Repository(root).init()
    config = root / "vault.yaml"
    config.write_text(
        config.read_text(encoding="utf-8")
        + "tier_decay:\n  by_type:\n    demo:\n      idle_days: 10\n      idle_days: 20\n",
        encoding="utf-8",
    )
    table = tmp_path / "table.yaml"
    table.write_text("by_type: {}\n", encoding="utf-8")

    completed = _plan(root, table)

    assert completed.returncode == 1
    assert completed.stdout == ""
    assert completed.stderr.rstrip().splitlines()[-1] == "VaultYamlReadError: config_error"
