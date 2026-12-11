"""Bug I-1: parameter-row keys are type-checked before they are sorted.

A mixed int/str key set must raise IntegrityError naming the row. The message
does not echo the key. An all-int unknown key is the same key-type error.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from memfw.core.errors import IntegrityError
from memfw.core.repository import Repository
from memfw.tiers.table import parse_tier_table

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

_PREFERENCE = "tier_decay.by_type.preference key must be a string"
_FACT = "tier_decay.by_epistemic.fact key must be a string"

_VAULT_BLOCK = """\
tier_decay:
  by_type:
    preference:
      7: 1
      oops: 30
"""

# tier_decay document body. Not wrapped in a tier_decay key.
_TABLE_BODY = """\
by_type:
  preference:
    7: 1
    oops: 30
"""


def _assert_message(raw: object, expected: str) -> None:
    with pytest.raises(IntegrityError) as caught:
        parse_tier_table(raw)
    message = str(caught.value)
    assert message == expected
    assert "oops" not in message
    assert "7" not in message


def test_mixed_parameter_row_keys_name_the_row_not_the_key() -> None:
    _assert_message({"by_type": {"preference": {7: 1, "oops": 30}}}, _PREFERENCE)
    _assert_message({"by_epistemic": {"fact": {7: 1, "oops": 30}}}, _FACT)


def test_integer_parameter_row_key_is_a_key_type_error() -> None:
    _assert_message({"by_type": {"preference": {7: 1}}}, _PREFERENCE)
    _assert_message({"by_epistemic": {"fact": {7: 1}}}, _FACT)


def _isolated_env(home: Path) -> dict[str, str]:
    env = os.environ.copy()
    for key in _PROXY_KEYS:
        env.pop(key, None)
    for path in (home, home / "cache", home / "config", home / "data"):
        path.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(home)
    env["XDG_CACHE_HOME"] = str(home / "cache")
    env["XDG_CONFIG_HOME"] = str(home / "config")
    env["XDG_DATA_HOME"] = str(home / "data")
    return env


def _cli(home: Path, argv: list[str]) -> subprocess.CompletedProcess[str]:
    code = (
        "import sys\n"
        "from memfw.cli import app\n"
        "sys.argv = ['memfw', *sys.argv[1:]]\n"
        "app()\n"
    )
    return subprocess.run(
        [sys.executable, "-c", code, *argv],
        cwd=home,
        env=_isolated_env(home),
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_cli(result: subprocess.CompletedProcess[str], *paths: Path) -> None:
    assert result.returncode == 1
    assert result.stdout == ""
    assert "IntegrityError:" in result.stderr
    assert _PREFERENCE in result.stderr
    assert "TypeError" not in result.stderr
    assert "oops" not in result.stderr
    collapsed = "".join((result.stdout + result.stderr).split())
    for path in paths:
        absolute = str(path)
        assert absolute not in result.stderr
        assert absolute not in collapsed


def test_cli_mixed_preference_keys_are_a_key_type_error(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    Repository(vault).init()
    config = vault / "vault.yaml"
    text = config.read_text(encoding="utf-8")
    if not text.endswith("\n"):
        text += "\n"
    config.write_text(text + _VAULT_BLOCK, encoding="utf-8")
    home = tmp_path / "home"

    dry = _cli(home, ["tiers", "run", "--dry-run", "--root", str(vault)])
    _assert_cli(dry, vault, config)

    planned = _cli(home, ["tiers", "plan", "--json", "--root", str(vault)])
    _assert_cli(planned, vault, config)

    table = tmp_path / "row.yaml"
    table.write_text(_TABLE_BODY, encoding="utf-8")
    from_table = _cli(
        home,
        ["tiers", "plan", "--json", "--root", str(vault), "--table", str(table)],
    )
    _assert_cli(from_table, vault, table)
