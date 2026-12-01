"""The embedder: memfw's own, never a new model.

Inside memfw the runtime hands the factory its embedding provider (the one
``MEMFW_EMBEDDING_*`` configures, which the hybrid provider uses too) as the
``embedder`` setting; that object is used as given. Outside the runtime (the
``memfw-adapter-qdrant sync`` command, the standalone wheel) the same
environment variables build :class:`EnvEmbedder`, a standard-library client
of the same OpenAI-compatible ``/v1/embeddings`` endpoint with the same
``fingerprint`` as memfw's ``HttpEmbeddingProvider`` (model, dimension and
the empty instructions), so vectors written by ``sync`` and queries embedded
in the server agree. Points carry the fingerprint and a search only matches
points of the current one.

The endpoint is the operator's (environment only). A loopback endpoint never
goes through a proxy; redirects are refused.

Request timeout and batch size (texts per request) default to 30 s and 16.
A slow CPU-only host may need a smaller batch and a longer timeout: the
adapter options ``embedding_timeout_seconds`` / ``embedding_batch_size`` set
them, else ``MEMFW_EMBEDDING_TIMEOUT`` / ``MEMFW_EMBEDDING_BATCH_SIZE``
(options win). Timeout is in (0, 600] seconds, batch size in [1, 256]. Neither
changes a vector, so neither is part of the fingerprint. They apply to this
client only: an embedder the runtime injects keeps its own settings.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib import import_module
from typing import Any, Protocol
from urllib.parse import urlsplit

from .http import ResponseTooLarge, open_url, read_capped

DEFAULT_TIMEOUT = 30.0
DEFAULT_BATCH_SIZE = 16
MAX_TIMEOUT = 600.0
MAX_BATCH_SIZE = 256
TIMEOUT_ENV = "MEMFW_EMBEDDING_TIMEOUT"
#: HTTP statuses that refuse this one input (bad, too large, unprocessable).
REJECTING_STATUS = frozenset({400, 413, 422})
BATCH_SIZE_ENV = "MEMFW_EMBEDDING_BATCH_SIZE"
VERSION_ENV = "MEMFW_EMBEDDING_VERSION"


def check_model_version(value: Any, *, what: str = "model_version") -> str:
    """Validate an optional embedder version tag (<=64 chars, no control chars or ``|``)."""

    if not isinstance(value, str):
        raise ValueError(f"{what} must be a string")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch == "|" for ch in value):
        raise ValueError(f"{what} must not contain control characters or '|'")
    if len(value) > 64:
        raise ValueError(f"{what} must be at most 64 characters")
    return value


def unified_embedder_fingerprint(
    model: str,
    version: str,
    dimension: int,
    query_instruction: str = "",
    document_instruction: str = "",
) -> str:
    """Unified 5-field SHA-256 embedder fingerprint (64 lowercase hex characters)."""

    for label, value in (
        ("model", model),
        ("version", version),
        ("query_instruction", query_instruction),
        ("document_instruction", document_instruction),
    ):
        if not isinstance(value, str):
            raise ValueError(f"{label} must be a string")
    if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension <= 0:
        raise ValueError("dimension must be a positive integer")
    marker = f"{model}|{version}|{dimension}|{query_instruction}|{document_instruction}"
    return hashlib.sha256(marker.encode("utf-8")).hexdigest()


def check_embedder_fingerprint(actual: str, expected: str) -> str | None:
    """Return ``None`` iff both fingerprints are non-empty equal strings."""

    if (
        isinstance(actual, str)
        and isinstance(expected, str)
        and actual
        and expected
        and actual == expected
    ):
        return None
    return "embedder_mismatch"


def check_timeout(value: Any, *, what: str = "embedding_timeout_seconds") -> float:
    """A request timeout in (0, 600] seconds."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{what} must be a number")
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise ValueError(f"{what} must be in (0, {MAX_TIMEOUT:g}]")
    return float(value)


def check_batch_size(value: Any, *, what: str = "embedding_batch_size") -> int:
    """Texts per embedding request, in [1, 256]."""

    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{what} must be an integer")
    if not 1 <= value <= MAX_BATCH_SIZE:
        raise ValueError(f"{what} must be in [1, {MAX_BATCH_SIZE}]")
    return value


class Embedder(Protocol):
    dimension: int

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]: ...


class EmbedderError(Exception):
    """The embedding endpoint failed; ``code`` is a fixed reason."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def fingerprint_of(embedder: Any) -> str:
    """The embedder's ``fingerprint`` (or model and dimension); 16 hex chars."""

    marker = str(getattr(embedder, "fingerprint", "") or "")
    if not marker:
        marker = f"{getattr(embedder, 'model', type(embedder).__name__)}|{dimension_of(embedder)}"
    return hashlib.sha256(marker.encode("utf-8")).hexdigest()[:16]


def dimension_of(embedder: Any) -> int:
    value = getattr(embedder, "dimension", None)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65536:
        raise EmbedderError("bad_dimension")
    return value


FINGERPRINT_SWITCH = "MEMFW_CATALOG_EMBEDDER_QDRANT"
VERSION_ENV = "MEMFW_EMBEDDING_VERSION"
QUERY_INSTRUCTION_ENV = "MEMFW_EMBEDDING_QUERY_INSTRUCTION"
DOCUMENT_INSTRUCTION_ENV = "MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION"


def fingerprint_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """The rev37 behavior is opt-in; every legacy caller keeps the old formula."""

    env = os.environ if environ is None else environ
    return env.get(FINGERPRINT_SWITCH) == "1"


def embedding_instruction(
    role: str, environ: Mapping[str, str] | None = None
) -> str:
    """The role's environment instruction, or the legacy empty string when off."""

    env = os.environ if environ is None else environ
    if not fingerprint_enabled(env):
        return ""
    name = QUERY_INSTRUCTION_ENV if role == "query" else DOCUMENT_INSTRUCTION_ENV
    return env.get(name, "")


def instructed_texts(
    texts: Sequence[str], *, role: str, environ: Mapping[str, str] | None = None
) -> list[str]:
    """Apply exactly the instruction that participates in the canonical fingerprint."""

    instruction = embedding_instruction(role, environ)
    return [instruction + text for text in texts] if instruction else list(texts)


def _embedder_attribute_text(embedder: Any, name: str) -> str:
    value = getattr(embedder, name, "")
    return "" if value is None else str(value)


@dataclass(frozen=True, slots=True)
class EmbedderView:
    """The complete immutable opt-in embedder configuration captured at construction."""

    model: str
    version: str
    dimension: int
    query_instruction: str
    document_instruction: str
    fingerprint: str
    embedder_class: type[Any]
    execution_version: str
    execution_query_instruction: str
    execution_document_instruction: str

    @property
    def collection(self) -> str:
        return f"memfw-{self.fingerprint}"

    def texts(self, texts: Sequence[str], *, role: str) -> list[str]:
        instruction = self.query_instruction if role == "query" else self.document_instruction
        return [instruction + text for text in texts] if instruction else list(texts)

    def matches_execution(self, embedder: Any) -> bool:
        """Whether the mutable object is still the execution identity that was frozen."""

        model = str(getattr(embedder, "model", "") or type(embedder).__name__)
        return (
            type(embedder) is self.embedder_class
            and model == self.model
            and _embedder_attribute_text(embedder, "version") == self.execution_version
            and dimension_of(embedder) == self.dimension
            and _embedder_attribute_text(embedder, "query_instruction")
            == self.execution_query_instruction
            and _embedder_attribute_text(embedder, "document_instruction")
            == self.execution_document_instruction
        )


def embedder_view_of(
    embedder: Any, environ: Mapping[str, str] | None = None
) -> EmbedderView:
    """Capture every vector-semantics input once; later env/object changes cannot split it."""

    contract = import_module("memfw_catalog_contract")
    env = os.environ if environ is None else environ
    model = str(getattr(embedder, "model", "") or type(embedder).__name__)
    version = env.get(VERSION_ENV, "") if fingerprint_enabled(env) else ""
    dimension = dimension_of(embedder)
    query_instruction = embedding_instruction("query", env)
    document_instruction = embedding_instruction("document", env)
    fingerprint = contract.embedder_fingerprint(
        model,
        version,
        dimension,
        query_instruction,
        document_instruction,
    )
    return EmbedderView(
        model=model,
        version=version,
        dimension=dimension,
        query_instruction=query_instruction,
        document_instruction=document_instruction,
        fingerprint=fingerprint,
        embedder_class=type(embedder),
        execution_version=_embedder_attribute_text(embedder, "version"),
        execution_query_instruction=_embedder_attribute_text(embedder, "query_instruction"),
        execution_document_instruction=_embedder_attribute_text(
            embedder, "document_instruction"
        ),
    )


def canonical_fingerprint_of(
    embedder: Any, environ: Mapping[str, str] | None = None
) -> str:
    """The contract's full sha256, with version and instructions read independently."""

    return embedder_view_of(embedder, environ).fingerprint


def projection_collection_of(
    embedder: Any, environ: Mapping[str, str] | None = None
) -> str:
    return embedder_view_of(embedder, environ).collection


class EnvEmbedder:
    """OpenAI-compatible embeddings from ``MEMFW_EMBEDDING_URL`` / ``_MODEL`` / ``_DIMENSION``."""

    def __init__(
        self,
        endpoint: str,
        *,
        model: str,
        dimension: int,
        timeout: float = DEFAULT_TIMEOUT,
        batch_size: int = DEFAULT_BATCH_SIZE,
        model_version: str = "",
    ) -> None:
        scheme = urlsplit(endpoint).scheme if isinstance(endpoint, str) else ""
        if scheme not in {"http", "https"}:
            raise ValueError("MEMFW_EMBEDDING_URL must be an http(s) URL")
        self.endpoint = endpoint
        self.model = model
        self.dimension = dimension
        self.timeout = check_timeout(timeout, what="timeout")
        self.batch_size = check_batch_size(batch_size, what="batch_size")
        self.model_version = check_model_version(model_version, what="model_version")

    @property
    def fingerprint(self) -> str:
        """As ``memfw.notes.HttpEmbeddingProvider`` without instructions."""

        if self.model_version:
            marker = f"{self.model}|{self.model_version}|{self.dimension}||"
        else:
            marker = f"{self.model}|{self.dimension}||"
        return hashlib.sha256(marker.encode("utf-8")).hexdigest()[:16]

    def embed(
        self, texts: Sequence[str], *, role: str = "document", timeout: float | None = None
    ) -> list[list[float]]:
        """Vectors of ``texts``; ``timeout`` (per request) may only shorten ``self.timeout``.

        Errors: ``embedding_rejected`` (HTTP 400, 413 or 422: the endpoint
        refuses this input, e.g. too long; retrying the same text will not help),
        ``embedding_refused`` (any other 4xx: wrong path, auth, rate limit; the
        endpoint or its configuration), ``embedding_unreachable`` (timeout,
        connection error, 5xx),
        ``embedding_response_too_large``, ``embedding_bad_response``.
        """

        del role  # no instructions, like the provider memfw builds from the environment
        if timeout is not None and (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout must be a positive number")
        limit = self.timeout if timeout is None else min(self.timeout, float(timeout))
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            batch = list(texts[start : start + self.batch_size])
            body = json.dumps({"model": self.model, "input": batch}).encode("utf-8")
            request = urllib.request.Request(
                self.endpoint, data=body, headers={"Content-Type": "application/json"}
            )
            try:
                with open_url(request, limit) as response:
                    raw = read_capped(response)
            except urllib.error.HTTPError as exc:
                # Checked before URLError (its base class). Only 400/413/422 are an
                # answer about this input; any other 4xx (401, 403, 404, 405, 429, ...)
                # is the endpoint or its configuration, and 5xx is the endpoint failing.
                if exc.code in REJECTING_STATUS:
                    code = "embedding_rejected"
                elif 400 <= exc.code < 500:
                    code = "embedding_refused"
                else:
                    code = "embedding_unreachable"
                raise EmbedderError(code) from None
            except ResponseTooLarge:
                # Checked before any OSError mapping: a cap breach is never "unreachable".
                raise EmbedderError("embedding_response_too_large") from None
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                TimeoutError,
                OSError,
                ValueError,
            ):
                raise EmbedderError("embedding_unreachable") from None
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise EmbedderError("embedding_bad_response") from None
            rows = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(rows, list) or len(rows) != len(batch):
                raise EmbedderError("embedding_bad_response")
            for row in sorted(rows, key=lambda item: int(item.get("index", 0))):
                vector = row.get("embedding") if isinstance(row, dict) else None
                if not isinstance(vector, list) or len(vector) != self.dimension:
                    raise EmbedderError("embedding_bad_response")
                values = [float(value) for value in vector]
                if not all(math.isfinite(value) for value in values):
                    raise EmbedderError("embedding_bad_response")
                vectors.append(values)
        return vectors


def _env_number(env: Mapping[str, str], name: str, parse: type[float] | type[int]) -> Any:
    raw = (env.get(name) or "").strip()
    if not raw:
        return None
    try:
        return parse(raw)
    except ValueError:
        kind = "a number" if parse is float else "an integer"
        raise ValueError(f"{name} must be {kind}") from None


def embedder_from_env(
    environ: Mapping[str, str] | None = None,
    *,
    timeout: float | None = None,
    batch_size: int | None = None,
    model_version: str | None = None,
) -> EnvEmbedder | None:
    """memfw's ``MEMFW_EMBEDDING_*`` settings (same defaults), or None without a URL.

    ``timeout`` / ``batch_size`` (the adapter options) win over
    ``MEMFW_EMBEDDING_TIMEOUT`` / ``MEMFW_EMBEDDING_BATCH_SIZE``; both fall
    back to 30 s and 16. ``model_version`` wins over ``MEMFW_EMBEDDING_VERSION``
    when provided. A bad value raises ``ValueError``.
    """

    env = os.environ if environ is None else environ
    endpoint = env.get("MEMFW_EMBEDDING_URL")
    if not endpoint:
        return None
    timeout_name = "embedding_timeout_seconds"
    if timeout is None:
        timeout, timeout_name = _env_number(env, TIMEOUT_ENV, float), TIMEOUT_ENV
    batch_name = "embedding_batch_size"
    if batch_size is None:
        batch_size, batch_name = _env_number(env, BATCH_SIZE_ENV, int), BATCH_SIZE_ENV
    if model_version is None:
        raw_version = env.get(VERSION_ENV)
        if raw_version is None:
            version = ""
        else:
            check_model_version(raw_version, what=VERSION_ENV)
            version = raw_version.strip()
    else:
        version = check_model_version(model_version, what="model_version")
    return EnvEmbedder(
        endpoint,
        model=env.get("MEMFW_EMBEDDING_MODEL", "embedding-model"),
        dimension=int(env.get("MEMFW_EMBEDDING_DIMENSION", "1024")),
        timeout=DEFAULT_TIMEOUT if timeout is None else check_timeout(timeout, what=timeout_name),
        batch_size=(
            DEFAULT_BATCH_SIZE
            if batch_size is None
            else check_batch_size(batch_size, what=batch_name)
        ),
        model_version=version,
    )


__all__ = [
    "BATCH_SIZE_ENV",
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_TIMEOUT",
    "MAX_BATCH_SIZE",
    "MAX_TIMEOUT",
    "REJECTING_STATUS",
    "TIMEOUT_ENV",
    "VERSION_ENV",
    "Embedder",
    "EmbedderError",
    "EmbedderView",
    "EnvEmbedder",
    "canonical_fingerprint_of",
    "check_batch_size",
    "check_embedder_fingerprint",
    "check_model_version",
    "check_timeout",
    "dimension_of",
    "embedder_from_env",
    "embedder_view_of",
    "embedding_instruction",
    "fingerprint_enabled",
    "fingerprint_of",
    "instructed_texts",
    "projection_collection_of",
    "unified_embedder_fingerprint",
]
