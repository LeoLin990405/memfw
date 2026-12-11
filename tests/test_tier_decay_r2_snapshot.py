"""``_tier_plan_payload`` must snapshot ``list()`` and ``events()`` once.

A later ``list()`` that drops ``old-hot`` must not be able to disagree with
``would_cool``. A later ``events()`` that returns nothing must not be read.
"""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from memfw.cli import _tier_plan_payload
from memfw.core.errors import IntegrityError
from memfw.core.repository import Repository
from memfw.tiers import load_tier_snapshot
from memfw.tiers.table import parse_tier_table

NOW = datetime(2026, 6, 1, tzinfo=UTC)
OLD_HOT = "old-hot"

TABLE = parse_tier_table({"enabled": True, "by_type": {"preference": {"idle_days": 150}}})


def _clock(days_ago: int):
    when = NOW - timedelta(days=days_ago)
    return lambda: when


def _file_sha256(root: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = Path(dirpath) / name
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            found[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return found


def _vault(tmp_path: Path) -> tuple[Path, Repository]:
    root = tmp_path / "vault"
    Repository(root, clock=_clock(0)).init()
    Repository(root, clock=_clock(100)).add(
        "SYNTH_TITLE_MARKER",
        "SYNTH_BODY_MARKER",
        memory_id=OLD_HOT,
        actor="human",
    )
    return root, Repository(root, clock=_clock(0))


class _SnapshotRepository:
    """Count reads. Calls 1 and 2 see the vault; call 3+ omits ``old-hot``."""

    def __init__(self, repository: Repository, *, empty_events_on_second: bool = False) -> None:
        self._repository = repository
        self.lists = 0
        self.event_reads = 0
        self._empty_events_on_second = empty_events_on_second

    def list(self):
        self.lists += 1
        documents = self._repository.list()
        if self.lists >= 3:
            return [doc for doc in documents if doc.id != OLD_HOT]
        return documents

    def events(self):
        self.event_reads += 1
        if self._empty_events_on_second and self.event_reads == 2:
            return []
        return self._repository.events()

    def __getattr__(self, name: str):
        return getattr(self._repository, name)


def _plan(proxy: _SnapshotRepository) -> dict:
    return _tier_plan_payload(
        proxy,
        now=NOW,
        idle_days=30,
        table=TABLE,
        table_source="file",
    )


def test_tier_plan_payload_uses_one_snapshot(tmp_path: Path) -> None:
    root, repository = _vault(tmp_path)
    proxy = _SnapshotRepository(repository)
    before = _file_sha256(root)
    payload = _plan(proxy)
    after = _file_sha256(root)

    assert proxy.lists == 1
    assert proxy.event_reads == 1
    assert OLD_HOT in payload["would_cool"]["ids"]
    assert sum(row["count"] for row in payload["by_bucket"]) >= 1
    assert OLD_HOT not in payload["exempt_anchor"]["ids"]
    assert after == before


def test_second_events_read_cannot_drop_the_cool_decision(tmp_path: Path) -> None:
    _root, repository = _vault(tmp_path)
    proxy = _SnapshotRepository(repository, empty_events_on_second=True)
    payload = _plan(proxy)

    assert proxy.event_reads == 1
    assert OLD_HOT in payload["would_cool"]["ids"]


def test_moving_log_stops_after_three_reads() -> None:
    """A log that changes on every read is a config error, not a mixed snapshot."""

    class _Moving:
        def __init__(self) -> None:
            self.size = 1
            self.events_path = self
            self.pending_path = self

        def exists(self) -> bool:
            return True

        def stat(self) -> SimpleNamespace:
            return SimpleNamespace(st_size=self.size, st_mtime_ns=1)

        def events(self) -> list[object]:
            return []

        def list(self) -> list[object]:
            self.size += 1
            return []

    with pytest.raises(IntegrityError, match="tier plan snapshot changed while reading"):
        load_tier_snapshot(_Moving())
