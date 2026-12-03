"""CLI boundary for native lifecycle hooks."""

from __future__ import annotations

import time
from importlib import import_module
from typing import NoReturn

import typer

app = typer.Typer(help="Run and configure native agent hooks", no_args_is_help=True)
_RAW_ARGS = {"allow_extra_args": True, "ignore_unknown_options": True}


def _runtime(ctx: typer.Context, command: str) -> None:
    started = time.monotonic()
    from .hook_runtime import run

    run(command, ctx.args, started)


def _tool(ctx: typer.Context, command: str) -> NoReturn:
    try:
        adapter = import_module("memfw_adapter_agent_native.cli")
    except ImportError:
        typer.echo("error: adapter_missing", err=True)
        raise typer.Exit(2) from None
    handler = getattr(adapter, command)
    raise typer.Exit(handler(ctx.args))


@app.command(context_settings=_RAW_ARGS, add_help_option=False)
def session_start(ctx: typer.Context) -> None:
    """Print the opening context."""
    _runtime(ctx, "session-start")


@app.command(context_settings=_RAW_ARGS, add_help_option=False)
def closing(ctx: typer.Context) -> None:
    """Print the closing writeback suggestions."""
    _runtime(ctx, "closing")


@app.command(context_settings=_RAW_ARGS, add_help_option=False)
def ingest_conversation(ctx: typer.Context) -> None:
    """Queue a conversation ingest request."""
    _runtime(ctx, "ingest-conversation")


@app.command(context_settings=_RAW_ARGS, add_help_option=False)
def capabilities(ctx: typer.Context) -> None:
    """Validate and print agent capability declarations."""
    _tool(ctx, "capabilities")


@app.command(context_settings=_RAW_ARGS, add_help_option=False)
def print_config(ctx: typer.Context) -> None:
    """Print an example hook configuration."""
    _tool(ctx, "print_config")
