"""``memfw conversations``: read the shared store, run the worker, print the schedule.

Every read command prints redacted text only, labelled as data, and obeys the
same per-app policy as the MCP tools (the caller is ``operator`` unless
``--as-app`` names an app). Nothing here writes to the store except
``worker`` (through the store's own ingest) and ``reredact --apply``
(:mod:`memfw.history.reredact`).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from ..core import invocation
from ..core.errors import MemfwError
from ..ports.privacy import config_flag
from .adapter import checked_location, store_path
from .backends import PROMPT_VERSION, backend_status, expect_backend, gated_loader
from .policy import OPERATOR, SharePolicy
from .schedule import DEFAULT_INTERVAL, default_log_dir, render
from .service import open_share, open_worker, read_config
from .share import render_markdown, render_working_graph_markdown
from .store import ConversationError
from .worker import LOCK_NAME, WorkState, backend_in_use, run_lock, state_path

app = typer.Typer(
    help="Shared, redacted conversation store: read, process, schedule", no_args_is_help=True
)

RootOption = Annotated[
    Path | None,
    typer.Option("--root", "-r", envvar="MEMFW_ROOT", help="memfw vault root (vault.yaml)"),
]
StoreOption = Annotated[
    Path | None, typer.Option("--store", help="Conversation store path (default from vault.yaml)")
]
AsAppOption = Annotated[
    str, typer.Option("--as-app", help="Read as this app (its visibility rules apply)")
]
AppOption = Annotated[str | None, typer.Option("--app", help="Only this app (claude, codex ...)")]
ArchiveStateOption = Annotated[
    bool,
    typer.Option("--with-archive-state", help="Add archived: true/false (settled ingest)"),
]
ArchivedOnlyOption = Annotated[
    bool, typer.Option("--archived-only", help="Only sessions archived by settled ingest")
]


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False)


def _fail(exc: Exception) -> typer.Exit:
    typer.echo(f"error: {str(exc)[:300]}", err=True)
    return typer.Exit(2)


@app.command("search")
def search(
    query: str,
    root: RootOption = None,
    store: StoreOption = None,
    as_app: AsAppOption = OPERATOR,
    app_name: AppOption = None,
    since: Annotated[str | None, typer.Option("--since")] = None,
    limit: Annotated[int, typer.Option("--limit")] = 10,
    offset: Annotated[int, typer.Option("--offset")] = 0,
    with_archive_state: ArchiveStateOption = False,
    archived_only: ArchivedOnlyOption = False,
    mode: Annotated[
        str | None,
        typer.Option(
            "--mode",
            help="'default' (turn snippets) or 'two_stage' (ranked sessions: summary, tags,"
            " turn windows)",
        ),
    ] = None,
    task_type: Annotated[
        str | None, typer.Option("--task-type", help="Tag filter: dev, review, debug, plan ...")
    ] = None,
    outcome: Annotated[
        str | None, typer.Option("--outcome", help="Tag filter: done, blocked, ongoing ...")
    ] = None,
    project: Annotated[str | None, typer.Option("--project", help="Tag filter")] = None,
    component: Annotated[str | None, typer.Option("--component", help="Tag filter")] = None,
    intent_like: Annotated[
        str | None, typer.Option("--intent-like", help="Tag filter: text inside the intent")
    ] = None,
    windows: Annotated[
        int | None, typer.Option("--windows", help="two_stage: turn windows per session")
    ] = None,
    window_turns: Annotated[
        int | None, typer.Option("--window-turns", help="two_stage: turns each side of a hit")
    ] = None,
    max_bytes: Annotated[
        int | None, typer.Option("--max-bytes", help="two_stage: output size cap")
    ] = None,
    with_session_card: Annotated[
        bool,
        typer.Option(
            "--with-session-card",
            help="default mode: add a session_card (summary, tags, suggested_start) per item",
        ),
    ] = False,
) -> None:
    """Redacted snippets of turns matching every query term (QUERY may be '' with
    --mode two_stage and a tag filter)."""

    try:
        embedder = None
        if mode == "two_stage":
            import os

            from memfw.runtime.settings import embedder_from_env

            embedder = embedder_from_env(os.environ)
        share = open_share(root, as_app, store=store, embedder=embedder)
        typer.echo(
            _dump(
                share.search(
                    query,
                    app=app_name,
                    since=since,
                    limit=limit,
                    offset=offset,
                    with_archive_state=with_archive_state,
                    archived_only=archived_only,
                    mode=mode,
                    task_type=task_type,
                    outcome=outcome,
                    project=project,
                    component=component,
                    intent_like=intent_like,
                    windows=windows,
                    window_turns=window_turns,
                    max_bytes=max_bytes,
                    with_session_card=with_session_card,
                )
            )
        )
    except (ConversationError, MemfwError) as exc:
        raise _fail(exc) from exc


@app.command("list")
def list_sessions(
    root: RootOption = None,
    store: StoreOption = None,
    as_app: AsAppOption = OPERATOR,
    app_name: AppOption = None,
    since: Annotated[str | None, typer.Option("--since")] = None,
    limit: Annotated[int, typer.Option("--limit")] = 20,
    offset: Annotated[int, typer.Option("--offset")] = 0,
    with_archive_state: ArchiveStateOption = False,
    archived_only: ArchivedOnlyOption = False,
) -> None:
    """Sessions, most recently updated first."""

    try:
        share = open_share(root, as_app, store=store)
        payload = share.list_sessions(
            app=app_name,
            since=since,
            limit=limit,
            offset=offset,
            with_archive_state=with_archive_state,
            archived_only=archived_only,
        )
        typer.echo(_dump({**payload, "as_app": share.caller}))
    except (ConversationError, MemfwError) as exc:
        raise _fail(exc) from exc


@app.command("get")
def get(
    session_id: str,
    root: RootOption = None,
    store: StoreOption = None,
    as_app: AsAppOption = OPERATOR,
    app_name: AppOption = None,
    start: Annotated[int, typer.Option("--start")] = 0,
    end: Annotated[int | None, typer.Option("--end")] = None,
    around: Annotated[
        int | None,
        typer.Option(
            "--around",
            help=(
                "Center on this store offset (a search item's offset, the number after @ in a ref, "
                "or session_card.suggested_start). Not a turn index. "
                "Ignores --start and --end. Unknown offset exits 2."
            ),
        ),
    ] = None,
    radius: Annotated[
        int | None,
        typer.Option(
            "--radius",
            help="Turns on each side of the --around offset, in session order (default 2).",
        ),
    ] = None,
    max_bytes: Annotated[int, typer.Option("--max-bytes")] = 16 * 1024,
    with_archive_state: ArchiveStateOption = False,
    archived_only: ArchivedOnlyOption = False,
) -> None:
    """A redacted, size-capped range of one session's turns.

    ``--around OFFSET --radius R`` finds the turn stored at that offset (the
    same number as ``session_card.suggested_start`` and the part after ``@``
    in a ref), then returns that turn and R turns before and after it, in
    session order, both ends included. The reply names the center turn's
    store offset (``center_offset``) and its 0-based index (``center_index``).
    ``--start`` and ``--end`` are turn indexes and are ignored when
    ``--around`` is set. An offset that is not in the session exits 2.
    """

    try:
        share = open_share(root, as_app, store=store)
        typer.echo(
            _dump(
                share.get(
                    session_id,
                    app=app_name,
                    start=start,
                    end=end,
                    max_bytes=max_bytes,
                    with_archive_state=with_archive_state,
                    archived_only=archived_only,
                    around=around,
                    radius=radius,
                )
            )
        )
    except (ConversationError, MemfwError) as exc:
        raise _fail(exc) from exc


@app.command("handoff")
def handoff(
    session_id: str,
    root: RootOption = None,
    store: StoreOption = None,
    as_app: AsAppOption = OPERATOR,
    app_name: AppOption = None,
    for_agent: Annotated[str | None, typer.Option("--for", help="App that continues")] = None,
    max_bytes: Annotated[int, typer.Option("--max-bytes")] = 16 * 1024,
    output: Annotated[str, typer.Option("--format", help="md or json")] = "md",
    session_ref: Annotated[
        str | None,
        typer.Option("--session-ref", help="Attach working graph for this session_ref"),
    ] = None,
    no_working: Annotated[
        bool,
        typer.Option("--no-working", help="Do not attach working graph even with --session-ref"),
    ] = False,
    include_working: Annotated[
        bool,
        typer.Option(
            "--include-working",
            help="Explicitly attach working graph (needed for cross-vendor handoff)",
        ),
    ] = False,
) -> None:
    """A continuation pack for another agent (printed; nothing is written)."""

    if output not in {"md", "json"}:
        raise _fail(ConversationError("--format must be md or json"))
    if include_working and no_working:
        raise _fail(ConversationError("--include-working and --no-working cannot both be set"))
    try:
        working_reader = None
        if root is not None and (Path(root) / "vault.yaml").exists():
            from memfw.runtime import build_runtime, resolve_settings

            rt = None
            try:
                settings = resolve_settings()
                rt = build_runtime(
                    root,
                    working_graph=settings.working_graph,
                    working_clock=invocation.clock(),
                )
            except (ValueError, MemfwError):
                if session_ref is not None:
                    raise
            if rt is not None and rt.working_enabled():
                bound_rt = rt

                def _wg_read(owner_app: str, ref: str) -> list[dict[str, Any]]:
                    repo = bound_rt.open_repository()
                    return bound_rt._working_graph_reader(repo)(owner_app, ref)

                working_reader = _wg_read
        share = open_share(root, as_app, store=store, working_graph=working_reader)
        extra_wg: dict[str, Any] = {}
        if session_ref is not None:
            extra_wg["session_ref"] = session_ref
        if include_working:
            extra_wg["include_working"] = True
        elif no_working:
            extra_wg["include_working"] = False

        render_output = _dump if output == "json" else render_markdown

        def _cli_sizer(candidate: Any) -> int:
            return len((render_output(candidate) + "\n").encode("utf-8"))

        def _cli_section_sizer(candidate: Any) -> int:
            graph = candidate["working_graph"]
            if output == "json":
                dumped = render_output({"working_graph": graph})
                section = dumped.removeprefix('{\n  "working_graph": ').removesuffix("\n}")
            else:
                followed_by_footer = candidate["truncated"]
                section = render_working_graph_markdown(
                    graph, followed_by_footer=followed_by_footer
                )
                if not followed_by_footer:
                    section += "\n"  # typer.echo's final newline follows this section.
            return len(section.encode("utf-8"))

        pack = share.handoff(
            session_id,
            app=app_name,
            for_agent=for_agent,
            max_bytes=max_bytes,
            output_sizer=_cli_sizer,
            section_sizer=_cli_section_sizer,
            **extra_wg,
        )
    except (ConversationError, MemfwError, ValueError) as exc:
        raise _fail(exc) from exc
    typer.echo(render_output(pack))


@app.command("worker")
def worker(
    root: RootOption = None,
    store: StoreOption = None,
    state: Annotated[Path | None, typer.Option("--state", help="Worker state path")] = None,
    backend: Annotated[
        str | None,
        typer.Option(
            "--backend",
            help="'extractive' or module:factory (default: vault.yaml conversations.backend,"
            " else extractive)",
        ),
    ] = None,
    allow_cloud: Annotated[
        bool,
        typer.Option(
            "--allow-cloud",
            help="Permit a non-local --backend (also needs conversations.cloud: true)",
        ),
    ] = False,
    backfill_days: Annotated[
        float | None,
        typer.Option(
            "--backfill-days",
            help="Under a new prompt version, re-plan unchanged sessions this many days back"
            " (default: vault.yaml conversations.backfill_days, else 30)",
        ),
    ] = None,
    judge: Annotated[
        str | None, typer.Option("--judge", help="Claim judge module:function (verify-first)")
    ] = None,
    ingest: Annotated[bool, typer.Option("--ingest/--no-ingest")] = True,
    max_sessions: Annotated[int | None, typer.Option("--max-sessions")] = None,
    max_tokens: Annotated[int | None, typer.Option("--max-tokens")] = None,
    max_seconds: Annotated[float | None, typer.Option("--max-seconds")] = None,
    idle_minutes: Annotated[float | None, typer.Option("--idle-minutes")] = None,
    settled_minutes: Annotated[
        float | None,
        typer.Option(
            "--settled-minutes", min=0, help="Settled ingest: active sessions stay out of the store"
        ),
    ] = None,
) -> None:
    """One idempotent, locked, budgeted processing run; prints counts only."""

    from memfw.dream.claims import DreamClaimStager, DreamClaimVerifier
    from memfw.dream.run import load_judge
    from memfw.meta import MetaWriteGateHook

    try:
        config, _vault = read_config(root)
        config_flag(config, "write", "tombstone_check", default=True)
        config_flag(config, "privacy", "missing_default_unified", default=True)
        # No --backend: the one vault.yaml names (gated on conversations.cloud).
        # With --backend, a non-local one needs --allow-cloud AND conversations.cloud.
        model = None
        if backend:
            model = gated_loader(config)(backend, allow_cloud=allow_cloud)
        runner = open_worker(
            root,
            backend=model,
            backend_spec=backend,
            store=store,
            state=state,
            ingest=ingest,
            judge=load_judge(judge),
            verifier=DreamClaimVerifier(),
            stager=DreamClaimStager(write_gate_hook=MetaWriteGateHook(root)),
            max_sessions=max_sessions,
            max_tokens=max_tokens,
            max_seconds=max_seconds,
            idle_minutes=idle_minutes,
            settled_minutes=settled_minutes,
            backfill_days=backfill_days,
        )
        report = runner.run()
    except (ConversationError, MemfwError, ValueError) as exc:
        raise _fail(exc) from exc
    typer.echo(_dump(report.as_dict()))


REREDACT_HELP = """Re-redact text already stored under older redaction rules (counts only).

Default: a dry run on a read-only connection; prints how many rows and columns
would change and which [REDACTED:kind] masks would be added. Never prints text.

--apply takes the store's writer lock and the worker's run lock (refuses when
either is held: stop the ingest/worker cycle first, or deploy the locked ingest:
while --apply runs, each ingest reader waits 60 s for the lock and then fails
that round, no data lost, the next round catches up). It writes a verified
backup (<store>.bak-reredact-<UTC>, 0600; it still holds every old value:
delete it once you are satisfied), then rewrites the changed rows in batches
(one BEGIN IMMEDIATE transaction each, guarded UPDATEs) with secure_delete on,
re-scans the rewritten rows (must be 0) and checks integrity. Interrupted? Run
it again: batches are idempotent.

Old bytes: secure_delete zeroes pages freed by this run; pages freed earlier
keep old values until --vacuum rewrites the file. The journal mode is detected:
in rollback-journal mode (the default) the -journal file briefly holds old
pages during each batch and is then deleted (its disk blocks are not wiped);
in WAL mode the WAL is checkpointed and truncated. The worker state
(conversations-work.sqlite: summaries, episodes) is scanned too and rewritten
with --worker-state. The history index (<vault>/.memfw-history.sqlite) is a
separate file rebuilt from transcripts: delete it, if it exists, and re-run
`memfw history index`.

Exit codes: 0 ok, 2 refused or failed before any write, 3 locked by another
writer, 4 verification failed, 5 failed after the backup (rows may have been
written; counts so far and the backup path are reported; run it again)."""


def _reredact_lines(report: dict[str, Any]) -> list[str]:
    lines = [f"mode: {report.get('mode')}  status: {report.get('status')}"]
    for name in ("store", "worker_state"):
        part = report.get(name) or {}
        if not part or part.get("present") is False:
            lines.append(f"{name}: not present")
            continue
        lines.append(
            f"{name}: scanned {part.get('rows_scanned', 0)}, changed {part.get('rows_changed', 0)}"
            + (f", newly withheld {part['rows_withheld']}" if part.get("rows_withheld") else "")
            + (" (not included: pass --worker-state)" if part.get("included") is False else "")
        )
        for key in ("columns", "markers", "key_columns_flagged"):
            if part.get(key):
                pairs = ", ".join(f"{k}={v}" for k, v in part[key].items())
                lines.append(f"  {key}: {pairs}")
        if part.get("verify"):
            lines.append(f"  verify: {part['verify']}")
    for item in report.get("backups") or []:
        lines.append(f"backup: {item['path']} (integrity {item['integrity']})")
    return lines


@app.command("reredact", help=REREDACT_HELP)
def reredact(
    root: RootOption = None,
    store: StoreOption = None,
    state: Annotated[Path | None, typer.Option("--state", help="Worker state path")] = None,
    apply: Annotated[bool, typer.Option("--apply", help="Rewrite (default: dry run)")] = False,
    backup: Annotated[
        Path | None,
        typer.Option("--backup", help="Backup path (default <store>.bak-reredact-<UTC>)"),
    ] = None,
    batch: Annotated[int, typer.Option("--batch", min=1, help="Rows per transaction")] = 2000,
    vacuum: Annotated[
        bool, typer.Option("--vacuum", help="After --apply, VACUUM so free pages hold no old text")
    ] = False,
    worker_state: Annotated[
        bool, typer.Option("--worker-state", help="Also rewrite the worker state")
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable summary")] = False,
) -> None:
    from memfw.history.reredact import (
        EXIT_ERROR,
        Options,
        ReredactError,
        ReredactFailedError,
        ReredactVerifyError,
        run,
    )

    try:
        config, vault = read_config(root)
        db = (
            checked_location(store, config, vault=vault)
            if store
            else store_path(config, vault=vault)
        )
        work = (
            checked_location(state, config, vault=vault)
            if state
            else state_path(config, vault=vault)
        )
        options = Options(
            store=db,
            apply=apply,
            batch=batch,
            backup=backup.expanduser() if backup is not None else None,
            vacuum=vacuum,
            worker_state=work,
            include_worker=worker_state,
            worker_lock=lambda: run_lock(work.with_name(LOCK_NAME)),
            check_backup=lambda path: checked_location(path, config, vault=vault),
        )
        report = run(options)
        code = 0
    except (ReredactVerifyError, ReredactFailedError) as exc:
        # Rows may have been written: report the counts so far and the backup path.
        report = exc.report or {
            "mode": "apply",
            "status": "verify_failed" if isinstance(exc, ReredactVerifyError) else "failed",
            "error": str(exc),
            "store": exc.counts,
        }
        code = exc.code
    except ReredactError as exc:
        report = {"mode": "apply" if apply else "dry_run", "status": "refused", "error": str(exc)}
        code = exc.code
    except (ConversationError, MemfwError) as exc:
        report = {"mode": "apply" if apply else "dry_run", "status": "refused", "error": str(exc)}
        code = EXIT_ERROR
    if as_json:
        typer.echo(_dump(report))
    else:
        if report.get("error"):
            typer.echo(f"error: {str(report['error'])[:300]}", err=True)
        if report.get("status") != "refused":
            typer.echo("\n".join(_reredact_lines(report)))
    if code:
        raise typer.Exit(code)


@app.command("status")
def status(
    root: RootOption = None,
    runs: Annotated[int, typer.Option("--runs", min=1, max=100)] = 20,
) -> None:
    """Worker counts and recent failure codes (no summary text).

    When ``conversations.expect_backend`` is set, exit 1 with
    ``degraded: backend_not_in_use`` if the backend in use is not that one,
    or if the last 24 hours stored no summary of its prompt version.
    Installing a check for that exit code is left to the operator.
    """

    try:
        config, vault = read_config(root)
        result = WorkState(state_path(config, vault=vault)).status(now=datetime.now(UTC), runs=runs)
        configured = backend_status(config)
        if configured is not None:  # only when vault.yaml names a backend
            result["backend"] = configured
        expected = expect_backend(config)
        if expected is not None:
            names = {"extractive"}
            version = PROMPT_VERSION
            if configured is not None:
                names = {configured.get("spec", ""), configured.get("name", "")}
                version = str(configured.get("prompt_version") or PROMPT_VERSION)
            recent = int((result.get("summaries_24h") or {}).get(version, 0))
            if not backend_in_use(expected, names, recent):
                result["degraded"] = "backend_not_in_use"
        typer.echo(_dump(result))
    except (ConversationError, MemfwError) as exc:
        raise _fail(exc) from exc
    if result.get("degraded") == "backend_not_in_use" or result.get("worker_starved"):
        raise typer.Exit(1)


@app.command("backfill")
def backfill(
    root: RootOption = None,
    store: StoreOption = None,
    state: Annotated[Path | None, typer.Option("--state")] = None,
    checkpoint: Annotated[Path, typer.Option("--checkpoint")] = Path("backfill-checkpoint.json"),
    batch_size: Annotated[int, typer.Option("--batch-size", min=1)] = 50,
    max_batches: Annotated[int, typer.Option("--max-batches", min=1)] = 1,
    project: Annotated[str, typer.Option("--project")] = "",
    since: Annotated[str, typer.Option("--since")] = "",
    until: Annotated[str, typer.Option("--until")] = "",
    daily_usd: Annotated[float, typer.Option("--daily-usd", min=0)] = 1.0,
    price_per_million: Annotated[float, typer.Option("--price-per-million", min=0)] = 0.45,
    backend: Annotated[str, typer.Option("--backend")] = "extractive",
    allow_cloud: Annotated[bool, typer.Option("--allow-cloud")] = False,
    apply: Annotated[
        bool, typer.Option("--apply", help="Actually process; default is dry-run")
    ] = False,
) -> None:
    """Estimate or explicitly run a bounded, resumable backfill."""

    from .adapter import SqliteStoreSource
    from .backfill import BackfillOptions, run_backfill

    try:
        config, vault = read_config(root)
        db = (
            checked_location(store, config, vault=vault)
            if store
            else store_path(config, vault=vault)
        )
        policy = SharePolicy.from_config(config)
        options = BackfillOptions(
            batch_size=batch_size,
            max_batches=max_batches,
            project=project,
            since=since,
            until=until,
            daily_usd=daily_usd,
            price_per_million=price_per_million,
            dry_run=not apply,
        )
        if not apply:
            result = run_backfill(
                SqliteStoreSource(db),
                options=options,
                policy=policy,
            )
        else:
            state_file = (
                checked_location(state, config, vault=vault)
                if state
                else state_path(config, vault=vault)
            )
            model = gated_loader(config)(backend, allow_cloud=allow_cloud)
            result = run_backfill(
                SqliteStoreSource(db),
                WorkState(state_file),
                backend=model,
                checkpoint_path=checkpoint,
                options=options,
                policy=policy,
            )
    except (ConversationError, MemfwError, OSError, ValueError) as exc:
        raise _fail(exc) from exc
    typer.echo(_dump(result))


@app.command("schedule")
def schedule(
    print_plist: Annotated[bool, typer.Option("--print", help="Print the launchd plist")] = False,
    root: RootOption = None,
    interval: Annotated[int, typer.Option("--interval")] = DEFAULT_INTERVAL,
    memfw_bin: Annotated[str | None, typer.Option("--bin", help="memfw executable")] = None,
) -> None:
    """Print a launchd plist for the worker. Installing it is left to you."""

    if not print_plist:
        raise _fail(ConversationError("only --print is supported; install the plist yourself"))
    if root is None:
        raise _fail(ConversationError("--root (or MEMFW_ROOT) is required"))
    try:
        typer.echo(render(vault=root, memfw_bin=memfw_bin, interval=interval), nl=False)
        typer.echo(
            f"# launchd does not create the log directory; before loading run: "
            f"mkdir -p {default_log_dir()}",
            err=True,
        )
    except ConversationError as exc:
        raise _fail(exc) from exc


sessions_app = typer.Typer(
    help="The materialised session summary (conversation_sessions): rebuild, status, drop",
    no_args_is_help=True,
)
app.add_typer(sessions_app, name="sessions")


def _sessions_store(root: Path | None, store: Path | None) -> Path:
    config, vault = read_config(root)
    db = checked_location(store, config, vault=vault) if store else store_path(config, vault=vault)
    if not db.is_file() or db.is_symlink():
        raise ConversationError("conversation store is not available")
    return db


def _sessions_write(root: Path | None, store: Path | None, action: str) -> dict[str, Any]:
    """Run ``rebuild`` or ``drop`` under the store's writer lock (autocommit connection)."""

    import sqlite3
    from contextlib import closing

    from memfw.history import conversation_sessions
    from memfw.history.conversations import store_writer_lock

    db = _sessions_store(root, store)
    with store_writer_lock(db) as held:
        if not held:
            raise ConversationError("conversation store is locked by another writer")
        with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as connection:
            if action == "rebuild":
                result: dict[str, Any] = {
                    "action": "rebuild",
                    **conversation_sessions.rebuild(connection),
                }
            else:
                result = {"action": "drop", "dropped": conversation_sessions.drop(connection)}
            result["state"] = conversation_sessions.state(connection)
    return result


@sessions_app.command("rebuild")
def sessions_rebuild(root: RootOption = None, store: StoreOption = None) -> None:
    """Create or refill the summary from the turns (holds the writer lock while it runs).

    Ingest never creates it; once it exists every memfw write keeps it current.
    """

    try:
        typer.echo(_dump(_sessions_write(root, store, "rebuild")))
    except (ConversationError, MemfwError, OSError) as exc:
        raise _fail(exc) from exc
    except Exception as exc:  # sqlite3.Error and the like: the kind only, never a path
        raise _fail(ConversationError(f"rebuild failed: {type(exc).__name__}")) from exc


@sessions_app.command("status")
def sessions_status(root: RootOption = None, store: StoreOption = None) -> None:
    """``absent``, ``ok`` or ``stale`` (stale: lists group the turns until a sync or rebuild).

    A stale table also reports ``repair``: ``sync`` (the next memfw write
    catches up) or ``rebuild`` (only ``sessions rebuild`` repairs it).
    """

    import sqlite3
    from contextlib import closing
    from urllib.parse import quote

    from memfw.history import conversation_sessions

    try:
        db = _sessions_store(root, store)
        uri = f"file:{quote(str(db))}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
            state = conversation_sessions.state(connection)
            repair = conversation_sessions.repair(connection)
            sessions = (
                int(
                    connection.execute(
                        f"SELECT COUNT(*) FROM {conversation_sessions.TABLE}"
                    ).fetchone()[0]
                )
                if state != "absent"
                else 0
            )
        payload: dict[str, Any] = {"state": state, "sessions": sessions}
        if repair is not None:
            payload["repair"] = repair
        typer.echo(_dump(payload))
    except (ConversationError, MemfwError, OSError) as exc:
        raise _fail(exc) from exc
    except Exception as exc:  # sqlite3.Error: the kind only
        raise _fail(ConversationError(f"status failed: {type(exc).__name__}")) from exc


@sessions_app.command("drop")
def sessions_drop(root: RootOption = None, store: StoreOption = None) -> None:
    """Remove the summary, its triggers and meta keys (the schema is as if never built)."""

    try:
        typer.echo(_dump(_sessions_write(root, store, "drop")))
    except (ConversationError, MemfwError, OSError) as exc:
        raise _fail(exc) from exc
    except Exception as exc:  # sqlite3.Error: the kind only
        raise _fail(ConversationError(f"drop failed: {type(exc).__name__}")) from exc
