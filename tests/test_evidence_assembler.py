"""``EvidenceAssembler``: fused hits → located, hashed, capped evidence (slice W1).

The locators run over real notes indexes and vault files; hits are built by hand
so each test controls exactly what fusion "returned". The last section goes
through ``Runtime.build_recall_kernel`` and ``Runtime.assemble_evidence``.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.notes import NotesIndex
from memfw.recall.boundary import RecallBoundary
from memfw.recall.coordinator import RecallHit, SegmentHit
from memfw.recall.kernel import TieredOutcome
from memfw.recall.policy import FilterPolicy
from memfw.runtime import build_runtime
from memfw.runtime.evidence import (
    EvidenceAssembler,
    EvidenceItem,
    EvidencePack,
    EvidenceSpan,
    LocatorError,
    MemoryFileLocator,
    NoteSectionLocator,
)
from memfw.runtime.section_map import NotesIndexSectionMap

NOTES = {
    "c/plain.md": "# A\nalpha\n\n## B\nbeta\nbeta2\n\n## C\ngamma\n",
    "c/front.md": "---\ntitle: T\n---\nintro\n\n# A\nalpha\n",
    "c/crlf.md": "intro\r\n\r\n# A\r\nalpha\r\n## B\r\nbeta\r\n",
    "c/twice.md": "# Log\nfirst\n# Other\nx\n# Log\nsecond\n",
}
POLICY = FilterPolicy()


def _segment(path: str, anchor: str, score: float = 0.5, **changes: Any) -> SegmentHit:
    hit = SegmentHit(
        source="notes",
        ref=f"kh:{path}#{anchor}",
        path=path,
        anchor=anchor,
        title="T",
        snippet="what the resolver returned",
        score=score,
        providers=("qmd",),
        ranks={"qmd": 1},
        privacy="public",
    )
    return replace(hit, **changes)


def _memory(memory_id: str, score: float = 0.5) -> RecallHit:
    return RecallHit(memory_id, score, ("fts",), {"fts": 1}, {"fts": 1.0})


def _outcome(*hits: RecallHit | SegmentHit, partial: bool = False) -> TieredOutcome:
    return TieredOutcome(
        found=bool(hits),
        hits=tuple(hit for hit in hits if isinstance(hit, RecallHit)),
        partial=partial,
        scope=(),
        segments=tuple(hit for hit in hits if isinstance(hit, SegmentHit)),
    )


class Notes:
    """An indexed notes tree and the locator over it."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "notes"
        for relative, text in NOTES.items():
            self.write(relative, text)
        self.index = NotesIndex(tmp_path / "idx" / "notes.sqlite")
        self.index.index(self.root)
        self.map = NotesIndexSectionMap(tmp_path / "idx" / "notes.sqlite", self.root)

    def write(self, relative: str, text: str) -> None:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="")

    def locator(self, admit: Callable[[str], str | None] = lambda _: "public") -> Any:
        return NoteSectionLocator(self.map, tenant="", admit=admit)

    def pack(self, *hits: SegmentHit, **options: Any) -> EvidencePack:
        assembler = EvidenceAssembler([self.locator()], **options)
        return assembler.assemble("q", _outcome(*hits), policy=POLICY)


@pytest.fixture
def notes(tmp_path: Path) -> Notes:
    return Notes(tmp_path)


# --- notes ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "anchor", "start", "end", "snippet"),
    [
        ("c/plain.md", "B", 4, 7, "## B\nbeta\nbeta2\n\n"),
        ("c/plain.md", "C", 8, 9, "## C\ngamma\n"),  # the last section runs to EOF
        ("c/front.md", "", 4, 5, "intro\n\n"),  # preamble; frontmatter lines are counted
        ("c/front.md", "A", 6, 7, "# A\nalpha\n"),
        ("c/crlf.md", "A", 3, 4, "# A\nalpha\n"),
        ("c/twice.md", "Log", 1, 2, "# Log\nfirst\n"),  # TODO(W3): always the first one
    ],
)
def test_assembler_locates_note_sections(
    notes: Notes, path: str, anchor: str, start: int, end: int, snippet: str
) -> None:
    pack = notes.pack(_segment(path, anchor, 0.25))
    assert (pack.degraded, pack.partial, pack.tier, pack.query) == ((), False, "balanced", "q")
    (item,) = pack.items
    text = (notes.root / path).read_text(encoding="utf-8")
    whole_file = hashlib.sha256(text.encode("utf-8")).hexdigest()  # not the section hash
    assert item == EvidenceItem(
        ref=f"kh:{path}#{anchor}",
        kind="note_section",
        path=path,
        heading_path=(anchor,) if anchor else (),
        span=EvidenceSpan("lines", start, end, whole_file),
        snippet=snippet,
        score=0.25,
        providers=("qmd",),
        ranks={"qmd": 1},
        via=("qmd",),
        privacy="public",
        tenant="",
        stale=False,
    )
    # A later reader gets the snippet back from the span alone.
    assert "".join(text.splitlines(keepends=True)[start - 1 : end]) == item.snippet


def test_stale_hash_is_degraded_without_snippet(notes: Notes) -> None:
    before = notes.pack(_segment("c/plain.md", "B")).items[0]
    notes.write("c/plain.md", "NEWTEXT\n" + NOTES["c/plain.md"])
    pack = notes.pack(_segment("c/plain.md", "B"), _segment("c/front.md", "A", 0.4))
    stale, fresh = pack.items
    assert stale.stale
    # The span is the indexed version's, and says so through its hash.
    assert stale.span.content_sha256 == before.span.content_sha256
    assert stale.span.content_sha256 != notes.map.file_sha256("c/plain.md")
    assert stale.key == before.key
    assert stale.span == before.span
    assert stale.snippet == ""
    assert (pack.degraded, pack.partial) == (("notes:stale",), True)
    assert (fresh.stale, fresh.snippet) == (False, "# A\nalpha\n")  # the rest is unaffected
    assert "NEWTEXT" not in repr(pack) and "beta" not in repr(pack)

    notes.index.index(notes.root)
    (again,) = notes.pack(_segment("c/plain.md", "B")).items
    assert (again.stale, again.span.start, again.snippet) == (False, 5, before.snippet)


def test_stale_skips_chunks_with_the_same_start(notes: Notes) -> None:
    path = "c/long.md"
    notes.write(path, "# A\n" + "long body\n" * 1000 + "\n# B\ntail\n")
    notes.index.index(notes.root)
    hit = _segment(path, "A")
    (before,) = notes.pack(hit).items
    assert before.span.end == 1002
    notes.write(path, "# A\nchanged\n")
    (stale,) = notes.pack(hit).items
    assert stale.stale and stale.key == before.key and stale.snippet == ""


def test_stale_last_section_keeps_indexed_trailing_blanks(notes: Notes) -> None:
    path = "c/front.md"
    notes.write(path, NOTES[path] + "\n\n")
    notes.index.index(notes.root)
    hit = _segment(path, "A")
    (before,) = notes.pack(hit).items
    assert before.span.end == 9
    notes.write(path, "# A\nshort\n")
    pack = notes.pack(hit)
    (stale,) = pack.items
    assert stale.stale and pack.degraded == ("notes:stale",)
    assert stale.key == before.key
    assert stale.span == before.span
    assert stale.snippet == ""


def test_legacy_index_backfills_eof_only_on_indexing(notes: Notes) -> None:
    path = "c/plain.md"
    hit = _segment(path, "C")
    with closing(sqlite3.connect(notes.map.db)) as db:
        db.execute("ALTER TABLE notes DROP COLUMN line_count")
    (before,) = notes.pack(hit).items
    notes.write(path, "# C\nchanged\n")
    missing = notes.pack(hit)
    assert (missing.items, missing.degraded, missing.partial) == ((), ("notes:no_span",), True)
    assert notes.pack(_segment(path, "B")).items[0].span.end == 7
    notes.write(path, NOTES[path])
    assert notes.index.index(notes.root)["unchanged"] == len(NOTES)
    notes.write(path, "# C\nchanged\n")
    (stale,) = notes.pack(hit).items
    assert stale.stale and stale.key == before.key and stale.snippet == ""


def test_the_assembler_itself_blanks_a_stale_snippet(notes: Notes) -> None:
    item = replace(notes.pack(_segment("c/plain.md", "B")).items[0], stale=True)

    class Careless:
        name = "careless"

        def handles(self, hit: Any) -> bool:
            return True

        def locate(self, hit: Any, *, policy: Any) -> EvidenceItem:
            return item

    assert item.snippet
    pack = EvidenceAssembler([Careless()]).assemble("q", _outcome(_memory("m")), policy=POLICY)
    assert (pack.items[0].snippet, pack.degraded) == ("", ("unknown:stale",))


def test_assembly_reads_committed_wal_without_changing_db_or_wal(notes: Notes) -> None:
    db = notes.map.db
    wal = db.with_name(db.name + "-wal")
    with closing(sqlite3.connect(db)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("UPDATE sections SET heading='Renamed' WHERE heading='B'")
        writer.commit()
        before = db.read_bytes(), wal.read_bytes()
        pack = notes.pack(_segment("c/plain.md", "Renamed"))
        assert pack.items[0].snippet == "## B\nbeta\nbeta2\n\n"
        assert (db.read_bytes(), wal.read_bytes()) == before


def test_evidence_key_tracks_content_and_span(notes: Notes) -> None:
    def item(anchor: str, score: float = 0.5) -> EvidenceItem:
        return notes.pack(_segment("c/plain.md", anchor, score)).items[0]

    b = item("B")
    sha = notes.map.file_sha256("c/plain.md")
    assert b.key == ("note_section", "c/plain.md", sha, "lines", 4, 7)
    assert item("B", 0.9).key == b.key  # a score or a rank is not identity
    assert item("C").key != b.key  # same content, another span

    # Same length and lines, one word changed elsewhere in the file: new evidence.
    notes.write("c/plain.md", NOTES["c/plain.md"].replace("gamma", "delta"))
    notes.index.index(notes.root)
    changed = item("B")
    assert (changed.span.start, changed.span.end, changed.snippet) == (4, 7, b.snippet)
    assert changed.key != b.key


def test_one_read_supplies_the_hash_and_the_snippet(
    notes: Notes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file is replaced the moment it has been read: no second read may see that."""
    reads: list[str] = []
    real = Path.read_text

    def read_then_replace(self: Path, *args: Any, **kwargs: Any) -> str:
        text = real(self, *args, **kwargs)
        if self.name == "plain.md":
            reads.append(self.name)
            notes.write("c/plain.md", "# B\nREPLACED\n")
        return text

    monkeypatch.setattr(Path, "read_text", read_then_replace)
    (item,) = notes.pack(_segment("c/plain.md", "B")).items
    assert reads == ["plain.md"]
    assert item.snippet == "## B\nbeta\nbeta2\n\n"
    assert item.span.content_sha256 == hashlib.sha256(NOTES["c/plain.md"].encode()).hexdigest()


def test_a_failing_hit_is_degraded_and_the_others_survive(notes: Notes) -> None:
    notes.write("c/new.md", "# N\nn\n")  # never indexed
    (notes.root / "c" / "link.md").symlink_to(notes.root / "c" / "plain.md")

    class Broken:
        name = "broken"

        def handles(self, hit: Any) -> bool:
            return isinstance(hit, RecallHit)

        def locate(self, hit: Any, *, policy: Any) -> EvidenceItem:
            raise RuntimeError("SECRET detail")

    hits = [
        _memory("m-1", 0.9),
        _segment("c/gone.md", "A", 0.8),
        _segment("c/link.md", "A", 0.8),
        _segment("../escape.md", "A", 0.8),
        _segment("c/new.md", "N", 0.7),
        _segment("c/new.md", "N", 0.65),  # one diagnostic per code
        _segment("c/plain.md", "No such heading", 0.6),
        _segment("att-1", "prx-1:1", 0.5, source="attachments"),
        _segment("c/plain.md", "B", 0.4),
    ]
    assembler = EvidenceAssembler([Broken(), notes.locator()])
    pack = assembler.assemble("q", _outcome(*hits), policy=POLICY)
    assert [item.ref for item in pack.items] == ["kh:c/plain.md#B"]
    assert pack.degraded == (
        "unknown:error",
        "notes:unindexed",
        "notes:section_missing",
        "attachments:no_locator",
    )
    assert pack.partial and "SECRET" not in repr(pack)


@pytest.mark.parametrize("path", ["c/gone.md", "c/link.md", "../escape.md"])
def test_unreadable_is_internal_only(notes: Notes, path: str) -> None:
    (notes.root / "c/link.md").symlink_to(notes.root / "c/plain.md")
    (notes.root.parent / "escape.md").write_text("# A\nsecret\n", encoding="utf-8")
    hit = _segment(path, "A")
    with pytest.raises(LocatorError, match="^unreadable$"):
        notes.locator().locate(hit, policy=POLICY)
    pack = notes.pack(hit)
    assert (pack.items, pack.degraded, pack.partial) == ((), (), False)


@pytest.mark.parametrize(
    ("name", "code", "expected"),
    [
        ("notes", "SECRET detail", "notes:error"),
        ("SECRET name", "section_missing", "unknown:section_missing"),
        ("SECRET name", "SECRET detail", "unknown:error"),
    ],
)
def test_locator_diagnostics_are_closed(name: str, code: str, expected: str) -> None:
    class Broken:
        def __init__(self) -> None:
            self.name = name

        def handles(self, hit: Any) -> bool:
            return True

        def locate(self, hit: Any, *, policy: Any) -> EvidenceItem:
            raise LocatorError(code)

    outcome = _outcome(_segment("c/plain.md", "A", source="SECRET source"))
    pack = EvidenceAssembler([Broken()]).assemble("q", outcome, policy=POLICY)
    assert (pack.items, pack.degraded, pack.partial) == ((), (expected,), True)
    assert "SECRET" not in repr(pack)
    absent = EvidenceAssembler([]).assemble("q", outcome, policy=POLICY)
    assert absent.degraded == ("unknown:no_locator",)


def test_upstream_partial_and_tier_survive_without_diagnostics() -> None:
    outcome = replace(_outcome(partial=True), tier="deep")
    pack = EvidenceAssembler([]).assemble("q", outcome, policy=POLICY)
    assert (pack.tier, pack.partial, pack.degraded) == ("deep", True, ())


def test_a_missing_index_is_degraded(tmp_path: Path, notes: Notes) -> None:
    section_map = NotesIndexSectionMap(tmp_path / "none.sqlite", notes.root)
    locator = NoteSectionLocator(section_map, tenant="", admit=lambda _: "public")
    pack = EvidenceAssembler([locator]).assemble(
        "q", _outcome(_segment("c/plain.md", "B")), policy=POLICY
    )
    assert (pack.items, pack.degraded) == ((), ("notes:unindexed",))


@pytest.mark.parametrize(
    ("admit", "policy"),
    [
        (lambda _: None, POLICY),
        (lambda _: "local-private", POLICY),  # outside the policy's clearance
        (lambda _: "public", FilterPolicy(tenant="other")),
        (lambda _: "public", FilterPolicy(source="manual")),
    ],
)
def test_a_withheld_note_leaves_no_trace(notes: Notes, admit: Any, policy: FilterPolicy) -> None:
    notes.write("c/plain.md", "changed\n")  # stale too: withholding comes first
    pack = EvidenceAssembler([notes.locator(admit)]).assemble(
        "q", _outcome(_segment("c/plain.md", "B")), policy=policy
    )
    assert (pack.items, pack.degraded, pack.partial) == ((), (), False)


# --- caps and order -----------------------------------------------------------------


def test_assembler_caps_output(notes: Notes, monkeypatch: pytest.MonkeyPatch) -> None:
    hits = [_segment("c/plain.md", name, score) for name, score in (("A", 3), ("B", 2), ("C", 1))]
    read: list[str] = []
    real = notes.map.read_note
    monkeypatch.setattr(notes.map, "read_note", lambda path: (read.append(path), real(path))[1])
    pack = notes.pack(*hits, max_items=2, snippet_chars=6)
    assert [item.snippet for item in pack.items] == ["# A\nal", "## B\nb"]
    assert len(read) == 2  # hits past the cap are not even read
    assert (pack.items[1].span.start, pack.items[1].span.end) == (4, 7)  # the span is not cut
    assert notes.pack(*hits, max_items=0).items == ()
    assert [i.snippet for i in notes.pack(hits[0], snippet_chars=0).items] == [""]
    for bad in ({"max_items": -1}, {"snippet_chars": -1}):  # text[:-1] would be no cap
        with pytest.raises(ValueError):
            EvidenceAssembler([], **bad)


def test_same_evidence_counts_once_and_a_reranker_is_refused(notes: Notes) -> None:
    twin = _segment("c/plain.md", "B", 0.9, ref="kh:other-ref")
    pack = notes.pack(twin, _segment("c/plain.md", "B", 0.1), _segment("c/plain.md", "C", 0.05))
    assert [item.ref for item in pack.items] == ["kh:other-ref", "kh:c/plain.md#C"]
    with pytest.raises(NotImplementedError):
        notes.pack(twin, reranker=object())


def test_the_fused_order_of_each_list_is_kept(notes: Notes, tmp_path: Path) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    for name in ("m-1", "m-2", "m-3"):
        repository.add(name, f"body {name}", memory_id=name)
    memory = MemoryFileLocator(repository.root, admit=lambda *_: "public")
    # ``fill_fuse`` may put a lower score first; that order must survive.
    outcome = _outcome(
        _memory("m-1", 0.2), _memory("m-2", 0.5), _memory("m-3", 0.1),
        _segment("c/plain.md", "A", 0.3), _segment("c/plain.md", "B", 0.1),
    )  # fmt: skip
    pack = EvidenceAssembler([memory, notes.locator()]).assemble("q", outcome, policy=POLICY)
    refs = [item.ref for item in pack.items]
    assert [ref for ref in refs if ref.startswith("mem:")] == ["mem:m-1", "mem:m-2", "mem:m-3"]
    assert refs == [
        "kh:c/plain.md#A", "mem:m-1", "mem:m-2", "mem:m-3", "kh:c/plain.md#B",
    ]  # fmt: skip


# --- memories -----------------------------------------------------------------------


def test_a_memory_is_its_whole_file(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Title", "the body text", memory_id="m-1", tenant="team")
    raw = (repository.root / "memories" / "m-1.md").read_bytes()
    # A valid document in every other respect: only the symlink is wrong with it.
    outside = tmp_path / "outside.md"
    outside.write_bytes(raw.replace(b"m-1", b"m-link"))
    (repository.root / "memories" / "m-link.md").symlink_to(outside)
    (repository.root / "memories" / "m-bad.md").write_text("no frontmatter", encoding="utf-8")
    locator = MemoryFileLocator(repository.root, admit=lambda *_: "shared")
    (item,) = (
        EvidenceAssembler([locator]).assemble("q", _outcome(_memory("m-1")), policy=POLICY).items
    )
    sha = hashlib.sha256(raw).hexdigest()
    assert item.key == ("memory", "memories/m-1.md", sha, "whole", None, None)
    assert item == EvidenceItem(
        ref="mem:m-1",
        kind="memory",
        path="memories/m-1.md",
        heading_path=(),
        span=EvidenceSpan("whole", None, None, sha),
        snippet="the body text",
        score=0.5,
        providers=("fts",),
        ranks={"fts": 1},
        via=("fts",),
        privacy="shared",
        tenant="team",
        stale=False,
    )
    for name in ("m-link", "m-bad", "m-gone", "../m-1"):
        with pytest.raises(LocatorError, match="^unreadable$"):
            locator.locate(_memory(name), policy=POLICY)


def test_memory_fifo_is_refused_before_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Good", "still available", memory_id="m-good")
    pipe = repository.root / "memories/m-pipe.md"
    os.mkfifo(pipe)
    read = Path.read_bytes

    def guarded_read(path: Path) -> bytes:
        if path == pipe:
            pytest.fail("FIFO must never be opened")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", guarded_read)
    locator = MemoryFileLocator(repository.root, admit=lambda *_: "public")
    with pytest.raises(LocatorError, match="^unreadable$"):
        locator.locate(_memory("m-pipe"), policy=POLICY)
    outcome = _outcome(_memory("m-pipe"), _memory("m-good"))
    pack = EvidenceAssembler([locator]).assemble("q", outcome, policy=POLICY)
    assert [item.ref for item in pack.items] == ["mem:m-good"]
    assert (pack.degraded, pack.partial) == ((), False)


# --- through the Runtime ------------------------------------------------------------


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Repository, Path]:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    root = tmp_path / "notes"
    (root / "ops").mkdir(parents=True)
    (root / "ops" / "restore.md").write_text(
        "---\nprivacy: public\n---\n# Restore drills\nRun the restore drill monthly.\n",
        encoding="utf-8",
    )
    (root / "ops" / "secret.md").write_text(
        "---\nprivacy: local-private\n---\n# Keys\nThe vault keys live offline.\n",
        encoding="utf-8",
    )
    NotesIndex(tmp_path / "notes.sqlite3").index(root)
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Restore drill", "restore drill memory", memory_id="m-restore")
    MemoryIndex(repository.index_path).rebuild(repository)
    adapter = {
        "factory": "tests.recall_adapter_stub:refs_factory",
        "options": {
            "name": "kh-stub",
            "refs": ["kh:ops/restore.md#Restore%20drills", "kh:ops/secret.md#Keys"],
        },
    }
    recall = {
        "adapters": [adapter],
        "notes": {"root": str(root), "index": str(tmp_path / "notes.sqlite3")},
    }
    config = repository.root / "vault.yaml"
    config.write_text(
        config.read_text(encoding="utf-8") + "runtime:\n  recall: " + json.dumps(recall) + "\n",
        encoding="utf-8",
    )
    return repository, root


def _recall(runtime: Any, repository: Repository, policy: FilterPolicy) -> Any:
    kernel = runtime.build_recall_kernel(repository)
    boundary = RecallBoundary(tier="balanced", filters=policy, sources=tuple(kernel.providers))
    return kernel.search("restore drill", boundary)


def test_runtime_assembles_evidence_for_memories_and_notes(vault: tuple[Repository, Path]) -> None:
    repository, _ = vault
    runtime = build_runtime(repository.root)
    outcome = _recall(runtime, repository, POLICY)
    pack = runtime.assemble_evidence(repository, "restore drill", outcome, policy=POLICY)
    assert (pack.degraded, pack.scope) == ((), outcome.scope)
    by_ref = {item.ref: item for item in pack.items}
    assert set(by_ref) == {"mem:m-restore", "kh:ops/restore.md#Restore%20drills"}
    note = by_ref["kh:ops/restore.md#Restore%20drills"]
    assert (note.span.start, note.span.end, note.privacy) == (4, 5, "public")
    assert note.snippet == "# Restore drills\nRun the restore drill monthly.\n"
    assert by_ref["mem:m-restore"].snippet == "restore drill memory"
    assert "offline" not in repr(pack)
    one = runtime.assemble_evidence(
        repository, "q", outcome, policy=POLICY, max_items=1, snippet_chars=4
    )
    assert [len(item.snippet) for item in one.items] == [4]


def test_runtime_checks_visibility_on_the_text_it_reads_now(vault: tuple[Repository, Path]) -> None:
    """Both sources turn private after the search: nothing of either is returned."""
    repository, root = vault
    runtime = build_runtime(repository.root)
    outcome = _recall(runtime, repository, POLICY)
    assert outcome.hits and outcome.segments
    note = root / "ops" / "restore.md"
    note.write_text(note.read_text("utf-8").replace("public", "local-private"), "utf-8")
    memory = repository.root / "memories" / "m-restore.md"
    memory.write_text(
        memory.read_text("utf-8").replace("---\n", "---\nprivacy: local-private\n", 1), "utf-8"
    )
    pack = runtime.assemble_evidence(repository, "q", outcome, policy=POLICY)
    assert (pack.items, pack.degraded, pack.partial) == ((), (), False)
    note.unlink()
    memory.unlink()
    missing = runtime.assemble_evidence(repository, "q", outcome, policy=POLICY)
    assert missing == pack


def test_runtime_applies_its_own_clearance_and_tenant(vault: tuple[Repository, Path]) -> None:
    """``shared`` passes the policy, so only the Runtime's own rules can withhold it."""
    repository, root = vault
    note = root / "ops" / "restore.md"
    note.write_text(note.read_text("utf-8").replace("public", "shared"), "utf-8")
    NotesIndex(root.parent / "notes.sqlite3").index(root)
    memory = repository.root / "memories" / "m-restore.md"
    memory.write_text(
        memory.read_text("utf-8").replace("---\n", "---\nprivacy: shared\n", 1), "utf-8"
    )
    runtime = build_runtime(repository.root)
    outcome = _recall(runtime, repository, POLICY)

    def levels(asking: Any) -> list[str]:
        pack = asking.assemble_evidence(repository, "q", outcome, policy=POLICY)
        assert pack.degraded == ()
        return [item.privacy for item in pack.items]

    assert levels(runtime) == ["shared", "shared"]
    assert levels(build_runtime(repository.root, clearance=frozenset({"public"}))) == []
    # Notes of another tenant have no locator at all; the memory is withheld.
    other = build_runtime(repository.root, tenant="other")
    pack = other.assemble_evidence(repository, "q", outcome, policy=POLICY)
    assert (pack.items, pack.degraded, pack.partial) == ((), (), False)


@pytest.mark.parametrize(
    ("allowed", "policy", "expected"),
    [
        (("manual",), FilterPolicy(), {"mem:m-restore"}),
        (("notes", "manual"), FilterPolicy(allowed_sources=("manual",)), {"mem:m-restore"}),
        (("manual",), FilterPolicy(source="notes"), set()),
        (
            ("notes",),
            FilterPolicy(allowed_sources=("notes",)),
            {"kh:ops/restore.md#Restore%20drills"},
        ),
    ],
)
def test_runtime_intersects_sources_before_dispatch(
    vault: tuple[Repository, Path],
    monkeypatch: pytest.MonkeyPatch,
    allowed: tuple[str, ...],
    policy: FilterPolicy,
    expected: set[str],
) -> None:
    repository, _ = vault
    outcome = _recall(build_runtime(repository.root), repository, POLICY)
    assert outcome.hits and outcome.segments
    runtime = build_runtime(repository.root, allowed_sources=allowed)
    handles = NoteSectionLocator.handles

    def checked(self: NoteSectionLocator, hit: Any) -> bool:
        if not any(ref.startswith("kh:") for ref in expected):
            pytest.fail("denied notes reached locator dispatch")
        return handles(self, hit)

    monkeypatch.setattr(NoteSectionLocator, "handles", checked)
    pack = runtime.assemble_evidence(repository, "q", outcome, policy=policy)
    assert {item.ref for item in pack.items} == expected
    assert (pack.degraded, pack.partial) == ((), False)


def test_runtime_hidden_missing_and_cross_tenant_notes_match(
    vault: tuple[Repository, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, root = vault
    runtime = build_runtime(repository.root)
    outcome = replace(_recall(runtime, repository, POLICY), hits=())
    assert outcome.segments
    note = root / "ops/restore.md"
    note.write_text(note.read_text("utf-8").replace("public", "local-private"), "utf-8")
    hidden = runtime.assemble_evidence(repository, "q", outcome, policy=POLICY)
    note.unlink()
    missing = runtime.assemble_evidence(repository, "q", outcome, policy=POLICY)

    def refuse(*args: Any) -> bool:
        pytest.fail("tenant mismatch reached locator dispatch")

    monkeypatch.setattr(MemoryFileLocator, "handles", refuse)
    other = build_runtime(repository.root, tenant="other")
    cross = other.assemble_evidence(repository, "q", outcome, policy=FilterPolicy(tenant="other"))
    mismatch = runtime.assemble_evidence(
        repository, "q", outcome, policy=FilterPolicy(tenant="other")
    )
    assert (hidden.items, hidden.degraded, hidden.partial) == ((), (), False)
    assert hidden == missing == cross == mismatch


def test_unlabeled_memory_retains_legacy_output_label(vault: tuple[Repository, Path]) -> None:
    repository, _ = vault
    runtime = build_runtime(repository.root)
    outcome = _outcome(_memory("m-restore"))
    (item,) = runtime.assemble_evidence(repository, "q", outcome, policy=POLICY).items
    assert item.privacy == "local-private"
    restricted = build_runtime(repository.root, clearance=frozenset({"public", "shared"}))
    assert not restricted.assemble_evidence(repository, "q", outcome, policy=POLICY).items


def test_assembly_preserves_fixture_files_and_search_is_unchanged(
    vault: tuple[Repository, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _ = vault
    runtime = build_runtime(repository.root)
    outcome = _recall(runtime, repository, POLICY)

    def snapshot() -> dict[str, bytes]:
        return {str(p): p.read_bytes() for p in sorted(tmp_path.rglob("*")) if p.is_file()}

    before = snapshot()
    runtime.assemble_evidence(repository, "q", outcome, policy=POLICY)
    assert snapshot() == before

    def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("search must not assemble evidence")

    monkeypatch.setattr(EvidenceAssembler, "assemble", refuse)
    default = runtime.search("restore drill", limit=5)
    assert default["results"] and "evidence" not in default
    for mode in ("fts", "two_stage"):
        payload = runtime.search("restore drill", limit=5, mode=mode)
        assert payload["results"] and "evidence" not in payload


def test_legacy_preamble_without_line_range_is_degraded(notes: Notes) -> None:
    with closing(sqlite3.connect(notes.map.db)) as db:
        db.execute("UPDATE sections SET start_line = 0, end_line = 0 WHERE heading = ''")
        db.commit()
    hit = _segment("c/front.md", "")
    with pytest.raises(LocatorError, match="^no_span$"):
        notes.locator().locate(hit, policy=POLICY)
    pack = notes.pack(hit)
    assert (pack.items, pack.degraded, pack.partial) == ((), ("notes:no_span",), True)


def test_index_disappears_after_hash_lookup(notes: Notes, monkeypatch: pytest.MonkeyPatch) -> None:
    hit = _segment("c/plain.md", "A")
    notes.write(hit.path, "# A\nnew body\n")
    # The old hash is still available, but neither version has readable rows.
    monkeypatch.setattr(notes.map, "sections", lambda path, *, sha256: None)
    with pytest.raises(LocatorError, match="^index_changed$"):
        notes.locator().locate(hit, policy=POLICY)
    pack = notes.pack(hit)
    assert (pack.items, pack.degraded, pack.partial) == ((), ("notes:index_changed",), True)


def test_index_catches_up_after_section_miss(notes: Notes, monkeypatch: pytest.MonkeyPatch) -> None:
    hit = _segment("c/plain.md", "A")
    sections = notes.map.sections
    first = True

    def miss_once(path: str, *, sha256: str) -> Any:
        nonlocal first
        if first:
            first = False
            return None
        return sections(path, sha256=sha256)

    # A retry would now find the current version and incorrectly label it stale.
    monkeypatch.setattr(notes.map, "sections", miss_once)
    pack = notes.pack(hit)
    assert (pack.items, pack.degraded, pack.partial) == ((), ("notes:index_changed",), True)


def test_stale_locator_keeps_tenant_and_withholds_live_text(notes: Notes) -> None:
    hit = _segment("c/plain.md", "A")
    notes.write(hit.path, "# A\nchanged since indexing\n")
    locator = NoteSectionLocator(notes.map, tenant="team", admit=lambda _: "public")
    item = locator.locate(hit, policy=FilterPolicy(tenant="team"))
    assert item is not None and item.stale
    assert item.snippet == ""
    assert item.tenant == "team"


@pytest.mark.parametrize(
    ("filename_id", "document_id", "suffix"),
    [
        ("m.1", "m.1", b""),  # Matches the document but violates the vault naming rule.
        ("m-1", "M-1", b""),  # Independent of filesystem case sensitivity.
        ("m-1", "m-1", b"\xff"),
    ],
)
def test_memory_locator_rejects_invalid_files(
    tmp_path: Path, filename_id: str, document_id: str, suffix: bytes
) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Title", "body", memory_id="m-1")
    directory = repository.root / "memories"
    raw = (directory / "m-1.md").read_bytes()
    (directory / f"{filename_id}.md").write_bytes(
        raw.replace(b"m-1", document_id.encode()) + suffix
    )
    locator = MemoryFileLocator(repository.root, admit=lambda *_: "public")
    with pytest.raises(LocatorError, match="^unreadable$"):
        locator.locate(_memory(filename_id), policy=POLICY)


@pytest.mark.parametrize("operation", ["read_bytes", "is_symlink", "is_file"])
def test_memory_permission_error_is_internal_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Title", "private body", memory_id="m-denied")
    target = repository.root / "memories" / "m-denied.md"
    original = getattr(Path, operation)

    denied = False

    def deny_target(path: Path) -> bytes | bool:
        nonlocal denied
        if path == target:
            denied = True
            raise PermissionError("denied detail")
        return original(path)

    monkeypatch.setattr(Path, operation, deny_target)
    locator = MemoryFileLocator(repository.root, admit=lambda *_: "public")
    hit = _memory("m-denied")
    pack = EvidenceAssembler([locator]).assemble("q", _outcome(hit), policy=POLICY)
    assert (pack.items, pack.degraded, pack.partial) == ((), (), False)
    assert denied
    assert "private body" not in repr(pack)
    assert "denied detail" not in repr(pack)
    with pytest.raises(LocatorError, match="^unreadable$"):
        locator.locate(hit, policy=POLICY)


def test_whole_memory_keeps_stricter_sensitivity_and_no_heading(
    vault: tuple[Repository, Path],
) -> None:
    repository, _ = vault
    path = repository.root / "memories" / "m-restore.md"
    path.write_bytes(
        path.read_bytes().replace(
            b"---\n", b"---\nprivacy: public\nsensitivity: local-private\n", 1
        )
    )
    runtime = build_runtime(repository.root)
    policy = FilterPolicy(privacy_clearance=frozenset({"none", "local-private"}))
    (item,) = runtime.assemble_evidence(
        repository, "q", _outcome(_memory("m-restore")), policy=policy
    ).items
    assert item.privacy == "local-private"
    assert item.heading_path == ()
