"""``memfw tiers plan`` must not echo vault paths or raw configuration text."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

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

# Unterminated flow sequence so a YAML fault still carries this exact marker.
_BROKEN_TIER_DECAY = "tier_decay:\n  by_type: [SYNTH_CONFIG_YAML_MARKER\n"

_NEGATIVE_IDLE = (
    "tier_decay:\n  by_type:\n    preference:\n      idle_days: -1\n"
)


def _plan_process(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run ``memfw tiers plan`` in a fresh process, matching ``_plan_process``."""

    code = (
        "import sys\n"
        "from memfw.cli import app\n"
        "sys.argv = ['memfw', 'tiers', 'plan', '--root', sys.argv[1], *sys.argv[2:]]\n"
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
        [sys.executable, "-c", code, str(root), *args],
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


def _collapsed(completed: subprocess.CompletedProcess[str]) -> str:
    # Rich wraps a long path inside a panel, so the border "│" and ANSI codes
    # sit in the middle of the path. Drop those, then collapse whitespace.
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", completed.stdout + completed.stderr)
    text = text.replace("│", "")
    return "".join(text.split())


def test_plan_empty_directory_hides_root_path(tmp_path: Path) -> None:
    """An existing empty directory is not a vault: exit 2 and no root path."""

    root = tmp_path / "empty-root"
    root.mkdir()
    completed = _plan_process(root)
    assert completed.returncode == 2
    assert completed.stdout == ""
    assert str(root) not in _collapsed(completed)


def test_plan_broken_yaml_hides_marker_and_path(tmp_path: Path) -> None:
    """A raw YAML fault must not echo the source text or the vault path."""

    root = tmp_path / "vault"
    Repository(root).init()
    config = root / "vault.yaml"
    config.write_text(
        config.read_text(encoding="utf-8") + _BROKEN_TIER_DECAY,
        encoding="utf-8",
    )
    completed = _plan_process(root)
    assert completed.returncode == 1
    assert completed.stdout == ""
    # 0.8.1 reads vault.yaml through the bounded snapshot reader; a parse
    # fault is the fixed VaultYamlReadError (an IntegrityError) "config_error".
    assert completed.stderr.rstrip().splitlines()[-1] == "VaultYamlReadError: config_error"
    assert "SYNTH_CONFIG_YAML_MARKER" not in completed.stderr
    assert str(root) not in _collapsed(completed)


def test_plan_negative_idle_days_names_key_not_value(tmp_path: Path) -> None:
    """Valid YAML with idle_days -1 already fails closed."""

    root = tmp_path / "vault"
    Repository(root).init()
    config = root / "vault.yaml"
    config.write_text(
        config.read_text(encoding="utf-8") + _NEGATIVE_IDLE,
        encoding="utf-8",
    )
    completed = _plan_process(root, "--json")
    assert completed.returncode == 1
    assert completed.stdout == ""
    assert "tier_decay.by_type.preference.idle_days" in completed.stderr
    assert "-1" not in completed.stderr
    assert str(root) not in _collapsed(completed)


def test_plan_table_flag_still_hides_a_broken_vault_yaml(tmp_path: Path) -> None:
    """``--table`` still reads vault.yaml for budgets, and must not echo it."""

    root = tmp_path / "vault"
    Repository(root).init()
    config = root / "vault.yaml"
    config.write_text(
        config.read_text(encoding="utf-8") + _BROKEN_TIER_DECAY,
        encoding="utf-8",
    )
    table = tmp_path / "table.yaml"
    table.write_text(
        "enabled: false\nby_type:\n  preference:\n    idle_days: 150\n",
        encoding="utf-8",
    )
    completed = _plan_process(root, "--json", "--table", str(table))
    assert completed.returncode == 1
    assert completed.stdout == ""
    # 0.8.1 reads vault.yaml through the bounded snapshot reader; a parse
    # fault is the fixed VaultYamlReadError (an IntegrityError) "config_error".
    assert completed.stderr.rstrip().splitlines()[-1] == "VaultYamlReadError: config_error"
    assert "SYNTH_CONFIG_YAML_MARKER" not in completed.stderr
    assert str(root) not in _collapsed(completed)
    assert str(table) not in _collapsed(completed)
