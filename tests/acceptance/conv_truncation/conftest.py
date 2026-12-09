"""Pytest entry for the conversation-summary-truncation acceptance suite.

The fixtures and helpers live in ``conv_truncation_support`` -- a module name
no other suite uses -- so this suite and another suite that also keeps a plain
``conftest.py`` can be collected in one pytest run, in either order.
"""

from __future__ import annotations

import pytest

pytest.register_assert_rewrite("conv_truncation_support")

from conv_truncation_support import (  # noqa: E402,F401
    _allow_loopback_sockets,
    _isolate_credentials,
    _restore_reader_registry,
    fake_endpoint,
    worker_setup,
)
