"""int082b status M-1: ``memfw.cli`` binds ``UsageError`` without a type-only
ignore, and both runtime branches (Typer's vendored Click, external Click) work."""

from __future__ import annotations

import subprocess
import sys


def _run(code: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=True,
    )
    return result.stdout.strip()


def test_vendored_click_usage_error_is_preferred() -> None:
    out = _run(
        "import memfw.cli as c, typer._click.exceptions as e; "
        "print(c.UsageError is e.UsageError)"
    )
    assert out == "True"


def test_external_click_fallback_when_typer_has_no_vendored_click() -> None:
    out = _run(
        "import sys, typer; sys.modules['typer._click.exceptions'] = None; "
        "import click.exceptions as e, memfw.cli as c; "
        "print(c.UsageError is e.UsageError)"
    )
    assert out == "True"


def test_no_type_ignore_left_on_the_usage_error_import() -> None:
    from pathlib import Path

    import memfw.cli

    head = Path(memfw.cli.__file__).read_text(encoding="utf-8").split("from . import", 1)[0]
    assert "UsageError  # type: ignore" not in head
