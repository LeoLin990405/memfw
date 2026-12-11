"""int082b status M-1: ``memfw.cli`` binds ``UsageError`` without a type-only
ignore, and both runtime branches (Typer's vendored Click, external Click) work."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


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


def test_external_click_fallback_when_typer_has_no_vendored_click(tmp_path: Path) -> None:
    # Typer 0.29+ vendors Click and no longer installs it, so ``click`` may be
    # absent. A minimal stand-in ``click.exceptions`` sits at the END of
    # sys.path: a real Click, when installed, still wins; when it is missing,
    # the stand-in proves the fallback branch imports ``click.exceptions``.
    fallback = tmp_path / "fallback"
    (fallback / "click").mkdir(parents=True)
    (fallback / "click" / "__init__.py").write_text("", encoding="utf-8")
    (fallback / "click" / "exceptions.py").write_text(
        "class UsageError(Exception):\n    pass\n", encoding="utf-8"
    )
    out = _run(
        "import sys, typer; sys.modules['typer._click.exceptions'] = None; "
        f"sys.path.append({str(fallback)!r}); "
        "import click.exceptions as e, memfw.cli as c; "
        "print(c.UsageError is e.UsageError, c.UsageError.__module__)"
    )
    assert out == "True click.exceptions"


def test_no_type_ignore_left_on_the_usage_error_import() -> None:
    import memfw.cli

    head = Path(memfw.cli.__file__).read_text(encoding="utf-8").split("from . import", 1)[0]
    assert "UsageError  # type: ignore" not in head
