"""Export a memfw vault as an OKF v0.2 knowledge bundle.

OKF is a derived, rebuildable projection: Markdown files plus YAML frontmatter,
with ``index.md`` / ``log.md`` navigation and a machine-readable ``manifest.json``.
The memfw repository remains the authority; this module never writes it.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import secrets
import shutil
import stat
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from memfw.core.catalog_admit import admit_document_for_clearance, catalog_normalize_privacy
from memfw.core.epistemic import OPEN_QUESTION_TYPE
from memfw.core.models import MemoryDocument
from memfw.core.privacy_snapshot import privacy_inputs
from memfw.core.repository import Repository
from memfw.ports.privacy import (
    LEGACY_PRIVACY_FALLBACK,
    malformed_privacy,
    parse_clearance,
    sensitivity_key_levels,
    unified_read_level,
)

from .profile import (
    FRONTMATTER_RE as FRONTMATTER_RE,
)
from .profile import (
    OKF_SPEC_COMMIT,
    OKF_V03_VERSION,
    SUPPORTED_OKF_VERSIONS,
    TYPE_NORMALIZATION_MAP,
    VALID_TYPES,
    WikilinkStats,
    check_bundle_index,
    convert_wikilinks,
    is_absent,
    parse_bundle_manifest,
    parse_frontmatter,
    walk_bundle_nofollow,
)

OKF_VERSION = "0.2"
GENERATOR = "memfw-okf-export/1"
RESERVED = {"index.md", "log.md"}


@dataclass(frozen=True, slots=True)
class OkfValidation:
    valid: bool
    concept_count: int
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    type_counts: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class OkfExportResult:
    bundle: Path
    concepts: int
    valid: bool
    manifest: Path
    warnings: list[str] = field(default_factory=list)
    wikilinks_resolved: int = 0
    wikilinks_unresolved: int = 0
    wikilinks_ambiguous: int = 0


def _slug_id(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip()).strip("-")
    return slug or "memory"


def _description(document: MemoryDocument) -> str:
    if document.summary.strip():
        return document.summary.strip().splitlines()[0][:240]
    for line in document.body.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith(("#", "|", "```", ">", "-", "*")):
            return re.sub(r"\s+", " ", stripped)[:240]
    return document.title[:240]


def _type(document: MemoryDocument) -> tuple[str, str | None]:
    for tag in document.tags:
        prefix, _, value = tag.partition(":")
        if prefix == "type" and value:
            return value, value
    return ("Memory", None)


def _concept(
    document: MemoryDocument,
    generated_by: str,
    *,
    unified: bool = False,
    legacy: str = LEGACY_PRIVACY_FALLBACK,
) -> tuple[str, str, dict[str, Any]]:
    concept_type, tag_type = _type(document)
    concept_id = _slug_id(document.id)
    front: dict[str, Any] = {
        "type": concept_type,
        "title": document.title,
        "description": _description(document),
        "resource": f"urn:memfw:{document.id}",
        "tags": list(document.tags),
        "sources": [
            {
                "id": "memfw",
                "resource": f"urn:memfw:{document.id}",
                "title": document.source or "memfw",
            }
        ],
        "generated": {
            "by": generated_by,
            "at": document.updated_at.astimezone(UTC).isoformat(),
        },
        "status": "stable",
        "memfw": {
            "id": document.id,
            "layer": document.layer.value,
            "tier": document.tier.value,
            "source": document.source,
            "provenance": document.provenance,
            "created_at": document.created_at.astimezone(UTC).isoformat(),
            "updated_at": document.updated_at.astimezone(UTC).isoformat(),
            "tag_type": tag_type,
        },
    }
    # Epistemic type and causal grade travel with the concept but stay inside the
    # memfw envelope: the OKF concept schema is unchanged for old bundles, and a
    # consumer that does not know these names still sees them as memfw metadata.
    memfw = front["memfw"]
    if document.epistemic:
        memfw["epistemic"] = document.epistemic
    if document.causal != "none":
        memfw["causal"] = document.causal
    if document.causal_record is not None:
        memfw["causal_record"] = document.causal_record.model_dump(mode="json")
    if document.limitations:
        memfw["limitations"] = list(document.limitations)
    # Only when the memory sets it, so bundles of older memories are unchanged.
    raw, present = privacy_inputs(document)
    source = raw if present is not None else document.privacy
    if document.privacy is not None:
        memfw["privacy"] = document.privacy
    # A present empty, whitespace, or non-string field is ``local-private`` when
    # the switch is on, judged from the raw snapshot rather than ``str(value)``.
    # An absent key stays omitted (null never reaches this branch). ``none`` and
    # ``null`` stay catalogue spellings so the fold below can still tighten them.
    # The switch off leaves the stringified field, the baseline bytes.
    if unified and malformed_privacy(source, present=present):
        memfw["privacy"] = unified_read_level(
            source, (), present=present, legacy=legacy, unified=True
        )
    # A hand-added top-level ``sensitivity`` key is not part of the bundle.
    # ``local-private`` or ``unknown`` travels as ``local-private``. ``shared``
    # (including a ``fleet`` field) must not travel as public or be omitted.
    # A stricter privacy already on the concept is left as written.
    key_levels = sensitivity_key_levels(document.top_level_sensitivity)
    stored = memfw.get("privacy")
    # Fold via catalog-v1 §4 so absent, "", "none", "null", "PUBLIC", and
    # " Public " are public-like and a shared sensitivity key replaces them,
    # while whitespace-only / unknown / local-private stay untouched.
    public_like = catalog_normalize_privacy(stored) == "public"
    if any(level in {"local-private", "unknown"} for level in key_levels):
        memfw["privacy"] = "local-private"
    elif "shared" in key_levels and public_like:
        memfw["privacy"] = "shared"
    if document.experience is not None:
        memfw["experience"] = document.experience.model_dump(mode="json")
    # An open question says what is unknown; a consumer must not read it as a
    # stated memory, so the type and the block travel in the envelope.
    if document.type == OPEN_QUESTION_TYPE:
        memfw["type"] = document.type
        if document.open_question is not None:
            memfw["open_question"] = document.open_question.model_dump(mode="json")
    return concept_id, concept_type, front


def _wiki_concepts(
    repository: Repository,
    generated_by: str,
    *,
    clearance: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Approved wiki entries as concepts, bounded by both ``clearance`` and public/shared.

    An entry leaves only when its privacy is public/shared, admitted by the
    caller's ``clearance`` (when given), *and* its source memory still passes
    the read-side rule (``memfw.wiki.read.servable_source``): same tenant,
    same hash and the same current privacy level. A source that became private,
    changed or disappeared after approval withholds the page.
    """

    from memfw.wiki import DEFAULT_CLEARANCE, WikiStore
    from memfw.wiki.read import servable_source

    wiki_clearance = (
        DEFAULT_CLEARANCE if clearance is None else frozenset(clearance) & DEFAULT_CLEARANCE
    )
    if not wiki_clearance:
        return []
    legacy = repository.legacy_privacy_default()
    unified = repository.privacy_missing_unified()
    found: list[dict[str, Any]] = []
    for entry in WikiStore(repository.root).list("approved"):
        if entry.privacy not in wiki_clearance:
            continue
        if (
            servable_source(
                repository,
                entry.source_id,
                privacy=entry.privacy,
                digest=entry.source_hash,
                tenant=entry.tenant,
                clearance=wiki_clearance,
                legacy=legacy,
                unified=unified,
            )
            is None
        ):
            continue
        concept_id = _slug_id(entry.id)
        found.append(
            {
                "concept_id": concept_id,
                "concept_type": "Wiki",
                "front": {
                    "type": "Wiki",
                    "title": entry.title,
                    "description": entry.text[:200].replace("\n", " "),
                    "resource": f"urn:memfw:wiki:{entry.id}",
                    "tags": [],
                    "sources": [
                        {
                            "id": "memfw",
                            "resource": f"urn:memfw:{entry.source_id}",
                            "title": "memfw",
                        }
                    ],
                    "generated": {"by": generated_by, "at": "1970-01-01T00:00:00+00:00"},
                    "status": "stable",
                    "memfw": {"id": entry.id, "kind": "wiki", "privacy": entry.privacy},
                },
                "body": entry.text,
                "rel": f"{concept_id}.md",
            }
        )
    return found


def _render(front: dict[str, Any], body: str) -> str:
    header = yaml.safe_dump(front, sort_keys=False, allow_unicode=True, width=100).strip()
    return f"---\n{header}\n---\n\n{body.rstrip()}\n"


def _v03_type_and_status(document: MemoryDocument) -> tuple[str, str, str]:
    raw_type, tag_type = _type(document)
    if tag_type is None:
        return ("unclassified", "draft", "memory")
    cleaned = raw_type.strip()
    if cleaned.lower() == "canonical":
        return ("unclassified", "stable", "memory")
    if cleaned in TYPE_NORMALIZATION_MAP:
        mapped_type, extra = TYPE_NORMALIZATION_MAP[cleaned]
        status = extra.get("status", "stable")
        memfw_class = extra.get("x-memfw-class", "memory")
        return (mapped_type, status, memfw_class)
    if cleaned in VALID_TYPES:
        return (cleaned, "stable", "memory")
    return ("unclassified", "draft", "memory")


def _concept_v03(document: MemoryDocument, generated_by: str) -> tuple[str, str, dict[str, Any]]:
    concept_type, status, memfw_class = _v03_type_and_status(document)
    concept_id = _slug_id(document.id)
    front: dict[str, Any] = {
        "type": concept_type,
        "title": document.title,
        "description": _description(document),
        "resource": f"urn:memfw:{document.id}",
        "status": status,
        "sources": [
            {
                "id": "memfw",
                "resource": f"urn:memfw:{document.id}",
                "title": document.source or "memfw",
            }
        ],
        "generated": {
            "by": generated_by,
            "at": document.updated_at.astimezone(UTC).isoformat(),
        },
        "x-memfw-class": memfw_class,
        "x-memfw-id": document.id,
        "x-memfw-created": document.created_at.astimezone(UTC).isoformat(),
        "x-memfw-updated": document.updated_at.astimezone(UTC).isoformat(),
    }
    if document.tags:
        front["tags"] = list(document.tags)

    privacy_val: str | None = document.privacy
    key_levels = sensitivity_key_levels(document.top_level_sensitivity)
    if privacy_val is not None and is_absent(privacy_val):
        # Empty/whitespace privacy field means unknown -> fail closed to local-private (MM0).
        privacy_val = "local-private"
    public_like = catalog_normalize_privacy(privacy_val) == "public"
    if any(level in {"local-private", "unknown"} for level in key_levels):
        privacy_val = "local-private"
    elif "shared" in key_levels and public_like:
        privacy_val = "shared"
    if privacy_val is not None:
        front["x-memfw-privacy"] = privacy_val

    return concept_id, concept_type, front


def _render_index(
    concepts: list[dict[str, Any]],
    bundle_title: str,
    *,
    okf_version: str = OKF_VERSION,
    bundle_description: str | None = None,
    license: str | None = None,
) -> str:
    description = (
        bundle_description.strip()
        if isinstance(bundle_description, str) and bundle_description.strip()
        else f"OKF bundle exported from {bundle_title}."
    )
    index_front: dict[str, Any] = {
        "okf_version": okf_version,
        "title": bundle_title,
        "description": description,
    }
    if isinstance(license, str) and license.strip():
        index_front["license"] = license.strip()
    header = (
        yaml.safe_dump(index_front, sort_keys=False, allow_unicode=True, width=100).strip()
        if okf_version == OKF_V03_VERSION
        else f'okf_version: "{OKF_VERSION}"'
    )
    lines = [
        "---",
        header,
        "---",
        "",
        f"# {bundle_title}",
        "",
        "Generated from the memfw vault. Regenerate with `memfw okf export`.",
        "",
    ]
    by_type: dict[str, list[dict[str, Any]]] = {}
    for concept in concepts:
        by_type.setdefault(str(concept["front"]["type"]), []).append(concept)
    for concept_type in sorted(by_type):
        lines.append(f"## {concept_type}")
        lines.append("")
        for concept in sorted(by_type[concept_type], key=lambda item: item["concept_id"]):
            desc = concept["front"].get("description") or ""
            prefix = "" if okf_version == OKF_V03_VERSION else "/"
            lines.append(
                f"* [{concept['front']['title']}]({prefix}{concept['concept_id']}.md) - {desc}"
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _render_log(count: int, generated_at: str) -> str:
    return (
        "# memfw OKF Update Log\n\n"
        f"## {generated_at[:10]}\n"
        f"* **Generation**: Rebuilt {count} OKF concepts from the memfw vault.\n"
    )


def export_okf(
    root: Path | str,
    output: Path | str,
    *,
    force: bool = False,
    generated_by: str = "process:memfw-okf-export",
    now: datetime | None = None,
    bundle_title: str | None = None,
    clearance: frozenset[str] | str | None = None,
    okf_version: str = OKF_VERSION,
    bundle_description: str | None = None,
    license: str | None = None,
    include_wiki: bool = False,
) -> OkfExportResult:
    """Export ``root`` (a memfw vault) to ``output`` as an OKF bundle (v0.2 or v0.3).

    ``clearance`` (MM0) is the set of privacy levels the bundle may contain
    (``public``, ``shared``, ``local-private``; text is comma separated and
    a malformed value becomes ``{"public"}``). ``None``, the default, exports
    every memory, as before MM0. With a clearance, a memory's level is the
    strictest of its ``privacy`` field (missing → the vault's
    ``legacy_privacy_default``) and its ``privacy:``/``sensitivity:`` tags;
    memories outside it are left out and the manifest records the clearance
    and how many were withheld (never which).
    """
    if okf_version not in SUPPORTED_OKF_VERSIONS:
        supported = sorted(SUPPORTED_OKF_VERSIONS)
        raise ValueError(f"unsupported okf_version {okf_version!r}; expected one of {supported}")
    repository = Repository(Path(root))
    unified = repository.privacy_missing_unified()
    # Resolve first: ``Path(".").with_name`` raises, and the safety checks
    # below must compare real locations, not spellings or symlinks.
    output_path = Path(output).expanduser().resolve()
    _check_output(output_path, repository.root, force=force)
    repository.init()
    documents = repository.list()
    cleared = parse_clearance(clearance) if not isinstance(clearance, frozenset) else clearance
    withheld = 0
    if cleared is not None:
        legacy = repository.legacy_privacy_default()
        kept = [
            document
            for document in documents
            if admit_document_for_clearance(
                document,
                cleared,
                legacy=legacy,
                unified=unified,
            )
        ]
        withheld = len(documents) - len(kept)
        documents = kept
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    generated_at = moment.isoformat().replace("+00:00", "Z")
    _refuse_symlink_output(Path(output))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    # One export per output at a time. Scratch space is a fresh, uniquely named
    # sibling directory that only this call creates and only this call removes;
    # nothing is ever deleted by guessing a name (the old fixed ``<output>.tmp``
    # was removed blind, so a concurrent export or a user's own ``.tmp`` died).
    with _export_lock(output_path):
        # Re-check under the lock: the output may have appeared, changed or been
        # swapped for a symlink since the first check.
        _check_output(output_path, repository.root, force=force)
        _refuse_symlink_output(Path(output))
        scratch = _Scratch.create(output_path.parent, output_path.name)
        try:
            temp_path = scratch.bundle
            privacy_note = (
                None
                if cleared is None
                else {"clearance": sorted(cleared), "withheld_count": withheld}
            )
            extra = (
                _wiki_concepts(repository, generated_by, clearance=cleared) if include_wiki else []
            )
            concepts, validation, wikilink_stats = _write_bundle(
                temp_path,
                repository,
                documents,
                generated_by,
                generated_at,
                bundle_title,
                privacy_note=privacy_note,
                okf_version=okf_version,
                bundle_description=bundle_description,
                license=license,
                extra_concepts=extra,
            )
            if os.path.lexists(output_path):
                backup = _backup_path(output_path, moment)
                if _is_within(repository.root.resolve(), backup):
                    raise ValueError(f"refusing to back up {output_path} onto the vault: {backup}")
                output_path.rename(backup)
            temp_path.rename(output_path)
        finally:
            scratch.cleanup()
    # Report the path as the caller spelled it; the checks above used the real one.
    # ``.`` and ``..`` name no directory of their own (after ``--force`` the
    # working directory is the backup), so those are reported resolved.
    spelled = Path(output)
    reported = spelled if spelled.name and spelled.name != ".." else output_path
    return OkfExportResult(
        bundle=reported,
        concepts=len(concepts),
        valid=validation.valid,
        manifest=reported / "manifest.json",
        warnings=validation.warnings,
        wikilinks_resolved=wikilink_stats.resolved,
        wikilinks_unresolved=wikilink_stats.unresolved,
        wikilinks_ambiguous=wikilink_stats.ambiguous,
    )


_LOCK_TIMEOUT_S = 30.0
_OWNER_MARKER = ".memfw-okf-export-owner"
_NAME_LIMIT = 100  # keeps ``.<name>.okf-tmp-<token>`` under NAME_MAX


def _refuse_symlink_output(output: Path) -> None:
    """Refuse an output whose own final component is a symlink.

    ``export_okf`` resolves ``output`` for the vault checks, which would silently
    redirect a link (even a dangling one) to wherever it points and then rename
    that target away. Links in the parent chain (``/tmp`` on macOS) are fine:
    only the entry that is about to be replaced matters.
    """

    raw = output.expanduser()
    if raw.name in {"", ".", ".."}:
        return
    candidate = raw.parent.resolve() / raw.name
    if candidate.is_symlink():
        raise ValueError(f"refusing to export to {candidate}: it is a symlink")


@contextmanager
def _export_lock(output_path: Path, *, timeout: float | None = None) -> Iterator[None]:
    """Hold an exclusive ``flock`` for exports to ``output_path`` (same parent).

    The lock file is opened ``O_NOFOLLOW`` so a planted symlink is refused rather
    than truncated. ``flock`` dies with its process, so a crashed export leaves
    no stale lock. The file is unlinked on release; a waiter that opened the old
    file re-checks the inode after it wins the lock and starts over if the path
    now names a different file.
    """

    budget = _LOCK_TIMEOUT_S if timeout is None else timeout
    lock_path = output_path.with_name(f".{output_path.name[:_NAME_LIMIT]}.okf-export.lock")
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    deadline = time.monotonic() + budget
    while True:
        try:
            fd = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.EMLINK}:
                raise ValueError(f"refusing to use {lock_path} as export lock: symlink") from exc
            raise
        try:
            held = os.fstat(fd)
            if not stat.S_ISREG(held.st_mode):
                raise ValueError(f"refusing to use {lock_path} as export lock: not a file")
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"another export to {output_path} is still running (waited {budget:g}s)"
                        ) from None
                    time.sleep(0.01)
            try:
                current = os.lstat(lock_path)
            except FileNotFoundError:
                os.close(fd)
                continue
            if (current.st_dev, current.st_ino) != (held.st_dev, held.st_ino):
                os.close(fd)
                continue
        except BaseException:
            os.close(fd)
            raise
        break
    try:
        yield
    finally:
        try:
            current = os.lstat(lock_path)
            if (current.st_dev, current.st_ino) == (held.st_dev, held.st_ino):
                os.unlink(lock_path)
        except OSError:
            pass
        os.close(fd)


class _Scratch:
    """A scratch directory this call created, and the only thing it may delete.

    Layout: ``<parent>/.<name>.okf-tmp-<random>/`` holds an owner marker and the
    ``bundle`` directory that is renamed into place, so the marker never ends up
    in the exported bundle. ``cleanup`` removes the directory only if it is still
    the same directory (device and inode), is not a symlink, and still carries
    this call's token; anything else is left alone.
    """

    def __init__(self, path: Path, identity: tuple[int, int], token: str) -> None:
        self.path = path
        self.identity = identity
        self.token = token
        self.bundle = path / "bundle"

    @classmethod
    def create(cls, parent: Path, name: str) -> _Scratch:
        token = secrets.token_hex(16)
        for _ in range(100):
            path = parent / f".{name[:_NAME_LIMIT]}.okf-tmp-{secrets.token_hex(8)}"
            try:
                os.mkdir(path)  # exclusive: fails on any existing entry, links included
            except FileExistsError:
                continue
            break
        else:
            raise FileExistsError(f"could not create a unique scratch directory in {parent}")
        scratch: _Scratch | None = None
        try:
            info = os.lstat(path)
            scratch = cls(path, (info.st_dev, info.st_ino), token)
            marker = os.open(
                path / _OWNER_MARKER,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
            )
            with os.fdopen(marker, "w", encoding="utf-8") as handle:
                handle.write(f"{token}\n{os.getpid()}\n")
            os.mkdir(scratch.bundle)
        except BaseException:
            if scratch is not None:
                scratch.cleanup()
            else:
                try:
                    os.rmdir(path)
                except OSError:
                    pass
            raise
        return scratch

    def _owned(self) -> bool:
        try:
            info = os.lstat(self.path)
        except OSError:
            return False
        if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != self.identity:
            return False
        try:
            fd = os.open(self.path / _OWNER_MARKER, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return False
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as handle:
            return handle.readline().strip() == self.token

    def cleanup(self) -> None:
        if self._owned():
            # rmtree refuses a symlink at the top and never follows links inside.
            shutil.rmtree(self.path, ignore_errors=True)


def _same_file(left: Path, right: Path) -> bool:
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


def _is_within(path: Path, parent: Path) -> bool:
    """True when ``path`` is ``parent`` or below it, compared by file identity.

    Text comparison after ``resolve()`` is not enough: on a case-insensitive
    file system (the macOS default) ``vault`` and ``VAULT`` are one directory.
    Each existing ancestor of ``path`` is compared to ``parent`` by
    ``(st_dev, st_ino)``. A ``parent`` that does not exist yet is compared by
    case-folded text, which refuses more, never less.
    """

    if not parent.exists():
        folded = str(parent).casefold()
        return any(str(candidate).casefold() == folded for candidate in (path, *path.parents))
    return any(
        _same_file(candidate, parent) for candidate in (path, *path.parents) if candidate.exists()
    )


def _is_memfw_bundle(path: Path) -> bool:
    manifest_path = path / "manifest.json"
    if manifest_path.is_symlink():
        return False  # a planted link must not vouch for a directory that is not ours
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(manifest, dict):
        return False
    generator = manifest.get("generator")
    generated_by = manifest.get("generated_by")
    return (isinstance(generator, str) and generator.startswith("memfw-okf-export/")) or (
        isinstance(generated_by, str) and "memfw-okf-export" in generated_by
    )


def _check_output(output_path: Path, vault_root: Path, *, force: bool) -> None:
    """Refuse outputs that would clobber the vault or anything not ours."""

    vault = vault_root.expanduser().resolve()
    if _is_within(vault, output_path):
        raise ValueError(
            f"refusing to export to {output_path}: it is or contains the vault {vault}"
        )
    if _is_within(output_path, vault):
        raise ValueError(f"refusing to export to {output_path}: it is inside the vault {vault}")
    if not output_path.exists():
        return
    if not output_path.is_dir():
        raise FileExistsError(
            f"output already exists and is not an OKF bundle directory: {output_path}"
        )
    if not force:
        raise FileExistsError(f"output already exists: {output_path} (use --force)")
    if not _is_memfw_bundle(output_path):
        raise FileExistsError(
            f"refusing to replace {output_path} with --force: it has no manifest.json "
            "written by memfw-okf-export"
        )


def _backup_path(output_path: Path, moment: datetime) -> Path:
    stamp = moment.strftime("%Y%m%dT%H%M%SZ")
    base = output_path.with_name(f"{output_path.name}.bak-{stamp}")
    candidate = base
    counter = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = base.with_name(f"{base.name}-{counter}")
        counter += 1
    return candidate


def _write_bundle(
    temp_path: Path,
    repository: Repository,
    documents: list[MemoryDocument],
    generated_by: str,
    generated_at: str,
    bundle_title: str | None,
    *,
    privacy_note: dict[str, Any] | None = None,
    okf_version: str = OKF_VERSION,
    bundle_description: str | None = None,
    license: str | None = None,
    extra_concepts: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], OkfValidation, WikilinkStats]:
    concepts: list[dict[str, Any]] = []
    unified = repository.privacy_missing_unified()
    legacy = repository.legacy_privacy_default()
    for document in documents:
        if okf_version == OKF_V03_VERSION:
            concept_id, concept_type, front = _concept_v03(document, generated_by)
        else:
            concept_id, concept_type, front = _concept(
                document, generated_by, unified=unified, legacy=legacy
            )
        concepts.append(
            {
                "concept_id": concept_id,
                "concept_type": concept_type,
                "front": front,
                "body": document.body,
                "rel": f"{concept_id}.md",
            }
        )

    concepts.extend(extra_concepts or [])

    total_resolved = 0
    total_unresolved = 0
    total_ambiguous = 0
    if okf_version == OKF_V03_VERSION:
        bundle_files = [item["rel"] for item in concepts]
        title_to_files: dict[str, list[str]] = {}
        for item in concepts:
            title_str = str(item["front"].get("title") or "").strip()
            if title_str:
                title_to_files.setdefault(title_str, []).append(item["rel"])
        for item in concepts:
            item["body"], stats = convert_wikilinks(
                item["body"],
                item["rel"],
                bundle_files,
                title_to_files=title_to_files,
            )
            total_resolved += stats.resolved
            total_unresolved += stats.unresolved
            total_ambiguous += stats.ambiguous
    for item in concepts:
        temp_path.joinpath(item["rel"]).write_text(
            _render(item["front"], item["body"]), encoding="utf-8"
        )

    wikilink_stats = WikilinkStats(
        resolved=total_resolved,
        unresolved=total_unresolved,
        ambiguous=total_ambiguous,
    )

    title = bundle_title or f"{repository.root.name} memory"
    temp_path.joinpath("index.md").write_text(
        _render_index(
            concepts,
            title,
            okf_version=okf_version,
            bundle_description=bundle_description,
            license=license,
        ),
        encoding="utf-8",
    )
    temp_path.joinpath("log.md").write_text(
        _render_log(len(concepts), generated_at), encoding="utf-8"
    )
    manifest: dict[str, Any] = {
        "okf_version": okf_version,
        "valid": True,
        "concept_count": len(concepts),
        "invalid_count": 0,
        "errors": [],
        "warnings": [],
        "type_counts": dict(Counter(concept["concept_type"] for concept in concepts)),
        "generated_at": generated_at,
        "generator": GENERATOR,
        "generated_by": generated_by,
        "canonical_source": str(repository.root),
    }
    if okf_version == OKF_V03_VERSION:
        manifest["wikilinks"] = wikilink_stats.as_dict()
        manifest["okf_spec_commit"] = OKF_SPEC_COMMIT
    if privacy_note is not None:
        manifest["privacy"] = privacy_note
    temp_path.joinpath("manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    validation = validate_okf_bundle(temp_path)
    manifest["valid"] = validation.valid
    manifest["invalid_count"] = len(validation.errors)
    manifest["errors"] = validation.errors
    manifest["warnings"] = validation.warnings
    temp_path.joinpath("manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    return concepts, validation, wikilink_stats


def validate_okf_bundle(path: Path | str) -> OkfValidation:
    """Validate an OKF v0.2/v0.3 bundle using ``O_NOFOLLOW`` safe reads."""
    bundle = Path(path)
    if bundle.is_symlink() or not bundle.is_dir():
        return OkfValidation(False, 0, [f"not a directory: {bundle}"])
    try:
        snapshot = walk_bundle_nofollow(bundle)
    except (OSError, ValueError) as exc:
        return OkfValidation(False, 0, [str(exc)])
    validation, _ = _validate_bundle_snapshot(snapshot, require_index=True)
    return validation


def _validate_bundle_snapshot(
    snapshot: dict[str, bytes],
    *,
    require_index: bool,
    include_dot_prefix: bool = False,
) -> tuple[OkfValidation, dict[str, Any]]:
    """Validate already-read bundle bytes and return the manifest used for validation."""
    errors: list[str] = []
    warnings: list[str] = []
    types: Counter[str] = Counter()
    concept_count = 0
    for rel, raw_bytes in sorted(snapshot.items()):
        if not rel.endswith(".md"):
            continue
        if not include_dot_prefix and any(part.startswith(".") for part in rel.split("/")):
            continue
        name = rel.rsplit("/", 1)[-1]
        if name in RESERVED:
            continue
        concept_count += 1
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            errors.append(f"{rel}: not valid UTF-8")
            continue
        data, _, parse_err = parse_frontmatter(text)
        if parse_err is not None:
            errors.append(f"{rel}: {parse_err}")
            continue
        if data is None:
            errors.append(f"{rel}: missing YAML frontmatter")
            continue
        concept_type = data.get("type")
        if is_absent(concept_type) or not isinstance(concept_type, str):
            errors.append(f"{rel}: missing non-empty type")
            continue
        types[concept_type.strip()] += 1
    manifest: dict[str, Any] = {}
    try:
        manifest = parse_bundle_manifest(snapshot.get("manifest.json"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        errors.append(f"manifest.json: invalid JSON: {exc}")
    except (ValueError, RecursionError) as exc:
        errors.append(f"manifest.json: {exc}")
    declared = manifest.get("concept_count")
    if declared is not None and declared != concept_count:
        errors.append(f"manifest.json: concept_count {declared} != {concept_count}")

    index_check = check_bundle_index(snapshot.get("index.md"), manifest.get("okf_version"))
    index_findings = [f"index.md: {issue}" for issue in index_check.issues]
    (errors if require_index or index_check.required_on_import else warnings).extend(index_findings)
    return OkfValidation(
        valid=not errors,
        concept_count=concept_count,
        errors=errors,
        warnings=warnings,
        type_counts=dict(types),
    ), manifest
