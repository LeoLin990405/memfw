"""Read-only recall provider over local notebook catalog snapshots."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from ._ports import (
    AdapterSpec,
    Availability,
    Candidate,
    ProviderUnavailable,
    RecallBudget,
)
from .config import (
    DEFAULT_NAME,
    NotebookCatalogConfig,
    build_notebook_url,
    parse_config,
    resolve_testing_now,
)
from .matcher import CatalogIndex, MatchedNotebook
from .snapshot import (
    LoadedSnapshot,
    SnapshotError,
    SnapshotMeta,
    load_snapshot,
    parse_iso_utc,
    read_snapshot_meta,
    snapshot_stat_key,
)


def _default_clock() -> datetime:
    return resolve_testing_now(env_var="MEMFW_TEST_NOW")


class NotebookCatalogProvider:
    """Read-only recall provider returning notebook pointer rows (never body text)."""

    def __init__(
        self,
        config: NotebookCatalogConfig,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.name = config.name
        self._clock: Callable[[], datetime] = clock if clock is not None else _default_clock
        self._lock = threading.Lock()
        self._cached_key: tuple[int, int, int, int, int, int] | None = None
        self._cached_snapshot: LoadedSnapshot | None = None
        self._cached_index: CatalogIndex | None = None

    def _age_hours(self, meta: SnapshotMeta) -> float:
        synced = parse_iso_utc(meta.synced_at)
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        else:
            now = now.astimezone(UTC)
        return max(0.0, (now - synced).total_seconds() / 3600.0)

    def _read_fresh_snapshot(self) -> tuple[LoadedSnapshot, CatalogIndex, bool]:
        """Load or reuse cached snapshot and verify freshness against ``max_age_hours``."""

        snapshot_dir = self.config.snapshot_dir
        if snapshot_dir is None:
            raise ProviderUnavailable("unavailable", code="unavailable")

        try:
            meta = read_snapshot_meta(snapshot_dir)
            stat_key = snapshot_stat_key(snapshot_dir, meta)
            age_hours = self._age_hours(meta)
        except SnapshotError:
            raise ProviderUnavailable("unavailable", code="unavailable") from None

        if age_hours > self.config.max_age_hours:
            raise ProviderUnavailable("index_stale", code="index_stale")

        is_stale = age_hours > self.config.stale_after_hours

        with self._lock:
            if (
                self._cached_key == stat_key
                and self._cached_snapshot is not None
                and self._cached_snapshot.meta == meta
                and self._cached_index is not None
            ):
                return self._cached_snapshot, self._cached_index, is_stale

        try:
            loaded = load_snapshot(snapshot_dir)
        except SnapshotError:
            raise ProviderUnavailable("unavailable", code="unavailable") from None

        # Re-check freshness on the loaded meta in case a concurrent atomic replace occurred.
        try:
            loaded_age = self._age_hours(loaded.meta)
        except SnapshotError:
            raise ProviderUnavailable("unavailable", code="unavailable") from None
        if loaded_age > self.config.max_age_hours:
            raise ProviderUnavailable("index_stale", code="index_stale")
        is_stale = loaded_age > self.config.stale_after_hours

        index = CatalogIndex(loaded.notebooks)
        with self._lock:
            self._cached_key = loaded.stat_key
            self._cached_snapshot = loaded
            self._cached_index = index
        return loaded, index, is_stale

    def available(self) -> Availability:
        """Report whether a readable, non-expired snapshot is present."""

        snapshot_dir = self.config.snapshot_dir
        if snapshot_dir is None:
            return Availability.missing("unavailable")

        try:
            meta = read_snapshot_meta(snapshot_dir)
            snapshot_stat_key(snapshot_dir, meta)
            age_hours = self._age_hours(meta)
        except SnapshotError:
            return Availability.missing("unavailable")
        if age_hours > self.config.max_age_hours:
            return Availability.missing("index_stale")
        return Availability.ok()

    def _query_matches(
        self,
        query: str,
        *,
        limit: int,
        tenant: str,
    ) -> tuple[LoadedSnapshot, list[MatchedNotebook], bool]:
        loaded, index, is_stale = self._read_fresh_snapshot()
        # Catalog snapshots belong to the default empty tenant only (fail closed).
        if tenant != "":
            return loaded, [], is_stale
        if limit <= 0 or not query or not query.strip():
            return loaded, [], is_stale
        matches = index.search(query, limit=limit)
        return loaded, matches, is_stale

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: datetime | None,
    ) -> tuple[Candidate, ...]:
        """``RecallProvider`` protocol entry returning ref-only candidates (no body text)."""

        del budget, as_of
        _loaded, matches, _is_stale = self._query_matches(query, limit=limit, tenant=tenant)
        return tuple(
            Candidate(
                ref=match.notebook.name,
                ref_kind="path",
                score=match.score,
                provider=self.name,
                rank=rank,
            )
            for rank, match in enumerate(matches, start=1)
        )

    def search_pointers(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: datetime | None,
    ) -> tuple[dict[str, Any], ...]:
        """Return notebook pointer rows without body text for recall fusion."""

        del budget, as_of
        loaded, matches, is_stale = self._query_matches(query, limit=limit, tenant=tenant)
        synced_at = loaded.meta.synced_at
        rows: list[dict[str, Any]] = []
        for match in matches:
            nb = match.notebook
            row: dict[str, Any] = {
                "source": self.name,
                "title": nb.display_name or nb.name,
                "matched_sources": list(match.matched_sources),
                "synced_at": synced_at,
                "stale": bool(is_stale),
                "score": match.score,
                "okf": {"privacy": self.config.privacy},
            }
            url = build_notebook_url(self.config.link_template, nb.name)
            if url is not None:
                row["url"] = url
            rows.append(row)
        return tuple(rows)


def factory(settings: Mapping[str, Any] | None = None) -> NotebookCatalogProvider:
    """Construct a ``NotebookCatalogProvider`` from validated adapter options."""

    return NotebookCatalogProvider(parse_config(settings))


SPEC = AdapterSpec(
    name=DEFAULT_NAME,
    kind="recall",
    factory=factory,
    version="0.1.0",
    source="memfw",
    license="Apache-2.0",
)

__all__ = ["NotebookCatalogProvider", "SPEC", "factory"]
