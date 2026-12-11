"""``memfw-notebook-sync`` CLI: rate-limited, fail-closed notebook catalog sync."""

from __future__ import annotations

import json
import math
import os
import random
import shlex
import sys
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import resolve_testing_now
from .mcp_client import McpStdioClient, McpSyncError
from .snapshot import (
    NotebookRecord,
    SnapshotError,
    SnapshotMeta,
    SourceRecord,
    acquire_sync_lock,
    parse_iso_utc,
    read_snapshot_meta_and_stat_key,
    write_snapshot_atomic,
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BAD_ARGS = 2
EXIT_NO_SNAPSHOT = 3
EXIT_TEMPFAIL = 75

DEFAULT_MAX_RPM = 50
DEFAULT_MAX_NOTEBOOKS = 1000
DEFAULT_CALL_TIMEOUT = 30.0
MAX_RATE_LIMIT_RETRIES = 5
MAX_PAGE_SIZE = 100
MAX_PAGES_PER_LIST = 10_000

_VALUE_FLAGS = frozenset(
    {
        "--snapshot-dir",
        "--now",
        "--max-rpm",
        "--max-notebooks",
        "--call-timeout",
    }
)

_TOP_LEVEL_FLAGS = _VALUE_FLAGS | frozenset({"--status", "--json", "--server-command"})


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _default_jitter() -> float:
    return random.uniform(0.5, 1.5)


class RateLimiter:
    """Sliding-window rate limiter enforcing at most ``max_rpm`` calls per window."""

    def __init__(
        self,
        max_rpm: int,
        *,
        window_seconds: float = 60.0,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if isinstance(max_rpm, bool) or not isinstance(max_rpm, int) or max_rpm < 1:
            raise ValueError("bad_args")
        if (
            isinstance(window_seconds, bool)
            or not isinstance(window_seconds, int | float)
            or not math.isfinite(window_seconds)
            or window_seconds <= 0
        ):
            raise ValueError("bad_args")
        self._max_rpm = max_rpm
        self._window = float(window_seconds)
        self._clock = clock_fn
        self._sleep = sleep_fn
        self._calls: deque[float] = deque()

    def acquire(self) -> None:
        """Wait if necessary so the sliding window does not exceed ``max_rpm``."""

        while True:
            now = self._clock()
            cutoff = now - self._window
            while self._calls and self._calls[0] <= cutoff:
                self._calls.popleft()
            if len(self._calls) < self._max_rpm:
                self._calls.append(now)
                return
            wait = (self._calls[0] + self._window) - now
            if wait > 0:
                self._sleep(wait)
            else:
                self._calls.popleft()


def _optional_str(mapping: Mapping[str, Any], key: str) -> str:
    value = mapping.get(key)
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    raise McpSyncError("schema_mismatch")


def _validate_resource_name(value: Any, *, notebook: bool = False) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise McpSyncError("schema_mismatch")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise McpSyncError("schema_mismatch")
    if notebook:
        prefix = "notebooks/"
        if not value.startswith(prefix):
            raise McpSyncError("schema_mismatch")
        notebook_id = value[len(prefix) :]
        if not notebook_id or "/" in notebook_id or any(ch.isspace() for ch in notebook_id):
            raise McpSyncError("schema_mismatch")
    return value


def _next_page_token(structured: Mapping[str, Any]) -> str | None:
    token = structured.get("nextPageToken")
    if token is None or token == "":
        return None
    if isinstance(token, str):
        return token
    raise McpSyncError("schema_mismatch")


def _parse_notebooks_page(result: Mapping[str, Any]) -> tuple[list[dict[str, str]], str | None]:
    structured = result.get("structuredContent")
    if not isinstance(structured, Mapping):
        raise McpSyncError("schema_mismatch")
    items = structured.get("notebooks")
    if not isinstance(items, list):
        raise McpSyncError("schema_mismatch")

    parsed: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, Mapping):
            raise McpSyncError("schema_mismatch")
        name = _validate_resource_name(item.get("name"), notebook=True)
        parsed.append(
            {
                "name": name,
                "displayName": _optional_str(item, "displayName"),
                "createTime": _optional_str(item, "createTime"),
            }
        )
    return parsed, _next_page_token(structured)


def _parse_sources_page(result: Mapping[str, Any]) -> tuple[list[SourceRecord], str | None]:
    structured = result.get("structuredContent")
    if not isinstance(structured, Mapping):
        raise McpSyncError("schema_mismatch")
    items = structured.get("sources")
    if not isinstance(items, list):
        raise McpSyncError("schema_mismatch")

    parsed: list[SourceRecord] = []
    for item in items:
        if not isinstance(item, Mapping):
            raise McpSyncError("schema_mismatch")
        name = _validate_resource_name(item.get("name"))
        parsed.append(
            SourceRecord(
                name=name,
                display_name=_optional_str(item, "displayName"),
                mime_type=_optional_str(item, "mimeType"),
                state=_optional_str(item, "state"),
                create_time=_optional_str(item, "createTime"),
            )
        )
    return parsed, _next_page_token(structured)


def run_sync(
    snapshot_dir: Path,
    server_command: Sequence[str],
    *,
    max_rpm: int = DEFAULT_MAX_RPM,
    max_notebooks: int = DEFAULT_MAX_NOTEBOOKS,
    call_timeout: float = DEFAULT_CALL_TIMEOUT,
    filter: str | None = None,
    backoff_base: float = 0.2,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    now_fn: Callable[[], datetime] = _utc_now,
    jitter_fn: Callable[[], float] = _default_jitter,
    on_server_exit: Callable[[int, int | None], None] | None = None,
) -> SnapshotMeta:
    """Sync notebook and source metadata from an MCP stdio server into a snapshot."""

    if (
        isinstance(max_rpm, bool)
        or not isinstance(max_rpm, int)
        or max_rpm < 1
        or isinstance(max_notebooks, bool)
        or not isinstance(max_notebooks, int)
        or max_notebooks < 1
        or isinstance(call_timeout, bool)
        or not isinstance(call_timeout, int | float)
        or not math.isfinite(call_timeout)
        or call_timeout <= 0
        or isinstance(backoff_base, bool)
        or not isinstance(backoff_base, int | float)
        or not math.isfinite(backoff_base)
        or backoff_base < 0
        or (filter is not None and not isinstance(filter, str))
    ):
        raise ValueError("bad_args")
    if (
        not isinstance(server_command, Sequence)
        or isinstance(server_command, str | bytes)
        or not server_command
        or not all(isinstance(part, str) and bool(part) for part in server_command)
    ):
        raise ValueError("bad_args")

    limiter = RateLimiter(max_rpm, clock_fn=clock_fn, sleep_fn=sleep_fn)

    with acquire_sync_lock(snapshot_dir):
        records: list[NotebookRecord] = []
        truncated = False

        client = McpStdioClient(server_command, call_timeout=call_timeout)
        server_started = False
        try:
            client.start()
            server_started = True
            client.initialize()

            def _call_with_retry(tool_name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
                for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
                    limiter.acquire()
                    try:
                        return client.call_tool(tool_name, arguments, timeout=call_timeout)
                    except McpSyncError as exc:
                        if exc.code != "rate_limited" or attempt >= MAX_RATE_LIMIT_RETRIES:
                            raise
                        delay = min(backoff_base * (2**attempt), 16.0) * jitter_fn()
                        if delay > 0:
                            sleep_fn(delay)
                raise McpSyncError("rate_limited")

            raw_notebooks: list[dict[str, str]] = []
            seen_nb_tokens: set[str] = set()
            nb_token: str | None = None
            nb_pages = 0
            while True:
                nb_pages += 1
                if nb_pages > MAX_PAGES_PER_LIST:
                    raise McpSyncError("schema_mismatch")
                nb_args: dict[str, Any] = {
                    "pageSize": min(MAX_PAGE_SIZE, max(1, max_notebooks - len(raw_notebooks)))
                }
                if filter:
                    nb_args["filter"] = filter
                if nb_token is not None:
                    nb_args["pageToken"] = nb_token
                page, next_nb_token = _parse_notebooks_page(
                    _call_with_retry("list_notebooks", nb_args)
                )
                remaining = max_notebooks - len(raw_notebooks)
                if len(page) > remaining:
                    raw_notebooks.extend(page[:remaining])
                    truncated = True
                    break
                raw_notebooks.extend(page)
                if len(raw_notebooks) >= max_notebooks:
                    truncated = True
                    break
                if next_nb_token is None:
                    break
                if next_nb_token in seen_nb_tokens:
                    raise McpSyncError("schema_mismatch")
                seen_nb_tokens.add(next_nb_token)
                nb_token = next_nb_token

            for nb in raw_notebooks:
                sources: list[SourceRecord] = []
                seen_src_tokens: set[str] = set()
                src_token: str | None = None
                src_pages = 0
                while True:
                    src_pages += 1
                    if src_pages > MAX_PAGES_PER_LIST:
                        raise McpSyncError("schema_mismatch")
                    src_args: dict[str, Any] = {
                        "parent": nb["name"],
                        "pageSize": MAX_PAGE_SIZE,
                    }
                    if src_token is not None:
                        src_args["pageToken"] = src_token
                    src_page, next_src_token = _parse_sources_page(
                        _call_with_retry("list_sources", src_args)
                    )
                    sources.extend(src_page)
                    if next_src_token is None:
                        break
                    if next_src_token in seen_src_tokens:
                        raise McpSyncError("schema_mismatch")
                    seen_src_tokens.add(next_src_token)
                    src_token = next_src_token
                records.append(
                    NotebookRecord(
                        name=nb["name"],
                        display_name=nb["displayName"],
                        create_time=nb["createTime"],
                        sources=tuple(sources),
                    )
                )
        finally:
            client.close()
            if server_started and on_server_exit is not None:
                on_server_exit(client.stderr_bytes, client.exit_code)

        synced_at = now_fn().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return write_snapshot_atomic(
            snapshot_dir,
            records,
            synced_at=synced_at,
            truncated=truncated,
        )


def format_status(
    snapshot_dir: Path,
    *,
    now_fn: Callable[[], datetime] | None = None,
    cli_now: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Inspect snapshot metadata and return ``(exit_code, payload)``."""

    try:
        meta, _stat_key = read_snapshot_meta_and_stat_key(snapshot_dir)
    except SnapshotError as exc:
        if exc.code == "missing":
            return EXIT_NO_SNAPSHOT, {"exists": False}
        raise

    synced_dt = parse_iso_utc(meta.synced_at)
    if now_fn is not None:
        now_dt = now_fn().astimezone(UTC)
    else:
        now_dt = resolve_testing_now(
            cli_now=cli_now,
            env_var=None,
            env=os.environ if env is None else env,
        )
    age_hours = max(0.0, (now_dt - synced_dt).total_seconds() / 3600.0)
    return EXIT_OK, {
        "exists": True,
        "schema_version": meta.schema_version,
        "synced_at": meta.synced_at,
        "notebook_count": meta.notebook_count,
        "source_count": meta.source_count,
        "truncated": meta.truncated,
        "age_hours": round(age_hours, 4),
    }


@dataclass(frozen=True, slots=True)
class SyncArgs:
    """Parsed CLI arguments for ``memfw-notebook-sync``."""

    snapshot_dir: Path
    server_command: tuple[str, ...] = ()
    status: bool = False
    as_json: bool = False
    cli_now: str | None = None
    max_rpm: int = DEFAULT_MAX_RPM
    max_notebooks: int = DEFAULT_MAX_NOTEBOOKS
    call_timeout: float = DEFAULT_CALL_TIMEOUT


def _flag_name(token: str) -> str:
    return token.split("=", 1)[0] if "=" in token else token


def _has_top_level_json_flag(argv: Sequence[str]) -> bool:
    seen_flags: set[str] = set()
    idx = 0
    while idx < len(argv):
        token = argv[idx]
        if token == "--":
            return False
        flag, has_eq, _val = token.partition("=")
        if flag == "--json" and not has_eq:
            return True
        if flag == "--status" and not has_eq:
            seen_flags.add(flag)
            idx += 1
            continue
        if flag in _VALUE_FLAGS:
            seen_flags.add(flag)
            idx += 1 if has_eq else 2
            continue
        if flag == "--server-command":
            seen_flags.add(flag)
            idx += 1
            if not has_eq and idx < len(argv) and argv[idx] == "--":
                return False
            while idx < len(argv):
                next_flag = _flag_name(argv[idx])
                if next_flag in _TOP_LEVEL_FLAGS and next_flag not in seen_flags:
                    break
                idx += 1
            continue
        idx += 1
    return False


def _parse_positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise ValueError("bad_args") from None
    if value < 1:
        raise ValueError("bad_args")
    return value


def _parse_positive_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise ValueError("bad_args") from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError("bad_args")
    return value


def _split_if_single_command_string(parts: list[str]) -> tuple[str, ...]:
    if len(parts) == 1 and any(ch.isspace() for ch in parts[0]) and not Path(parts[0]).exists():
        try:
            split_parts = shlex.split(parts[0])
        except ValueError:
            raise ValueError("bad_args") from None
        if not split_parts:
            raise ValueError("bad_args")
        return tuple(split_parts)
    if any(not part for part in parts):
        raise ValueError("bad_args")
    return tuple(parts)


def parse_argv(argv: Sequence[str]) -> SyncArgs:
    """Parse CLI arguments for ``memfw-notebook-sync``."""

    tokens = list(argv)
    seen_flags: set[str] = set()
    snapshot_dir: Path | None = None
    status = False
    as_json = False
    cli_now: str | None = None
    max_rpm = DEFAULT_MAX_RPM
    max_notebooks = DEFAULT_MAX_NOTEBOOKS
    call_timeout = DEFAULT_CALL_TIMEOUT
    server_cmd: list[str] = []

    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if token == "--":
            if server_cmd:
                raise ValueError("bad_args")
            server_cmd = tokens[idx + 1 :]
            break

        flag, has_eq, eq_val = token.partition("=")
        if flag == "--snapshot-dir":
            if flag in seen_flags:
                raise ValueError("bad_args")
            seen_flags.add(flag)
            if has_eq:
                raw_dir = eq_val
                idx += 1
            else:
                if idx + 1 >= len(tokens):
                    raise ValueError("bad_args")
                raw_dir = tokens[idx + 1]
                idx += 2
            if not raw_dir:
                raise ValueError("bad_args")
            snapshot_dir = Path(raw_dir)
            continue

        if flag == "--status" and not has_eq:
            seen_flags.add(flag)
            status = True
            idx += 1
            continue

        if flag == "--json" and not has_eq:
            seen_flags.add(flag)
            as_json = True
            idx += 1
            continue

        if flag == "--now":
            if flag in seen_flags:
                raise ValueError("bad_args")
            seen_flags.add(flag)
            if has_eq:
                raw_now = eq_val
                idx += 1
            else:
                if idx + 1 >= len(tokens):
                    raise ValueError("bad_args")
                raw_now = tokens[idx + 1]
                idx += 2
            if not raw_now:
                raise ValueError("bad_args")
            cli_now = raw_now
            continue

        if flag == "--max-rpm":
            if flag in seen_flags:
                raise ValueError("bad_args")
            seen_flags.add(flag)
            if has_eq:
                raw_rpm = eq_val
                idx += 1
            else:
                if idx + 1 >= len(tokens):
                    raise ValueError("bad_args")
                raw_rpm = tokens[idx + 1]
                idx += 2
            max_rpm = _parse_positive_int(raw_rpm)
            continue

        if flag == "--max-notebooks":
            if flag in seen_flags:
                raise ValueError("bad_args")
            seen_flags.add(flag)
            if has_eq:
                raw_cap = eq_val
                idx += 1
            else:
                if idx + 1 >= len(tokens):
                    raise ValueError("bad_args")
                raw_cap = tokens[idx + 1]
                idx += 2
            max_notebooks = _parse_positive_int(raw_cap)
            continue

        if flag == "--call-timeout":
            if flag in seen_flags:
                raise ValueError("bad_args")
            seen_flags.add(flag)
            if has_eq:
                raw_timeout = eq_val
                idx += 1
            else:
                if idx + 1 >= len(tokens):
                    raise ValueError("bad_args")
                raw_timeout = tokens[idx + 1]
                idx += 2
            call_timeout = _parse_positive_float(raw_timeout)
            continue

        if flag == "--server-command":
            if flag in seen_flags or server_cmd:
                raise ValueError("bad_args")
            seen_flags.add(flag)
            if has_eq:
                if not eq_val:
                    raise ValueError("bad_args")
                server_cmd.append(eq_val)
                idx += 1
            else:
                idx += 1
                if idx < len(tokens) and tokens[idx] == "--":
                    server_cmd = tokens[idx + 1 :]
                    break
            while idx < len(tokens):
                next_tok = tokens[idx]
                next_flag = _flag_name(next_tok)
                if next_flag in _TOP_LEVEL_FLAGS and next_flag not in seen_flags:
                    break
                server_cmd.append(next_tok)
                idx += 1
            if not server_cmd:
                raise ValueError("bad_args")
            continue

        raise ValueError("bad_args")

    if snapshot_dir is None:
        raise ValueError("bad_args")

    final_cmd = _split_if_single_command_string(server_cmd) if server_cmd else ()
    if not status and not final_cmd:
        raise ValueError("bad_args")

    return SyncArgs(
        snapshot_dir=snapshot_dir,
        server_command=final_cmd,
        status=status,
        as_json=as_json,
        cli_now=cli_now,
        max_rpm=max_rpm,
        max_notebooks=max_notebooks,
        call_timeout=call_timeout,
    )


def _emit_error(code: str, *, as_json: bool) -> None:
    if as_json:
        sys.stdout.write(json.dumps({"ok": False, "reason": code}, ensure_ascii=False) + "\n")
    else:
        sys.stderr.write(f"error: {code}\n")


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for ``memfw-notebook-sync``."""

    args_list = list(sys.argv[1:] if argv is None else argv)
    as_json = _has_top_level_json_flag(args_list)
    server_exit_stats: tuple[int, int | None] | None = None

    def _record_server_exit(stderr_bytes: int, proc_exit_code: int | None) -> None:
        nonlocal server_exit_stats
        server_exit_stats = (stderr_bytes, proc_exit_code)

    try:
        parsed = parse_argv(args_list)
        as_json = parsed.as_json
        # Validate testing clock upfront so invalid --now fails closed with bad_args.
        resolve_testing_now(cli_now=parsed.cli_now, env_var=None, env=os.environ)

        def _now() -> datetime:
            return resolve_testing_now(cli_now=parsed.cli_now, env_var=None, env=os.environ)

        if parsed.status:
            code, payload = format_status(parsed.snapshot_dir, now_fn=_now)
            sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
            return code

        meta = run_sync(
            parsed.snapshot_dir,
            parsed.server_command,
            max_rpm=parsed.max_rpm,
            max_notebooks=parsed.max_notebooks,
            call_timeout=parsed.call_timeout,
            now_fn=_now,
            on_server_exit=_record_server_exit,
        )
        summary = {
            "ok": True,
            "schema_version": meta.schema_version,
            "synced_at": meta.synced_at,
            "notebook_count": meta.notebook_count,
            "source_count": meta.source_count,
            "truncated": meta.truncated,
        }
        sys.stdout.write(json.dumps(summary, ensure_ascii=False) + "\n")
        return EXIT_OK
    except ValueError:
        _emit_error("bad_args", as_json=as_json)
        return EXIT_BAD_ARGS
    except SnapshotError as exc:
        _emit_error(exc.code, as_json=as_json)
        return EXIT_TEMPFAIL if exc.code == "lock_busy" else EXIT_ERROR
    except McpSyncError as exc:
        _emit_error(exc.code, as_json=as_json)
        return EXIT_ERROR
    except Exception:
        _emit_error("sync_error", as_json=as_json)
        return EXIT_ERROR
    finally:
        if server_exit_stats is not None:
            stderr_bytes, proc_exit_code = server_exit_stats
            if stderr_bytes > 0 or (proc_exit_code is not None and proc_exit_code != 0):
                sys.stderr.write(
                    f"server_stderr: bytes={stderr_bytes} exit_code={proc_exit_code}\n"
                )


__all__ = [
    "DEFAULT_CALL_TIMEOUT",
    "DEFAULT_MAX_NOTEBOOKS",
    "DEFAULT_MAX_RPM",
    "EXIT_BAD_ARGS",
    "EXIT_ERROR",
    "EXIT_NO_SNAPSHOT",
    "EXIT_OK",
    "EXIT_TEMPFAIL",
    "MAX_PAGES_PER_LIST",
    "MAX_PAGE_SIZE",
    "MAX_RATE_LIMIT_RETRIES",
    "RateLimiter",
    "SyncArgs",
    "format_status",
    "main",
    "parse_argv",
    "run_sync",
]
