"""Citation reference grammar (ports 0.4.0, W1-1). Standard library only.

A ``Citation`` (``memfw.ports.types``) may carry a ``ref``: one pointer in one
of four forms, each a spelling memfw already uses elsewhere.

======================  ===========================  ==============================
``ref_kind``            form                         points at
======================  ===========================  ==============================
``memory``              ``mem:<id>`` /               a memory (that version when
                        ``mem:<id>@v<n>``            ``@v<n>`` is given)
``note_segment``        ``kh:<path>`` /              one section of a note; the
                        ``kh:<path>#<heading>``      grammar of
                                                     ``memfw.recall.parse_kh_ref``
``attachment_segment``  ``att:<prx-id>:<n>``         segment ``n`` of an attachment
                                                     proxy (``SEGMENT_REF_RE``)
``wiki_page``           ``wiki:<page_key>`` /        a wiki page (or one section);
                        ``wiki:<page_key>#<sec>``    generated, never evidence
======================  ===========================  ==============================

Anything else, a conversation pointer (``conv:``) included, is not a citation
ref. A ref must be canonical: it must equal :func:`canonical_ref` of itself
(``kh:`` parts percent-encoded as ``note_ref`` does, no ``#`` without a
heading, no surrounding heading space), so one source has one spelling. Memory
ids starting with ``wiki-`` are reserved for wiki page records and are never
memory refs (``wiki_as_memory``). The kh grammar is a standard-library copy of
``memfw.recall.parse_kh_ref`` (``memfw.ports`` imports nothing else from
memfw); ``tests/test_wiki_ports.py`` checks the two agree.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Final, Literal, get_args
from urllib.parse import unquote

from .proxies import SEGMENT_REF_RE

CitationRefKind = Literal["memory", "note_segment", "attachment_segment", "wiki_page"]
CITATION_REF_KINDS: Final[tuple[str, ...]] = get_args(CitationRefKind)

#: Longest citation ref, the same bound as ``Candidate.ref``.
MAX_CITATION_REF_CHARS: Final = 512

#: The vault's memory id rule (``memfw.ports.types.MEMORY_ID_RE``; a test keeps them equal).
_MEMORY_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_VERSION_RE: Final = re.compile(r"^[1-9][0-9]{0,8}$")
_CONTROL_RE: Final = re.compile(r"[\x00-\x1f\x7f]")

#: ``wiki-`` plus the first 8 bytes of a sha256, in lowercase hex.
WIKI_PAGE_KEY_RE: Final = re.compile(r"^wiki-[0-9a-f]{16}$")
#: The fixed page sections, in page order (``memfw-wiki-page/1``).
WIKI_SECTIONS: Final[tuple[str, ...]] = ("summary", "facts", "timeline", "relations", "open")

_PREFIXES: Final[tuple[tuple[str, CitationRefKind], ...]] = (
    ("mem:", "memory"),
    ("kh:", "note_segment"),
    ("att:", "attachment_segment"),
    ("wiki:", "wiki_page"),
)


#: Memory ids with this prefix are wiki page records (W1-3), never memory refs.
WIKI_RECORD_PREFIX: Final = "wiki-"

#: Characters ``note_ref`` percent-encodes besides spaces, control and separator
#: characters (the rule of the QMD notes adapter's ``encode_ref_part``).
_REF_ESCAPE: Final = frozenset("%#\\\"'<>`)]")


class CitationRefError(ValueError):
    """A citation ref that matches none of the four forms.

    ``code`` is ``malformed``, ``not_canonical`` or ``wiki_as_memory``.
    """

    def __init__(self, message: str, code: str = "malformed") -> None:
        super().__init__(message)
        self.code = code


def _encode_part(text: str) -> str:
    out: list[str] = []
    for char in text:
        category = unicodedata.category(char)
        if char in _REF_ESCAPE or char.isspace() or category[0] in ("C", "Z"):
            out.append("".join(f"%{byte:02X}" for byte in char.encode("utf-8")))
        else:
            out.append(char)
    return "".join(out)


def note_ref(path: str, heading: str = "") -> str:
    """The canonical ``kh:<path>[#<heading>]`` (encoded like the notes providers)."""

    ref = "kh:" + _encode_part(path)
    heading = heading.strip()
    if heading:
        ref += "#" + _encode_part(heading)
    return ref


def parse_memory_ref(ref: str) -> tuple[str, int | None] | None:
    """``(memory_id, version)`` of ``mem:<id>`` / ``mem:<id>@v<n>``, or ``None``."""

    if not isinstance(ref, str) or not ref.startswith("mem:"):
        return None
    body = ref[4:]
    memory_id, sep, raw_version = body.partition("@v")
    if not _MEMORY_ID_RE.fullmatch(memory_id):
        return None
    if not sep:
        return memory_id, None
    if not _VERSION_RE.fullmatch(raw_version):
        return None
    return memory_id, int(raw_version)


def parse_note_ref(ref: str) -> tuple[str, str] | None:
    """``(path, heading)`` of ``kh:<path>`` / ``kh:<path>#<heading>``, or ``None``.

    Same rules as ``memfw.recall.parse_kh_ref``: percent-decoded as strict
    UTF-8, a relative clean path (no empty, ``.`` or ``..`` part, no leading
    ``/``, no backslash, no control character), the heading stripped.
    """

    if not isinstance(ref, str) or not ref.startswith("kh:"):
        return None
    raw_path, _sep, raw_heading = ref[3:].partition("#")
    try:
        path = unquote(raw_path, errors="strict")
        heading = unquote(raw_heading, errors="strict")
    except UnicodeDecodeError:
        return None
    if not path or path.startswith("/") or "\\" in path or _CONTROL_RE.search(path):
        return None
    if any(part in ("", ".", "..") for part in path.split("/")):
        return None
    if _CONTROL_RE.search(heading):
        return None
    return path, heading.strip()


def parse_attachment_ref(ref: str) -> str | None:
    """The ``<prx-id>:<n>`` segment ref of ``att:<prx-id>:<n>``, or ``None``."""

    if not isinstance(ref, str) or not ref.startswith("att:"):
        return None
    segment = ref[4:]
    return segment if SEGMENT_REF_RE.fullmatch(segment) else None


def parse_wiki_ref(ref: str) -> tuple[str, str] | None:
    """``(page_key, section)`` of ``wiki:<page_key>[#<section>]`` (section may be ``""``)."""

    if not isinstance(ref, str) or not ref.startswith("wiki:"):
        return None
    page_key, sep, section = ref[5:].partition("#")
    if not WIKI_PAGE_KEY_RE.fullmatch(page_key):
        return None
    if sep and section not in WIKI_SECTIONS:
        return None
    return page_key, section


def canonical_ref(ref: str) -> str | None:
    """The one spelling of a valid ref, or ``None`` when ``ref`` is not one."""

    memory = parse_memory_ref(ref)
    if memory is not None:
        memory_id, version = memory
        return f"mem:{memory_id}" + ("" if version is None else f"@v{version}")
    note = parse_note_ref(ref)
    if note is not None:
        return note_ref(*note)
    if parse_attachment_ref(ref) is not None:
        return ref
    page = parse_wiki_ref(ref)
    if page is not None:
        return f"wiki:{page[0]}" + (f"#{page[1]}" if page[1] else "")
    return None


def citation_ref_kind(ref: object) -> CitationRefKind:
    """The kind of a citation ref. Raises :class:`CitationRefError` for anything else."""

    if type(ref) is not str or not ref or len(ref) > MAX_CITATION_REF_CHARS:
        raise CitationRefError("citation ref must be a string of 1 to 512 characters")
    for prefix, kind in _PREFIXES:
        if ref.startswith(prefix):
            parsed: object = {
                "memory": parse_memory_ref,
                "note_segment": parse_note_ref,
                "attachment_segment": parse_attachment_ref,
                "wiki_page": parse_wiki_ref,
            }[kind](ref)
            if parsed is None:
                raise CitationRefError(f"malformed {kind} citation ref")
            if kind == "memory" and ref[4:].startswith(WIKI_RECORD_PREFIX):
                raise CitationRefError(
                    "wiki- ids are wiki page records, not memories", "wiki_as_memory"
                )
            if canonical_ref(ref) != ref:
                raise CitationRefError("citation ref is not in canonical form", "not_canonical")
            return kind
    raise CitationRefError("citation ref must start with mem:, kh:, att: or wiki:")


# ---------------------------------------------------------------------------
# Catalogue ObjectRef (catalog-v1). These additions do not change CitationRef.

MAX_OBJECT_REF_CHARS: Final = 512
_OBJECT_CONTEXTS: Final = frozenset(
    {"auto", "memory", "conversation", "history", "note_chunk", "edge"}
)
_CARD_ID_RE: Final = _MEMORY_ID_RE
_APP_ID_RE: Final = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_SESSION_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@+=-]{0,199}$")
_HISTORY_SOURCE_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_HISTORY_FID_RE: Final = re.compile(r"^[0-9a-f]{16}$")
_CONCEPT_OID_RE: Final = re.compile(r"^concept:[A-Za-z0-9][A-Za-z0-9_.:-]{0,511}$")
_ATTACHMENT_ID_RE: Final = re.compile(
    r"^att-[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


class ObjectRef(str):
    """A canonical catalogue reference; ``kind`` is derived from its prefix.

    ``context`` is required for ambiguous legacy bare ids. Invalid input raises
    ``ValueError``; :func:`parse_object_ref` is the non-raising untrusted-input
    entry point.
    """

    def __new__(cls, value: object, *, context: str = "auto") -> ObjectRef:
        canonical = normalize_object_ref(value, context=context)
        if canonical is None:
            raise ValueError("malformed or ambiguous object ref")
        return str.__new__(cls, canonical)

    @property
    def value(self) -> str:
        return str(self)

    @property
    def kind(self) -> str:
        if self.startswith(("mem:", "memory:")):
            return "memory"
        if self.startswith("kh:"):
            return "note"
        if self.startswith("note:"):
            return "note_chunk"
        if self.startswith("concept:"):
            return "concept"
        if self.startswith("card:"):
            return "card"
        if self.startswith("conv:"):
            return "conversation"
        if self.startswith("hist:"):
            return "history"
        if self.startswith("wiki:"):
            return "wiki"
        if self.startswith("att:"):
            return "attachment" if _ATTACHMENT_ID_RE.fullmatch(self[4:]) else "attachment_segment"
        return "unknown"


def _valid_decimal(value: str, *, positive: bool) -> bool:
    if not value.isascii() or not value.isdigit() or len(value) > 18:
        return False
    if len(value) > 1 and value.startswith("0"):
        return False
    return value != "0" if positive else True


def _normalize_note(value: str, context: str) -> str | None:
    body = value[5:]
    base, separator, possible_part = body.rpartition("#")
    if separator and "#" in base and possible_part.isascii() and possible_part.isdigit():
        if not _valid_decimal(possible_part, positive=True):
            return None
        try:
            section = canonical_ref("kh:" + base)
        except (UnicodeError, ValueError):
            return None
        if section is None:
            return None
        return f"note:{section[3:]}#{possible_part}"
    try:
        # A note without a part always becomes kh, including in note_chunk context.
        return canonical_ref("kh:" + body)
    except (UnicodeError, ValueError):
        return None


def _normalize_conversation(value: str) -> str | None:
    body = value[5:] if value[:5].lower() == "conv:" else value
    app, colon, position = body.partition(":")
    if not colon:
        return None
    session = position
    suffix = ""
    if "@" in position:
        session, _separator, offset = position.rpartition("@")
        if not _valid_decimal(offset, positive=False):
            return None
        suffix = f"@{int(offset)}"
    elif "#turn" in position:
        session, _separator, turn = position.rpartition("#turn")
        if not _valid_decimal(turn, positive=True):
            return None
        suffix = f"#turn{int(turn)}"
    session = session[:-1] if session.endswith("/") else session
    app = app.lower()
    if not _APP_ID_RE.fullmatch(app) or not _SESSION_ID_RE.fullmatch(session):
        return None
    if ".." in session:
        return None
    return f"conv:{app}:{session}{suffix}"


def _normalize_history(value: str) -> str | None:
    body = value[5:] if value.startswith("hist:") else value
    head, separator, offset = body.rpartition("@")
    source, colon, fid = head.partition(":")
    if not separator or not colon or not _HISTORY_SOURCE_RE.fullmatch(source):
        return None
    if not _valid_decimal(offset, positive=False):
        return None
    if not fid or len(fid) > 512 or "\\" in fid or _CONTROL_RE.search(fid):
        return None
    if fid.startswith("/") or any(part in ("", ".", "..") for part in fid.split("/")):
        return None
    if not _HISTORY_FID_RE.fullmatch(fid):
        try:
            fid.encode("utf-8", errors="strict")
        except UnicodeError:
            return None
    return f"hist:{source}:{fid}@{int(offset)}"


def _normalize_object_ref_unchecked(value: object, *, context: str = "auto") -> str | None:
    """Internal canonicalizer; the public wrapper also bounds encoded output."""

    if context not in _OBJECT_CONTEXTS:
        return None
    if isinstance(value, ObjectRef):
        value = str(value)
    if type(value) is not str or not value or len(value) > MAX_OBJECT_REF_CHARS:
        return None
    try:
        if value.startswith(("mem:", "memory:")):
            raw = "mem:" + value.split(":", 1)[1]
            parsed = parse_memory_ref(raw)
            if parsed is None or parsed[0].startswith(WIKI_RECORD_PREFIX):
                return None
            if context == "edge" and parsed[1] is not None:
                return None
            return canonical_ref(raw)
        if value.startswith(("kh:", "att:", "wiki:")):
            if value.startswith("att:") and _ATTACHMENT_ID_RE.fullmatch(value[4:]):
                return value
            canonical = canonical_ref(value)
            if (
                canonical is not None
                and value.startswith("att:")
                and parse_attachment_ref(value) is None
            ):
                return None
            return canonical
        if value.startswith("note:"):
            return _normalize_note(value, context)
        if value.startswith("card:"):
            return value if _CARD_ID_RE.fullmatch(value[5:]) else None
        if value.startswith("concept:"):
            return value if _CONCEPT_OID_RE.fullmatch(value) else None
        if value[:5].lower() == "conv:":
            return _normalize_conversation(value)
        if value.startswith("hist:"):
            return _normalize_history(value)
        if context in ("memory", "edge"):
            parsed = parse_memory_ref("mem:" + value)
            if parsed is None or parsed[0].startswith(WIKI_RECORD_PREFIX):
                return None
            if context == "edge" and parsed[1] is not None:
                return None
            return canonical_ref("mem:" + value)
        if context == "conversation":
            return _normalize_conversation(value)
        if context == "history":
            return _normalize_history(value)
    except (UnicodeError, ValueError, OverflowError):
        return None
    return None


def normalize_object_ref(value: object, *, context: str = "auto") -> str | None:
    """Canonical spelling with bounded input and output, or ``None``."""

    canonical = _normalize_object_ref_unchecked(value, context=context)
    if canonical is None or len(canonical) > MAX_OBJECT_REF_CHARS:
        return None
    return canonical


def parse_object_ref(value: object, *, context: str = "auto") -> ObjectRef | None:
    """Non-raising ObjectRef parser for untrusted input."""

    try:
        return ObjectRef(value, context=context)
    except (UnicodeError, ValueError, OverflowError):
        return None


def object_ref_from_edge(node: object, node_kind: str = "memory") -> ObjectRef | None:
    """Add the catalogue prefix to an edge-table node without guessing its kind."""

    if node_kind != "memory":
        return parse_object_ref(node)
    if isinstance(node, str) and "@v" in node:
        raise ValueError("edge nodes cannot carry a memory version")
    return parse_object_ref(node, context="edge")


def object_ref_to_edge(ref: object) -> str:
    """The bare edge-table id; refuse every lossy or non-memory conversion."""

    parsed = parse_object_ref(ref, context="memory")
    if parsed is None or parsed.kind != "memory":
        raise ValueError("edge conversion requires a memory ObjectRef")
    memory = parse_memory_ref(str(parsed))
    if memory is None or memory[1] is not None:
        raise ValueError("edge conversion would drop a memory version")
    return memory[0]


# ---------------------------------------------------------------------------
# REF-TABLE evidence references (GLOSSARY.md).
# Additions here do not alter CITATION_REF_KINDS, citation_ref_kind or ObjectRef.

MAX_EVIDENCE_REF_BYTES: Final = 512
_WORKING_NODE_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_FILE_LINE_RE: Final = re.compile(r"^L([1-9][0-9]{0,8})(?:-([1-9][0-9]{0,8}))?$")
_EXPERIENCE_ID_RE: Final = _MEMORY_ID_RE

EvidenceRefKind = Literal[
    "memory",
    "note_segment",
    "attachment_segment",
    "conversation_offset",
    "conversation_object",
    "conversation_turn",
    "working_graph",
    "file",
    "experience",
]
EVIDENCE_REF_KINDS: Final[tuple[str, ...]] = get_args(EvidenceRefKind)


def _valid_ref_envelope(ref: object) -> str | None:
    """Common REF-TABLE envelope: non-empty str, <= 512 UTF-8 bytes, no whitespace or controls."""

    if type(ref) is not str or not ref:
        return None
    try:
        encoded = ref.encode("utf-8")
    except UnicodeEncodeError:
        return None
    if len(encoded) > MAX_EVIDENCE_REF_BYTES:
        return None
    if _CONTROL_RE.search(ref):
        return None
    for char in ref:
        if char.isspace() or unicodedata.category(char)[0] == "C":
            return None
    return ref


def parse_conversation_turn_ref(ref: object) -> tuple[str, str, int | None] | None:
    """``(app, session_id, turn_index_or_None)`` for ``conversation:<app>/<session>[#t<n>]``."""

    text = _valid_ref_envelope(ref)
    if text is None or not text.startswith("conversation:"):
        return None
    body = text[len("conversation:") :]
    app, slash, rest = body.partition("/")
    if not slash or not _APP_ID_RE.fullmatch(app):
        return None
    if "#" in rest:
        session_id, _hash, frag = rest.partition("#")
        if not frag.startswith("t"):
            return None
        raw_index = frag[1:]
        if not _valid_decimal(raw_index, positive=False):
            return None
        turn_index: int | None = int(raw_index)
    else:
        session_id = rest
        turn_index = None
    if "/" in session_id or ".." in session_id or not _SESSION_ID_RE.fullmatch(session_id):
        return None
    return app, session_id, turn_index


def parse_working_graph_ref(ref: object) -> tuple[str, str] | None:
    """``(session_ref, node_id)`` for ``wg:<session_ref>/<node_id>``, or ``None``."""

    text = _valid_ref_envelope(ref)
    if text is None or not text.startswith("wg:"):
        return None
    body = text[3:]
    session_ref, slash, node_id = body.partition("/")
    if not slash or "/" in node_id:
        return None
    if not _SESSION_ID_RE.fullmatch(session_ref) or not _WORKING_NODE_ID_RE.fullmatch(node_id):
        return None
    return session_ref, node_id


def _parse_conversation_offset_ref(text: str) -> tuple[str, str, int] | None:
    """``(app, session_id, offset)`` for ``<app>:<session>@<offset>``."""

    app, colon, rest = text.partition(":")
    if not colon or "@" not in rest or not _APP_ID_RE.fullmatch(app):
        return None
    if app in ("mem", "kh", "att", "wiki", "conv", "conversation", "wg", "file", "exp"):
        return None
    session_id, _at, offset = rest.rpartition("@")
    if "/" in session_id or ".." in session_id or not _SESSION_ID_RE.fullmatch(session_id):
        return None
    if not _valid_decimal(offset, positive=False):
        return None
    return app, session_id, int(offset)


def _parse_conv_object_ref(text: str) -> tuple[str, str, str] | None:
    """``(app, session_id, suffix)`` for ``conv:<app>:<session>@<offset>|#turn<n>``."""

    if not text.startswith("conv:"):
        return None
    body = text[5:]
    app, colon, position = body.partition(":")
    if not colon or not _APP_ID_RE.fullmatch(app):
        return None
    if "@" in position:
        session_id, _sep, offset = position.rpartition("@")
        if not _valid_decimal(offset, positive=False):
            return None
        suffix = f"@{offset}"
    elif "#turn" in position:
        session_id, _sep, turn = position.rpartition("#turn")
        if not _valid_decimal(turn, positive=True):
            return None
        suffix = f"#turn{turn}"
    else:
        return None
    if "/" in session_id or ".." in session_id or not _SESSION_ID_RE.fullmatch(session_id):
        return None
    return app, session_id, suffix


def parse_file_ref(ref: str) -> tuple[str, int | None, int | None] | None:
    """``(path, start_line, end_line)`` of ``file:<rel>[#L<n>[-<m>]]``, or ``None``."""

    if not isinstance(ref, str) or not ref.startswith("file:"):
        return None
    body = ref[5:]
    path, sep, locator = body.partition("#")
    if not path or path.startswith(("/", "~")) or "\\" in path or _CONTROL_RE.search(path):
        return None
    if any(part in ("", ".", "..") for part in path.split("/")):
        return None
    if " " in path:
        return None
    start: int | None = None
    end: int | None = None
    if sep:
        matched = _FILE_LINE_RE.fullmatch(locator)
        if matched is None:
            return None
        start = int(matched.group(1))
        if matched.group(2) is not None:
            end = int(matched.group(2))
            if end < start:
                return None
    return path, start, end


def parse_experience_ref(ref: str) -> str | None:
    """The ``<id>`` of ``exp:<id>``, or ``None``."""

    if type(ref) is not str or not ref.startswith("exp:"):
        return None
    exp_id = ref[4:]
    return exp_id if _EXPERIENCE_ID_RE.fullmatch(exp_id) else None


def evidence_ref_kind(ref: object, *, allow_working_graph: bool = True) -> EvidenceRefKind | None:
    """Classify a REF-TABLE evidence reference, or ``None`` if not a valid evidence ref.

    ``wiki:`` is a generated artifact and never accepted as evidence.
    ``wg:`` is accepted when ``allow_working_graph`` is ``True`` (e.g. writeback
    suggestions) and refused when ``False`` (e.g. working-graph node ``source``).
    """

    text = _valid_ref_envelope(ref)
    if text is None:
        return None
    if text.startswith("wiki:"):
        return None
    if text.startswith("mem:"):
        parsed = parse_memory_ref(text)
        if parsed is None or parsed[0].startswith(WIKI_RECORD_PREFIX):
            return None
        return "memory" if canonical_ref(text) == text else None
    if text.startswith("kh:"):
        if parse_note_ref(text) is None:
            return None
        return "note_segment" if canonical_ref(text) == text else None
    if text.startswith("att:"):
        return "attachment_segment" if parse_attachment_ref(text) is not None else None
    if text.startswith("conv:"):
        return "conversation_object" if _parse_conv_object_ref(text) is not None else None
    if text.startswith("conversation:"):
        return "conversation_turn" if parse_conversation_turn_ref(text) is not None else None
    if text.startswith("file:"):
        return "file" if parse_file_ref(text) is not None else None
    if text.startswith("exp:"):
        return "experience" if parse_experience_ref(text) is not None else None
    if text.startswith("wg:"):
        if not allow_working_graph:
            return None
        return "working_graph" if parse_working_graph_ref(text) is not None else None
    if _parse_conversation_offset_ref(text) is not None:
        return "conversation_offset"
    return None


def is_valid_evidence_ref(ref: object, *, allow_working_graph: bool = True) -> bool:
    """Whether ``ref`` is a valid REF-TABLE evidence reference."""

    return evidence_ref_kind(ref, allow_working_graph=allow_working_graph) is not None


__all__ = [
    "CITATION_REF_KINDS",
    "EVIDENCE_REF_KINDS",
    "MAX_CITATION_REF_CHARS",
    "MAX_EVIDENCE_REF_BYTES",
    "MAX_OBJECT_REF_CHARS",
    "WIKI_PAGE_KEY_RE",
    "WIKI_RECORD_PREFIX",
    "WIKI_SECTIONS",
    "CitationRefError",
    "CitationRefKind",
    "EvidenceRefKind",
    "ObjectRef",
    "canonical_ref",
    "citation_ref_kind",
    "evidence_ref_kind",
    "is_valid_evidence_ref",
    "note_ref",
    "normalize_object_ref",
    "object_ref_from_edge",
    "object_ref_to_edge",
    "parse_attachment_ref",
    "parse_conversation_turn_ref",
    "parse_experience_ref",
    "parse_file_ref",
    "parse_memory_ref",
    "parse_note_ref",
    "parse_object_ref",
    "parse_wiki_ref",
    "parse_working_graph_ref",
]
