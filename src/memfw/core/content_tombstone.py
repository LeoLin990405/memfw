"""Content-hash tombstones. The DELETE event is the truth; the sidecar is derived.

The hash is sha256 of ``normalize_dedup_text(body)`` (hex, no prefix, no body).
``Repository.delete`` is the only writer, and it already holds ``.memfw.lock``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from memfw.core.errors import MemfwError
from memfw.ports.privacy import config_flag

# Same steps as ``memfw.dream.dedup_lsh.normalize_dedup_text``. Copied here so
# L2 does not import L3. ``tests/test_content_tombstone.py`` checks they match.
_SPACE = re.compile(r"\s+")
_CJK_GAP = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")


def normalize_tombstone_text(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).strip().casefold()
    return _CJK_GAP.sub("", _SPACE.sub(" ", folded))


SIDECAR_DIR = ".memfw"
SIDECAR_NAME = "content-tombstones.jsonl"
_MAX_LINES = 400


class TombstoneUnreadable(MemfwError):
    """Tombstone state exists but cannot be read. The message is a fixed code."""

    def __init__(self) -> None:
        super().__init__("tombstone_unreadable")


def content_hash(text: str) -> str:
    """Hex sha256 of the dedup-normalized body. Not a raw body hash."""

    normalized = normalize_tombstone_text(text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _vault_config(root: Path) -> dict[str, Any] | None:
    path = root / "vault.yaml"
    if not path.is_file():
        return None
    import yaml

    try:
        parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return None
    return parsed if isinstance(parsed, dict) else None


def tombstone_check_enabled(root: Path) -> bool:
    """``write.tombstone_check``. Missing or invalid config stays on."""

    return config_flag(_vault_config(root), "write", "tombstone_check", default=True)


def sidecar_path(root: Path) -> Path:
    return root / SIDECAR_DIR / SIDECAR_NAME


def append_sidecar(root: Path, digest: str, memory_id: str, event_id: str) -> None:
    """Append one derived line. Caller holds the vault lock."""

    directory = root / SIDECAR_DIR
    try:
        directory.mkdir(exist_ok=True)
        line = json.dumps(
            {"event_id": event_id, "hash": digest, "memory_id": memory_id},
            sort_keys=True,
            separators=(",", ":"),
        )
        with (directory / SIDECAR_NAME).open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise TombstoneUnreadable() from exc


def _hashes_from_sidecar(root: Path) -> set[str]:
    path = sidecar_path(root)
    if not path.exists():
        return set()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise TombstoneUnreadable() from exc
    found: set[str] = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except ValueError as exc:
            raise TombstoneUnreadable() from exc
        if not isinstance(parsed, dict):
            raise TombstoneUnreadable()
        digest = parsed.get("hash")
        if not isinstance(digest, str) or not digest:
            raise TombstoneUnreadable()
        found.add(digest)
    return found


def _hashes_from_events(root: Path) -> set[str]:
    path = root / "events.jsonl"
    if not path.exists():
        return set()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise TombstoneUnreadable() from exc
    found: set[str] = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except ValueError as exc:
            raise TombstoneUnreadable() from exc
        if not isinstance(parsed, dict):
            continue
        if parsed.get("kind") != "delete":
            continue
        details = parsed.get("details")
        if not isinstance(details, dict):
            continue
        digest = details.get("content_hash")
        if isinstance(digest, str) and digest:
            found.add(digest)
    return found


def _hashes_from_catalog() -> set[str]:
    raw = os.environ.get("MEMFW_CATALOG_DB")
    if not raw:
        return set()
    path = Path(raw)
    if not path.is_file():
        return set()
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise TombstoneUnreadable() from exc
    try:
        names = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if "tombstone_hashes" not in names:
            return set()
        rows = connection.execute("SELECT hash FROM tombstone_hashes").fetchall()
    except sqlite3.Error as exc:
        raise TombstoneUnreadable() from exc
    finally:
        connection.close()
    return {str(row[0]) for row in rows if row and isinstance(row[0], str)}


def load_hashes(root: Path) -> set[str]:
    """Union of the sidecar, DELETE events (live and compacted), and the catalog table."""

    if not tombstone_check_enabled(root):
        return set()
    return (
        _hashes_from_sidecar(root)
        | _hashes_from_events(root)
        | _hashes_from_archives(root)
        | _hashes_from_catalog()
    )


_LOG_MEMBER_NAMES = frozenset({"summaries.jsonl", "events.jsonl"})


def _delete_hashes_in_payload(raw: bytes) -> set[str]:
    """Hashes on DELETE rows. A summary line wraps the event; a raw line is the event."""

    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        raise TombstoneUnreadable() from exc
    found: set[str] = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except ValueError as exc:
            raise TombstoneUnreadable() from exc
        if not isinstance(parsed, dict):
            continue
        event = parsed["event"] if isinstance(parsed.get("event"), dict) else parsed
        if not isinstance(event, dict) or event.get("kind") != "delete":
            continue
        details = event.get("details")
        if not isinstance(details, dict):
            continue
        digest = details.get("content_hash")
        if isinstance(digest, str) and digest:
            found.add(digest)
    return found


def _hashes_in_tar(compressed: bytes) -> set[str]:
    import io
    import tarfile

    import zstandard

    found: set[str] = set()
    try:
        tar_bytes = zstandard.ZstdDecompressor().decompress(compressed)
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as archive:
            for member in archive.getmembers():
                name = member.name
                if (
                    not member.isfile()
                    or name.startswith("/")
                    or ".." in Path(name).parts
                    or Path(name).name not in _LOG_MEMBER_NAMES
                ):
                    continue
                handle = archive.extractfile(member)
                if handle is None:
                    raise TombstoneUnreadable()
                found |= _delete_hashes_in_payload(handle.read())
    except TombstoneUnreadable:
        raise
    except (OSError, ValueError, EOFError, tarfile.TarError, zstandard.ZstdError) as exc:
        raise TombstoneUnreadable() from exc
    return found


def _compressed_bytes(path: Path, expected_hash: object) -> bytes:
    if not isinstance(expected_hash, str) or not expected_hash:
        raise TombstoneUnreadable()
    try:
        compressed = path.read_bytes()
    except OSError as exc:
        raise TombstoneUnreadable() from exc
    if hashlib.sha256(compressed).hexdigest() != expected_hash:
        raise TombstoneUnreadable()
    return compressed


def _plain_archive_name(name: object) -> str:
    if not isinstance(name, str) or not name or Path(name).name != name or ".." in name:
        raise TombstoneUnreadable()
    return name


def _hashes_from_summary_container(root: Path, container: object) -> set[str]:
    if not isinstance(container, dict):
        raise TombstoneUnreadable()
    name = _plain_archive_name(container.get("name"))
    if not name.endswith(".tar.zst"):
        raise TombstoneUnreadable()
    compressed = _compressed_bytes(
        root / ".log" / "segments" / name, container.get("compressed_hash")
    )
    return _hashes_in_tar(compressed)


def _hashes_from_schema1_segments(root: Path, segments: object) -> set[str]:
    if not isinstance(segments, list):
        raise TombstoneUnreadable()
    found: set[str] = set()
    for record in segments:
        if not isinstance(record, dict):
            raise TombstoneUnreadable()
        name = _plain_archive_name(record.get("name"))
        if not name.endswith(".tar.zst"):
            raise TombstoneUnreadable()
        compressed = _compressed_bytes(
            root / ".log" / "segments" / name, record.get("compressed_hash")
        )
        found |= _hashes_in_tar(compressed)
    return found


def _hashes_from_archives(root: Path) -> set[str]:
    """DELETE hashes kept in compacted log summaries. No catalog file means none."""

    catalog_path = root / ".log" / "catalog.json"
    if not catalog_path.is_file():
        return set()
    try:
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise TombstoneUnreadable() from exc
    if not isinstance(catalog, dict):
        raise TombstoneUnreadable()
    schema = catalog.get("schema_version")
    if schema == 2:
        return _hashes_from_summary_container(root, catalog.get("container"))
    if schema == 1:
        return _hashes_from_schema1_segments(root, catalog.get("segments"))
    raise TombstoneUnreadable()


def record_catalog(digest: str, event_id: str) -> None:
    """Insert into an existing catalog. A missing catalog is not created."""

    raw = os.environ.get("MEMFW_CATALOG_DB")
    if not raw:
        return
    path = Path(raw)
    if not path.is_file():
        return
    try:
        connection = sqlite3.connect(f"file:{path}?mode=rw", uri=True)
    except sqlite3.Error as exc:
        raise TombstoneUnreadable() from exc
    try:
        from memfw_catalog.store import ensure_tombstone_hashes

        ensure_tombstone_hashes(connection)
        connection.execute(
            """
            INSERT OR IGNORE INTO tombstone_hashes(hash, deleted_at, event_id)
            VALUES (?, ?, ?)
            """,
            (digest, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), event_id),
        )
        connection.commit()
    except (sqlite3.Error, ImportError) as exc:
        raise TombstoneUnreadable() from exc
    finally:
        connection.close()


def is_tombstoned(root: Path, text: str) -> bool:
    """True when the normalized body matches a recorded hash."""

    if not text or not tombstone_check_enabled(root):
        return False
    return content_hash(text) in load_hashes(root)


def _spans(text: str) -> list[str]:
    """Whole text, paragraphs, lines, sentences, and contiguous line windows."""

    pieces = [text]
    blocks = [block for block in text.split("\n\n") if block.strip()]
    pieces.extend(blocks)
    lines = text.splitlines()
    pieces.extend(line for line in lines if line.strip())
    import re

    pieces.extend(part for part in re.split(r"(?<=[.!?。！？])\s+", text) if part.strip())
    capped = lines[:_MAX_LINES]
    for start in range(len(capped)):
        window: list[str] = []
        for end in range(start, min(len(capped), start + 40)):
            window.append(capped[end])
            pieces.append("\n".join(window))
    return pieces


def matching_spans(text: str, hashes: set[str]) -> list[str]:
    """Spans of ``text`` whose normalized hash is in ``hashes``, shortest first."""

    if not hashes or not text.strip():
        return []
    found: list[tuple[int, str]] = []
    seen: set[str] = set()
    for span in _spans(text):
        digest = content_hash(span)
        if digest in hashes and digest not in seen:
            seen.add(digest)
            found.append((len(span), span.strip()))
    found.sort()
    return [span for _length, span in found]


def tombstoned_spans(root: Path, text: str) -> list[str]:
    """Spans that match a tombstone. Empty when the write switch is off."""

    if not tombstone_check_enabled(root):
        return []
    return matching_spans(text, load_hashes(root))
