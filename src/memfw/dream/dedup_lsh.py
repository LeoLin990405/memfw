"""K4 near-duplicate memory detection using MinHash + LSH (``datasketch==2.0.0``).

Locked hash & permutation contract ("open the black box"):

1. **Text normalisation & shingling** (``SHINGLE_CHAR_N = 3``):
   NFKC-normalise, strip, casefold, collapse whitespace, and remove whitespace
   between adjacent CJK ideographs so spacing differences in Chinese notes do
   not break shingling. Strings shorter than ``n`` keep one whole-string shingle.
2. **Locked hash scheme** (``MINHASH_SCHEME = "sha1"``,
   ``MINHASH_PERMUTATION_SCHEME = "affine32"``):
   Each shingle is UTF-8 encoded and hashed with SHA-1 truncated to little-endian
   unsigned 32 bits (matching ``datasketch.hashfunc.sha1_hash32``). Passing
   ``hashfunc=sha1_hash32`` and ``scheme="affine32"`` (plus ``seed=1``,
   ``num_perm=128``) locks ``datasketch==2.0.0`` so indexes stay reproducible
   across machines and versions.
3. **LSH bucketing & exact verification** (``LSH_THRESHOLD = 0.7``):
   Band/row parameters ``(b, r)`` are chosen via ``optimal_lsh_params`` (for
   ``num_perm=128, threshold=0.7`` -> ``b=14, r=9``). Candidate pairs returned
   by LSH are verified by exact shingle Jaccard (``exact_jaccard >= threshold``),
   and every emitted ``Candidate`` records ``per_step_scores`` with zero
   original memory text.
4. **Offline / Python 3.14 fallback** (``dedup_backend="builtin_minhash_lsh"``):
   When ``datasketch`` is absent, unusable, or pinned-version mismatched, a
   pure-Python ``sha1`` + 32-bit affine permutation MinHash + LSH implementation
   runs with the same locked parameters and records ``fallback_reason``.
"""

from __future__ import annotations

import functools
import hashlib
import importlib
import inspect
import platform
import re
import struct
import time
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import Any, Final

from memfw.dream.model import Candidate
from memfw.fallback import forced

EXPECTED_DATASKETCH_VERSION: Final[str] = "2.0.0"
MINHASH_HASHFUNC_NAME: Final[str] = "sha1"
MINHASH_SCHEME: Final[str] = "sha1"
MINHASH_PERMUTATION_SCHEME: Final[str] = "affine32"
MINHASH_SEED: Final[int] = 1
MINHASH_NUM_PERM: Final[int] = 128
LSH_THRESHOLD: Final[float] = 0.7
SHINGLE_CHAR_N: Final[int] = 3
LSH_FP_WEIGHT: Final[float] = 0.5
LSH_FN_WEIGHT: Final[float] = 0.5

_UINT32_MASK: Final[int] = 0xFFFFFFFF
_SPACE: Final[re.Pattern[str]] = re.compile(r"\s+")
_CJK_GAP: Final[re.Pattern[str]] = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")


def sha1_hash32(data: bytes) -> int:
    """Deterministic 32-bit unsigned SHA-1 hash matching ``datasketch.hashfunc.sha1_hash32``."""

    return int.from_bytes(hashlib.sha1(data).digest()[:4], "little", signed=False)


def normalize_dedup_text(text: str) -> str:
    """Normalise bilingual text without leaking tokens outside this module."""

    folded = unicodedata.normalize("NFKC", text).strip().casefold()
    collapsed = _SPACE.sub(" ", folded)
    return _CJK_GAP.sub("", collapsed)


def shingle_text(text: str, *, n: int = SHINGLE_CHAR_N) -> tuple[str, ...]:
    """Sorted unique character ``n``-grams over normalised text."""

    if n < 1:
        raise ValueError("shingle_n must be >= 1")
    normalized = normalize_dedup_text(text)
    if not normalized:
        return ()
    if len(normalized) < n:
        return (normalized,)
    shingles = {normalized[index : index + n] for index in range(len(normalized) - n + 1)}
    return tuple(sorted(shingles))


def exact_jaccard(left: Collection[str], right: Collection[str]) -> float:
    """Exact Jaccard similarity over two shingle collections."""

    left_set = left if isinstance(left, (set, frozenset)) else set(left)
    right_set = right if isinstance(right, (set, frozenset)) else set(right)
    union = left_set | right_set
    if not union:
        return 0.0
    return len(left_set & right_set) / len(union)


def _band_error(
    threshold: float,
    bands: int,
    rows: int,
    fp_weight: float,
    fn_weight: float,
    steps: int = 200,
) -> float:
    fp_step = threshold / steps
    fp = sum(
        (1.0 - (1.0 - ((index + 0.5) * fp_step) ** rows) ** bands) * fp_step
        for index in range(steps)
    )
    fn_step = (1.0 - threshold) / steps
    fn = sum(
        ((1.0 - (threshold + (index + 0.5) * fn_step) ** rows) ** bands) * fn_step
        for index in range(steps)
    )
    return fp_weight * fp + fn_weight * fn


@functools.lru_cache(maxsize=64)
def optimal_lsh_params(
    threshold: float,
    num_perm: int,
    *,
    fp_weight: float = LSH_FP_WEIGHT,
    fn_weight: float = LSH_FN_WEIGHT,
) -> tuple[int, int]:
    """Compute ``(bands, rows_per_band)`` matching ``datasketch.lsh._optimal_param``."""

    if not 0.0 < threshold < 1.0:
        raise ValueError("threshold must be in (0.0, 1.0)")
    if num_perm < 1:
        raise ValueError("num_perm must be >= 1")
    if fp_weight < 0.0 or fn_weight < 0.0 or (fp_weight + fn_weight) <= 0.0:
        raise ValueError("fp_weight and fn_weight must be non-negative with positive sum")
    best = (1, num_perm)
    min_error = float("inf")
    for bands in range(1, num_perm + 1):
        max_rows = num_perm // bands
        for rows in range(1, max_rows + 1):
            error = _band_error(threshold, bands, rows, fp_weight, fn_weight)
            if error < min_error:
                min_error = error
                best = (bands, rows)
    return best


def _fmix32(value: int) -> int:
    """MurmurHash3 32-bit finalizer bijection used before affine permutations."""

    h = value & _UINT32_MASK
    h ^= h >> 16
    h = (h * 0x85EBCA6B) & _UINT32_MASK
    h ^= h >> 13
    h = (h * 0xC2B2AE35) & _UINT32_MASK
    h ^= h >> 16
    return h


@functools.lru_cache(maxsize=16)
def _affine32_coefficients(num_perm: int, seed: int) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Deterministic odd-slope 32-bit affine coefficients keyed by ``(num_perm, seed)``."""

    slopes: list[int] = []
    offsets: list[int] = []
    for index in range(num_perm):
        digest = hashlib.sha1(f"memfw-affine32:{seed}:{index}".encode("ascii")).digest()
        slopes.append((int.from_bytes(digest[:4], "little", signed=False) | 1) & _UINT32_MASK)
        offsets.append(int.from_bytes(digest[4:8], "little", signed=False) & _UINT32_MASK)
    return tuple(slopes), tuple(offsets)


class BuiltinMinHash:
    """Deterministic pure-Python MinHash with locked ``sha1`` + ``affine32`` parameters."""

    def __init__(
        self,
        num_perm: int = MINHASH_NUM_PERM,
        seed: int = MINHASH_SEED,
        hashfunc: Callable[[bytes], int] = sha1_hash32,
        scheme: str = MINHASH_PERMUTATION_SCHEME,
    ) -> None:
        if num_perm < 1:
            raise ValueError("num_perm must be >= 1")
        if scheme != MINHASH_PERMUTATION_SCHEME:
            raise ValueError(f"unsupported permutation scheme: {scheme!r}")
        if not callable(hashfunc):
            raise TypeError("hashfunc must be callable")
        self.num_perm = num_perm
        self.seed = seed
        self.hashfunc = hashfunc
        self.scheme = scheme
        self._slopes, self._offsets = _affine32_coefficients(num_perm, seed)
        self.hashvalues: list[int] = [_UINT32_MASK] * num_perm

    def update(self, value: bytes) -> None:
        mixed = _fmix32(self.hashfunc(value))
        values = self.hashvalues
        for index, (slope, offset) in enumerate(zip(self._slopes, self._offsets, strict=True)):
            candidate = (slope * mixed + offset) & _UINT32_MASK
            if candidate < values[index]:
                values[index] = candidate

    def jaccard(self, other: BuiltinMinHash) -> float:
        if len(self.hashvalues) != len(other.hashvalues):
            raise ValueError("cannot compare MinHash sketches with different num_perm")
        matches = sum(1 for a, b in zip(self.hashvalues, other.hashvalues, strict=True) if a == b)
        return matches / len(self.hashvalues)


class BuiltinMinHashLSH:
    """Deterministic pure-Python LSH index matching ``datasketch.MinHashLSH`` banding."""

    def __init__(
        self,
        threshold: float = LSH_THRESHOLD,
        num_perm: int = MINHASH_NUM_PERM,
        params: tuple[int, int] | None = None,
    ) -> None:
        self.threshold = threshold
        self.num_perm = num_perm
        if params is not None:
            bands, rows = params
        else:
            bands, rows = optimal_lsh_params(threshold, num_perm)
        if bands < 1 or rows < 1 or bands * rows > num_perm:
            raise ValueError("invalid LSH banding parameters")
        self.b = bands
        self.r = rows
        self._band_fmt = f"<{self.r}I"
        self._tables: list[dict[bytes, list[str]]] = [defaultdict(list) for _ in range(self.b)]
        self._keys: set[str] = set()

    def _band_keys(self, minhash: BuiltinMinHash) -> list[bytes]:
        if len(minhash.hashvalues) != self.num_perm:
            raise ValueError("MinHash num_perm does not match LSH num_perm")
        keys: list[bytes] = []
        for band_index in range(self.b):
            start = band_index * self.r
            band = minhash.hashvalues[start : start + self.r]
            keys.append(struct.pack(self._band_fmt, *band))
        return keys

    def insert(self, key: str, minhash: BuiltinMinHash) -> None:
        if key in self._keys:
            raise ValueError(f"duplicate LSH key: {key}")
        self._keys.add(key)
        for table, band_key in zip(self._tables, self._band_keys(minhash), strict=True):
            table[band_key].append(key)

    def query(self, minhash: BuiltinMinHash) -> list[str]:
        candidates: set[str] = set()
        for table, band_key in zip(self._tables, self._band_keys(minhash), strict=True):
            candidates.update(table.get(band_key, ()))
        return sorted(candidates)


def _signature_flags(callable_obj: Any) -> dict[str, bool]:
    try:
        sig = inspect.signature(callable_obj)
    except (TypeError, ValueError):
        return {
            "accepts_num_perm": False,
            "accepts_seed": False,
            "accepts_hashfunc": False,
            "accepts_scheme": False,
            "accepts_kwargs": False,
        }
    params = sig.parameters
    has_kwargs = any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values())
    return {
        "accepts_num_perm": has_kwargs or "num_perm" in params,
        "accepts_seed": has_kwargs or "seed" in params,
        "accepts_hashfunc": has_kwargs or "hashfunc" in params,
        "accepts_scheme": has_kwargs or "scheme" in params,
        "accepts_kwargs": has_kwargs,
    }


def probe_datasketch(*, require_pinned_version: bool = True) -> dict[str, Any]:
    """Inspect whether ``datasketch==2.0.0`` is importable and honors the locked scheme."""

    base: dict[str, Any] = {
        "available": False,
        "usable": False,
        "backend": "builtin_minhash_lsh",
        "version": None,
        "expected_version": EXPECTED_DATASKETCH_VERSION,
        "version_match": False,
        "hash_scheme": MINHASH_SCHEME,
        "hashfunc": MINHASH_HASHFUNC_NAME,
        "permutation_scheme": MINHASH_PERMUTATION_SCHEME,
        "scheme_accepted": False,
        "hashfunc_accepted": False,
        "seed_accepted": False,
        "fallback_reason": None,
        "python_version": platform.python_version(),
    }
    if forced("datasketch"):
        base["fallback_reason"] = "fallback_forced"
        return base
    try:
        module = importlib.import_module("datasketch")
    except ImportError:
        base["fallback_reason"] = "datasketch_not_installed"
        return base

    raw_version = getattr(module, "__version__", None)
    version = str(raw_version) if raw_version is not None else None
    minhash_cls = getattr(module, "MinHash", None)
    lsh_cls = getattr(module, "MinHashLSH", None)
    base["available"] = True
    base["version"] = version
    base["version_match"] = version == EXPECTED_DATASKETCH_VERSION

    if not callable(minhash_cls) or not callable(lsh_cls):
        base["fallback_reason"] = "datasketch_missing_api"
        return base

    flags = _signature_flags(minhash_cls)
    base["scheme_accepted"] = flags["accepts_scheme"]
    base["hashfunc_accepted"] = flags["accepts_hashfunc"]
    base["seed_accepted"] = flags["accepts_seed"]

    if require_pinned_version and not base["version_match"]:
        found = version or "unknown"
        base["fallback_reason"] = (
            f"datasketch_version_mismatch:{found}!={EXPECTED_DATASKETCH_VERSION}"
        )
        return base

    if not flags["accepts_hashfunc"]:
        base["fallback_reason"] = "datasketch_hashfunc_unsupported"
        return base

    base["usable"] = True
    base["backend"] = "datasketch"
    return base


def _prepare_documents(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    documents: list[dict[str, Any]] = []
    for row in rows:
        doc_id = row.get("id")
        text = row.get("text")
        if not doc_id or not text:
            continue
        key = str(doc_id)
        if key in seen_ids:
            continue
        seen_ids.add(key)
        documents.append(dict(row))
    return documents


def _is_okf_conflict(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    topic = left.get("topic")
    if not topic or topic != right.get("topic"):
        return False
    return {left.get("okf_status"), right.get("okf_status")} == {"stable", "deprecated"}


def _make_datasketch_minhash(
    minhash_cls: Any,
    flags: Mapping[str, bool],
    *,
    num_perm: int,
    seed: int,
) -> Any:
    kwargs: dict[str, Any] = {}
    if flags["accepts_num_perm"]:
        kwargs["num_perm"] = num_perm
    if flags["accepts_seed"]:
        kwargs["seed"] = seed
    if flags["accepts_hashfunc"]:
        kwargs["hashfunc"] = sha1_hash32
    if flags["accepts_scheme"]:
        kwargs["scheme"] = MINHASH_PERMUTATION_SCHEME
    return minhash_cls(**kwargs)


def _index_documents(
    documents: list[dict[str, Any]],
    shingles_by_id: dict[str, tuple[str, ...]],
    *,
    lsh: Any,
    make_minhash: Callable[[], Any],
    started: float | None,
    max_seconds: float | None,
    monotonic: Callable[[], float],
) -> tuple[dict[str, Any], bool]:
    minhashes: dict[str, Any] = {}
    time_exceeded = False
    for doc in documents:
        if max_seconds is not None and started is not None and monotonic() - started >= max_seconds:
            time_exceeded = True
            break
        doc_id = str(doc["id"])
        shingles = shingles_by_id.get(doc_id, ())
        if not shingles:
            continue
        mh = make_minhash()
        for shingle in shingles:
            mh.update(shingle.encode("utf-8"))
        lsh.insert(doc_id, mh)
        minhashes[doc_id] = mh
    return minhashes, time_exceeded


def _build_candidate(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    *,
    left_shingles: tuple[str, ...],
    right_shingles: tuple[str, ...],
    minhash_score: float,
    exact_score: float,
    backend: str,
    permutation_scheme: str,
    datasketch_version: str | None,
    fallback_reason: str | None,
    num_perm: int,
    threshold: float,
    verify_threshold: float,
    shingle_n: int,
    bands: int,
    rows_per_band: int,
) -> Candidate:
    left_id = str(left["id"])
    right_id = str(right["id"])
    left_set = set(left_shingles)
    right_set = set(right_shingles)
    return Candidate(
        operation="curate",
        action="merge",
        memory_ids=[left_id, right_id],
        reason="near-duplicate-memory",
        oid=str(left.get("topic") or ""),
        changes={
            "merge_into": left_id,
            "similarity": round(exact_score, 4),
            "minhash_jaccard": round(minhash_score, 4),
            "exact_jaccard": round(exact_score, 4),
            "dedup_backend": backend,
            "hash_scheme": MINHASH_SCHEME,
            "permutation_scheme": permutation_scheme,
            "datasketch_version": datasketch_version,
            "fallback_reason": fallback_reason,
            "per_step_scores": {
                "step_1_shingle": {
                    "shingle_char_n": shingle_n,
                    "left_shingle_count": len(left_set),
                    "right_shingle_count": len(right_set),
                    "shared_shingle_count": len(left_set & right_set),
                    "hash_scheme": MINHASH_SCHEME,
                    "hashfunc": MINHASH_HASHFUNC_NAME,
                },
                "step_2_minhash_lsh": {
                    "backend": backend,
                    "permutation_scheme": permutation_scheme,
                    "num_perm": num_perm,
                    "threshold": threshold,
                    "bands": bands,
                    "rows_per_band": rows_per_band,
                    "lsh_candidate_hit": True,
                    "minhash_jaccard": round(minhash_score, 4),
                },
                "step_3_exact_verify": {
                    "exact_jaccard": round(exact_score, 4),
                    "verify_threshold": verify_threshold,
                    "passed": True,
                },
            },
        },
    )


def _query_lsh_candidates(
    documents: list[dict[str, Any]],
    shingles_by_id: dict[str, tuple[str, ...]],
    minhashes: dict[str, Any],
    lsh: Any,
    *,
    backend: str,
    permutation_scheme: str,
    datasketch_version: str | None,
    fallback_reason: str | None,
    num_perm: int,
    threshold: float,
    verify_threshold: float,
    shingle_n: int,
    bands: int,
    rows_per_band: int,
    started: float | None,
    max_seconds: float | None,
    monotonic: Callable[[], float],
) -> tuple[list[Candidate], int, int, bool]:
    doc_by_id = {str(doc["id"]): doc for doc in documents}
    index_by_id = {str(doc["id"]): idx for idx, doc in enumerate(documents)}
    indexed_ids = [str(doc["id"]) for doc in documents if str(doc["id"]) in minhashes]

    candidates: list[Candidate] = []
    candidate_pairs_checked = 0
    skipped_conflict_pairs = 0
    seen_pairs: set[tuple[str, str]] = set()
    time_exceeded = False

    if len(indexed_ids) < 2:
        return candidates, candidate_pairs_checked, skipped_conflict_pairs, time_exceeded

    for left_id in indexed_ids:
        if max_seconds is not None and started is not None and monotonic() - started >= max_seconds:
            time_exceeded = True
            break
        raw_hits = list(lsh.query(minhashes[left_id]))
        ordered_hits = sorted(
            {str(item) for item in raw_hits if str(item) in index_by_id},
            key=lambda item: index_by_id[item],
        )
        left_idx = index_by_id[left_id]
        for right_id in ordered_hits:
            if index_by_id[right_id] <= left_idx:
                continue
            pair = (left_id, right_id)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            left_doc = doc_by_id[left_id]
            right_doc = doc_by_id[right_id]
            if _is_okf_conflict(left_doc, right_doc):
                skipped_conflict_pairs += 1
                continue
            candidate_pairs_checked += 1
            minhash_score = float(minhashes[left_id].jaccard(minhashes[right_id]))
            exact_score = exact_jaccard(shingles_by_id[left_id], shingles_by_id[right_id])
            if exact_score >= verify_threshold:
                candidates.append(
                    _build_candidate(
                        left_doc,
                        right_doc,
                        left_shingles=shingles_by_id[left_id],
                        right_shingles=shingles_by_id[right_id],
                        minhash_score=minhash_score,
                        exact_score=exact_score,
                        backend=backend,
                        permutation_scheme=permutation_scheme,
                        datasketch_version=datasketch_version,
                        fallback_reason=fallback_reason,
                        num_perm=num_perm,
                        threshold=threshold,
                        verify_threshold=verify_threshold,
                        shingle_n=shingle_n,
                        bands=bands,
                        rows_per_band=rows_per_band,
                    )
                )
    return candidates, candidate_pairs_checked, skipped_conflict_pairs, time_exceeded


def _run_backend(
    documents: list[dict[str, Any]],
    shingles_by_id: dict[str, tuple[str, ...]],
    *,
    backend: str,
    lsh: Any,
    make_minhash: Callable[[], Any],
    permutation_scheme: str,
    datasketch_version: str | None,
    fallback_reason: str | None,
    num_perm: int,
    threshold: float,
    verify_threshold: float,
    shingle_n: int,
    started: float | None,
    max_seconds: float | None,
    monotonic: Callable[[], float],
) -> tuple[list[Candidate], int, int, int, int, int, bool]:
    default_bands, default_rows = optimal_lsh_params(threshold, num_perm)
    bands = int(getattr(lsh, "b", 0) or default_bands)
    rows_per_band = int(getattr(lsh, "r", 0) or default_rows)
    minhashes, time_exceeded = _index_documents(
        documents,
        shingles_by_id,
        lsh=lsh,
        make_minhash=make_minhash,
        started=started,
        max_seconds=max_seconds,
        monotonic=monotonic,
    )
    if time_exceeded:
        return [], len(minhashes), 0, 0, bands, rows_per_band, True
    candidates, checked, skipped_conflicts, query_exceeded = _query_lsh_candidates(
        documents,
        shingles_by_id,
        minhashes,
        lsh,
        backend=backend,
        permutation_scheme=permutation_scheme,
        datasketch_version=datasketch_version,
        fallback_reason=fallback_reason,
        num_perm=num_perm,
        threshold=threshold,
        verify_threshold=verify_threshold,
        shingle_n=shingle_n,
        bands=bands,
        rows_per_band=rows_per_band,
        started=started,
        max_seconds=max_seconds,
        monotonic=monotonic,
    )
    return (
        candidates,
        len(minhashes),
        checked,
        skipped_conflicts,
        bands,
        rows_per_band,
        query_exceeded,
    )


def dedup_lsh_candidates(
    rows: Iterable[Mapping[str, Any]],
    *,
    threshold: float = LSH_THRESHOLD,
    verify_threshold: float | None = None,
    num_perm: int = MINHASH_NUM_PERM,
    shingle_n: int = SHINGLE_CHAR_N,
    seed: int = MINHASH_SEED,
    require_pinned_version: bool = True,
    started: float | None = None,
    max_seconds: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[list[Candidate], dict[str, Any]]:
    """Detect near-duplicate memory candidates using locked-scheme MinHash + LSH.

    Always produces human-reviewed ``Candidate`` objects without original text.
    """

    effective_verify = threshold if verify_threshold is None else verify_threshold
    if not 0.0 < threshold < 1.0:
        raise ValueError("threshold must be in (0.0, 1.0)")
    if not 0.0 <= effective_verify <= 1.0:
        raise ValueError("verify_threshold must be in [0.0, 1.0]")

    documents = _prepare_documents(rows)
    probe = probe_datasketch(require_pinned_version=require_pinned_version)
    backend = str(probe["backend"])
    fallback_reason: str | None = probe["fallback_reason"]
    datasketch_version: str | None = probe["version"]
    permutation_scheme = (
        MINHASH_PERMUTATION_SCHEME
        if backend == "builtin_minhash_lsh" or probe["scheme_accepted"]
        else "default_unverified"
    )
    bands, rows_per_band = optimal_lsh_params(threshold, num_perm)
    shingles_by_id = {
        str(doc["id"]): shingle_text(str(doc["text"]), n=shingle_n) for doc in documents
    }

    candidates: list[Candidate] = []
    documents_indexed = 0
    candidate_pairs_checked = 0
    skipped_conflict_pairs = 0
    time_exceeded = False

    if documents and backend == "datasketch":
        try:
            module = importlib.import_module("datasketch")
            flags = _signature_flags(module.MinHash)
            lsh = module.MinHashLSH(threshold=threshold, num_perm=num_perm)
            (
                candidates,
                documents_indexed,
                candidate_pairs_checked,
                skipped_conflict_pairs,
                bands,
                rows_per_band,
                time_exceeded,
            ) = _run_backend(
                documents,
                shingles_by_id,
                backend=backend,
                lsh=lsh,
                make_minhash=lambda: _make_datasketch_minhash(
                    module.MinHash, flags, num_perm=num_perm, seed=seed
                ),
                permutation_scheme=permutation_scheme,
                datasketch_version=datasketch_version,
                fallback_reason=fallback_reason,
                num_perm=num_perm,
                threshold=threshold,
                verify_threshold=effective_verify,
                shingle_n=shingle_n,
                started=started,
                max_seconds=max_seconds,
                monotonic=monotonic,
            )
        except (TypeError, ValueError, RuntimeError, OSError) as exc:
            backend = "builtin_minhash_lsh"
            permutation_scheme = MINHASH_PERMUTATION_SCHEME
            fallback_reason = f"datasketch_runtime_error:{type(exc).__name__}"

    if documents and backend == "builtin_minhash_lsh":
        builtin_lsh = BuiltinMinHashLSH(threshold=threshold, num_perm=num_perm)
        (
            candidates,
            documents_indexed,
            candidate_pairs_checked,
            skipped_conflict_pairs,
            bands,
            rows_per_band,
            time_exceeded,
        ) = _run_backend(
            documents,
            shingles_by_id,
            backend=backend,
            lsh=builtin_lsh,
            make_minhash=lambda: BuiltinMinHash(
                num_perm=num_perm,
                seed=seed,
                hashfunc=sha1_hash32,
                scheme=MINHASH_PERMUTATION_SCHEME,
            ),
            permutation_scheme=permutation_scheme,
            datasketch_version=datasketch_version,
            fallback_reason=fallback_reason,
            num_perm=num_perm,
            threshold=threshold,
            verify_threshold=effective_verify,
            shingle_n=shingle_n,
            started=started,
            max_seconds=max_seconds,
            monotonic=monotonic,
        )

    report: dict[str, Any] = {
        "dedup_backend": backend,
        "hash_scheme": MINHASH_SCHEME,
        "hashfunc": MINHASH_HASHFUNC_NAME,
        "permutation_scheme": permutation_scheme,
        "datasketch_version": datasketch_version,
        "expected_datasketch_version": EXPECTED_DATASKETCH_VERSION,
        "fallback_reason": fallback_reason,
        "num_perm": num_perm,
        "seed": seed,
        "threshold": threshold,
        "verify_threshold": effective_verify,
        "shingle_char_n": shingle_n,
        "bands": bands,
        "rows_per_band": rows_per_band,
        "documents_total": len(documents),
        "documents_indexed": documents_indexed,
        "candidate_pairs_checked": candidate_pairs_checked,
        "matched_pairs": len(candidates),
        "skipped_conflict_pairs": skipped_conflict_pairs,
        "time_exceeded": time_exceeded,
    }
    return candidates, report


__all__ = [
    "EXPECTED_DATASKETCH_VERSION",
    "LSH_FN_WEIGHT",
    "LSH_FP_WEIGHT",
    "LSH_THRESHOLD",
    "MINHASH_HASHFUNC_NAME",
    "MINHASH_NUM_PERM",
    "MINHASH_PERMUTATION_SCHEME",
    "MINHASH_SCHEME",
    "MINHASH_SEED",
    "SHINGLE_CHAR_N",
    "BuiltinMinHash",
    "BuiltinMinHashLSH",
    "dedup_lsh_candidates",
    "exact_jaccard",
    "normalize_dedup_text",
    "optimal_lsh_params",
    "probe_datasketch",
    "sha1_hash32",
    "shingle_text",
]
