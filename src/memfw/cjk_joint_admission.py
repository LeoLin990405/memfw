"""Admitted memory ids for the CJK joint scoring, cached per vault generation.

``search.fts.cjk_short_scoring: "bm25"`` scores a CJK query over the sections
of the memories the call can return (``MemoryHybridRetriever``: tenant,
source, history/``as_of``, change-event scope and the caller's ``admit``,
a clearance's ``privacy_admits``). Deciding that for every memory reads and
parses every memory file; doing it on every query is what made the joint
scoring slow on the native path (fix-cjk-short-term-scoring, review #2).

This module keeps the *result* of that decision, the set of admitted memory
ids, and nothing else (no text, no metadata), keyed by:

* the vault **generation**: the name and file signature
  ``(st_dev, st_ino, st_mode, st_size, st_mtime_ns, st_ctime_ns)`` of every
  ``memories/*.md`` file, plus the catalog the visibility rule may read
  (``MEMFW_CATALOG_ADMIT_HYBRID``, ``MEMFW_CATALOG_DB`` and the signatures of
  the database file the admission actually opens and of its ``-wal`` file;
  the path goes through ``catalog_admit.catalog_database_path``, the resolver
  ``active_tombstones`` uses: ``~`` expanded, relative paths and symlinks
  resolved). Any memory file written, added, removed or replaced, or any
  catalog write, changes the generation. With the catalog switched on, a
  database that cannot be resolved or signed makes the call compute without
  storing (fail closed);
* the **admission parameters** the caller passes (``key``): tenant, sources,
  ``as_of``/history, event scope and an identity of ``admit`` (the
  clearance and the legacy privacy default). A caller that cannot describe
  its ``admit`` passes ``key=None`` and gets no cache.

A miss computes the set through ``repository.get`` (which reads through the
``runtime.memory_parse_cache`` when the vault has one) and stores it under
the generation it was computed for; a later call whose generation differs
never sees it. A file changed less than ``parse_cache.RACY_WINDOW_NS`` ago
(or a catalog file) makes the set uncacheable for that call, as in
``memfw.core.parse_cache``. A pending transaction admits nothing and is
never cached (every ``get`` would refuse it).

Bounds: at most ``MAX_ENTRIES`` entries (one per root and parameter set; a new
generation replaces the old entry of the same parameters), least recently
used first out. Process-local; nothing is written to disk.
"""

from __future__ import annotations

import hashlib
import os
import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable
from typing import Any

from memfw.core import parse_cache
from memfw.core.models import MemoryDocument

#: Entries kept (each is one frozenset of memory ids).
MAX_ENTRIES = 32
_CATALOG_SWITCH = "MEMFW_CATALOG_ADMIT_HYBRID"
_CATALOG_DB = "MEMFW_CATALOG_DB"


class _Generation:
    """One vault generation: a digest, and whether it may be stored."""

    __slots__ = ("digest", "memory_ids", "settled")

    def __init__(self, digest: bytes, memory_ids: list[str], settled: bool) -> None:
        self.digest = digest
        self.memory_ids = memory_ids
        self.settled = settled


def _signature_or_none(path: str) -> parse_cache.FileSignature | None:
    try:
        return parse_cache.file_signature(os.stat(path))
    except (OSError, ValueError):
        return None


def generation(repository: Any) -> _Generation | None:
    """The current generation of ``repository``'s memories and catalog.

    ``None`` when the memories directory cannot be listed (other than
    missing) or a file vanished between listing and ``stat``: that call
    computes without the cache.
    """

    directory = os.fspath(repository.memories_dir)
    digest = hashlib.blake2b(digest_size=20)
    digest.update(os.fsencode(os.fspath(repository.root)) + b"\0")
    settled = True
    names: list[str] = []
    try:
        with os.scandir(directory) as entries:
            names = sorted(entry.name for entry in entries if entry.name.endswith(".md"))
    except FileNotFoundError:
        names = []
    except (OSError, ValueError):
        return None
    for name in names:
        signature = _signature_or_none(os.path.join(directory, name))
        if signature is None:
            return None
        settled = settled and parse_cache.settled(signature)
        digest.update(os.fsencode(name) + b"\0" + repr(signature).encode() + b"\n")
    switch = os.environ.get(_CATALOG_SWITCH)
    database = os.environ.get(_CATALOG_DB)
    digest.update(repr(("catalog", switch, database)).encode())
    if switch == "1" and database:
        catalog = _catalog_file(database)
        if catalog is None:
            settled = False
        else:
            digest.update(repr(("catalog-file", catalog)).encode())
            for path in (catalog, catalog + "-wal"):
                signature = _signature_or_none(path)
                if signature is None:
                    # The admission cannot read a catalog this call cannot
                    # sign: compute, never store (a missing ``-wal`` is normal).
                    settled = settled and path != catalog
                else:
                    settled = settled and parse_cache.settled(signature)
                digest.update(repr((path, signature)).encode())
    return _Generation(digest.digest(), [name[:-3] for name in names], settled)


def _catalog_file(database: str) -> str | None:
    """The catalog file the admission opens (``catalog_admit.catalog_database_path``)."""

    from memfw.core.catalog_admit import catalog_database_path

    try:
        return os.fspath(catalog_database_path(database))
    except (OSError, RuntimeError, ValueError):
        return None


class AdmittedIdCache:
    """``(root, key) -> (generation digest, frozenset of admitted ids)``, LRU-bounded."""

    def __init__(self, max_entries: int = MAX_ENTRIES) -> None:
        self.max_entries = max(1, int(max_entries))
        self._items: OrderedDict[tuple[str, Hashable], tuple[bytes, frozenset[str]]] = (
            OrderedDict()
        )
        self._lock = threading.Lock()
        #: Lookups answered from the cache / computed (tests and benchmarks).
        self.hits = 0
        self.misses = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self.hits = 0
            self.misses = 0

    def values(self) -> list[frozenset[str]]:
        """Every stored id set (tests check they hold ids only)."""

        with self._lock:
            return [value for _, value in self._items.values()]

    def admitted_ids(
        self,
        repository: Any,
        can_return: Callable[[MemoryDocument], bool],
        *,
        key: Hashable | None,
    ) -> frozenset[str]:
        """Ids of the live memories ``can_return`` keeps, from the cache when current.

        An exception from ``can_return`` propagates (the caller then skips
        the joint scoring); an unreadable memory is simply not admitted,
        as ``repository.get`` failing was before.
        """

        try:
            repository.assert_no_pending()
        except Exception:  # noqa: BLE001 - every get would refuse: nothing is admitted
            return frozenset()
        current = generation(repository)
        slot = (os.fspath(repository.root), key)
        if key is not None and current is not None:
            with self._lock:
                stored = self._items.get(slot)
                if stored is not None and stored[0] == current.digest:
                    self._items.move_to_end(slot)
                    self.hits += 1
                    return stored[1]
        memory_ids = current.memory_ids if current is not None else _listed_ids(repository)
        admitted = frozenset(_compute(repository, can_return, memory_ids))
        with self._lock:
            self.misses += 1
            if key is not None and current is not None and current.settled:
                self._items[slot] = (current.digest, admitted)
                self._items.move_to_end(slot)
                while len(self._items) > self.max_entries:
                    self._items.popitem(last=False)
        return admitted


def _listed_ids(repository: Any) -> list[str]:
    try:
        with os.scandir(os.fspath(repository.memories_dir)) as entries:
            return sorted(entry.name[:-3] for entry in entries if entry.name.endswith(".md"))
    except (OSError, ValueError):
        return []


def _compute(
    repository: Any, can_return: Callable[[MemoryDocument], bool], memory_ids: list[str],
) -> list[str]:
    admitted: list[str] = []
    for memory_id in memory_ids:
        try:
            document = repository.get(memory_id)
        except Exception:  # noqa: BLE001 - unreadable live memory cannot influence rank
            continue
        if can_return(document):
            admitted.append(memory_id)
    return admitted


#: The process-wide cache ``MemoryHybridRetriever`` uses.
CACHE = AdmittedIdCache()


__all__ = ["CACHE", "MAX_ENTRIES", "AdmittedIdCache", "generation"]
