"""In-process lexical index over a public eval bank directory.

No network. Qdrant is reported unavailable unless a client is injected,
and this backend never injects one.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

_TOKEN = re.compile(r"[a-z0-9]+")
_KEEP = 20


class LexicalIndex:
    """Token-overlap search plus optional bm25s over the bank's own files."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.docs: list[dict[str, str]] = []
        self.by_id: dict[str, dict[str, str]] = {}
        self.aliases: list[dict[str, str]] = []
        self._load()
        self.fingerprint = hashlib.sha256(
            "\n".join(sorted(self.by_id)).encode()
        ).hexdigest()
        self._bm25: Any = None
        self._bm25_ready = False
        self.bm25s_version = _package_version("bm25s")

    def retrieve(self, question: dict[str, Any], arm: dict[str, Any]) -> list[dict[str, Any]]:
        channels: list[dict[str, Any]] = []
        if arm["memory"] or arm["multihop"]:
            hits = self._overlap(str(question["query"]))
            if arm["multihop"]:
                hits = self._boost(str(question["query"]), hits)
            channels.append({"name": "memory", "hits": hits})
        if arm["bm25s"]:
            hits, reason = self._bm25_channel(str(question["query"]))
            channel: dict[str, Any] = {"name": "bm25s", "hits": hits}
            if reason:
                channel["reason"] = reason
            channels.append(channel)
        if arm["qdrant"]:
            channels.append({"name": "qdrant", "hits": [], "reason": "qdrant_unavailable"})
        return channels

    def adapters(self) -> list[dict[str, str]]:
        bm25_version = self.bm25s_version
        return [
            {
                "name": "lexical-memory",
                "projection_version": self.fingerprint,
                "embed_fingerprint": "none",
            },
            {
                "name": "bm25s",
                "projection_version": f"bm25s-{bm25_version}" if bm25_version else "",
                "embed_fingerprint": "none",
            },
            {
                "name": "qdrant",
                "projection_version": "",
                "embed_fingerprint": "none",
            },
        ]

    def _overlap(self, query: str) -> list[dict[str, str]]:
        tokens = set(_TOKEN.findall(query.casefold()))
        scored: list[tuple[int, str, str]] = []
        for doc in self.docs:
            overlap = len(tokens & doc["tokens"])
            if overlap <= 0:
                continue
            scored.append((overlap, doc["id"], doc["status"]))
        scored.sort(key=lambda row: (-row[0], row[1]))
        return [{"id": item, "status": status} for _score, item, status in scored[:_KEEP]]

    def _boost(self, query: str, hits: list[dict[str, str]]) -> list[dict[str, str]]:
        folded = query.casefold()
        phrases = sorted(self.aliases, key=lambda item: len(item["alias"]), reverse=True)
        front: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in phrases:
            if item["alias"].casefold() not in folded:
                continue
            memory_id = item["memory_id"]
            if memory_id in seen:
                continue
            doc = self.by_id.get(memory_id)
            if doc is None:
                continue
            seen.add(memory_id)
            front.append({"id": memory_id, "status": doc["status"]})
        for hit in hits:
            if hit["id"] in seen:
                continue
            seen.add(hit["id"])
            front.append(hit)
        return front[:_KEEP]

    def _bm25_channel(self, query: str) -> tuple[list[dict[str, str]], str | None]:
        if not self.bm25s_version:
            return [], "bm25s_unavailable"
        self._ensure_bm25()
        if self._bm25 is None:
            return [], "bm25s_unavailable"
        import bm25s

        tokens = bm25s.tokenize([query], stopwords=[], show_progress=False)
        found = self._bm25.retrieve(
            tokens,
            k=min(_KEEP, len(self.docs)),
            show_progress=False,
            leave_progress=False,
        )
        documents = found.documents if hasattr(found, "documents") else found[0]
        scores = found.scores if hasattr(found, "scores") else found[1]
        hits: list[dict[str, str]] = []
        for index, score in zip(documents[0], scores[0], strict=True):
            if float(score) <= 0:
                continue
            doc = self.docs[int(index)]
            hits.append({"id": doc["id"], "status": doc["status"]})
        return hits, None

    def _ensure_bm25(self) -> None:
        if self._bm25_ready:
            return
        self._bm25_ready = True
        import bm25s

        tokens = bm25s.tokenize(
            [doc["text"] for doc in self.docs],
            stopwords=[],
            show_progress=False,
        )
        retriever = bm25s.BM25()
        retriever.index(tokens, show_progress=False)
        self._bm25 = retriever

    def _load(self) -> None:
        vault = self.root / "vault"
        if vault.is_dir():
            for path in sorted(vault.glob("*.md")):
                self._add(*_parse_memory(path.read_text(encoding="utf-8")))
        notes = self.root / "notes"
        if notes.is_dir():
            for path in sorted(notes.rglob("*.md")):
                relative = path.relative_to(notes).as_posix()
                text = path.read_text(encoding="utf-8")
                if "\n# Current\n" in f"\n{text}":
                    self._add(f"kh:{relative}#Current", "current", text)
        conversations = self.root / "conversations"
        if conversations.is_dir():
            for path in sorted(conversations.glob("*.jsonl")):
                for line in path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    self._add(str(row["id"]), "current", str(row.get("text", "")))
        alias_path = self.root / "aliases.json"
        if alias_path.is_file():
            payload = json.loads(alias_path.read_text(encoding="utf-8"))
            self.aliases = list(payload.get("items", []))

    def _add(self, doc_id: str, status: str, text: str) -> None:
        doc = {
            "id": doc_id,
            "status": status or "current",
            "text": text,
            "tokens": set(_TOKEN.findall(text.casefold())),
        }
        self.docs.append(doc)
        self.by_id[doc_id] = doc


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


def _package_version(name: str) -> str:
    try:
        from importlib.metadata import version
    except ImportError:
        return ""
    try:
        return version(name)
    except Exception:
        return ""


__all__ = ["LexicalIndex"]
