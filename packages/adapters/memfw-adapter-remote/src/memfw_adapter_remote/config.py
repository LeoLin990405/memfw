"""Configuration, endpoint/host gates, forbidden collections, and embedder identity.

Standard library + L0 ports only (``._ports``). Validates all settings fail-closed
before any socket is opened or any SSH subprocess is spawned.
"""

from __future__ import annotations

import hashlib
import ipaddress
import math
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qsl, unquote, urlsplit

from ._ports import REMOTE_CLEARANCE, check_name

NAME: Final[str] = "remote"
VERSION: Final[str] = "0.1.0"
DEFAULT_BACKEND: Final[str] = "memfw-http"
DEFAULT_TRANSPORT: Final[str] = "ssh-tunnel"
DEFAULT_MEMFW_ENDPOINT: Final[str] = "http://127.0.0.1:8787"
DEFAULT_QMD_ENDPOINT: Final[str] = "http://127.0.0.1:8181/mcp"

BACKENDS: Final[frozenset[str]] = frozenset({"memfw-http", "qmd-http", "ssh-stdin-json"})
TRANSPORTS: Final[frozenset[str]] = frozenset({"ssh-tunnel", "https", "ssh-stdin-json"})
FORBIDDEN_COLLECTIONS: Final[frozenset[str]] = frozenset({"fleet-memory", "fleet-memory-legacy"})
DEFAULT_CLEARANCE: Final[str] = "public,shared"
DEFAULT_TIMEOUT_SECONDS: Final[float] = 3.0
MAX_TIMEOUT_SECONDS: Final[float] = 30.0
MAX_QUERY_CHARS: Final[int] = 512
MAX_RESPONSE_BYTES: Final[int] = 4 * 1024 * 1024

PROXY_ENV_VARS: Final[tuple[str, ...]] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "FTP_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "ftp_proxy",
)
SECRET_KEYS: Final[frozenset[str]] = frozenset(
    {"token", "api_key", "password", "secret", "auth_token", "bearer_token"}
)
FORBIDDEN_SHELLS: Final[frozenset[str]] = frozenset(
    {"sh", "bash", "zsh", "dash", "csh", "tcsh", "ksh", "fish"}
)

SEARCH_TYPES: Final[tuple[str, ...]] = ("lex", "vec", "hyde")
TIERS: Final[frozenset[str]] = frozenset({"B", "C"})
REF_KINDS: Final[frozenset[str]] = frozenset({"auto", "memory_id", "path"})

KNOWN: Final[frozenset[str]] = frozenset(
    {
        "vault",
        "embedder",
        "name",
        "backend",
        "transport",
        "endpoint",
        "url",
        "collection",
        "token_env",
        "api_key_env",
        "timeout_seconds",
        "allow_remote",
        "tls_verify",
        "ca_file",
        "clearance",
        "tier",
        "verify_embedder",
        "fallback_to_tier_c",
        "model_name",
        "model_version",
        "embedding_dimension",
        "query_instruction",
        "document_instruction",
        "expected_authority_head",
        "ssh_command",
        "ssh_binary",
        "ssh_target",
        "ssh_args",
        "min_score",
        "searches",
        "rerank",
        "ref_kind",
    }
)

_TS_IPV4_NET: Final[ipaddress.IPv4Network] = ipaddress.IPv4Network("100.64.0.0/10")
_TS_IPV6_NET: Final[ipaddress.IPv6Network] = ipaddress.IPv6Network("fd7a:115c:a1e0::/48")
_TS_MAGIC_DNS_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+ts\.net$"
)
_COLLECTION_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_ENV_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
_SECRET_QUERY_MARKERS: Final[tuple[str, ...]] = ("token", "secret", "key", "pass", "auth")
_FORBIDDEN_CLI_SECRET_KEYS: Final[frozenset[str]] = frozenset(
    {
        "token",
        "api_key",
        "api-key",
        "password",
        "secret",
        "auth_token",
        "auth-token",
        "bearer_token",
        "bearer-token",
    }
)
_FORBIDDEN_CLI_SECRET_FLAGS: Final[frozenset[str]] = frozenset(
    f"--{key}" for key in _FORBIDDEN_CLI_SECRET_KEYS
)
_FORBIDDEN_SSH_OPTIONS: Final[frozenset[str]] = frozenset(
    {
        "proxycommand",
        "localcommand",
        "permitlocalcommand",
        "localforward",
        "remoteforward",
        "dynamicforward",
        "remotecommand",
    }
)
_SSH_BOOL_SHORT_FLAGS: Final[frozenset[str]] = frozenset("46AaCfGgKkMNnqsTtVvXxYy")


def _has_control_or_whitespace(text: str) -> bool:
    return any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _strip_host_literal(host: str | None) -> tuple[str, bool]:
    if not isinstance(host, str):
        return "", False
    name = host.strip().lower().removesuffix(".")
    had_brackets = name.startswith("[") and name.endswith("]")
    if had_brackets:
        name = name[1:-1]
    if not name:
        return "", had_brackets
    if ":" in name:
        name = name.split("%", 1)[0]
    return name, had_brackets


def is_forbidden_collection(collection: str | None) -> bool:
    """Return True iff ``collection`` targets ``fleet-memory`` or ``fleet-memory-legacy``."""

    if not isinstance(collection, str):
        return False
    cleaned = collection
    for _ in range(3):
        decoded = unquote(cleaned)
        if decoded == cleaned:
            break
        cleaned = decoded
    cleaned = cleaned.strip().lower().replace("\\", "/")
    cleaned = cleaned.split("#", 1)[0].split("?", 1)[0].strip()
    if not cleaned:
        return False
    while True:
        if cleaned.startswith("qmd://"):
            cleaned = cleaned[len("qmd://") :].strip()
        elif cleaned.startswith("qmd:"):
            cleaned = cleaned[len("qmd:") :].strip()
        else:
            break
    if not cleaned:
        return False
    stack: list[str] = []
    for seg in cleaned.split("/"):
        s = seg.split(";", 1)[0].strip()
        if not s or s == ".":
            continue
        if s == "..":
            if stack:
                if stack[0] in FORBIDDEN_COLLECTIONS:
                    return True
                stack.pop()
            continue
        stack.append(s)
    return bool(stack) and stack[0] in FORBIDDEN_COLLECTIONS


def is_loopback_host(host: str | None) -> bool:
    """Literal loopback check without DNS resolution."""

    name, had_brackets = _strip_host_literal(host)
    if not name:
        return False
    if name == "localhost":
        return not had_brackets
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped.is_loopback
    return address.is_loopback


def is_tailscale_host(host: str | None) -> bool:
    """Literal Tailscale IP / MagicDNS check without DNS resolution."""

    name, had_brackets = _strip_host_literal(host)
    if not name:
        return False
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        if had_brackets or len(name) > 253:
            return False
        return bool(_TS_MAGIC_DNS_RE.fullmatch(name))
    if isinstance(address, ipaddress.IPv4Address):
        return address in _TS_IPV4_NET
    if address.ipv4_mapped is not None:
        return address.ipv4_mapped in _TS_IPV4_NET
    return address in _TS_IPV6_NET


def _is_bad_url_path_text(path: str) -> bool:
    return (
        "//" in path
        or "\\" in path
        or ";" in path
        or ".." in path.split("/")
        or "#" in path
        or "?" in path
        or _has_control_or_whitespace(path)
    )


def _has_bad_url_path(path: str) -> bool:
    current = path
    if _is_bad_url_path_text(current):
        return True
    for _ in range(4):
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
        if _is_bad_url_path_text(current):
            return True
    return False


def check_endpoint(
    url: str,
    *,
    transport: str = DEFAULT_TRANSPORT,
    backend: str = DEFAULT_BACKEND,
    allow_remote: bool = False,
    tls_verify: bool = True,
) -> str:
    """Return ``""`` when ``url`` is valid for the backend/transport, else an error code."""

    if not isinstance(url, str) or not url:
        return "bad_url"
    if _has_control_or_whitespace(url) or "#" in url:
        return "bad_url"
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return "bad_url"
    scheme = parts.scheme.lower()
    host = parts.hostname
    if scheme not in {"http", "https"} or not host:
        return "bad_url"
    if port is not None and not 1 <= port <= 65535:
        return "bad_url"
    if parts.username is not None or parts.password is not None:
        return "inline_secret_forbidden"
    if _has_bad_url_path(parts.path):
        return "bad_url"
    if parts.query or "?" in url:
        query_keys = [k.lower() for k, _ in parse_qsl(parts.query, keep_blank_values=True)]
        query_lower = parts.query.lower()
        if any(
            any(marker in key for marker in _SECRET_QUERY_MARKERS) for key in query_keys
        ) or any(marker in query_lower for marker in _SECRET_QUERY_MARKERS):
            return "inline_secret_forbidden"
        return "url_query_forbidden"

    if backend not in BACKENDS:
        return "bad_backend"
    if transport not in TRANSPORTS:
        return "bad_transport"
    if backend == "ssh-stdin-json" or transport == "ssh-stdin-json":
        return "ssh_stdin_json_has_no_endpoint"

    if backend == "qmd-http":
        if transport != "ssh-tunnel" or not is_loopback_host(host):
            return "qmd_requires_ssh_tunnel_loopback"
    if transport == "ssh-tunnel":
        if not is_loopback_host(host):
            return "ssh_tunnel_requires_loopback"
    elif transport == "https":
        if scheme != "https":
            return "https_required"
        if not is_loopback_host(host):
            if not tls_verify:
                return "tls_verify_required_for_remote"
            if not (is_tailscale_host(host) or allow_remote):
                return "endpoint_requires_tailscale_or_allow_remote"
    return ""


def normalized_endpoint(url: str) -> tuple[str, str, int, str]:
    """Return ``(scheme, host_clean, port, path)`` for a validated HTTP(S) URL."""

    if not isinstance(url, str) or not url or _has_control_or_whitespace(url) or "#" in url:
        raise ValueError("bad_url")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise ValueError("bad_url") from exc
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("bad_url")
    if parts.username is not None or parts.password is not None or parts.query or "?" in url:
        raise ValueError("bad_url")
    if _has_bad_url_path(parts.path):
        raise ValueError("bad_url")
    if port is None:
        port = 443 if scheme == "https" else 80
    elif not 1 <= port <= 65535:
        raise ValueError("bad_url")
    host_clean, _ = _strip_host_literal(parts.hostname)
    if not host_clean:
        raise ValueError("bad_url")
    path = parts.path.rstrip("/")
    return scheme, host_clean, port, path


def unified_embedder_fingerprint(
    model: str,
    version: str,
    dimension: int,
    query_instruction: str = "",
    document_instruction: str = "",
) -> str:
    """Compute the unified 5-field SHA-256 embedder fingerprint (64 lowercase hex)."""

    for label, value in (
        ("model", model),
        ("version", version),
        ("query_instruction", query_instruction),
        ("document_instruction", document_instruction),
    ):
        if not isinstance(value, str):
            raise ValueError(f"{label} must be a string")
    if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension <= 0:
        raise ValueError("bad_dimension")
    marker = f"{model}|{version}|{dimension}|{query_instruction}|{document_instruction}"
    return hashlib.sha256(marker.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class EmbedderIdentity:
    """Resolved local embedder metadata and 5-field SHA-256 fingerprint."""

    model: str
    version: str
    dimension: int
    query_instruction: str = ""
    document_instruction: str = ""
    fingerprint: str = ""

    def __post_init__(self) -> None:
        computed = unified_embedder_fingerprint(
            self.model,
            self.version,
            self.dimension,
            self.query_instruction,
            self.document_instruction,
        )
        if not self.fingerprint:
            object.__setattr__(self, "fingerprint", computed)

    def as_dict(self) -> dict[str, Any]:
        """Return the wire-safe metadata dictionary."""

        return {
            "model": self.model,
            "version": self.version,
            "dimension": self.dimension,
            "fingerprint": self.fingerprint,
        }


def check_local_embedder_endpoint(embedder: Any) -> None:
    """Verify that a Tier B local embedder does not target a non-loopback endpoint."""

    if embedder is None or getattr(embedder, "local", None) is True:
        return
    for attr in ("endpoint", "base_url", "url"):
        if not hasattr(embedder, attr):
            continue
        ep = getattr(embedder, attr)
        if not isinstance(ep, str) or not ep.strip():
            raise ValueError("tier_b_local_embedder_required")
        try:
            hostname = urlsplit(ep.strip()).hostname
        except ValueError as exc:
            raise ValueError("tier_b_local_embedder_required") from exc
        if not is_loopback_host(hostname):
            raise ValueError("tier_b_local_embedder_required")


_check_local_embedder_endpoint = check_local_embedder_endpoint


def _check_local_embedding_env() -> None:
    env_url = os.environ.get("MEMFW_EMBEDDING_URL", "").strip()
    if not env_url:
        return
    try:
        hostname = urlsplit(env_url).hostname
    except ValueError as exc:
        raise ValueError("tier_b_local_embedder_required") from exc
    if not is_loopback_host(hostname):
        raise ValueError("tier_b_local_embedder_required")


def _check_model_version(value: Any, *, what: str = "model_version") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a string")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch == "|" for ch in value):
        raise ValueError(f"{what} must not contain control characters or '|'")
    if len(value) > 64:
        raise ValueError(f"{what} must be at most 64 characters")
    return value


def _check_dimension(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65536:
        raise ValueError("bad_dimension")
    return value


def extract_local_embedder_identity(
    embedder: Any,
    *,
    model_name: str = "",
    model_version: str = "",
    embedding_dimension: int | None = None,
    dimension: int | None = None,
    query_instruction: str = "",
    document_instruction: str = "",
    require_local_embedder: bool = True,
) -> EmbedderIdentity:
    """Extract and validate local embedder identity (enforcing Tier B loopback gate)."""

    if require_local_embedder:
        check_local_embedder_endpoint(embedder)

    for label, value in (
        ("model_name", model_name),
        ("query_instruction", query_instruction),
        ("document_instruction", document_instruction),
    ):
        if not isinstance(value, str):
            raise ValueError(f"{label} must be a string")
    model_version = _check_model_version(model_version, what="model_version")

    for raw_dim in (embedding_dimension, dimension):
        if raw_dim is not None:
            _check_dimension(raw_dim)
    if (
        embedding_dimension is not None
        and dimension is not None
        and embedding_dimension != dimension
    ):
        raise ValueError("embedder_mismatch")
    cfg_dim = embedding_dimension if embedding_dimension is not None else dimension

    emb_model = ""
    emb_ver = ""
    emb_dim: int | None = None
    emb_qi = ""
    emb_di = ""
    if embedder is not None:
        raw_model = (
            getattr(embedder, "model", None)
            or getattr(embedder, "model_name", None)
            or getattr(embedder, "name", None)
        )
        if isinstance(raw_model, str):
            emb_model = raw_model.strip()
        raw_ver = getattr(embedder, "model_version", None)
        if raw_ver is None:
            raw_ver = getattr(embedder, "version", None)
        if isinstance(raw_ver, str):
            emb_ver = _check_model_version(raw_ver.strip(), what="embedder model_version")
        raw_emb_dim = getattr(embedder, "dimension", None)
        if raw_emb_dim is not None:
            emb_dim = _check_dimension(raw_emb_dim)
        raw_qi = getattr(embedder, "query_instruction", "")
        if isinstance(raw_qi, str):
            emb_qi = raw_qi
        raw_di = getattr(embedder, "document_instruction", "")
        if isinstance(raw_di, str):
            emb_di = raw_di

    if model_name and emb_model and model_name != emb_model:
        raise ValueError("embedder_mismatch")
    if model_version and emb_ver and model_version != emb_ver:
        raise ValueError("embedder_mismatch")
    if cfg_dim is not None and emb_dim is not None and cfg_dim != emb_dim:
        raise ValueError("embedder_mismatch")
    if query_instruction and emb_qi and query_instruction != emb_qi:
        raise ValueError("embedder_mismatch")
    if document_instruction and emb_di and document_instruction != emb_di:
        raise ValueError("embedder_mismatch")

    final_model = model_name.strip() or emb_model
    if not final_model and embedder is not None:
        fp_attr = getattr(embedder, "fingerprint", None)
        if isinstance(fp_attr, str) and fp_attr.strip():
            final_model = fp_attr.strip()
        else:
            final_model = type(embedder).__name__
    if not final_model:
        raise ValueError("embedder_model_required")

    final_version = model_version if model_version != "" else emb_ver
    final_dim = _check_dimension(cfg_dim if cfg_dim is not None else emb_dim)

    final_qi = query_instruction if query_instruction != "" else emb_qi
    final_di = document_instruction if document_instruction != "" else emb_di

    fingerprint = unified_embedder_fingerprint(
        final_model, final_version, final_dim, final_qi, final_di
    )
    return EmbedderIdentity(
        model=final_model,
        version=final_version,
        dimension=final_dim,
        query_instruction=final_qi,
        document_instruction=final_di,
        fingerprint=fingerprint,
    )


def check_remote_embedder_identity(
    local: EmbedderIdentity, remote: Mapping[str, Any] | None
) -> str | None:
    """Return ``None`` if remote embedder matches ``local``, else ``embedder_mismatch``."""

    if not isinstance(remote, Mapping) or not remote:
        return "embedder_mismatch"

    r_model = remote.get("model")
    r_name = remote.get("name")
    if r_model is not None and r_name is not None and r_model != r_name:
        return "embedder_mismatch"
    model = r_model if r_model is not None else r_name
    if not isinstance(model, str) or not model or model != local.model:
        return "embedder_mismatch"

    if (
        "version" in remote
        and "model_version" in remote
        and remote["version"] != remote["model_version"]
    ):
        return "embedder_mismatch"
    r_ver = remote.get("version") if "version" in remote else remote.get("model_version")
    if local.version != "":
        if not isinstance(r_ver, str) or r_ver != local.version:
            return "embedder_mismatch"
    elif r_ver not in (None, ""):
        return "embedder_mismatch"

    r_dim = remote.get("dimension")
    if isinstance(r_dim, bool) or not isinstance(r_dim, int) or r_dim != local.dimension:
        return "embedder_mismatch"

    r_fp = remote.get("fingerprint")
    if not isinstance(r_fp, str) or not r_fp or r_fp != local.fingerprint:
        return "embedder_mismatch"

    return None


def _parse_bool(raw: Mapping[str, Any], key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if type(value) is not bool:
        raise ValueError(f"{key} must be a boolean")
    return value


def _validate_ssh_executable(
    raw_exe: Any,
    *,
    type_or_ctrl_msg: str,
    empty_msg: str,
    invalid_msg: str,
) -> str:
    if not isinstance(raw_exe, str) or any(ch in ("\x00", "\r", "\n") for ch in raw_exe):
        raise ValueError(type_or_ctrl_msg)
    if not raw_exe.strip():
        raise ValueError(empty_msg)
    normalized = raw_exe.strip().replace("\\", "/").rstrip("/")
    exe_base = os.path.basename(normalized).strip().lower()
    if exe_base in FORBIDDEN_SHELLS:
        raise ValueError("forbidden_ssh_shell")
    if (
        not exe_base
        or raw_exe != raw_exe.strip()
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_exe)
    ):
        raise ValueError(invalid_msg)
    return raw_exe


def _check_ssh_o_value(opt: str) -> None:
    opt_clean = opt.strip().lower().lstrip("=").strip()
    parts = re.split(r"[\s=]+", opt_clean, maxsplit=1)
    opt_key = parts[0].lower()
    rest = parts[1] if len(parts) > 1 else ""
    if opt_key in _FORBIDDEN_SSH_OPTIONS:
        raise ValueError("forbidden_ssh_option")
    if opt_key == "setenv" and "=" in rest:
        inner_key = rest.split("=", 1)[0].strip().lower().replace("-", "_")
        if inner_key in SECRET_KEYS or any(
            marker in inner_key for marker in _SECRET_QUERY_MARKERS
        ):
            raise ValueError("inline_secret_forbidden")


def _validate_ssh_args(items: Sequence[Any], *, what: str) -> tuple[str, ...]:
    validated: list[str] = []
    expect_o_value = False
    for item in items:
        if not isinstance(item, str) or any(ch in ("\x00", "\r", "\n") for ch in item):
            raise ValueError(f"{what} items must be strings without null or newlines")
        if not item or not item.strip():
            raise ValueError(f"{what} items must not be empty")

        tok = item.strip()
        lower = tok.lower()
        secret_head = lower.split("=", 1)[0].strip()
        if (
            lower in _FORBIDDEN_CLI_SECRET_FLAGS
            or secret_head in _FORBIDDEN_CLI_SECRET_FLAGS
            or ("=" in lower and secret_head in _FORBIDDEN_CLI_SECRET_KEYS)
        ):
            raise ValueError("inline_secret_forbidden")

        if tok in {"-W", "-L", "-R", "-D"} or tok.startswith(("-W", "-L", "-R", "-D")):
            raise ValueError("forbidden_ssh_option")

        if expect_o_value:
            _check_ssh_o_value(tok)
            expect_o_value = False
            validated.append(item)
            continue

        if tok.startswith("-") and not tok.startswith("--") and len(tok) >= 2:
            pos = 1
            while pos < len(tok) and tok[pos] in _SSH_BOOL_SHORT_FLAGS:
                pos += 1
            if pos < len(tok):
                flag = tok[pos]
                if flag in {"W", "L", "R", "D"}:
                    raise ValueError("forbidden_ssh_option")
                if flag == "o":
                    rest = tok[pos + 1 :]
                    if not rest:
                        expect_o_value = True
                    else:
                        _check_ssh_o_value(rest)

        validated.append(item)

    if expect_o_value:
        raise ValueError("forbidden_ssh_option")
    return tuple(validated)


def _parse_ssh_argv(
    settings: Mapping[str, Any], *, required: bool
) -> tuple[tuple[str, ...], str, str, tuple[str, ...]]:
    raw_cmd = settings.get("ssh_command")
    raw_binary = settings.get("ssh_binary")
    raw_target = settings.get("ssh_target")
    raw_args = settings.get("ssh_args")

    if raw_cmd is not None:
        if not isinstance(raw_cmd, Sequence) or isinstance(raw_cmd, (str, bytes, bytearray)):
            raise ValueError("ssh_command must be a non-empty sequence of strings")
        cmd = list(raw_cmd)
        if not cmd:
            raise ValueError("ssh_command must not be empty")
        exe = _validate_ssh_executable(
            cmd[0],
            type_or_ctrl_msg="ssh_command items must be strings without null or newlines",
            empty_msg="ssh_command executable must not be empty",
            invalid_msg="ssh_command executable must be a valid executable name or path",
        )
        cmd_args = _validate_ssh_args(cmd[1:], what="ssh_command")
        if raw_target is not None or raw_args is not None or raw_binary is not None:
            raise ValueError("cannot combine ssh_command with ssh_target, ssh_binary, or ssh_args")
        return (exe, *cmd_args), exe, "", cmd_args

    if raw_binary is not None:
        ssh_binary = _validate_ssh_executable(
            raw_binary,
            type_or_ctrl_msg="ssh_binary must be a valid executable name or path",
            empty_msg="ssh_binary must be a valid executable name or path",
            invalid_msg="ssh_binary must be a valid executable name or path",
        )
    else:
        ssh_binary = "ssh"

    ssh_args: tuple[str, ...] = ()
    if raw_args is not None:
        if not isinstance(raw_args, Sequence) or isinstance(raw_args, (str, bytes, bytearray)):
            raise ValueError("ssh_args must be a sequence of strings")
        ssh_args = _validate_ssh_args(raw_args, what="ssh_args")

    if not required and raw_target is None:
        return (), ssh_binary, "", ssh_args

    if not isinstance(raw_target, str) or not raw_target or raw_target.startswith("-"):
        raise ValueError("ssh_target must be a non-empty string not starting with '-'")
    if _has_control_or_whitespace(raw_target) or "/" in raw_target or "\\" in raw_target:
        raise ValueError("ssh_target contains forbidden characters")

    return (ssh_binary, *ssh_args, raw_target), ssh_binary, raw_target, ssh_args


@dataclass(frozen=True, slots=True)
class Settings:
    """Validated settings for :class:`RemoteRecallProvider`."""

    name: str = NAME
    backend: str = DEFAULT_BACKEND
    transport: str = DEFAULT_TRANSPORT
    endpoint: str = DEFAULT_MEMFW_ENDPOINT
    collection: str = ""
    token_env: str = ""
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    allow_remote: bool = False
    tls_verify: bool = True
    ca_file: str = ""
    clearance: frozenset[str] = REMOTE_CLEARANCE
    tier: str = "B"
    verify_embedder: bool = False
    fallback_to_tier_c: bool = False
    model_name: str = ""
    model_version: str = ""
    embedding_dimension: int | None = None
    query_instruction: str = ""
    document_instruction: str = ""
    expected_authority_head: str = ""
    ssh_argv: tuple[str, ...] = ()
    ssh_binary: str = "ssh"
    ssh_target: str = ""
    ssh_args: tuple[str, ...] = ()
    min_score: float = 0.0
    searches: tuple[str, ...] = ("lex", "vec")
    rerank: bool = False
    ref_kind: str = "auto"
    vault: Path | None = None
    embedder: Any = field(default=None, repr=False, compare=False)
    embedder_identity: EmbedderIdentity | None = None

    @property
    def vault_path(self) -> Path | None:
        """Alias for ``vault``."""

        return self.vault

    @classmethod
    def from_mapping(cls, settings: Mapping[str, Any] | None) -> Settings:
        """Validate and construct :class:`Settings` from an operator mapping."""

        if settings is None:
            settings = {}
        if not isinstance(settings, Mapping):
            raise ValueError("settings must be a mapping")
        if any(not isinstance(k, str) for k in settings):
            raise ValueError("setting keys must be strings")

        # Reject inline secret keys before unknown-key reporting and never echo values.
        for key in settings:
            if key.lower() in SECRET_KEYS:
                raise ValueError("inline_secret_forbidden")

        unknown = sorted(set(settings) - KNOWN)
        if unknown:
            raise ValueError("unknown remote settings: " + ", ".join(unknown))

        raw_name = settings.get("name", NAME)
        if not isinstance(raw_name, str):
            raise ValueError("name must be a string")
        name = check_name(raw_name, what="provider")

        raw_vault = settings.get("vault")
        vault_path: Path | None = None
        if raw_vault is not None:
            if isinstance(raw_vault, Path):
                if not str(raw_vault).strip():
                    raise ValueError("vault must not be empty")
                vault_path = raw_vault.expanduser()
            elif isinstance(raw_vault, str):
                if not raw_vault.strip():
                    raise ValueError("vault must not be empty")
                vault_path = Path(raw_vault.strip()).expanduser()
            else:
                raise ValueError("vault must be a path or string")

        raw_backend = settings.get("backend")
        raw_transport = settings.get("transport")
        if raw_backend is not None and not isinstance(raw_backend, str):
            raise ValueError("backend must be a string")
        if raw_transport is not None and not isinstance(raw_transport, str):
            raise ValueError("transport must be a string")

        if raw_transport == "ssh-stdin-json" and raw_backend is None:
            backend = "ssh-stdin-json"
        else:
            backend = raw_backend if raw_backend is not None else DEFAULT_BACKEND

        if backend == "ssh-stdin-json" and raw_transport is None:
            transport = "ssh-stdin-json"
        else:
            transport = raw_transport if raw_transport is not None else DEFAULT_TRANSPORT

        if backend not in BACKENDS:
            raise ValueError(f"unsupported backend: {backend}")
        if transport not in TRANSPORTS:
            raise ValueError(f"unsupported transport: {transport}")
        if (backend == "ssh-stdin-json") != (transport == "ssh-stdin-json"):
            raise ValueError("ssh-stdin-json backend requires ssh-stdin-json transport")

        raw_collection = settings.get("collection", "")
        if raw_collection is None:
            raw_collection = ""
        if not isinstance(raw_collection, str):
            raise ValueError("collection must be a string")
        if raw_collection:
            if is_forbidden_collection(raw_collection):
                raise ValueError("forbidden_collection")
            if (
                _has_control_or_whitespace(raw_collection)
                or raw_collection.startswith((".", "/"))
                or raw_collection.endswith((".", "/"))
                or ".." in raw_collection
                or "//" in raw_collection
                or any(ch in raw_collection for ch in "%?#:\\")
                or any(seg in ("", ".", "..") for seg in raw_collection.split("/"))
                or not _COLLECTION_RE.fullmatch(raw_collection)
            ):
                raise ValueError("invalid collection name")
        collection = raw_collection
        if backend == "qmd-http" and not collection:
            raise ValueError("qmd-http requires a non-empty collection")

        raw_clearance = settings.get("clearance", DEFAULT_CLEARANCE)
        if not isinstance(raw_clearance, str):
            raise ValueError("clearance must be a comma-separated string")
        clearance_tokens = [
            token.strip().lower() for token in raw_clearance.split(",") if token.strip()
        ]
        if "local-private" in clearance_tokens:
            raise ValueError("local_private_off_host_forbidden")
        clearance = frozenset(clearance_tokens)
        if not clearance or not clearance <= REMOTE_CLEARANCE:
            raise ValueError("clearance must be a non-empty subset of public,shared")

        allow_remote = _parse_bool(settings, "allow_remote", False)
        tls_verify = _parse_bool(settings, "tls_verify", True)

        raw_ca = settings.get("ca_file", "")
        if raw_ca is None:
            raw_ca = ""
        if not isinstance(raw_ca, str) or "\x00" in raw_ca:
            raise ValueError("ca_file must be a valid path string")
        ca_file = ""
        if raw_ca.strip():
            expanded_ca = os.path.expanduser(raw_ca.strip())
            if not os.path.isfile(expanded_ca):
                raise ValueError("ca_file must exist as a regular file")
            ca_file = os.path.abspath(expanded_ca)

        raw_token_env = settings.get("token_env")
        raw_api_key_env = settings.get("api_key_env")
        if raw_token_env is not None and not isinstance(raw_token_env, str):
            raise ValueError("token_env must be a string")
        if raw_api_key_env is not None and not isinstance(raw_api_key_env, str):
            raise ValueError("api_key_env must be a string")
        t_env = raw_token_env or ""
        a_env = raw_api_key_env or ""
        if t_env and a_env and t_env != a_env:
            raise ValueError("token_env and api_key_env cannot conflict")
        token_env = t_env or a_env
        if token_env and not _ENV_NAME_RE.fullmatch(token_env):
            raise ValueError("token_env must match ^[A-Z_][A-Z0-9_]{0,63}$")

        raw_endpoint = settings.get("endpoint")
        raw_url = settings.get("url")
        if raw_endpoint is not None and not isinstance(raw_endpoint, str):
            raise ValueError("endpoint must be a string")
        if raw_url is not None and not isinstance(raw_url, str):
            raise ValueError("url must be a string")
        if raw_endpoint is not None and raw_url is not None and raw_endpoint != raw_url:
            raise ValueError("endpoint and url cannot conflict")
        explicit_ep = raw_endpoint if raw_endpoint is not None else raw_url

        if backend == "ssh-stdin-json":
            if explicit_ep is not None and explicit_ep != "":
                raise ValueError("ssh_stdin_json_has_no_endpoint")
            endpoint = ""
        else:
            default_ep = (
                DEFAULT_QMD_ENDPOINT if backend == "qmd-http" else DEFAULT_MEMFW_ENDPOINT
            )
            candidate_ep = explicit_ep if explicit_ep is not None else default_ep
            ep_error = check_endpoint(
                candidate_ep,
                transport=transport,
                backend=backend,
                allow_remote=allow_remote,
                tls_verify=tls_verify,
            )
            if ep_error:
                raise ValueError(ep_error)
            endpoint = candidate_ep.rstrip("/")

        ssh_argv, ssh_binary, ssh_target, ssh_args = _parse_ssh_argv(
            settings, required=(backend == "ssh-stdin-json")
        )

        raw_timeout = settings.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        if type(raw_timeout) not in (int, float) or not math.isfinite(raw_timeout):
            raise ValueError("timeout_seconds must be a finite number")
        if not 0 < raw_timeout <= MAX_TIMEOUT_SECONDS:
            raise ValueError(f"timeout_seconds must be in (0, {MAX_TIMEOUT_SECONDS:g}]")
        timeout_seconds = float(raw_timeout)

        raw_min_score = settings.get("min_score", 0.0)
        if type(raw_min_score) not in (int, float) or not math.isfinite(raw_min_score):
            raise ValueError("min_score must be a finite number")
        if not 0.0 <= raw_min_score <= 1.0:
            raise ValueError("min_score must be in [0.0, 1.0]")
        min_score = float(raw_min_score)

        raw_searches = settings.get("searches", ("lex", "vec"))
        if (
            not isinstance(raw_searches, Sequence)
            or isinstance(raw_searches, (str, bytes, bytearray))
            or not 1 <= len(raw_searches) <= len(SEARCH_TYPES)
            or any(item not in SEARCH_TYPES for item in raw_searches)
            or len(set(raw_searches)) != len(raw_searches)
        ):
            raise ValueError("searches must be a non-empty sequence of distinct lex/vec/hyde")
        searches = tuple(raw_searches)

        rerank = _parse_bool(settings, "rerank", False)

        raw_ref_kind = settings.get("ref_kind", "auto")
        if not isinstance(raw_ref_kind, str) or raw_ref_kind not in REF_KINDS:
            raise ValueError("ref_kind must be 'auto', 'memory_id', or 'path'")
        ref_kind = raw_ref_kind

        raw_tier = settings.get("tier", "B")
        if not isinstance(raw_tier, str) or raw_tier not in TIERS:
            raise ValueError("tier must be 'B' or 'C'")
        tier = raw_tier

        fallback_to_tier_c = _parse_bool(settings, "fallback_to_tier_c", False)

        raw_model_name = settings.get("model_name", "")
        if raw_model_name is None:
            raw_model_name = ""
        if not isinstance(raw_model_name, str) or any(
            ord(ch) < 32 or ord(ch) == 127 or ch == "|" for ch in raw_model_name
        ):
            raise ValueError("model_name must be a clean string")
        model_name = raw_model_name.strip()

        raw_model_version = settings.get("model_version", "")
        if raw_model_version is None:
            raw_model_version = ""
        model_version = _check_model_version(raw_model_version, what="model_version")

        raw_dim = settings.get("embedding_dimension")
        embedding_dimension: int | None = (
            _check_dimension(raw_dim) if raw_dim is not None else None
        )

        raw_qi = settings.get("query_instruction", "")
        raw_di = settings.get("document_instruction", "")
        if raw_qi is None:
            raw_qi = ""
        if raw_di is None:
            raw_di = ""
        if not isinstance(raw_qi, str):
            raise ValueError("query_instruction must be a string")
        if not isinstance(raw_di, str):
            raise ValueError("document_instruction must be a string")

        raw_auth_head = settings.get("expected_authority_head", "")
        if raw_auth_head is None:
            raw_auth_head = ""
        if not isinstance(raw_auth_head, str) or _has_control_or_whitespace(raw_auth_head):
            raise ValueError("expected_authority_head must be a string without whitespace/controls")
        expected_authority_head = raw_auth_head

        embedder = settings.get("embedder")
        raw_verify = settings.get("verify_embedder")
        if raw_verify is not None:
            if type(raw_verify) is not bool:
                raise ValueError("verify_embedder must be a boolean")
            verify_embedder = raw_verify
        else:
            verify_embedder = (tier == "B") and (
                embedder is not None or bool(model_name) or bool(model_version)
            )

        if tier == "B":
            check_local_embedder_endpoint(embedder)
            _check_local_embedding_env()

        embedder_identity: EmbedderIdentity | None = None
        if embedder is not None and (
            verify_embedder or (tier == "B" and getattr(embedder, "dimension", None) is not None)
        ):
            embedder_identity = extract_local_embedder_identity(
                embedder,
                model_name=model_name,
                model_version=model_version,
                embedding_dimension=embedding_dimension,
                query_instruction=raw_qi,
                document_instruction=raw_di,
                require_local_embedder=(tier == "B"),
            )
        elif verify_embedder and embedding_dimension is not None:
            embedder_identity = extract_local_embedder_identity(
                None,
                model_name=model_name,
                model_version=model_version,
                embedding_dimension=embedding_dimension,
                query_instruction=raw_qi,
                document_instruction=raw_di,
                require_local_embedder=(tier == "B"),
            )

        return cls(
            name=name,
            backend=backend,
            transport=transport,
            endpoint=endpoint,
            collection=collection,
            token_env=token_env,
            timeout_seconds=timeout_seconds,
            allow_remote=allow_remote,
            tls_verify=tls_verify,
            ca_file=ca_file,
            clearance=clearance,
            tier=tier,
            verify_embedder=verify_embedder,
            fallback_to_tier_c=fallback_to_tier_c,
            model_name=model_name,
            model_version=model_version,
            embedding_dimension=embedding_dimension,
            query_instruction=raw_qi,
            document_instruction=raw_di,
            expected_authority_head=expected_authority_head,
            ssh_argv=ssh_argv,
            ssh_binary=ssh_binary,
            ssh_target=ssh_target,
            ssh_args=ssh_args,
            min_score=min_score,
            searches=searches,
            rerank=rerank,
            ref_kind=ref_kind,
            vault=vault_path,
            embedder=embedder,
            embedder_identity=embedder_identity,
        )


__all__ = [
    "BACKENDS",
    "DEFAULT_BACKEND",
    "DEFAULT_CLEARANCE",
    "DEFAULT_MEMFW_ENDPOINT",
    "DEFAULT_QMD_ENDPOINT",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_TRANSPORT",
    "FORBIDDEN_COLLECTIONS",
    "FORBIDDEN_SHELLS",
    "KNOWN",
    "MAX_QUERY_CHARS",
    "MAX_RESPONSE_BYTES",
    "MAX_TIMEOUT_SECONDS",
    "NAME",
    "PROXY_ENV_VARS",
    "REF_KINDS",
    "SEARCH_TYPES",
    "SECRET_KEYS",
    "TIERS",
    "TRANSPORTS",
    "VERSION",
    "EmbedderIdentity",
    "Settings",
    "check_endpoint",
    "check_local_embedder_endpoint",
    "check_remote_embedder_identity",
    "extract_local_embedder_identity",
    "is_forbidden_collection",
    "is_loopback_host",
    "is_tailscale_host",
    "normalized_endpoint",
    "unified_embedder_fingerprint",
]
