"""Pin the notebook catalog clock for tests that write a fixed-date snapshot.

The notebook recall tests write a snapshot with a fixed ``synced_at`` and then
recall through the real provider. The provider compares ``synced_at`` with its
clock: past ``max_age_hours`` (default 168 h) it reports
``unavailable:index_stale`` and returns no rows, by design. With the wall
clock those tests passed for seven days after the fixture date and then failed
for good (on 2026-12-10, every notebook row disappeared from recall).

``pin_notebook_clock`` sets the clock through the provider's own test seam
(``MEMFW_TESTING=1`` plus ``MEMFW_TEST_NOW``, see
``memfw_adapter_notebook_catalog.config.resolve_testing_now``), one hour after
``SNAPSHOT_SYNCED_AT``: fresh, below both the 48 h stale mark and the 168 h
expiry. Nothing else changes; the freshness check still runs on every recall.
"""

from __future__ import annotations

import pytest

SNAPSHOT_SYNCED_AT = "2026-12-03T05:00:00Z"
PINNED_NOW = "2026-12-03T06:00:00Z"  # SNAPSHOT_SYNCED_AT + 1 h


def pin_notebook_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the notebook provider read ``PINNED_NOW`` instead of the wall clock."""

    monkeypatch.setenv("MEMFW_TESTING", "1")
    monkeypatch.setenv("MEMFW_TEST_NOW", PINNED_NOW)
