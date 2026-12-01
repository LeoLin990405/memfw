"""Parked 0.7.0 acceptance suite: the write-gate shadow mode (indicator 4).

The write gate (``memfw.ports.write_gate`` / ``memfw.meta``) belongs to 0.7.0
and was not merged into 0.6.0, so this suite is not part of the 0.6.0
acceptance set.  ``test_write_gate_shadow.py`` was moved here byte for byte
from ``tests/acceptance/recall_060/``; nothing in it was edited.

Every test collected from this directory is skipped.  To restore the suite for
0.7.0, delete this conftest (or the hook below) and refreeze MANIFEST.sha256.
"""

from __future__ import annotations

from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_REASON = "0.7.0 write-gate，未进 0.6.0"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        if Path(str(item.fspath)).resolve().parent == _HERE:
            item.add_marker(pytest.mark.skip(reason=_REASON))
