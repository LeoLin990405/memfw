"""Out-of-range tier_decay integers are field errors, not OverflowError."""

from __future__ import annotations

import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

from memfw.core.errors import IntegrityError
from memfw.core.repository import Repository
from memfw.tiers.table import parse_tier_table

_PREFIX = "tier_decay.by_type.preference"
_IDLE = f"{_PREFIX}.idle_days must be a non-negative finite number"
_HALF = f"{_PREFIX}.half_life_days must be a positive finite number"
_SCORE = f"{_PREFIX}.score_threshold must be a non-negative finite number"
_STRENGTH = f"{_PREFIX}.strength_threshold must be a finite number between 0 and 1"

# Decimal digits of 10**309. Built for comparisons; never printed.
_OUTSIDE_DIGITS = str(10**309)

_NOW = "2026-06-01T00:00:00+00:00"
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


def _preference(field: str, value: object) -> dict[str, object]:
    return {"by_type": {"preference": {field: value}}}


def _field_outcome(raw: object) -> tuple[str, str]:
    try:
        parse_tier_table(raw)
    except OverflowError:
        return "overflow", ""
    except IntegrityError as exc:
        return "integrity", str(exc)
    return "none", ""


def _assert_field_error(raw: object, expected: str) -> None:
    kind, message = _field_outcome(raw)
    assert kind == "integrity"
    leaked = _OUTSIDE_DIGITS in message
    assert not leaked
    assert "OverflowError" not in message
    assert message == expected


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("idle_days", _IDLE),
        ("half_life_days", _HALF),
        ("score_threshold", _SCORE),
        ("strength_threshold", _STRENGTH),
    ],
)
def test_out_of_range_integer_names_the_field(field: str, expected: str) -> None:
    _assert_field_error(_preference(field, 10**309), expected)


def test_negative_idle_days_outside_float_range_names_the_field() -> None:
    _assert_field_error(_preference("idle_days", -(10**309)), _IDLE)


def test_idle_days_within_float_range_stays_finite() -> None:
    table = parse_tier_table(_preference("idle_days", 10**308))
    stored = table.by_type["preference"].idle_days
    assert stored is not None
    assert math.isfinite(stored)
    assert stored > 0


def test_strength_threshold_within_float_range_outside_unit_interval() -> None:
    kind, message = _field_outcome(_preference("strength_threshold", 10**308))
    assert kind == "integrity"
    assert "OverflowError" not in message
    echoed = str(10**308) in message
    assert not echoed
    assert message == _STRENGTH


def _idle_yaml(digits: str, *, vault: bool) -> str:
    indent = "  " if vault else ""
    lines = []
    if vault:
        lines.append("tier_decay:")
    lines.append(f"{indent}by_type:")
    lines.append(f"{indent}  preference:")
    lines.append(f"{indent}    idle_days: {digits}")
    return "\n".join(lines) + "\n"


def _init_vault(vault: Path) -> Path:
    Repository(vault).init()
    return vault / "vault.yaml"


def _prepare(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """Return a bad vault, a clean vault, a bad table file, and a temp home."""

    home = tmp_path / "home"
    home.mkdir()
    bad_vault = tmp_path / "bad-vault"
    config = _init_vault(bad_vault)
    existing = config.read_text(encoding="utf-8")
    if not existing.endswith("\n"):
        existing += "\n"
    config.write_text(existing + _idle_yaml(_OUTSIDE_DIGITS, vault=True), encoding="utf-8")
    clean_vault = tmp_path / "clean-vault"
    _init_vault(clean_vault)
    table = tmp_path / "table.yaml"
    table.write_text(_idle_yaml(_OUTSIDE_DIGITS, vault=False), encoding="utf-8")
    return bad_vault, clean_vault, table, home


def _run_tiers(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    code = (
        "import sys\n"
        "from memfw.cli import app\n"
        f"sys.argv = ['memfw', '--now', '{_NOW}', *sys.argv[1:]]\n"
        "app()\n"
    )
    env = os.environ.copy()
    for key in _PROXY_KEYS:
        env.pop(key, None)
    env["HOME"] = str(home)
    env["XDG_CACHE_HOME"] = str(home)
    env["XDG_CONFIG_HOME"] = str(home)
    env["XDG_DATA_HOME"] = str(home)
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_cli(result: subprocess.CompletedProcess[str], *paths: Path) -> None:
    assert result.returncode == 1
    stdout_leaked = _OUTSIDE_DIGITS in result.stdout
    assert not stdout_leaked
    stdout_empty = result.stdout == ""
    assert stdout_empty
    stderr = result.stderr
    has_overflow = "OverflowError" in stderr
    assert not has_overflow
    has_integrity = "IntegrityError:" in stderr
    assert has_integrity
    # Rich wraps the final IntegrityError line. Join wrapped lines, keep the sentence.
    flat = " ".join(stderr.split())
    has_sentence = _IDLE in flat
    assert has_sentence
    leaked = _OUTSIDE_DIGITS in stderr
    assert not leaked
    collapsed = "".join(stderr.split())
    for path in paths:
        for candidate in (path, path.resolve()):
            needle = "".join(str(candidate).split())
            present = needle in collapsed
            assert not present


def test_cli_vault_run_dry_run_rejects_out_of_range_idle_days(tmp_path: Path) -> None:
    bad_vault, _clean, _table, home = _prepare(tmp_path)
    result = _run_tiers(home, "tiers", "run", "--dry-run", "--root", str(bad_vault))
    _assert_cli(result, bad_vault, bad_vault / "vault.yaml")


def test_cli_vault_plan_json_rejects_out_of_range_idle_days(tmp_path: Path) -> None:
    bad_vault, _clean, _table, home = _prepare(tmp_path)
    result = _run_tiers(home, "tiers", "plan", "--json", "--root", str(bad_vault))
    _assert_cli(result, bad_vault, bad_vault / "vault.yaml")


def test_cli_table_plan_json_rejects_out_of_range_idle_days(tmp_path: Path) -> None:
    _bad, clean_vault, table, home = _prepare(tmp_path)
    result = _run_tiers(
        home,
        "tiers",
        "plan",
        "--json",
        "--root",
        str(clean_vault),
        "--table",
        str(table),
    )
    _assert_cli(result, clean_vault, clean_vault / "vault.yaml", table)
