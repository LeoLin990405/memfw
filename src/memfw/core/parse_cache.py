"""Process-local cache of parsed memory files (``runtime.memory_parse_cache``).

Why: one ``memory_search`` used to parse every memory's YAML frontmatter two
or three times (candidate count, candidate admission, retrieval accounting).
The cache keeps each parse result keyed by the file's identity, so a second
call only opens and ``fstat``s each file.

Key and invalidation: an entry is stored under the file path and carries the
signature ``(st_dev, st_ino, st_mode, st_size, st_mtime_ns, st_ctime_ns)``
(the same six fields as ``memfw.index.readonly._file_signature``), taken with
``fstat`` on the very descriptor the content is read from (opened with
``O_NOFOLLOW``). A lookup succeeds only when the path opens as a regular file
*now* and its signature equals the stored one; any write changes ``ctime`` (a
user cannot set it), an atomic replace changes the inode, a delete makes the
open fail. A symlink or any other non-regular file never reaches the cache:
the caller then takes its unchanged path.

Values are returned as independent copies, so a caller that edits a result
cannot change the cache or another caller's result. Capacity is an LRU bound
of ``max(4096, 2 * population)`` entries per kind, ``population`` being the
largest memory count a full scan reported; eviction only costs speed.

Scope: one cache per resolved vault root, registered by the runtime when the
vault's ``runtime.memory_parse_cache`` is on (the default) and removed when it
is off, so an off vault has no cache object at all. Nothing is written to disk
and nothing is shared between processes.
"""

from __future__ import annotations

import copy
import os
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Generic, TypeVar

FileSignature = tuple[int, int, int, int, int, int]
V = TypeVar("V")

#: Smallest LRU bound per kind (the old CJK metadata cache used 4096 as well).
MIN_CAPACITY = 4096
#: A file changed less than this long ago is parsed but not stored. Two writes
#: within one timestamp tick (coarse on some filesystems) can leave the same
#: signature, possibly with a reused inode; once a file has been quiet longer
#: than a tick, any later write gets a later ctime (the "racy git" rule).
RACY_WINDOW_NS = 2_000_000_000
#: ``O_NOFOLLOW`` and ``O_NONBLOCK`` (a FIFO named ``*.md`` must not block the open).
_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def file_signature(info: os.stat_result) -> FileSignature:
    """The six-field identity of one file revision."""

    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def settled(signature: FileSignature) -> bool:
    """Whether the revision is old enough to be stored (see ``RACY_WINDOW_NS``)."""

    return time.time_ns() - max(signature[4], signature[5]) >= RACY_WINDOW_NS


def enabled_from_config(config: Mapping[str, Any] | None) -> bool:
    """``runtime.memory_parse_cache``: absent means on; only a boolean is honoured.

    Any other value (a string, a number, a non-mapping ``runtime``) turns the
    cache off, so a malformed setting falls back to the uncached code path.
    """

    if config is None:
        return False
    section = config.get("runtime")
    if section is None:
        return True
    if not isinstance(section, Mapping):
        return False
    value = section.get("memory_parse_cache", True)
    return value if isinstance(value, bool) else False


class _Lru(Generic[V]):
    """A small thread-safe LRU of ``key -> (signature, value)``."""

    def __init__(self) -> None:
        self._items: OrderedDict[Any, tuple[FileSignature, V]] = OrderedDict()

    def get(self, key: Any, signature: FileSignature) -> V | None:
        item = self._items.get(key)
        if item is None:
            return None
        if item[0] != signature:
            del self._items[key]
            return None
        self._items.move_to_end(key)
        return item[1]

    def put(self, key: Any, signature: FileSignature, value: V, capacity: int) -> None:
        self._items[key] = (signature, value)
        self._items.move_to_end(key)
        while len(self._items) > capacity:
            self._items.popitem(last=False)

    def __len__(self) -> int:
        return len(self._items)

    def keys(self) -> list[Any]:
        return list(self._items)


class MemoryParseCache:
    """Parsed memory files of one vault root (see the module docstring)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.Lock()
        self._documents: _Lru[Any] = _Lru()
        self._live: _Lru[tuple[str, dict[str, Any], str]] = _Lru()
        self._population = 0
        #: Lookups that returned a cached value / had to parse (tests and benchmarks).
        self.hits = 0
        self.misses = 0

    # -- bookkeeping -------------------------------------------------------------

    @property
    def capacity(self) -> int:
        return max(MIN_CAPACITY, 2 * self._population)

    def note_population(self, count: int) -> None:
        """Record how many memory files a full scan saw (raises the LRU bound)."""

        with self._lock:
            self._population = max(self._population, int(count))

    def cached_paths(self) -> set[str]:
        """Paths with an entry of either kind (no values, for tests)."""

        with self._lock:
            return {str(key[0]) for key in self._documents.keys() + self._live.keys()}

    def __len__(self) -> int:
        with self._lock:
            return len(self._documents) + len(self._live)

    # -- documents (``parse_memory_markdown`` results) ---------------------------

    def read_document(
        self,
        path: Path,
        expected_id: str,
        parse: Callable[[str], Any],
    ) -> Any | None:
        """The parsed document at ``path`` as a fresh copy, or ``None``.

        ``None`` means "not a regular file opened without following links":
        the caller then runs its own unchanged code, which raises exactly what
        it raised before. A decode or parse error propagates unchanged and is
        not cached.
        """

        key = (os.fspath(path), expected_id)
        try:
            fd = os.open(path, _OPEN_FLAGS)
        except (OSError, ValueError):
            return None
        try:
            try:
                info = os.fstat(fd)
            except OSError:
                return None
            if not stat.S_ISREG(info.st_mode):
                return None
            signature = file_signature(info)
            with self._lock:
                cached = self._documents.get(key, signature)
                if cached is not None:
                    self.hits += 1
            if cached is not None:
                return cached.model_copy(deep=True)
            raw = read_all(fd)
        finally:
            os.close(fd)
        document = parse(raw.decode("utf-8"))
        with self._lock:
            self.misses += 1
        if settled(signature):
            stored = document.model_copy(deep=True)
            with self._lock:
                self._documents.put(key, signature, stored, self.capacity)
        return document

    # -- live frontmatter (``_parse_live_memory_markdown`` results) ---------------

    def live_lookup(
        self,
        key: Any,
        signature: FileSignature,
    ) -> tuple[str, dict[str, Any], str] | None:
        with self._lock:
            cached = self._live.get(key, signature)
            if cached is not None:
                self.hits += 1
        if cached is None:
            return None
        raw_text, frontmatter, body = cached
        return raw_text, copy.deepcopy(frontmatter), body

    def live_store(
        self,
        key: Any,
        signature: FileSignature,
        raw_text: str,
        frontmatter: dict[str, Any],
        body: str,
    ) -> None:
        with self._lock:
            self.misses += 1
        if not settled(signature):
            return
        value = (raw_text, copy.deepcopy(frontmatter), body)
        with self._lock:
            self._live.put(key, signature, value, self.capacity)


def read_all(fd: int) -> bytes:
    """Every remaining byte of ``fd`` (what ``Path.read_bytes`` returns)."""

    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 1 << 16)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


#: At most this many vault roots keep a cache; the least recently configured
#: one is dropped first (a long-lived process serves one vault; tests make many).
MAX_ROOTS = 16
_REGISTRY: OrderedDict[str, MemoryParseCache] = OrderedDict()
_REGISTRY_LOCK = threading.Lock()


def configure(root: Path, enabled: bool) -> MemoryParseCache | None:
    """Register (``enabled``) or drop the cache for the resolved vault ``root``."""

    key = os.fspath(root)
    with _REGISTRY_LOCK:
        if not enabled:
            _REGISTRY.pop(key, None)
            return None
        cache = _REGISTRY.get(key)
        if cache is None:
            cache = _REGISTRY[key] = MemoryParseCache(root)
        _REGISTRY.move_to_end(key)
        while len(_REGISTRY) > MAX_ROOTS:
            _REGISTRY.popitem(last=False)
        return cache


def for_root(root: Path) -> MemoryParseCache | None:
    """The registered cache for the resolved vault ``root``, if any."""

    if not _REGISTRY:
        return None
    return _REGISTRY.get(os.fspath(root))


def clear() -> None:
    """Drop every cache (tests)."""

    with _REGISTRY_LOCK:
        _REGISTRY.clear()


__all__ = [
    "MIN_CAPACITY",
    "RACY_WINDOW_NS",
    "FileSignature",
    "MemoryParseCache",
    "clear",
    "configure",
    "enabled_from_config",
    "file_signature",
    "for_root",
    "read_all",
    "settled",
]
