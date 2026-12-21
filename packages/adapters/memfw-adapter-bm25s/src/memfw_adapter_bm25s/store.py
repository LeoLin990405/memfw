"""The on-disk bm25s projection: where it lives, when it is stale, how it is built.

The index is a disposable projection **outside the vault**, in memfw's local
data directory and keyed by the vault the same way the usage store is
(``memfw.usage``): ``~/.local/share/memfw/adapters/bm25s/<key>/``, where
``<key>`` is the first 24 hex digits of the sha256 of the vault's resolved
path in the file system's stored letter case (:func:`canonical_path`).
Directories are 0700, every file 0600; a symlinked directory is refused.
Deleting it loses nothing: the next search rebuilds it.

What it holds, per build ``idx-<fingerprint>/``:

* bm25s's own score matrix and vocabulary (``*.index.npy``,
  ``vocab.index.json``, ``params.index.json``). The vocabulary keys are
  **hashed tokens** (``blake2b``, 8 bytes, unsalted), so no word of any
  memory is stored in clear; the corpus itself is never saved. Hashing is
  not strong protection: anyone who can read the files can hash a word list
  and test which words occur. The private directory is the protection;
  ``local-private`` is not indexed unless the operator adds it;
* ``docs.json``: physical ids, static row order, tenants and signatures;
* optional delta.json: replacement rows (hashed tokens) and masked base ids;
* ``manifest.json``, written last: format, fingerprint, versions, counts.

Only memories whose privacy level the configured clearance admits are
indexed (default ``public,shared``); ``unknown`` never is. The level is read
with the L0 rules (``memfw.ports.privacy.effective_level``) from the
fail-closed reference reader; a file that reader cannot parse is left out.

The **fingerprint** covers the index format, the tokenizer, the bm25s
version and parameters, the clearance, ``vault.yaml`` and every memory file
(id, size, mtime, ctime, inode): any write to the vault changes it, and a
search that sees a new fingerprint updates or reloads the projection.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from ._ports import (
    PATH_REF_RE,
    AdapterVaultConfig,
    MemoryFile,
    admits,
    effective_level,
    is_change_event,
    iter_memories,
    legacy_default_from_config,
    memory_ids,
    read_adapter_vault_config,
    read_document,
    verify_searchable_accounting,
)
from .extras import extra_paths, read_extra

if TYPE_CHECKING:
    from .provider import Settings

#: Part of the fingerprint and scope. Only format 3 supports unverified eager reads.
INDEX_FORMAT: Final = 4
_LEGACY_FORMAT: Final = 3
#: The tokenizer the stored hashes came from (see ``tokenize``).
TOKENIZER: Final = "jieba-lcut-nfkc-casefold-v1"
#: Under the home directory: memfw's local data directory (as the usage store).
DATA_DIR: Final = Path(".local") / "share" / "memfw" / "adapters" / "bm25s"
MANIFEST: Final = "manifest.json"
DOCS: Final = "docs.json"

_WORD = re.compile(r"\w", re.UNICODE)


class StoreError(OSError):
    """The data directory is not a private directory this adapter can use."""


class ModelIntegrityError(StoreError):
    """The current generation cannot safely be passed to bm25s."""


# --- tokens -------------------------------------------------------------------

_segment: Callable[[str], list[str]] | None = None


def _segmenter() -> Callable[[str], list[str]]:
    """jieba's precise mode, as memfw's own unicode61 FTS segments text."""

    global _segment
    if _segment is None:
        import jieba  # type: ignore[import-untyped,unused-ignore]

        _segment = lambda text: jieba.lcut(text, cut_all=False)  # noqa: E731
    return _segment


def tokenize(text: str) -> list[str]:
    """NFKC + casefold, jieba-segmented; only segments with a word character are kept."""

    folded = unicodedata.normalize("NFKC", text).casefold()
    return [token for token in _segmenter()(folded) if _WORD.search(token)]


def hashed(tokens: Iterable[str]) -> list[str]:
    """The stored form of a token: 16 hex chars of blake2b, never the word itself."""

    return [hashlib.blake2b(token.encode("utf-8"), digest_size=8).hexdigest() for token in tokens]


# --- vault reading ----------------------------------------------------------


def canonical_path(root: Path | str) -> str:
    """The vault's resolved path in the file system's stored letter case.

    The same rule as ``memfw.core.local_data.canonical_path`` (kept here so
    the adapter does not import memfw core): on a case-insensitive volume
    (macOS ``fcntl.F_GETPATH``) the stored spelling replaces the resolved
    path when the two differ by letter case or Unicode normalisation only;
    otherwise the resolved path is kept, so a canonical path keeps its key.
    """

    resolved = str(Path(root).expanduser().resolve())
    try:
        import fcntl
    except ImportError:  # pragma: no cover - not POSIX
        return resolved
    getpath = getattr(fcntl, "F_GETPATH", None)
    if getpath is None:
        return resolved
    try:
        descriptor = os.open(resolved, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        try:
            raw = fcntl.fcntl(descriptor, getpath, bytes(1024))
        finally:
            os.close(descriptor)
    except (OSError, ValueError):
        return resolved
    stored = os.fsdecode(raw.split(b"\0", 1)[0])

    def fold(text: str) -> str:
        return unicodedata.normalize("NFC", text).casefold()

    if stored != resolved and fold(stored) == fold(resolved):
        return stored
    return resolved


def canonical_keys(root: Path | str) -> bool:
    """Whether this vault's key uses :func:`canonical_path` (as ``memfw.core.local_data``).

    Only while the vault's ``delete.cascade_derived`` switch is on (default
    on; only the boolean ``false`` turns it off; a config that cannot be
    read leaves it on). With the switch off the key is the baseline one: the
    resolved path as the caller spelled it.
    """

    import yaml

    try:
        snapshot = read_document(Path(root).expanduser().resolve(), yaml)
    except Exception:  # noqa: BLE001 - fail closed: the switch stays on
        return True
    if snapshot.error_code or not isinstance(snapshot.config, dict):
        return True
    section = snapshot.config.get("delete")
    return not (isinstance(section, dict) and section.get("cascade_derived") is False)


def vault_key(root: Path | str) -> str:
    """The first 24 hex digits of sha256 of the vault's path (``memfw.usage``).

    The canonical path (:func:`canonical_path`) with the delete-cascade switch
    on, the resolved path as spelled with it off (:func:`canonical_keys`).
    """

    if canonical_keys(root):
        path = canonical_path(root)
    else:
        path = str(Path(root).expanduser().resolve())
    return hashlib.sha256(path.encode("utf-8")).hexdigest()[:24]


def read_vault_config(vault: Path) -> AdapterVaultConfig:
    """Read one bounded vault configuration with the same rules as core."""

    import yaml

    return read_adapter_vault_config(vault, yaml, legacy_default_from_config)


def _legacy_legacy_privacy(vault: Path) -> str:
    """The accepted vault's default for memories that lack a privacy field."""

    return read_vault_config(vault).legacy_privacy


legacy_privacy = _legacy_legacy_privacy


def _legacy_privacy_level(memory: MemoryFile, legacy: str) -> str:
    """The level an exit acts on (L0 rules); a present empty ``privacy`` is ``unknown``."""

    raw = memory.front.get("privacy")
    privacy = raw if isinstance(raw, str) else (None if raw is None else "")
    return effective_level(
        privacy,
        memory.tags(),
        present="privacy" in memory.front,
        legacy=legacy,
        sensitivity=memory.front.get("sensitivity"),
    )


privacy_level = _legacy_privacy_level


def fingerprint(
    vault: Path,
    *,
    settings: Sequence[str],
    vault_config: AdapterVaultConfig | None = None,
) -> str:
    """Changes whenever a memory file, ``vault.yaml`` or a setting that shapes the index does."""

    config = vault_config if vault_config is not None else read_vault_config(vault)
    digest = hashlib.sha256()
    digest.update(json.dumps([INDEX_FORMAT, TOKENIZER, *settings]).encode("utf-8"))

    def add(name: str, path: Path) -> None:
        try:
            info = os.lstat(path)
        except OSError:
            digest.update(f"{name}\0missing\n".encode())
            return
        digest.update(
            f"{name}\0{info.st_size}\0{info.st_mtime_ns}\0{info.st_ctime_ns}\0{info.st_ino}\n".encode()
        )

    generation = config.generation
    if generation is None:
        digest.update(b"vault.yaml\0missing\n")
    else:
        _, inode, mtime, size, ctime = generation
        # Keep the existing index key encoding for accepted config files.
        digest.update(f"vault.yaml\0{size}\0{mtime}\0{ctime}\0{inode}\n".encode())
    for memory_id in memory_ids(vault):
        add(memory_id, vault / "memories" / f"{memory_id}.md")
    for path in extra_paths(vault, "include-cards" in settings, "include-wiki" in settings):
        add(path.relative_to(vault).as_posix(), path)
    return digest.hexdigest()[:32]


def registration_authority_head(vault: Path) -> str:
    """The catalog content head when registration is opted in, else an empty marker."""

    if not os.environ.get("MEMFW_CATALOG_DB"):
        return ""
    contract = import_module("memfw_catalog_contract")
    files = [
        (path.stem, path.read_bytes())
        for path in sorted((vault / "memories").glob("*.md"))
        if path.is_file()
    ]
    return str(contract.authority_content_head(files, "unavailable"))


@dataclass(frozen=True, slots=True)
class Corpus:
    """What one build indexes: ids, tenants and hashed tokens, plus what it left out."""

    ids: tuple[str, ...]
    tenants: tuple[str, ...]
    tokens: tuple[list[str], ...]
    skipped: dict[str, int] = field(default_factory=dict)
    # Derived accounting (searchable-memory-v1 §4); equality stays on the content.
    memory_documents: int = field(default=0, compare=False)
    change_event_documents: int = field(default=0, compare=False)
    vault_documents_considered: int = field(default=0, compare=False)
    texts: tuple[str, ...] = field(default=(), compare=False, repr=False)


def _front_bool(value: object) -> object:
    """Convert the reference reader's scalar booleans; leave bad values fail-closed."""

    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"", "0", "false", "no"}:
            return False
        if normalized in {"1", "true", "yes"}:
            return True
    return value


def _catalog_values(
    memory_id: str, memory: MemoryFile, legacy: str = "local-private"
) -> dict[str, object]:
    """Map L0 front matter and its effective privacy level for catalogue admission."""

    front = memory.front
    sensitivity = front.get("sensitivity")
    sensitivity_values = sensitivity if isinstance(sensitivity, list) else [sensitivity]
    sensitivity_private = any(
        isinstance(value, str) and value.strip().lower() == "private"
        for value in sensitivity_values
    )
    sensitivity_class = front.get("sensitivity_class")
    if sensitivity_class is None and not sensitivity_private:
        sensitivity_class = sensitivity
    return {
        "ref": f"mem:{memory_id}",
        "kind": "memory",
        "content_hash": hashlib.sha256(memory.raw).hexdigest(),
        "tenant": memory.text("tenant"),
        "source": memory.text("source"),
        "privacy": privacy_level(memory, legacy),
        "sensitivity_private": sensitivity_private,
        "sensitivity_class": sensitivity_class,
        "status": front.get("status", "unconfirmed"),
        "lifecycle": front.get("lifecycle"),
        "superseded_by": front.get("superseded_by"),
        "valid_from": front.get("valid_from"),
        "valid_to": front.get("valid_to"),
        "valid_until": front.get("valid_until"),
        "created_at": front.get("created_at"),
        "tier": front.get("tier", "hot"),
        "is_stub": _front_bool(front.get("is_stub", False)),
        "layer": front.get("layer", "current"),
        "version": memory.version(),
        "lifecycle_join": front.get("lifecycle_join", ""),
        "meta_valid_to": front.get("meta_valid_to"),
        # Direct L0 memories have no separate manifest join to fail.
        "join_status": front.get("join_status", "ok"),
        "tags": tuple(memory.tags()),
        "type": front.get("type"),
        "epistemic": front.get("epistemic"),
        "causal": front.get("causal"),
    }


def _catalog_tombstones(catalog: Any) -> dict[str, Any]:
    """Load the newest active marker per ref without creating or writing the catalog."""

    database = os.environ.get("MEMFW_CATALOG_DB")
    if not database:
        return {}
    uri = Path(database).expanduser().resolve().as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            connection.execute("PRAGMA query_only=ON")
            rows = connection.execute("SELECT ref, reason, time FROM tombstones").fetchall()
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as exc:
        raise ValueError("cannot read catalog tombstones") from exc

    latest: dict[str, Any] = {}
    for ref, reason, stamp in rows:
        marker = catalog.Tombstone(ref=ref, reason=reason, time=stamp)
        key = str(marker.ref)
        previous = latest.get(key)
        if previous is None or marker.time >= previous.time:
            latest[key] = marker
    return latest


def catalog_tombstones_sha256() -> str:
    """A canonical hash of the active tombstone snapshot used for admission."""

    catalog = import_module("memfw_catalog_contract")
    tombstones = _catalog_tombstones(catalog)
    canonical = json.dumps(
        [
            [ref, marker.reason, marker.time.isoformat().replace("+00:00", "Z")]
            for ref, marker in sorted(tombstones.items())
        ],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _read_corpus_catalog(
    vault: Path,
    clearance: frozenset[str],
    *,
    include_change_events: bool,
    legacy: str,
    defer: bool,
) -> Corpus:
    """Build the local corpus using only catalogue projection admission."""

    import memfw_catalog_contract as catalog

    tombstones = _catalog_tombstones(catalog)
    skip_privacy = tuple(
        sorted(({"public", "shared", "local-private"} - set(clearance)) | {"unknown"})
    )
    profile = catalog.AdmissionProfile(
        name="projection",
        stage="build",
        skip_privacy=skip_privacy,
        off_host=True,
        include_change_events=include_change_events,
    )
    ids: list[str] = []
    tenants: list[str] = []
    texts: list[str] = []
    skipped = {"unreadable": 0, "privacy": 0}
    memory_documents = 0
    change_event_documents = 0
    vault_documents_considered = 0
    skipped_change_events = 0
    saw_change_event = False
    for memory_id, memory in iter_memories(vault):
        if memory is None:
            skipped["unreadable"] += 1
            continue
        change_event = is_change_event(memory)
        if change_event:
            saw_change_event = True
        values = _catalog_values(memory_id, memory, legacy)
        values["tombstone"] = tombstones.get(f"mem:{memory_id}")
        try:
            obj: object = catalog.ObjectRecord(**values)  # type: ignore[arg-type]
        except (TypeError, ValueError, UnicodeError, OverflowError):
            # Let the contract return its fail-closed missing_meta verdict.
            obj = values
        verdict = catalog.admit(obj, profile)  # type: ignore[arg-type]
        if not verdict.kept:
            reason = verdict.reason or "unknown"
            if reason == "change_event":
                # catalog-v1 judges kind right after tombstones, so the
                # contract's own verdict decides; only the accounting is kept.
                vault_documents_considered += 1
                change_event_documents += 1
                skipped_change_events += 1
                continue
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        vault_documents_considered += 1
        if change_event:
            change_event_documents += 1
            if not include_change_events:
                skipped_change_events += 1
                continue
        else:
            memory_documents += 1
        ids.append(memory_id)
        tenants.append(memory.text("tenant"))
        texts.append(f"{memory.text('title')}\n{memory.body}")
    if change_event_documents > 0 or saw_change_event or include_change_events:
        skipped["change_event"] = skipped_change_events
    verify_searchable_accounting(
        memory_documents=memory_documents,
        change_event_documents=change_event_documents,
        vault_documents_considered=vault_documents_considered,
    )
    return Corpus(
        tuple(ids),
        tuple(tenants),
        () if defer else tuple(hashed(tokenize(text)) for text in texts),
        skipped,
        texts=tuple(texts) if defer else (),
        memory_documents=memory_documents,
        change_event_documents=change_event_documents,
        vault_documents_considered=vault_documents_considered,
    )


def read_corpus(
    vault: Path,
    clearance: frozenset[str],
    *,
    include_change_events: bool = False,
    defer: bool = False,
    vault_config: AdapterVaultConfig | None = None,
) -> Corpus:
    """Every readable memory the clearance admits (title + body), in id order."""

    legacy = vault_config.legacy_privacy if vault_config is not None else legacy_privacy(vault)
    if os.environ.get("MEMFW_CATALOG_ADMIT_BM25S") == "1":
        return _read_corpus_catalog(
            vault,
            clearance,
            include_change_events=include_change_events,
            legacy=legacy,
            defer=defer,
        )
    ids: list[str] = []
    tenants: list[str] = []
    texts: list[str] = []
    skipped: dict[str, int] = {"unreadable": 0, "privacy": 0}
    memory_documents = 0
    change_event_documents = 0
    vault_documents_considered = 0
    skipped_change_events = 0
    saw_change_event = False
    for memory_id, memory in iter_memories(vault):
        if memory is None:
            skipped["unreadable"] += 1
            continue
        change_event = is_change_event(memory)
        if change_event:
            saw_change_event = True
        if not admits(clearance, privacy_level(memory, legacy)):
            skipped["privacy"] += 1
            continue
        vault_documents_considered += 1
        if change_event:
            change_event_documents += 1
            if not include_change_events:
                skipped_change_events += 1
                continue
        else:
            memory_documents += 1
        ids.append(memory_id)
        tenants.append(memory.text("tenant"))
        texts.append(f"{memory.text('title')}\n{memory.body}")
    if change_event_documents > 0 or saw_change_event or include_change_events:
        skipped["change_event"] = skipped_change_events
    verify_searchable_accounting(
        memory_documents=memory_documents,
        change_event_documents=change_event_documents,
        vault_documents_considered=vault_documents_considered,
    )
    return Corpus(
        tuple(ids),
        tuple(tenants),
        () if defer else tuple(hashed(tokenize(text)) for text in texts),
        skipped,
        texts=tuple(texts) if defer else (),
        memory_documents=memory_documents,
        change_event_documents=change_event_documents,
        vault_documents_considered=vault_documents_considered,
    )


# --- the data directory -----------------------------------------------------


def default_data_dir(home: Path | None = None) -> Path:
    return (home if home is not None else Path.home()) / DATA_DIR


def private_dir(path: Path) -> None:
    """Create ``path`` (and parents) 0700 and check it is ours and private.

    A symlink, a non-directory, a directory owned by another user, or one that
    still has group or other permission bits after we tighten our own to 0700
    is refused (``StoreError``): the index must not be readable by, or
    planted by, anyone else.
    """

    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise StoreError("bm25s data directory is not a directory")
    info = os.lstat(path)
    getuid = getattr(os, "getuid", None)
    if getuid is not None and info.st_uid != getuid():
        raise StoreError("bm25s data directory is owned by another user")
    if stat.S_IMODE(info.st_mode) != 0o700:
        os.chmod(path, 0o700)
        if stat.S_IMODE(os.lstat(path).st_mode) & 0o077:
            raise StoreError("bm25s data directory is not private")


def _write_private(path: Path, payload: Any) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=True, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())


@dataclass(slots=True)
class Built:
    """One loaded build: the bm25s model (None for an empty corpus) and its documents."""

    fingerprint: str
    model: Any
    row_ids: tuple[str, ...]
    row_tenants: tuple[str, ...]
    skipped: dict[str, int]
    masks: dict[str, Any] = field(default_factory=dict)
    memory_documents: int = 0
    change_event_documents: int = 0
    vault_documents_considered: int = 0
    authority_head: str = ""

    signatures: dict[str, str] = field(default_factory=dict)
    base: Built | None = None
    source: Path | None = None
    tombstones: frozenset[str] = frozenset()
    rows: tuple[list[str], ...] = ()
    params: tuple[float, float] = (1.5, 0.75)
    scope: str = ""
    #: Mean token count per document of a static build (0 when unknown or empty).
    avg_doc_len: float = 0.0

    def score(self, terms: list[str], tenant: str) -> Iterable[tuple[float, str]]:
        if self.base is not None:
            for score, ref in self.base.score(terms, tenant):
                if ref not in self.tombstones:
                    yield score, ref
        if self.model is None:
            return
        if self.base is not None and self.base.model is not None and self.base.avg_doc_len > 0:
            yield from self._overlay_scores(terms, tenant)
            return
        ids = list(dict.fromkeys(self.model.get_tokens_ids(terms)))
        if ids:
            scores = self.model.get_scores_from_ids(ids, weight_mask=self.mask(tenant))
            for index in scores.nonzero()[0]:
                if scores[index] > 0:
                    yield float(scores[index]), self.row_ids[index]

    def _overlay_scores(self, terms: list[str], tenant: str) -> Iterable[tuple[float, str]]:
        """Score the overlay rows on the *base* statistics, so they rank with base rows.

        A BM25 score depends on the corpus it was computed in (document count,
        document frequency, mean length). The overlay model only knows its own
        few rows, so its raw scores are on another scale than the base rows they
        are sorted against: a row about a rare term could rank far below base
        rows that merely mention it. Here an overlay row is scored by the same
        formula the base matrix was built with (bm25s ``lucene``: ``idf * tf /
        (tf + k1 * (1 - b + b * len / avg_len))``) using the base's document
        count, document frequencies and mean length. A term the base has never
        seen takes its frequency from the overlay rows. The result matches a
        full rebuild except for the small drift of those frequencies caused by
        the replaced and removed rows.
        """

        assert self.base is not None and self.base.model is not None
        k1, b = self.params
        base = self.base.model
        count = int(base.scores["num_docs"])
        indptr = base.scores["indptr"]
        wanted = list(dict.fromkeys(terms))
        overlay_df = Counter(token for row in self.rows for token in set(row))
        idf: dict[str, float] = {}
        for token in wanted:
            index = base.vocab_dict.get(token)
            if index is None:
                frequency = overlay_df[token]
            else:
                frequency = int(indptr[index + 1]) - int(indptr[index])
            frequency = min(frequency, count)
            if frequency > 0:
                idf[token] = math.log(1 + (count - frequency + 0.5) / (frequency + 0.5))
        if not idf:
            return
        average = self.base.avg_doc_len
        for ref, owner, row in zip(self.row_ids, self.row_tenants, self.rows, strict=True):
            if owner != tenant:
                continue
            length = (1 - b) + b * len(row) / average
            frequencies = Counter(row)
            total = sum(
                weight * frequencies[token] / (frequencies[token] + k1 * length)
                for token, weight in idf.items()
                if frequencies[token]
            )
            if total > 0:
                yield float(total), ref

    @property
    def ids(self) -> tuple[str, ...]:
        return self._live[0] if self.base else self.row_ids

    @property
    def tenants(self) -> tuple[str, ...]:
        return self._live[1] if self.base else self.row_tenants

    @property
    def _live(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        assert self.base is not None
        owners = {
            ref: tenant
            for ref, tenant in zip(self.base.row_ids, self.base.row_tenants, strict=True)
            if ref not in self.tombstones
        }
        owners.update(zip(self.row_ids, self.row_tenants, strict=True))
        refs = tuple(sorted(owners))
        return refs, tuple(owners[ref] for ref in refs)

    def mask(self, tenant: str) -> Any:
        """1.0 for this tenant's documents, 0.0 for the others (exact match), cached."""

        cached = self.masks.get(tenant)
        if cached is None:
            import numpy as np

            cached = np.fromiter((owner == tenant for owner in self.row_tenants), dtype="float32")
            self.masks[tenant] = cached
        return cached


def _model_params(k1: float, b: float) -> dict[str, Any]:
    return {"k1": k1, "b": b, "method": "lucene"}


def build(
    corpus: Corpus,
    *,
    k1: float,
    b: float,
    fingerprint_value: str,
    authority_head: str = "",
) -> Built:
    """Index ``corpus`` in memory with bm25s (numpy backend, no progress bars)."""

    verify_searchable_accounting(
        memory_documents=corpus.memory_documents,
        change_event_documents=corpus.change_event_documents,
        vault_documents_considered=corpus.vault_documents_considered,
    )
    model = _ranker(corpus.tokens, k1, b)
    return Built(
        fingerprint_value,
        model,
        corpus.ids,
        corpus.tenants,
        dict(corpus.skipped),
        memory_documents=corpus.memory_documents,
        change_event_documents=corpus.change_event_documents,
        vault_documents_considered=corpus.vault_documents_considered,
        authority_head=authority_head,
        params=(k1, b),
        avg_doc_len=(sum(map(len, corpus.tokens)) / len(corpus.tokens)) if corpus.tokens else 0.0,
    )


def _ranker(rows: tuple[list[str], ...], k1: float, b: float) -> Any:
    model = None
    if any(rows):
        import bm25s  # type: ignore[import-untyped,unused-ignore]

        model = bm25s.BM25(**_model_params(k1, b), backend="numpy")
        model.index(list(rows), show_progress=False)
    return model


def _newest_first(directory: Path) -> list[Path]:
    candidates = []
    for path in directory.glob("idx-*"):
        try:
            info = path.lstat()
        except OSError:
            continue  # A concurrent publisher may have pruned this generation.
        if stat.S_ISDIR(info.st_mode):
            candidates.append((info.st_mtime_ns, path))
    return [path for _, path in sorted(candidates, reverse=True)]


def update(
    vault: Path,
    directory: Path,
    settings: Settings,
    config: AdapterVaultConfig,
    fingerprint_value: str,
    bm25s_version: str,
) -> Built:
    """Recheck admission against Markdown, segment only rows outside the static layer."""
    scope = hashlib.sha256(
        json.dumps(
            [
                INDEX_FORMAT,
                TOKENIZER,
                bm25s_version,
                settings.k1,
                settings.b,
                sorted(settings.clearance),
                settings.include_change_events,
                settings.include_cards,
                settings.include_wiki,
                config.generation,
                os.environ.get("MEMFW_CATALOG_ADMIT_BM25S"),
            ]
        ).encode()
    ).hexdigest()
    corpus = read_corpus(
        vault,
        settings.clearance,
        include_change_events=settings.include_change_events,
        vault_config=config,
        defer=True,
    )
    owners = dict(zip(corpus.ids, corpus.tenants, strict=True))
    sources = owners.copy()
    texts = dict(zip(corpus.ids, corpus.texts, strict=True))
    for path in extra_paths(vault, settings.include_cards, settings.include_wiki):
        ref = path.relative_to(vault).as_posix()
        if not PATH_REF_RE.fullmatch(ref):
            continue
        extra = read_extra(path, sources, settings.clearance)
        if extra is not None:
            owners[ref], texts[ref] = extra
    signatures = {
        ref: hashlib.sha256(json.dumps([owners[ref], text]).encode()).hexdigest()
        for ref, text in texts.items()
    }
    head = registration_authority_head(vault)
    params = (settings.k1, settings.b)
    if not directory.is_symlink():
        for previous in _newest_first(directory):
            # Exact load failed. The damaged generation will be quarantined
            # during save, so it cannot also supply the static matrix.
            if previous.name == f"idx-{fingerprint_value}":
                continue
            try:
                prior = load(directory, previous.name[4:], mmap=settings.mmap, base_only=True)
            except ModelIntegrityError:
                continue
            if prior is None or prior.scope != scope:
                continue
            if prior.model is not None and prior.avg_doc_len <= 0:
                # Built before the mean length was recorded: its rows cannot be
                # compared with an overlay, so rebuild once instead.
                continue
            base = prior
            changed = tuple(ref for ref in texts if signatures[ref] != base.signatures.get(ref))
            hidden = frozenset(
                ref for ref in base.ids if base.signatures[ref] != signatures.get(ref)
            )
            if len(hidden.union(changed)) > settings.delta_threshold:
                break
            rows = tuple(hashed(tokenize(texts[ref])) for ref in changed)
            return Built(
                fingerprint_value,
                _ranker(rows, *params),
                changed,
                tuple(owners[ref] for ref in changed),
                corpus.skipped,
                memory_documents=corpus.memory_documents,
                change_event_documents=corpus.change_event_documents,
                vault_documents_considered=corpus.vault_documents_considered,
                authority_head=head,
                base=base,
                source=previous,
                tombstones=hidden,
                rows=rows,
                params=params,
                scope=scope,
            )
    full = replace(
        corpus,
        ids=tuple(texts),
        tenants=tuple(owners.values()),
        texts=(),
        tokens=tuple(hashed(tokenize(text)) for text in texts.values()),
    )
    built = build(
        full, k1=params[0], b=params[1], fingerprint_value=fingerprint_value, authority_head=head
    )
    built.signatures = signatures
    built.scope = scope
    return built


def _projection_registration(built: Built) -> tuple[Path, dict[str, Any]] | None:
    if not os.environ.get("MEMFW_CATALOG_DB"):
        return None
    if not built.authority_head:
        raise ValueError("projection_authority_head_missing")
    registration = import_module("memfw_catalog.registration")
    database = registration.configured_catalog_database()
    if database is None:
        return None
    counts = {
        "admitted": sum("/" not in ref for ref in built.ids),
        "skipped": dict(built.skipped),
    }
    registration.validate_projection_counts(
        database,
        kind_set=("memory", "event"),
        counts=counts,
        authority_head=built.authority_head,
    )
    return database, {
        "name": "bm25s",
        "kind_set": ("memory", "event"),
        "authority_head": built.authority_head,
        "embedder_fingerprint": built.fingerprint,
        "counts": counts,
        "status": "ok",
    }


def _record_projection(registration: tuple[Path, dict[str, Any]] | None) -> None:
    if registration is None:
        return
    database, arguments = registration
    import_module("memfw_catalog.registration").record_projection(database, **arguments)


def save(
    built: Built,
    directory: Path,
    *,
    bm25s_version: str,
    can_publish: Callable[[], bool] | None = None,
) -> Path | None:
    """Publish ``built`` atomically while its config is still current, returning its path.

    When another process already wrote the same build, its copy is kept. Older
    builds of this vault are removed (best effort). A stale config returns None.
    """

    if can_publish is not None and not can_publish():
        return None
    verify_searchable_accounting(
        memory_documents=built.memory_documents,
        change_event_documents=built.change_event_documents,
        vault_documents_considered=built.vault_documents_considered,
    )
    registration = _projection_registration(built)
    private_dir(directory.parent)
    private_dir(directory)
    final = directory / f"idx-{built.fingerprint}"
    if final.is_symlink():
        raise StoreError("symlink in index directory")
    try:
        damaged = final.exists() and load(directory, built.fingerprint) is None
    except ModelIntegrityError:
        damaged = True
    if damaged:
        # A truncated generation cannot be served. Quarantine it under the
        # existing residue survey prefix before retrying atomic publication.
        quarantine = Path(tempfile.mkdtemp(prefix=".tmp-", dir=directory))
        os.replace(final, quarantine)
        shutil.rmtree(quarantine, ignore_errors=True)
    if (final / MANIFEST).is_file():
        if can_publish is not None and not can_publish():
            return None
        _record_projection(registration)
        return final
    temporary = Path(tempfile.mkdtemp(prefix=".tmp-", dir=directory))
    try:
        os.chmod(temporary, 0o700)
        base = built.base or built
        if built.base is not None:
            assert built.source is not None
            files = list(built.source.glob("*.index.*"))
            if base.model is not None and not files:
                return None
            for path in files:
                if path.is_symlink():
                    raise StoreError("symlink in base index")
                try:
                    os.link(path, temporary / path.name)
                except FileNotFoundError:
                    return None
                except OSError:
                    # Filesystems without hard links can still reuse the matrix.
                    shutil.copyfile(path, temporary / path.name)
                    os.chmod(temporary / path.name, 0o600)
            _write_private(
                temporary / "delta.json",
                {
                    "ids": built.row_ids,
                    "tenants": built.row_tenants,
                    "tokens": built.rows,
                    "tombstones": sorted(built.tombstones),
                },
            )
        elif built.model is not None:
            built.model.save(str(temporary), corpus=None, show_progress=False)
            for written in temporary.iterdir():
                os.chmod(written, 0o600)
        # Cascade/residue read ids without loading the model. Include masked physical rows.
        # base.ids is the exact prefix ids[:manifest["base_documents"]], so each memory_id
        # appears once in docs.json (preserving closed-state forget-residue parity).
        _write_private(
            temporary / DOCS,
            {
                "ids": list(dict.fromkeys((*base.ids, *built.row_ids))),
                "tenants": base.tenants,
                "signatures": base.signatures,
            },
        )
        _write_private(
            temporary / MANIFEST,
            {
                "format": INDEX_FORMAT,
                "fingerprint": built.fingerprint,
                "tokenizer": TOKENIZER,
                "bm25s": bm25s_version,
                "documents": len(built.ids),
                "base_documents": len(base.ids),
                "has_model": base.model is not None,
                "model_files": _sync_model_files(temporary, base.model is not None),
                "scope": built.scope,
                "params": built.params,
                "avg_doc_len": base.avg_doc_len,
                "docs_digest": _digest(temporary / DOCS),
                "delta_digest": _digest(temporary / "delta.json") if built.base else None,
                "skipped": built.skipped,
                "memory_documents": built.memory_documents,
                "change_event_documents": built.change_event_documents,
                "vault_documents_considered": built.vault_documents_considered,
            },
        )
        if can_publish is not None and not can_publish():
            return None
        _sync_directory(temporary)
        try:
            os.rename(temporary, final)
            _sync_directory(directory)
        except OSError:
            if not (final / MANIFEST).is_file():
                raise
    finally:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)
    if can_publish is not None and not can_publish():
        return None
    for stale in directory.glob("idx-*"):
        if stale != final and not stale.is_symlink() and stale.is_dir():
            shutil.rmtree(stale, ignore_errors=True)
    _record_projection(registration)
    return final


def _sync_directory(directory: Path) -> None:
    # Some platforms do not support opening or syncing directories.
    with suppress(OSError):
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


# Required by the pinned bm25s loader. A disappearing base must not be
# republished with a self-consistent but incomplete inventory.
_REQUIRED_MODEL_FILES = {
    "data.csc.index.npy",
    "indices.csc.index.npy",
    "indptr.csc.index.npy",
    "params.index.json",
    "vocab.index.json",
}


def _sync_model_files(directory: Path, has_model: bool) -> dict[str, dict[str, int | str]]:
    files: dict[str, dict[str, int | str]] = {}
    for path in directory.glob("*.index.*"):
        with path.open("rb") as stream:
            os.fsync(stream.fileno())
            files[path.name] = {
                "size": os.fstat(stream.fileno()).st_size,
                "sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
            }
    if bool(files) != has_model or (has_model and not _REQUIRED_MODEL_FILES <= files.keys()):
        raise ModelIntegrityError("unexpected or missing bm25s model files")
    return files


def _verify_model_files(directory: Path, files: object, has_model: bool) -> None:
    if not isinstance(files, dict) or bool(files) != has_model:
        raise ModelIntegrityError("missing or invalid model_files manifest")
    try:
        paths = {p.name: p for p in directory.iterdir() if p.match("*.index.*")}
        if paths.keys() != files.keys():
            mismatch = sorted(paths.keys() ^ files.keys())
            raise ModelIntegrityError(f"missing or unexpected model files: {mismatch}")
        if has_model and not _REQUIRED_MODEL_FILES <= paths.keys():
            raise ModelIntegrityError("missing required model files")
        for name, path in paths.items():
            entry = files[name]
            if not isinstance(entry, dict) or type(entry.get("size")) is not int:
                raise ModelIntegrityError(f"invalid model_files entry: {name}")
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != entry["size"]:
                raise ModelIntegrityError(f"model file size or type mismatch: {name}")
            if _digest(path) != entry.get("sha256"):
                raise ModelIntegrityError(f"model file sha256 mismatch: {name}")
    except ModelIntegrityError:
        raise
    except OSError as exc:
        raise ModelIntegrityError(f"cannot read model files: {exc}") from exc


def _manifest_float(value: Any) -> float:
    """A finite, positive manifest number, else 0.0 (an older build did not record it)."""

    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return float(value) if math.isfinite(value) and value > 0 else 0.0


def load(
    directory: Path, fingerprint_value: str, *, mmap: bool = True, base_only: bool = False
) -> Built | None:
    """Return a cached build or None. Unsafe model files raise ModelIntegrityError."""

    final = directory / f"idx-{fingerprint_value}"
    if directory.is_symlink() or final.is_symlink() or not (final / MANIFEST).is_file():
        return None
    try:
        if (final / MANIFEST).is_symlink():
            return None
        manifest = json.loads((final / MANIFEST).read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or (final / DOCS).is_symlink():
            return None
        if _digest(final / DOCS) != manifest.get("docs_digest"):
            return None
        docs = json.loads((final / DOCS).read_text(encoding="utf-8"))
        if not isinstance(docs, dict):
            return None
        if manifest.get("format") not in (_LEGACY_FORMAT, INDEX_FORMAT):
            return None
        if manifest.get("tokenizer") != TOKENIZER:
            return None
        if manifest.get("fingerprint") != fingerprint_value:
            return None
        if manifest["format"] == _LEGACY_FORMAT and "model_files" not in manifest:
            # Legacy matrices lack integrity metadata. Never mmap these files.
            mmap = False
        else:
            _verify_model_files(final, manifest.get("model_files"), manifest["has_model"])
        if any(p.is_symlink() for p in final.iterdir()):
            return None
        all_ids = docs.get("ids")
        base_documents = manifest.get("base_documents")
        if (
            not isinstance(all_ids, list)
            or not isinstance(base_documents, int)
            or isinstance(base_documents, bool)
            or base_documents < 0
            or base_documents > len(all_ids)
        ):
            return None
        ids = tuple(all_ids[:base_documents])
        signatures = docs["signatures"]
        if manifest["scope"] and set(signatures) != set(ids):
            return None
        tenants = tuple(str(item) for item in docs["tenants"])
        if len(ids) != len(tenants):
            return None
        counts = verify_searchable_accounting(
            memory_documents=manifest["memory_documents"],
            change_event_documents=manifest["change_event_documents"],
            vault_documents_considered=manifest["vault_documents_considered"],
        )
        model = None
        if manifest["has_model"]:
            import bm25s  # type: ignore[import-untyped,unused-ignore]

            try:
                model = bm25s.BM25.load(str(final), mmap=mmap, show_progress=False)
            except Exception:
                if not mmap:
                    return None
                try:
                    model = bm25s.BM25.load(str(final), mmap=False, show_progress=False)
                except Exception:
                    return None
            if int(model.scores["num_docs"]) != len(ids):
                return None
        skipped = manifest.get("skipped")
        base = Built(
            fingerprint_value,
            model,
            ids,
            tenants,
            dict(skipped) if isinstance(skipped, dict) else {},
            memory_documents=counts["memory_documents"],
            change_event_documents=counts["change_event_documents"],
            vault_documents_considered=counts["vault_documents_considered"],
            signatures=signatures,
            scope=manifest["scope"],
            params=tuple(manifest["params"]),
            avg_doc_len=_manifest_float(manifest.get("avg_doc_len")),
        )
        if base_only or manifest["delta_digest"] is None:
            return base
        path = final / "delta.json"
        if _digest(path) != manifest["delta_digest"]:
            return None
        delta = json.loads(path.read_text(encoding="utf-8"))
        rows = tuple(delta["tokens"])
        hidden = frozenset(delta["tombstones"])
        if (
            not hidden.issubset(ids)
            or len(rows) != len(delta["ids"])
            or len(rows) != len(delta["tenants"])
        ):
            return None
        return replace(
            base,
            model=_ranker(rows, *base.params),
            row_ids=tuple(delta["ids"]),
            row_tenants=tuple(delta["tenants"]),
            base=base,
            source=final,
            tombstones=hidden,
            rows=rows,
            masks={},
            signatures={},
        )
    except ModelIntegrityError:
        raise
    except (OSError, ValueError, KeyError, TypeError, EOFError, IndexError):
        return None


__all__ = [
    "DATA_DIR",
    "INDEX_FORMAT",
    "TOKENIZER",
    "Built",
    "Corpus",
    "ModelIntegrityError",
    "StoreError",
    "build",
    "default_data_dir",
    "fingerprint",
    "hashed",
    "legacy_privacy",
    "load",
    "private_dir",
    "privacy_level",
    "read_corpus",
    "save",
    "tokenize",
    "vault_key",
]
