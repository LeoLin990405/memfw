"""Metadata-only Markdown readers for opt-in note and concept projections.

These readers deliberately depend on ports, not memfw core. Every file is a
contained, non-symlink UTF-8 Markdown file. Privacy is resolved before any text
is returned to the sync engine: missing, malformed, private and unknown metadata
never reaches an embedder.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ._ports import admits, chunk_note, effective_level, note_ref

_CONCEPT_OID = re.compile(r"concept:[A-Za-z0-9][A-Za-z0-9_.:-]{0,511}")
_FENCE = re.compile(r"^---[ \t]*\r?$")
MAX_SOURCE_BYTES = 16 * 1024 * 1024


class _UniqueSafeLoader(yaml.SafeLoader):
    """Safe YAML with ambiguous duplicate/merge mappings refused."""


def _unique_mapping(loader: Any, node: Any, deep: bool = False) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key == "<<":
            raise ValueError("YAML merge keys are ambiguous for privacy")
        if key in mapping:
            raise ValueError("duplicate YAML mapping key")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _unique_mapping,
)


@dataclass(frozen=True, slots=True)
class SourceItem:
    """One deterministic vector input; no source text is stored in Qdrant."""

    kind: str
    ref: str
    tenant: str
    text: str
    sha: str
    memory_id: str = ""
    parent_ref: str = ""
    segment_ref: str = ""


def _skip(skipped: dict[str, int], reason: str) -> None:
    skipped[reason] = skipped.get(reason, 0) + 1


def _open_source_root(root: Path, *, missing_ok: bool) -> int | None:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(root.expanduser().absolute(), flags)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise ValueError("projection source root must be a contained real directory") from None
    except OSError as exc:
        raise ValueError("projection source root must be a contained real directory") from exc
    if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise ValueError("projection source root must be a contained real directory")
    return descriptor


def _open_directory_at(parent: int, name: str) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(name, flags, dir_fd=parent)
    if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise NotADirectoryError(name)
    return descriptor


def _contained_markdown(
    root: Path, *, missing_ok: bool, root_fd: int | None = None
) -> Iterator[tuple[str, Path]]:
    """List relative names through dir-fds; returned paths are identities, never opened."""

    root_descriptor = (
        os.dup(root_fd) if root_fd is not None else _open_source_root(root, missing_ok=missing_ok)
    )
    if root_descriptor is None:
        return
    pending: list[tuple[int, tuple[str, ...]]] = [(root_descriptor, ())]
    found: list[tuple[str, ...]] = []
    try:
        while pending:
            descriptor, prefix = pending.pop()
            try:
                try:
                    with os.scandir(descriptor) as entries:
                        for entry in entries:
                            name = entry.name
                            if entry.is_dir(follow_symlinks=False):
                                try:
                                    child = _open_directory_at(descriptor, name)
                                except OSError:
                                    continue
                                pending.append((child, (*prefix, name)))
                            elif name.endswith(".md") and entry.is_file(follow_symlinks=False):
                                found.append((*prefix, name))
                except OSError:
                    continue
            finally:
                os.close(descriptor)
    finally:
        for descriptor, _prefix in pending:
            os.close(descriptor)
    root = root.expanduser().absolute()
    for parts in sorted(found):
        yield "/".join(parts), root.joinpath(*parts)


def _read_contained(root: Path, relative: str, *, root_fd: int | None = None) -> bytes:
    """Open each component relative to its parent and read only the checked descriptor."""

    parts = relative.split("/")
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("unsafe projection source path")
    directory = (
        os.dup(root_fd)
        if root_fd is not None
        else _open_source_root(root, missing_ok=False)
    )
    assert directory is not None
    try:
        for part in parts[:-1]:
            child = _open_directory_at(directory, part)
            os.close(directory)
            directory = child
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        file_descriptor = os.open(parts[-1], flags, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(file_descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SOURCE_BYTES:
            raise ValueError("projection source must be a bounded regular file")
        raw = handle.read(MAX_SOURCE_BYTES + 1)
    if len(raw) > MAX_SOURCE_BYTES:
        raise ValueError("projection source exceeds its size bound")
    return raw


def _split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse one unambiguous YAML mapping; an absent close means no metadata."""

    normalized = text.removeprefix("\ufeff")
    lines = normalized.splitlines(keepends=True)
    if not lines or not _FENCE.fullmatch(lines[0].rstrip("\n")):
        return {}, normalized
    end = next(
        (
            index
            for index in range(1, len(lines))
            if _FENCE.fullmatch(lines[index].rstrip("\n"))
        ),
        None,
    )
    if end is None:
        return {}, normalized
    loaded = yaml.load("".join(lines[1:end]), Loader=_UniqueSafeLoader) or {}
    if not isinstance(loaded, dict) or any(not isinstance(key, str) for key in loaded):
        raise ValueError("frontmatter must be a mapping")
    return dict(loaded), "".join(lines[end + 1 :])


def _tenant(metadata: dict[str, Any]) -> str:
    value = metadata.get("tenant", "")
    if not isinstance(value, str):
        raise ValueError("tenant must be a string")
    return value


def _admitted(metadata: dict[str, Any], clearance: frozenset[str]) -> bool:
    tags: list[Any] = []
    for key in ("tags", "tag"):
        raw = metadata.get(key)
        if raw is None:
            continue
        if isinstance(raw, str):
            tags.extend(part.strip() for part in raw.split(",") if part.strip())
        elif isinstance(raw, list):
            tags.extend(raw)
        else:
            return False
    level = effective_level(
        metadata.get("privacy"),
        tags,
        present="privacy" in metadata,
        legacy="local-private",
        sensitivity=metadata.get("sensitivity"),
    )
    return admits(clearance, level)


def _sha(tenant: str, text: str) -> str:
    return hashlib.sha256(f"{tenant}\0{text}".encode()).hexdigest()


def note_items(
    root: Path, clearance: frozenset[str], skipped: dict[str, int]
) -> list[SourceItem]:
    root_fd = _open_source_root(root, missing_ok=False)
    assert root_fd is not None
    try:
        return _note_items_open(root, root_fd, clearance, skipped)
    finally:
        os.close(root_fd)


def _note_items_open(
    root: Path, root_fd: int, clearance: frozenset[str], skipped: dict[str, int]
) -> list[SourceItem]:
    """Chunk sendable notes with the shared identity rules, in stable path order."""

    items: list[SourceItem] = []
    for relative, _path in _contained_markdown(root, missing_ok=False, root_fd=root_fd):
        try:
            text = _read_contained(root, relative, root_fd=root_fd).decode("utf-8")
            metadata, _body = _split_frontmatter(text)
            tenant = _tenant(metadata)
        except (OSError, UnicodeError, ValueError, yaml.YAMLError, RecursionError):
            _skip(skipped, "unreadable")
            continue
        if not _admitted(metadata, clearance):
            _skip(skipped, "privacy")
            continue
        for chunk in chunk_note(relative, text).chunks:
            parent_ref = note_ref(chunk.path)
            segment_ref = note_ref(chunk.path, chunk.heading)
            raw_base = f"note:{chunk.path}#{chunk.heading}"
            suffix = chunk.id[len(raw_base) :] if chunk.id.startswith(raw_base) else ""
            part = suffix if re.fullmatch(r"#[1-9][0-9]*", suffix) else "#1"
            ref = "note:" + segment_ref[3:] + part
            items.append(
                SourceItem(
                    kind="note",
                    ref=ref,
                    tenant=tenant,
                    text=chunk.text,
                    sha=_sha(tenant, chunk.text),
                    parent_ref=parent_ref,
                    segment_ref=segment_ref,
                )
            )
    return items


def concept_items(
    root: Path, clearance: frozenset[str], skipped: dict[str, int]
) -> list[SourceItem]:
    root_fd = _open_source_root(root, missing_ok=True)
    if root_fd is None:
        return []
    try:
        return _concept_items_open(root, root_fd, clearance, skipped)
    finally:
        os.close(root_fd)


def _concept_items_open(
    root: Path, root_fd: int, clearance: frozenset[str], skipped: dict[str, int]
) -> list[SourceItem]:
    """Read only active, unmerged, public/shared concepts with one authoritative OID."""

    candidates: dict[str, SourceItem] = {}
    seen_oids: set[str] = set()
    conflicts: set[str] = set()
    for relative, path in _contained_markdown(root, missing_ok=True, root_fd=root_fd):
        try:
            text = _read_contained(root, relative, root_fd=root_fd).decode("utf-8")
            metadata, body = _split_frontmatter(text)
            tenant = _tenant(metadata)
        except (OSError, UnicodeError, ValueError, yaml.YAMLError, RecursionError):
            _skip(skipped, "unreadable")
            continue
        oid = metadata.get("oid")
        if not isinstance(oid, str) or not _CONCEPT_OID.fullmatch(oid):
            _skip(skipped, "metadata")
            continue
        if oid in seen_oids:
            conflicts.add(oid)
            candidates.pop(oid, None)
            continue
        seen_oids.add(oid)
        if metadata.get("status") != "active":
            _skip(skipped, "lifecycle")
            continue
        if metadata.get("merged_into") not in (None, ""):
            _skip(skipped, "merged")
            continue
        if not _admitted(metadata, clearance):
            _skip(skipped, "privacy")
            continue
        label = metadata.get("pref_label")
        class_name = metadata.get("class")
        definition = body.strip()
        if (
            not isinstance(label, str)
            or not label.strip()
            or not isinstance(class_name, str)
            or class_name != path.parent.name
            or not definition
        ):
            _skip(skipped, "metadata")
            continue
        label = label.strip()
        embedded = f"{label}\n{definition}"
        candidates[oid] = SourceItem(
            kind="concept",
            ref=oid,
            tenant=tenant,
            text=embedded,
            sha=_sha(tenant, embedded),
        )
    for _oid in sorted(conflicts):
        _skip(skipped, "conflict")
    return [candidates[oid] for oid in sorted(candidates)]


__all__ = ["SourceItem", "concept_items", "note_items"]
