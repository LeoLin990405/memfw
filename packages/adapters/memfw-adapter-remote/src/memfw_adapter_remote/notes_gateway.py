"""SSH-reachable QMD notes gateway built on ``memfw-adapter-remote`` transports.

Entry point for ``vault.yaml`` ``mcp.notes_gateway``::

    mcp:
      fleet_compat: true
      notes_gateway:
        factory: "memfw_adapter_remote.notes_gateway:notes_gateway_factory"
        options:
          backend: "qmd-http"
          transport: "ssh-tunnel"
          endpoint: "http://127.0.0.1:8181/mcp"
          collection: "notes"
        timeout_seconds: 5.0

Supports ``qmd-http`` over a loopback ``ssh-tunnel`` (reusing
:class:`PersistentHttpTransport` and Streamable HTTP MCP) and
``ssh-stdin-json`` (reusing :class:`SubprocessJsonTransport`).
Enforces the pinned gateway protocol:
- ``notes_gateway_factory(options: Mapping[str, Any]) -> RemoteNotesGateway``
- ``gateway.search(query: str, limit: int) -> list[dict[str, Any]]``
- ``gateway.read(path: str) -> str``
- ``gateway.close() -> None``
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, Final

import yaml

from ._ports import admits
from .config import VERSION, Settings, is_forbidden_collection, normalized_endpoint
from .provider import (
    _MCP_ACCEPT,
    MCP_PROTOCOL_VERSION,
    _check_response_collection,
    _decode_mcp_result,
    _finite_score,
    _has_control_chars,
    _has_unsafe_row_path,
    _mcp_path_for,
    _row_admitted,
    _row_collection_ok,
    _row_forbidden,
    _safe_relative_path,
    _scheme_names_forbidden_collection,
    _strip_qmd_collection,
)
from .transport import PersistentHttpTransport, RemoteTransportError, SubprocessJsonTransport

_MAX_NOTE_READ_BYTES: Final[int] = 300 * 1024
_MAX_NOTE_HEADER_BYTES: Final[int] = 64 * 1024
_MAX_FM_LINES: Final[int] = 200
_FORBIDDEN_PATH_CHARS: Final = ("?", "#", ";", "%", ":")
_ALLOWED_NOTES_BACKENDS: Final = frozenset({"qmd-http", "ssh-stdin-json"})
_PRIVACY_KEYS: Final = ("privacy", "privacy_class", "sensitivity")
_VALID_LEGACY_PRIVACY: Final = frozenset({"public", "shared", "local-private"})


class _UniqueSafeLoader(yaml.SafeLoader):
    """YAML safe loader rejecting duplicate mapping keys."""


def _construct_unique_mapping(
    loader: yaml.SafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, (str, int, float)) or isinstance(key, bool):
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "unsupported mapping key type",
                key_node.start_mark,
            )
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def _parse_legacy_privacy(raw: Any) -> str:
    if raw is None:
        return "local-private"
    if not isinstance(raw, str) or "\x00" in raw:
        raise ValueError("invalid legacy_privacy")
    norm = raw.strip().lower()
    if norm == "fleet":
        return "shared"
    if norm not in _VALID_LEGACY_PRIVACY:
        raise ValueError("invalid legacy_privacy")
    return norm


def _validate_read_path(path: Any) -> str:
    if not isinstance(path, str):
        raise ValueError("invalid note path")
    stripped = path.strip()
    if (
        not stripped
        or stripped.startswith(("/", "~", "-"))
        or _has_control_chars(stripped)
        or any(ch in stripped for ch in _FORBIDDEN_PATH_CHARS)
        or _has_unsafe_row_path(stripped)
        or _scheme_names_forbidden_collection(stripped)
    ):
        raise ValueError("invalid note path")
    if is_forbidden_collection(stripped):
        raise ValueError("forbidden_collection")
    # Search paths are already relative to the collection.
    rel = _safe_relative_path(stripped, collection="")
    if rel is None:
        raise ValueError("invalid note path")
    return rel


def _ssh_relative_path(path: Any, collection: str) -> str | None:
    """SSH ``path`` fields are relative unless explicitly qualified with a QMD URI."""

    if isinstance(path, str) and path.startswith("qmd://"):
        return _strip_qmd_collection(path, collection)
    relative = _safe_relative_path(path, collection="")
    # The same spelling can name a legacy collection-qualified reference.
    # Continue to reject its reserved namespace without rewriting the path.
    if relative is not None and is_forbidden_collection(relative.removeprefix(f"{collection}/")):
        return None
    return relative


def _http_detail_path(path: Any, collection: str) -> str | None:
    return _safe_relative_path(path, collection=collection)


def _empty_collection_file(file_value: Any) -> str | None:
    """Normalize a detail ``file`` when the SSH collection name is empty.

    ``qmd://<name>/<relative>`` keeps the relative path, then the same
    relative-path rule used for ``path`` decides whether it is the requested
    note. A value that does not yield that relative path fails closed.
    """

    if not isinstance(file_value, str) or not file_value:
        return None
    text = file_value
    if text.startswith("qmd://"):
        rest = text[len("qmd://") :]
        name, sep, relative = rest.partition("/")
        if not sep or not name or not relative or is_forbidden_collection(name):
            return None
        text = relative
    return _safe_relative_path(text, collection="")


def _enforce_detail_identity(
    src: Mapping[str, Any],
    *,
    collection: str,
    rel_path: str,
    normalize_path: Callable[[Any, str], str | None],
    allow_wrapper: bool = False,
) -> None:
    """Reject a detail payload that is not the requested relative path.

    Every present ``path`` and ``file`` is normalized by its transport rule
    and must equal the requested relative path. A detail with neither field
    is rejected too. An HTTP result may wrap that detail in
    ``structuredContent``. The wrapper is skipped only when this call is the
    outer result and the value is a mapping. Null and any other value are
    not a wrapper, so the missing path and file are ``path_mismatch``. SSH
    never skips. A configured collection still has to strip cleanly.
    """

    has_file = "file" in src
    has_path = "path" in src
    if not has_file and not has_path:
        wrapped = src.get("structuredContent")
        if allow_wrapper and isinstance(wrapped, Mapping):
            return
        raise RuntimeError("notes_read_failed:path_mismatch")
    if has_file:
        if collection:
            normalized_file = _strip_qmd_collection(src["file"], collection)
            if normalized_file is None:
                raise RuntimeError("notes_read_failed:collection_mismatch")
        else:
            normalized_file = _empty_collection_file(src["file"])
            if normalized_file is None:
                raise RuntimeError("notes_read_failed:path_mismatch")
        if normalized_file != rel_path:
            raise RuntimeError("notes_read_failed:path_mismatch")
    if has_path:
        normalized = normalize_path(src["path"], collection)
        if normalized is None:
            if collection:
                raise RuntimeError("notes_read_failed:collection_mismatch")
            raise RuntimeError("notes_read_failed:path_mismatch")
        if normalized != rel_path:
            raise RuntimeError("notes_read_failed:path_mismatch")


def _check_note_header_privacy(
    text: str, *, clearance: frozenset[str]
) -> None:
    """Fail-closed header privacy check before enforcing 300 KiB cap."""

    stripped_bom = text.lstrip("\ufeff")
    head_lines = (
        stripped_bom[:_MAX_NOTE_HEADER_BYTES]
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\u2028", "\n")
        .replace("\u2029", "\n")
        .split("\n")
    )
    if not head_lines:
        return
    if head_lines[0] != "---":
        if head_lines[0].strip() == "---":
            raise FileNotFoundError("not found")
        return
    closing_idx: int | None = None
    for idx in range(1, min(len(head_lines), _MAX_FM_LINES + 2)):
        if head_lines[idx] == "---":
            closing_idx = idx
            break
    if closing_idx is None:
        raise FileNotFoundError("not found")
    fm_text = "\n".join(head_lines[1:closing_idx])
    try:
        for token in yaml.scan(fm_text):
            if isinstance(token, (yaml.AliasToken, yaml.AnchorToken)):
                raise FileNotFoundError("not found")
        node = yaml.compose(fm_text, Loader=_UniqueSafeLoader) if fm_text.strip() else None
        if node is None:
            return
        if not isinstance(node, yaml.MappingNode) or node.flow_style:
            raise FileNotFoundError("not found")
        parsed = yaml.load(fm_text, Loader=_UniqueSafeLoader)
    except FileNotFoundError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise FileNotFoundError("not found") from exc
    if not isinstance(parsed, Mapping):
        raise FileNotFoundError("not found")
    if any(k in parsed for k in (*_PRIVACY_KEYS, "tags")):
        if not _row_admitted(parsed, tenant="", clearance=clearance):
            raise FileNotFoundError("not found")


def _extract_mcp_note_text(result: Mapping[str, Any]) -> str:
    sc = result.get("structuredContent")
    if isinstance(sc, Mapping):
        for key in ("content", "text", "body"):
            val = sc.get(key)
            if isinstance(val, str):
                return val
    content = result.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, Mapping) and block.get("type") == "text":
                txt = block.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        if parts:
            return "\n".join(parts)
    raise RuntimeError("notes_read_failed")


class RemoteNotesGateway:
    """Notes gateway for ``memfw-mcp --fleet-compat`` over ``qmd-http`` or ``ssh-stdin-json``."""

    def __init__(
        self,
        settings: Settings,
        *,
        legacy_privacy: str = "local-private",
    ) -> None:
        if settings.backend not in _ALLOWED_NOTES_BACKENDS:
            raise ValueError("unsupported_notes_backend")
        self.settings = settings
        self.legacy_privacy = legacy_privacy
        self._lock = threading.Lock()
        self._rpc_id = 0
        self._mcp_initialized = False
        self._mcp_session: str | None = None
        self._mcp_protocol = MCP_PROTOCOL_VERSION

        if settings.backend == "qmd-http":
            scheme, host_clean, port, base_path = normalized_endpoint(settings.endpoint)
            self._mcp_path = _mcp_path_for(base_path)
            self._http: PersistentHttpTransport | None = PersistentHttpTransport(
                scheme,
                host_clean,
                port,
                timeout_seconds=settings.timeout_seconds,
                tls_verify=settings.tls_verify,
                ca_file=settings.ca_file,
            )
            self._subprocess: SubprocessJsonTransport | None = None
        else:
            self._mcp_path = "/mcp"
            self._http = None
            self._subprocess = SubprocessJsonTransport(settings.ssh_argv)

    def __repr__(self) -> str:
        return (
            f"RemoteNotesGateway(backend={self.settings.backend!r}, "
            f"transport={self.settings.transport!r}, "
            f"collection={self.settings.collection!r})"
        )

    def close(self) -> None:
        """Close underlying HTTP keep-alive connection and clear MCP session state."""

        with self._lock:
            self._clear_mcp_session_locked()
            if self._http is not None:
                self._http.close()

    def _next_rpc_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id

    def _clear_mcp_session_locked(self) -> None:
        self._mcp_initialized = False
        self._mcp_session = None
        self._mcp_protocol = MCP_PROTOCOL_VERSION

    def _ensure_mcp_session_locked(self, *, deadline: float) -> None:
        if self._mcp_initialized:
            return
        if self._http is None:
            raise RemoteTransportError("unreachable")
        req_id = self._next_rpc_id()
        init_body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "memfw-adapter-remote", "version": VERSION},
                },
            },
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        try:
            resp = self._http.request(
                "POST",
                self._mcp_path,
                headers={"Content-Type": "application/json", "Accept": _MCP_ACCEPT},
                body=init_body,
                timeout_seconds=max(0.001, deadline - time.monotonic()),
            )
            if resp.status != 200:
                raise RemoteTransportError("bad_response", status=resp.status)
            result = _decode_mcp_result(resp, req_id)
            protocol = result.get("protocolVersion")
            self._mcp_protocol = (
                protocol if isinstance(protocol, str) and protocol else MCP_PROTOCOL_VERSION
            )
            session_id = resp.headers.get("mcp-session-id")
            self._mcp_session = (
                session_id if isinstance(session_id, str) and session_id else None
            )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RemoteTransportError("timeout")

            notif_headers: dict[str, str] = {
                "Content-Type": "application/json",
                "Accept": _MCP_ACCEPT,
                "MCP-Protocol-Version": self._mcp_protocol,
            }
            if self._mcp_session:
                notif_headers["Mcp-Session-Id"] = self._mcp_session
            notif_body = json.dumps(
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
            notif_resp = self._http.request(
                "POST",
                self._mcp_path,
                headers=notif_headers,
                body=notif_body,
                timeout_seconds=remaining,
            )
            if notif_resp.status not in (200, 202, 204):
                raise RemoteTransportError("bad_response", status=notif_resp.status)
            self._mcp_initialized = True
        except Exception:
            self._clear_mcp_session_locked()
            raise

    def _call_mcp_tool_locked(
        self, tool_name: str, arguments: Mapping[str, Any], *, deadline: float
    ) -> dict[str, Any]:
        if self._http is None:
            raise RemoteTransportError("unreachable")
        for attempt in (0, 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RemoteTransportError("timeout")
            if not self._mcp_initialized:
                self._ensure_mcp_session_locked(deadline=deadline)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RemoteTransportError("timeout")

            req_id = self._next_rpc_id()
            headers: dict[str, str] = {
                "Content-Type": "application/json",
                "Accept": _MCP_ACCEPT,
                "MCP-Protocol-Version": self._mcp_protocol,
            }
            if self._mcp_session:
                headers["Mcp-Session-Id"] = self._mcp_session
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": dict(arguments)},
                },
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
            resp = self._http.request(
                "POST",
                self._mcp_path,
                headers=headers,
                body=body,
                timeout_seconds=remaining,
                allow_missing=True,
            )
            if resp.status == 404:
                self._clear_mcp_session_locked()
                if attempt == 0:
                    continue
                raise RemoteTransportError("http_404", status=404)
            if resp.status != 200:
                raise RemoteTransportError("bad_response", status=resp.status)
            result = _decode_mcp_result(resp, req_id)
            if result.get("isError") is True:
                raise RemoteTransportError("upstream_error")
            return result
        raise RemoteTransportError("unreachable")  # pragma: no cover

    def _row_to_hit(
        self, row: Any, *, qmd_file_mode: bool
    ) -> dict[str, Any] | None:
        if not isinstance(row, Mapping):
            return None
        if _row_forbidden(row):
            return None
        if not _row_collection_ok(row, self.settings.collection):
            return None
        if not _row_admitted(row, tenant="", clearance=self.settings.clearance):
            return None
        has_explicit_privacy = any(k in row for k in _PRIVACY_KEYS)
        if not has_explicit_privacy and not admits(self.settings.clearance, self.legacy_privacy):
            return None

        collection = self.settings.collection
        if qmd_file_mode:
            rel_path = _strip_qmd_collection(row.get("file", row.get("path")), collection)
        elif "path" in row:
            rel_path = _ssh_relative_path(row["path"], collection)
        else:
            rel_path = _safe_relative_path(row.get("file"), collection=collection)
        if rel_path is None or is_forbidden_collection(rel_path):
            return None

        score = _finite_score(row.get("score"))
        if score is None:
            score = 0.0
        raw_title = row.get("title")
        title = raw_title if isinstance(raw_title, str) else ""
        raw_snippet = row.get("snippet")
        if not isinstance(raw_snippet, str):
            raw_snippet = row.get("excerpt")
        if not isinstance(raw_snippet, str):
            raw_snippet = row.get("content")
        snippet = raw_snippet[:400] if isinstance(raw_snippet, str) else ""

        hit: dict[str, Any] = {
            "path": rel_path,
            "title": title,
            "score": score,
            "snippet": snippet,
        }
        if "privacy" in row:
            hit["privacy"] = row["privacy"]
        if "privacy_class" in row:
            hit["privacy_class"] = row["privacy_class"]
        if "sensitivity" in row:
            hit["sensitivity"] = row["sensitivity"]
        if "tags" in row:
            hit["tags"] = row["tags"]
        return hit

    def search(self, query: str, limit: int) -> list[dict[str, Any]]:
        """Search remote QMD notes and return filtered fleet-shaped hit dicts."""

        if not isinstance(query, str) or not query.strip():
            return []
        cap = max(1, min(50, int(limit)))
        timeout = self.settings.timeout_seconds

        if self.settings.backend == "qmd-http":
            deadline = time.monotonic() + timeout
            arguments = {
                "searches": [{"type": kind, "query": query} for kind in self.settings.searches],
                "limit": cap,
                "minScore": self.settings.min_score,
                "candidateLimit": max(20, 4 * cap),
                "collections": [self.settings.collection] if self.settings.collection else [],
                "rerank": self.settings.rerank,
            }
            if not self._lock.acquire(timeout=timeout):
                raise TimeoutError("notes_timeout")
            try:
                result = self._call_mcp_tool_locked("query", arguments, deadline=deadline)
            except RemoteTransportError as exc:
                self._clear_mcp_session_locked()
                if exc.code == "timeout":
                    raise TimeoutError("notes_timeout") from None
                raise RuntimeError(f"notes_search_failed:{exc.code}") from None
            finally:
                self._lock.release()

            sc = result.get("structuredContent")
            if not isinstance(sc, Mapping):
                raise RuntimeError("notes_search_failed:bad_response")
            for src in (sc, result):
                col_err = _check_response_collection(
                    src, configured_collection=self.settings.collection
                )
                if col_err is not None:
                    raise RuntimeError(f"notes_search_failed:{col_err}")
            raw_rows = sc.get("results")
            if not isinstance(raw_rows, list):
                raise RuntimeError("notes_search_failed:bad_response")
            hits: list[dict[str, Any]] = []
            seen_paths: set[str] = set()
            for row in raw_rows:
                hit = self._row_to_hit(row, qmd_file_mode=True)
                if hit is None or hit["path"] in seen_paths:
                    continue
                seen_paths.add(hit["path"])
                hits.append(hit)
                if len(hits) >= cap:
                    break
            return hits

        assert self._subprocess is not None
        payload: dict[str, Any] = {
            "op": "notes_search",
            "query": query,
            "limit": cap,
            "clearance": sorted(self.settings.clearance),
        }
        if self.settings.collection:
            payload["collection"] = self.settings.collection
        try:
            resp = self._subprocess.call(payload, timeout_seconds=timeout)
        except RemoteTransportError as exc:
            if exc.code == "timeout":
                raise TimeoutError("notes_timeout") from None
            raise RuntimeError(f"notes_search_failed:{exc.code}") from None

        if resp.get("ok") is False:
            raise RuntimeError("notes_search_failed:upstream_error")
        col_err = _check_response_collection(
            resp, configured_collection=self.settings.collection
        )
        if col_err is not None:
            raise RuntimeError(f"notes_search_failed:{col_err}")
        raw_rows = resp.get("results")
        if not isinstance(raw_rows, list):
            raise RuntimeError("notes_search_failed:bad_response")
        hits = []
        seen_paths = set()
        for row in raw_rows:
            hit = self._row_to_hit(row, qmd_file_mode=False)
            if hit is None or hit["path"] in seen_paths:
                continue
            seen_paths.add(hit["path"])
            hits.append(hit)
            if len(hits) >= cap:
                break
        return hits

    def read(self, path: str) -> str:
        """Read Markdown for a collection-relative note path, capped at 300 KiB."""

        rel_path = _validate_read_path(path)
        timeout = self.settings.timeout_seconds

        if self.settings.backend == "qmd-http":
            deadline = time.monotonic() + timeout
            file_arg = (
                f"qmd://{self.settings.collection}/{rel_path}"
                if self.settings.collection
                else rel_path
            )
            if not self._lock.acquire(timeout=timeout):
                raise TimeoutError("notes_read_timeout")
            try:
                result = self._call_mcp_tool_locked(
                    "get", {"file": file_arg}, deadline=deadline
                )
            except RemoteTransportError as exc:
                self._clear_mcp_session_locked()
                if exc.code == "timeout":
                    raise TimeoutError("notes_read_timeout") from None
                raise RuntimeError(f"notes_read_failed:{exc.code}") from None
            finally:
                self._lock.release()
            sc = result.get("structuredContent")
            for src in (sc, result):
                if isinstance(src, Mapping):
                    col_err = _check_response_collection(
                        src, configured_collection=self.settings.collection
                    )
                    if col_err is not None:
                        raise RuntimeError(f"notes_read_failed:{col_err}")
                    if _row_forbidden(src) or not _row_collection_ok(
                        src, self.settings.collection
                    ):
                        raise RuntimeError("notes_read_failed:forbidden_collection")
                    _enforce_detail_identity(
                        src,
                        collection=self.settings.collection,
                        rel_path=rel_path,
                        normalize_path=_http_detail_path,
                        allow_wrapper=src is result,
                    )
                    if not _row_admitted(
                        src, tenant="", clearance=self.settings.clearance
                    ):
                        raise FileNotFoundError("not found")
            text = _extract_mcp_note_text(result)
        else:
            assert self._subprocess is not None
            payload: dict[str, Any] = {
                "op": "notes_read",
                "path": rel_path,
                "clearance": sorted(self.settings.clearance),
            }
            if self.settings.collection:
                payload["collection"] = self.settings.collection
            try:
                resp = self._subprocess.call(payload, timeout_seconds=timeout)
            except RemoteTransportError as exc:
                if exc.code == "timeout":
                    raise TimeoutError("notes_read_timeout") from None
                raise RuntimeError(f"notes_read_failed:{exc.code}") from None
            if resp.get("ok") is False or not isinstance(resp.get("content"), str):
                raise RuntimeError("notes_read_failed")
            col_err = _check_response_collection(
                resp, configured_collection=self.settings.collection
            )
            if col_err is not None or _row_forbidden(resp) or not _row_collection_ok(
                resp, self.settings.collection
            ):
                raise RuntimeError("notes_read_failed:forbidden_collection")
            _enforce_detail_identity(
                resp,
                collection=self.settings.collection,
                rel_path=rel_path,
                normalize_path=_ssh_relative_path,
            )
            if not _row_admitted(resp, tenant="", clearance=self.settings.clearance):
                raise FileNotFoundError("not found")
            text = resp["content"]

        _check_note_header_privacy(text, clearance=self.settings.clearance)
        if len(text.encode("utf-8")) > _MAX_NOTE_READ_BYTES:
            raise ValueError("file exceeds maximum size")
        return text


def notes_gateway_factory(options: Mapping[str, Any]) -> RemoteNotesGateway:
    """Construct a :class:`RemoteNotesGateway` from a single ``options`` mapping."""

    if not isinstance(options, Mapping):
        raise ValueError("options must be a mapping")
    if any(not isinstance(k, str) for k in options):
        raise ValueError("option keys must be strings")

    cleaned = dict(options)
    raw_legacy = cleaned.pop("legacy_privacy", None)
    legacy_privacy = _parse_legacy_privacy(raw_legacy)

    if "backend" not in cleaned and "transport" not in cleaned:
        cleaned["backend"] = "qmd-http"
        cleaned["transport"] = "ssh-tunnel"
    elif cleaned.get("transport") == "ssh-stdin-json" and "backend" not in cleaned:
        cleaned["backend"] = "ssh-stdin-json"
    elif cleaned.get("backend") == "qmd-http" and "transport" not in cleaned:
        cleaned["transport"] = "ssh-tunnel"

    if cleaned.get("backend") not in _ALLOWED_NOTES_BACKENDS:
        raise ValueError("unsupported_notes_backend")

    cleaned.setdefault("verify_embedder", False)
    settings = Settings.from_mapping(cleaned)
    return RemoteNotesGateway(settings, legacy_privacy=legacy_privacy)


__all__ = [
    "RemoteNotesGateway",
    "notes_gateway_factory",
]
