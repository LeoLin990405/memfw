"""Read-only lexical ontology queries over the metadata-only catalog.

This is deliberately a small query layer, not a second graph index. It reuses
``memfw.ontology``'s normalisation, ``AliasIndex`` and ``merged_into`` walk,
then matches only authoritative/derived ``about`` links from memories and
notes. In particular, ``broader`` and ``narrower`` are never traversed.

The lexical match is an approximation: whole query text and whitespace terms
are tried exactly as the legacy alias channel does; ambiguous aliases and
candidate concepts have no winner. Source tenant filtering here is only an
early bound. Live resolvers and recall policy remain responsible for final
kind, tenant, privacy, source, status, temporal and tombstone admission.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from memfw_catalog_contract.models import Tombstone  # type: ignore[import-untyped]

if TYPE_CHECKING:
    from memfw.ontology.model import Concept, Label

MAX_QUERY_LIMIT = 200


class CatalogQueryError(ValueError):
    """A fixed, non-sensitive catalog read failure."""

    def __init__(self, reason: Literal["missing", "corrupt", "stale", "tombstones"]) -> None:
        super().__init__(f"catalog query: {reason}")
        self.reason = reason


@dataclass(frozen=True, slots=True)
class CatalogStatus:
    generation: int
    authority_head: str


@dataclass(frozen=True, slots=True)
class AboutHit:
    """One deduplicated source ref; metadata only, never object text."""

    ref: str
    kind: Literal["memory", "note"]
    concept: str
    label: str
    score: float
    tenant: str
    privacy: str


@dataclass(frozen=True, slots=True)
class AboutResult:
    hits: tuple[AboutHit, ...]
    ambiguities: tuple[Mapping[str, object], ...]
    generation: int
    authority_head: str


def _path(database: str | os.PathLike[str]) -> Path:
    path = Path(database).absolute()
    if path.is_symlink() or not path.is_file():
        raise CatalogQueryError("missing")
    return path


def _status(connection: sqlite3.Connection) -> CatalogStatus:
    try:
        row = connection.execute(
            "SELECT generation, authority_head, status FROM projections WHERE name = 'shadow'"
        ).fetchone()
    except sqlite3.Error as exc:
        raise CatalogQueryError("corrupt") from exc
    if row is None:
        raise CatalogQueryError("corrupt")
    if str(row[2]) != "ok":
        raise CatalogQueryError("stale")
    try:
        return CatalogStatus(generation=int(row[0]), authority_head=str(row[1]))
    except (TypeError, ValueError) as exc:
        raise CatalogQueryError("corrupt") from exc


def _labels(value: object) -> tuple[Label, ...]:
    from memfw.ontology.model import Label

    if not isinstance(value, list):
        raise ValueError("alt_labels must be a list")
    labels: list[Label] = []
    for item in value:
        if isinstance(item, str):
            labels.append(Label(item))
        elif (
            isinstance(item, dict)
            and set(item) <= {"label", "scope"}
            and isinstance(item.get("label"), str)
            and isinstance(item.get("scope", ""), str)
        ):
            labels.append(Label(item["label"], item.get("scope", "")))
        else:
            raise ValueError("invalid scoped label")
    return tuple(labels)


def _concepts(connection: sqlite3.Connection) -> dict[str, Concept]:
    from memfw.ontology.model import Concept

    try:
        rows = connection.execute(
            "SELECT ref, metadata FROM objects WHERE kind = 'concept' ORDER BY ref"
        ).fetchall()
    except sqlite3.Error as exc:
        raise CatalogQueryError("corrupt") from exc
    concepts: dict[str, Concept] = {}
    try:
        for row in rows:
            metadata = json.loads(str(row[1]))
            if not isinstance(metadata, dict):
                raise ValueError("concept metadata must be an object")
            same_as = metadata.get("same_as", [])
            if not isinstance(same_as, list) or any(not isinstance(x, str) for x in same_as):
                raise ValueError("same_as must be a string list")
            merged = metadata.get("merged_into")
            if merged is not None and not isinstance(merged, str):
                raise ValueError("merged_into must be a string or null")
            concepts[str(row[0])] = Concept(
                oid=str(row[0]),
                class_name="Concept",
                pref_label=str(metadata.get("pref_label") or ""),
                alt_labels=_labels(metadata.get("alt_labels", [])),
                same_as=tuple(same_as),
                status=str(metadata.get("status") or "candidate"),
                merged_into=merged or None,
            )
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise CatalogQueryError("corrupt") from exc
    return concepts


class CatalogQuery:
    """One read-only catalog location; every operation opens a fresh RO connection."""

    def __init__(self, database: str | os.PathLike[str]) -> None:
        self.database = Path(database).absolute()

    def _connect(self) -> sqlite3.Connection:
        path = _path(self.database)
        try:
            uri = f"{path.as_uri()}?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=5)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            return connection
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise CatalogQueryError("corrupt") from exc

    def status(self) -> CatalogStatus:
        """Return the fresh shadow generation, refusing missing/corrupt/stale state."""

        connection = self._connect()
        try:
            return _status(connection)
        finally:
            connection.close()

    @staticmethod
    def _read_active_tombstones(connection: sqlite3.Connection) -> dict[str, Tombstone]:
        """Read and validate markers on the caller's existing transaction snapshot."""

        try:
            rows = connection.execute("SELECT ref, reason, time FROM tombstones").fetchall()
            latest: dict[str, Tombstone] = {}
            for ref, reason, stamp in rows:
                marker = Tombstone(ref=ref, reason=reason, time=stamp)
                key = str(marker.ref)
                previous = latest.get(key)
                if previous is None or marker.time >= previous.time:
                    latest[key] = marker
            return latest
        except (sqlite3.Error, TypeError, ValueError, OverflowError) as exc:
            raise CatalogQueryError("tombstones") from exc

    def active_tombstones(self) -> dict[str, Tombstone]:
        """Return the latest validated active marker per ref from one RO snapshot.

        The catalog stores active markers only. Multiple retained events for a
        ref are folded by their validated event time, never by SQLite row order.
        Table read and marker validation failures use one fixed reason so the
        recall adapter can fail closed without depending on ``memfw.core``.
        """

        connection = self._connect()
        try:
            try:
                connection.execute("BEGIN")
            except sqlite3.Error as exc:
                raise CatalogQueryError("tombstones") from exc
            _status(connection)
            return self._read_active_tombstones(connection)
        finally:
            connection.close()

    def about(
        self,
        query: str,
        *,
        tenant: str = "",
        scope: str = "",
        limit: int = 10,
        exclude_tombstoned: bool = False,
    ) -> AboutResult:
        """Resolve labels and return bounded, deterministic memory/note refs.

        With ``exclude_tombstoned``, status, markers, concepts and links share
        one explicit read transaction. The first status SELECT establishes the
        snapshot; filtering happens before the final limit is applied.
        """

        if not isinstance(query, str) or not query.strip():
            raise ValueError("query required")
        if not isinstance(tenant, str) or not isinstance(scope, str):
            raise ValueError("tenant and scope must be strings")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        if not isinstance(exclude_tombstoned, bool):
            raise ValueError("exclude_tombstoned must be a bool")
        limit = min(limit, MAX_QUERY_LIMIT)
        connection = self._connect()
        try:
            if exclude_tombstoned:
                try:
                    connection.execute("BEGIN")
                except sqlite3.Error as exc:
                    raise CatalogQueryError("tombstones") from exc
            status = _status(connection)
            tombstones = self._read_active_tombstones(connection) if exclude_tombstoned else {}
            concepts = _concepts(connection)
            # Reuse the exact production projection and query/merge semantics;
            # no catalog-specific alias or redirect implementation is introduced.
            from memfw.ontology.expand import _query_oids
            from memfw.ontology.model import _resolve, project_aliases

            wanted, ambiguities = _query_oids(query, project_aliases(concepts), scope=scope)
            if not wanted:
                return AboutResult((), tuple(ambiguities), status.generation, status.authority_head)
            try:
                rows = connection.execute(
                    """
                    SELECT links.src, links.dst, links.origin,
                           objects.kind, objects.tenant, objects.privacy
                    FROM links
                    JOIN objects ON objects.ref = links.src
                    WHERE links.relation = 'about'
                      AND links.origin != 'candidate'
                      AND objects.kind IN ('memory', 'note')
                      AND objects.tenant = ?
                    ORDER BY objects.kind, links.src, links.dst, links.origin
                    """,
                    (tenant,),
                ).fetchall()
            except sqlite3.Error as exc:
                raise CatalogQueryError("corrupt") from exc

            match_order = {oid: index for index, (oid, _label) in enumerate(wanted.values())}
            labels = {oid: label for oid, label in wanted.values()}
            best: dict[str, AboutHit] = {}
            for row in rows:
                ref = str(row[0])
                if ref in tombstones:
                    continue
                resolved = _resolve(str(row[1]), concepts)
                if resolved not in match_order:
                    continue
                order = match_order[resolved]
                kind = str(row[3])
                if kind not in {"memory", "note"}:
                    continue  # defence in depth: the SQL already restricts source kinds
                hit = AboutHit(
                    ref=ref,
                    kind=kind,  # type: ignore[arg-type]
                    concept=resolved,
                    label=labels[resolved],
                    score=1.0 / (order + 1),
                    tenant=str(row[4]),
                    privacy=str(row[5]),
                )
                previous = best.get(hit.ref)
                if previous is None or (order, hit.concept) < (
                    match_order[previous.concept],
                    previous.concept,
                ):
                    best[hit.ref] = hit
            ordered = sorted(
                best.values(),
                key=lambda hit: (
                    match_order[hit.concept],
                    0 if hit.kind == "memory" else 1,
                    hit.ref,
                ),
            )
            return AboutResult(
                tuple(ordered[:limit]),
                tuple(ambiguities),
                status.generation,
                status.authority_head,
            )
        finally:
            connection.close()


def query_about(
    database: str | os.PathLike[str],
    query: str,
    *,
    tenant: str = "",
    scope: str = "",
    limit: int = 10,
    exclude_tombstoned: bool = False,
) -> AboutResult:
    """Functional wrapper for callers that do not need to retain a query object."""

    return CatalogQuery(database).about(
        query,
        tenant=tenant,
        scope=scope,
        limit=limit,
        exclude_tombstoned=exclude_tombstoned,
    )


__all__ = [
    "MAX_QUERY_LIMIT",
    "AboutHit",
    "AboutResult",
    "CatalogQuery",
    "CatalogQueryError",
    "CatalogStatus",
    "query_about",
]
