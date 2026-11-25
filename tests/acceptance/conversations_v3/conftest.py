"""Pytest entry for the conversations-v3 acceptance suite.

The fixtures and helpers live in ``conversations_v3_support`` -- a module
name no other suite uses -- so this suite and another suite that also keeps
a plain ``conftest.py`` can be collected in one pytest run, in either order.
The test module imports from that same support module, so the reader
registry bookkeeping that ``register_reader`` writes and the autouse
``_restore_reader_registry`` fixture undoes is one list, not two copies.
"""

from __future__ import annotations

import pytest

pytest.register_assert_rewrite("conversations_v3_support")

from conversations_v3_support import (  # noqa: E402,F401
    _restore_reader_registry,
    synthetic_home,
)
