"""Stdlib-only NDJSON MCP stdio client restricted to read-only catalog tools."""

from __future__ import annotations

import json
import math
import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from types import TracebackType
from typing import Any

PROTOCOL_VERSION = "2025-06-18"
ALLOWED_READ_TOOLS = frozenset({"list_notebooks", "list_sources"})
MAX_LINE_BYTES = 8 * 1024 * 1024
_WRITE_QUEUE_SIZE = 64
_MAX_SERVER_REQUESTS = 64
_STDERR_CHUNK_BYTES = 4096
_RATE_LIMIT_TOKENS = ("429", "resource_exhausted")


class McpSyncError(RuntimeError):
    """MCP sync error carrying only a closed-vocabulary reason code."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _is_rate_limit_signal(payload: Any, _depth: int = 0) -> bool:
    """Return True if an MCP error payload signals HTTP 429 or RESOURCE_EXHAUSTED.

    Inspects the payload in-place without storing or returning raw server text.
    """

    if _depth > 6:
        return False
    if isinstance(payload, int) and not isinstance(payload, bool):
        return payload == 429
    if isinstance(payload, str):
        lowered = payload.lower()
        return any(token in lowered for token in _RATE_LIMIT_TOKENS)
    if isinstance(payload, Mapping):
        return any(_is_rate_limit_signal(val, _depth + 1) for val in payload.values())
    if isinstance(payload, list | tuple):
        return any(_is_rate_limit_signal(item, _depth + 1) for item in payload)
    return False


class McpStdioClient:
    """Minimal JSON-RPC 2.0 NDJSON client over a child MCP stdio server."""

    def __init__(self, command: Sequence[str], *, call_timeout: float = 30.0) -> None:
        if (
            not isinstance(command, Sequence)
            or isinstance(command, str | bytes)
            or not command
            or not all(isinstance(part, str) and bool(part) for part in command)
        ):
            raise McpSyncError("bad_args")
        if (
            isinstance(call_timeout, bool)
            or not isinstance(call_timeout, int | float)
            or not math.isfinite(call_timeout)
            or call_timeout <= 0
        ):
            raise McpSyncError("bad_args")

        self._command = tuple(command)
        self._call_timeout = float(call_timeout)
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        self._pending: dict[int, queue.Queue[dict[str, Any] | str]] = {}
        self._out: queue.Queue[bytes | None] = queue.Queue(maxsize=_WRITE_QUEUE_SIZE)
        self._closed = threading.Event()
        self._write_failed = threading.Event()
        self._fatal_code: str | None = None
        self._reader: threading.Thread | None = None
        self._writer: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        self._stderr_bytes = 0
        self._exit_code: int | None = None
        self._next_id = 0
        self._server_requests = 0

    def __repr__(self) -> str:
        return "McpStdioClient()"

    def __enter__(self) -> McpStdioClient:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    @property
    def stderr_bytes(self) -> int:
        """Return total byte count drained from server stderr (content is never stored)."""

        with self._lock:
            return self._stderr_bytes

    @property
    def exit_code(self) -> int | None:
        """Return the child server exit code once terminated, or ``None`` if unavailable."""

        with self._lock:
            return self._exit_code

    def start(self) -> None:
        """Spawn the configured MCP stdio server and start I/O threads."""

        if self._proc is not None:
            return
        self._closed.clear()
        self._write_failed.clear()
        with self._lock:
            self._fatal_code = None
            self._stderr_bytes = 0
            self._exit_code = None
        self._server_requests = 0
        self._out = queue.Queue(maxsize=_WRITE_QUEUE_SIZE)
        try:
            proc = subprocess.Popen(  # noqa: S603 - operator-configured command
                list(self._command),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                start_new_session=True,
            )
        except OSError:
            self._proc = None
            raise McpSyncError("process_error") from None

        self._proc = proc
        self._reader = threading.Thread(target=self._read_loop, args=(proc,), daemon=True)
        self._writer = threading.Thread(target=self._write_loop, args=(proc,), daemon=True)
        self._stderr_reader = threading.Thread(target=self._drain_stderr, args=(proc,), daemon=True)
        self._reader.start()
        self._writer.start()
        self._stderr_reader.start()

    def _fail_all_pending(self, code: str) -> None:
        with self._lock:
            if self._fatal_code is None:
                self._fatal_code = code
            pending = list(self._pending.values())
        for waiter in pending:
            try:
                waiter.put_nowait(code)
            except queue.Full:
                pass

    def _enqueue_write(self, message: Mapping[str, Any], *, timeout: float) -> None:
        if self._closed.is_set() or self._write_failed.is_set():
            raise McpSyncError("process_error")
        data = (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        try:
            self._out.put(data, timeout=max(0.01, timeout))
        except queue.Full:
            raise McpSyncError("timeout") from None

    def _write_loop(self, proc: subprocess.Popen[bytes]) -> None:
        if proc.stdin is None:
            return
        stdin = proc.stdin
        while True:
            data = self._out.get()
            if data is None:
                return
            try:
                stdin.write(data)
                stdin.flush()
            except (OSError, ValueError):
                self._write_failed.set()
                self._fail_all_pending("process_error")
                return

    def _drain_stderr(self, proc: subprocess.Popen[bytes]) -> None:
        """Drain child stderr and count bytes only; never decode, store, or forward content."""

        if proc.stderr is None:
            return
        stderr = proc.stderr
        try:
            while True:
                chunk = stderr.read(_STDERR_CHUNK_BYTES)
                if not chunk:
                    break
                with self._lock:
                    self._stderr_bytes += len(chunk)
        except (OSError, ValueError):
            pass

    def _answer_server_request(self, message: Mapping[str, Any]) -> None:
        self._server_requests += 1
        if self._server_requests > _MAX_SERVER_REQUESTS:
            self._fail_all_pending("process_error")
            self._closed.set()
            return
        if message.get("method") == "ping":
            reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"], "result": {}}
        else:
            reply = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": -32601, "message": "method not found"},
            }
        try:
            self._enqueue_write(reply, timeout=1.0)
        except McpSyncError:
            pass

    def _read_loop(self, proc: subprocess.Popen[bytes]) -> None:
        if proc.stdout is None:
            return
        stdout = proc.stdout
        try:
            while not self._closed.is_set():
                line = stdout.readline(MAX_LINE_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_LINE_BYTES:
                    self._fail_all_pending("process_error")
                    self._closed.set()
                    self._terminate_group(proc.pid, signal.SIGKILL)
                    return
                try:
                    message = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(message, dict):
                    continue
                if "method" in message and "id" in message:
                    self._answer_server_request(message)
                    continue
                req_id = message.get("id")
                if isinstance(req_id, int) and not isinstance(req_id, bool):
                    with self._lock:
                        waiter = self._pending.get(req_id)
                    if waiter is not None:
                        try:
                            waiter.put_nowait(message)
                        except queue.Full:
                            pass
        except (OSError, ValueError):
            pass
        finally:
            self._fail_all_pending("process_error")

    def _request(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if self._proc is None:
            raise McpSyncError("process_error")
        effective_timeout = self._call_timeout if timeout is None else float(timeout)
        waiter: queue.Queue[dict[str, Any] | str] = queue.Queue(maxsize=1)
        with self._lock:
            if self._fatal_code is not None or self._closed.is_set():
                raise McpSyncError(self._fatal_code or "process_error")
            self._next_id += 1
            req_id = self._next_id
            self._pending[req_id] = waiter

        try:
            self._enqueue_write(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": dict(params)},
                timeout=effective_timeout,
            )
            try:
                item = waiter.get(timeout=effective_timeout)
            except queue.Empty:
                raise McpSyncError("timeout") from None
            if isinstance(item, str):
                raise McpSyncError(item)
            return item
        finally:
            with self._lock:
                self._pending.pop(req_id, None)

    def initialize(self) -> dict[str, Any]:
        """Perform MCP ``initialize`` and send ``notifications/initialized``."""

        response = self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "memfw-notebook-sync", "version": "0.1.0"},
            },
            timeout=self._call_timeout,
        )
        if "error" in response:
            code = "rate_limited" if _is_rate_limit_signal(response["error"]) else "mcp_error"
            raise McpSyncError(code)
        result = response.get("result")
        if not isinstance(result, dict):
            raise McpSyncError("schema_mismatch")
        self._enqueue_write(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            timeout=self._call_timeout,
        )
        return result

    def call_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Invoke an allowlisted read-only MCP tool."""

        if tool_name not in ALLOWED_READ_TOOLS:
            raise McpSyncError("forbidden_tool")
        response = self._request(
            "tools/call",
            {"name": tool_name, "arguments": dict(arguments)},
            timeout=timeout,
        )
        if "error" in response:
            code = "rate_limited" if _is_rate_limit_signal(response["error"]) else "mcp_error"
            raise McpSyncError(code)
        result = response.get("result")
        if not isinstance(result, dict):
            raise McpSyncError("schema_mismatch")
        if result.get("isError") is True:
            code = "rate_limited" if _is_rate_limit_signal(result) else "mcp_error"
            raise McpSyncError(code)
        return result

    @staticmethod
    def _terminate_group(pgid: int, sig: signal.Signals) -> bool:
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return False
        except (PermissionError, OSError):
            return True
        return True

    @staticmethod
    def _group_alive(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except (PermissionError, OSError):
            return True
        return True

    def _wait_group(self, proc: subprocess.Popen[bytes], seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while True:
            try:
                proc.wait(timeout=0)
            except subprocess.TimeoutExpired:
                pass
            if not self._group_alive(proc.pid):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)

    def close(self) -> None:
        """Close pipes, terminate the child process group, and finalize stderr/exit stats."""

        self._closed.set()
        proc = self._proc
        self._proc = None
        if proc is None:
            return

        try:
            self._out.put_nowait(None)
        except queue.Full:
            pass
        if self._writer is not None:
            self._writer.join(timeout=0.5)
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass

        if self._group_alive(proc.pid):
            if self._terminate_group(proc.pid, signal.SIGTERM):
                if not self._wait_group(proc, 0.5):
                    self._terminate_group(proc.pid, signal.SIGKILL)
                    self._wait_group(proc, 1.0)
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass

        with self._lock:
            self._exit_code = proc.returncode

        if self._stderr_reader is not None:
            self._stderr_reader.join(timeout=0.5)
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except OSError:
                pass

        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        if self._reader is not None:
            self._reader.join(timeout=0.5)
        self._fail_all_pending("process_error")


__all__ = [
    "ALLOWED_READ_TOOLS",
    "MAX_LINE_BYTES",
    "McpStdioClient",
    "McpSyncError",
    "PROTOCOL_VERSION",
]
