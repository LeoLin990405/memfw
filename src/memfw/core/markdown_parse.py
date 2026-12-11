"""Parse one memory Markdown file into a :class:`MemoryDocument` (no I/O, no vault).

This is the narrow, dependency-light entry point for readers outside the
storage layer (for example the recall projection), which need the document
model and nothing else from the repository.
"""

from __future__ import annotations

from typing import Any

import yaml
from pydantic import ValidationError

from .epistemic import OPEN_QUESTION_TYPE, OpenQuestion
from .errors import IntegrityError
from .models import MemoryDocument
from .privacy_snapshot import bind_privacy_snapshot

#: Fields whose default carries no information, so a rewrite omits them.
#: They were added on 2026-11-06; a file written after that date carries them
#: explicitly, even at the default. ``parse`` records which of these the source
#: file had so ``render`` writes them back and the bytes survive both
#: directions: legacy file -> new file, and new file -> rewritten file.
_OPTIONAL_DEFAULT_FIELDS = (
    "type",
    "tenant",
    "related",
    "valid_from",
    "valid_to",
    "superseded_by",
)


def _unique_mapping(
    loader: yaml.SafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise IntegrityError(f"Duplicate frontmatter key: {key}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


class _UniqueKeyLoader(yaml.SafeLoader):
    """The pure-Python loader: its result or its exception is authoritative."""


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)

#: The same loader on libyaml's scanner/parser (``None`` without libyaml). The
#: constructor (duplicate keys, scalar types) is the Python one in both.
_CUniqueKeyLoader: type[Any] | None = None
if getattr(yaml, "__with_libyaml__", False):
    _CUniqueKeyLoader = type("_CUniqueKeyLoader", (yaml.CSafeLoader,), {})
    _CUniqueKeyLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping
    )


#: Characters with which libyaml was seen to accept text PyYAML rejects (or to
#: read it differently): raw tab, CR, BOM, NEL/LS/PS line breaks, tags, block
#: scalar indicators. Differential fuzzing (developer tests) found every
#: disagreement inside these, plus ``?`` inside a flow collection.
_LIBYAML_UNSAFE = frozenset("\t\r\ufeff\x85\u2028\u2029!>|")


#: Nesting bounds for the libyaml path. PyYAML's composer recurses per level
#: and raises ``RecursionError`` a few hundred levels deep, where libyaml still
#: succeeds; text that could nest that deep goes to the Python loader alone.
_MAX_FLOW_OPENERS = 100
_MAX_BLOCK_DEPTH = 100


def _block_depth(line: str) -> int:
    """Indentation plus leading ``- `` markers of one line: an upper bound of its depth."""

    stripped = line.lstrip(" ")
    depth = len(line) - len(stripped)
    while stripped.startswith("-") and stripped[1:2] in (" ", ""):
        depth += 2
        stripped = stripped[1:].lstrip(" ")
    return depth // 2


def libyaml_safe(text: str) -> bool:
    """Whether ``text`` may be scanned by libyaml (else only the Python loader runs)."""

    if not _LIBYAML_UNSAFE.isdisjoint(text):
        return False
    if "?" in text and ("[" in text or "{" in text):
        return False
    if text.count("[") + text.count("{") > _MAX_FLOW_OPENERS:
        return False
    return all(_block_depth(line) <= _MAX_BLOCK_DEPTH for line in text.split("\n"))


def load_unique_frontmatter(raw: str) -> Any:
    """``yaml.load`` with duplicate keys rejected: libyaml first, Python as the referee.

    libyaml and PyYAML word some errors differently and disagree on a few
    inputs (libyaml rejects an escaped lone surrogate that PyYAML accepts). So
    any exception from the C loader re-runs the pure-Python loader, whose
    value or exception is returned or raised: the accepted inputs, the values
    and the error texts stay those of the Python loader.

    The other way round (libyaml accepts, PyYAML rejects or reads otherwise)
    was only seen with the characters :func:`libyaml_safe` refuses; such text
    goes to the Python loader alone.
    """

    if _CUniqueKeyLoader is not None and libyaml_safe(raw):
        try:
            return yaml.load(raw, Loader=_CUniqueKeyLoader)  # noqa: S506 - SafeLoader based
        except Exception:  # noqa: BLE001 - the Python loader below decides
            pass
    return yaml.load(raw, Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader based


def parse_memory_markdown(markdown: str, *, expected_id: str | None = None) -> MemoryDocument:
    """Validate frontmatter + body; raise :class:`IntegrityError` on any defect.

    Duplicate keys are rejected, unknown keys from a newer writer are ignored
    (and listed in ``ignored_keys``), and ``expected_id`` must match ``id``.
    """

    markdown = markdown.replace("\r\n", "\n")
    if not markdown.startswith("---\n"):
        raise IntegrityError("Markdown is missing YAML frontmatter")

    # The frontmatter ends at the first ``---`` line of its own, not at the
    # first ``---\n`` substring: a value such as ``x---`` or ``Q3---`` ends a
    # YAML line with those characters and must not truncate the mapping.
    closing = markdown.find("\n---\n", 3)
    if closing < 0:
        raise IntegrityError("Invalid Markdown frontmatter: no closing --- line")
    raw = markdown[4 : closing + 1]
    body = markdown[closing + 5 :]
    try:
        metadata = load_unique_frontmatter(raw)
    except (ValueError, yaml.YAMLError) as exc:
        raise IntegrityError(f"Invalid Markdown frontmatter: {exc}") from exc
    if not isinstance(metadata, dict):
        raise IntegrityError("Frontmatter must be a YAML mapping")
    if expected_id is not None and metadata.get("id") != expected_id:
        raise IntegrityError("Frontmatter id does not match filename")
    body = body.lstrip("\n")
    if body.endswith("\n"):
        body = body[:-1]
    # Remember which optional fields the source file carried, so render()
    # can write them back instead of dropping a default that the file's own
    # writer chose to spell out.
    observed = tuple(key for key in _OPTIONAL_DEFAULT_FIELDS if key in metadata)
    # ``open_question`` became a known key with U1. On a memory that is not an
    # open question the key means nothing to this version: an older file may
    # carry an unrelated key of that name. It is ignored like any unknown key
    # (the memory stays visible and editable) and ``fsck`` reports it:
    # ``open_question_wrong_type`` when it is a well-formed block,
    # ``open_question_invalid_block`` otherwise.
    pre_ignored: tuple[str, ...] = ()
    stray: str | None = None
    if metadata.get("type") != OPEN_QUESTION_TYPE and "open_question" in metadata:
        try:
            OpenQuestion.model_validate(metadata["open_question"])
            stray = "block"
        except ValueError:
            stray = "invalid"
        metadata = {key: value for key, value in metadata.items() if key != "open_question"}
        pre_ignored = ("open_question",)
    try:
        document = MemoryDocument.model_validate({**metadata, "body": body})
        document._observed_default_fields = observed
        document._ignored_keys = pre_ignored
        document._stray_open_question = stray
        return bind_privacy_snapshot(document, metadata, markdown)
    except ValidationError as exc:
        # Forward compatibility: a newer memfw may write frontmatter keys this
        # version does not know. Ignore exactly those keys (the document stays
        # visible) instead of rejecting the whole memory; any other error is
        # still an integrity error. A rewrite by this version drops them.
        unknown = {
            str(error["loc"][0])
            for error in exc.errors()
            if error["type"] == "extra_forbidden" and error.get("loc")
        }
        if not unknown or len(unknown) != len(exc.errors()):
            raise IntegrityError(f"Invalid memory document: {exc}") from exc
        known = {key: value for key, value in metadata.items() if str(key) not in unknown}
        try:
            document = MemoryDocument.model_validate({**known, "body": body})
            # A hand-added ``sensitivity`` key is not a field, but the exits
            # read it (``memfw.ports.privacy.sensitivity_key_levels``) and a
            # rewrite keeps it, so it is not reported as ignored.
            document._ignored_keys = tuple(sorted((unknown - {"sensitivity"}) | set(pre_ignored)))
            document._stray_open_question = stray
            document._observed_default_fields = observed
            if "sensitivity" in metadata:
                document._sensitivity_key = (metadata["sensitivity"],)
            return bind_privacy_snapshot(document, metadata, markdown)
        except Exception as retry:
            raise IntegrityError(f"Invalid memory document: {retry}") from retry
    except Exception as exc:
        raise IntegrityError(f"Invalid memory document: {exc}") from exc
