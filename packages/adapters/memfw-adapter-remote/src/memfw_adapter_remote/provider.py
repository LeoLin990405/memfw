"""Remote ``RecallProvider`` implementation for ``memfw-adapter-remote`` (remote-recall-v1).

Supports three backends over stdlib-only transports:

* ``memfw-http``: ``memfw-http/3`` JSON over persistent HTTP/HTTPS (with optional Tier B
  local query embedding + remote embedder identity / ``authority_head`` verification,
  and backward-compatible ``mode="fts"`` when ``verify_embedder=False``).
* ``qmd-http``: QMD MCP Streamable HTTP (``2025-06-18``) over loopback ``ssh-tunnel``
  with session reuse, SSE ``text/event-stream`` parsing, and one-shot ``404`` retry.
* ``ssh-stdin-json``: SSH subprocess reading UTF-8 JSON on ``stdin`` with proxy stripping
  and process-group cleanup.

All backends fail closed on forbidden collections (``fleet-memory``,
``fleet-memory-legacy``), cross-tenant or disallowed-privacy rows, embedder identity
mismatches, stale ``authority_head``, and budget exhaustion, and never leak body text,
snippets, titles, or shared tokens into ``Candidate`` objects, logs, or exceptions.
"""

from __future__ import annotations

import json
import math
import numbers
import os
import re
import shutil
import threading
import time
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import datetime
from typing import Any, Final, Literal
from urllib.parse import unquote, urlsplit

from ._ports import (
    MEMORY_ID_RE,
    PATH_REF_RE,
    REMOTE_CLEARANCE,
    AdapterSpec,
    Availability,
    Candidate,
    ProviderUnavailable,
    RecallBudget,
    admits,
    check_name,
)
from .config import (
    DEFAULT_BACKEND,
    DEFAULT_TRANSPORT,
    MAX_QUERY_CHARS,
    NAME,
    VERSION,
    EmbedderIdentity,
    Settings,
    check_endpoint,
    check_local_embedder_endpoint,
    check_remote_embedder_identity,
    extract_local_embedder_identity,
    is_forbidden_collection,
    is_loopback_host,
    is_tailscale_host,
    normalized_endpoint,
    unified_embedder_fingerprint,
)
from .transport import (
    HttpResponse,
    PersistentHttpTransport,
    RemoteTransportError,
    SubprocessJsonTransport,
)

__all__ = [
    "AVAILABILITY_TTL",
    "DEFAULT_BACKEND",
    "DEFAULT_TRANSPORT",
    "SPEC",
    "RemoteRecallProvider",
    "factory",
]

AVAILABILITY_TTL = 30.0
MCP_PROTOCOL_VERSION = "2025-06-18"
_HEALTH_PROBE_CAP_SECONDS = 1.5
_MEMFW_CONTRACT = "memfw-http/3"
_MCP_ACCEPT = "application/json, text/event-stream"

_PROJECTION_VERSION_RE = re.compile(r"^[A-Za-z0-9._:+-]{1,64}$")
_REASON_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_ALLOWED_EXTRA_KEYS = frozenset(
    {"why", "score_raw", "rank_raw", "chunk", "page", "t", "lang", "kind", "locator"}
)
_MAX_EXTRA_STRING = 64
_MAX_EXTRA_BYTES = 256
_DISALLOWED_PRIVACY = frozenset({"local-private", "private", "unknown"})
_FORBIDDEN_TAGS = frozenset({"local-private", "private", "secret"})
_SAFE_EMBED_ERROR_CODES = frozenset(
    {
        "embedding_timeout",
        "embedding_unreachable",
        "embedding_bad_response",
        "timeout",
    }
)
_MISSING: Final = object()

# Keep explicit references to imported helpers re-checked for package hygiene.
_ENDPOINT_CHECKS = (
    check_endpoint,
    is_loopback_host,
    is_tailscale_host,
    unified_embedder_fingerprint,
)


def _safe_code(code: str, default: str = "unavailable") -> str:
    return code if isinstance(code, str) and _REASON_CODE_RE.fullmatch(code) else default


def _unavailable(code: str) -> ProviderUnavailable:
    safe = _safe_code(code)
    return ProviderUnavailable(safe, code=safe)


def _mcp_path_for(base_path: str) -> str:
    if not base_path:
        return "/mcp"
    if base_path == "/mcp" or base_path.endswith("/mcp"):
        return base_path
    return f"{base_path}/mcp"


def _parse_json_dict(body: bytes) -> dict[str, Any]:
    try:
        text = body.decode("utf-8")
        loaded = json.loads(text)
    except (UnicodeDecodeError, ValueError) as exc:
        raise RemoteTransportError("bad_response") from exc
    if not isinstance(loaded, dict):
        raise RemoteTransportError("bad_response")
    return loaded


def _decode_mcp_result(response: HttpResponse, request_id: int) -> dict[str, Any]:
    """Extract the last JSON-RPC 2.0 response for ``request_id`` from JSON or SSE."""

    try:
        text = response.body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RemoteTransportError("bad_response") from exc

    content_type = response.content_type.split(";", 1)[0].strip().lower()
    messages: list[Any] = []
    if content_type == "text/event-stream":
        data_lines: list[str] = []
        for line in [*text.splitlines(), ""]:
            if line.startswith("data:"):
                data_lines.append(line[5:].removeprefix(" "))
            elif not line and data_lines:
                payload_str = "\n".join(data_lines).strip()
                data_lines = []
                if not payload_str or payload_str == "[DONE]":
                    continue
                try:
                    loaded = json.loads(payload_str)
                except ValueError as exc:
                    raise RemoteTransportError("bad_response") from exc
                if isinstance(loaded, list):
                    messages.extend(loaded)
                else:
                    messages.append(loaded)
    else:
        try:
            loaded = json.loads(text)
        except ValueError as exc:
            raise RemoteTransportError("bad_response") from exc
        if isinstance(loaded, list):
            messages.extend(loaded)
        else:
            messages.append(loaded)

    matched: dict[str, Any] | None = None
    for message in messages:
        if isinstance(message, dict) and message.get("id") == request_id:
            if message.get("jsonrpc") != "2.0":
                raise RemoteTransportError("bad_response")
            matched = message

    if matched is None:
        raise RemoteTransportError("bad_response")
    if "error" in matched and matched["error"] is not None:
        raise RemoteTransportError("upstream_error")
    result = matched.get("result")
    if not isinstance(result, dict):
        raise RemoteTransportError("bad_response")
    return result


def _strip_qmd_collection(file_value: Any, collection: str) -> str | None:
    """Strictly strip ``<collection>/`` or ``qmd://<collection>/``; fail closed."""

    if not isinstance(file_value, str) or not collection:
        return None
    if is_forbidden_collection(file_value) or "\\" in file_value:
        return None
    text = file_value.removeprefix("qmd://")
    prefix = f"{collection}/"
    if not text.startswith(prefix):
        return None
    rest = text[len(prefix) :]
    if not rest or rest.startswith("/") or "\\" in rest:
        return None
    if any(part in ("", ".", "..") for part in rest.split("/")):
        return None
    if not PATH_REF_RE.fullmatch(rest):
        return None
    return rest


def _safe_relative_path(path_value: Any, *, collection: str) -> str | None:
    """Validate a relative ``path`` / ``file`` reference (never absolute or traversing)."""

    if not isinstance(path_value, str) or not path_value:
        return None
    if is_forbidden_collection(path_value) or "\\" in path_value:
        return None
    text = path_value
    if text.startswith("qmd://"):
        if not collection:
            return None
        return _strip_qmd_collection(text, collection)
    if text.startswith("/"):
        return None
    if collection and text.startswith(f"{collection}/"):
        text = text[len(collection) + 1 :]
    if not text or text.startswith("/"):
        return None
    if any(part in ("", ".", "..") for part in text.split("/")):
        return None
    if not PATH_REF_RE.fullmatch(text):
        return None
    return text


def _has_control_chars(value: str) -> bool:
    """Return True if ``value`` contains ASCII control chars before or after % decoding."""

    current = value
    for pass_idx in range(4):
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in current):
            return True
        if pass_idx == 3:
            break
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
    return False


def _has_unsafe_row_path(value: str) -> bool:
    if _has_control_chars(value):
        return True
    current = value
    for pass_idx in range(4):
        normalized = current.replace("\\", "/")
        if ";" in normalized or ".." in normalized.split("/"):
            return True
        path_only = normalized.split("#", 1)[0].split("?", 1)[0]
        if any(seg.strip() == ".." for seg in path_only.split("/")):
            return True
        if pass_idx == 3:
            break
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
    return False


_LEADING_SCHEME_RE: Final = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:")


def _scheme_names_forbidden_collection(value: str) -> bool:
    """Return True if a leading URI scheme of ``value`` is a forbidden collection.

    Covers ``fleet-memory://a.md``, ``FLEET-MEMORY:a.md``, ``qmd://fleet-memory://a.md``
    and percent-encoded spellings. The scheme must equal a forbidden name exactly, so
    ``fleet-memory-other://a.md`` or ``myfleet-memory://a.md`` are untouched. A chain
    of leading ``scheme:`` tokens is peeled (slashes after each colon dropped, so a
    ``host:port`` right after ``//`` is read the same way ``_is_forbidden_uri`` reads
    the host); once at least one token was peeled, the remainder is also checked with
    :func:`is_forbidden_collection` so ``file:///fleet-memory/a.md`` in ``file`` or
    ``path`` is dropped like it is in ``uri``. A chain longer than 16 tokens fails
    closed, as ``_is_forbidden_uri`` does.
    """

    current = value
    for pass_idx in range(4):
        text = current.replace("\\", "/").strip()
        peeled = False
        for _ in range(16):
            match = _LEADING_SCHEME_RE.match(text)
            if match is None:
                break
            if is_forbidden_collection(match.group(0)[:-1]):
                return True
            text = text[match.end() :].lstrip("/").strip()
            peeled = True
        else:
            return True
        if peeled and is_forbidden_collection(text):
            return True
        if pass_idx == 3:
            break
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
    return False


def _is_forbidden_uri(value: str) -> bool:
    """Return True if ``uri`` is malformed or references a forbidden collection."""

    if (
        is_forbidden_collection(value)
        or _has_control_chars(value)
        or _scheme_names_forbidden_collection(value)
    ):
        return True
    current = value
    for pass_idx in range(4):
        normalized = current.replace("\\", "/").strip()
        target = normalized
        for _ in range(16):
            target = target.strip()
            if not target or target.startswith(":"):
                return True
            if is_forbidden_collection(target):
                return True
            try:
                parsed = urlsplit(target)
            except ValueError:
                return True
            if parsed.scheme and is_forbidden_collection(parsed.scheme):
                return True
            if parsed.scheme or parsed.netloc:
                try:
                    _ = parsed.port
                except ValueError:
                    return True
                if parsed.netloc:
                    if parsed.netloc.count("@") > 1:
                        return True
                    candidates = [parsed.netloc, parsed.netloc.rstrip(".")]
                    if parsed.hostname:
                        candidates.extend((parsed.hostname, parsed.hostname.rstrip(".")))
                    if "@" in parsed.netloc:
                        userinfo, hostport = parsed.netloc.split("@", 1)
                        for part in userinfo.split(":"):
                            candidates.extend((part, part.rstrip(".")))
                        host_only = hostport.split(":", 1)[0]
                        candidates.extend(
                            (hostport, hostport.rstrip("."), host_only, host_only.rstrip("."))
                        )
                    if any(cand and is_forbidden_collection(cand) for cand in candidates):
                        return True
                if parsed.path:
                    if is_forbidden_collection(parsed.path):
                        return True
                    if parsed.scheme and not parsed.netloc:
                        path_stripped = parsed.path.lstrip()
                        if path_stripped:
                            try:
                                nested_scheme = urlsplit(path_stripped).scheme
                            except ValueError:
                                return True
                            if (
                                path_stripped.startswith(("//", ":"))
                                or "://" in path_stripped
                                or bool(nested_scheme)
                            ):
                                target = path_stripped
                                continue
            break
        else:
            return True
        if pass_idx == 3:
            break
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
    return False


def _check_collection_value(value: Any, *, configured_collection: str = "") -> str | None:
    """Validate response-level ``collection`` fail-closed."""

    if value is _MISSING:
        return None
    if not isinstance(value, str) or not value.strip():
        return "bad_response"
    if is_forbidden_collection(value):
        return "forbidden_collection"
    if configured_collection and value != configured_collection:
        return "bad_response"
    return None


def _check_response_collection(
    mapping: Mapping[str, Any], *, configured_collection: str = ""
) -> str | None:
    if "collection" not in mapping:
        return None
    return _check_collection_value(
        mapping["collection"], configured_collection=configured_collection
    )


def _row_collection_ok(row: Mapping[str, Any], configured_collection: str) -> bool:
    if "collection" not in row:
        return True
    row_col = row["collection"]
    if not isinstance(row_col, str) or not row_col.strip():
        return False
    if configured_collection and row_col != configured_collection:
        return False
    return True


def _row_forbidden(row: Mapping[str, Any]) -> bool:
    for key in ("collection", "file", "uri", "path"):
        if key not in row:
            continue
        value = row[key]
        if not isinstance(value, str) or not value.strip() or _has_control_chars(value):
            return True
        if key == "uri":
            if _is_forbidden_uri(value) or _has_unsafe_row_path(value):
                return True
        else:
            if is_forbidden_collection(value):
                return True
            if key in ("file", "path") and _scheme_names_forbidden_collection(value):
                return True
            if key in ("file", "path") and _has_unsafe_row_path(value):
                return True
    return False


def _row_admitted(row: Mapping[str, Any], *, tenant: str, clearance: frozenset[str]) -> bool:
    if "tenant" in row:
        row_tenant = row["tenant"]
        if not isinstance(row_tenant, str) or row_tenant != tenant:
            return False
    for key in ("privacy", "privacy_class", "sensitivity"):
        if key in row:
            raw_privacy = row[key]
            if not isinstance(raw_privacy, str):
                return False
            priv = raw_privacy.strip().lower()
            if (
                not priv
                or priv in _DISALLOWED_PRIVACY
                or priv not in REMOTE_CLEARANCE
                or not admits(clearance, priv)
            ):
                return False
    if "tags" in row:
        tags = row["tags"]
        if not isinstance(tags, (Sequence, AbstractSet)) or isinstance(
            tags, (str, bytes, bytearray, memoryview)
        ):
            return False
        for tag in tags:
            if not isinstance(tag, str):
                return False
            tag_norm = tag.strip().lower()
            if tag_norm in _FORBIDDEN_TAGS:
                return False
            if tag_norm.startswith("privacy:"):
                val = tag_norm.split(":", 1)[1].strip()
                mapped = "shared" if val == "fleet" else val
                if (
                    not mapped
                    or mapped in _DISALLOWED_PRIVACY
                    or mapped not in REMOTE_CLEARANCE
                    or not admits(clearance, mapped)
                ):
                    return False
            elif tag_norm.startswith("sensitivity:"):
                return False
    return True


def _resolve_ref(
    *,
    configured_ref_kind: str,
    raw_id: Any,
    rel_path: str | None,
) -> tuple[str, Literal["memory_id", "path"]] | None:
    if configured_ref_kind == "memory_id":
        if isinstance(raw_id, str) and raw_id and MEMORY_ID_RE.fullmatch(raw_id):
            return raw_id, "memory_id"
        return None
    if configured_ref_kind == "path":
        if rel_path is not None:
            return rel_path, "path"
        return None
    if raw_id is not None and raw_id != "":
        if not isinstance(raw_id, str) or not MEMORY_ID_RE.fullmatch(raw_id):
            return None
        return raw_id, "memory_id"
    if rel_path is not None:
        return rel_path, "path"
    return None


def _finite_score(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    if not math.isfinite(value):
        return None
    return value


def _safe_extra(
    row: Mapping[str, Any], *, default_why: str
) -> dict[str, str | int | float | bool | None]:
    """Extract allowlisted non-body scalar metadata within ``Candidate.extra`` limits."""

    candidates: dict[str, str | int | float | bool | None] = {}
    raw_score = row.get("score_raw") if "score_raw" in row else row.get("raw_score")
    if raw_score is not None:
        finite = _finite_score(raw_score)
        if finite is not None:
            candidates["score_raw"] = finite

    for key in ("why", "rank_raw", "chunk", "page", "t", "lang", "kind", "locator"):
        if key not in row or key in candidates:
            continue
        val = row[key]
        if val is None:
            continue
        if type(val) not in (str, int, float, bool):
            continue
        if type(val) is float and not math.isfinite(val):
            continue
        if type(val) is str and len(val) > _MAX_EXTRA_STRING:
            continue
        candidates[key] = val

    if "why" not in candidates and default_why and len(default_why) <= _MAX_EXTRA_STRING:
        candidates["why"] = default_why

    extra: dict[str, str | int | float | bool | None] = {}
    used = 0
    for key, val in candidates.items():
        if key not in _ALLOWED_EXTRA_KEYS:
            continue
        text = "" if val is None else str(val)
        entry_bytes = len(key.encode("utf-8")) + len(text.encode("utf-8")) + 2
        if used + entry_bytes > _MAX_EXTRA_BYTES:
            continue
        extra[key] = val
        used += entry_bytes
    return extra


def _ssh_binary_available(ssh_argv: Sequence[str]) -> bool:
    if not ssh_argv:
        return False
    exe = ssh_argv[0]
    if not isinstance(exe, str) or not exe:
        return False
    if os.sep in exe or (os.altsep and os.altsep in exe):
        return os.path.isfile(exe) and os.access(exe, os.X_OK)
    return shutil.which(exe) is not None or (os.path.isfile(exe) and os.access(exe, os.X_OK))


class RemoteRecallProvider:
    """``RecallProvider`` for ``memfw-http``, ``qmd-http``, and ``ssh-stdin-json``."""

    AVAILABILITY_TTL = AVAILABILITY_TTL

    def __init__(
        self,
        settings: Settings,
        *,
        embedder: Any = None,
        http_transport: PersistentHttpTransport | None = None,
        subprocess_transport: SubprocessJsonTransport | None = None,
    ) -> None:
        self.settings = settings
        self.name = check_name(settings.name, what="provider")
        resolved_embedder = embedder if embedder is not None else settings.embedder
        self.embedder = resolved_embedder

        if settings.tier == "B" and resolved_embedder is not None:
            check_local_embedder_endpoint(resolved_embedder)

        self.local_identity: EmbedderIdentity | None = None
        if (
            settings.verify_embedder
            and (
                resolved_embedder is not None
                or settings.model_name
                or settings.model_version
                or settings.embedding_dimension is not None
            )
        ) or (
            resolved_embedder is not None
            and settings.tier == "B"
            and getattr(resolved_embedder, "dimension", None) is not None
        ):
            self.local_identity = extract_local_embedder_identity(
                resolved_embedder,
                model_name=settings.model_name,
                model_version=settings.model_version,
                dimension=settings.embedding_dimension,
                query_instruction=settings.query_instruction,
                document_instruction=settings.document_instruction,
                require_local_embedder=(settings.tier == "B"),
            )

        self.lexical: bool = not bool(settings.verify_embedder and self.local_identity is not None)
        self.projection_version: str = self._default_projection_version()
        self.fallback_tier: str = ""
        self.last_authority_head: str = ""
        self.last_reason: str = ""

        self._lock = threading.Lock()
        self._session_lock = threading.Lock()
        self._checked_at: float | None = None
        self._checked_key: tuple[str, int, str] | None = None

        self._mcp_session: str | None = None
        self._mcp_initialized = False
        self._mcp_protocol = MCP_PROTOCOL_VERSION
        self._server_embedder: Any = _MISSING
        self._init_collection: Any = _MISSING
        self._init_authority_head: Any = _MISSING
        self._rpc_id = 0

        self._base_path = ""
        self._http: PersistentHttpTransport | None = None
        self._subprocess: SubprocessJsonTransport | None = None

        if settings.backend in ("memfw-http", "qmd-http"):
            if settings.endpoint:
                scheme, host_clean, port, base_path = normalized_endpoint(settings.endpoint)
            else:
                scheme, host_clean, port, base_path = "", "", 0, ""
            self._base_path = base_path
            if http_transport is not None:
                self._http = http_transport
            else:
                self._http = PersistentHttpTransport(
                    scheme,
                    host_clean,
                    port,
                    timeout_seconds=settings.timeout_seconds,
                    tls_verify=settings.tls_verify,
                    ca_file=settings.ca_file,
                )
        else:
            if http_transport is not None:
                self._http = http_transport
            if subprocess_transport is not None:
                self._subprocess = subprocess_transport
            else:
                self._subprocess = SubprocessJsonTransport(settings.ssh_argv)

        self._health_path = f"{self._base_path}/health"
        self._search_path = f"{self._base_path}/search"
        self._mcp_path = _mcp_path_for(self._base_path)

    def __repr__(self) -> str:
        target = (
            self.settings.ssh_target
            if self.settings.backend == "ssh-stdin-json"
            else self.settings.endpoint
        )
        return (
            f"RemoteRecallProvider(name={self.name!r}, "
            f"backend={self.settings.backend!r}, target={target!r})"
        )

    def _default_projection_version(self) -> str:
        if self.local_identity is not None:
            return f"remote-{self.local_identity.fingerprint[:16]}"
        return ""

    def _cache_key(self) -> tuple[str, int, str]:
        if self.local_identity is not None:
            return (
                self.local_identity.fingerprint,
                self.local_identity.dimension,
                self.settings.expected_authority_head,
            )
        return ("", 0, self.settings.expected_authority_head)

    def invalidate_availability_cache(self) -> None:
        """Drop any cached ``Availability.ok()`` probe so the next check re-validates."""

        with self._lock:
            self._checked_at = None
            self._checked_key = None

    def close(self) -> None:
        """Close the persistent HTTP transport (if open) and reset MCP session state."""

        if self._http is not None:
            self._http.close()
        with self._session_lock:
            self._clear_mcp_session_locked()

    def _clear_mcp_session_locked(self) -> None:
        self._mcp_session = None
        self._mcp_initialized = False
        self._mcp_protocol = MCP_PROTOCOL_VERSION
        self._server_embedder = _MISSING
        self._init_collection = _MISSING
        self._init_authority_head = _MISSING

    def _clear_mcp_session(self, *, timeout: float = 0.0) -> None:
        acquired = (
            self._session_lock.acquire(blocking=False)
            if timeout <= 0
            else self._session_lock.acquire(timeout=timeout)
        )
        if acquired:
            try:
                self._clear_mcp_session_locked()
            finally:
                self._session_lock.release()

    def _next_rpc_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id

    def _memfw_headers(self, *, include_content_type: bool) -> dict[str, str]:
        headers = {
            "MemFW-Contract": _MEMFW_CONTRACT,
            "Accept": "application/json",
        }
        if include_content_type:
            headers["Content-Type"] = "application/json"
        token_env = self.settings.token_env
        if token_env:
            token = os.environ.get(token_env, "")
            if token:
                if any(ord(ch) < 32 or ord(ch) == 127 for ch in token) or not token.isascii():
                    raise RemoteTransportError("unauthorized")
                headers["X-Memfw-Token"] = token
        return headers

    def _check_local_embedder_ready(self) -> str | None:
        if self.settings.verify_embedder and self.local_identity is None:
            self.invalidate_availability_cache()
            self.last_reason = "no_embedder"
            return "no_embedder"
        return None

    def _fail_code(self, code: str) -> str:
        self.invalidate_availability_cache()
        self.last_reason = code
        return code

    def _verify_embedder_metadata(self, remote_embedder: Any) -> str | None:
        if not self.settings.verify_embedder:
            return None
        if self.local_identity is None:
            return self._fail_code("no_embedder")
        if check_remote_embedder_identity(self.local_identity, remote_embedder) is not None:
            self.invalidate_availability_cache()
            if self.settings.fallback_to_tier_c:
                self.fallback_tier = "C"
                self.last_reason = "semantic_unavailable"
                return "semantic_unavailable"
            self.last_reason = "embedder_mismatch"
            return "embedder_mismatch"
        return None

    def _verify_authority_head(self, authority_head: Any) -> str | None:
        if isinstance(authority_head, str) and len(authority_head) <= 128:
            self.last_authority_head = authority_head
        if self.settings.expected_authority_head:
            if (
                not isinstance(authority_head, str)
                or authority_head != self.settings.expected_authority_head
            ):
                return self._fail_code("authority_stale")
        return None

    def _maybe_update_projection_version(self, *mappings: Mapping[str, Any]) -> None:
        for mapping in mappings:
            raw = mapping.get("projection_version")
            if isinstance(raw, str) and _PROJECTION_VERSION_RE.fullmatch(raw):
                self.projection_version = raw
                return

    def _verify_payload_metadata(
        self,
        payload: Mapping[str, Any],
        *,
        remote_embedder: Any,
        check_authority: bool = True,
    ) -> str | None:
        col_err = _check_response_collection(
            payload, configured_collection=self.settings.collection
        )
        if col_err is not None:
            return self._fail_code(col_err)
        emb_err = self._verify_embedder_metadata(remote_embedder)
        if emb_err is not None:
            return emb_err
        if check_authority:
            auth_err = self._verify_authority_head(payload.get("authority_head"))
            if auth_err is not None:
                return auth_err
        self._maybe_update_projection_version(payload)
        return None

    def _embed_query_with_budget(
        self, query: str, *, eff_timeout: float, started: float
    ) -> tuple[list[float] | None, float]:
        wants_vector = (
            self.embedder is not None
            and self.settings.verify_embedder
            and self.settings.backend != "qmd-http"
        )
        if wants_vector:
            if self.local_identity is None:
                raise _unavailable(self._fail_code("no_embedder"))
            try:
                vectors = self.embedder.embed([query], role="query")
            except TimeoutError:
                raise _unavailable(self._fail_code("embedding_timeout")) from None
            except Exception as exc:
                raw_code = getattr(exc, "code", None)
                code = (
                    raw_code
                    if isinstance(raw_code, str) and raw_code in _SAFE_EMBED_ERROR_CODES
                    else "embedding_unreachable"
                )
                raise _unavailable(self._fail_code(code)) from None

            if isinstance(vectors, (str, bytes, bytearray, Mapping, AbstractSet)):
                raise _unavailable(self._fail_code("embedding_bad_response"))
            try:
                vector_list = list(vectors)
            except TypeError:
                raise _unavailable(self._fail_code("embedding_bad_response")) from None
            if len(vector_list) != 1:
                raise _unavailable(self._fail_code("embedding_bad_response"))

            vector = vector_list[0]
            if isinstance(vector, (str, bytes, bytearray, Mapping, AbstractSet)):
                raise _unavailable(self._fail_code("embedding_bad_response"))
            try:
                items = list(vector)
            except TypeError:
                raise _unavailable(self._fail_code("embedding_bad_response")) from None
            if len(items) != self.local_identity.dimension:
                raise _unavailable(self._fail_code("embedding_bad_response"))

            parsed: list[float] = []
            for item in items:
                if isinstance(item, bool) or not isinstance(item, numbers.Real):
                    raise _unavailable(self._fail_code("embedding_bad_response"))
                try:
                    fval = float(item)
                except (TypeError, ValueError, OverflowError):
                    raise _unavailable(self._fail_code("embedding_bad_response")) from None
                if not math.isfinite(fval):
                    raise _unavailable(self._fail_code("embedding_bad_response"))
                parsed.append(fval)

            remaining = eff_timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise _unavailable(self._fail_code("timeout"))
            return parsed, remaining

        remaining = eff_timeout - (time.monotonic() - started)
        if remaining <= 0:
            raise _unavailable(self._fail_code("timeout"))
        return None, remaining

    # ------------------------------------------------------------------ available

    def available(self) -> Availability:
        """Probe backend readiness and embedder/authority consistency (TTL-cached 30 s)."""

        local_err = self._check_local_embedder_ready()
        if local_err is not None:
            return Availability.missing(local_err)

        backend = self.settings.backend
        if backend == "ssh-stdin-json":
            if not _ssh_binary_available(self.settings.ssh_argv):
                return Availability.missing(self._fail_code("unreachable"))
            self.last_reason = ""
            return Availability.ok()

        key = self._cache_key()
        with self._lock:
            if (
                self._checked_at is not None
                and self._checked_key == key
                and time.monotonic() - self._checked_at < self.AVAILABILITY_TTL
            ):
                return Availability.ok()

        timeout = min(self.settings.timeout_seconds, _HEALTH_PROBE_CAP_SECONDS)
        if backend == "memfw-http":
            return self._available_memfw_http(timeout=timeout, cache_key=key)
        if backend == "qmd-http":
            return self._available_qmd_http(timeout=timeout, cache_key=key)
        return Availability.missing(self._fail_code("bad_backend"))

    def _record_ok(self, cache_key: tuple[str, int, str]) -> Availability:
        with self._lock:
            self._checked_at = time.monotonic()
            self._checked_key = cache_key
        self.last_reason = ""
        self.fallback_tier = ""
        return Availability.ok()

    def _available_memfw_http(
        self, *, timeout: float, cache_key: tuple[str, int, str]
    ) -> Availability:
        if self._http is None:
            return Availability.missing(self._fail_code("unreachable"))
        try:
            resp = self._http.request(
                "GET",
                self._health_path,
                headers=self._memfw_headers(include_content_type=False),
                timeout_seconds=timeout,
            )
            if resp.status != 200:
                return Availability.missing(self._fail_code("bad_response"))
            payload = _parse_json_dict(resp.body)
        except RemoteTransportError as exc:
            return Availability.missing(self._fail_code(_safe_code(exc.code)))

        if payload.get("ok") is not True or payload.get("service") != "memfw":
            return Availability.missing(self._fail_code("bad_response"))
        if "index_present" in payload and payload.get("index_present") is not True:
            return Availability.missing(self._fail_code("index_stale"))

        meta_err = self._verify_payload_metadata(
            payload,
            remote_embedder=payload.get("embedder"),
            check_authority=True,
        )
        if meta_err is not None:
            return Availability.missing(meta_err)
        return self._record_ok(cache_key)

    def _available_qmd_http(
        self, *, timeout: float, cache_key: tuple[str, int, str]
    ) -> Availability:
        if self._http is None:
            return Availability.missing(self._fail_code("unreachable"))
        deadline = time.monotonic() + timeout
        rem_lock = deadline - time.monotonic()
        if rem_lock <= 0 or not self._session_lock.acquire(timeout=rem_lock):
            return Availability.missing(self._fail_code("timeout"))

        try:
            rem_init = deadline - time.monotonic()
            if rem_init <= 0:
                return Availability.missing(self._fail_code("timeout"))
            try:
                self._ensure_mcp_session_locked(timeout_seconds=rem_init)
            except RemoteTransportError as exc:
                self._clear_mcp_session_locked()
                return Availability.missing(self._fail_code(_safe_code(exc.code)))
            init_collection = self._init_collection
            server_embedder = self._server_embedder
            init_authority_head = self._init_authority_head

            init_col_err = _check_collection_value(
                init_collection, configured_collection=self.settings.collection
            )
            if init_col_err is not None:
                self._clear_mcp_session_locked()
                return Availability.missing(self._fail_code(init_col_err))
            emb_err = self._verify_embedder_metadata(server_embedder)
            if emb_err is not None:
                self._clear_mcp_session_locked()
                return Availability.missing(emb_err)
            if self.settings.expected_authority_head and init_authority_head is not _MISSING:
                auth_err = self._verify_authority_head(init_authority_head)
                if auth_err is not None:
                    self._clear_mcp_session_locked()
                    return Availability.missing(auth_err)
        finally:
            self._session_lock.release()
        return self._record_ok(cache_key)

    # ------------------------------------------------------------------ MCP session

    def _ensure_mcp_session_locked(self, *, timeout_seconds: float) -> None:
        if self._mcp_initialized:
            return
        if self._http is None:
            raise RemoteTransportError("unreachable")
        deadline = time.monotonic() + timeout_seconds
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
        init_headers = {
            "Content-Type": "application/json",
            "Accept": _MCP_ACCEPT,
        }
        try:
            resp = self._http.request(
                "POST",
                self._mcp_path,
                headers=init_headers,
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
            server_info = result.get("serverInfo")
            if "embedder" in result:
                init_emb = result["embedder"]
            elif isinstance(server_info, Mapping) and "embedder" in server_info:
                init_emb = server_info["embedder"]
            else:
                init_emb = _MISSING
            self._server_embedder = init_emb
            self._init_collection = result["collection"] if "collection" in result else _MISSING
            if "authority_head" in result:
                init_auth = result["authority_head"]
            elif isinstance(server_info, Mapping) and "authority_head" in server_info:
                init_auth = server_info["authority_head"]
            else:
                init_auth = _MISSING
            self._init_authority_head = init_auth

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RemoteTransportError("timeout")

            notif_headers = {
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

    def _call_qmd_query_locked(
        self, query: str, *, cap: int, deadline: float
    ) -> tuple[dict[str, Any], Any, Any, Any]:
        if self._http is None:
            raise RemoteTransportError("unreachable")
        arguments = {
            "searches": [{"type": kind, "query": query} for kind in self.settings.searches],
            "limit": cap,
            "minScore": self.settings.min_score,
            "candidateLimit": max(20, 4 * cap),
            "collections": [self.settings.collection] if self.settings.collection else [],
            "rerank": self.settings.rerank,
        }
        for attempt in (0, 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RemoteTransportError("timeout")
            if not self._mcp_initialized:
                self._ensure_mcp_session_locked(timeout_seconds=remaining)
            init_col_err = _check_collection_value(
                self._init_collection, configured_collection=self.settings.collection
            )
            if init_col_err is not None or (
                self.settings.verify_embedder
                and self._server_embedder is not _MISSING
                and self.local_identity is not None
                and check_remote_embedder_identity(self.local_identity, self._server_embedder)
                is not None
            ):
                server_emb = self._server_embedder
                init_col = self._init_collection
                init_auth = self._init_authority_head
                self._clear_mcp_session_locked()
                return {}, server_emb, init_col, init_auth

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RemoteTransportError("timeout")

            req_id = self._next_rpc_id()
            headers = {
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
                    "params": {"name": "query", "arguments": arguments},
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
            return (
                result,
                self._server_embedder,
                self._init_collection,
                self._init_authority_head,
            )
        raise RemoteTransportError("unreachable")  # pragma: no cover

    # ------------------------------------------------------------------ search

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: datetime | None,
    ) -> Sequence[Candidate]:
        """Return up to ``min(limit, budget.max_candidates)`` verified remote candidates."""

        if not isinstance(query, str) or len(query) > MAX_QUERY_CHARS:
            raise ValueError("query must be a string of at most 512 characters")
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("limit must be an integer")
        cap = min(int(limit), budget.max_candidates)
        if cap < 1 or not query.strip():
            return []

        started = time.monotonic()
        eff_timeout = min(self.settings.timeout_seconds, float(budget.timeout_seconds))
        local_err = self._check_local_embedder_ready()
        if local_err is not None:
            raise _unavailable(local_err)

        query_vector, remaining = self._embed_query_with_budget(
            query, eff_timeout=eff_timeout, started=started
        )
        deadline = started + eff_timeout

        backend = self.settings.backend
        if backend == "memfw-http":
            return self._search_memfw_http(
                query,
                cap=cap,
                tenant=tenant,
                as_of=as_of,
                query_vector=query_vector,
                remaining=remaining,
            )
        if backend == "qmd-http":
            return self._search_qmd_http(query, cap=cap, tenant=tenant, deadline=deadline)
        if backend == "ssh-stdin-json":
            return self._search_ssh_stdin_json(
                query,
                cap=cap,
                tenant=tenant,
                as_of=as_of,
                query_vector=query_vector,
                remaining=remaining,
            )
        raise _unavailable(self._fail_code("bad_backend"))

    def _search_memfw_http(
        self,
        query: str,
        *,
        cap: int,
        tenant: str,
        as_of: datetime | None,
        query_vector: list[float] | None,
        remaining: float,
    ) -> list[Candidate]:
        if self._http is None:
            raise _unavailable(self._fail_code("unreachable"))

        body: dict[str, Any] = {
            "query": query,
            "limit": cap,
            "tenant": tenant,
        }
        if as_of is not None:
            body["as_of"] = as_of.isoformat()
        if self.settings.collection:
            body["collection"] = self.settings.collection
        has_vector = query_vector is not None and self.local_identity is not None
        if has_vector:
            assert self.local_identity is not None
            body["mode"] = "semantic"
            body["embedder"] = self.local_identity.as_dict()
            body["query_vector"] = query_vector
        else:
            body["mode"] = "fts"

        try:
            raw_body = json.dumps(body, allow_nan=False, separators=(",", ":")).encode("utf-8")
            resp = self._http.request(
                "POST",
                self._search_path,
                headers=self._memfw_headers(include_content_type=True),
                body=raw_body,
                timeout_seconds=remaining,
            )
            if resp.status != 200:
                raise _unavailable(self._fail_code("bad_response"))
            payload = _parse_json_dict(resp.body)
        except RemoteTransportError as exc:
            raise _unavailable(self._fail_code(_safe_code(exc.code))) from None

        meta_err = self._verify_payload_metadata(
            payload,
            remote_embedder=payload.get("embedder"),
            check_authority=True,
        )
        if meta_err is not None:
            raise _unavailable(meta_err)

        errors = payload.get("errors")
        if isinstance(errors, Sequence) and not isinstance(errors, (str, bytes, bytearray)):
            if "index_stale" in errors:
                raise _unavailable(self._fail_code("index_stale"))

        results = payload.get("results")
        if payload.get("degraded") is True and not results:
            raise _unavailable(self._fail_code("upstream_error"))
        if not isinstance(results, list):
            raise _unavailable(self._fail_code("bad_response"))

        default_why = "semantic" if has_vector else "lexical"
        out = self._filter_rows(results, cap=cap, tenant=tenant, default_why=default_why)
        self.last_reason = ""
        self.fallback_tier = ""
        return out

    def _search_qmd_http(
        self, query: str, *, cap: int, tenant: str, deadline: float
    ) -> list[Candidate]:
        if self._http is None:
            raise _unavailable(self._fail_code("unreachable"))

        rem_lock = deadline - time.monotonic()
        if rem_lock <= 0 or not self._session_lock.acquire(timeout=rem_lock):
            raise _unavailable(self._fail_code("timeout"))

        transport_err_code: str | None = None
        result: dict[str, Any] = {}
        server_embedder: Any = _MISSING
        init_collection: Any = _MISSING
        init_authority_head: Any = _MISSING
        try:
            try:
                result, server_embedder, init_collection, init_authority_head = (
                    self._call_qmd_query_locked(query, cap=cap, deadline=deadline)
                )
            except RemoteTransportError as exc:
                self._clear_mcp_session_locked()
                transport_err_code = _safe_code(exc.code)
            except Exception:
                self._clear_mcp_session_locked()
                raise
        finally:
            self._session_lock.release()

        if transport_err_code is not None:
            raise _unavailable(self._fail_code(transport_err_code)) from None

        try:
            init_col_err = _check_collection_value(
                init_collection, configured_collection=self.settings.collection
            )
            if init_col_err is not None:
                raise _unavailable(self._fail_code(init_col_err))
            if self.settings.expected_authority_head and init_authority_head is not _MISSING:
                init_auth_err = self._verify_authority_head(init_authority_head)
                if init_auth_err is not None:
                    raise _unavailable(init_auth_err)
            if not result:
                emb_err = self._verify_embedder_metadata(server_embedder)
                if emb_err is not None:
                    raise _unavailable(emb_err)
                raise _unavailable(self._fail_code("bad_response"))

            sc = result.get("structuredContent")
            if not isinstance(sc, Mapping):
                raise _unavailable(self._fail_code("bad_response"))

            for col_source in (sc, result):
                col_err = _check_response_collection(
                    col_source, configured_collection=self.settings.collection
                )
                if col_err is not None:
                    raise _unavailable(self._fail_code(col_err))

            if "embedder" in sc:
                remote_emb = sc["embedder"]
            elif "embedder" in result:
                remote_emb = result["embedder"]
            else:
                remote_emb = server_embedder
            emb_err = self._verify_embedder_metadata(remote_emb)
            if emb_err is not None:
                raise _unavailable(emb_err)

            if self.settings.expected_authority_head:
                head = (
                    sc.get("authority_head")
                    if "authority_head" in sc
                    else result.get("authority_head")
                )
                auth_err = self._verify_authority_head(head)
                if auth_err is not None:
                    raise _unavailable(auth_err)

            self._maybe_update_projection_version(sc, result)

            rows = sc.get("results")
            if not isinstance(rows, list):
                raise _unavailable(self._fail_code("bad_response"))
        except ProviderUnavailable:
            self._clear_mcp_session(timeout=max(0.0, deadline - time.monotonic()))
            raise

        out: list[Candidate] = []
        seen: set[tuple[str, str]] = set()
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            if _row_forbidden(row):
                continue
            if not _row_collection_ok(row, self.settings.collection):
                continue
            if not _row_admitted(row, tenant=tenant, clearance=self.settings.clearance):
                continue
            score = _finite_score(row.get("score"))
            if score is None:
                continue

            has_file = "file" in row
            rel_path = _strip_qmd_collection(row.get("file"), self.settings.collection)
            if has_file and rel_path is None:
                continue

            ref_pair = _resolve_ref(
                configured_ref_kind=self.settings.ref_kind,
                raw_id=row.get("memory_id"),
                rel_path=rel_path,
            )
            if ref_pair is None:
                continue
            ref, ref_kind = ref_pair

            key = (ref_kind, ref)
            if key in seen:
                continue
            seen.add(key)
            out.append(
                Candidate(
                    ref=ref,
                    ref_kind=ref_kind,
                    score=score,
                    provider=self.name,
                    rank=len(out) + 1,
                    extra={"why": "qmd"},
                )
            )
            if len(out) >= cap:
                break

        self.last_reason = ""
        self.fallback_tier = ""
        return out

    def _search_ssh_stdin_json(
        self,
        query: str,
        *,
        cap: int,
        tenant: str,
        as_of: datetime | None,
        query_vector: list[float] | None,
        remaining: float,
    ) -> list[Candidate]:
        if self._subprocess is None:
            raise _unavailable(self._fail_code("unreachable"))

        payload: dict[str, Any] = {
            "op": "search",
            "query": query,
            "limit": cap,
            "tenant": tenant,
            "clearance": sorted(self.settings.clearance),
        }
        if as_of is not None:
            payload["as_of"] = as_of.isoformat()
        if self.settings.collection:
            payload["collection"] = self.settings.collection
        has_vector = query_vector is not None and self.local_identity is not None
        if has_vector:
            assert self.local_identity is not None
            payload["embedder"] = self.local_identity.as_dict()
            payload["query_vector"] = query_vector

        try:
            resp = self._subprocess.call(payload, timeout_seconds=remaining)
        except RemoteTransportError as exc:
            raise _unavailable(self._fail_code(_safe_code(exc.code))) from None

        if not isinstance(resp, Mapping):
            raise _unavailable(self._fail_code("bad_response"))

        if resp.get("ok") is not True:
            raw_err = resp.get("error")
            err_field = raw_err.get("code") if isinstance(raw_err, Mapping) else raw_err
            code = "upstream_error"
            for candidate in (
                resp.get("error_code"),
                err_field,
                resp.get("reason"),
                resp.get("code"),
            ):
                if isinstance(candidate, str) and _REASON_CODE_RE.fullmatch(candidate):
                    code = candidate
                    break
            raise _unavailable(self._fail_code(code))

        if "embedder" in resp:
            remote_emb: Any = resp["embedder"]
        elif isinstance(resp.get("model"), Mapping):
            remote_emb = resp["model"]
        else:
            remote_emb = None

        meta_err = self._verify_payload_metadata(
            resp,
            remote_embedder=remote_emb,
            check_authority=True,
        )
        if meta_err is not None:
            raise _unavailable(meta_err)

        results = resp.get("results")
        if not isinstance(results, list):
            raise _unavailable(self._fail_code("bad_response"))

        default_why = "semantic" if has_vector else "lexical"
        out = self._filter_rows(results, cap=cap, tenant=tenant, default_why=default_why)
        self.last_reason = ""
        self.fallback_tier = ""
        return out

    def _filter_rows(
        self,
        rows: Sequence[Any],
        *,
        cap: int,
        tenant: str,
        default_why: str,
    ) -> list[Candidate]:
        out: list[Candidate] = []
        seen: set[tuple[str, str]] = set()
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            if _row_forbidden(row):
                continue
            if not _row_collection_ok(row, self.settings.collection):
                continue
            if not _row_admitted(row, tenant=tenant, clearance=self.settings.clearance):
                continue
            score = _finite_score(row.get("score"))
            if score is None:
                continue

            ref_pair = self._extract_ref(row)
            if ref_pair is None:
                continue
            ref, ref_kind = ref_pair
            if ref_pair in seen:
                continue
            seen.add(ref_pair)

            out.append(
                Candidate(
                    ref=ref,
                    ref_kind=ref_kind,
                    score=score,
                    provider=self.name,
                    rank=len(out) + 1,
                    extra=_safe_extra(row, default_why=default_why),
                )
            )
            if len(out) >= cap:
                break
        return out

    def _extract_ref(
        self, row: Mapping[str, Any]
    ) -> tuple[str, Literal["memory_id", "path"]] | None:
        raw_id = row.get("memory_id") if row.get("memory_id") is not None else row.get("id")
        raw_path = row.get("path") if row.get("path") is not None else row.get("file")
        rel_path = (
            _safe_relative_path(raw_path, collection=self.settings.collection)
            if self.settings.ref_kind == "path"
            or (self.settings.ref_kind == "auto" and (raw_id is None or raw_id == ""))
            else None
        )
        return _resolve_ref(
            configured_ref_kind=self.settings.ref_kind,
            raw_id=raw_id,
            rel_path=rel_path,
        )


def factory(settings: Mapping[str, Any] | None = None) -> RemoteRecallProvider:
    """``module:factory`` entry point: ``memfw_adapter_remote:factory``."""

    raw = dict(settings or {})
    embedder = raw.get("embedder")
    checked = Settings.from_mapping(raw)
    return RemoteRecallProvider(checked, embedder=embedder)


SPEC = AdapterSpec(
    name=NAME,
    kind="recall",
    factory=factory,
    requires=(),
    version=VERSION,
    source="memfw-remote-recall-v1",
    license="Apache-2.0",
)
