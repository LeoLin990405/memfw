"""Hardened MCP stdio client (pure Python stdlib, zero network imports)."""

from __future__ import annotations

import json
import math
import os
import queue
import re
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Any

from .errors import McpStdioError
from .parsing import ToolResult, extract_tool_payload, parse_stdio_frame

PROTOCOL_VERSION = "2025-06-18"
MAX_LINE_BYTES = 8 << 20
READ_QUEUE = 16
WRITE_QUEUE = 64
MAX_SERVER_REQUESTS = 32

#: Minimal inherited environment variables kept when ``strict_allowlist=True``.
_SAFE_INHERITED_ENV = frozenset(
    {"PATH", "HOME", "LANG", "LC_ALL", "PYTHONPATH", "VIRTUAL_ENV", "SYSTEMROOT"}
)
#: Environment variables that ``extra`` is never allowed to override.
FIXED_ENV = frozenset({"PATH", "HOME", "TMPDIR"})
#: Variables stripped from both inherited and caller-supplied child environments.
_DROP_ENV = re.compile(
    r"(?i)^("
    r".*_proxy|all_proxy|no_proxy"
    r"|.*_key|.*_token|.*_secret|.*password.*|.*passwd.*"
    r"|.*_auth.*|.*_credential.*|.*_cookie.*|.*_private.*"
    r"|deepseek_.*|openai_.*|anthropic_.*|gemini_.*|google_api_.*"
    r"|aws_.*|azure_.*|gcp_.*|gh_.*|github_.*|gitlab_.*|pypi_.*|ssh_.*|gpg_.*|netrc"
    r")$"
)
_SAFE_NAME_RE = re.compile(r"[^0-9A-Za-z._+-]")


def _validate_positive_timeout(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise McpStdioError("invalid_timeout")
    as_float = float(value)
    if not math.isfinite(as_float) or as_float <= 0.0:
        raise McpStdioError("invalid_timeout")
    return as_float


def scrub_child_env(
    extra: Mapping[str, str] | None = None,
    *,
    tmpdir: Path | None = None,
    strict_allowlist: bool = False,
) -> dict[str, str]:
    """Build a scrubbed environment for a child MCP server process.

    By default inherits non-sensitive environment variables (allowing local
    runtime caches and non-secret test server settings) while stripping all
    proxy, credential, secret, auth, and cloud/provider variables from both
    inherited and caller-supplied entries. When ``strict_allowlist=True``,
    retains only baseline variables (``PATH``, ``HOME``, ``LANG``, ``LC_ALL``,
    ``PYTHONPATH``, ``VIRTUAL_ENV``, ``SYSTEMROOT``) before applying ``extra``.
    ``extra`` can never override ``PATH``, ``HOME``, or ``TMPDIR``.
    """

    if strict_allowlist:
        env = {k: v for k, v in os.environ.items() if k in _SAFE_INHERITED_ENV}
    else:
        env = {k: v for k, v in os.environ.items() if not _DROP_ENV.match(k)}
    if tmpdir is not None:
        env["TMPDIR"] = str(tmpdir)
    for key, value in (extra or {}).items():
        key_str = str(key)
        if key_str.upper() in FIXED_ENV:
            continue
        env[key_str] = str(value)
    return {k: v for k, v in env.items() if not _DROP_ENV.match(k)}


@dataclass(frozen=True, slots=True)
class McpStdioConfig:
    """Immutable configuration for :class:`McpStdioClient`."""

    command: tuple[str, ...]
    env: Mapping[str, str] = field(default_factory=dict)
    tmpdir: Path | None = None
    client_name: str = "memfw-mcp-stdio"
    client_version: str = "0.1.0"
    initialize_timeout: float = 30.0
    default_timeout: float = 120.0
    total_timeout: float | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.command, Sequence)
            or isinstance(self.command, str | bytes)
            or not self.command
            or not all(isinstance(part, str) and "\x00" not in part for part in self.command)
            or not self.command[0].strip()
        ):
            raise McpStdioError("bad_mcp_command")
        object.__setattr__(self, "command", tuple(self.command))

        if not isinstance(self.env, Mapping):
            raise McpStdioError("bad_mcp_command")
        frozen_env = MappingProxyType({str(k): str(v) for k, v in self.env.items()})
        object.__setattr__(self, "env", frozen_env)

        init_t = _validate_positive_timeout(self.initialize_timeout)
        default_t = _validate_positive_timeout(self.default_timeout)
        total_t = (
            None if self.total_timeout is None else _validate_positive_timeout(self.total_timeout)
        )
        object.__setattr__(self, "initialize_timeout", init_t)
        object.__setattr__(self, "default_timeout", default_t)
        object.__setattr__(self, "total_timeout", total_t)


class McpStdioClient:
    """Hardened JSON-RPC 2.0 MCP client over a child process's stdin/stdout.

    Creating an instance performs no I/O; call :meth:`start` or enter the
    context manager to launch the child process and run the MCP handshake
    (``initialize`` followed by ``notifications/initialized``; ``tools/list``
    is never sent automatically).
    """

    def __init__(self, config: McpStdioConfig) -> None:
        self._config = config
        self._proc: subprocess.Popen[bytes] | None = None
        self._closed = threading.Event()
        self._close_done = False
        self._was_started = False
        self._ready = False
        self._lines: queue.Queue[bytes | None] = queue.Queue(maxsize=READ_QUEUE)
        self._out: queue.Queue[bytes | None] = queue.Queue(maxsize=WRITE_QUEUE)
        self._write_failed = threading.Event()
        self._timed_out = threading.Event()
        self._reader: threading.Thread | None = None
        self._writer: threading.Thread | None = None
        self._watchdog: threading.Timer | None = None
        self._deadline: float | None = None
        self._next_id = 0
        self.server_name: str = "unknown"
        self.server_version: str = "unknown"

    def __repr__(self) -> str:
        return f"McpStdioClient(server_name={self.server_name!r}, started={self.started})"

    @property
    def config(self) -> McpStdioConfig:
        return self._config

    @property
    def started(self) -> bool:
        return self._ready and not self._closed.is_set()

    def start(self) -> McpStdioClient:
        """Spawn the child server process and complete the MCP handshake."""

        if self._closed.is_set():
            raise McpStdioError("mcp_closed")
        if self._ready:
            return self

        self._was_started = True
        self._deadline = (
            None
            if self._config.total_timeout is None
            else time.monotonic() + self._config.total_timeout
        )
        env = scrub_child_env(self._config.env, tmpdir=self._config.tmpdir)
        try:
            proc = subprocess.Popen(  # noqa: S603 - operator-configured command
                list(self._config.command),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
        except OSError:
            raise McpStdioError("mcp_start_failed") from None

        self._proc = proc
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._writer = threading.Thread(target=self._write, daemon=True)
        self._reader.start()
        self._writer.start()

        if self._deadline is not None:
            delay = max(0.0, self._deadline - time.monotonic())
            self._watchdog = threading.Timer(delay, self._on_total_timeout)
            self._watchdog.daemon = True
            self._watchdog.start()

        try:
            init = self._request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {
                        "name": self._config.client_name,
                        "version": self._config.client_version,
                    },
                },
                timeout=self._config.initialize_timeout,
            )
            info = init.get("serverInfo") if isinstance(init, Mapping) else None
            if isinstance(info, Mapping):
                raw_name = info.get("name")
                if isinstance(raw_name, str):
                    self.server_name = _SAFE_NAME_RE.sub("", raw_name)[:64] or "unknown"
                raw_version = info.get("version")
                if isinstance(raw_version, str):
                    self.server_version = _SAFE_NAME_RE.sub("", raw_version)[:32] or "unknown"
            self._notify("notifications/initialized", timeout=self._config.initialize_timeout)
            self._ready = True
        except BaseException:
            self.close()
            raise
        return self

    def __enter__(self) -> McpStdioClient:
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> ToolResult:
        """Invoke ``tools/call`` and return a normalized :class:`ToolResult`."""

        if not self._was_started:
            raise McpStdioError("mcp_not_started", tool=name)
        if self._closed.is_set():
            raise McpStdioError("mcp_closed", tool=name)
        if not self._ready:
            raise McpStdioError("mcp_not_started", tool=name)

        effective_timeout = (
            self._config.default_timeout
            if timeout is None
            else _validate_positive_timeout(timeout)
        )
        raw = self._request(
            "tools/call",
            {"name": name, "arguments": dict(arguments or {})},
            timeout=effective_timeout,
            tool=name,
        )
        return extract_tool_payload(raw, tool=name)

    # -- internals -----------------------------------------------------------------

    def _on_total_timeout(self) -> None:
        self._timed_out.set()
        self._kill()

    def _kill(self) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def _read(self) -> None:
        proc = self._proc
        assert proc is not None
        stdout = proc.stdout
        assert stdout is not None
        try:
            while not self._closed.is_set():
                line = stdout.readline(MAX_LINE_BYTES + 1)
                if not line:
                    break
                while not self._closed.is_set():
                    try:
                        self._lines.put(line, timeout=0.2)
                        break
                    except queue.Full:
                        continue
        except (OSError, ValueError):
            pass
        while not self._closed.is_set():
            try:
                self._lines.put(None, timeout=0.2)
                break
            except queue.Full:
                continue

    def _write(self) -> None:
        proc = self._proc
        assert proc is not None
        stdin = proc.stdin
        assert stdin is not None
        while True:
            data = self._out.get()
            if data is None:
                return
            try:
                stdin.write(data)
                stdin.flush()
            except (OSError, ValueError):
                self._write_failed.set()
                return

    def _gone(self) -> str:
        if self._timed_out.is_set():
            return "mcp_timeout"
        if self._deadline is not None and time.monotonic() >= self._deadline:
            return "mcp_timeout"
        return "mcp_closed"

    def _compute_until(self, timeout: float) -> float:
        until = time.monotonic() + timeout
        if self._deadline is not None:
            until = min(until, self._deadline)
        return until

    def _send(
        self,
        message: Mapping[str, Any],
        *,
        until: float,
        tool: str | None = None,
    ) -> None:
        if self._timed_out.is_set():
            raise McpStdioError("mcp_timeout", tool=tool)
        if self._write_failed.is_set():
            raise McpStdioError(self._gone(), tool=tool)
        data = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        left = until - time.monotonic()
        if left <= 0:
            raise McpStdioError("mcp_timeout", tool=tool)
        try:
            self._out.put(data, timeout=left)
        except queue.Full:
            raise McpStdioError("mcp_timeout", tool=tool) from None

    def _notify(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float,
    ) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = dict(params)
        self._send(message, until=self._compute_until(timeout))

    def _answer(
        self,
        message: Mapping[str, Any],
        *,
        until: float,
        tool: str | None = None,
    ) -> None:
        if message.get("method") == "ping":
            self._send(
                {"jsonrpc": "2.0", "id": message["id"], "result": {}},
                until=until,
                tool=tool,
            )
        else:
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {"code": -32601, "message": "method not found"},
                },
                until=until,
                tool=tool,
            )

    def _request(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        timeout: float,
        tool: str | None = None,
    ) -> Any:
        self._next_id += 1
        ident = self._next_id
        until = self._compute_until(timeout)
        self._send(
            {"jsonrpc": "2.0", "id": ident, "method": method, "params": dict(params)},
            until=until,
            tool=tool,
        )
        answered = 0
        while True:
            left = until - time.monotonic()
            if left <= 0:
                raise McpStdioError("mcp_timeout", tool=tool)
            try:
                line = self._lines.get(timeout=left)
            except queue.Empty:
                raise McpStdioError("mcp_timeout", tool=tool) from None
            if line is None:
                raise McpStdioError(self._gone(), tool=tool)
            if len(line) > MAX_LINE_BYTES:
                raise McpStdioError("mcp_message_too_large", tool=tool)
            message = parse_stdio_frame(line)
            if message is None:
                continue
            if "method" in message and "id" in message:
                answered += 1
                if answered > MAX_SERVER_REQUESTS:
                    raise McpStdioError("mcp_flood", tool=tool)
                self._answer(message, until=until, tool=tool)
                continue
            if message.get("id") != ident:
                continue
            if "error" in message:
                err_obj = message.get("error")
                raw_code = err_obj.get("code") if isinstance(err_obj, Mapping) else None
                rpc_code: int | None = raw_code if type(raw_code) is int else None
                raise McpStdioError("mcp_error", tool=tool, rpc_code=rpc_code)
            return message.get("result")

    def _group_alive(self) -> bool:
        proc = self._proc
        if proc is None:
            return False
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return False
        except (PermissionError, OSError):
            return True
        return True

    def _wait_group(self, seconds: float) -> bool:
        proc = self._proc
        assert proc is not None
        until = time.monotonic() + seconds
        while True:
            try:
                proc.wait(timeout=0)
            except subprocess.TimeoutExpired:
                pass
            if not self._group_alive():
                return True
            if time.monotonic() >= until:
                return False
            time.sleep(0.02)

    def close(self) -> None:
        """Stop the child server and its entire process group (idempotent).

        Closes stdin for graceful shutdown, then sends ``SIGTERM`` followed by
        ``SIGKILL`` to the process group if anything remains alive. Raises
        :class:`McpStdioError` ``mcp_orphans`` if the process group refuses to
        exit.
        """

        self._closed.set()
        self._ready = False
        if self._watchdog is not None:
            self._watchdog.cancel()
        if self._proc is None or self._close_done:
            return

        proc = self._proc
        try:
            self._out.put_nowait(None)
        except queue.Full:
            pass
        if self._writer is not None:
            self._writer.join(timeout=1.0)
            if self._writer.is_alive():
                self._kill()
                self._writer.join(timeout=2.0)

        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass

        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass

        empty = not self._group_alive()
        for sig, wait_s in ((signal.SIGTERM, 1.5), (signal.SIGKILL, 5.0)):
            if empty:
                break
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                empty = True
                break
            except (PermissionError, OSError):
                pass
            empty = self._wait_group(wait_s)

        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        if self._reader is not None:
            self._reader.join(timeout=1.0)

        if not empty:
            raise McpStdioError("mcp_orphans")
        self._close_done = True


def create_mcp_client(config: McpStdioConfig) -> McpStdioClient:
    """Create a configured :class:`McpStdioClient` without performing any I/O."""

    return McpStdioClient(config)


__all__ = [
    "FIXED_ENV",
    "MAX_LINE_BYTES",
    "MAX_SERVER_REQUESTS",
    "PROTOCOL_VERSION",
    "READ_QUEUE",
    "WRITE_QUEUE",
    "McpStdioClient",
    "McpStdioConfig",
    "create_mcp_client",
    "scrub_child_env",
]
