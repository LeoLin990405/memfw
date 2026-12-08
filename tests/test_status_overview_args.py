"""Argument errors of ``memfw status``: v0.8.0 parity and strict numbers.

Ruling I-4: only an invocation that names ``--full`` or a full-only option
(``--probe``, ``--watch``, ``--deadline-ms``, ``--runs``, also as
``--opt=value``; tokens after ``--`` do not count) uses the overview's
one-line ``error: <code>`` contract. Any other usage error is Click's own
rendering, byte for byte as in v0.8.0.

The golden bytes below were produced by the v0.8.0 tree (tag v0.8.0, object
d00467a8, commit 9f8ecc93) and by fe5e8882 with the same interpreter, both
byte-identical, in a subprocess with ``COLUMNS=80``, ``NO_COLOR=1``,
``TERM=dumb`` and ``prog_name='memfw'``; the tests rerun this tree under the
same conditions. Ruling M3: numeric values must match ``^[0-9]+$`` (ASCII).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from memfw.cli import app

_USAGE = "Usage: memfw status [OPTIONS]\nTry 'memfw status --help' for help.\n"
_TOP = "╭─ Error ──────────────────────────────────────────────────────────────────────╮\n"
_BOTTOM = "╰──────────────────────────────────────────────────────────────────────────────╯\n"

V080_STDERR = {
    "bogus": (
        _USAGE + _TOP
        + "│ No such option: --bogus                                                      │\n"
        + _BOTTOM
    ),
    "json_extra": (
        _USAGE + _TOP
        + "│ Got unexpected extra argument(s) (extra)                                     │\n"
        + _BOTTOM
    ),
    "root_missing": (
        _TOP
        + "│ Option '--root' requires an argument.                                        │\n"
        + _BOTTOM
    ),
    # A near miss still suggests v0.8.0's options, never an overview-only one.
    "jso": (
        _USAGE + _TOP
        + "│ No such option: --jso (Possible options: --json)                             │\n"
        + _BOTTOM
    ),
    # Audit r5 I-2: removing overview-only names after Click chose its three
    # closest matches dropped ``--help`` here; v0.8.0's own matches stay.
    "po": (
        _USAGE + _TOP
        + "│ No such option: --po (Possible options: --help, --json, --root)              │\n"
        + _BOTTOM
    ),
    "pr": (
        _USAGE + _TOP
        + "│ No such option: --pr (Possible options: --help, --root)                      │\n"
        + _BOTTOM
    ),
    "oe": (
        _USAGE + _TOP
        + "│ No such option: --oe (Possible options: --help, --json, --root)              │\n"
        + _BOTTOM
    ),
    "prosn": (
        _USAGE + _TOP
        + "│ No such option: --prosn (Possible options: --json, --root)                   │\n"
        + _BOTTOM
    ),
    "lrone": (
        _USAGE + _TOP
        + "│ No such option: --lrone (Possible options: --json, --root)                   │\n"
        + _BOTTOM
    ),
    # ``--full`` after ``--`` is an extra argument, not the overview contract.
    "dashdash_full": (
        _USAGE + _TOP
        + "│ Got unexpected extra argument(s) (--full)                                    │\n"
        + _BOTTOM
    ),
}
V080_ARGS = {
    "bogus": ["--bogus"],
    "json_extra": ["--json", "extra"],
    "root_missing": ["--root"],
    "jso": ["--jso"],
    "dashdash_full": ["--", "--full"],
    "po": ["--po"],
    "pr": ["--pr"],
    "oe": ["--oe"],
    "prosn": ["--prosn"],
    "lrone": ["--lrone"],
}


def _run_status(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "TMPDIR": str(tmp_path),
        "COLUMNS": "80",
        "LINES": "24",
        "NO_COLOR": "1",
        "TERM": "dumb",
        "PYTHONWARNINGS": "ignore",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    return subprocess.run(
        [sys.executable, "-c", "from memfw.cli import app; app(prog_name='memfw')",
         "status", *args],
        env=env, cwd=tmp_path, capture_output=True, timeout=60, check=False,
    )


@pytest.mark.parametrize("case", sorted(V080_ARGS))
def test_usage_errors_without_full_match_v080_bytes(tmp_path: Path, case: str) -> None:
    result = _run_status(tmp_path, *V080_ARGS[case])
    assert result.returncode == 2
    assert result.stdout == b""
    assert result.stderr == V080_STDERR[case].encode()


@pytest.mark.parametrize(
    ("options", "code"),
    [
        (["--full", "--bogus"], "invalid_status_arguments"),
        (["--full", "--json", "extra"], "invalid_status_arguments"),
        (["--full", "--root"], "invalid_status_arguments"),
        (["--full=yes"], "invalid_status_arguments"),
        (["--probe", "--bogus"], "invalid_status_arguments"),
        (["--bogus", "--probe"], "invalid_status_arguments"),
        (["--json", "extra", "--runs", "3"], "invalid_status_arguments"),
        (["--json", "extra", "--runs=3"], "invalid_status_arguments"),
        (["--deadline-ms=5000", "--bogus"], "invalid_status_arguments"),
        (["--watch=5", "--bogus"], "invalid_status_arguments"),
        (["--watch", "--bogus"], "invalid_status_arguments"),
    ],
)
def test_full_contract_errors_stay_one_line(options: list[str], code: str) -> None:
    result = CliRunner().invoke(app, ["status", *options], env={"FORCE_COLOR": "1"})
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == f"error: {code}\n"


@pytest.mark.parametrize("options", [["--root=--full", "extra"], ["--root", "--watch", "x"]])
def test_full_option_as_root_value_keeps_click_rendering(options: list[str]) -> None:
    result = CliRunner().invoke(app, ["status", *options], env={"NO_COLOR": "1"})
    assert result.exit_code == 2
    assert result.stdout == ""
    assert "Got unexpected extra argument(s)" in result.stderr
    assert "error: invalid" not in result.stderr


_LAX_NUMBERS = ["1_000", "１０００", " 5000", "5000 ", "+5000", "5000\n", "٥", ""]


@pytest.mark.parametrize("value", _LAX_NUMBERS)
@pytest.mark.parametrize(
    ("option", "code"),
    [
        ("--deadline-ms", "invalid_deadline_ms"),
        ("--runs", "invalid_runs"),
        ("--watch", "invalid_watch"),
    ],
)
@pytest.mark.parametrize("attached", [False, True])
def test_numeric_options_accept_only_ascii_digits(
    option: str, code: str, value: str, attached: bool,
) -> None:
    pair = [f"{option}={value}"] if attached else [option, value]
    result = CliRunner().invoke(app, ["status", "--full", *pair])
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == f"error: {code}\n"


@pytest.mark.parametrize(
    "options",
    [
        ["--deadline-ms", "0050"],
        ["--runs=007"],
        ["--watch", "05"],
    ],
)
def test_ascii_digits_with_leading_zeros_are_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str],
) -> None:
    from memfw.runtime import status_overview

    seen: list[dict[str, object]] = []

    def collect(_root: Path, **kwargs: object) -> tuple[dict[str, object], int]:
        seen.append(kwargs)
        return {"generated_at": "synthetic"}, 0

    monkeypatch.setattr(status_overview, "collect_overview", collect)
    monkeypatch.setenv("MEMFW_TESTING", "1")
    monkeypatch.setenv("MEMFW_STATUS_WATCH_FRAMES", "1")
    result = CliRunner().invoke(
        app, ["status", "--full", "--json", "--root", str(tmp_path), *options],
    )
    assert result.exit_code == 0, result.output
    assert len(seen) == 1
    if "--deadline-ms" in options:
        assert seen[0]["deadline_ms"] == 50
    if "--runs=007" in options:
        assert seen[0]["runs"] == 7
