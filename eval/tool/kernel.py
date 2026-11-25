"""Recall-kernel backend for one eval-bank directory.

Memory search goes through ``SimpleFtsProvider`` and ``RecallKernel``.
bm25s is an in-process provider. Qdrant is an in-process hashed bag of
words: it does not open a socket and it does not read a service address.
The simple extension is declined so the index stays unicode61 on every
machine. Bank ids are stored as hashes that match the kernel's memory-id
rule; the eval id and its status stay in this process.

An arm's ``query_shape`` decides the string handed to the kernel. ``raw``
(the default) is the question text. ``quoted_and_tokens`` is the previous
tool's string, kept so old numbers can be reproduced. ``or_tokens`` (outside
the spec, explicit only) joins the quoted tokens with OR for the FTS source;
bm25s and qdrant have no operators, so they get the ``quoted_and_tokens``
string there and an ``OR`` word never becomes a query term.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

from eval.tool.arms import QUERY_SHAPES
from memfw.ports.types import Availability, Candidate
from memfw.recall.boundary import RecallBoundary
from memfw.recall.kernel import RecallKernel
from memfw.recall.policy import FilterPolicy, MemoryMeta
from memfw.recall.resolve import Resolution
from memfw.recall.simple_fts import SimpleFtsProvider, SimpleUnavailable

_TOKEN = re.compile(r"[A-Za-z0-9]+")
_KEEP = 20
_DIM = 32
_COMMIT = re.compile(r"[0-9a-f]{40}")
_BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,80}")


def _load_bm25s() -> Any:
    import bm25s

    return bm25s


def _refuse_simple(_connection: sqlite3.Connection) -> None:
    raise SimpleUnavailable()


def _row_id(eval_id: str) -> str:
    return hashlib.sha256(eval_id.encode("utf-8")).hexdigest()[:20]


def _match_query(query: str, joiner: str = " ") -> str:
    tokens = _TOKEN.findall(query)
    if not tokens:
        return ""
    return joiner.join('"' + token.replace('"', '""') + '"' for token in tokens)


def query_shape_of(arm: dict[str, Any]) -> str:
    """The arm's query shape. An arm without one is ``raw``."""

    shape = arm.get("query_shape", "raw")
    if not isinstance(shape, str) or shape not in QUERY_SHAPES:
        raise ValueError("invalid_query_shape")
    return shape


def _shaped_query(query: str, shape: str, source: str) -> str:
    if shape == "or_tokens" and source == "fts":
        return _match_query(query, " OR ")
    if shape in {"quoted_and_tokens", "or_tokens"}:
        return _match_query(query)
    return query if query.strip() else ""


def _vector(text: str) -> list[float]:
    values = [0.0] * _DIM
    for token in _TOKEN.findall(text.casefold()):
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        values[digest[0] % _DIM] += 1.0 if digest[1] % 2 == 0 else -1.0
    norm = math.sqrt(sum(item * item for item in values))
    if norm == 0.0:
        return values
    return [item / norm for item in values]


def _cosine(left: list[float], right: list[float]) -> float:
    return sum(a * b for a, b in zip(left, right, strict=True))


def _package_version(name: str) -> str:
    try:
        from importlib.metadata import version
    except ImportError:
        return ""
    try:
        return version(name)
    except Exception:
        return ""


def _git_identity() -> tuple[str, str]:
    here = Path(__file__).resolve()
    root: Path | None = None
    for parent in (here, *here.parents):
        if (parent / ".git").exists():
            root = parent
            break
    if root is None:
        return "", ""
    try:
        commit = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        branch = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return "", ""
    if _COMMIT.fullmatch(commit) is None:
        commit = ""
    if _BRANCH.fullmatch(branch) is None:
        branch = ""
    return branch, commit


class _MapResolver:
    def __init__(self, metas: dict[str, MemoryMeta]) -> None:
        self.metas = metas

    def resolve(self, refs: list[str]) -> dict[str, Resolution]:
        return {ref: Resolution(ref, self.metas[ref]) for ref in refs if ref in self.metas}


class _HashQdrant:
    """In-process stand-in. No socket and no service address."""

    name = "qdrant"
    lexical = False

    def __init__(self, docs: list[dict[str, str]], version: str) -> None:
        self.docs = docs
        self.vectors = [_vector(doc["text"]) for doc in docs]
        self.projection_version = version

    def available(self) -> Availability:
        return Availability.ok()

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: object,
        tenant: str,
        as_of: object,
    ) -> list[Candidate]:
        del budget, tenant, as_of
        query_vector = _vector(query)
        if not any(query_vector):
            return []
        ranked: list[tuple[float, str]] = []
        for doc, vector in zip(self.docs, self.vectors, strict=True):
            score = _cosine(query_vector, vector)
            if score > 0.0:
                ranked.append((score, doc["row_id"]))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        return [
            Candidate(
                ref=row_id,
                ref_kind="memory_id",
                score=score,
                provider=self.name,
                rank=index,
            )
            for index, (score, row_id) in enumerate(ranked[:limit], start=1)
        ]


class _Bm25Provider:
    name = "bm25s"
    lexical = True

    def __init__(self, docs: list[dict[str, str]], model: Any, version: str) -> None:
        self.docs = docs
        self.model = model
        self.projection_version = version

    def available(self) -> Availability:
        return Availability.ok()

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: object,
        tenant: str,
        as_of: object,
    ) -> list[Candidate]:
        del budget, tenant, as_of
        if not self.docs:
            return []
        bm25s = _load_bm25s()
        tokens = bm25s.tokenize([query], stopwords=[], show_progress=False)
        found = self.model.retrieve(
            tokens,
            k=min(limit, len(self.docs)),
            show_progress=False,
            leave_progress=False,
        )
        documents = found.documents if hasattr(found, "documents") else found[0]
        scores = found.scores if hasattr(found, "scores") else found[1]
        hits: list[Candidate] = []
        for index, score in zip(documents[0], scores[0], strict=True):
            if float(score) <= 0.0:
                continue
            doc = self.docs[int(index)]
            hits.append(
                Candidate(
                    ref=doc["row_id"],
                    ref_kind="memory_id",
                    score=float(score),
                    provider=self.name,
                    rank=len(hits) + 1,
                )
            )
        return hits


class KernelIndex:
    """One public bank, searched by the recall kernel."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.docs: list[dict[str, str]] = []
        self.by_row: dict[str, dict[str, str]] = {}
        self.aliases: list[dict[str, str]] = []
        self._load()
        self.connection = sqlite3.connect(":memory:", check_same_thread=False)
        self.fts_provider = SimpleFtsProvider(self.connection, loader=_refuse_simple)
        for doc in self.docs:
            self.fts_provider.index(doc["row_id"], doc["text"])
        digest = hashlib.sha256(
            "\n".join(doc["id"] for doc in self.docs).encode("utf-8")
        ).hexdigest()[:16]
        jieba_version = _package_version("jieba") or "missing"
        self._fts_version = f"fts-unicode61-jieba-{jieba_version}-{digest}"
        self.fts_provider.projection_version = self._fts_version
        self._metas = {
            doc["row_id"]: MemoryMeta(
                memory_id=doc["row_id"],
                tenant="",
                status="unconfirmed",
                source="bank",
            )
            for doc in self.docs
        }
        self._resolver = _MapResolver(self._metas)
        self._policy = FilterPolicy.compat_fts(tenant="", include_history=True)
        self._bm25: _Bm25Provider | None = None
        self._bm25_reason = ""
        self._bm25_version = ""
        try:
            bm25s = _load_bm25s()
        except ImportError:
            self._bm25_reason = "bm25s_unavailable"
        else:
            bm25_version = getattr(bm25s, "__version__", "") or _package_version("bm25s")
            self._bm25_version = f"bm25s-{bm25_version}"
            if self.docs:
                tokens = bm25s.tokenize(
                    [doc["text"] for doc in self.docs],
                    stopwords=[],
                    show_progress=False,
                )
                model = bm25s.BM25()
                model.index(tokens, show_progress=False)
                self._bm25 = _Bm25Provider(self.docs, model, self._bm25_version)
        self._qdrant_version = f"qdrant-fake-{digest}"
        self._qdrant = _HashQdrant(self.docs, self._qdrant_version)
        self._branch, self._commit = _git_identity()

    def result_schema(self) -> str:
        return "eval-baseline-v1"

    def provenance(self) -> dict[str, str]:
        return {"git_branch": self._branch, "git_commit": self._commit}

    def adapters(self) -> list[dict[str, str]]:
        return [
            {
                "name": "fts",
                "projection_version": self._fts_version,
                "embed_fingerprint": "none",
            },
            {
                "name": "bm25s",
                "projection_version": self._bm25_version,
                "embed_fingerprint": "none",
            },
            {
                "name": "qdrant",
                "projection_version": self._qdrant_version,
                "embed_fingerprint": "hashed-bow-v1",
            },
        ]

    def arm_settings(self, arm: dict[str, Any]) -> dict[str, str]:
        """Settings this backend applied to ``arm``, for the manifest and summary."""

        return {"query_shape": query_shape_of(arm)}

    def retrieve(self, question: dict[str, Any], arm: dict[str, Any]) -> list[dict[str, Any]]:
        query = str(question["query"])
        shape = query_shape_of(arm)
        channels: list[dict[str, Any]] = []
        if arm["memory"] or arm["multihop"]:
            hits, partial = self._hits(self.fts_provider, query, shape)
            if arm["multihop"]:
                hits, more = self._expand(query, hits, shape)
                partial = partial or more
            channels.append(_channel("memory", hits, partial))
        if arm["bm25s"]:
            channel: dict[str, Any] = {"name": "bm25s", "hits": []}
            if self._bm25 is None:
                channel["reason"] = self._bm25_reason or "bm25s_unavailable"
            else:
                bm25_hits, partial = self._hits(self._bm25, query, shape)
                channel = _channel("bm25s", bm25_hits, partial)
            channels.append(channel)
        if arm["qdrant"]:
            qdrant_hits, partial = self._hits(self._qdrant, query, shape)
            channels.append(_channel("qdrant", qdrant_hits, partial))
        return channels

    def _expand(
        self, query: str, hits: list[dict[str, str]], shape: str
    ) -> tuple[list[dict[str, str]], bool]:
        folded = query.casefold()
        phrases = sorted(self.aliases, key=lambda item: len(item["alias"]), reverse=True)
        front: list[dict[str, str]] = []
        seen: set[str] = set()
        partial = False
        for item in phrases:
            alias = item["alias"].casefold()
            if alias not in folded:
                continue
            found, missed = self._hits(self.fts_provider, item["canonical"], shape)
            partial = partial or missed
            for hit in found:
                if hit["id"] in seen:
                    continue
                seen.add(hit["id"])
                front.append(hit)
        for hit in hits:
            if hit["id"] in seen:
                continue
            seen.add(hit["id"])
            front.append(hit)
        return front[:_KEEP], partial

    def _hits(self, provider: Any, query: str, shape: str) -> tuple[list[dict[str, str]], bool]:
        """Kernel hits and whether the kernel reported the provider as not ok.

        A partial outcome keeps the previous rule (no hits) and is now also
        reported, so an unavailable source is counted instead of looking empty.
        """

        text = _shaped_query(query, shape, provider.name)
        if not text:
            return [], False
        kernel = RecallKernel([provider], resolvers={"memory_id": self._resolver})
        outcome = kernel.search(
            text,
            RecallBoundary(
                tier="fast",
                sources=(provider.name,),
                limit=_KEEP,
                filters=self._policy,
            ),
        )
        if outcome.partial:
            return [], True
        found: list[dict[str, str]] = []
        for hit in outcome.hits:
            doc = self.by_row.get(hit.memory_id)
            if doc is None:
                continue
            found.append({"id": doc["id"], "status": doc["status"]})
        return found, False

    def _load(self) -> None:
        vault = self.root / "vault"
        if vault.is_dir():
            for path in sorted(vault.glob("*.md")):
                if path.is_symlink():
                    continue
                eval_id, status, text = _parse_memory(path.read_text(encoding="utf-8"))
                self._add(eval_id, status, text)
        notes = self.root / "notes"
        if notes.is_dir():
            for path in sorted(notes.rglob("*.md")):
                if path.is_symlink():
                    continue
                relative = path.relative_to(notes).as_posix()
                text = path.read_text(encoding="utf-8")
                if "\n# Current\n" in f"\n{text}":
                    self._add(f"kh:{relative}#Current", "current", text)
        conversations = self.root / "conversations"
        if conversations.is_dir():
            for path in sorted(conversations.glob("*.jsonl")):
                if path.is_symlink():
                    continue
                for line in path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    self._add(str(row["id"]), "current", str(row.get("text", "")))
        alias_path = self.root / "aliases.json"
        if alias_path.is_file() and not alias_path.is_symlink():
            payload = json.loads(alias_path.read_text(encoding="utf-8"))
            self.aliases = [
                item
                for item in payload.get("items", [])
                if isinstance(item, dict) and item.get("alias") and item.get("canonical")
            ]

    def _add(self, eval_id: str, status: str, text: str) -> None:
        row_id = _row_id(eval_id)
        if row_id in self.by_row:
            raise ValueError("row_id")
        doc = {
            "id": eval_id,
            "status": status or "current",
            "text": text,
            "row_id": row_id,
        }
        self.docs.append(doc)
        self.by_row[row_id] = doc


def _channel(name: str, hits: list[dict[str, str]], partial: bool) -> dict[str, Any]:
    channel: dict[str, Any] = {"name": name, "hits": hits}
    if partial:
        channel["reason"] = f"{name}_unavailable"
    return channel


def _parse_memory(text: str) -> tuple[str, str, str]:
    if not text.startswith("---\n"):
        raise ValueError("memory_front_matter")
    end = text.find("\n---\n", 4)
    if end < 0:
        raise ValueError("memory_front_matter")
    fields: dict[str, str] = {}
    for line in text[4:end].splitlines():
        key, separator, value = line.partition(":")
        if separator:
            fields[key.strip()] = value.strip()
    return fields["id"], fields.get("status", "current"), text[end + 5 :]


__all__ = ["KernelIndex", "query_shape_of"]
