"""Configuration, media-kind, privacy, candidate-ID, and destination validation."""

from __future__ import annotations

import math
import os
import re
import stat
import threading
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal

import yaml

from .errors import (
    INVALID_CONFIG,
    INVALID_ID,
    INVALID_PRIVACY,
    QUEUE_OVERLAPS_NOTES,
    UNSAFE_DEST,
    UNSUPPORTED_TYPE,
    OcrIngestError,
)

MediaKind = Literal["pdf", "image"]

PDF_EXTENSIONS: Final[frozenset[str]] = frozenset({".pdf"})
IMAGE_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}
)
SUPPORTED_EXTENSIONS: Final[frozenset[str]] = PDF_EXTENSIONS | IMAGE_EXTENSIONS

CANONICAL_PRIVACY_CLASSES: Final[frozenset[str]] = frozenset(
    {"public", "shared", "local-private"}
)
DEFAULT_PRIVACY: Final[str] = "local-private"
VALID_OCR_ENGINES: Final[frozenset[str]] = frozenset({"paddle", "mineru"})
DEFAULT_OCR_ENGINE: Final[str] = "paddle"
DEFAULT_OCR_LANG: Final[str] = "en"

MAX_CONFIG_BYTES: Final[int] = 1 << 20

_CANDIDATE_ID_RE: Final[re.Pattern[str]] = re.compile(r"\A[0-9a-f]{16}\Z")
_DRIVE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z]:")


def detect_media_kind(path: Path) -> MediaKind:
    """Classify ``path`` as ``'pdf'`` or ``'image'`` by extension, else fail closed."""

    suffix = path.suffix.lower()
    if suffix in PDF_EXTENSIONS:
        return "pdf"
    if suffix in IMAGE_EXTENSIONS:
        return "image"
    raise OcrIngestError(UNSUPPORTED_TYPE, exit_code=2)


def require_canonical_privacy(raw: object) -> str:
    """Validate that ``raw`` is one of the canonical privacy class strings."""

    if not isinstance(raw, str):
        raise OcrIngestError(INVALID_PRIVACY, exit_code=2)
    if not raw or raw != raw.strip() or raw not in CANONICAL_PRIVACY_CLASSES:
        raise OcrIngestError(INVALID_PRIVACY, exit_code=2)
    return raw


def validate_candidate_id(candidate_id: object) -> str:
    """Validate that ``candidate_id`` is a 16-character lowercase hex string."""

    if not isinstance(candidate_id, str) or not _CANDIDATE_ID_RE.match(candidate_id):
        raise OcrIngestError(INVALID_ID, exit_code=2)
    return candidate_id


def validate_dest_subdir(dest: object) -> tuple[str, ...]:
    """Syntactically validate ``--dest`` relative subdirectory and return NFC segments."""

    if not isinstance(dest, str):
        raise OcrIngestError(UNSAFE_DEST, exit_code=1)
    if not dest or dest != dest.strip():
        raise OcrIngestError(UNSAFE_DEST, exit_code=1)
    if "\x00" in dest or "\\" in dest or dest.startswith("/") or _DRIVE_RE.match(dest):
        raise OcrIngestError(UNSAFE_DEST, exit_code=1)
    if "//" in dest:
        raise OcrIngestError(UNSAFE_DEST, exit_code=1)

    cleaned = dest[:-1] if dest.endswith("/") else dest
    if not cleaned:
        raise OcrIngestError(UNSAFE_DEST, exit_code=1)

    segments: list[str] = []
    for raw_seg in cleaned.split("/"):
        if raw_seg in ("", ".", "..") or not raw_seg.strip():
            raise OcrIngestError(UNSAFE_DEST, exit_code=1)
        if any(unicodedata.category(ch)[0] == "C" for ch in raw_seg):
            raise OcrIngestError(UNSAFE_DEST, exit_code=1)
        normalized = unicodedata.normalize("NFC", raw_seg)
        if (
            normalized in ("", ".", "..")
            or not normalized.strip()
            or "/" in normalized
            or "\\" in normalized
            or "\x00" in normalized
        ):
            raise OcrIngestError(UNSAFE_DEST, exit_code=1)
        segments.append(normalized)
    return tuple(segments)


def _validate_positive_finite(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    result = float(value)
    # Longer than threading.TIMEOUT_MAX cannot be waited on; it is a bad
    # setting (exit 2), not an internal error later (M-5).
    if not math.isfinite(result) or result <= 0.0 or result > threading.TIMEOUT_MAX:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    return result


def _validate_int_min(value: object, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    if value < minimum:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    return value


def _validate_server_command(command: object) -> tuple[str, ...]:
    if not isinstance(command, tuple) or not command:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    if not isinstance(command[0], str) or not command[0].strip() or "\x00" in command[0]:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    for token in command[1:]:
        if not isinstance(token, str) or "\x00" in token:
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    return command


def _validate_ocr_engine(value: object) -> str:
    if not isinstance(value, str) or value not in VALID_OCR_ENGINES:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    return value


def _validate_ocr_lang(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or "\x00" in value
        or "\n" in value
        or "\r" in value
    ):
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    return value


@dataclass(frozen=True, slots=True)
class IngestConfig:
    """Validated runtime configuration for OCR ingestion."""

    candidates_dir: Path
    server_command: tuple[str, ...]
    async_pages: int = 50
    poll_seconds: float = 10.0
    job_timeout: float = 7200.0
    min_chars_per_page: int = 200
    privacy: str = DEFAULT_PRIVACY
    ocr_engine: str = DEFAULT_OCR_ENGINE
    ocr_lang: str = DEFAULT_OCR_LANG
    server_env: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.candidates_dir, Path):
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)
        raw_dir = str(self.candidates_dir)
        if not raw_dir or "\x00" in raw_dir:
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)
        _validate_server_command(self.server_command)
        _validate_int_min(self.async_pages, 1)
        _validate_positive_finite(self.poll_seconds)
        _validate_positive_finite(self.job_timeout)
        _validate_int_min(self.min_chars_per_page, 0)
        require_canonical_privacy(self.privacy)
        _validate_ocr_engine(self.ocr_engine)
        _validate_ocr_lang(self.ocr_lang)
        if not isinstance(self.server_env, Mapping):
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)
        for key, val in self.server_env.items():
            if not isinstance(key, str) or not key or not isinstance(val, str):
                raise OcrIngestError(INVALID_CONFIG, exit_code=2)
            if "\x00" in key or "\x00" in val:
                raise OcrIngestError(INVALID_CONFIG, exit_code=2)

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any],
        *,
        candidates_dir: Path | None = None,
        server_command: Sequence[str] | None = None,
        async_pages: int | None = None,
        poll_seconds: float | None = None,
        job_timeout: float | None = None,
        min_chars_per_page: int | None = None,
        privacy: object = None,
        ocr_engine: object = None,
        ocr_lang: object = None,
    ) -> IngestConfig:
        """Build a validated ``IngestConfig`` from a mapping with optional CLI overrides."""

        raw_candidates = (
            candidates_dir if candidates_dir is not None else data.get("candidates_dir")
        )
        if isinstance(raw_candidates, str):
            if not raw_candidates.strip():
                raise OcrIngestError(INVALID_CONFIG, exit_code=2)
            resolved_dir = Path(raw_candidates)
        elif isinstance(raw_candidates, Path):
            resolved_dir = raw_candidates
        else:
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)

        raw_cmd: object
        if server_command is not None and len(server_command) > 0:
            raw_cmd = tuple(server_command)
        else:
            cfg_cmd = data.get("server_command")
            if isinstance(cfg_cmd, list | tuple):
                raw_cmd = tuple(cfg_cmd)
            else:
                raise OcrIngestError(INVALID_CONFIG, exit_code=2)

        resolved_async = (
            async_pages if async_pages is not None else data.get("async_pages", 50)
        )
        resolved_poll = (
            poll_seconds if poll_seconds is not None else data.get("poll_seconds", 10.0)
        )
        resolved_timeout = (
            job_timeout if job_timeout is not None else data.get("job_timeout", 7200.0)
        )
        resolved_min_chars = (
            min_chars_per_page
            if min_chars_per_page is not None
            else data.get("min_chars_per_page", 200)
        )
        resolved_privacy: object = (
            privacy if privacy is not None else data.get("privacy", DEFAULT_PRIVACY)
        )
        resolved_engine: object = (
            ocr_engine if ocr_engine is not None else data.get("ocr_engine", DEFAULT_OCR_ENGINE)
        )
        resolved_lang: object = (
            ocr_lang if ocr_lang is not None else data.get("ocr_lang", DEFAULT_OCR_LANG)
        )
        raw_env = data.get("server_env", {})
        if raw_env is None:
            raw_env = {}
        if not isinstance(raw_env, Mapping):
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)
        resolved_env: dict[str, str] = {}
        for k, v in raw_env.items():
            if not isinstance(k, str) or not k or not isinstance(v, str):
                raise OcrIngestError(INVALID_CONFIG, exit_code=2)
            resolved_env[k] = v

        return cls(
            candidates_dir=resolved_dir,
            server_command=_validate_server_command(raw_cmd),
            async_pages=_validate_int_min(resolved_async, 1),
            poll_seconds=_validate_positive_finite(resolved_poll),
            job_timeout=_validate_positive_finite(resolved_timeout),
            min_chars_per_page=_validate_int_min(resolved_min_chars, 0),
            privacy=require_canonical_privacy(resolved_privacy),
            ocr_engine=_validate_ocr_engine(resolved_engine),
            ocr_lang=_validate_ocr_lang(resolved_lang),
            server_env=resolved_env,
        )


def check_queue_not_overlapping_notes(
    candidates_dir: Path,
    notes_roots: Sequence[Path],
) -> None:
    """Reject if resolved ``candidates_dir`` equals or is ancestor/descendant of any notes root."""

    if not notes_roots:
        return

    try:
        cand_real = candidates_dir.resolve(strict=False)
    except OSError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None

    for nr in notes_roots:
        raw_nr = str(nr)
        if not raw_nr or not raw_nr.strip() or "\x00" in raw_nr:
            raise OcrIngestError(UNSAFE_DEST, exit_code=1)
        try:
            nr_real = nr.resolve(strict=False)
        except OSError:
            raise OcrIngestError(UNSAFE_DEST, exit_code=1) from None
        if (
            cand_real == nr_real
            or cand_real.is_relative_to(nr_real)
            or nr_real.is_relative_to(cand_real)
        ):
            raise OcrIngestError(QUEUE_OVERLAPS_NOTES, exit_code=1)


def collect_notes_roots(
    cli_notes_roots: Sequence[Path] | None,
    config_data: Mapping[str, Any],
) -> tuple[Path, ...]:
    """Collect optional notes root paths from CLI ``--notes-root`` and/or config YAML."""

    roots: list[Path] = []
    if cli_notes_roots:
        roots.extend(cli_notes_roots)

    raw_single = config_data.get("notes_root")
    if isinstance(raw_single, Path):
        roots.append(raw_single)
    elif isinstance(raw_single, str) and raw_single.strip() and "\x00" not in raw_single:
        roots.append(Path(raw_single))

    raw_many = config_data.get("notes_roots")
    if isinstance(raw_many, list | tuple):
        for item in raw_many:
            if isinstance(item, Path):
                roots.append(item)
            elif isinstance(item, str) and item.strip() and "\x00" not in item:
                roots.append(Path(item))

    return tuple(roots)


def load_config_file(path: Path) -> dict[str, Any]:
    """Read and validate an optional YAML config file (max 1 MiB, mapping root)."""

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CONFIG_BYTES:
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(MAX_CONFIG_BYTES + 1)
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None
    finally:
        if fd >= 0:
            os.close(fd)

    if len(raw) > MAX_CONFIG_BYTES:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None

    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None

    if not isinstance(parsed, dict) or not all(isinstance(k, str) for k in parsed):
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)

    return dict(parsed)


__all__ = [
    "CANONICAL_PRIVACY_CLASSES",
    "DEFAULT_OCR_ENGINE",
    "DEFAULT_OCR_LANG",
    "DEFAULT_PRIVACY",
    "IMAGE_EXTENSIONS",
    "MAX_CONFIG_BYTES",
    "PDF_EXTENSIONS",
    "SUPPORTED_EXTENSIONS",
    "VALID_OCR_ENGINES",
    "IngestConfig",
    "MediaKind",
    "check_queue_not_overlapping_notes",
    "collect_notes_roots",
    "detect_media_kind",
    "load_config_file",
    "require_canonical_privacy",
    "validate_candidate_id",
    "validate_dest_subdir",
]
