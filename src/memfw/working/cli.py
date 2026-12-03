"""``memfw working``: local-only disposable session working graph CLI (L3b)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Annotated, Any

import typer

from memfw.conversations.policy import OPERATOR
from memfw.core import invocation
from memfw.ports.working import WorkingRequestError, WorkingStoreError
from memfw.runtime import build_runtime, resolve_settings

app = typer.Typer(
    help="Session working graph (local, disposable, opt-in)",
    no_args_is_help=True,
)

RootOption = Annotated[
    Path,
    typer.Option(
        "--root",
        "-r",
        "--vault",
        envvar="MEMFW_ROOT",
        help="memfw vault root (vault.yaml)",
    ),
]
AsAppOption = Annotated[
    str | None,
    typer.Option(
        "--as-app",
        "--app",
        help="Calling app namespace (default: MEMFW_APP if set, else operator)",
    ),
]


def _resolve_cli_app(as_app: str | None) -> str:
    if as_app is not None:
        return as_app
    env_app = os.environ.get("MEMFW_APP", "").strip()
    return env_app if env_app else OPERATOR


def _open_runtime(root: Path) -> Any:
    try:
        settings = resolve_settings()
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    return build_runtime(
        root,
        tenant=settings.tenant,
        allowed_sources=settings.allowed_sources,
        embedder=settings.embedder,
        entity_enabled=settings.entity_enabled,
        usage_signal=settings.usage_signal,
        record_access=settings.record_access,
        clearance=settings.clearance,
        embedding_allow_remote=settings.embedding_allow_remote,
        fts_term_fallback=settings.fts_term_fallback,
        working_graph=settings.working_graph,
        working_clock=invocation.clock(),
    )


def _load_ops(ops_arg: str) -> Any:
    try:
        if ops_arg == "-":
            raw = sys.stdin.read()
        else:
            raw = Path(ops_arg).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        typer.echo("error: unable to read ops input", err=True)
        raise typer.Exit(2) from exc
    try:
        return json.loads(raw)
    except ValueError as exc:
        typer.echo("error: ops must be valid JSON", err=True)
        raise typer.Exit(2) from exc


@app.command("update")
def update_command(
    session_ref: Annotated[str, typer.Option("--session-ref", help="Opaque session token")],
    ops: Annotated[str, typer.Option("--ops", help="JSON file of ops, or '-' for stdin")],
    root: RootOption = Path("."),
    as_app: AsAppOption = None,
) -> None:
    """Apply working graph ops in one transaction; print JSON matching MCP."""

    runtime = _open_runtime(root)
    if not runtime.working_enabled():
        typer.echo("working graph is disabled", err=True)
        raise typer.Exit(2)
    parsed_ops = _load_ops(ops)
    caller_app = _resolve_cli_app(as_app)
    try:
        payload = runtime.working_update(
            session_ref=session_ref,
            ops=parsed_ops,
            app=caller_app,
        )
    except (WorkingStoreError, OSError):
        typer.echo("store_unavailable", err=True)
        raise typer.Exit(1) from None
    except (WorkingRequestError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(json.dumps(payload, ensure_ascii=False))


@app.command("read")
def read_command(
    session_ref: Annotated[str, typer.Option("--session-ref", help="Opaque session token")],
    include_removed: Annotated[
        bool, typer.Option("--include-removed", help="Include hidden (removed) nodes")
    ] = False,
    root: RootOption = Path("."),
    as_app: AsAppOption = None,
) -> None:
    """Read working graph nodes; print JSON matching MCP."""

    runtime = _open_runtime(root)
    if not runtime.working_enabled():
        typer.echo("working graph is disabled", err=True)
        raise typer.Exit(2)
    caller_app = _resolve_cli_app(as_app)
    try:
        payload = runtime.working_read(
            session_ref=session_ref,
            include_removed=include_removed,
            app=caller_app,
        )
    except (WorkingStoreError, OSError):
        typer.echo("store_unavailable", err=True)
        raise typer.Exit(1) from None
    except (WorkingRequestError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(json.dumps(payload, ensure_ascii=False))
