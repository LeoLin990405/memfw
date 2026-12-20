"""Typer command-line interface for deterministic local memory operations."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import copy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, NoReturn

import typer
from typer.core import TyperCommand

if TYPE_CHECKING:
    from typer._click.exceptions import UsageError
else:
    try:
        from typer._click.exceptions import UsageError
    except ImportError:  # Typer versions that still use external Click.
        from click.exceptions import UsageError

if TYPE_CHECKING:
    from typer._click import Context as _StatusParseContext

    from .runtime import Runtime

from . import __version__
from .attachments.cli import app as attach_app
from .budget import BYTE_BUDGETS, BudgetLimits, BudgetProfile
from .capture.cli import app as capture_app
from .capture.confirm import confirm_command
from .capture.review import Candidate, list_staged_candidates
from .code_retrieval import CodeIndex, index_code
from .conversations.cli import app as conversations_app
from .conversations.policy import OPERATOR, SharePolicy
from .core import invocation
from .core.epistemic import (
    OPEN_QUESTION_TYPE,
    validate_epistemic_write,
    validate_open_question_references,
)
from .core.errors import IntegrityError, MemfwError, NotFoundError
from .core.evidence_refs import is_attachment_reference
from .core.local_data import vault_identity
from .core.models import Layer, Tier, foreign_event_kind_counts
from .core.repository import Repository, open_vault
from .core.vault_yaml import MAX_VAULT_YAML_BYTES, load_vault_yaml_bytes
from .corroboration import (
    CorroborationError,
    OtherVaultError,
    corroboration_for,
    legacy_path,
    projection_path,
)
from .corroboration import check_projection as check_corroboration
from .corroboration import rebuild as rebuild_corroboration
from .curation.engine import enforce_budget, plan_forget, run_forget
from .curation.review_cli import review_command as run_review
from .dream.cli import app as dream_app
from .experience.cli import experience_app
from .handoff.cli import handoff as handoff_command
from .history.cli import app as history_app
from .hook_cli import app as hook_app
from .index import MemoryIndex
from .notes import (
    FeedbackStore,
    GoldenAnnotator,
    HttpEmbeddingProvider,
    HttpRerankerProvider,
    NotesIndex,
    NotesRetriever,
    RetrievalConfig,
    build_manifest,
    check_pairs,
    compare_indexes,
    create_batch,
    evaluate_retriever,
    export_pairs,
    import_batch,
    is_finish,
    load_batch_queries,
    load_cases,
    normalize_kind,
    path_search_term,
    path_selection,
    read_manifest,
    verify_manifest,
    write_batch,
    write_manifest,
    write_pairs,
)
from .notes.index import (
    CATALOG_EMBEDDER_NOTES_ENV,
    EmbedderMismatchError,
    catalog_embedding_options,
)
from .notes.mcp import NotesGateway
from .notes.mcp import serve as serve_notes_mcp
from .notes.path_map import NotePathMap, clean_relative_note_path
from .notes.retrieval import (
    DEFAULT_RERANK_BATCH_SIZE,
    DEFAULT_RERANK_MODEL,
    RERANK_BACKENDS,
    Mode,
    parse_rerank_batch_size,
    resolve_rerank_backend,
)
from .okf import export_okf, validate_okf_bundle
from .ontology.cli import app as concepts_app
from .policies import PolicyName
from .ports.privacy import (
    LEGACY_PRIVACY_KEY,
    NEW_PRIVACY_KEY,
    ConfigFlagError,
    clearance_is_valid,
    parse_clearance,
    privacy_value,
)
from .projection import ProjectionError, export_projection, load_policy, read_hits
from .projection import resolve as resolve_hits
from .projections import ObsidianProjector
from .related import RelatedIndex
from .retrieval import VaultRetriever
from .retrieval.note_chunk_dry_run import dry_run_note_chunks
from .stats import measure_runtime
from .storage.evidence import gate_evidence_classes
from .storage.operations import lookup_current
from .tiers import BudgetAwareTierPolicy, load_tier_snapshot
from .tiers.table import TierTable, parse_tier_table
from .working.cli import app as working_app


class _RootCLI(typer.Typer):
    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if (
            args
            or kwargs
            or sys.argv[1:2] != ["search"]
            or Path(sys.argv[0]).name != "memfw"
            or "_MEMFW_COMPLETE" in os.environ
        ):
            return super().__call__(*args, **kwargs)

        # Reuse the root callback, options, and registered search command.
        # Typer materializes only the commands and groups in this copy.
        search_app = copy(self)
        search_app.registered_commands = [
            command for command in self.registered_commands if command.name == "search"
        ]
        search_app.registered_groups = []
        return typer.Typer.__call__(search_app)


app = _RootCLI(help="Local-first Markdown memory vault", no_args_is_help=True)
index_app = typer.Typer(help="Manage the disposable trigram FTS5 index")
log_app = typer.Typer(help="Inspect the hash-chained append-only event log")
budget_app = typer.Typer(help="Inspect and enforce deterministic memory budgets")
forget_app = typer.Typer(help="Plan and apply policy-driven forgetting")
tier_app = typer.Typer(help="Inspect and move hot/cold memory tiers")
tier_alias_app = typer.Typer(help="Tier placement commands")
layer_alias_app = typer.Typer(help="Layer classification commands")
okf_app = typer.Typer(help="Export and validate an OKF v0.2 knowledge bundle")
privacy_app = typer.Typer(help="Privacy levels of memories and the vault's legacy default")
notes_app = typer.Typer(help="Index and search a Markdown notes tree (derived, rebuildable)")
catalog_app = typer.Typer(help="Build and inspect the shadow L0 catalogue")
code_app = typer.Typer(help="Local code retrieval: lexical + optional semantic + structure")
eval_app = typer.Typer(help="Local evaluation harnesses (no network, no model calls)")
projection_app = typer.Typer(
    help="Read-only recall projection: export files for an external recall backend"
)
corroboration_app = typer.Typer(
    help="Corroboration projection: which apps/sessions independently mention a memory"
)
project_app = typer.Typer(help="Read-only human-facing projections of the vault (rebuildable)")
graph_app = typer.Typer(
    help="Typed-edge projection (K3) and bounded path patterns over it (K4); read only"
)
app.add_typer(index_app, name="index")
app.add_typer(hook_app, name="hook")
app.add_typer(corroboration_app, name="corroboration")
app.add_typer(okf_app, name="okf")
wiki_app = typer.Typer(
    help="LLM Wiki: stage, check, approve cited entries",
    no_args_is_help=True,
)
app.add_typer(wiki_app, name="wiki")
app.add_typer(privacy_app, name="privacy")
app.add_typer(notes_app, name="notes")
app.add_typer(catalog_app, name="catalog")
app.add_typer(code_app, name="code")
app.add_typer(log_app, name="log")
app.add_typer(budget_app, name="budget")
app.add_typer(forget_app, name="forget")
app.add_typer(tier_app, name="tiers")
app.add_typer(tier_alias_app, name="tier")
app.add_typer(layer_alias_app, name="layer")
app.add_typer(capture_app, name="capture")
app.add_typer(concepts_app, name="concepts")
app.add_typer(history_app, name="history")
app.add_typer(dream_app, name="dream")
app.add_typer(experience_app, name="experience")
app.add_typer(eval_app, name="eval")
app.add_typer(projection_app, name="projection")
app.add_typer(conversations_app, name="conversations")
app.add_typer(project_app, name="project")
app.add_typer(attach_app, name="attach")
app.add_typer(graph_app, name="graph")
app.add_typer(working_app, name="working")
app.command("handoff")(handoff_command)
capture_app.command(name="confirm")(confirm_command)


def _catalog_run(arguments: list[str]) -> None:
    from memfw_catalog.cli import main as catalog_main

    code = catalog_main(arguments)
    if code:
        raise typer.Exit(code)


@catalog_app.command("build")
def catalog_build(
    vault: Annotated[Path, typer.Option("--vault", "--root")] = Path("."),
    database: Annotated[Path | None, typer.Option("--database", "--db")] = None,
    notes_root: Annotated[Path | None, typer.Option("--notes-root")] = None,
    edges_db: Annotated[Path | None, typer.Option("--edges-db")] = None,
    related_db: Annotated[Path | None, typer.Option("--related-db")] = None,
    entities_db: Annotated[Path | None, typer.Option("--entities-db")] = None,
    meta_index: Annotated[Path | None, typer.Option("--meta-index")] = None,
) -> None:
    if database is None:
        database = vault / "catalog.sqlite3"
    arguments = ["build", "--vault", str(vault), "--database", str(database)]
    for name, value in (
        ("--notes-root", notes_root),
        ("--edges-db", edges_db),
        ("--related-db", related_db),
        ("--entities-db", entities_db),
        ("--meta-index", meta_index),
    ):
        if value is not None:
            arguments.extend((name, str(value)))
    _catalog_run(arguments)
    _register_derived(vault, "catalog", database, vault / "catalog.sqlite3")


@catalog_app.command("status")
def catalog_status_command(
    vault: Annotated[Path, typer.Option("--vault", "--root")] = Path("."),
    database: Annotated[Path | None, typer.Option("--database", "--db")] = None,
) -> None:
    if database is None:
        database = vault / "catalog.sqlite3"
    _catalog_run(["status", "--vault", str(vault), "--database", str(database)])


@catalog_app.command("export")
def catalog_export(
    vault: Annotated[Path, typer.Option("--vault", "--root")] = Path("."),
    database: Annotated[Path | None, typer.Option("--database", "--db")] = None,
    out: Annotated[Path | None, typer.Option("--out")] = None,
) -> None:
    if database is None:
        database = vault / "catalog.sqlite3"
    arguments = ["export", "--vault", str(vault), "--database", str(database)]
    if out is not None:
        arguments.extend(("--out", str(out)))
    _catalog_run(arguments)


def _notes_embedder(
    endpoint: str | None,
    model: str,
    dimension: int,
    batch_size: int,
) -> HttpEmbeddingProvider | None:
    if not endpoint:
        return None
    return HttpEmbeddingProvider(
        endpoint,
        model=model,
        dimension=dimension,
        batch_size=batch_size,
        **catalog_embedding_options(switch=CATALOG_EMBEDDER_NOTES_ENV),
    )


def _semantic_admit(
    embedder: Any,
    allow_remote: bool,
    *,
    repository: Repository | None = None,
    notes_db: Path | None = None,
) -> Callable[[str, str, str], bool] | None:
    """The ``build_semantic`` gate: ``None`` (embed all) unless the embedder is off-host.

    Off-host and not opted in (``--allow-remote`` / ``MEMFW_EMBEDDING_ALLOW_REMOTE``):
    only a ``public``/``shared`` memory (read from ``repository``) or note
    (its indexed frontmatter in ``notes_db``) is embedded; anything else,
    including an item whose privacy cannot be read, is not.
    """

    from .notes.http import embedder_sends_off_host
    from .notes.index import remote_embedding_allowed
    from .related import shareable_item

    if allow_remote or remote_embedding_allowed() or not embedder_sends_off_host(embedder):
        return None
    if repository is not None:
        # The vault's own switch (``runtime.embedding.allow_remote``), as the
        # MCP server reads it: one opt-in everywhere.
        try:
            section = repository.read_config().get("runtime")
        except Exception:  # noqa: BLE001 - unreadable: not opted in
            section = None
        embedding = section.get("embedding") if isinstance(section, dict) else None
        if isinstance(embedding, dict) and embedding.get("allow_remote") is True:
            return None
    return shareable_item(repository=repository, notes_db=notes_db)


@notes_app.command("index")
def notes_index(
    root: Annotated[Path, typer.Option("--root", "-r", help="Markdown notes root")] = Path("."),
    db: Annotated[Path, typer.Option("--db", help="Derived SQLite index path")] = Path(
        ".memfw-notes.sqlite"
    ),
    endpoint: Annotated[
        str | None, typer.Option("--endpoint", help="OpenAI-compatible embeddings URL")
    ] = None,
    model: Annotated[str, typer.Option("--model")] = "embedding-model",
    dimension: Annotated[int, typer.Option("--dimension")] = 1024,
    batch_size: Annotated[int, typer.Option("--batch-size")] = 16,
    max_files: Annotated[int | None, typer.Option("--max-files")] = None,
    commit_every: Annotated[int, typer.Option("--commit-every")] = 100,
    allow_remote: Annotated[
        bool,
        typer.Option(
            "--allow-remote",
            help="Let a non-loopback embedder receive local-private text and queries "
            "(also MEMFW_EMBEDDING_ALLOW_REMOTE=1)",
        ),
    ] = False,
) -> None:
    """Build or incrementally update a section-level notes index.

    A non-loopback ``--endpoint`` embeds only public/shared notes unless
    ``--allow-remote`` (or ``MEMFW_EMBEDDING_ALLOW_REMOTE=1``) is given.
    """

    index = NotesIndex(
        db,
        embedder=_notes_embedder(endpoint, model, dimension, batch_size),
        allow_remote=True if allow_remote else None,
    )
    counts = index.index(root, max_files=max_files, commit_every=commit_every)
    typer.echo(
        json.dumps({"counts": counts, "status": index.status()}, ensure_ascii=False, indent=2)
    )


def _parse_rerank_batch_size(value: object) -> int:
    """Strictly parse CLI ``--rerank-batch-size`` as an integer within [1, 32]."""

    try:
        return parse_rerank_batch_size(value)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="'--rerank-batch-size'") from exc


@notes_app.command("search")
def notes_search(
    query: Annotated[str, typer.Argument()],
    db: Annotated[Path, typer.Option("--db", help="Derived SQLite index path")] = Path(
        ".memfw-notes.sqlite"
    ),
    endpoint: Annotated[
        str | None, typer.Option("--endpoint", help="OpenAI-compatible embeddings URL")
    ] = None,
    model: Annotated[str, typer.Option("--model")] = "embedding-model",
    dimension: Annotated[int, typer.Option("--dimension")] = 1024,
    limit: Annotated[int, typer.Option("--limit", "-n")] = 10,
    path_prefix: Annotated[str | None, typer.Option("--path-prefix")] = None,
    tag: Annotated[list[str] | None, typer.Option("--tag")] = None,
    course: Annotated[str | None, typer.Option("--course")] = None,
    mode: Annotated[str, typer.Option("--mode", help="fts, vector or hybrid")] = "hybrid",
    candidates: Annotated[int, typer.Option("--candidates")] = 50,
    rrf_k: Annotated[int, typer.Option("--rrf-k")] = 60,
    rerank_endpoint: Annotated[
        str | None, typer.Option("--rerank-endpoint", help="llama.cpp /v1/rerank URL")
    ] = None,
    rerank_model: Annotated[str, typer.Option("--rerank-model")] = DEFAULT_RERANK_MODEL,
    rerank_backend: Annotated[
        str | None,
        typer.Option(
            "--rerank-backend",
            help="llama.cpp (Jina/QMD wire format, /v1/rerank; default) or tei",
        ),
    ] = None,
    rerank_format: Annotated[
        str | None,
        typer.Option("--rerank-format", help="older wire-format switch: jina or tei"),
    ] = None,
    rerank_batch_size: Annotated[
        int,
        typer.Option(
            "--rerank-batch-size",
            parser=_parse_rerank_batch_size,
            metavar="INTEGER",
        ),
    ] = DEFAULT_RERANK_BATCH_SIZE,
    rerank_candidates: Annotated[int, typer.Option("--rerank-candidates")] = 0,
    rerank_timeout: Annotated[float, typer.Option("--rerank-timeout")] = 60.0,
    meta: Annotated[
        list[str] | None, typer.Option("--meta", help="key=value metadata filter")
    ] = None,
    since: Annotated[
        float | None, typer.Option("--since", help="mtime lower bound, epoch seconds")
    ] = None,
    until: Annotated[
        float | None, typer.Option("--until", help="mtime upper bound, epoch seconds")
    ] = None,
    min_query_coverage: Annotated[float | None, typer.Option("--min-query-coverage")] = None,
    feedback_db: Annotated[Path | None, typer.Option("--feedback-db")] = None,
    task_id: Annotated[str | None, typer.Option("--task-id")] = None,
    tenant: Annotated[str, typer.Option("--tenant")] = "",
    source: Annotated[str, typer.Option("--source-name")] = "",
    allow_remote: Annotated[
        bool,
        typer.Option(
            "--allow-remote",
            help="Let a non-loopback embedder receive local-private text and queries "
            "(also MEMFW_EMBEDDING_ALLOW_REMOTE=1)",
        ),
    ] = False,
) -> None:
    """Search the notes index; automatically degrades to FTS without an embedder.

    A non-loopback ``--endpoint`` never receives the query unless
    ``--allow-remote`` (or ``MEMFW_EMBEDDING_ALLOW_REMOTE=1``): the search is
    FTS, with ``semantic_query_withheld`` in ``errors``.
    """

    if rerank_backend is not None and rerank_backend not in RERANK_BACKENDS:
        raise typer.BadParameter("must be llama.cpp or tei", param_hint="'--rerank-backend'")
    rerank_batch_size = _parse_rerank_batch_size(rerank_batch_size)
    if rerank_endpoint:
        try:
            resolve_rerank_backend(rerank_backend, rerank_format)
        except ValueError as exc:
            raise typer.BadParameter(
                str(exc), param_hint="'--rerank-backend' / '--rerank-format'"
            ) from exc
    index = NotesIndex(
        db,
        embedder=_notes_embedder(endpoint, model, dimension, 16),
        allow_remote=True if allow_remote else None,
    )
    reranker = None
    if rerank_endpoint:
        reranker = HttpRerankerProvider(
            rerank_endpoint,
            model=rerank_model,
            timeout=rerank_timeout,
            api_format=rerank_format,  # type: ignore[arg-type]
            batch_size=rerank_batch_size,
            backend=rerank_backend,  # type: ignore[arg-type]
            allow_remote=True if allow_remote else None,
        )
    retriever = NotesRetriever(
        index,
        config=RetrievalConfig(
            mode=mode,  # type: ignore[arg-type]
            candidates=candidates,
            final_k=limit,
            rrf_k=rrf_k,
            rerank_candidates=rerank_candidates,
            min_query_coverage=min_query_coverage,
        ),
        reranker=reranker,
        trace_store=FeedbackStore(feedback_db) if feedback_db else None,
        allow_remote=True if allow_remote else None,
    )
    metadata: dict[str, str] = {}
    for item in meta or []:
        if "=" not in item:
            raise typer.BadParameter("--meta must be key=value")
        key, value = item.split("=", 1)
        if not key:
            raise typer.BadParameter("--meta key must not be empty")
        metadata[key] = value
    try:
        result = retriever.search(
            query,
            limit=limit,
            path_prefix=path_prefix,
            tags=tag or (),
            course=course,
            metadata=metadata or None,
            since=since,
            until=until,
            task_id=task_id,
            tenant=tenant,
            source=source,
        )
    except EmbedderMismatchError:
        payload = {
            "mode": mode,
            "degraded": True,
            "rewrites": [],
            "errors": ["embedder_mismatch"],
            "trace_id": "",
            "task_id": task_id,
            "abstained": False,
            "abstain_reason": "",
            "results": [],
        }
    else:
        payload = {
            "mode": result.mode_used,
            "degraded": result.degraded,
            "rewrites": result.rewrites,
            "errors": result.errors,
            "trace_id": result.trace_id,
            "task_id": result.task_id,
            "abstained": result.abstained,
            "abstain_reason": result.abstain_reason,
            "results": [hit.as_dict() for hit in result.hits],
        }
    typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))


@notes_app.command("serve")
def notes_serve(
    root: Annotated[Path, typer.Option("--root", "-r", help="Markdown notes root")] = Path("."),
    db: Annotated[Path, typer.Option("--db", help="Derived SQLite index path")] = Path(
        ".memfw-notes.sqlite"
    ),
    endpoint: Annotated[
        str | None, typer.Option("--endpoint", help="OpenAI-compatible embeddings URL")
    ] = None,
    model: Annotated[str, typer.Option("--model")] = "embedding-model",
    dimension: Annotated[int, typer.Option("--dimension")] = 1024,
    related_db: Annotated[Path | None, typer.Option("--related-db")] = None,
    clearance: Annotated[
        str | None,
        typer.Option(
            "--clearance",
            envvar="MEMFW_NOTES_CLEARANCE",
            help="Privacy levels to return, comma separated (public, shared, "
            "local-private). Unset: no privacy filtering",
        ),
    ] = None,
    legacy_privacy_default: Annotated[
        str,
        typer.Option("--legacy-privacy-default", help="Level of notes without a privacy field"),
    ] = "local-private",
    allow_remote: Annotated[
        bool,
        typer.Option(
            "--allow-remote",
            help="Let a non-loopback embedder receive local-private text and queries "
            "(also MEMFW_EMBEDDING_ALLOW_REMOTE=1)",
        ),
    ] = False,
) -> None:
    """Serve read-only notes tools over stdio MCP."""

    if not clearance_is_valid(clearance):
        raise typer.BadParameter("--clearance must list only public, shared, local-private")
    embedder = _notes_embedder(endpoint, model, dimension, 16)
    serve_notes_mcp(
        NotesGateway(
            root,
            db,
            embedder=embedder,
            related_db=related_db,
            clearance=clearance,
            legacy_privacy_default=legacy_privacy_default,
            allow_remote=True if allow_remote else None,
        )
    )


@notes_app.command("annotate-batch")
def notes_annotate_batch(
    queries: Annotated[Path, typer.Option("--queries", help="query JSONL/JSON/YAML")],
    db: Annotated[Path, typer.Option("--db")],
    out: Annotated[Path, typer.Option("--out", help="CSV annotation packet")],
    markdown: Annotated[Path | None, typer.Option("--markdown")] = None,
    meta: Annotated[Path | None, typer.Option("--meta")] = None,
    annotator: Annotated[str, typer.Option("--annotator")] = "",
    candidates: Annotated[int, typer.Option("--candidates")] = 8,
    mode: Annotated[str, typer.Option("--mode")] = "fts",
    endpoint: Annotated[str | None, typer.Option("--endpoint")] = None,
    model: Annotated[str, typer.Option("--model")] = "embedding-model",
    dimension: Annotated[int, typer.Option("--dimension")] = 1024,
) -> None:
    """Generate a batch annotation packet for manual review.

    The CSV is the source of truth. Fill relevant=1 and answerable=0/1, then run
    `memfw notes annotate-import`.
    """
    parsed = load_batch_queries(queries)
    index = NotesIndex(db, embedder=_notes_embedder(endpoint, model, dimension, 16))
    rows = create_batch(index, parsed, candidates=candidates, mode=mode)
    info = write_batch(
        rows,
        csv_path=out,
        md_path=markdown,
        meta_path=meta,
        annotator=annotator,
    )
    typer.echo(json.dumps(info, ensure_ascii=False, indent=2))


@notes_app.command("annotate-import")
def notes_annotate_import(
    csv_path: Annotated[Path, typer.Option("--csv")],
    db: Annotated[Path, typer.Option("--db")],
    out: Annotated[Path, typer.Option("--out")],
    annotator: Annotated[str, typer.Option("--annotator")] = "",
) -> None:
    """Import a filled batch CSV into golden YAML with path validation."""
    import os

    entries = import_batch(
        csv_path,
        db=db,
        out=out,
        annotator=annotator or os.environ.get("USER") or "human",
    )
    typer.echo(json.dumps({"out": str(out), "entries": len(entries)}, ensure_ascii=False))


@notes_app.command("annotate")
def notes_annotate(
    db: Annotated[Path, typer.Option("--db", help="notes index used to validate paths")],
    out: Annotated[Path, typer.Option("--out")] = Path("golden-human.yml"),
    annotator: Annotated[str, typer.Option("--annotator")] = "",
) -> None:
    """Record one golden query at a time; OS dictation can fill each prompt.

    macOS: focus this terminal and press fn-fn before speaking. The tool only
    receives text; it never records or uploads audio.
    """
    import os

    owner = annotator or os.environ.get("USER") or "human"
    try:
        session = GoldenAnnotator(db, out, annotator=owner)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(f"golden file: {out} (existing entries: {len(session.entries)})")
    typer.echo("Voice: use OS dictation; each prompt remains editable before save.")
    typer.echo("Type ?keyword at a path prompt to search note paths.")
    while True:
        query = typer.prompt("Query (empty or 结束 to finish)", default="", show_default=False)
        if not query.strip() or is_finish(query):
            break
        raw_kind = typer.prompt("Kind", default="answerable")
        try:
            kind = normalize_kind(raw_kind)
        except ValueError as exc:
            typer.echo(f"not saved: {exc}")
            continue
        paths: list[str] = []
        hints: list[str] = []
        if kind != "no_answer":
            while True:
                raw = typer.prompt(
                    "Expected path (empty=done, 搜索 关键词=find, 选择 N=pick)",
                    default="",
                    show_default=False,
                ).strip()
                if not raw or is_finish(raw):
                    break
                term = path_search_term(raw)
                if term is not None:
                    hints = session.suggest_paths(term)
                    if not hints:
                        typer.echo("no matching note paths")
                        continue
                    for index, hint in enumerate(hints, start=1):
                        typer.echo(f"  {index}. {hint}")
                    typer.echo("say 选择 1 or 选择 2 ...")
                    continue
                selected = path_selection(raw)
                if selected is not None:
                    if 1 <= selected <= len(hints):
                        paths.append(hints[selected - 1])
                        typer.echo(f"added {hints[selected - 1]}")
                    else:
                        typer.echo("no such suggestion; use 搜索 关键词 first")
                    continue
                paths.append(raw)
        evidence = typer.prompt("Evidence/notes (optional)", default="", show_default=False)
        try:
            entry = session.add(
                query,
                paths,
                kind=kind,
                notes=evidence,
            )
        except ValueError as exc:
            typer.echo(f"not saved: {exc}")
            continue
        typer.echo(f"saved {entry.query_id}: {entry.query}")
    typer.echo(f"wrote {len(session.entries)} entries to {out}")


@notes_app.command("eval")
def notes_eval(
    queries: Annotated[Path, typer.Option("--queries", help="golden JSONL/JSON/YAML")],
    db: Annotated[Path, typer.Option("--db")] = Path(".memfw-notes.sqlite"),
    endpoint: Annotated[str | None, typer.Option("--endpoint")] = None,
    model: Annotated[str, typer.Option("--model")] = "embedding-model",
    dimension: Annotated[int, typer.Option("--dimension")] = 1024,
    mode: Annotated[str, typer.Option("--mode")] = "hybrid",
    candidates: Annotated[int, typer.Option("--candidates")] = 50,
    limit: Annotated[int, typer.Option("--limit", "-n")] = 10,
) -> None:
    """Evaluate a golden query file against one notes index."""
    cases = load_cases(queries)
    index = NotesIndex(db, embedder=_notes_embedder(endpoint, model, dimension, 16))
    retriever = NotesRetriever(
        index,
        config=RetrievalConfig(
            mode=mode,  # type: ignore[arg-type]
            candidates=candidates,
            final_k=limit,
        ),
    )
    report = evaluate_retriever(retriever, cases, name=mode, limit=limit)
    typer.echo(json.dumps(report.as_dict(limit), ensure_ascii=False, indent=2))


@notes_app.command("shadow")
def notes_shadow(
    queries: Annotated[Path, typer.Option("--queries", help="golden JSONL/JSON/YAML")],
    baseline_db: Annotated[Path, typer.Option("--baseline-db")],
    candidate_db: Annotated[Path, typer.Option("--candidate-db")],
    endpoint: Annotated[str | None, typer.Option("--endpoint")] = None,
    model: Annotated[str, typer.Option("--model")] = "embedding-model",
    dimension: Annotated[int, typer.Option("--dimension")] = 1024,
    mode: Annotated[str, typer.Option("--mode")] = "hybrid",
    candidates: Annotated[int, typer.Option("--candidates")] = 50,
    limit: Annotated[int, typer.Option("--limit", "-n")] = 10,
) -> None:
    """Compare two index generations read-only; never switches production."""
    cases = load_cases(queries)
    baseline = NotesIndex(baseline_db, embedder=_notes_embedder(endpoint, model, dimension, 16))
    candidate = NotesIndex(candidate_db, embedder=_notes_embedder(endpoint, model, dimension, 16))
    from typing import cast

    report = compare_indexes(
        baseline,
        candidate,
        cases,
        mode=cast(Mode, mode),
        candidates=candidates,
        limit=limit,
    )
    typer.echo(json.dumps(report.as_dict(limit), ensure_ascii=False, indent=2))


@notes_app.command("feedback-export")
def notes_feedback_export(
    feedback_db: Annotated[Path, typer.Option("--db")],
    out: Annotated[Path, typer.Option("--out")],
    min_confidence: Annotated[float, typer.Option("--min-confidence")] = 0.0,
) -> None:
    """Export explicit feedback pairs; never invents labels or trains."""
    report = export_pairs(FeedbackStore(feedback_db), min_confidence=min_confidence)
    write_pairs(report, out)
    typer.echo(
        json.dumps(
            {
                "out": str(out),
                "pairs": len(report.pairs),
                "skipped_unknown": report.skipped_unknown,
                "skipped_missing": report.skipped_missing,
                "skipped_duplicate": report.skipped_duplicate,
                "quality": check_pairs(report.pairs),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


@notes_app.command("manifest-write")
def notes_manifest_write(
    db: Annotated[Path, typer.Option("--db")],
    out: Annotated[Path, typer.Option("--out")],
) -> None:
    """Write an index manifest with model/chunker/count identity."""
    write_manifest(out, build_manifest(NotesIndex(db)))
    typer.echo(json.dumps({"manifest": str(out)}, ensure_ascii=False))


@notes_app.command("manifest-verify")
def notes_manifest_verify(
    db: Annotated[Path, typer.Option("--db")],
    manifest: Annotated[Path, typer.Option("--manifest")],
) -> None:
    """Verify model/chunker/manifest compatibility without switching anything."""
    verify_manifest(NotesIndex(db), read_manifest(manifest))
    typer.echo(json.dumps({"ok": True}, ensure_ascii=False))


@notes_app.command("related-build")
def notes_related_build(
    notes_db: Annotated[Path, typer.Option("--notes-db")],
    related_db: Annotated[Path, typer.Option("--related-db")] = Path(".memfw-related.sqlite"),
    endpoint: Annotated[str | None, typer.Option("--embedding-url")] = None,
    model: Annotated[str, typer.Option("--embedding-model")] = "embedding-model",
    dimension: Annotated[int, typer.Option("--dimension")] = 1024,
    allow_remote: Annotated[
        bool,
        typer.Option(
            "--allow-remote",
            help="Let a non-loopback embedder receive local-private text and queries "
            "(also MEMFW_EMBEDDING_ALLOW_REMOTE=1)",
        ),
    ] = False,
) -> None:
    """Rebuild note-to-note relatedness edges, optionally with semantic edges.

    A non-loopback ``--embedding-url`` embeds only public/shared notes unless
    ``--allow-remote`` (or ``MEMFW_EMBEDDING_ALLOW_REMOTE=1``).
    """
    index = RelatedIndex(related_db)
    count = index.rebuild_notes(notes_db)
    semantic = 0
    if endpoint:
        embedder = HttpEmbeddingProvider(
            endpoint,
            model=model,
            dimension=dimension,
            **catalog_embedding_options(switch="MEMFW_CATALOG_EMBEDDER_RELATED"),
        )
        admit = _semantic_admit(embedder, allow_remote, notes_db=notes_db)
        semantic = index.build_semantic(embedder, admit=admit, allow_remote=admit is None)
    typer.echo(
        json.dumps(
            {"related_db": str(related_db), "edges": count, "semantic_edges": semantic},
            ensure_ascii=False,
        )
    )


@notes_app.command("related-sections-build")
def notes_related_sections_build(
    notes_db: Annotated[Path, typer.Option("--notes-db")],
    related_db: Annotated[Path, typer.Option("--related-db")] = Path(".memfw-related.sqlite"),
    max_sections: Annotated[int, typer.Option("--max-sections")] = 2000,
) -> None:
    """Build bounded section-level relatedness edges."""
    count = RelatedIndex(related_db).rebuild_sections(notes_db, max_sections=max(1, max_sections))
    typer.echo(json.dumps({"related_db": str(related_db), "edges": count}, ensure_ascii=False))


@notes_app.command("related")
def notes_related(
    path: Annotated[str, typer.Argument()],
    related_db: Annotated[Path, typer.Option("--related-db")] = Path(".memfw-related.sqlite"),
    limit: Annotated[int, typer.Option("--limit", "-n")] = 10,
) -> None:
    """Read related notes from the derived edge projection."""
    typer.echo(
        json.dumps(
            {"path": path, "related": RelatedIndex(related_db).related("notes", path, limit=limit)},
            ensure_ascii=False,
            indent=2,
        )
    )


@notes_app.command("status")
def notes_status(
    db: Annotated[Path, typer.Option("--db", help="Derived SQLite index path")] = Path(
        ".memfw-notes.sqlite"
    ),
) -> None:
    """Show notes index counts, tokenizer and vector state."""
    typer.echo(json.dumps(NotesIndex(db).status(), ensure_ascii=False, indent=2))


@notes_app.command("resolve-path")
def notes_resolve_path(
    path: Annotated[str, typer.Argument(help="Relative note path or handelized QMD handle")],
    root: Annotated[Path, typer.Option("--root", "-r", help="Markdown notes root")] = Path("."),
) -> None:
    """Resolve a note path or handelized handle deterministically without guessing."""
    candidate = root.expanduser()
    if candidate.is_symlink() or not candidate.is_dir():
        typer.echo(json.dumps({"error": "invalid notes root"}, ensure_ascii=False), err=True)
        raise typer.Exit(2)
    resolved_root = candidate.resolve()
    cleaned = clean_relative_note_path(path)
    if cleaned is None:
        typer.echo(json.dumps({"status": "unsafe", "resolved": None}, ensure_ascii=False))
        raise typer.Exit(2)
    resolution = NotePathMap.from_root(resolved_root).resolve(cleaned)
    typer.echo(
        json.dumps(
            {"status": resolution.status, "resolved": resolution.resolved},
            ensure_ascii=False,
        )
    )
    if resolution.resolved is None:
        raise typer.Exit(2)


@notes_app.command("chunk-dry-run")
def notes_chunk_dry_run(
    root: Annotated[Path, typer.Option("--root", "-r", help="Markdown notes root")] = Path("."),
    max_files: Annotated[
        int | None, typer.Option("--max-files", help="Cap scanned markdown files")
    ] = None,
    max_bytes: Annotated[
        int, typer.Option("--max-bytes", help="Skip files larger than this byte limit")
    ] = 2 * 1024 * 1024,
) -> None:
    """Read-only unified chunking dry-run stats (zero bodies, titles, headings, or paths)."""
    try:
        report = dry_run_note_chunks(root, max_files=max_files, max_file_bytes=max_bytes)
    except ValueError as exc:
        typer.echo(json.dumps({"error": str(exc)}, ensure_ascii=False), err=True)
        raise typer.Exit(2) from exc
    typer.echo(json.dumps(report, ensure_ascii=False, indent=2))


@code_app.command("index")
def code_index(
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    db: Annotated[Path, typer.Option("--db")] = Path(".memfw-code.sqlite"),
    endpoint: Annotated[str | None, typer.Option("--embedding-url")] = None,
    model: Annotated[str, typer.Option("--embedding-model")] = "embedding-model",
    dimension: Annotated[int, typer.Option("--dimension")] = 1024,
) -> None:
    """Build a disposable code index from Python symbols/files."""
    embedder = _notes_embedder(endpoint, model, dimension, 16)
    typer.echo(json.dumps(index_code(root, db, embedder=embedder), ensure_ascii=False))


@code_app.command("search")
def code_search(
    query: Annotated[str, typer.Argument()],
    db: Annotated[Path, typer.Option("--db")] = Path(".memfw-code.sqlite"),
    limit: Annotated[int, typer.Option("--limit", "-n")] = 10,
    endpoint: Annotated[str | None, typer.Option("--embedding-url")] = None,
    model: Annotated[str, typer.Option("--embedding-model")] = "embedding-model",
    dimension: Annotated[int, typer.Option("--dimension")] = 1024,
) -> None:
    """Search code by exact symbol, natural language, or structural question."""
    embedder = _notes_embedder(endpoint, model, dimension, 16)
    results = CodeIndex(db, embedder=embedder).search(query, limit=limit)
    typer.echo(json.dumps({"query": query, "results": results}, ensure_ascii=False, indent=2))


@code_app.command("map")
def code_map(
    db: Annotated[Path, typer.Option("--db")] = Path(".memfw-code.sqlite"),
) -> None:
    """Emit entry files, directory summary, and recent files."""
    typer.echo(json.dumps(CodeIndex(db).repo_map(), ensure_ascii=False, indent=2))


def _reject_missing_proposal_id(details: dict[str, object]) -> None:
    """Refuse a candidate that cannot be safely recovered after a retry.

    A legacy candidate without a proposal_id has no identity the recovery path
    can match on, so a failed first write followed by a retry would write a
    second, duplicate memory. Refusing before the first write is the only way
    to keep that from happening, and re-staging through ``/stage`` is how an
    operator gets a proposal_id onto the candidate.
    """
    typer.echo(
        json.dumps(
            {
                **details,
                "error": "missing_proposal_id",
                "status": "missing_proposal_id",
                "message": (
                    "this candidate has no proposal_id, so a retry could not find "
                    "the memory it already wrote; re-stage it with /stage to get one"
                ),
            },
            ensure_ascii=False,
        )
    )
    raise typer.Exit(code=1)


def _candidate_error(details: dict[str, object], error: str, message: str) -> NoReturn:
    """Print a candidate-apply refusal as JSON and exit 1, like the other refusals."""
    typer.echo(
        json.dumps(
            {**details, "error": error, "status": error, "message": message},
            ensure_ascii=False,
        )
    )
    raise typer.Exit(code=1)


def _parse_verified_candidate(verified: dict[str, Any]) -> Candidate:
    from .capture.lifecycle import parse_candidate_bytes
    from .capture.review import InvalidProposalIdError

    verified_path = Path(str(verified["verified_path"]))
    try:
        return parse_candidate_bytes(verified_path, bytes(verified["raw_bytes"]))
    except InvalidProposalIdError as exc:
        _candidate_error(
            {"candidate": str(verified_path)},
            "invalid_proposal_id",
            f"{exc}; proposal_id must be a non-blank string, re-stage the candidate with /stage",
        )
    except (MemfwError, OSError) as exc:
        _candidate_error({"candidate": str(verified_path)}, "invalid_candidate", str(exc))


def _verify_candidate_or_exit(vault_root: Path, candidate: Path) -> dict[str, Any]:
    from .meta import HumanApprovalRequiredError, StagingError, verify_candidate_for_apply

    try:
        return verify_candidate_for_apply(vault_root, candidate)
    except (HumanApprovalRequiredError, StagingError, ValueError) as exc:
        msg = str(exc)
        err_code = msg.split(":", 1)[0].strip() if ":" in msg else "candidate_refused"
        typer.echo(
            json.dumps(
                {
                    "candidate": str(candidate),
                    "error": err_code,
                    "status": err_code,
                    "message": msg,
                },
                ensure_ascii=False,
            )
        )
        raise typer.Exit(code=2) from exc


def _mark_applied_pinned(
    mark_fn: Callable[..., None],
    staged: Candidate,
    memory_id: str,
    expected_stat: tuple[int, int],
) -> None:
    import inspect

    if "expected_stat" in inspect.signature(mark_fn).parameters:
        mark_fn(staged, memory_id, expected_stat=expected_stat)
    else:
        mark_fn(staged, memory_id)


def _require_proposal_id(staged: Candidate, details: dict[str, object]) -> None:
    """Refuse a candidate without a usable proposal_id.

    ``read_candidate`` already turns ``""``/whitespace into ``None`` and refuses
    a non-string; the strip here keeps a hand-built :class:`Candidate` honest.
    """
    if staged.proposal_id is None or not staged.proposal_id.strip():
        _reject_missing_proposal_id(details)


def _require_related(repository: Repository, staged: Candidate, details: dict[str, object]) -> None:
    for related_id in staged.related:
        try:
            repository.get(related_id)
        except MemfwError as exc:
            _candidate_error(details, "related_not_found", str(exc))


def _suggestion_memory_live(repository: Repository, memory_id: str) -> bool:
    try:
        repository.get(memory_id)
    except MemfwError:
        return False
    return True


def _drop_deleted_suggestion_titles(repository: Repository, details: dict[str, Any]) -> None:
    """A refusal must not repeat the title of a deleted or missing memory."""

    suggestions = details.get("suggestions")
    if not isinstance(suggestions, list):
        return
    cleaned: list[Any] = []
    for item in suggestions:
        if not isinstance(item, dict):
            cleaned.append(item)
            continue
        row = dict(item)
        memory_id = row.get("memory_id")
        if (
            isinstance(memory_id, str)
            and memory_id
            and not _suggestion_memory_live(repository, memory_id)
        ):
            row.pop("title", None)
        cleaned.append(row)
    details["suggestions"] = cleaned


def _candidate_rejection_details(
    repository: Repository, staged: Candidate, *, redact: bool
) -> dict[str, Any]:
    from .capture.lifecycle import candidate_dict

    details = candidate_dict(staged)
    if redact:
        details.pop("body", None)
        details.pop("title", None)
        _drop_deleted_suggestion_titles(repository, details)
    return details


def _echo_rejection(details: dict[str, Any], **fields: Any) -> NoReturn:
    typer.echo(json.dumps({**details, **fields}, ensure_ascii=False))
    raise typer.Exit(code=1)


def _refuse_tombstone_unreadable(exc: Exception) -> NoReturn:
    typer.echo(json.dumps({"error": "tombstone_unreadable", "status": "tombstone_unreadable"}))
    raise typer.Exit(code=1) from exc


def _refuse_tombstoned() -> NoReturn:
    typer.echo(json.dumps({"error": "tombstoned", "status": "tombstoned"}))
    raise typer.Exit(code=1)


def _candidate_tombstone_state(repository: Repository, staged: Candidate) -> tuple[bool, bool]:
    """Return ``(content_blocked, body_matches)``. Switch off does not read the store."""

    if not repository.tombstone_check_enabled():
        return False, False
    from .core.content_tombstone import is_tombstoned, load_hashes

    if staged.body:
        body_matches = is_tombstoned(repository.root, staged.body)
    else:
        load_hashes(repository.root)
        body_matches = False
    return staged.tombstoned or body_matches, body_matches


def _checked_tombstone(
    repository: Repository, staged: Candidate, *, override_tombstone: bool
) -> tuple[bool, bool]:
    from .core.content_tombstone import TombstoneUnreadable

    try:
        content_blocked, body_matches = _candidate_tombstone_state(repository, staged)
    except TombstoneUnreadable as exc:
        _refuse_tombstone_unreadable(exc)
    if body_matches and not override_tombstone:
        _refuse_tombstoned()
    return content_blocked, body_matches


def _related_blocked(repository: Repository, staged: Candidate) -> bool:
    for related_id in staged.related:
        try:
            repository.get(related_id)
        except MemfwError:
            return True
    return False


def _backfill_tombstone_override(
    repository: Repository,
    staged: Candidate,
    memory_id: str | None,
    *,
    override_tombstone: bool,
    body_matches: bool,
) -> None:
    if not override_tombstone or not memory_id:
        return
    if not staged.tombstoned and not body_matches:
        return
    from .core.models import EventKind

    for event in repository.events():
        if event.kind == EventKind.TOMBSTONE_OVERRIDE and event.memory_id == memory_id:
            return
    from .core.content_tombstone import content_hash

    repository.record_tombstone_override(memory_id, content_hash(staged.body))


def _finish_already_applied(
    repository: Repository,
    staged: Candidate,
    details: dict[str, Any],
    memory_id: str | None,
    *,
    override_tombstone: bool,
    body_matches: bool,
) -> NoReturn:
    _backfill_tombstone_override(
        repository,
        staged,
        memory_id,
        override_tombstone=override_tombstone,
        body_matches=body_matches,
    )
    if body_matches:
        _refuse_tombstoned()
    _echo_rejection(
        details,
        error="already_applied",
        status="already_applied",
        memory_id=memory_id,
        applied_memory_id=memory_id,
    )


@app.command("candidate-apply")
def candidate_apply(
    candidate: Annotated[Path, typer.Argument(help="staged candidate Markdown")],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = True,
    override_tombstone: Annotated[
        bool,
        typer.Option(
            "--override-tombstone",
            help="Admit a candidate whose content matches a deletion tombstone",
        ),
    ] = False,
) -> None:
    """Human-confirm a staged candidate and write it to the authoritative vault."""
    from .capture.lifecycle import (
        candidate_dict,
        candidate_provenance,
        find_applied_memory_id,
        mark_candidate_applied,
        validate_candidate_hash,
    )

    repository = _repo(root, allow_pending=not dry_run)
    try:
        tombstone_enabled = repository.tombstone_check_enabled()
    except ConfigFlagError as exc:
        _fail_config_error(exc)

    def rejection_details(staged: Candidate) -> dict[str, Any]:
        return _candidate_rejection_details(repository, staged, redact=tombstone_enabled)

    def refuse_hash(staged: Candidate, details: dict[str, Any], *, body_matches: bool) -> None:
        if staged.content_hash is None or staged.content_hash == "":
            if body_matches:
                _refuse_tombstoned()
            _echo_rejection(
                details,
                error="missing_content_hash",
                status="missing_content_hash",
            )
        if body_matches and (staged.proposal_id is None or not staged.proposal_id.strip()):
            _refuse_tombstoned()
        _require_proposal_id(staged, details)
        try:
            validate_candidate_hash(staged)
        except IntegrityError as exc:
            if body_matches:
                _refuse_tombstoned()
            typer.echo(
                json.dumps(
                    {
                        **details,
                        "error": "hash_mismatch",
                        "status": "hash_mismatch",
                        "message": str(exc),
                    },
                    ensure_ascii=False,
                )
            )
            raise typer.Exit(code=1) from exc

    def refuse_related(staged: Candidate, details: dict[str, Any], *, body_matches: bool) -> None:
        if body_matches:
            if _related_blocked(repository, staged):
                _refuse_tombstoned()
            return
        _require_related(repository, staged, details)

    if dry_run:
        verified = _verify_candidate_or_exit(repository.root, candidate)
        staged = _parse_verified_candidate(verified)
        _, body_matches = _checked_tombstone(
            repository, staged, override_tombstone=override_tombstone
        )
        details = rejection_details(staged)
        refuse_hash(staged, details, body_matches=body_matches)
        refuse_related(staged, details, body_matches=body_matches)
        payload = {
            **candidate_dict(staged),
            "dry_run": True,
            "writes": False,
            "authority": False,
        }
        if tombstone_enabled:
            _drop_deleted_suggestion_titles(repository, payload)
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    with repository._locked():
        if repository.pending_path.exists():
            raise typer.BadParameter("Vault has a pending transaction; run `memfw recover` first")
        verified = _verify_candidate_or_exit(repository.root, candidate)
        expected_stat = (int(verified["st_dev"]), int(verified["st_ino"]))
        staged = _parse_verified_candidate(verified)
        content_blocked, body_matches = _checked_tombstone(
            repository, staged, override_tombstone=override_tombstone
        )
        details = rejection_details(staged)
        if staged.content_hash is None or staged.content_hash == "":
            if body_matches:
                _refuse_tombstoned()
            _echo_rejection(
                details,
                error="missing_content_hash",
                status="missing_content_hash",
            )
        if body_matches and (staged.proposal_id is None or not staged.proposal_id.strip()):
            _refuse_tombstoned()
        _require_proposal_id(staged, details)
        if staged.status == "applied" or staged.applied_memory_id is not None:
            _finish_already_applied(
                repository,
                staged,
                details,
                staged.applied_memory_id,
                override_tombstone=override_tombstone,
                body_matches=body_matches,
            )
        if staged.content_hash:
            try:
                validate_candidate_hash(staged)
            except IntegrityError as exc:
                if body_matches:
                    _refuse_tombstoned()
                typer.echo(
                    json.dumps(
                        {
                            **details,
                            "error": "hash_mismatch",
                            "status": "hash_mismatch",
                            "message": str(exc),
                        },
                        ensure_ascii=False,
                    )
                )
                raise typer.Exit(code=1) from exc
        recovered_id = find_applied_memory_id(repository, staged)
        if recovered_id is not None:
            try:
                _mark_applied_pinned(mark_candidate_applied, staged, recovered_id, expected_stat)
            except Exception as exc:
                typer.echo(
                    json.dumps(
                        {
                            **details,
                            "error": "mark_failed",
                            "status": "error",
                            "message": str(exc),
                            "memory_id": recovered_id,
                            "applied_memory_id": recovered_id,
                        },
                        ensure_ascii=False,
                    )
                )
                raise typer.Exit(code=1) from exc
            _finish_already_applied(
                repository,
                staged,
                details,
                recovered_id,
                override_tombstone=override_tombstone,
                body_matches=body_matches,
            )
        refuse_related(staged, details, body_matches=body_matches)
        if content_blocked and not override_tombstone:
            _refuse_tombstoned()

        document = repository.add(
            staged.title,
            staged.body,
            tags=staged.tags,
            tenant=staged.tenant,
            related=staged.related,
            source=staged.source,
            provenance=candidate_provenance(staged),
            actor="human",
            privacy=staged.privacy,
        )
        try:
            _mark_applied_pinned(mark_candidate_applied, staged, document.id, expected_stat)
        except Exception as exc:
            typer.echo(
                json.dumps(
                    {
                        **details,
                        "error": "mark_failed",
                        "status": "error",
                        "message": str(exc),
                        "memory_id": document.id,
                        "applied_memory_id": document.id,
                    },
                    ensure_ascii=False,
                )
            )
            raise typer.Exit(code=1) from exc
        if content_blocked and override_tombstone:
            from .core.content_tombstone import content_hash

            repository.record_tombstone_override(document.id, content_hash(staged.body))
        typer.echo(
            json.dumps(
                {
                    "memory_id": document.id,
                    "tags": document.tags,
                    "proposal_id": staged.proposal_id,
                    "source": staged.source,
                    "candidate_id": staged.candidate_id,
                    "status": "applied",
                    "applied_memory_id": document.id,
                },
                ensure_ascii=False,
            )
        )


@app.command("candidates")
def candidates_list(
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    include_expired: Annotated[
        bool,
        typer.Option("--include-expired", help="also list candidates past the 30-day TTL"),
    ] = False,
) -> None:
    """Show staged candidates with tags, related ids, and duplicate/conflict suggestions.

    Candidates not applied within 30 days of ``recorded_at`` are hidden.
    """
    skipped: list[str] = []
    candidates = list_staged_candidates(root, include_expired=include_expired, skipped=skipped)
    typer.echo(
        json.dumps(
            {"candidates": candidates, "skipped": skipped},
            ensure_ascii=False,
            indent=2,
        )
    )


@app.command("candidates-expire")
def candidates_expire(
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """Mark staged candidates past the 30-day TTL as expired. Never deletes a file."""
    from .capture.lifecycle import mark_expired_candidates

    typer.echo(
        json.dumps(mark_expired_candidates(root, dry_run=dry_run), ensure_ascii=False, indent=2)
    )


@app.command("candidates-review")
def candidates_review(
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    action: Annotated[
        str,
        typer.Option(
            "--action",
            help="list | prepare-ticket | approve | reject | check-signer-isolation",
        ),
    ] = "list",
    target_action: Annotated[
        str,
        typer.Option(
            "--target-action",
            help="Target decision action when using --action prepare-ticket (approve | reject)",
        ),
    ] = "approve",
    category: Annotated[str | None, typer.Option("--category")] = None,
    candidate_id: Annotated[list[str] | None, typer.Option("--candidate-id")] = None,
    source_app: Annotated[str | None, typer.Option("--source-app")] = None,
    lint_flag: Annotated[str | None, typer.Option("--lint-flag")] = None,
    include_quarantined: Annotated[bool, typer.Option("--include-quarantined")] = False,
    include_expired: Annotated[bool, typer.Option("--include-expired")] = False,
    decision_id: Annotated[str | None, typer.Option("--decision-id")] = None,
    reviewer: Annotated[str | None, typer.Option("--reviewer")] = None,
    reason: Annotated[str, typer.Option("--reason")] = "",
    confirm_human: Annotated[bool, typer.Option("--confirm-human")] = False,
    approval_sig: Annotated[
        Path | None,
        typer.Option(
            "--approval-sig",
            help=(
                "Detached SSH signature (.sig) over prepare-ticket payload "
                "verified against runtime.review.allowed_signers"
            ),
        ),
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """List or human-review staged candidates (never grants authority)."""
    import os
    from collections.abc import Mapping

    from .meta import (
        HumanApprovalRequiredError,
        SourceContext,
        StagingError,
        audit_signer_key_isolation,
        batch_review_candidates,
        build_approval_ticket_payload,
        list_batch_candidates,
        plan_batch_review_candidates,
        resolve_review_allowed_signers,
        resolve_signer_isolation_warn_enabled,
        verify_ssh_approval_signature,
    )

    normalized_action = action.strip().lower()
    if normalized_action not in (
        "list",
        "prepare-ticket",
        "approve",
        "reject",
        "check-signer-isolation",
    ):
        typer.echo(
            f"error: unsupported --action {action!r}; "
            "expected list, prepare-ticket, approve, reject, or check-signer-isolation",
            err=True,
        )
        raise typer.Exit(code=2)

    if normalized_action == "list":
        try:
            repository = _repo(root)
            records = list_batch_candidates(
                repository.root,
                category=category,
                source_app=source_app,
                lint_flag=lint_flag,
                include_quarantined=include_quarantined,
                include_expired=include_expired,
            )
            if candidate_id:
                id_set = set(candidate_id)
                records = [rec for rec in records if rec.candidate_id in id_set]
        except (StagingError, MemfwError, ValueError, OSError) as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        typer.echo(
            json.dumps(
                {
                    "action": "list",
                    "authority": False,
                    "count": len(records),
                    "candidates": [rec.as_dict() for rec in records],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if normalized_action == "prepare-ticket":
        clean_target = target_action.strip().lower()
        if clean_target not in ("approve", "reject"):
            typer.echo("error: --target-action must be 'approve' or 'reject'", err=True)
            raise typer.Exit(code=2)
        if not decision_id or not reviewer:
            typer.echo(
                "error: --decision-id and --reviewer are required for prepare-ticket",
                err=True,
            )
            raise typer.Exit(code=2)
        try:
            repository = _repo(root)
            matched = plan_batch_review_candidates(
                repository.root,
                category=category,
                candidate_ids=candidate_id,
                source_app=source_app,
                lint_flag=lint_flag,
                include_quarantined=include_quarantined,
                include_expired=include_expired,
            )
            payload_bytes = build_approval_ticket_payload(
                repository.root,
                action="approve" if clean_target == "approve" else "reject",
                decision_id=decision_id,
                reviewer=reviewer,
                candidates=matched,
            )
        except (HumanApprovalRequiredError, StagingError, MemfwError, ValueError, OSError) as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        typer.echo(payload_bytes.decode("utf-8"), nl=False)
        return

    if normalized_action == "check-signer-isolation":
        try:
            repository = _repo(root)
            report = audit_signer_key_isolation(repository.root, check_ssh_agent=True)
        except (StagingError, MemfwError, ValueError, OSError) as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        typer.echo(json.dumps(report, ensure_ascii=False, indent=2))
        return

    # write-gate-wiring-v1 §4.5 fail-closed item 1: literal comparison, no
    # case folding or stripping ("HUMAN" / " human " are not "human"). The
    # trigger is presence, not non-emptiness (Leo 2026-11-25, 070-N09): a set
    # but empty actor variable also fails closed; only an unset one is exempt.
    for env_name in ("MEMFW_ACTOR", "FLEET_MEMORY_ACTOR"):
        raw_actor = os.environ.get(env_name)
        if raw_actor is not None and raw_actor != "human":
            typer.echo(
                f"error: request_identity_override blocked by non-human {env_name}={raw_actor!r}",
                err=True,
            )
            raise typer.Exit(code=2)

    # Any non-empty app value (whitespace-only included) blocks.
    for app_env in ("MEMFW_APP", "FLEET_MEMORY_APP"):
        if os.environ.get(app_env, ""):
            typer.echo(
                f"error: request_identity_override blocked by agent environment variable {app_env}",
                err=True,
            )
            raise typer.Exit(code=2)

    if not confirm_human:
        typer.echo(
            "error: batch approve/reject requires explicit --confirm-human acknowledgment",
            err=True,
        )
        raise typer.Exit(code=2)

    if not decision_id or not reviewer:
        typer.echo(
            "error: --decision-id and --reviewer are required for approve/reject",
            err=True,
        )
        raise typer.Exit(code=2)

    try:
        repository = _repo(root)
        review_action: Literal["approve", "reject"] = (
            "approve" if normalized_action == "approve" else "reject"
        )
        allowed_signers = resolve_review_allowed_signers(repository.root)
        planned = plan_batch_review_candidates(
            repository.root,
            category=category,
            candidate_ids=candidate_id,
            source_app=source_app,
            lint_flag=lint_flag,
            include_quarantined=include_quarantined,
            include_expired=include_expired,
        )
        ticket_bytes = build_approval_ticket_payload(
            repository.root,
            action=review_action,
            decision_id=decision_id,
            reviewer=reviewer,
            candidates=planned,
        )
        expected_hashes = {rec.relative_path: rec.content_hash for rec in planned}
        if allowed_signers is None:
            raise HumanApprovalRequiredError(
                "allowed_signers_not_configured: runtime.review.allowed_signers must be "
                "configured in vault.yaml; interactive TTY fallback is disabled"
            )
        if approval_sig is None:
            raise HumanApprovalRequiredError(
                "human_approval_signature_required: "
                "runtime.review.allowed_signers is configured; pass --approval-sig"
            )
        proof = verify_ssh_approval_signature(
            allowed_signers,
            principal=reviewer,
            payload_bytes=ticket_bytes,
            signature_path=approval_sig,
        )
        proof_kind = proof["proof_kind"]
        signer_principal = proof["signer_principal"]
        ticket_sha256 = proof["ticket_sha256"]
        warn_isolation = resolve_signer_isolation_warn_enabled(repository.root)

        human_ctx = SourceContext(
            actor="human",
            human_decision=True,
            source_app="cli",
        )
        result = batch_review_candidates(
            repository.root,
            action=review_action,
            context=human_ctx,
            decision_id=decision_id,
            reviewer=reviewer,
            category=category,
            candidate_ids=candidate_id,
            source_app=source_app,
            lint_flag=lint_flag,
            include_quarantined=include_quarantined,
            include_expired=include_expired,
            reason=reason,
            dry_run=dry_run,
            expected_hashes=expected_hashes,
            proof_kind=proof_kind,
            signer_principal=signer_principal,
            ticket_sha256=ticket_sha256,
        )
    except (
        HumanApprovalRequiredError,
        StagingError,
        MemfwError,
        ValueError,
        OSError,
    ) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    if warn_isolation:
        try:
            audit_report = audit_signer_key_isolation(repository.root, check_ssh_agent=True)
            for w in audit_report.get("warnings") or ():
                if isinstance(w, Mapping):
                    code = w.get("code", "signer_isolation_warning")
                    message = w.get("message", "")
                    typer.echo(f"warning: {code}: {message}", err=True)
                else:
                    typer.echo(f"warning: {w}", err=True)
        except Exception:
            pass


@app.command("memory-related-build")
def memory_related_build(
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    related_db: Annotated[Path, typer.Option("--related-db")] = Path(".memfw-related.sqlite"),
    endpoint: Annotated[str | None, typer.Option("--embedding-url")] = None,
    model: Annotated[str, typer.Option("--embedding-model")] = "embedding-model",
    dimension: Annotated[int, typer.Option("--dimension")] = 1024,
    allow_remote: Annotated[
        bool,
        typer.Option(
            "--allow-remote",
            help="Let a non-loopback embedder receive local-private text and queries "
            "(also MEMFW_EMBEDDING_ALLOW_REMOTE=1)",
        ),
    ] = False,
) -> None:
    """Rebuild memory-to-memory relatedness edges, optionally with semantics.

    A non-loopback ``--embedding-url`` embeds only public/shared memories
    unless ``--allow-remote`` (or ``MEMFW_EMBEDDING_ALLOW_REMOTE=1``).
    """
    repository = _repo(root)
    index = RelatedIndex(related_db)
    count = index.rebuild_memory(repository)
    _register_derived(
        repository.root, "related", related_db, repository.root / ".memfw-related.sqlite"
    )
    semantic = 0
    if endpoint:
        embedder = HttpEmbeddingProvider(
            endpoint,
            model=model,
            dimension=dimension,
            **catalog_embedding_options(switch="MEMFW_CATALOG_EMBEDDER_RELATED"),
        )
        admit = _semantic_admit(embedder, allow_remote, repository=repository)
        from .storage.cascade import cascade_enabled_for_root

        semantic = index.build_semantic(
            embedder,
            admit=admit,
            allow_remote=admit is None,
            record_owners=cascade_enabled_for_root(repository.root),
        )
    typer.echo(
        json.dumps(
            {"related_db": str(related_db), "edges": count, "semantic_edges": semantic},
            ensure_ascii=False,
        )
    )


@app.command("memory-related")
def memory_related(
    memory_id: Annotated[str, typer.Argument()],
    related_db: Annotated[Path, typer.Option("--related-db")] = Path(".memfw-related.sqlite"),
    limit: Annotated[int, typer.Option("--limit", "-n")] = 10,
    root: Annotated[
        Path,
        typer.Option(
            "--root",
            "-r",
            help="memfw vault judged under MEMFW_MCP_CLEARANCE (unused without it)",
        ),
    ] = Path("."),
) -> None:
    """Read related current memories from the derived edge projection."""
    # With MEMFW_MCP_CLEARANCE set, the memory and every neighbour are judged
    # against the vault at --root by the same rule as MCP memory_related
    # (tenant, allowed sources, clearance); a withheld memory reads as not
    # found. Kept out of the docstring so --help differs from the baseline
    # only by the --root option.
    from .ports.privacy import parse_clearance
    from .runtime.settings import CLEARANCE_ENV

    if parse_clearance(os.environ.get(CLEARANCE_ENV)) is not None:
        cleared = _cleared_memory_related(root, related_db, memory_id, limit)
        if cleared is not None:
            typer.echo(cleared)
            return
    typer.echo(
        json.dumps(
            {
                "memory_id": memory_id,
                "related": RelatedIndex(related_db).related("memory", memory_id, limit=limit),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def _cleared_memory_related(root: Path, related_db: Path, memory_id: str, limit: int) -> str | None:
    """``memory-related`` under a clearance, serialized; fail closed, no path in any error.

    Returns ``None`` when the switch ``privacy.related_clearance: false`` (a
    boolean as loaded; any other present value is ``config_error``) in the
    vault's ``vault.yaml`` restores the unfiltered baseline read. The switch
    is read with the vault opener and ``vault.yaml`` alone, before any
    ``Runtime`` is built, so an unrelated setting the ``Runtime`` would reject
    cannot block the rollback.
    """
    from .ports.types import MEMORY_ID_RE
    from .runtime.memories import (
        RelatedSwitchError,
        collect_related_from_vault,
        related_clearance_enabled,
        related_from_vault_enabled,
        visible_related_rows,
    )

    def fail(message: str) -> NoReturn:
        typer.echo(f"error: {message}", err=True)
        raise typer.Exit(code=2)

    try:
        config = _repo(root).read_config()
        enabled = related_clearance_enabled(config)
        from_vault = related_from_vault_enabled(config) if enabled else False
    except RelatedSwitchError:
        # The switch is present but does not load as a boolean.
        fail("config_error")
    except Exception:  # noqa: BLE001 - an unreadable vault or vault.yaml fails closed
        fail("vault_unavailable")
    if not enabled:
        return None
    try:
        repository, runtime, _caller_app = _cli_runtime(root)
    except Exception:  # noqa: BLE001 - also a Runtime setting it rejects; fails closed
        fail("vault_unavailable")
    if not MEMORY_ID_RE.fullmatch(memory_id):
        # Not a memory id the vault could hold: the vault has no such memory.
        # Echoed escaped (as MCP does) so stderr stays one line.
        fail(f"Memory not found: {memory_id!r}")
    try:
        try:
            document = repository.get(memory_id)
        except IntegrityError as exc:
            # A file found under another spelling of the id (a case-insensitive
            # file system) is not this memory; a file under this exact name
            # whose frontmatter names another id is a damaged vault.
            if str(exc) != "Frontmatter id does not match filename" or (
                f"{memory_id}.md" in {path.name for path in repository.memories_dir.iterdir()}
            ):
                raise
            raise NotFoundError(f"Memory not found: {memory_id}") from exc
        runtime.require_visible(document)
        if not from_vault:
            rows = RelatedIndex(related_db).related(
                "memory", memory_id, limit=sys.maxsize, tenant=runtime.tenant
            )
            for row in rows:
                for field in ("title", "path"):
                    if not isinstance(row.get(field), str | None):
                        raise TypeError("related row field is not text")
            found = visible_related_rows(repository, rows, runtime.visible)
            return json.dumps(
                {"memory_id": memory_id, "related": found[: max(0, limit)]},
                ensure_ascii=False,
                indent=2,
            )
        found = collect_related_from_vault(
            related_db,
            repository,
            memory_id,
            limit,
            tenant=runtime.tenant,
            visible=runtime.visible,
        )
        return json.dumps(
            {"memory_id": memory_id, "related": found},
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )
    except NotFoundError:
        fail(f"Memory not found: {memory_id}")
    except Exception as exc:  # noqa: BLE001 - any unjudgeable state fails closed
        if isinstance(exc, ValueError) and str(exc) == "memory is not visible in this tenant":
            fail(str(exc))
        fail("related_unavailable")


@app.command("review")
def review(
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    approve_all: Annotated[bool, typer.Option("--approve-all")] = False,
    filter_type: Annotated[str | None, typer.Option("--filter")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    proposal_id: Annotated[str | None, typer.Option("--proposal-id")] = None,
    decision: Annotated[str | None, typer.Option("--decision")] = None,
    payload_hash: Annotated[str | None, typer.Option("--payload-hash")] = None,
    edited_output: Annotated[str | None, typer.Option("--edited-output")] = None,
    apply_proposal: Annotated[bool, typer.Option("--apply")] = False,
) -> None:
    """List pending proposals or perform an explicit human review action."""
    output: dict[str, Any] | None = None
    if edited_output is not None:
        parsed: object = json.loads(edited_output)
        if not isinstance(parsed, dict) or not all(isinstance(key, str) for key in parsed):
            raise typer.BadParameter("--edited-output must be a JSON object")
        output = parsed
    with _delete_cascade_warning():
        try:
            result = run_review(
                root,
                approve_all=approve_all,
                filter_type=filter_type,
                dry_run=dry_run,
                proposal_id=proposal_id,
                decision=decision,
                payload_hash=payload_hash,
                edited_output=output,
                apply=apply_proposal,
            )
        except IntegrityError as exc:
            raise typer.BadParameter(str(exc)) from exc
        typer.echo(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))


def _json_option(raw: str | None, option: str) -> Any:
    """Parse an inline JSON object or a path to a JSON file for a CLI option."""

    if raw is None:
        return None
    text = raw
    if not raw.lstrip().startswith("{"):
        try:
            candidate = Path(raw).expanduser()
            if candidate.is_file():
                text = candidate.read_text(encoding="utf-8")
        except OSError:
            pass
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise typer.BadParameter(f"{option} must be a JSON object or a JSON file") from exc
    if not isinstance(parsed, dict):
        raise typer.BadParameter(f"{option} must be a JSON object")
    return parsed


def _open_question_block(
    current: dict[str, Any] | None,
    question: str | None,
    conflicts: list[str] | None,
    missing: str | None,
) -> dict[str, Any] | None:
    """The ``open_question`` block from ``--question/--conflicts/--missing``.

    ``None`` when none of the options is given (the write carries no block).
    ``current`` is the stored block of an update: given options replace its
    fields (``--conflicts`` replaces the whole list), the rest is kept. The
    write gates (type, no claim, conflicts exist in the same tenant) run in
    the repository; this only shapes the block.
    """

    if question is None and conflicts is None and missing is None:
        return None
    block: dict[str, Any] = dict(current or {})
    if question is not None:
        block["question"] = question
    if conflicts is not None:
        block["conflicts"] = [
            part.strip() for item in conflicts for part in item.split(",") if part.strip()
        ]
    if missing is not None:
        block["missing"] = missing
    if "question" not in block:
        raise typer.BadParameter("--conflicts and --missing need --question")
    block.setdefault("conflicts", [])
    block.setdefault("missing", "")
    return block


def _resolve_open_question(root: Path, memory_id: str, answer_id: str, *, dry_run: bool) -> None:
    """``memfw update QUESTION --resolved-by ANSWER``: a human closes an open question."""

    try:
        repository = _repo(root)
        if dry_run:
            question = repository.get(memory_id)
            if question.type != OPEN_QUESTION_TYPE or question.open_question is None:
                raise IntegrityError(f"Not an open question: {memory_id}")
            if question.open_question.resolved_by is not None:
                raise IntegrityError(
                    f"Open question is already resolved by {question.open_question.resolved_by}: "
                    + memory_id
                )
            if question.valid_to is not None:
                raise IntegrityError(f"Open question is no longer current: {memory_id}")
            values = question.model_dump()
            block = question.open_question.model_dump(mode="json")
            values.update(
                open_question={**block, "resolved_by": answer_id}, valid_to=repository._now()
            )
            validate_open_question_references(
                values,
                lookup=lambda ref: lookup_current(repository, ref),
                previous=question.model_dump(),
            )
            typer.echo(
                json.dumps(
                    {
                        "memory_id": memory_id,
                        "resolved_by": answer_id,
                        "valid": True,
                        "version": question.version + 1,
                    }
                )
            )
            return
        repository.resolve_open_question(memory_id, answer_id)
        _enforce_after_write(repository)
    except ConfigFlagError as exc:
        _fail_config_error(exc)
    except MemfwError as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(f"Resolved {memory_id} by {answer_id}")


def _parse_now(raw: str | None) -> datetime | None:
    if raw is None:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise typer.BadParameter("--now must be an ISO-8601 timestamp with timezone") from exc
    if value.tzinfo is None or value.utcoffset() is None:
        raise typer.BadParameter("--now must include a timezone")
    try:
        return value.astimezone(UTC)
    except OverflowError as exc:
        raise typer.BadParameter("--now is out of supported UTC range") from exc


def _show_version(value: bool) -> None:
    """Print the installed package version and exit (``memfw --version``)."""

    if value:
        typer.echo(f"memfw {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    ctx: typer.Context,
    now: Annotated[str | None, typer.Option("--now", help="Inject an ISO-8601 UTC time")] = None,
    id_seed: Annotated[
        str | None, typer.Option("--id-seed", help="Inject a deterministic id seed")
    ] = None,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_show_version,
            is_eager=True,
            help="Show the memfw version and exit",
        ),
    ] = False,
) -> None:
    """Manage a Markdown memory vault."""
    try:
        moment = _parse_now(now)
    except typer.BadParameter as exc:
        if ctx.invoked_subcommand != "status":
            raise
        # The status handler knows whether it is using the overview's
        # single-line diagnostic contract or its legacy error formatting.
        exc.ctx = ctx
        ctx.meta["status_now_error"] = exc
        moment = None
    invocation.set_invocation(now=moment, id_seed=id_seed)


def _repo(root: Path, *, allow_pending: bool = False) -> Repository:
    # The opener lives in core (A2b) so sub-apps share it without importing
    # this module; kept here under its old name for the root commands.
    return open_vault(
        root,
        allow_pending=allow_pending,
        clock=invocation.clock(),
        id_factory=invocation.id_factory(root),
        error=typer.BadParameter,
    )


def _id_factory(root: Path) -> Callable[[], str]:
    return invocation.id_factory(root)


def _config(repository: Repository) -> dict[str, Any]:
    return repository.read_config()


def _configured_tier_table(repository: Repository) -> TierTable | None:
    raw = repository.read_config().get("tier_decay")
    if not isinstance(raw, dict):
        return None
    return parse_tier_table(raw)


def _table_file(path: Path) -> TierTable:
    """Read a ``tier_decay`` document. Errors name no path and no parser text."""

    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_VAULT_YAML_BYTES + 1)
    except OSError:
        raise IntegrityError("tier_decay table is missing or unreadable") from None
    # Same checks as vault.yaml on 0.8.1: size bound, UTF-8, duplicate keys
    # rejected, fixed VaultYamlReadError("config_error") on any parse fault.
    return parse_tier_table(load_vault_yaml_bytes(data))


def _bounded_budget_json(config: dict[str, Any]) -> str:
    """JSON for ``budget configure --dry-run``, stopping at the alias byte cap.

    ``json.dumps`` expands shared YAML nodes. The counter stops before the
    encoded output passes 8 MiB, so a file that slipped past the reader cannot
    print gigabytes.
    """

    from memfw.ports.vault_yaml_io import ALIAS_EXPANSION_BYTE_CAP

    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True)
    parts: list[str] = []
    total = 0
    for chunk in encoder.iterencode(config):
        total += len(chunk.encode("utf-8"))
        if total > ALIAS_EXPANSION_BYTE_CAP:
            raise IntegrityError("bad_option: yaml_alias_expansion_limit")
        parts.append(chunk)
    return "".join(parts)


def _limits(repository: Repository) -> BudgetLimits:
    config = _config(repository)
    try:
        name = BudgetProfile(config.get("budget_level", BudgetProfile.MB_10.value))
    except ValueError as exc:
        raise IntegrityError("budget_level must be 1MB, 10MB, or 100MB") from exc
    base = BYTE_BUDGETS[name]
    return BudgetLimits(
        max_bytes=config.get("max_bytes", base.max_bytes),
        max_count=config.get("max_count"),
    )


def _enforce_after_write(repository: Repository) -> None:
    if repository.read_config().get("auto_enforce_on_write") is True:
        result = enforce_budget(repository, now=repository._now(), dry_run=False, actor="mechanism")
        typer.echo(
            json.dumps(
                {
                    "auto_enforcement": True,
                    "applied_ids": list(result.applied_ids),
                    "satisfied_after_apply": result.satisfied_after_apply,
                },
                sort_keys=True,
            ),
            err=True,
        )


@app.command()
def init(
    path: Annotated[Path, typer.Argument(help="Vault directory")],
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = False,
) -> None:
    """Initialize a vault."""
    if dry_run:
        # A vault is initialized when vault.yaml exists; an existing but empty (or
        # partly created) directory is not, and ``init`` would set it up.
        target = path.expanduser()
        if target.exists() and not target.is_dir():
            raise typer.BadParameter(f"not a directory: {path}")
        initialized = (target / "vault.yaml").is_file()
        typer.echo(
            json.dumps(
                {
                    "path": str(path),
                    "exists": target.exists(),
                    "initialized": initialized,
                    "would_initialize": not initialized,
                }
            )
        )
        return
    Repository(
        path,
        clock=invocation.clock(),
        id_factory=_id_factory(path),
    ).init()
    typer.echo(f"Initialized {path.expanduser().resolve()}")


@app.command()
def add(
    title: Annotated[str, typer.Option("--title")],
    body: Annotated[str, typer.Option("--body")],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    memory_id: Annotated[str | None, typer.Option("--id")] = None,
    layer: Annotated[Layer, typer.Option()] = Layer.CURRENT,
    tier: Annotated[Tier, typer.Option()] = Tier.HOT,
    memory_type: Annotated[
        str | None, typer.Option("--type", help="Free-form memory type, e.g. experience-point")
    ] = None,
    epistemic: Annotated[
        str | None,
        typer.Option("--epistemic", help="experience, fact, judgment, or inference"),
    ] = None,
    causal: Annotated[
        str, typer.Option("--causal", help="none, association, hypothesis, or verified")
    ] = "none",
    causal_record: Annotated[
        str | None, typer.Option("--causal-record", help="JSON object or JSON file")
    ] = None,
    limitation: Annotated[
        list[str] | None, typer.Option("--limitation", help="Known limitation (repeatable)")
    ] = None,
    evidence: Annotated[
        list[str] | None, typer.Option("--evidence", help="Raw-data/design pointer (repeatable)")
    ] = None,
    experience: Annotated[
        str | None,
        typer.Option(
            "--experience",
            help="Experience-point record as a JSON object or JSON file "
            "(requires --type experience-point --epistemic experience)",
        ),
    ] = None,
    privacy: Annotated[
        str | None,
        typer.Option(
            "--privacy",
            help="public, shared or local-private. Unset: the vault's legacy_privacy_default",
        ),
    ] = None,
    tenant: Annotated[
        str, typer.Option("--tenant", help='Tenant of the memory (default: "")')
    ] = "",
    question: Annotated[
        str | None,
        typer.Option(
            "--question",
            help="What is unknown (with --type open-question; such a memory takes no "
            "--epistemic, --causal, --causal-record or --experience)",
        ),
    ] = None,
    conflicts: Annotated[
        list[str] | None,
        typer.Option(
            "--conflicts",
            help="Id of a memory that contradicts another on the question (repeatable or "
            "comma-separated; each must exist in the same tenant)",
        ),
    ] = None,
    missing: Annotated[
        str | None, typer.Option("--missing", help="What evidence would answer the question")
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = False,
) -> None:
    """Add a Markdown memory (--type open-question --question ... records an unknown)."""
    try:
        privacy_value(privacy)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    record = _json_option(causal_record, "--causal-record")
    experience_record = _json_option(experience, "--experience")
    block = _open_question_block(None, question, conflicts, missing)
    try:
        if dry_run:
            vault_exists = root.exists() and (root / "vault.yaml").exists()
            if vault_exists:
                repository = _repo(root)
                repository.tombstone_check_enabled()
                if memory_id is not None:
                    repository._check_id(memory_id)
                    if any(event.memory_id == memory_id for event in repository.events()):
                        raise IntegrityError(f"Memory id already used: {memory_id}")
            gate_values: dict[str, Any] = {
                "type": memory_type,
                "epistemic": epistemic,
                "causal": causal,
                "causal_record": record,
                "limitations": limitation or [],
                "experience": experience_record,
                "evidence": evidence or [],
                "body": body,
                "source": "manual",
                "provenance": "human-authored",
            }
            if block is not None:
                # Only with the open-question options: other dry runs are unchanged.
                gate_values.update(id=memory_id, tenant=tenant, open_question=block)
            if vault_exists:
                evidence_classes = gate_evidence_classes(repository, gate_values)
            elif any(is_attachment_reference(item) for item in evidence or []):
                # As for conflicts: the real write would check the attachment.
                raise IntegrityError(
                    "att: evidence can only be checked in an existing vault: " + str(root)
                )
            else:
                evidence_classes = {}
            validate_epistemic_write(gate_values, actor="human", evidence_classes=evidence_classes)
            if block is not None and block["conflicts"] and not vault_exists:
                # The conflicts cannot be checked without the vault, and the
                # real write would fail: do not report a dry run as valid.
                raise IntegrityError(
                    "open_question.conflicts can only be checked in an existing vault: " + str(root)
                )
            if block is not None and vault_exists:
                validate_open_question_references(
                    gate_values, lookup=lambda ref: lookup_current(repository, ref)
                )
            summary: dict[str, Any] = {
                "valid": True,
                "memory_id": memory_id,
                "layer": layer.value,
                "tier": tier.value,
                "epistemic": epistemic,
                "causal": causal,
            }
            if block is not None:
                summary["open_question"] = block
            typer.echo(json.dumps(summary))
            return
        repository = _repo(root)
        repository.tombstone_check_enabled()
        from .core.content_tombstone import TombstoneUnreadable, is_tombstoned

        try:
            blocked = is_tombstoned(repository.root, body)
        except TombstoneUnreadable as exc:
            typer.echo(
                json.dumps({"error": "tombstone_unreadable", "status": "tombstone_unreadable"})
            )
            raise typer.Exit(code=1) from exc
        if blocked:
            typer.echo(json.dumps({"error": "tombstoned", "status": "tombstoned"}))
            raise typer.Exit(code=1)
        doc = repository.add(
            title,
            body,
            memory_id=memory_id,
            layer=layer,
            tier=tier,
            memory_type=memory_type,
            tenant=tenant,
            open_question=block,
            epistemic=epistemic,  # type: ignore[arg-type]
            causal=causal,  # type: ignore[arg-type]
            causal_record=record,
            limitations=limitation,
            experience=experience_record,
            evidence=evidence,
            privacy=privacy,
        )
        _enforce_after_write(repository)
    except ConfigFlagError as exc:
        _fail_config_error(exc)
    except MemfwError as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(doc.id)


@app.command("list")
def list_memories(
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    as_json: Annotated[bool, typer.Option("--json", help="Print one JSON object instead")] = False,
) -> None:
    """List current memories and show integrity warnings."""
    repository = _repo(root)
    if as_json:
        documents = repository.list()
        warnings = repository.list_warnings()
        rows = [
            {
                "id": document.id,
                "tier": document.tier.value,
                "layer": document.layer.value,
                "title": document.title,
                "stub": document.is_stub,
            }
            for document in documents
        ]
        typer.echo(json.dumps({"memories": rows, "warnings": warnings}, ensure_ascii=False))
        for warning in warnings:
            typer.echo(f"warning: {warning}", err=True)
        return
    for document in repository.list():
        suffix = "\tstub" if document.is_stub else ""
        typer.echo(
            f"{document.id}\t{document.tier.value}\t{document.layer.value}\t{document.title}{suffix}"
        )
    for warning in repository.list_warnings():
        typer.echo(f"warning: {warning}", err=True)


@app.command()
def show(
    memory_id: Annotated[str, typer.Argument()],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the parsed memory as one JSON object")
    ] = False,
) -> None:
    """Show one memory as Markdown."""
    try:
        repository = _repo(root)
        document = repository.get(memory_id)
        if as_json:
            typer.echo(json.dumps(document.model_dump(mode="json"), ensure_ascii=False))
            return
        typer.echo(repository._current_path(memory_id).read_bytes().decode("utf-8"), nl=False)
    except MemfwError as exc:
        raise typer.BadParameter(str(exc)) from exc


@app.command()
def update(
    memory_id: Annotated[str, typer.Argument()],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    title: Annotated[str | None, typer.Option("--title")] = None,
    body: Annotated[str | None, typer.Option("--body")] = None,
    layer: Annotated[Layer | None, typer.Option()] = None,
    tier: Annotated[Tier | None, typer.Option()] = None,
    status: Annotated[
        str | None, typer.Option("--status", help="confirmed, unconfirmed or disputed")
    ] = None,
    evidence: Annotated[
        list[str] | None, typer.Option("--evidence", help="history ref (repeatable)")
    ] = None,
    epistemic: Annotated[
        str | None,
        typer.Option("--epistemic", help="experience, fact, judgment, or inference"),
    ] = None,
    causal: Annotated[
        str | None, typer.Option("--causal", help="none, association, hypothesis, or verified")
    ] = None,
    causal_record: Annotated[
        str | None, typer.Option("--causal-record", help="JSON object or JSON file")
    ] = None,
    limitation: Annotated[
        list[str] | None, typer.Option("--limitation", help="Known limitation (repeatable)")
    ] = None,
    question: Annotated[
        str | None,
        typer.Option("--question", help="Open question only: reword what is unknown"),
    ] = None,
    conflicts: Annotated[
        list[str] | None,
        typer.Option(
            "--conflicts",
            help="Open question only: replace the conflicting memory ids (repeatable or "
            "comma-separated; same tenant)",
        ),
    ] = None,
    missing: Annotated[
        str | None,
        typer.Option("--missing", help="Open question only: what evidence would answer it"),
    ] = None,
    resolved_by: Annotated[
        str | None,
        typer.Option(
            "--resolved-by",
            help="Open question only: resolve it with this answer memory (sets valid_to; "
            "a human decision, not combinable with other changes)",
        ),
    ] = None,
    privacy: Annotated[
        str | None,
        typer.Option("--privacy", help="public, shared or local-private (a human decision)"),
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = False,
) -> None:
    """Update selected memory fields; --dry-run validates without writing."""
    if status is not None and status not in {"confirmed", "unconfirmed", "disputed"}:
        raise typer.BadParameter("--status must be confirmed, unconfirmed or disputed")
    if privacy is not None:
        try:
            privacy = privacy_value(privacy)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
    if resolved_by is not None:
        others = (title, body, layer, tier, status, evidence, epistemic, causal, causal_record)
        extra = (limitation, question, conflicts, missing, privacy)
        if any(value is not None for value in (*others, *extra)):
            raise typer.BadParameter("--resolved-by cannot be combined with other changes")
        _resolve_open_question(root, memory_id, resolved_by, dry_run=dry_run)
        return
    record = _json_option(causal_record, "--causal-record")
    changes: dict[str, Any] = {
        key: value
        for key, value in {
            "title": title,
            "body": body,
            "layer": layer,
            "tier": tier,
            "status": status,
            "evidence": evidence,
            "epistemic": epistemic,
            "causal": causal,
            "causal_record": record,
            "limitations": limitation,
            "privacy": privacy,
        }.items()
        if value is not None
    }
    try:
        repository = _repo(root)
        if question is not None or conflicts is not None or missing is not None:
            stored = repository.get(memory_id).open_question
            current = stored.model_dump(mode="json") if stored is not None else None
            changes["open_question"] = _open_question_block(current, question, conflicts, missing)
        if dry_run:
            old = repository.get(memory_id)
            if set(changes) & {
                "epistemic",
                "causal",
                "causal_record",
                "limitations",
                "body",
                "open_question",
            }:
                values = old.model_dump()
                values.update(changes)
                validate_epistemic_write(
                    values,
                    actor="human",
                    previous_causal=old.causal,
                    evidence_classes=gate_evidence_classes(repository, values, old.model_dump()),
                )
            if changes and OPEN_QUESTION_TYPE in (old.type, changes.get("type")):
                # As the real update: every write to an open question re-checks
                # its references, whichever fields it changes.
                values = old.model_dump()
                values.update(changes)
                validate_open_question_references(
                    values,
                    lookup=lambda ref: lookup_current(repository, ref),
                    previous=old.model_dump(),
                )
            typer.echo(
                json.dumps(
                    {
                        "memory_id": memory_id,
                        "changes": {k: str(v) for k, v in changes.items()},
                        "valid": bool(changes),
                        "version": old.version + 1,
                    },
                    ensure_ascii=False,
                )
            )
            return
        repository.update(memory_id, **changes)
        _enforce_after_write(repository)
    except ConfigFlagError as exc:
        _fail_config_error(exc)
    except MemfwError as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(f"Updated {memory_id}")


@app.command()
def delete(
    memory_id: Annotated[str, typer.Argument()],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = False,
) -> None:
    """Hard delete content and retain a hash-only tombstone event."""
    from .storage.transactions import VaultUnreadableError

    try:
        repository = _repo(root)
        repository.tombstone_check_enabled()
        if dry_run:
            current = repository.get(memory_id)
            typer.echo(
                json.dumps(
                    {
                        "memory_id": memory_id,
                        "action": "hard_delete",
                        "body_bytes": len(current.body.encode()),
                    },
                    ensure_ascii=False,
                )
            )
            return
        with _delete_cascade_warning():
            repository.delete(memory_id)
            typer.echo(f"Deleted {memory_id}; rollback is unavailable")
    except ConfigFlagError as exc:
        _fail_config_error(exc)
    except VaultUnreadableError:
        typer.echo("error: vault_unreadable", err=True)
        raise typer.Exit(2) from None
    except MemfwError as exc:
        raise typer.BadParameter(str(exc)) from exc


@contextmanager
def _delete_cascade_warning() -> Iterator[None]:
    """Collect the delete-cascade failures of this command; print one stderr line at the end.

    The line names stores only (no paths, no text) and points to
    ``memfw forget residue``. It is printed even when the command fails after
    a delete was committed.
    """

    from .storage.cascade import collect_failures, failure_warning

    with collect_failures() as failed:
        try:
            yield
        finally:
            message = failure_warning(failed)
            if message is not None:
                typer.echo(message, err=True)


def _register_derived(root: Path, kind: str, store: Path, default: Path) -> None:
    """Record a related/catalog file written outside its default place (cascade switch on)."""

    from .storage.cascade import cascade_enabled_for_root, register_derived_store_notice

    try:
        if store.expanduser().absolute() == default.expanduser().absolute():
            return
    except OSError:
        pass
    if cascade_enabled_for_root(root):
        # A registry that could not be read is kept aside, never overwritten;
        # the notice is one stderr line without paths.
        _written, notice = register_derived_store_notice(root, kind, store)
        if notice is not None:
            typer.echo(notice, err=True)


@app.command()
def rollback(
    event_id: Annotated[str, typer.Argument()],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = False,
) -> None:
    """Append a new version that restores a retained prior Markdown state."""
    try:
        repository = _repo(root)
        if dry_run:
            event = next((item for item in repository.events() if item.event_id == event_id), None)
            if event is None:
                # Fail the same way the real run does for an unknown event.
                raise NotFoundError(f"Event not found: {event_id}")
            typer.echo(
                json.dumps(
                    {
                        "event_id": event_id,
                        "available": bool(
                            not event.is_foreign_kind
                            and event.before_hash
                            and repository._has_version(event.memory_id, event.before_hash)
                        ),
                    }
                )
            )
            return
        doc = repository.rollback(event_id)
    except MemfwError as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(f"Restored {doc.id} as a new event")


@index_app.command("rebuild")
def index_rebuild(
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = False,
) -> None:
    """Recreate FTS5 from current Markdown and cold stubs."""
    repository = _repo(root)
    if dry_run:
        typer.echo(json.dumps({"would_index": len(repository.list()), "writes": False}))
        return
    count = MemoryIndex(repository.index_path).rebuild(repository)
    typer.echo(f"Indexed {count} current memories/stubs")


@index_app.command("search")
def index_search(
    query: Annotated[str | None, typer.Argument()] = None,
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = False,
    query_stdin: Annotated[
        bool,
        typer.Option("--query-stdin", help="Read the query from stdin (keeps it out of argv)"),
    ] = False,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON object (results, warnings, metrics)"),
    ] = False,
) -> None:
    """Search current Markdown and cold summary stubs; hits may trigger measured autowarm."""
    if query_stdin:
        if query is not None:
            raise typer.BadParameter("give QUERY or --query-stdin, not both")
        query = typer.get_text_stream("stdin").read().strip()
        if not query:
            raise typer.BadParameter("--query-stdin read an empty query")
    elif query is None:
        raise typer.BadParameter("missing QUERY (or pass --query-stdin)")
    repository = _repo(root)
    index = MemoryIndex(repository.index_path)
    if dry_run:
        if not index.schema_is_current():
            typer.echo(json.dumps({"would_rebuild": True, "writes": False, "results": []}))
            return
        from .searchable import is_change_event

        matches: list[tuple[str, str]] = []
        fetch_limit = 64
        seen_ids: set[str] = set()
        while len(matches) < 20:
            raw_matches = index.search(query, limit=fetch_limit)
            for memory_id, title in raw_matches:
                if memory_id in seen_ids:
                    continue
                seen_ids.add(memory_id)
                try:
                    if is_change_event(repository.get(memory_id)):
                        continue
                except (MemfwError, OSError, UnicodeDecodeError, ValueError):
                    pass
                matches.append((memory_id, title))
                if len(matches) >= 20:
                    break
            if len(matches) >= 20 or len(raw_matches) < fetch_limit:
                break
            fetch_limit *= 4
        typer.echo(json.dumps({"writes": False, "results": matches}, ensure_ascii=False))
        return
    retriever = VaultRetriever(repository, index)
    identifiers = retriever.retrieve(query)
    if as_json:
        results: list[dict[str, str]] = []
        warnings: list[str] = []
        for memory_id in identifiers:
            try:
                results.append({"id": memory_id, "title": repository.get(memory_id).title})
            except MemfwError as exc:
                warnings.append(f"{memory_id}: {exc}")
        payload = {"results": results, "warnings": warnings, "metrics": retriever.last_metrics}
        typer.echo(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return
    for memory_id in identifiers:
        try:
            doc = repository.get(memory_id)
            typer.echo(f"{memory_id}\t{doc.title}")
        except MemfwError as exc:
            typer.echo(f"warning: {memory_id}: {exc}", err=True)
    typer.echo(json.dumps(retriever.last_metrics, sort_keys=True))


@app.command()
def fsck(
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = False,
    hash_referenced: Annotated[
        bool,
        typer.Option(
            "--hash-referenced",
            help="Re-hash referenced attachment originals (default: size check only)",
        ),
    ] = False,
) -> None:
    """Check committed state, quarantine invalid Markdown, and register external changes."""
    repository = _repo(root)
    if dry_run:
        typer.echo(json.dumps({"would_check": len(repository.list()), "writes": False}))
        return
    issues = repository.fsck(hash_referenced=hash_referenced)
    typer.echo(json.dumps(issues, ensure_ascii=False, indent=2))


@app.command()
def recover(
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = False,
) -> None:
    """Explicitly recover or clean interrupted file-replacement transactions."""
    repository = _repo(root, allow_pending=True)
    if dry_run:
        typer.echo(json.dumps({"pending": repository.pending_path.exists(), "writes": False}))
        return
    with _delete_cascade_warning():
        changed = repository.recover_pending()
        typer.echo(json.dumps({"reconciled_memory_ids": changed}, ensure_ascii=False))


@log_app.command("replay")
def log_replay(root: Annotated[Path, typer.Option("--root", "-r")] = Path(".")) -> None:
    """Read-only terminal projection; does not materialize or repair files."""
    typer.echo(json.dumps(_repo(root).replay(), ensure_ascii=False, sort_keys=True, indent=2))


@log_app.command("verify")
def log_verify(root: Annotated[Path, typer.Option("--root", "-r")] = Path(".")) -> None:
    """Verify active payloads and report whether archived payloads or summaries remain."""
    repository = _repo(root)
    events = repository.events()
    _, segments = repository._log_segments()
    summary_count = sum(int(item.get("schema_version", 1)) == 2 for item in segments)
    legacy_count = len(segments) - summary_count
    if not segments:
        verification_level = "full_event_payloads"
    elif summary_count and legacy_count:
        verification_level = "active_payloads_and_mixed_archives"
    elif summary_count:
        verification_level = "active_payloads_and_archived_summaries"
    else:
        verification_level = "active_and_archived_full_event_payloads"
    report: dict[str, object] = {
        "valid": True,
        "event_count": len(events),
        "head": events[-1].event_hash if events else "0" * 64,
        "segment_count": len(segments),
        "archived_event_count": sum(int(segment["event_count"]) for segment in segments),
        "summary_segment_count": summary_count,
        "legacy_payload_segment_count": legacy_count,
        "verification_level": verification_level,
        "original_archived_payloads_available": legacy_count > 0,
        "active_tail_payloads_verified": True,
    }
    # Marked events of kinds this version does not know (a newer memfw wrote
    # them): listed, not errors. The keys appear only when there are some.
    foreign = foreign_event_kind_counts(events)
    if foreign:
        report["unknown_non_memory_event_count"] = sum(foreign.values())
        report["unknown_non_memory_event_kinds"] = foreign
    typer.echo(json.dumps(report))


@log_app.command("compact")
def log_compact(
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    keep_recent: Annotated[int | None, typer.Option("--keep-recent", min=1)] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = True,
) -> None:
    """Compact old metadata events into deterministic compressed audit segments."""
    repository = _repo(root)
    if dry_run:
        events = repository.events()
        archived, _ = repository._log_segments()
        keep = keep_recent or int(repository.read_config().get("log_keep_recent", 100))
        typer.echo(
            json.dumps(
                {
                    "would_archive_events": max(0, len(events) - len(archived) - keep),
                    "keep_recent": keep,
                    "writes": False,
                },
                sort_keys=True,
            )
        )
        return
    typer.echo(json.dumps(repository.compact_log(keep_recent), sort_keys=True))


@app.command("cold-archive")
def cold_archive(
    archive_id: Annotated[str, typer.Argument()],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = False,
) -> None:
    """Write a deterministic tar.zst cold archive and replace full files with stubs."""
    repository = _repo(root)
    if dry_run:
        ids = [doc.id for doc in repository.list() if doc.tier == Tier.COLD and not doc.is_stub]
        typer.echo(json.dumps({"archive_id": archive_id, "memory_ids": ids}))
        return
    try:
        archive = repository.cold_archive(archive_id)
    except (MemfwError, ValueError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(str(archive))


@app.command("cold-restore")
def cold_restore(
    memory_id: Annotated[str, typer.Argument()],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    autowarm: Annotated[
        bool,
        typer.Option(
            "--autowarm", help="Restore exact bytes then separately move cold tier to hot"
        ),
    ] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = False,
) -> None:
    """Restore exact archived Markdown bytes; optionally append a separate hot-tier change."""
    try:
        repository = _repo(root)
        if dry_run:
            doc = repository.get(memory_id)
            typer.echo(
                json.dumps({"memory_id": memory_id, "is_stub": doc.is_stub, "autowarm": autowarm})
            )
            return
        if autowarm:
            started = time.perf_counter()
            doc = repository.autowarm(memory_id, actor="human")
            elapsed = time.perf_counter() - started
            typer.echo(f"Restored and warmed {doc.id}; cold_restore_seconds={elapsed:.9f}")
        else:
            doc = repository.restore_cold(memory_id)
            typer.echo(f"Restored exact archived Markdown bytes for {doc.id}")
    except MemfwError as exc:
        raise typer.BadParameter(str(exc)) from exc


def _check_proposal_gate(
    repository: Repository,
    *,
    mode: Literal["off", "shadow", "enforce"],
    context: Any,
    memory_id: str,
    operation: str,
    rationale: str,
    payload: str,
    changes: dict[str, Any],
    agent_id: str,
    dry_run: bool,
) -> Any | None:
    from collections.abc import Mapping
    from dataclasses import replace

    from .meta import MetaWriteGateHook
    from .ports.write_gate import enforce_outcome_allowed

    if mode == "off" or (dry_run and mode != "enforce"):
        return None

    current_doc: dict[str, Any] = {}
    try:
        current_doc = repository.get(memory_id).model_dump(mode="json")
    except MemfwError:
        pass
    merged: dict[str, Any] = dict(current_doc)
    merged.update(changes)

    prev_causal_raw = current_doc.get("causal")
    previous_causal = (
        str(prev_causal_raw).strip()
        if isinstance(prev_causal_raw, str) and prev_causal_raw.strip()
        else None
    )
    prev_prov_raw = current_doc.get("provenance")
    existing_provenance = (
        str(prev_prov_raw).strip()
        if isinstance(prev_prov_raw, str) and prev_prov_raw.strip()
        else None
    )
    ctx = replace(
        context,
        previous_causal=previous_causal,
        provenance=existing_provenance,
    )
    hook = MetaWriteGateHook(repository.root, mode=mode, context=ctx)

    raw_type = merged.get("type")
    memory_type = raw_type if isinstance(raw_type, str) else None
    raw_epistemic = merged.get("epistemic")
    epistemic = raw_epistemic if isinstance(raw_epistemic, str) else None
    raw_causal = merged.get("causal")
    causal = raw_causal if isinstance(raw_causal, str) else "none"
    raw_causal_record = merged.get("causal_record")
    causal_record = raw_causal_record if isinstance(raw_causal_record, Mapping) else None
    raw_limitations = merged.get("limitations")
    limitations = (
        [str(item) for item in raw_limitations]
        if isinstance(raw_limitations, (list, tuple))
        else ()
    )
    raw_experience = merged.get("experience")
    experience = (
        raw_experience
        if memory_type == "experience-point" and isinstance(raw_experience, Mapping)
        else None
    )
    raw_question = merged.get("open_question")
    open_question = (
        raw_question
        if memory_type == "open-question" and isinstance(raw_question, Mapping)
        else None
    )
    raw_evidence = merged.get("evidence")
    evidence = (
        [str(item) for item in raw_evidence] if isinstance(raw_evidence, (list, tuple)) else ()
    )
    raw_tags = merged.get("tags")
    tags = [str(item) for item in raw_tags] if isinstance(raw_tags, (list, tuple)) else ()
    raw_privacy = merged.get("privacy")
    privacy = raw_privacy if isinstance(raw_privacy, str) else None
    raw_valid_to = merged.get("valid_to")
    valid_to = str(raw_valid_to) if raw_valid_to is not None else None
    raw_source = merged.get("source")
    source = raw_source if isinstance(raw_source, str) else None

    decoded_changes = json.dumps(changes, ensure_ascii=False, sort_keys=True)
    content_parts = [rationale, decoded_changes]
    for field_key in ("title", "body"):
        field_val = changes.get(field_key)
        if isinstance(field_val, str) and field_val.strip():
            content_parts.append(field_val)
    if memory_type == "experience-point":
        body_part = merged.get("body")
        if isinstance(body_part, str) and body_part.strip() and body_part != changes.get("body"):
            content_parts.append(body_part)
    content = "\n".join(part for part in content_parts if part).strip()

    extra_meta: dict[str, Any] = {"proposal_changes": changes}
    if agent_id:
        extra_meta["claimed_agent_id"] = agent_id

    outcome = hook.check_write(
        repository.root,
        entry_path="propose",
        content=content,
        title=f"{operation}:{memory_id}",
        memory_type=memory_type,
        epistemic=epistemic,
        causal=causal,
        causal_record=causal_record,
        limitations=limitations,
        experience=experience,
        open_question=open_question,
        evidence=evidence,
        tags=tags,
        privacy=privacy,
        valid_to=valid_to,
        source=source,
        operation=operation,
        target_ids=(memory_id,),
        extra=extra_meta,
        stage_on_quarantine=(not dry_run and mode == "enforce"),
    )
    enforce_outcome_allowed(outcome)
    return outcome


@app.command("record-proposal")
def record_proposal(
    memory_id: Annotated[str, typer.Argument()],
    operation: Annotated[str, typer.Option("--operation")],
    rationale: Annotated[str, typer.Option("--rationale")],
    payload: Annotated[
        str, typer.Option("--payload", help="JSON object with memory_id, operation, changes")
    ],
    agent_id: Annotated[str, typer.Option("--agent-id")],
    signature: Annotated[str, typer.Option("--signature")],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = False,
) -> None:
    """Append an agent proposal with a hash bound to its exact payload."""
    from .meta import SourceContext, resolve_write_gate_mode

    parsed = _json_object(payload, "--payload")
    if parsed.get("memory_id") != memory_id or parsed.get("operation") != operation:
        raise typer.BadParameter("Payload memory_id/operation must match the command options")
    changes = parsed.get("changes", {})
    if not isinstance(changes, dict):
        raise typer.BadParameter("Payload changes must be a JSON object")

    def _effective_identity(
        repository: Repository,
    ) -> tuple[Literal["off", "shadow", "enforce"], SourceContext, str]:
        mode = resolve_write_gate_mode(repository.root)
        ctx = SourceContext.from_env()
        effective_agent_id = ctx.source_app if mode != "off" else agent_id
        return mode, ctx, effective_agent_id

    if dry_run:
        # The same checks the real run makes, minus the append; nothing stricter.
        try:
            repository = _repo(root)
            mode, ctx, effective_agent_id = _effective_identity(repository)
            repository.check_proposal(
                memory_id=memory_id,
                operation=operation,
                changes=changes,
                agent_id=effective_agent_id,
                signature=signature,
            )
            outcome = _check_proposal_gate(
                repository,
                mode=mode,
                context=ctx,
                memory_id=memory_id,
                operation=operation,
                rationale=rationale,
                payload=payload,
                changes=changes,
                agent_id=agent_id,
                dry_run=True,
            )
        except (MemfwError, ValueError) as exc:
            raise typer.BadParameter(str(exc)) from exc
        if outcome is not None and outcome.quarantined:
            typer.echo(
                json.dumps(
                    {
                        "valid": True,
                        "authority": False,
                        "memory_id": memory_id,
                        "operation": operation,
                        "quarantined": True,
                        "quarantine_reasons": list(outcome.quarantine_reasons),
                        "would_record_proposal": False,
                    },
                    ensure_ascii=False,
                )
            )
            return
        typer.echo(
            json.dumps(
                {"valid": True, "memory_id": memory_id, "operation": operation}, ensure_ascii=False
            )
        )
        return
    try:
        repository = _repo(root)
        mode, ctx, effective_agent_id = _effective_identity(repository)
        repository.check_proposal(
            memory_id=memory_id,
            operation=operation,
            changes=changes,
            agent_id=effective_agent_id,
            signature=signature,
        )
        outcome = _check_proposal_gate(
            repository,
            mode=mode,
            context=ctx,
            memory_id=memory_id,
            operation=operation,
            rationale=rationale,
            payload=payload,
            changes=changes,
            agent_id=agent_id,
            dry_run=False,
        )
        if outcome is not None and outcome.quarantined:
            typer.echo(
                json.dumps(
                    {
                        "status": "quarantined",
                        "authority": False,
                        "quarantined": True,
                        "quarantine_reasons": list(outcome.quarantine_reasons),
                        "staged_candidate": outcome.staged_path,
                        "rule": outcome.rule,
                    },
                    ensure_ascii=False,
                )
            )
            return
        event = repository.record_proposal(
            memory_id=memory_id,
            operation=operation,
            changes=changes,
            rationale=rationale,
            agent_id=effective_agent_id,
            signature=signature,
        )
    except (MemfwError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(event.event_id)


def _json_object(raw: str, option: str) -> dict[str, Any]:
    """Parse ``raw`` as a JSON object or fail with a clean usage error."""
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise typer.BadParameter(f"{option} must be valid JSON") from exc
    if not isinstance(parsed, dict):
        raise typer.BadParameter(f"{option} must be a JSON object")
    return parsed


@app.command("approve-proposal")
def approve_proposal(
    proposal_id: Annotated[str, typer.Argument()],
    payload: Annotated[
        str, typer.Option("--payload", help="Exact JSON payload approved by a human")
    ],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = False,
) -> None:
    """Record human approval bound to an exact, current proposal payload."""
    data = _json_object(payload, "--payload")
    try:
        repository = _repo(root)
        if dry_run:
            repository.check_proposal_approval(proposal_id, data)
            typer.echo(json.dumps({"proposal_id": proposal_id, "payload_valid": True}))
            return
        with _delete_cascade_warning():
            result = repository.decide_proposal(proposal_id, payload=data)
            typer.echo(
                json.dumps(
                    {
                        "approved": proposal_id,
                        "memory_id": data.get("memory_id"),
                        "deleted": result is None,
                    },
                    ensure_ascii=False,
                )
            )
    except (ValueError, MemfwError) as exc:
        raise typer.BadParameter(str(exc)) from exc


@budget_app.command("show")
def budget_show(root: Annotated[Path, typer.Option("--root", "-r")] = Path(".")) -> None:
    """Show body-byte/count limits separately from physical vault bytes."""
    repository = _repo(root)
    config = _config(repository)
    limits = _limits(repository)
    stats = measure_runtime(repository, now=repository._now()).as_dict()
    typer.echo(
        json.dumps(
            {
                "profile": config.get("budget_level", "10MB"),
                "scope": "hot" if config.get("budget_scope", "hot") == "hot" else "all",
                "limits": {"max_bytes": limits.max_bytes, "max_count": limits.max_count},
                "physical_and_logical": stats,
            },
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        )
    )


@budget_app.command("configure")
def budget_configure(
    level: Annotated[BudgetProfile | None, typer.Option("--level")] = None,
    max_count: Annotated[int | None, typer.Option("--max-count")] = None,
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = False,
) -> None:
    """Set the byte profile and optional record count limit."""
    repository = _repo(root)
    config = _config(repository)
    if level is not None:
        config["budget_level"] = level.value
        config.pop("max_bytes", None)
    if max_count is not None:
        if max_count < 0:
            raise typer.BadParameter("--max-count must be >= 0")
        config["max_count"] = max_count
    if dry_run:
        try:
            typer.echo(_bounded_budget_json(config))
        except IntegrityError as exc:
            typer.echo(str(exc))
            raise typer.Exit(1) from exc
        return
    repository.configure(config)
    typer.echo("Updated budget configuration")


@app.command("consolidate")
def consolidate(
    since: Annotated[str, typer.Option("--since", help="e.g. 7d, 24h, or ISO date")] = "7d",
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = True,
) -> None:
    """Scan recent memory changes and write a review-only consolidation packet.

    The command never writes memories or applies forgetting. Its output is an
    idempotent candidate/forget-plan draft under _candidates/consolidate/.
    """
    repository = _repo(root)
    now = repository._now()
    if since.endswith("d") and since[:-1].isdigit():
        cutoff = now - timedelta(days=int(since[:-1]))
    elif since.endswith("h") and since[:-1].isdigit():
        cutoff = now - timedelta(hours=int(since[:-1]))
    else:
        try:
            parsed = datetime.fromisoformat(since)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            cutoff = parsed.astimezone(UTC)
        except ValueError as exc:
            raise typer.BadParameter("--since must be N d/h or an ISO timestamp") from exc
    recent = [
        document
        for document in repository.list()
        if document.valid_to is None and document.updated_at >= cutoff
    ]
    plan = plan_forget(repository, PolicyName.FIFO, _limits(repository), now=now, scope="hot")
    payload = {
        "since": cutoff.isoformat(),
        "dry_run": dry_run,
        "candidates": [
            {
                "id": document.id,
                "title": document.title,
                "type": document.type,
                "updated_at": document.updated_at.isoformat(),
                "reason": "changed_since",
            }
            for document in recent
        ],
        "forget_plan": {
            "policy": plan.policy.value,
            "forgotten_ids": list(plan.forgotten_ids),
            "retained_count": len(plan.retained_ids),
            "satisfied": plan.satisfied,
            "usage": {"count": plan.usage.count, "bytes": plan.usage.bytes},
        },
        "authority": False,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]
    output = repository.root / "_candidates" / "consolidate" / f"consolidate-{digest}.json"
    if dry_run:
        payload["would_write"] = str(output)
        typer.echo(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2))
        return
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(encoded + "\n", encoding="utf-8")
    typer.echo(json.dumps({**payload, "written": str(output)}, ensure_ascii=False, indent=2))


@forget_app.command("run")
def forget_run(
    policy: Annotated[PolicyName, typer.Option("--policy")],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    action: Annotated[
        str,
        typer.Option(
            "--action",
            help=(
                "soft or hard (cold/delete aliases accepted). hard never deletes a live "
                "supersede chain; use `memfw delete` to remove one explicitly"
            ),
        ),
    ] = "soft",
    scope: Annotated[str, typer.Option("--scope", help="hot or all")] = "hot",
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = True,
) -> None:
    """Plan policy-driven forgetting; applying soft or hard action is explicit."""
    repository = _repo(root)
    action = {"cold": "soft", "delete": "hard"}.get(action, action)
    try:
        repository.tombstone_check_enabled()
    except ConfigFlagError as exc:
        _fail_config_error(exc)
    with _delete_cascade_warning():
        try:
            result = run_forget(
                repository,
                policy,
                _limits(repository),
                now=repository._now(),
                scope=scope,
                action=action,
                dry_run=dry_run,
                actor="human",
            )
        except ConfigFlagError as exc:
            _fail_config_error(exc)
        except (IntegrityError, ValueError) as exc:
            raise typer.BadParameter(str(exc)) from exc
        typer.echo(json.dumps(result.as_dict(), ensure_ascii=False, sort_keys=True, indent=2))


@forget_app.command("residue")
def forget_residue(
    memory_id: Annotated[str, typer.Argument(help="The forgotten memory's id")],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    related_db: Annotated[
        Path | None,
        typer.Option(
            "--related-db",
            help="Related projection to check (default <root>/.memfw-related.sqlite)",
        ),
    ] = None,
    entities_db: Annotated[
        Path | None, typer.Option("--entities-db", help="Entity projection to check too")
    ] = None,
    catalog_db: Annotated[
        Path | None, typer.Option("--catalog-db", help="Catalog SQLite database to check")
    ] = None,
    bm25s_manifest: Annotated[
        Path | None, typer.Option("--bm25s-manifest", help="bm25s docs/manifest JSON to check")
    ] = None,
    qdrant_manifest: Annotated[
        Path | None, typer.Option("--qdrant-manifest", help="Qdrant export JSON to check")
    ] = None,
    qmd_manifest: Annotated[
        Path | None, typer.Option("--qmd-manifest", help="QMD manifest JSON to check")
    ] = None,
    worker_state: Annotated[
        Path | None,
        typer.Option(
            "--worker-state",
            help="Conversation worker state to check for summaries naming the memory (retained)",
        ),
    ] = None,
    handoff_dir: Annotated[
        Path | None, typer.Option("--handoff-dir", help="Handoff pack directory to check")
    ] = None,
    okf_export: Annotated[
        list[Path] | None,
        typer.Option("--okf-export", help="OKF export directory to check (repeatable)"),
    ] = None,
) -> None:
    """Check that a forgotten memory left nothing in the index or projections.

    Read-only. Exit 0 when clean, 1 when a store still carries the memory
    (each one names its rebuild remedy), 2 on a usage error (bad id or root),
    3 when the memory is still live.
    """
    from .curation.residue import projection_residue
    from .storage.derived_read import collect_unverified, unverified_warning

    with collect_unverified() as unverified:
        try:
            report = projection_residue(
                root,
                memory_id,
                related_db=related_db,
                entities_db=entities_db,
                catalog_db=catalog_db,
                bm25s_manifest=bm25s_manifest,
                qdrant_manifest=qdrant_manifest,
                qmd_manifest=qmd_manifest,
                worker_state=worker_state,
                handoff_dir=handoff_dir,
                okf_exports=tuple(okf_export or ()),
            )
        except (MemfwError, ValueError) as exc:
            raise typer.BadParameter(str(exc)) from exc
    typer.echo(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    # Cascade switch on only: one stderr line naming the stores (and reason
    # codes) whose reads failed; never a path or a traceback.
    warning = unverified_warning(unverified)
    if warning is not None:
        typer.echo(warning, err=True)
    if report["clean"] is None:
        # Not 2: typer uses 2 for usage errors (BadParameter).
        raise typer.Exit(code=3)
    if not report["clean"]:
        raise typer.Exit(code=1)


@forget_app.command("requests")
def forget_requests(root: Annotated[Path, typer.Option("--root", "-r")] = Path(".")) -> None:
    """List deletion requests staged by HTTP ``POST /forget`` (memfw-http/3). Read-only."""
    from .curation.residue import list_forget_requests

    typer.echo(
        json.dumps(
            {"requests": list_forget_requests(root)}, ensure_ascii=False, sort_keys=True, indent=2
        )
    )


@tier_app.command("status")
def tier_status(root: Annotated[Path, typer.Option("--root", "-r")] = Path(".")) -> None:
    """Report hot/cold memory counts and bytes."""
    from .stats import tier_status_metrics

    repository = _repo(root)
    try:
        repository.privacy_missing_unified()
    except ConfigFlagError as exc:
        _fail_config_error(exc)
    typer.echo(json.dumps(tier_status_metrics(repository), sort_keys=True, indent=2))


tier_alias_app.command("status")(tier_status)


@tier_app.command("run")
def tier_run(
    idle_days: Annotated[float, typer.Option("--idle-days")] = 30,
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = True,
) -> None:
    """Cool idle, non-anchor hot memories. Decisions use recorded access timestamps."""
    if idle_days < 0:
        raise typer.BadParameter("--idle-days must be >= 0")
    repository = _repo(root)
    table = _configured_tier_table(repository)
    policy = BudgetAwareTierPolicy(
        idle_days=idle_days,
        table=table,
        use_table=table is not None and table.enabled,
    )
    plan = policy.plan(repository, now=repository._now(), limits=_limits(repository))
    policy.apply(repository, plan, dry_run=dry_run)
    typer.echo(
        json.dumps(
            {
                "dry_run": dry_run,
                "idle_days": idle_days,
                "cooled_ids": list(plan.cooled_ids),
                "hot_usage_before": plan.hot_usage_before,
                "hot_usage_after": plan.hot_usage_after,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def _id_set(ids: list[str] | tuple[str, ...]) -> dict[str, Any]:
    ordered = sorted(ids)
    return {"count": len(ordered), "ids": ordered}


def _plan_open_error(message: str) -> typer.BadParameter:
    """Path-free opener for ``tiers plan``. Other commands keep ``_repo``."""

    if message.startswith("Vault has a pending transaction"):
        return typer.BadParameter("Vault has a pending transaction; run `memfw recover` first")
    return typer.BadParameter("Not a memfw vault; run `memfw init` first")


def _plan_repository(root: Path) -> Repository:
    return open_vault(
        root,
        clock=invocation.clock(),
        id_factory=invocation.id_factory(root),
        error=_plan_open_error,
    )


def _plan_config_error(exc: IntegrityError) -> NoReturn:
    """Drop parser text from a vault.yaml fault. Field errors propagate unchanged."""

    if str(exc).startswith("Invalid vault configuration"):
        raise IntegrityError("Invalid vault configuration") from None
    raise exc


def _vault_tier_table(repository: Repository) -> TierTable | None:
    """Vault table for ``tiers plan``. YAML faults do not echo the parser text."""

    try:
        return _configured_tier_table(repository)
    except IntegrityError as exc:
        _plan_config_error(exc)


def _tier_plan_payload(
    repository: Repository,
    *,
    now: datetime,
    idle_days: float,
    table: TierTable | None,
    table_source: str,
) -> dict[str, Any]:
    try:
        limits = _limits(repository)
    except IntegrityError as exc:
        _plan_config_error(exc)
    documents, access = load_tier_snapshot(repository)
    baseline = BudgetAwareTierPolicy(idle_days=idle_days).plan(
        repository, now=now, limits=limits, documents=documents, access=access
    )
    if table is None:
        current = baseline
    else:
        current = BudgetAwareTierPolicy(idle_days=idle_days, table=table, use_table=True).plan(
            repository, now=now, limits=limits, documents=documents, access=access
        )
    hot = [doc for doc in documents if doc.tier == Tier.HOT and not doc.is_stub]
    anchors = sorted(doc.id for doc in hot if doc.layer == Layer.ANCHOR or bool(doc.anchor))
    anchor_ids = set(anchors)
    cooled = [memory_id for memory_id in current.cooled_ids if memory_id not in anchor_ids]
    baseline_cooled = [
        memory_id for memory_id in baseline.cooled_ids if memory_id not in anchor_ids
    ]
    cooled_ids = set(cooled)
    baseline_ids = set(baseline_cooled)
    kept = [doc.id for doc in hot if doc.id not in anchor_ids and doc.id not in cooled_ids]
    buckets: dict[str, list[int]] = {}
    for doc in hot:
        if doc.id in anchor_ids:
            continue
        bucket = "global" if table is None else table.resolve(doc)[0]
        counts = buckets.setdefault(bucket, [0, 0])
        counts[0] += 1
        if doc.id in cooled_ids:
            counts[1] += 1
    return {
        "schema": "memfw-tier-plan/1",
        "now": now.isoformat(),
        "table_source": table_source,
        "would_cool": _id_set(cooled),
        "would_keep": _id_set(kept),
        "baseline_would_cool": _id_set(baseline_cooled),
        "newly_cooled": _id_set(sorted(cooled_ids - baseline_ids)),
        "newly_kept": _id_set(sorted(baseline_ids - cooled_ids)),
        "by_bucket": [
            {"bucket": name, "count": counts[0], "would_cool": counts[1]}
            for name, counts in sorted(buckets.items())
        ],
        "exempt_anchor": _id_set(anchors),
    }


@tier_app.command("plan")
def tier_plan(
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    idle_days: Annotated[float, typer.Option("--idle-days")] = 30,
    table: Annotated[
        Path | None,
        typer.Option("--table", help="YAML tier_decay document. enabled is ignored"),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print the plan as JSON (this command's only output)"),
    ] = False,
) -> None:
    """Preview cooling counts and ids. Read-only: no vault or sidecar writes."""

    del json_output  # Always JSON. The flag is the spec's command shape.
    if idle_days < 0:
        raise typer.BadParameter("--idle-days must be >= 0")
    repository = _plan_repository(root)
    if table is not None:
        selected: TierTable | None = _table_file(table)
        source = "file"
    else:
        selected = _vault_tier_table(repository)
        source = "vault" if selected is not None else "none"
    payload = _tier_plan_payload(
        repository,
        now=repository._now(),
        idle_days=idle_days,
        table=selected,
        table_source=source,
    )
    typer.echo(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


@app.command("supersede")
def supersede(
    memory_id: Annotated[str, typer.Argument()],
    title: Annotated[str, typer.Option("--title")],
    body: Annotated[str, typer.Option("--body")],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = True,
) -> None:
    """Create a human-confirmed replacement and mark the old memory historical."""
    try:
        repository = _repo(root)
        old = repository.get(memory_id)
        if dry_run:
            typer.echo(
                json.dumps(
                    {
                        "dry_run": True,
                        "old_memory_id": old.id,
                        "new_title": title,
                        "would_set": {"valid_to": repository._now().isoformat()},
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        new = repository.supersede(memory_id, title, body, actor="human")
        updated_old = repository.get(old.id)
    except MemfwError as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(
        json.dumps(
            {
                "old_memory_id": old.id,
                "new_memory_id": new.id,
                "old_valid_to": updated_old.valid_to.isoformat() if updated_old.valid_to else None,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


@app.command("layer-set")
def layer_set(
    memory_id: Annotated[str, typer.Argument()],
    layer: Annotated[Layer, typer.Argument()],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[bool, typer.Option("--dry-run/--apply")] = False,
) -> None:
    """Move one memory across the current/consolidated/anchor layer axis."""
    try:
        repository = _repo(root)
        current = repository.get(memory_id)
        if dry_run:
            typer.echo(
                json.dumps(
                    {"memory_id": memory_id, "before": current.layer.value, "after": layer.value}
                )
            )
            return
        repository.update(memory_id, layer=layer)
    except MemfwError as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(f"Moved {memory_id} to {layer.value}")


layer_alias_app.command("set")(layer_set)


@app.command("stats")
def stats(root: Annotated[Path, typer.Option("--root", "-r")] = Path(".")) -> None:
    """Emit JSON physical and logical vault statistics."""
    repository = _repo(root)
    try:
        repository.privacy_missing_unified()
    except ConfigFlagError as exc:
        _fail_config_error(exc)
    typer.echo(
        json.dumps(
            measure_runtime(repository, now=repository._now()).as_dict(), sort_keys=True, indent=2
        )
    )


@eval_app.command("causal")
def eval_causal(
    json_output: Annotated[
        bool, typer.Option("--json", help="Print the full report as JSON")
    ] = False,
    fixtures: Annotated[
        Path | None, typer.Option("--fixtures", help="Synthetic fixture directory")
    ] = None,
    workdir: Annotated[
        Path | None, typer.Option("--workdir", help="Scratch directory (temporary by default)")
    ] = None,
    multimodal: Annotated[
        bool,
        typer.Option(
            "--multimodal",
            help="Run the multimodal corpus (attachments as observation evidence, MM3); "
            "--fixtures then names a corpus JSON file",
        ),
    ] = False,
) -> None:
    """Measure whether associations are promoted to causal conclusions.

    Two layers, reported separately: the write gate (false accepts and false
    rejects over the synthetic materials) and retrieval (labels on hits, and
    whether the answer template states a hypothesis as a conclusion). It runs
    locally: no network and no model calls. ``--multimodal`` runs the
    attachment corpus instead: screenshots, recordings and reports offered as
    causal evidence, plus ``file:``/``sha256:`` bypass attempts.
    """

    from .memory_eval import run_causal_promotion_eval, run_multimodal_causal_eval

    if multimodal:
        try:
            multimodal_report = run_multimodal_causal_eval(fixtures, workdir=workdir)
        except (OSError, ValueError) as exc:
            raise typer.BadParameter(str(exc)) from exc
        result = multimodal_report.as_dict()
        if json_output:
            typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
            return
        for key in (
            "cases",
            "spurious_promotions",
            "fact_upgrades",
            "false_accepts",
            "false_rejects",
            "bypass_attempts",
            "bypasses_blocked",
        ):
            typer.echo(f"{key}: {result[key]}")
        return
    try:
        report = run_causal_promotion_eval(fixtures, workdir=workdir)
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    payload = report.as_dict()
    if json_output:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    typer.echo(f"materials: {payload['materials']}")
    typer.echo(f"spurious_promotions: {payload['spurious_promotions']}")
    typer.echo(f"false_accepts: {payload['false_accepts']}")
    typer.echo(f"false_rejects: {payload['false_rejects']}")
    typer.echo(f"missing_labels: {payload['retrieval_layer']['missing_labels']}")
    typer.echo(
        f"hypothesis_as_conclusion: {payload['retrieval_layer']['hypothesis_as_conclusion']}"
    )


def _cap_list(value: str, what: str) -> tuple[int, ...]:
    try:
        caps = tuple(int(item) for item in value.split(",") if item.strip())
    except ValueError as exc:
        raise typer.BadParameter(f"{what} must be comma-separated integers") from exc
    if not caps:
        raise typer.BadParameter(f"{what} must name at least one cap")
    return caps


@eval_app.command("context")
def eval_context(
    snapshot: Annotated[
        Path, typer.Argument(help="A read-only vault snapshot (a copy; never written)")
    ],
    conversations: Annotated[
        Path | None,
        typer.Option("--conversations", help="Conversation store file for handoff (read-only)"),
    ] = None,
    usage: Annotated[
        Path | None,
        typer.Option("--usage", help="C5 usage projection file (memory_used; read-only)"),
    ] = None,
    state: Annotated[
        Path | None,
        typer.Option(
            "--state",
            help="Conversation worker state file for handoff summaries (read-only; default none)",
        ),
    ] = None,
    policy: Annotated[str, typer.Option("--policy", help="compat_fts or strict")] = "compat_fts",
    tenant: Annotated[
        str | None, typer.Option("--tenant", help="Tenant (default MEMFW_TENANT)")
    ] = None,
    sources: Annotated[
        list[str] | None,
        typer.Option("--source", help="Allowed source, repeatable (default MEMFW_ALLOWED_SOURCES)"),
    ] = None,
    clearance: Annotated[
        str | None,
        typer.Option("--clearance", help="Privacy levels, comma separated (MEMFW_MCP_CLEARANCE)"),
    ] = None,
    app_name: Annotated[
        str | None, typer.Option("--app", help="Calling app for handoff (default MEMFW_APP)")
    ] = None,
    slots: Annotated[
        str | None, typer.Option("--slots", help="Slots, comma separated, in pack order")
    ] = None,
    slot_caps: Annotated[
        str, typer.Option("--slot-caps", help="Token caps swept for every slot")
    ] = "500,1000,2000,4000",
    slot_cap: Annotated[
        list[str] | None,
        typer.Option("--slot-cap", help="NAME=CAP[,CAP...]: caps for one slot (repeatable)"),
    ] = None,
    resident_caps: Annotated[
        str, typer.Option("--resident-caps", help="Resident-prefix caps swept (tokens)")
    ] = "1000,2000,4000,6000",
    seed: Annotated[int, typer.Option("--seed")] = 17,
    sessions: Annotated[int, typer.Option("--sessions", help="Synthetic sessions")] = 20,
    queries: Annotated[int, typer.Option("--queries", help="Queries per synthetic session")] = 5,
    repeats: Annotated[int, typer.Option("--repeats", help="Timed builds per slot and cap")] = 5,
    session_gap: Annotated[
        float, typer.Option("--session-gap-minutes", help="Silence that splits access sessions")
    ] = 30.0,
    now: Annotated[
        str | None, typer.Option("--now", help="ISO instant (default: the snapshot's latest)")
    ] = None,
    current: Annotated[
        bool,
        typer.Option(
            "--current",
            help="Simulate runtime.context.current: true (default: the snapshot's vault.yaml)",
        ),
    ] = False,
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Directory for context-eval.json and context-eval.md"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Print the JSON report")] = False,
) -> None:
    """C4: coverage, waste, latency and token cost of the context pack (read-only).

    Runs the real slot providers on a private copy of SNAPSHOT for every slot
    cap and resident-prefix cap and prints a markdown table (``--json``: the
    JSON report). The report holds counts, ratios and timings only. No
    default changes; see docs/evaluation.md, "C4 context pack evaluation".
    """

    from datetime import datetime as _datetime

    from .runtime.context_eval import (
        EVAL_SLOTS,
        EvalOptions,
        SnapshotChanged,
        SnapshotRefused,
        evaluate_snapshot,
        render_markdown,
    )
    from .usage import UsageStoreError

    names = (
        tuple(item.strip() for item in slots.split(",") if item.strip()) if slots else EVAL_SLOTS
    )
    per_slot: dict[str, tuple[int, ...]] = {}
    for item in slot_cap or []:
        name, sep, caps = item.partition("=")
        if not sep or not name.strip():
            raise typer.BadParameter("--slot-cap must be NAME=CAP[,CAP...]")
        per_slot[name.strip()] = _cap_list(caps, "--slot-cap")
    moment = None
    if now:
        try:
            moment = _datetime.fromisoformat(now.replace("Z", "+00:00"))
        except ValueError as exc:
            raise typer.BadParameter("--now must be an ISO 8601 instant") from exc
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise typer.BadParameter("--now must include a timezone")
        try:
            moment = moment.astimezone(UTC)
        except OverflowError as exc:
            raise typer.BadParameter("--now is out of supported UTC range") from exc
    options = EvalOptions(
        policy=policy,
        tenant=tenant,
        allowed_sources=tuple(sources) if sources else None,
        clearance=clearance,
        app=app_name,
        slots=names,
        slot_caps=per_slot,
        default_slot_caps=_cap_list(slot_caps, "--slot-caps"),
        resident_caps=_cap_list(resident_caps, "--resident-caps"),
        seed=seed,
        sessions=sessions,
        queries=queries,
        repeats=repeats,
        session_gap_minutes=session_gap,
        now=moment,
        current=current,
    )
    outputs = [out / "context-eval.json", out / "context-eval.md"] if out else []
    try:
        report = evaluate_snapshot(
            snapshot,
            options=options,
            conversations=conversations,
            usage=usage,
            state=state,
            outputs=[out, *outputs] if out else [],
        )
    except (SnapshotRefused, SnapshotChanged, UsageStoreError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    payload = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    markdown = render_markdown(report)
    if out:
        out.mkdir(parents=True, exist_ok=True)
        outputs[0].write_text(payload, encoding="utf-8")
        outputs[1].write_text(markdown, encoding="utf-8")
    typer.echo(payload if json_output else markdown, nl=False)


@eval_app.command("context-usage")
def eval_context_usage(
    vault: Annotated[
        Path, typer.Option("--vault", help="Vault root whose usage store to summarize (read-only)")
    ],
    days: Annotated[
        int, typer.Option("--days", min=1, max=90, help="Lookback window in days (1-90)")
    ] = 7,
    json_output: Annotated[bool, typer.Option("--json", help="Print the JSON summary")] = False,
) -> None:
    """Summarize v=2 context assembly metering and item use rate (read-only)."""

    from .usage import (
        SqliteUsageSink,
        UsageStoreError,
        UsageStoreSnapshotUnavailableError,
        projection_path,
    )

    store_path = projection_path(vault)
    if store_path.is_symlink():
        typer.echo(
            json.dumps(
                {"status": "unavailable", "reason": "snapshot_unavailable"}, ensure_ascii=False
            )
        )
        raise typer.Exit(code=3)
    if not store_path.exists():
        typer.echo(json.dumps({"exists": False}, ensure_ascii=False))
        raise typer.Exit(code=3)
    if not store_path.is_file():
        typer.echo(
            json.dumps(
                {"status": "unavailable", "reason": "snapshot_unavailable"}, ensure_ascii=False
            )
        )
        raise typer.Exit(code=3)
    _, runtime, _ = _cli_runtime(vault)
    item_visible = runtime.context_usage_item_visible()
    try:
        summary = SqliteUsageSink(store_path).summarize_context_usage(
            days=days, item_visible=item_visible, strict_readonly=True
        )
    except UsageStoreSnapshotUnavailableError:
        typer.echo(
            json.dumps(
                {"status": "unavailable", "reason": "snapshot_unavailable"}, ensure_ascii=False
            )
        )
        raise typer.Exit(code=3) from None
    except (UsageStoreError, OSError) as exc:
        raise typer.BadParameter("unreadable usage projection") from exc
    if summary.get("exists") is False:
        typer.echo(json.dumps({"exists": False}, ensure_ascii=False))
        raise typer.Exit(code=3)
    if json_output:
        typer.echo(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        rate = "n/a" if summary["use_rate"] is None else f"{summary['use_rate']:.4f}"
        typer.echo(
            f"days={summary['days']} returned={summary['returned_items']} "
            f"reported={summary['reported_items']} use_rate={rate} "
            f"closing_calls={summary['closing']['calls']}"
        )


def _wiki_clearance(raw: str | None) -> frozenset[str]:
    from .wiki import DEFAULT_CLEARANCE

    if raw is None:
        return DEFAULT_CLEARANCE
    if not clearance_is_valid(raw):
        raise typer.BadParameter("--clearance must list only public, shared, local-private")
    return parse_clearance(raw) or DEFAULT_CLEARANCE


_WIKI_ROOT = Annotated[Path, typer.Option("--root", "-r", help="memfw vault root")]
_WIKI_CLEARANCE = Annotated[
    str | None,
    typer.Option("--clearance", help="Levels a source may have (default public,shared)"),
]


@wiki_app.command("stage")
def wiki_stage(
    root: _WIKI_ROOT = Path("."),
    clearance: _WIKI_CLEARANCE = None,
    tenant: Annotated[str, typer.Option("--tenant")] = "",
) -> None:
    """Extract candidates from the memories and stage them (local-private never)."""
    from .wiki import WikiError, build_jobs, stage

    try:
        plan = build_jobs(root, clearance=_wiki_clearance(clearance), tenant=tenant)
        result = stage(root, plan.candidates)
    except (WikiError, MemfwError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(
        json.dumps(
            {**result, "withheld": plan.withheld, "skipped": plan.skipped},
            ensure_ascii=False,
            sort_keys=True,
        )
    )


@wiki_app.command("check")
def wiki_check(
    ids: Annotated[list[str] | None, typer.Argument(help="Entry ids (default: all staged)")] = None,
    root: _WIKI_ROOT = Path("."),
    clearance: _WIKI_CLEARANCE = None,
) -> None:
    """Verify staged entries against their source memories."""
    from .wiki import WikiError
    from .wiki import check as wiki_check_entries

    try:
        report = wiki_check_entries(root, ids or None, clearance=_wiki_clearance(clearance))
    except (WikiError, MemfwError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(json.dumps(report, ensure_ascii=False, sort_keys=True))


@wiki_app.command("approve")
def wiki_approve(
    ids: Annotated[list[str], typer.Argument(help="Checked entry ids")],
    root: _WIKI_ROOT = Path("."),
    clearance: _WIKI_CLEARANCE = None,
) -> None:
    """Approve checked entries (all or nothing) and rebuild the derived index."""
    from .wiki import WikiError
    from .wiki import approve as wiki_approve_entries

    try:
        approved = wiki_approve_entries(root, ids, clearance=_wiki_clearance(clearance))
    except (WikiError, MemfwError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(json.dumps({"approved": approved}, ensure_ascii=False, sort_keys=True))


@wiki_app.command("list")
def wiki_list(
    root: _WIKI_ROOT = Path("."),
    status: Annotated[str | None, typer.Option("--status")] = None,
) -> None:
    """List entries (ids, status, privacy, failures); never the text."""
    from .wiki import WikiStore

    entries = WikiStore(root).list(status)
    typer.echo(
        json.dumps(
            [
                {"id": e.id, "status": e.status, "privacy": e.privacy, "failures": list(e.failures)}
                for e in entries
            ],
            ensure_ascii=False,
        )
    )


@wiki_app.command("reindex")
def wiki_reindex(root: _WIKI_ROOT = Path(".")) -> None:
    """Delete and rebuild the derived wiki index from the approved Markdown entries."""
    from .wiki import WikiStore

    typer.echo(json.dumps({"indexed": WikiStore(root).rebuild_index()}, sort_keys=True))


@okf_app.command("export")
def okf_export(
    out: Annotated[Path, typer.Argument(help="Output directory for the OKF bundle")],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    force: Annotated[bool, typer.Option("--force")] = False,
    bundle_title: Annotated[str | None, typer.Option("--title")] = None,
    bundle_description: Annotated[str | None, typer.Option("--description")] = None,
    license_id: Annotated[
        str | None,
        typer.Option("--license", help="Optional license for public bundles (omit for private)"),
    ] = None,
    okf_version: Annotated[
        str,
        typer.Option("--okf-version", help="Target OKF version: 0.2 (default) or 0.3"),
    ] = "0.2",
    clearance: Annotated[
        str | None,
        typer.Option(
            "--clearance",
            help=(
                "Privacy levels to export, comma separated (public, shared, "
                "local-private). Unset exports every memory."
            ),
        ),
    ] = None,
    include_wiki: Annotated[
        bool,
        typer.Option(
            "--include-wiki",
            help="Also export approved wiki entries (public/shared only, bounded by --clearance)",
        ),
    ] = False,
) -> None:
    """Export the local vault as an OKF bundle (v0.2 or v0.3; derived, rebuildable)."""
    if not clearance_is_valid(clearance):
        raise typer.BadParameter("--clearance must list only public, shared, local-private")
    try:
        result = export_okf(
            root,
            out,
            force=force,
            bundle_title=bundle_title,
            bundle_description=bundle_description,
            license=license_id,
            okf_version=okf_version,
            clearance=clearance,
            include_wiki=include_wiki,
        )
    except ConfigFlagError as exc:
        _fail_config_error(exc)
    except (FileExistsError, ValueError, MemfwError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    payload: dict[str, Any] = {
        "bundle": str(result.bundle),
        "concepts": result.concepts,
        "valid": result.valid,
        "manifest": str(result.manifest),
        "warnings": result.warnings,
    }
    if okf_version == "0.3":
        payload["wikilinks"] = {
            "resolved": result.wikilinks_resolved,
            "unresolved": result.wikilinks_unresolved,
            "ambiguous": result.wikilinks_ambiguous,
        }
    typer.echo(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _privacy_setting(root: Path, key: str, level: str | None, current: str | None) -> None:
    """Show (``level`` None) or set one privacy key of ``vault.yaml`` (one config_change)."""

    repository = _repo(root)
    if level is None:
        config = _config(repository)
        typer.echo(json.dumps({key: current, "configured": key in config}, sort_keys=True))
        return
    try:
        value = privacy_value(level)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    config = _config(repository)
    config[key] = value
    try:
        repository.configure(config)
    except MemfwError as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(json.dumps({key: value, "configured": True}, sort_keys=True))


@privacy_app.command("audit")
def privacy_audit(
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Print the impact counts as JSON"),
    ] = False,
) -> None:
    """Count memories a remote clearance would lose under the unified privacy rule.

    Read-only. The JSON has one count per remote entrance and no ids, titles,
    bodies, or paths. The count is the same at every entrance: it compares the
    historical fail-open reading with the unified reading, not a live diff of
    exits that already hid a missing key.
    """

    del as_json
    from .core.privacy_audit import audit_report

    repository = _repo(root)
    try:
        repository.privacy_missing_unified()
    except ConfigFlagError as exc:
        _fail_config_error(exc)
    typer.echo(
        json.dumps(
            audit_report(repository.root, repository.legacy_privacy_default()),
            sort_keys=True,
        )
    )


@privacy_app.command("legacy-default")
def privacy_legacy_default(
    level: Annotated[
        str | None,
        typer.Argument(help="public, shared or local-private; omit to show the current value"),
    ] = None,
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
) -> None:
    """Show or set legacy_privacy_default: the level of memories with no privacy field.

    Unset, it is local-private. Setting it rewrites vault.yaml once and records
    one config_change event; memory files are not touched.
    """
    current = _repo(root).legacy_privacy_default() if level is None else None
    _privacy_setting(root, LEGACY_PRIVACY_KEY, level, current)


@privacy_app.command("new-default")
def privacy_new_default(
    level: Annotated[
        str | None,
        typer.Argument(help="public, shared or local-private; omit to show the current value"),
    ] = None,
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
) -> None:
    """Show or set new_privacy_default: the level stamped on new memories that set none.

    Unset (null), new memories carry no privacy field, as before MM0. Setting it
    rewrites vault.yaml once and records one config_change event.
    """
    current = _repo(root).new_privacy_default() if level is None else None
    _privacy_setting(root, NEW_PRIVACY_KEY, level, current)


@okf_app.command("validate")
def okf_validate(path: Annotated[Path, typer.Argument(help="OKF bundle directory")]) -> None:
    """Validate an OKF bundle: frontmatter, required type, index/log, manifest count."""
    result = validate_okf_bundle(path)
    typer.echo(
        json.dumps(
            {
                "valid": result.valid,
                "concept_count": result.concept_count,
                "errors": result.errors,
                "warnings": result.warnings,
                "type_counts": result.type_counts,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    if not result.valid:
        raise typer.Exit(code=1)


@okf_app.command("import")
def okf_import(
    bundle: Annotated[Path, typer.Argument(help="OKF bundle directory (untrusted input)")],
    root: Annotated[Path, typer.Option("--root", "-r")] = Path("."),
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run/--apply",
            help="Report only (default); --apply stages candidates under _candidates/remember/",
        ),
    ] = True,
    tenant: Annotated[str, typer.Option("--tenant")] = "",
    json_output: Annotated[
        bool, typer.Option("--json", help="Print the full report as JSON")
    ] = False,
) -> None:
    """Stage an OKF bundle's concepts as candidates (never the authoritative vault).

    The bundle is path-checked and validated first; an unsafe or invalid bundle
    is refused whole. Concepts whose body is already in the vault are skipped.
    Apply each staged candidate with ``memfw candidate-apply --apply``.
    """
    from .meta import MetaWriteGateHook
    from .okf.importer import OkfImportError, import_okf

    gate_hook = None
    gate_config_error: OkfImportError | None = None
    if not dry_run:
        try:
            gate_hook = MetaWriteGateHook(root)
        except ValueError as exc:
            gate_config_error = OkfImportError(
                "bundle refused: invalid write gate configuration", [str(exc)]
            )

    try:
        Repository(Path(root)).tombstone_check_enabled()
        if gate_config_error is not None:
            raise gate_config_error
        result = import_okf(
            bundle,
            root,
            dry_run=dry_run,
            tenant=tenant,
            write_gate_hook=gate_hook,
        )
    except ConfigFlagError as exc:
        _fail_config_error(exc)
    except OkfImportError as exc:
        if json_output:
            # Same shape and exit code as ``okf validate`` on an invalid bundle.
            payload = {
                "valid": False,
                "error": str(exc),
                "errors": exc.errors,
                "warnings": [],
                "authority": False,
            }
            typer.echo(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        else:
            typer.echo(f"error: {exc}", err=True)
            for line in exc.errors:
                typer.echo(f"  {line}", err=True)
        raise typer.Exit(code=1) from exc
    payload = result.as_dict()
    if json_output:
        typer.echo(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return
    mode = "dry run" if dry_run else "applied"
    typer.echo(f"okf import ({mode}): {payload['concept_count']} concepts, source {result.source}")
    for item in result.items:
        detail = item.reason or item.proposal_id or ""
        typer.echo(f"  {item.status:<15} {item.concept}  {detail}")
    counts = ", ".join(f"{key}={value}" for key, value in result.counts.items())
    typer.echo(f"counts: {counts or 'none'}")
    for warning in result.warnings:
        typer.echo(f"warning: {warning}")


@okf_app.command("lint")
def okf_lint(
    paths: Annotated[
        list[Path], typer.Argument(help="OKF bundle directory or one or more concept files")
    ],
    bundle_root: Annotated[
        Path | None,
        typer.Option("--bundle-root", help="Optional bundle root for relative IDs & ignore list"),
    ] = None,
) -> None:
    """Lint an OKF v0.3 bundle or file list against okf-profile-v1 (JSON output, exit 0/1/2)."""
    from .okf.lint import OkfLintInputError, lint_okf

    target: Path | list[Path] = paths[0] if len(paths) == 1 else paths
    try:
        result = lint_okf(target, bundle_root=bundle_root)
    except OkfLintInputError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(json.dumps(result.as_dict(), ensure_ascii=False, sort_keys=True))
    if not result.ok:
        raise typer.Exit(code=1)


@okf_app.command("normalize")
def okf_normalize(
    source: Annotated[Path, typer.Argument(help="Source concept file or bundle directory")],
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Distinct output directory (never overwrites source)"),
    ] = None,
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help="Write normalized copies + reversible unified diff to --out or a new sibling dir",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Compute normalized diff without writing any files"),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit structured JSON summary"),
    ] = False,
) -> None:
    """Normalize concept frontmatter to okf-profile-v1; never overwrites originals."""
    from .okf.normalize import normalize_okf

    effective_dry_run = dry_run or (out is None and not apply)
    try:
        result = normalize_okf(source, output=out, dry_run=effective_dry_run)
    except (ValueError, OSError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if json_output:
        typer.echo(json.dumps(result.as_dict(), ensure_ascii=False, sort_keys=True))
    else:
        if result.unified_diff:
            typer.echo(result.unified_diff, nl=False)
        for warning in result.warnings:
            typer.echo(f"warning: {warning}", err=True)
        for err in result.errors:
            typer.echo(f"error: {err}", err=True)
    if not result.ok:
        raise typer.Exit(code=1)


def _fail_config_error(exc: ConfigFlagError) -> NoReturn:
    """Emit the single-line config_error contract and exit 2 without writing."""

    typer.echo(f"error: {exc}", err=True)
    raise typer.Exit(code=2) from exc


def _projection_fail(exc: Exception) -> None:
    """One stderr line and exit 2: projection callers must fail closed."""

    from .runtime.recall_adapters import RecallAdapterError, public_config_token

    if isinstance(exc, RecallAdapterError):
        # Load-time codes share config_error. Other adapter diagnostics,
        # such as an illegal recall.fts.term_fallback, keep their message.
        message = public_config_token(exc) or " ".join(str(exc).split())
    else:
        message = " ".join(str(exc).split())
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(code=2)


@projection_app.command("export")
def projection_export(
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault (read only)")],
    out: Annotated[Path, typer.Option("--out", help="Directory that receives the generation")],
    policy: Annotated[
        Path | None, typer.Option("--policy", help="Projection policy JSON (default: v1)")
    ] = None,
    policy_version: Annotated[
        int | None, typer.Option("--policy-version", help="Override: 1, or 2 (adds R3 fields)")
    ] = None,
    lifecycle_source: Annotated[
        Path | None, typer.Option("--lifecycle-source", help="memory-meta-index.json")
    ] = None,
    previous: Annotated[
        Path | None, typer.Option("--previous", help="Previous generation dir or manifest")
    ] = None,
    skip_privacy: Annotated[
        str | None,
        typer.Option(
            "--skip-privacy",
            help="Comma list of privacy classes not to project, e.g. unknown,local-private",
        ),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="One JSON line (the default)")] = True,
) -> None:
    """Write a new projection generation (files + manifest); the vault is only read."""
    del as_json
    try:
        result = export_projection(
            root,
            out,
            policy=load_policy(
                policy,
                version=policy_version,
                skip_privacy=(
                    [item.strip() for item in skip_privacy.split(",") if item.strip()]
                    if skip_privacy is not None
                    else None
                ),
            ),
            lifecycle_source=lifecycle_source,
            previous=previous,
            now=invocation.injected_now(),
        )
    except (ConfigFlagError, MemfwError, OSError) as exc:
        _projection_fail(exc)
        return
    typer.echo(json.dumps(result, ensure_ascii=False))


@app.command("resolve")
def resolve_command(
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault (read only)")],
    ids_stdin: Annotated[
        bool, typer.Option("--ids-stdin", help="Read ids or memories/<id>.md hits from stdin")
    ] = False,
    lifecycle_source: Annotated[
        Path | None, typer.Option("--lifecycle-source", help="memory-meta-index.json")
    ] = None,
    policy: Annotated[Path | None, typer.Option("--policy")] = None,
    policy_version: Annotated[int | None, typer.Option("--policy-version")] = None,
    max_lines: Annotated[int, typer.Option("--max-lines", help="Body lines; 0 = no body")] = 200,
    as_json: Annotated[bool, typer.Option("--json", help="One JSON line (the default)")] = True,
) -> None:
    """Batch read-only lookup of recall hits: authoritative lifecycle/validity/privacy."""
    del as_json
    if not ids_stdin:
        _projection_fail(ProjectionError("--ids-stdin is required (ids never go in argv)"))
        return
    try:
        hits = read_hits(typer.get_text_stream("stdin"))
        payload = resolve_hits(
            root,
            hits,
            lifecycle_source=lifecycle_source,
            policy=load_policy(policy, version=policy_version),
            max_lines=max_lines,
        )
    except (ConfigFlagError, MemfwError, OSError) as exc:
        _projection_fail(exc)
        return
    typer.echo(json.dumps(payload, ensure_ascii=False))


def _share_rules(repository: Repository) -> SharePolicy:
    config = repository.read_config() if repository.config_path.exists() else {}
    try:
        return SharePolicy.from_config(config)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


@corroboration_app.command("rebuild")
def corroboration_rebuild(
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault (read only)")] = Path("."),
) -> None:
    """Rebuild the corroboration projection (kept outside the vault; the vault is only read)."""
    repository = _repo(root)
    try:
        counts = rebuild_corroboration(repository, _share_rules(repository))
    except (MemfwError, CorroborationError, OSError) as exc:
        _projection_fail(exc)
        return
    payload: dict[str, Any] = {"path": str(projection_path(repository.root)), **counts}
    legacy = legacy_path(repository.root)
    if legacy.is_file() or legacy.is_symlink():
        payload["legacy_file"] = legacy.name
    typer.echo(json.dumps(payload, ensure_ascii=False))
    if "legacy_file" in payload:
        typer.echo(
            f"note: {payload['legacy_file']} at the vault root is from an earlier release and is"
            " no longer used; you may delete it (memfw will not).",
            err=True,
        )


@project_app.command("obsidian")
def project_obsidian(
    out: Annotated[Path, typer.Option("--out", help="Board directory (outside the vault)")],
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault (read only)")] = Path("."),
    clearance: Annotated[
        str | None,
        typer.Option(
            "--clearance",
            help="Comma list of public, shared, local-private (default: public,shared)",
        ),
    ] = None,
    tenant: Annotated[
        str, typer.Option("--tenant", help='The one tenant to project (default: "")')
    ] = "",
) -> None:
    """Write a read-only Obsidian board (pages, links, Bases views); the vault is only read."""
    try:
        projector = ObsidianProjector(clearance=clearance, tenant=tenant)
        corroboration_path = projection_path(root.expanduser())
        if corroboration_path.is_file():
            repository = _repo(root)
            rules = _share_rules(repository)
            identity = vault_identity(repository)
            try:
                check_corroboration(corroboration_path, identity)
            except OtherVaultError as exc:
                # Like a missing projection: the board is built without counts.
                typer.echo(f"warning: {exc}; corroboration counts left out", err=True)
            else:

                def lookup(ids: Any) -> dict[str, int]:
                    answer = corroboration_for(
                        ids,
                        caller_app=OPERATOR,
                        rules=rules,
                        path=corroboration_path,
                        identity=identity,
                    )
                    return {key: value.count for key, value in answer.items()}

                projector.corroboration = lookup
        result = projector.build(root, out)
    except (MemfwError, CorroborationError, OSError, ValueError) as exc:
        _projection_fail(exc)
        return
    for name in result.edited:
        typer.echo(f"warning: hand-edited generated file overwritten: {name}", err=True)
    typer.echo(json.dumps(result.as_dict(), ensure_ascii=False))


@corroboration_app.command("show")
def corroboration_show(
    memory_id: Annotated[str, typer.Argument(help="Memory id")],
    as_app: Annotated[
        str, typer.Option("--as-app", help="Caller app; output is trimmed to what it may read")
    ] = OPERATOR,
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault (read only)")] = Path("."),
) -> None:
    """Corroboration of one memory as seen by --as-app (ids, names and counts only)."""
    repository = _repo(root)
    try:
        answer = corroboration_for(
            [memory_id],
            caller_app=as_app,
            rules=_share_rules(repository),
            path=projection_path(repository.root),
            identity=vault_identity(repository),
        )
    except (MemfwError, CorroborationError, OSError) as exc:
        _projection_fail(exc)
        return
    payload = {"id": memory_id, "corroboration": answer[memory_id].as_dict()}
    typer.echo(json.dumps(payload, ensure_ascii=False))
    if not projection_path(repository.root).is_file():
        typer.echo("note: projection missing: run `memfw corroboration rebuild`", err=True)


@corroboration_app.command("queue")
def corroboration_queue(
    as_app: Annotated[
        str,
        typer.Option("--as-app", help="Caller app; corroboration is trimmed to what it may read"),
    ] = OPERATOR,
    tenant: Annotated[str, typer.Option("--tenant", help="Tenant of the questions")] = "",
    policy: Annotated[
        str,
        typer.Option(
            "--policy",
            help="strict (default: drops private, rejected, archived) or compat_fts",
        ),
    ] = "strict",
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault (read only)")] = Path("."),
) -> None:
    """Open-question review queue: questions whose conflicts are corroborated come first.

    Order: more corroborated conflicts (>= 2 distinct visible apps), then more
    support, then older, then id. Without the projection the order is oldest
    first and ``corroboration.degraded`` says why. ``--policy strict`` (the
    default) lists, and counts support from, only memories the strict recall
    policy keeps. Never writes the vault.
    """
    from .runtime import build_runtime

    repository = _repo(root)
    runtime = build_runtime(repository.root, tenant=tenant)
    try:
        payload = runtime.open_question_queue(
            repository, app=as_app, policy_name=policy, allow_operator=True
        )
    except (MemfwError, OSError, ValueError) as exc:
        _projection_fail(exc)
        return
    typer.echo(json.dumps(payload, ensure_ascii=False))


# --- graph: K3 edge projection, K4 path patterns -------------------------------


@graph_app.command("rebuild")
def graph_rebuild(
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault (read only)")] = Path("."),
) -> None:
    """Rebuild the typed-edge projection (kept outside the vault; the vault is only read)."""
    from .runtime.graph import rebuild_edge_projection

    repository = _repo(root)
    try:
        payload = rebuild_edge_projection(repository)
    except (MemfwError, OSError, ValueError) as exc:
        _projection_fail(exc)
        return
    typer.echo(json.dumps(payload, ensure_ascii=False))
    if "legacy_file" in payload:
        typer.echo(
            f"note: {payload['legacy_file']} at the vault root is from an earlier build and is"
            " no longer used; you may delete it (memfw will not).",
            err=True,
        )


@graph_app.command("match")
def graph_match_command(
    start: Annotated[
        str, typer.Option("--from", help="Start node: a memory id, concept oid or concept label")
    ],
    path: Annotated[
        str,
        typer.Option(
            "--path",
            help="Steps: NAME> forward, <NAME backward, NAME*M..N> M to N hops (at most 4 hops)",
        ),
    ],
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault (read only)")] = Path("."),
    limit: Annotated[int, typer.Option("--limit", help="Paths returned (1..100)")] = 20,
    fanout: Annotated[
        int, typer.Option("--fanout", help="Neighbours expanded per node and step (1..200)")
    ] = 50,
    acyclic: Annotated[
        bool, typer.Option("--acyclic", help="Never visit a node twice on one path")
    ] = False,
    tenant: Annotated[
        str, typer.Option("--tenant", help='The one tenant to read (default: "")')
    ] = "",
    clearance: Annotated[
        str | None,
        typer.Option(
            "--clearance",
            help="Comma list of public, shared, local-private (default: public,shared)",
        ),
    ] = None,
    source: Annotated[
        list[str] | None,
        typer.Option("--source", help="Only memories from this source (repeatable)"),
    ] = None,
) -> None:
    """Paths from one node along a bounded typed-edge pattern, filtered like every exit."""
    from .runtime.graph import graph_match

    levels: list[str] | None = None
    if clearance is not None:
        if not clearance.strip() or not clearance_is_valid(clearance):
            raise typer.BadParameter("--clearance must list only public, shared, local-private")
        levels = [token.strip().lower() for token in clearance.split(",") if token.strip()]
    repository = _repo(root)
    try:
        payload = graph_match(
            repository,
            start=start,
            path=path,
            tenant=tenant,
            clearance=levels,
            allowed_sources=tuple(source or ()),
            limit=limit,
            fanout=fanout,
            acyclic=acyclic,
        )
    except (MemfwError, OSError, ValueError) as exc:
        _projection_fail(exc)
        return
    typer.echo(json.dumps(payload, ensure_ascii=False))


@graph_app.command("health")
def graph_health_command(
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON output (default)")] = True,
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault (read only)")] = Path("."),
    related_db: Annotated[
        Path,
        typer.Option("--related-db", help="related projection SQLite file (read only)"),
    ] = Path(".memfw-related.sqlite"),
    top: Annotated[
        int,
        typer.Option("--top", min=1, max=100, help="top-N hub memories by in-degree"),
    ] = 10,
) -> None:
    """Read-only health report of the memory graph across related and typed-edge projections."""
    from .graph_health.projections import run_graph_health
    from .runtime.settings import resolve_caller_scope

    del as_json
    try:
        try:
            repository = _repo(root)
        except RuntimeError:
            # pathlib raises RuntimeError for symlink loops on Python 3.11 and 3.12.
            raise ValueError("vault path resolution failed") from None
        scope = resolve_caller_scope()
        exit_code, payload = run_graph_health(
            repository,
            tenant=scope.tenant,
            clearance=scope.clearance,
            allowed_sources=scope.allowed_sources,
            related_db=related_db,
            top=top,
        )
    except (
        typer.BadParameter,
        MemfwError,
        OSError,
        ValueError,
        TypeError,
        OverflowError,
        RecursionError,
    ):
        typer.echo("error: graph_health_failed", err=True)
        raise typer.Exit(code=2) from None
    typer.echo(json.dumps(payload, ensure_ascii=False))
    if exit_code != 0:
        raise typer.Exit(code=exit_code)


# --- knowledge links and cards: explicit read-only entries ---------------------


def _knowledge_clearance(value: str | None) -> list[str] | None:
    if value is None:
        return None
    if not value.strip() or not clearance_is_valid(value):
        raise typer.BadParameter("--clearance must list only public, shared, local-private")
    return [token.strip().lower() for token in value.split(",") if token.strip()]


@graph_app.command("cited-by")
def graph_cited_by_command(
    kh_ref: Annotated[str, typer.Argument(help="Exact kh:path or kh:path#heading note ref")],
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault (read only)")] = Path("."),
    limit: Annotated[int, typer.Option("--limit", help="Memories returned (1..100)")] = 20,
    tenant: Annotated[str, typer.Option("--tenant")] = "",
    clearance: Annotated[str | None, typer.Option("--clearance")] = None,
    source: Annotated[
        list[str] | None,
        typer.Option("--source", help="Only memories from this source (repeatable)"),
    ] = None,
) -> None:
    """Memories citing exactly one note ref; document refs do not aggregate sections."""
    from .runtime.graph import memory_cited_by

    try:
        payload = memory_cited_by(
            _repo(root),
            kh_ref,
            tenant=tenant,
            clearance=_knowledge_clearance(clearance),
            allowed_sources=tuple(source or ()),
            limit=limit,
        )
    except (MemfwError, OSError, ValueError) as exc:
        _projection_fail(exc)
        return
    typer.echo(json.dumps(payload, ensure_ascii=False))


@app.command("lint")
def lint_command(
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault (read only)")] = Path("."),
) -> None:
    """Report malformed or missing kh: targets without fsck, writes or index rebuilds."""
    from .runtime.recall_wiring import lint_knowledge_links

    try:
        issues = lint_knowledge_links(_repo(root))
    except (MemfwError, OSError, ValueError) as exc:
        _projection_fail(exc)
        return
    typer.echo(json.dumps({"issues": issues}, ensure_ascii=False))


def _card_scope(
    root: Path,
    tenant: str,
    clearance: str | None,
    source: list[str] | None,
) -> tuple[Repository, dict[str, Any]]:
    from .ports.privacy import REMOTE_CLEARANCE

    levels = _knowledge_clearance(clearance)
    return _repo(root), {
        "tenant": tenant,
        "clearance": REMOTE_CLEARANCE if levels is None else frozenset(levels),
        "allowed_sources": tuple(source or ()),
    }


@app.command("card-search")
def card_search_command(
    query: Annotated[str, typer.Argument()],
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault (read only)")] = Path("."),
    limit: Annotated[int, typer.Option("--limit", min=1, max=100)] = 20,
    tenant: Annotated[str, typer.Option("--tenant")] = "",
    clearance: Annotated[str | None, typer.Option("--clearance")] = None,
    source: Annotated[list[str] | None, typer.Option("--source")] = None,
) -> None:
    """Search the independent card lane; never changes memory ranking or access state."""
    from .runtime.cards import search_cards

    try:
        repository, scope = _card_scope(root, tenant, clearance, source)
        cards = search_cards(repository, query, limit=limit, **scope)
    except (MemfwError, OSError, ValueError) as exc:
        _projection_fail(exc)
        return
    typer.echo(json.dumps({"cards": cards}, ensure_ascii=False))


@app.command("card-read")
def card_read_command(
    card_id: Annotated[str, typer.Argument()],
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault (read only)")] = Path("."),
    tenant: Annotated[str, typer.Option("--tenant")] = "",
    clearance: Annotated[str | None, typer.Option("--clearance")] = None,
    source: Annotated[list[str] | None, typer.Option("--source")] = None,
) -> None:
    """Read one card through the shared source-visibility resolver."""
    from .runtime.cards import card_read

    try:
        repository, scope = _card_scope(root, tenant, clearance, source)
        payload = card_read(repository, card_id, **scope)
    except (MemfwError, OSError, ValueError) as exc:
        _projection_fail(exc)
        return
    typer.echo(json.dumps(payload, ensure_ascii=False))


def _cli_runtime(root: Path) -> tuple[Repository, Runtime, str | None]:
    """Open the vault and build a read-only ``Runtime`` from environment settings."""
    from .runtime import build_runtime, resolve_settings

    repository = _repo(root)
    settings = resolve_settings()
    runtime = build_runtime(
        repository.root,
        tenant=settings.tenant,
        allowed_sources=settings.allowed_sources,
        embedder=settings.embedder,
        entity_enabled=settings.entity_enabled,
        usage_signal=settings.usage_signal,
        record_access=False,
        clearance=settings.clearance,
        embedding_allow_remote=settings.embedding_allow_remote,
        fts_term_fallback=settings.fts_term_fallback,
        cjk_short_scoring=settings.cjk_short_scoring,
        cjk_short_scoring_max_sections=settings.cjk_short_scoring_max_sections,
    )
    return repository, runtime, (settings.app or None)


def _validate_cli_scope(scope: str) -> str:
    """Validate ``--scope`` strictly for ``search`` and ``recall``."""
    from .ports.searchable import InvalidScopeError, validate_searchable_scope

    try:
        return validate_searchable_scope(scope, allow_empty=True)
    except InvalidScopeError as exc:
        _projection_fail(exc)
        raise


def _echo_search_results(payload: dict[str, Any]) -> None:
    for row in payload.get("results") or ():
        kind = f" [{row['kind']}]" if row.get("kind") else ""
        ident = row.get("id") or row.get("source", "")
        typer.echo(f"{ident}{kind}\t{row.get('title', '')}")
    events = payload.get("events")
    if events:
        typer.echo("events:")
        for row in events:
            typer.echo(f"  {row['id']}\t{row.get('title', '')}")


def _echo_recall_response(runtime: Runtime, payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(payload, ensure_ascii=False))
    else:
        _echo_search_results(payload)
    runtime.finish_recall_shadow(
        sys.stdout.flush,
        warn=lambda message: typer.echo(message, err=True),
    )


@app.command("search")
def search_command(
    query: Annotated[str, typer.Argument(help="Search query")],
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault root")] = Path("."),
    limit: Annotated[int, typer.Option("--limit", "-n", help="Maximum results")] = 10,
    mode: Annotated[
        str, typer.Option("--mode", help="fts, hybrid, vector, multihop, or two_stage")
    ] = "fts",
    scope: Annotated[
        str, typer.Option("--scope", help="Search scope: memories, events, or all")
    ] = "memories",
    include_change_events: Annotated[
        bool,
        typer.Option(
            "--include-change-events",
            help="Include change events alongside memories when scope is memories",
        ),
    ] = False,
    intent: Annotated[
        str | None, typer.Option("--intent", help="Optional query intent (e.g. progress)")
    ] = None,
    source: Annotated[str, typer.Option("--source", help="Filter by source")] = "",
    include_history: Annotated[
        bool, typer.Option("--include-history", help="Include superseded/expired records")
    ] = False,
    as_of: Annotated[
        str | None, typer.Option("--as-of", help="ISO-8601 point-in-time filter")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON output")] = False,
) -> None:
    """Search the vault (read-only; excludes change events by default)."""
    from .index.readonly import ServiceError
    from .ports.searchable import InvalidScopeError

    validated_scope = _validate_cli_scope(scope)
    try:
        repository, runtime, caller_app = _cli_runtime(root)
        runtime.defer_recall_shadow = True
        payload = runtime.search(
            query,
            limit,
            mode=mode,
            source=source,
            include_history=include_history,
            as_of=as_of,
            search_scope=validated_scope,
            include_change_events=include_change_events,
            intent=intent,
            app=caller_app,
        )
    except (InvalidScopeError, MemfwError, OSError, ServiceError, ValueError) as exc:
        _projection_fail(exc)
        return
    _echo_recall_response(runtime, payload, as_json)


@app.command("recall")
def recall_command(
    query: Annotated[str, typer.Argument(help="Recall query")],
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault root")] = Path("."),
    limit: Annotated[int, typer.Option("--limit", "-n", help="Maximum results")] = 10,
    scope: Annotated[
        str, typer.Option("--scope", help="Search scope: memories, events, or all")
    ] = "memories",
    intent: Annotated[
        str | None, typer.Option("--intent", help="Optional query intent (e.g. progress)")
    ] = None,
    policy: Annotated[
        str, typer.Option("--policy", help="Filter policy: compat_fts or strict")
    ] = "compat_fts",
    source: Annotated[str, typer.Option("--source", help="Filter by source")] = "",
    include_history: Annotated[
        bool, typer.Option("--include-history", help="Include superseded/expired records")
    ] = False,
    as_of: Annotated[
        str | None, typer.Option("--as-of", help="ISO-8601 point-in-time filter")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON output")] = False,
) -> None:
    """Two-stage recall over memories and change events (read-only)."""
    from .index.readonly import ServiceError
    from .ports.searchable import InvalidScopeError

    validated_scope = _validate_cli_scope(scope)
    try:
        repository, runtime, caller_app = _cli_runtime(root)
        runtime.defer_recall_shadow = True
        payload = runtime.recall_query(
            query,
            limit=limit,
            scope=validated_scope,
            intent=intent,
            policy=policy,
            source=source,
            include_history=include_history,
            as_of=as_of,
            app=caller_app,
        )
    except (InvalidScopeError, MemfwError, OSError, ServiceError, ValueError) as exc:
        _projection_fail(exc)
        return
    _echo_recall_response(runtime, payload, as_json)


def _status_argument_error(code: str) -> NoReturn:
    typer.echo(f"error: {code}", err=True)
    raise typer.Exit(2)


#: Options that only exist for ``status --full``. Their presence (or
#: ``--full`` itself) selects the overview's one-line error contract; without
#: them a usage error keeps the v0.8.0 Click rendering byte for byte.
_STATUS_FULL_OPTIONS = ("--full", "--probe", "--watch", "--deadline-ms", "--runs")
_STATUS_NUMERIC_OPTIONS = {
    "--deadline-ms": "invalid_deadline_ms",
    "--runs": "invalid_runs",
    "--watch": "invalid_watch",
}


def _is_status_full_token(token: str) -> bool:
    return any(token == name or token.startswith(f"{name}=") for name in _STATUS_FULL_OPTIONS)


class _StatusCommand(TyperCommand):
    def parse_args(self, ctx: _StatusParseContext, args: list[str]) -> list[str]:
        # A bare --watch takes the default interval. Typer's valued options
        # normally require a token even when the option itself is optional.
        values = {"--root", "-r", "--deadline-ms", "--runs"}
        args = args.copy()
        full_contract = False
        index = 0
        while index < len(args):
            token = args[index]
            if token == "--":
                break
            if _is_status_full_token(token):
                full_contract = True
            option, has_value, value = token.partition("=")
            if option in _STATUS_NUMERIC_OPTIONS and has_value:
                _check_status_number(option, value)
            if token in values:
                if token in _STATUS_NUMERIC_OPTIONS and index + 1 < len(args):
                    _check_status_number(token, args[index + 1])
                index += 2
                continue
            if token == "--watch":
                following = args[index + 1] if index + 1 < len(args) else None
                if following is None or following.startswith(("--", "-r")) or following == "-h":
                    args[index] = "--watch=30"
                else:
                    _check_status_number(token, following)
                    index += 1
            index += 1
        try:
            return super().parse_args(ctx, args)
        except UsageError as exc:
            if not full_contract:
                # Not an overview invocation: Click renders it as in v0.8.0,
                # whose "Possible options" hint could not name overview-only
                # options. Click keeps its three closest long options, so the
                # hint is recomputed over the long options without them
                # (filtering Click's three would drop ``--help`` for ``--po``).
                option_name = getattr(exc, "option_name", None)
                if isinstance(option_name, str) and getattr(exc, "possibilities", None):
                    exc.possibilities = difflib.get_close_matches(  # type: ignore[attr-defined]
                        option_name, _status_v080_long_options(self.get_params(ctx))
                    )
                raise
            name = exc.param.name if isinstance(exc, typer.BadParameter) and exc.param else None
            codes = {
                "deadline_ms": "invalid_deadline_ms",
                "runs": "invalid_runs",
                "watch": "invalid_watch",
            }
            code = codes.get(name or "", "invalid_status_arguments")
            _status_argument_error(code)


def _status_v080_long_options(params: list[Any]) -> list[str]:
    """Long option names Click would match, minus the overview-only ones."""

    names: list[str] = []
    for param in params:
        if getattr(param, "param_type_name", None) != "option":
            continue
        for name in (*param.opts, *param.secondary_opts):
            # Click's parser: a one-character prefix with a one-character
            # name is a short option; everything else is long.
            prefix = name[:2] if name[1:2] == name[:1] else name[:1]
            if (len(prefix) == 1 and len(name) - len(prefix) == 1) or name in _STATUS_FULL_OPTIONS:
                continue
            names.append(name)
    return names


def _check_status_number(option: str, value: str) -> None:
    # ``int()`` would also take "1_000", full-width digits and padding.
    if not (value.isascii() and value.isdigit()):
        _status_argument_error(_STATUS_NUMERIC_OPTIONS[option])


@app.command("status", cls=_StatusCommand)
def status_command(
    ctx: typer.Context,
    root: Annotated[Path, typer.Option("--root", "-r", help="memfw vault root")] = Path("."),
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON output")] = False,
    full: Annotated[
        bool, typer.Option("--full", help="Collect a read-only status overview")
    ] = False,
    probe: Annotated[bool, typer.Option("--probe", help="Probe recall health with --full")] = False,
    deadline_ms: Annotated[
        int | None, typer.Option("--deadline-ms", min=1, max=60_000, help="Budget in ms (5000)")
    ] = None,
    runs: Annotated[
        int | None, typer.Option("--runs", min=1, max=100, help="Recent worker runs (20)")
    ] = None,
    watch: Annotated[
        int | None, typer.Option("--watch", min=5, help="Refresh every N seconds (default 30)")
    ] = None,
) -> None:
    """Report visible memory and change-event counts and log status."""
    if (now_error := ctx.meta.get("status_now_error")) is not None:
        if full:
            _status_argument_error("invalid_now")
        raise now_error
    if not full and (probe or deadline_ms is not None or runs is not None or watch is not None):
        _status_argument_error("requires_full")
    if full:
        signals = None
        if watch is not None:
            # Take SIGINT/SIGTERM before the overview modules are imported, so
            # a signal at any point from here on ends the watch with exit 0.
            from .runtime.status_overview_watch import WatchSignals

            signals = WatchSignals()
            signals.install()
            signals.hold_for_tests()
        try:
            from .runtime.status_overview import ProbeGuard, collect_overview

            # One guard per watch loop: a frame never starts a probe while the
            # previous frame's probe is still running.
            guarded = {"probe_guard": ProbeGuard()} if watch is not None and probe else {}

            def draw() -> int:
                overview, code = collect_overview(
                    root,
                    probe=probe,
                    deadline_ms=deadline_ms or 5_000,
                    runs=runs or 20,
                    now=invocation.injected_now(),
                    **guarded,
                )
                if as_json:
                    separators = (",", ":") if watch is not None else None
                    typer.echo(json.dumps(overview, ensure_ascii=False, separators=separators))
                else:
                    from .runtime.status_overview_view import render_overview

                    stream = typer.get_text_stream("stdout")
                    custom_root = os.path.realpath(os.path.expanduser(root)) != os.path.realpath(
                        os.getcwd()
                    )
                    render_overview(
                        overview,
                        stream=stream,
                        custom_root=custom_root,
                        watch=watch is not None,
                    )
                    stream.flush()
                return code

            if watch is not None and signals is not None:
                from .runtime.status_overview_watch import watch_overview

                watch_overview(watch, draw, signals)
            elif code := draw():
                raise typer.Exit(code)
        finally:
            if signals is not None:
                signals.restore()
        return
    repository, runtime, _caller_app = _cli_runtime(root)
    try:
        payload = runtime.status(repository)
    except (MemfwError, OSError, ValueError) as exc:
        _projection_fail(exc)
        return
    if as_json:
        typer.echo(json.dumps(payload, ensure_ascii=False))
        return
    typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))


# --- grouped top-level help ----------------------------------------------------

PANEL_DAILY = "Daily"
PANEL_APPROVAL = "Approval"
PANEL_OPS = "Ops"
PANEL_EXPORT = "Export"

#: The ``memfw --help`` panel of every top-level command and group. Help layout
#: only: names, options and behaviour are unchanged. A new top-level command
#: must be added here (``tests/test_cli_tidy.py`` checks that none is missing).
HELP_PANELS: dict[str, str] = {
    # Day-to-day reading and writing of memories.
    "init": PANEL_DAILY,
    "add": PANEL_DAILY,
    "list": PANEL_DAILY,
    "show": PANEL_DAILY,
    "search": PANEL_DAILY,
    "recall": PANEL_DAILY,
    "update": PANEL_DAILY,
    "delete": PANEL_DAILY,
    "rollback": PANEL_DAILY,
    "supersede": PANEL_DAILY,
    "layer-set": PANEL_DAILY,
    "layer": PANEL_DAILY,
    "stats": PANEL_DAILY,
    "concepts": PANEL_DAILY,
    "graph": PANEL_DAILY,
    "memory-related": PANEL_DAILY,
    "handoff": PANEL_DAILY,
    "notes": PANEL_DAILY,
    "attach": PANEL_DAILY,
    "code": PANEL_DAILY,
    "card-search": PANEL_DAILY,
    "card-read": PANEL_DAILY,
    # Human decisions: proposals, staged candidates, dream questions.
    "record-proposal": PANEL_APPROVAL,
    "approve-proposal": PANEL_APPROVAL,
    "review": PANEL_APPROVAL,
    "candidates": PANEL_APPROVAL,
    "candidate-apply": PANEL_APPROVAL,
    "candidates-expire": PANEL_APPROVAL,
    "candidates-review": PANEL_APPROVAL,
    "capture": PANEL_APPROVAL,
    "consolidate": PANEL_APPROVAL,
    "dream": PANEL_APPROVAL,
    "experience": PANEL_APPROVAL,
    "corroboration": PANEL_APPROVAL,
    # Vault health, indexes, budgets, tiers, stores and settings.
    "status": PANEL_OPS,
    "fsck": PANEL_OPS,
    "lint": PANEL_OPS,
    "recover": PANEL_OPS,
    "index": PANEL_OPS,
    "catalog": PANEL_OPS,
    "hook": PANEL_OPS,
    "log": PANEL_OPS,
    "budget": PANEL_OPS,
    "forget": PANEL_OPS,
    "tiers": PANEL_OPS,
    "tier": PANEL_OPS,
    "cold-archive": PANEL_OPS,
    "cold-restore": PANEL_OPS,
    "memory-related-build": PANEL_OPS,
    "history": PANEL_OPS,
    "conversations": PANEL_OPS,
    "working": PANEL_OPS,
    "privacy": PANEL_OPS,
    "eval": PANEL_OPS,
    # Read-only exits to other tools.
    "okf": PANEL_EXPORT,
    "wiki": PANEL_APPROVAL,
    "projection": PANEL_EXPORT,
    "project": PANEL_EXPORT,
    "resolve": PANEL_EXPORT,
}


def _assign_help_panels() -> None:
    for command in app.registered_commands:
        name = command.name or typer.main.get_command_name(command.callback.__name__)  # type: ignore[union-attr]
        command.rich_help_panel = HELP_PANELS.get(name)
    for group in app.registered_groups:
        group.rich_help_panel = HELP_PANELS.get(str(group.name))


_assign_help_panels()
