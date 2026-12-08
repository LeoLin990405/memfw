"""Minimal stdio MCP facade over a local notes index.

Tools:
    notes_search(query, limit, path_prefix, tags, course)
    notes_get(path)
    notes_status()

The server is read-only and local-only. It reuses the same NotesIndex as the
CLI; embedding configuration is optional.

Privacy clearance (MM0): with ``--clearance`` (or ``MEMFW_NOTES_CLEARANCE``)
the server returns only notes whose privacy level is in it. A note's level is
the strictest of its frontmatter ``privacy`` field (missing →
``--legacy-privacy-default``, ``local-private`` unless set) and its
``privacy:``/``sensitivity:`` tags, read from the note file itself. Without a
clearance nothing is filtered, the behaviour before MM0.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import stat
import sys
from pathlib import Path
from typing import Any

from .. import __version__
from ..ports.privacy import (
    LEGACY_PRIVACY_FALLBACK,
    admits,
    clearance_is_valid,
    legacy_default,
    metadata_level,
    parse_clearance,
)
from ..related import RelatedIndex
from .feedback import FeedbackEvent, FeedbackStore
from .index import (
    CATALOG_EMBEDDER_NOTES_ENV,
    EmbedderMismatchError,
    HttpEmbeddingProvider,
    NoteParseError,
    NotesIndex,
    catalog_embedding_options,
    note_file_inside_root,
    split_frontmatter,
)
from .path_map import NotePathMap, clean_relative_note_path, exact_disk_file
from .retrieval import (
    DEFAULT_RERANK_BATCH_SIZE,
    DEFAULT_RERANK_MODEL,
    RERANK_BACKENDS,
    HttpRerankerProvider,
    NotesRetriever,
    RetrievalConfig,
    parse_rerank_batch_size,
    query_coverage,
)

SERVER_INFO = {"name": "memfw-notes", "version": __version__}
CLEARANCE_ENV = "MEMFW_NOTES_CLEARANCE"
PROTOCOL = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "notes_search",
        "description": "Hybrid section search over a local Markdown notes tree.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 10},
                "path_prefix": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "course": {"type": "string"},
                "mode": {
                    "type": "string",
                    "enum": ["fts", "vector", "hybrid"],
                    "default": "hybrid",
                },
                "candidates": {"type": "integer", "default": 50},
                "rrf_k": {"type": "integer", "default": 60},
                "task_id": {"type": "string"},
                "tenant": {"type": "string"},
                "min_query_coverage": {"type": "number"},
                "source": {"type": "string"},
                "rerank_candidates": {"type": "integer", "default": 0},
                "rerank_model": {"type": "string", "default": "reranker"},
                "metadata": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                },
                "since": {"type": "number"},
                "until": {"type": "number"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "notes_get",
        "description": "Read one Markdown note by path relative to the notes root.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "notes_related",
        "description": "Read derived note-to-note relatedness edges; never writes notes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "limit": {"type": "integer", "default": 10},
            },
            "required": ["path"],
        },
    },
    {
        "name": "notes_status",
        "description": "Report notes index counts, tokenizer and vector state.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "retrieval_feedback",
        "description": "Record explicit client feedback for a retrieval trace. "
        "Uncited results are not positives; no label is inferred.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "trace_id": {"type": "string"},
                "task_id": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": ["citation", "correction", "task_outcome", "permission"],
                },
                "candidate_path": {"type": "string"},
                "relevance": {"type": "string"},
                "correctness": {"type": "string"},
                "permission": {"type": "string"},
                "confidence": {"type": "number"},
                "note": {"type": "string"},
                "actor": {"type": "string"},
                "source": {"type": "string"},
            },
            "required": ["trace_id", "task_id", "kind"],
        },
    },
    {
        "name": "retrieval_trace",
        "description": "Read a stored retrieval trace by trace_id (no body by default).",
        "inputSchema": {
            "type": "object",
            "properties": {"trace_id": {"type": "string"}},
            "required": ["trace_id"],
        },
    },
]


class NotesGateway:
    def __init__(
        self,
        root: Path,
        db: Path,
        *,
        embedder: HttpEmbeddingProvider | None = None,
        reranker: HttpRerankerProvider | None = None,
        feedback_store: FeedbackStore | None = None,
        related_db: Path | None = None,
        clearance: frozenset[str] | str | None = None,
        legacy_privacy_default: str = LEGACY_PRIVACY_FALLBACK,
        allow_remote: bool | None = None,
    ) -> None:
        self.root = root.expanduser().resolve()
        #: One switch for the embedder, the reranker and every query they get
        #: (``--allow-remote``; ``None``: ``MEMFW_EMBEDDING_ALLOW_REMOTE``).
        self.allow_remote = allow_remote
        self.index = NotesIndex(db, embedder=embedder, allow_remote=allow_remote)
        self.reranker = reranker
        self.feedback_store = feedback_store
        self.related = RelatedIndex(related_db) if related_db else None
        #: ``None`` filters nothing (before MM0); otherwise the levels returned.
        self.clearance = (
            clearance
            if clearance is None or isinstance(clearance, frozenset)
            else parse_clearance(clearance)
        )
        self.legacy_privacy_default = legacy_default(legacy_privacy_default)

    def _note_path(self, rel: str) -> Path | None:
        """``rel`` under the notes root, or ``None`` when unsafe or missing."""

        cleaned = str(rel or "").strip().lstrip("/")
        if not cleaned or ".." in Path(cleaned).parts:
            return None
        path = (self.root / cleaned).resolve()
        if self.root not in path.parents or not path.is_file():
            return None
        return path

    def _cleared_hits(
        self, query: str, result: Any, limit: int, threshold: float | None
    ) -> tuple[list[Any], int, bool, str]:
        """Hits, candidate count and abstention as if withheld notes never matched.

        The retriever judged coverage on its own top hit, which may be a
        withheld note, so the decision is taken again on the visible pool.
        """

        pool = [hit for hit in (result.candidate_hits or result.hits) if self.admitted(hit.path)]
        visible = [hit for hit in result.hits if self.admitted(hit.path)]
        if threshold is None:
            return visible, len(pool), False, ""
        if not pool:
            return [], 0, True, "no candidates"
        top = pool[0]
        coverage = query_coverage(query, top.title + " " + top.heading + " " + top.content)
        if coverage < threshold:
            return [], len(pool), True, f"top query coverage {coverage:.3f} < {threshold:.3f}"
        return (visible or pool[:limit]), len(pool), False, ""

    def _status(self) -> dict[str, Any]:
        """``notes_status``; with a clearance the counts cover only visible notes."""

        status = self.index.status()
        if self.clearance is None or not status.get("exists"):
            return status
        with sqlite3.connect(self.index.db_path) as connection:
            rows = connection.execute(
                "SELECT n.path, COUNT(s.id) FROM notes n "
                "LEFT JOIN sections s ON s.note_id = n.id GROUP BY n.id"
            ).fetchall()
        visible = [(str(path), int(count)) for path, count in rows if self.admitted(str(path))]
        status["notes"] = len(visible)
        status["sections"] = sum(count for _path, count in visible)
        # Vector counts are not split per note here; do not report the total.
        status["vectors"] = None
        return status

    def admitted(self, rel: str) -> bool:
        """Whether the clearance admits the note at ``rel`` (always, without one).

        Read from the note file, not the index, so a stale index cannot widen
        access. An unreadable note, bad frontmatter or a path outside the root
        is withheld (fail closed).
        """

        if self.clearance is None:
            return True
        path = self._note_path(rel)
        if path is None:
            return False
        try:
            frontmatter, _body, _offset = split_frontmatter(
                path.read_text(encoding="utf-8", errors="replace")
            )
        except (OSError, NoteParseError):
            return False
        return admits(self.clearance, metadata_level(frontmatter, self.legacy_privacy_default))

    def call(self, name: str, args: dict[str, Any]) -> Any:
        if name == "retrieval_feedback":
            if self.feedback_store is None:
                raise RuntimeError("feedback store is not configured")
            feedback_id = self.feedback_store.add_feedback(
                FeedbackEvent(
                    trace_id=str(args.get("trace_id") or ""),
                    task_id=str(args.get("task_id") or ""),
                    kind=str(args.get("kind") or "") or "citation",  # type: ignore[arg-type]
                    candidate_path=str(args.get("candidate_path") or ""),
                    relevance=str(args.get("relevance") or "unknown"),
                    correctness=str(args.get("correctness") or "unknown"),
                    permission=str(args.get("permission") or "unknown"),
                    confidence=float(args.get("confidence") or 0.0),
                    note=str(args.get("note") or "")[:500],
                    actor=str(args.get("actor") or ""),
                    source=str(args.get("source") or ""),
                )
            )
            return {"feedback_id": feedback_id}
        if name == "retrieval_trace":
            if self.feedback_store is None:
                raise RuntimeError("feedback store is not configured")
            trace = self.feedback_store.trace(str(args.get("trace_id") or ""))
            if trace is None:
                raise ValueError("unknown trace")
            if self.clearance is not None:
                trace["candidates"] = [
                    candidate
                    for candidate in trace.get("candidates") or []
                    if isinstance(candidate, dict) and self.admitted(str(candidate.get("path")))
                ]
            return trace
        if name == "notes_related":
            if self.related is None:
                raise RuntimeError("related index is not configured")
            identifier = str(args.get("path") or "")
            limit = max(1, min(int(args.get("limit", 10)), 50))
            if self.clearance is None:
                related = self.related.related("notes", identifier, limit=limit)
            else:
                if not self.admitted(identifier):
                    raise FileNotFoundError(identifier)
                # Only note neighbours can be checked against the clearance;
                # anything else is withheld. Over-fetch so the page can fill.
                related = [
                    item
                    for item in self.related.related("notes", identifier, limit=50)
                    if _related_note_path(item) is not None
                    and self.admitted(str(_related_note_path(item)))
                ][:limit]
            return {"path": identifier, "related": related}
        if name == "notes_status":
            return self._status()
        if name == "notes_get":
            raw_rel = str(args.get("path") or "").strip().lstrip("/")
            rel = clean_relative_note_path(raw_rel)
            if rel is None:
                raise ValueError("unsafe note path")
            resolved_rel = rel
            path = exact_disk_file(self.root, rel)
            if path is None:
                resolution = NotePathMap.from_root(self.root).resolve(rel)
                if resolution.status not in {"exact", "handelized"} or resolution.resolved is None:
                    raise FileNotFoundError(raw_rel)
                resolved_rel = resolution.resolved
                path = exact_disk_file(self.root, resolved_rel)
            if path is None or not note_file_inside_root(path, self.root):
                raise FileNotFoundError(raw_rel)
            if not self.admitted(resolved_rel):
                # The same answer as a missing note: existence is not revealed.
                raise FileNotFoundError(raw_rel)
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(path, flags)
            except OSError:
                raise FileNotFoundError(raw_rel) from None
            try:
                is_reg = stat.S_ISREG(os.fstat(fd).st_mode)
            except OSError:
                os.close(fd)
                raise FileNotFoundError(raw_rel) from None
            if not is_reg:
                os.close(fd)
                raise FileNotFoundError(raw_rel)
            with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as stream:
                content = stream.read()
            return {"path": resolved_rel, "content": content}
        if name == "notes_search":
            query = str(args.get("query") or "")
            limit = max(1, min(int(args.get("limit", 10)), 50))
            tags = args.get("tags") or []
            min_query_coverage = _parse_min_query_coverage(args.get("min_query_coverage"))
            retriever = NotesRetriever(
                self.index,
                config=RetrievalConfig(
                    mode=str(args.get("mode") or "hybrid"),  # type: ignore[arg-type]
                    candidates=max(1, min(int(args.get("candidates", 50)), 500)),
                    final_k=limit,
                    rrf_k=max(1, min(int(args.get("rrf_k", 60)), 1000)),
                    rerank_candidates=max(0, min(int(args.get("rerank_candidates", 0)), 500)),
                    min_query_coverage=min_query_coverage,
                ),
                reranker=self.reranker,
                trace_store=self.feedback_store,
                allow_remote=self.allow_remote,
                # The clearance comes first: a withheld note never reaches the
                # reranker (or any other step); the hits are re-checked below.
                admit=(lambda hit: self.admitted(hit.path)) if self.clearance is not None else None,
            )
            result = retriever.search(
                query,
                limit=limit,
                task_id=args.get("task_id"),
                tenant=str(args.get("tenant") or ""),
                source=str(args.get("source") or ""),
                path_prefix=args.get("path_prefix"),
                tags=[str(tag) for tag in tags],
                course=args.get("course"),
                metadata={
                    str(key): str(value) for key, value in (args.get("metadata") or {}).items()
                }
                or None,
                since=args.get("since"),
                until=args.get("until"),
            )
            hits = list(result.hits)
            candidates = result.candidates
            abstained, abstain_reason = result.abstained, result.abstain_reason
            if self.clearance is not None:
                hits, candidates, abstained, abstain_reason = self._cleared_hits(
                    query, result, limit, retriever.config.min_query_coverage
                )
            return {
                "mode": result.mode_used,
                "degraded": result.degraded,
                "rewrites": result.rewrites,
                "errors": result.errors,
                "candidates": candidates,
                "trace_id": result.trace_id,
                "task_id": result.task_id,
                "abstained": abstained,
                "abstain_reason": abstain_reason,
                "results": [hit.as_dict() for hit in hits],
            }
        raise KeyError(name)


def _parse_min_query_coverage(raw: Any) -> float | None:
    """Validate optional ``min_query_coverage`` in ``[0.0, 1.0]``."""

    if raw is None:
        return None
    if (
        isinstance(raw, bool)
        or not isinstance(raw, (int, float))
        or not math.isfinite(raw)
        or raw < 0.0
        or raw > 1.0
    ):
        raise ValueError("min_query_coverage must be between 0 and 1")
    return float(raw)


def _related_note_path(item: Any) -> str | None:
    """The note path of one ``RelatedIndex.related`` row, or ``None`` if it is not a note."""

    if not isinstance(item, dict) or item.get("source") not in ("notes", "notes_sections"):
        return None
    value = item.get("path") or (item.get("id") if item.get("source") == "notes" else None)
    return str(value) if value else None


_CONFIG_ERRORS = frozenset(
    {
        "feedback store is not configured",
        "related index is not configured",
    }
)


def _client_error_text(exc: Exception) -> str:
    """Safe MCP error text. SQLite and other internal messages stay server-side."""

    if isinstance(exc, EmbedderMismatchError):
        return str(exc)
    text = str(exc).splitlines()[0].strip() if str(exc) else ""
    lowered = text.lower()
    internal = "like or glob" in lowered or "pattern too complex" in lowered
    if internal or isinstance(exc, sqlite3.Error):
        return "internal error"
    if isinstance(exc, FileNotFoundError):
        return text[:300] or "not found"
    if isinstance(exc, ValueError):
        return text[:300] or "invalid request"
    if isinstance(exc, KeyError):
        return "unknown tool"
    if isinstance(exc, RuntimeError) and text in _CONFIG_ERRORS:
        return text
    return "internal error"


def handle_request(gateway: NotesGateway, request: dict[str, Any]) -> dict[str, Any] | None:
    method = request.get("method")
    request_id = request.get("id")
    if request_id is None:
        return None  # notification
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = request.get("params") or {}
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        try:
            payload = gateway.call(name, args)
        except Exception as exc:  # noqa: BLE001 - MCP boundary
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "content": [
                        {"type": "text", "text": json.dumps({"error": _client_error_text(exc)})}
                    ],
                    "isError": True,
                },
            }
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                "isError": False,
            },
        }
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"unknown method {method}"},
    }


def serve(gateway: NotesGateway) -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        response = handle_request(gateway, request)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def _parse_mcp_rerank_batch_size(value: str) -> int:
    try:
        return parse_rerank_batch_size(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="memfw-notes-mcp")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--endpoint")
    parser.add_argument("--model", default="embedding-model")
    parser.add_argument("--dimension", type=int, default=1024)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--feedback-db", type=Path)
    parser.add_argument("--related-db", type=Path)
    parser.add_argument("--rerank-endpoint")
    parser.add_argument("--rerank-model", default=DEFAULT_RERANK_MODEL)
    parser.add_argument(
        "--rerank-backend",
        choices=tuple(RERANK_BACKENDS),
        default=None,
        help="llama.cpp (Jina/QMD wire format, /v1/rerank; default) or tei",
    )
    parser.add_argument(
        "--rerank-format",
        choices=("tei", "jina"),
        default=None,
        help="older wire-format switch; must agree with --rerank-backend",
    )
    parser.add_argument(
        "--rerank-batch-size",
        type=_parse_mcp_rerank_batch_size,
        default=DEFAULT_RERANK_BATCH_SIZE,
    )
    parser.add_argument(
        "--clearance",
        default=None,
        help=(
            "privacy levels to return, comma separated (public, shared, local-private); "
            f"falls back to {CLEARANCE_ENV}; unset means no privacy filtering"
        ),
    )
    parser.add_argument(
        "--legacy-privacy-default",
        default=LEGACY_PRIVACY_FALLBACK,
        help="level of notes without a privacy field (default local-private)",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="let a non-loopback embedder or reranker receive local-private text and queries "
        "(also MEMFW_EMBEDDING_ALLOW_REMOTE=1)",
    )
    args = parser.parse_args(argv)
    clearance = args.clearance if args.clearance is not None else os.environ.get(CLEARANCE_ENV)
    if not clearance_is_valid(clearance):
        parser.error("--clearance must list only public, shared, local-private")
    embedder = None
    if args.endpoint:
        embedder = HttpEmbeddingProvider(
            args.endpoint,
            model=args.model,
            dimension=args.dimension,
            batch_size=args.batch_size,
            **catalog_embedding_options(switch=CATALOG_EMBEDDER_NOTES_ENV),
        )
    reranker = None
    if args.rerank_endpoint:
        try:
            reranker = HttpRerankerProvider(
                args.rerank_endpoint,
                model=args.rerank_model,
                api_format=args.rerank_format,
                batch_size=args.rerank_batch_size,
                backend=args.rerank_backend,
                allow_remote=True if args.allow_remote else None,
            )
        except ValueError as exc:
            parser.error(str(exc))
    feedback_store = FeedbackStore(args.feedback_db) if args.feedback_db else None
    serve(
        NotesGateway(
            args.root,
            args.db,
            embedder=embedder,
            reranker=reranker,
            feedback_store=feedback_store,
            related_db=args.related_db,
            clearance=clearance,
            legacy_privacy_default=args.legacy_privacy_default,
            allow_remote=True if args.allow_remote else None,
        )
    )


if __name__ == "__main__":
    main()
