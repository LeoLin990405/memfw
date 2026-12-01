"""Persistent HTTP/1.1 keep-alive and isolated subprocess JSON transports (stdlib only).

Security invariants enforced here:
- HTTP/HTTPS never uses ``urllib.request`` and never reads proxy env vars.
- Subprocess JSON never places payloads or queries in ``argv``, strips all 8
  proxy environment variables, enforces ``shell=False`` and ``start_new_session=True``,
  and terminates the full process group on timeout or stdout overflow.
- Redirects (3xx) are refused without following ``Location``.
- All responses are bounded to ``max_response_bytes`` (default 4 MiB) and
  by a whole-call wall-clock watchdog deadline.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import signal
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    "DEFAULT_MAX_RESPONSE_BYTES",
    "PROXY_ENV_VARS",
    "HttpResponse",
    "PersistentHttpTransport",
    "RemoteTransportError",
    "SubprocessJsonTransport",
]

DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024  # 4 MiB
_READ_CHUNK_BYTES = 65536

PROXY_ENV_VARS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "FTP_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "ftp_proxy",
)

_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
_HEADER_NAME_RE = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_SECRET_HEADER_NAMES = frozenset({"x-memfw-token", "authorization"})
_SUBPROCESS_SAFE_ERROR_CODES = frozenset(
    {
        "bad_request",
        "unauthorized",
        "rate_limited",
        "forbidden_collection",
        "embedder_mismatch",
        "semantic_unavailable",
        "authority_stale",
        "index_stale",
        "upstream_error",
        "unreachable",
        "bad_response",
        "timeout",
    }
)


class RemoteTransportError(Exception):
    """Fixed-code transport failure (never contains response text or tokens)."""

    def __init__(self, code: str, *, status: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """Bounded HTTP response with lowercased header names."""

    status: int
    headers: dict[str, str]
    body: bytes

    @property
    def content_type(self) -> str:
        """Lowercased ``Content-Type`` header value, or empty string."""
        return self.headers.get("content-type", "")


class _ResponseTooLarge(Exception):
    """Internal sentinel raised when a response exceeds ``max_response_bytes``."""


def _active_socket(
    conn: http.client.HTTPConnection | None,
    resp: http.client.HTTPResponse | None = None,
) -> socket.socket | None:
    """Best-effort lookup of the live socket beneath ``conn`` or ``resp``."""
    if conn is not None and isinstance(conn.sock, socket.socket):
        return conn.sock
    if resp is not None:
        raw = getattr(getattr(resp, "fp", None), "raw", None)
        raw_sock = getattr(raw, "_sock", None)
        if isinstance(raw_sock, socket.socket):
            return raw_sock
    return None


def _is_valid_header_name(name: object) -> bool:
    return isinstance(name, str) and bool(name) and _HEADER_NAME_RE.fullmatch(name) is not None


def _is_valid_header_value(value: object) -> bool:
    if not isinstance(value, str):
        return False
    for ch in value:
        code = ord(ch)
        # Printable ASCII + RFC 9110 obs-text; reject C0/DEL/C1 controls.
        if not ((32 <= code <= 126) or (160 <= code <= 255)):
            return False
    return True


def _build_request_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if headers:
        for key, value in headers.items():
            out[key] = value
    if not any(isinstance(key, str) and key.lower() == "connection" for key in out):
        out["Connection"] = "keep-alive"
    return out


def _status_allowed(
    status: int,
    *,
    allow_missing: bool,
    allow_client_error: bool,
) -> bool:
    if 200 <= status < 300:
        return True
    if allow_missing and status == 404:
        return True
    return allow_client_error and 400 <= status < 500 and status not in (401, 403, 429)


def _status_error(status: int) -> RemoteTransportError:
    if status == 400:
        return RemoteTransportError("bad_request", status=status)
    if status in (401, 403):
        return RemoteTransportError("unauthorized", status=status)
    if status == 429:
        return RemoteTransportError("rate_limited", status=status)
    if 500 <= status < 600:
        return RemoteTransportError("upstream_error", status=status)
    return RemoteTransportError(f"http_{status}", status=status)


def _read_http_body(
    resp: http.client.HTTPResponse,
    conn: http.client.HTTPConnection,
    *,
    max_response_bytes: int,
    deadline: float,
) -> bytes:
    """Read an HTTP response body in bounded chunks within ``deadline``."""
    chunks: list[bytes] = []
    total = 0
    read_fn = getattr(resp, "read1", None) or resp.read
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError
        sock = _active_socket(conn, resp)
        if sock is not None:
            try:
                sock.settimeout(max(0.01, rem))
            except OSError:
                pass
        chunk = read_fn(min(_READ_CHUNK_BYTES, max_response_bytes + 1 - total))
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > max_response_bytes:
            raise _ResponseTooLarge
        chunks.append(bytes(chunk))


def _map_transport_exception(exc: BaseException, *, timed_out: bool) -> RemoteTransportError:
    if timed_out or isinstance(exc, TimeoutError):
        return RemoteTransportError("timeout")
    if isinstance(exc, _ResponseTooLarge):
        return RemoteTransportError("response_too_large")
    if isinstance(exc, ssl.SSLError):
        return RemoteTransportError("tls_error")
    return RemoteTransportError("unreachable")


class PersistentHttpTransport:
    """Thread-safe persistent HTTP(S)/1.1 transport with deadline watchdog and no proxy use."""

    def __init__(
        self,
        scheme: str,
        host: str,
        port: int,
        *,
        timeout_seconds: float = 3.0,
        tls_verify: bool = True,
        ca_file: str = "",
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        if scheme not in {"http", "https"}:
            raise ValueError("scheme must be 'http' or 'https'")
        host_clean = host.strip()
        if host_clean.startswith("[") and host_clean.endswith("]"):
            host_clean = host_clean[1:-1]
        if not host_clean:
            raise ValueError("host must not be empty")
        if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
            raise ValueError("port must be an integer in 1..65535")
        if (
            not isinstance(timeout_seconds, (int, float))
            or isinstance(timeout_seconds, bool)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a positive finite number")
        if (
            isinstance(max_response_bytes, bool)
            or not isinstance(max_response_bytes, int)
            or max_response_bytes <= 0
        ):
            raise ValueError("max_response_bytes must be a positive integer")

        self.scheme = scheme
        self.host = host_clean
        self.port = port
        self.timeout_seconds = float(timeout_seconds)
        self.tls_verify = bool(tls_verify)
        self.ca_file = ca_file
        self.max_response_bytes = max_response_bytes

        self._ssl_context: ssl.SSLContext | None = None
        if self.scheme == "https":
            if self.tls_verify:
                ctx = ssl.create_default_context(cafile=ca_file or None)
                ctx.check_hostname = True
                ctx.verify_mode = ssl.CERT_REQUIRED
            else:
                ctx = ssl._create_unverified_context()
            self._ssl_context = ctx

        self._lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None

    def __repr__(self) -> str:
        return f"PersistentHttpTransport({self.scheme!r}, {self.host!r}, {self.port})"

    def __enter__(self) -> PersistentHttpTransport:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _close_conn_locked(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except (OSError, ValueError):
                pass

    def _validate_headers_locked(self, headers: Mapping[str, str]) -> None:
        for key, value in headers.items():
            if not _is_valid_header_name(key) or not _is_valid_header_value(value):
                self._close_conn_locked()
                code = (
                    "unauthorized"
                    if isinstance(key, str) and key.lower() in _SECRET_HEADER_NAMES
                    else "bad_request"
                )
                raise RemoteTransportError(code) from None

    def close(self) -> None:
        """Safely close and clear any cached persistent connection."""
        with self._lock:
            self._close_conn_locked()

    def _new_connection(self, timeout: float) -> http.client.HTTPConnection:
        if self.scheme == "https":
            return http.client.HTTPSConnection(
                self.host,
                self.port,
                timeout=timeout,
                context=self._ssl_context,
            )
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)

    def _acquire_connection_locked(self, timeout: float) -> tuple[http.client.HTTPConnection, bool]:
        conn = self._conn
        if conn is not None and conn.sock is not None:
            conn.timeout = timeout
            try:
                conn.sock.settimeout(timeout)
                return conn, True
            except OSError:
                self._close_conn_locked()
        else:
            self._close_conn_locked()
        fresh = self._new_connection(timeout)
        self._conn = fresh
        return fresh, False

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        timeout_seconds: float | None = None,
        allow_missing: bool = False,
        allow_client_error: bool = False,
    ) -> HttpResponse:
        """Execute one bounded HTTP request, reusing keep-alive connections safely."""
        norm_method = method.strip().upper()
        if not norm_method:
            raise ValueError("method must not be empty")
        norm_path = path or "/"
        if not norm_path.startswith("/"):
            raise ValueError("path must start with '/'")

        eff_timeout = self.timeout_seconds if timeout_seconds is None else float(timeout_seconds)
        if not math.isfinite(eff_timeout):
            raise ValueError("timeout_seconds must be finite")
        if eff_timeout <= 0:
            raise RemoteTransportError("timeout")

        is_idempotent = norm_method in _IDEMPOTENT_METHODS
        req_headers = _build_request_headers(headers)
        deadline = time.monotonic() + eff_timeout

        rem_lock = deadline - time.monotonic()
        if rem_lock <= 0 or not self._lock.acquire(timeout=rem_lock):
            raise RemoteTransportError("timeout")

        try:
            return self._request_locked(
                norm_method,
                norm_path,
                headers=req_headers,
                body=body,
                deadline=deadline,
                is_idempotent=is_idempotent,
                allow_missing=allow_missing,
                allow_client_error=allow_client_error,
            )
        finally:
            self._lock.release()

    def _request_locked(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str],
        body: bytes | None,
        deadline: float,
        is_idempotent: bool,
        allow_missing: bool,
        allow_client_error: bool,
    ) -> HttpResponse:
        rem = deadline - time.monotonic()
        if rem <= 0:
            self._close_conn_locked()
            raise RemoteTransportError("timeout")

        self._validate_headers_locked(headers)

        timed_out = threading.Event()
        state_lock = threading.Lock()
        state: dict[str, Any] = {"conn": None, "sock": None, "done": False}

        def abort() -> None:
            with state_lock:
                if state["done"]:
                    return
                timed_out.set()
                target_conn: http.client.HTTPConnection | None = state["conn"]
                target_sock: socket.socket | None = state["sock"]
            sock = _active_socket(target_conn) or target_sock
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass

        timer = threading.Timer(max(0.001, rem), abort)
        timer.daemon = True
        timer.start()

        try:
            for attempt in (0, 1):
                rem = deadline - time.monotonic()
                if rem <= 0 or timed_out.is_set():
                    self._close_conn_locked()
                    raise RemoteTransportError("timeout")

                conn, was_reused = self._acquire_connection_locked(max(0.01, rem))
                with state_lock:
                    state["conn"] = conn
                    state["sock"] = conn.sock

                value_error_code: str | None = None
                try:
                    if conn.sock is None:
                        conn.connect()
                        with state_lock:
                            state["sock"] = conn.sock
                        rem = deadline - time.monotonic()
                        if rem <= 0 or timed_out.is_set():
                            self._close_conn_locked()
                            raise RemoteTransportError("timeout")
                        if conn.sock is not None:
                            conn.sock.settimeout(max(0.01, rem))
                    conn.request(method, path, body=body, headers=headers)
                    resp = conn.getresponse()
                except (
                    http.client.RemoteDisconnected,
                    ConnectionResetError,
                    BrokenPipeError,
                    ConnectionAbortedError,
                ):
                    self._close_conn_locked()
                    if timed_out.is_set():
                        raise RemoteTransportError("timeout") from None
                    if attempt == 0 and (was_reused or is_idempotent):
                        continue
                    raise RemoteTransportError("unreachable") from None
                except (TimeoutError, ssl.SSLError, OSError, http.client.HTTPException) as exc:
                    self._close_conn_locked()
                    raise _map_transport_exception(exc, timed_out=timed_out.is_set()) from None
                except ValueError:
                    self._close_conn_locked()
                    value_error_code = "timeout" if timed_out.is_set() else "bad_request"
                if value_error_code is not None:
                    raise RemoteTransportError(value_error_code) from None

                try:
                    with state_lock:
                        state["sock"] = _active_socket(conn, resp) or state["sock"]
                    resp_obj = self._read_checked_response(
                        resp,
                        conn,
                        method=method,
                        deadline=deadline,
                        timed_out=timed_out,
                        allow_missing=allow_missing,
                        allow_client_error=allow_client_error,
                    )
                except BaseException:
                    try:
                        resp.close()
                    except (OSError, ValueError):
                        pass
                    self._close_conn_locked()
                    raise

                will_close = bool(resp.will_close)
                try:
                    resp.close()
                except (OSError, ValueError):
                    will_close = True
                if will_close:
                    self._close_conn_locked()

                with state_lock:
                    state["done"] = True
                    did_timeout = timed_out.is_set()
                timer.cancel()
                if did_timeout:
                    self._close_conn_locked()
                    raise RemoteTransportError("timeout")
                return resp_obj

            raise RemoteTransportError("unreachable")  # pragma: no cover
        finally:
            with state_lock:
                state["done"] = True
            timer.cancel()

    def _read_checked_response(
        self,
        resp: http.client.HTTPResponse,
        conn: http.client.HTTPConnection,
        *,
        method: str,
        deadline: float,
        timed_out: threading.Event,
        allow_missing: bool,
        allow_client_error: bool,
    ) -> HttpResponse:
        status = int(resp.status)
        lower_headers = {k.lower(): v for k, v in resp.getheaders()}

        if 300 <= status < 400:
            raise RemoteTransportError("redirect_refused", status=status)

        if not _status_allowed(
            status,
            allow_missing=allow_missing,
            allow_client_error=allow_client_error,
        ):
            raise _status_error(status)

        declared = lower_headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > self.max_response_bytes:
                    raise RemoteTransportError("response_too_large")
            except ValueError:
                pass

        try:
            resp_body = _read_http_body(
                resp,
                conn,
                max_response_bytes=self.max_response_bytes,
                deadline=deadline,
            )
        except (
            _ResponseTooLarge,
            TimeoutError,
            ssl.SSLError,
            OSError,
            http.client.HTTPException,
        ) as exc:
            raise _map_transport_exception(exc, timed_out=timed_out.is_set()) from None
        except (ValueError, AttributeError):
            if timed_out.is_set():
                raise RemoteTransportError("timeout") from None
            raise

        if timed_out.is_set():
            raise RemoteTransportError("timeout")

        if method != "HEAD" and status not in (204, 304) and resp.length not in (None, 0):
            raise RemoteTransportError("unreachable")

        return HttpResponse(status=status, headers=lower_headers, body=resp_body)


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _close_proc_pipes(proc: subprocess.Popen[bytes]) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _terminate_process_group(proc: subprocess.Popen[bytes], *, wait_term: float = 0.15) -> None:
    """Terminate a child process and its entire session/process group (0 leaked PIDs)."""
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass

    term_deadline = time.monotonic() + wait_term
    try:
        proc.wait(timeout=wait_term)
    except subprocess.TimeoutExpired:
        pass

    while _group_alive(pgid) and time.monotonic() < term_deadline:
        time.sleep(0.01)

    if proc.poll() is None or _group_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        kill_deadline = time.monotonic() + 0.2
        while _group_alive(pgid) and time.monotonic() < kill_deadline:
            time.sleep(0.005)

    _close_proc_pipes(proc)


def _abort_subprocess(proc: subprocess.Popen[bytes], *threads: threading.Thread) -> None:
    _terminate_process_group(proc)
    for thread in threads:
        thread.join(timeout=0.3)


def _extract_safe_error_code(stdout_bytes: bytes) -> str | None:
    """Return a fixed safe error code from stdout JSON if present, else ``None``."""
    if not stdout_bytes:
        return None
    try:
        loaded = json.loads(stdout_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    raw_code = loaded.get("error_code")
    if not isinstance(raw_code, str):
        err = loaded.get("error")
        if isinstance(err, str):
            raw_code = err
        elif isinstance(err, dict):
            raw_code = err.get("code")
    if isinstance(raw_code, str) and raw_code in _SUBPROCESS_SAFE_ERROR_CODES:
        return raw_code
    return None


class SubprocessJsonTransport:
    """One-shot JSON-over-stdin/stdout subprocess transport with proxy stripping."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        items = tuple(str(item) for item in argv)
        if not items or not items[0]:
            raise ValueError("argv must not be empty")
        if (
            isinstance(max_response_bytes, bool)
            or not isinstance(max_response_bytes, int)
            or max_response_bytes <= 0
        ):
            raise ValueError("max_response_bytes must be a positive integer")
        self.argv: tuple[str, ...] = items
        self.max_response_bytes = max_response_bytes

    def __repr__(self) -> str:
        return f"SubprocessJsonTransport({list(self.argv)!r})"

    def call(
        self,
        payload: Mapping[str, Any],
        *,
        timeout_seconds: float = 3.0,
    ) -> dict[str, Any]:
        """Run subprocess with UTF-8 JSON on stdin and bounded JSON object on stdout."""
        eff_timeout = float(timeout_seconds)
        if not math.isfinite(eff_timeout):
            raise ValueError("timeout_seconds must be finite")
        if eff_timeout <= 0:
            raise RemoteTransportError("timeout")

        body_obj = payload if isinstance(payload, dict) else dict(payload)
        data = json.dumps(body_obj, allow_nan=False, separators=(",", ":")).encode("utf-8")
        env = {key: value for key, value in os.environ.items() if key not in PROXY_ENV_VARS}

        try:
            proc = subprocess.Popen(
                list(self.argv),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                shell=False,
                close_fds=True,
                start_new_session=True,
            )
        except OSError:
            raise RemoteTransportError("unreachable") from None

        deadline = time.monotonic() + eff_timeout
        stdout_chunks: list[bytes] = []
        stdout_state: dict[str, bool] = {"overflow": False}

        def write_stdin() -> None:
            stdin = proc.stdin
            if stdin is None:
                return
            try:
                stdin.write(data)
                stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                try:
                    stdin.close()
                except (OSError, ValueError):
                    pass

        def read_stdout() -> None:
            stdout = proc.stdout
            if stdout is None:
                return
            total = 0
            try:
                while True:
                    to_read = min(_READ_CHUNK_BYTES, self.max_response_bytes + 1 - total)
                    chunk = stdout.read(to_read)
                    if not chunk:
                        return
                    total += len(chunk)
                    if total > self.max_response_bytes:
                        stdout_state["overflow"] = True
                        return
                    stdout_chunks.append(chunk)
            except (OSError, ValueError):
                pass

        def drain_stderr() -> None:
            stderr = proc.stderr
            if stderr is None:
                return
            try:
                while stderr.read(_READ_CHUNK_BYTES):
                    pass
            except (OSError, ValueError):
                pass

        writer = threading.Thread(target=write_stdin, daemon=True)
        reader = threading.Thread(target=read_stdout, daemon=True)
        err_drainer = threading.Thread(target=drain_stderr, daemon=True)
        writer.start()
        reader.start()
        err_drainer.start()

        try:
            rem = deadline - time.monotonic()
            reader.join(timeout=max(0.0, rem))
            if reader.is_alive():
                _abort_subprocess(proc, reader, writer, err_drainer)
                raise RemoteTransportError("timeout") from None

            if stdout_state["overflow"]:
                _abort_subprocess(proc, writer, err_drainer)
                raise RemoteTransportError("response_too_large") from None

            rem = deadline - time.monotonic()
            if rem <= 0:
                _abort_subprocess(proc, writer, err_drainer)
                raise RemoteTransportError("timeout") from None

            try:
                returncode = proc.wait(timeout=rem)
            except subprocess.TimeoutExpired:
                _abort_subprocess(proc, writer, err_drainer)
                raise RemoteTransportError("timeout") from None

            writer.join(timeout=0.2)
            err_drainer.join(timeout=0.2)
        finally:
            if proc.poll() is None:
                _terminate_process_group(proc)
            else:
                _close_proc_pipes(proc)

        stdout_bytes = b"".join(stdout_chunks)
        if len(stdout_bytes) > self.max_response_bytes:
            raise RemoteTransportError("response_too_large")

        if returncode != 0:
            code = _extract_safe_error_code(stdout_bytes)
            if code is not None:
                raise RemoteTransportError(code)
            if returncode == 255:
                raise RemoteTransportError("unreachable")
            raise RemoteTransportError("upstream_error")

        try:
            parsed = json.loads(stdout_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise RemoteTransportError("bad_response") from None
        if not isinstance(parsed, dict):
            raise RemoteTransportError("bad_response")
        return parsed
