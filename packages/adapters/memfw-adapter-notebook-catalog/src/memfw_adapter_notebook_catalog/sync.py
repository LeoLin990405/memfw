"""``memfw-notebook-sync`` CLI: rate-limited, fail-closed notebook catalog sync."""

from __future__ import annotations

import json
import math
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

from .mcp_client import McpStdioClient, McpSyncError
from .snapshot import (
    NotebookRecord,
    SnapshotError,
    SnapshotMeta,
    SourceRecord,
    acquire_sync_lock,
    parse_iso_utc,
    read_snapshot_meta,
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

_TOP_LEVEL_FLAGS = frozenset(
    {
        "--snapshot-dir",
        "--status",
        "--json",
        "--max-rpm",
        "--max-notebooks",
        "--call-timeout",
        "--server-command",
    }
)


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
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise McpSyncError("schema_mismatch")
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
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise McpSyncError("schema_mismatch")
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
    backoff_base: float = 0.2,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    now_fn: Callable[[], datetime] = _utc_now,
    jitter_fn: Callable[[], float] = _default_jitter,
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

        with McpStdioClient(server_command, call_timeout=call_timeout) as client:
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
            while True:
                nb_args: dict[str, Any] = {}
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
                    if next_nb_token is not None:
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
                while True:
                    src_args: dict[str, Any] = {"notebook": nb["name"]}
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
    now_fn: Callable[[], datetime] = _utc_now,
) -> tuple[int, dict[str, Any]]:
    """Inspect snapshot metadata and return ``(exit_code, payload)``."""

    try:
        meta = read_snapshot_meta(snapshot_dir)
    except SnapshotError as exc:
        if exc.code == "missing":
            return EXIT_NO_SNAPSHOT, {"exists": False}
        raise

    synced_dt = parse_iso_utc(meta.synced_at)
    now_dt = now_fn().astimezone(UTC)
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
    max_rpm: int = DEFAULT_MAX_RPM
    max_notebooks: int = DEFAULT_MAX_NOTEBOOKS
    call_timeout: float = DEFAULT_CALL_TIMEOUT


def _flag_name(token: str) -> str:
    return token.split("=", 1)[0] if "=" in token else token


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
                continue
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
        max_rpm=max_rpm,
        max_notebooks=max_notebooks,
        call_timeout=call_timeout,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for ``memfw-notebook-sync``."""

    args_list = list(sys.argv[1:] if argv is None else argv)
    try:
        parsed = parse_argv(args_list)
        if parsed.status:
            code, payload = format_status(parsed.snapshot_dir)
            sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
            return code
        meta = run_sync(
            parsed.snapshot_dir,
            parsed.server_command,
            max_rpm=parsed.max_rpm,
            max_notebooks=parsed.max_notebooks,
            call_timeout=parsed.call_timeout,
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
        sys.stderr.write("error: bad_args\n")
        return EXIT_BAD_ARGS
    except SnapshotError as exc:
        sys.stderr.write(f"error: {exc.code}\n")
        return EXIT_TEMPFAIL if exc.code == "lock_busy" else EXIT_ERROR
    except McpSyncError as exc:
        sys.stderr.write(f"error: {exc.code}\n")
        return EXIT_ERROR
    except Exception:
        sys.stderr.write("error: sync_error\n")
        return EXIT_ERROR


__all__ = [
    "DEFAULT_CALL_TIMEOUT",
    "DEFAULT_MAX_NOTEBOOKS",
    "DEFAULT_MAX_RPM",
    "EXIT_BAD_ARGS",
    "EXIT_ERROR",
    "EXIT_NO_SNAPSHOT",
    "EXIT_OK",
    "EXIT_TEMPFAIL",
    "MAX_RATE_LIMIT_RETRIES",
    "RateLimiter",
    "SyncArgs",
    "format_status",
    "main",
    "parse_argv",
    "run_sync",
]
