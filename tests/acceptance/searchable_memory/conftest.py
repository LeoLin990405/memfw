"""Pytest entry for the searchable-memory acceptance suite.

The fixtures and helpers live in ``searchable_memory_support`` -- a module
name no other suite uses -- so this suite and another suite that also keeps
a plain ``conftest.py`` can be collected in one pytest run, in either order.
The test module imports from that support module; this file only hands the
fixtures to pytest.
"""

from __future__ import annotations

import pytest

pytest.register_assert_rewrite("searchable_memory_support")

from searchable_memory_support import memory_bytes, synthetic_vault  # noqa: E402,F401
