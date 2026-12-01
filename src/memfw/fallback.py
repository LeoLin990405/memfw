"""Public fallback switch. The function object lives in ``memfw.ports``.

``memfw.recall`` must not import this module. It reaches ``forced`` through
``recall/_ports.py``. See ``contracts/fallback-switch-v1.md``.
"""

from __future__ import annotations

from memfw.ports.fallback import forced as forced

__all__ = ["forced"]
