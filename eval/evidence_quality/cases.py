"""Load only the bundled, flat synthetic notes. Never discover a user vault."""

from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

FIXTURE = Path(__file__).parent / "fixture"


@dataclass(frozen=True)
class Section:
    id: str
    path: str
    heading: str
    start: int
    end: int
    content_sha256: str


@dataclass(frozen=True)
class Question:
    id: str
    query: str
    gold: tuple[Section, ...]
    forbidden: tuple[str, ...]
    old: tuple[str, ...]


def _read(path: Path) -> bytes:
    if FIXTURE.is_symlink() or path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError("expected regular fixture file")
    return path.read_bytes()


def load_replay() -> dict:
    return json.loads(_read(FIXTURE / "replay.json"))


def load_fixture() -> tuple[list[Question], str]:
    """Validate the complete fixture before scoring. Return its input fingerprint."""
    vault = FIXTURE / "vault_copy"
    catalog = _read(FIXTURE / "sections.json")
    qrels = _read(FIXTURE / "qrels.jsonl")
    sections = {}
    for path, note in json.loads(catalog).items():
        if Path(path).name != path or not path.endswith(".md"):
            raise ValueError("expected flat note path")
        data = _read(vault / path)
        digest = sha256(data).hexdigest()
        if digest != note["content_sha256"]:
            raise ValueError(f"source hash mismatch: {path}")
        lines = data.decode("utf-8").splitlines()
        starts = [n for n, line in enumerate(lines, 1) if line.startswith("# ")]
        ends = [n - 1 for n in starts[1:]] + [len(lines)]
        bounds = dict(zip(starts, ends, strict=True))
        for key, label in note["sections"].items():
            section = Section(key, path, content_sha256=digest, **label)
            if (
                not key
                or key in sections
                or type(section.start) is not int
                or type(section.end) is not int
                or bounds.get(section.start) != section.end
                or lines[section.start - 1] != "# " + section.heading
            ):
                raise ValueError(f"invalid section: {key}")
            sections[key] = section

    questions = []
    seen = set()
    for line in qrels.splitlines():
        row = json.loads(line)
        qid, query = row["id"], row["query"]
        gold, forbidden, old = row["gold"], row["forbidden"], row["old"]
        for ids in (gold, forbidden, old):
            if not isinstance(ids, list) or len(set(ids)) != len(ids) or set(ids) - sections.keys():
                raise ValueError(f"invalid section IDs: {qid}")
        if (
            not qid
            or qid in seen
            or not query.strip()
            or not (gold or forbidden)
            or set(gold).intersection(forbidden + old)
        ):
            raise ValueError(f"invalid qrel: {qid}")
        seen.add(qid)
        questions.append(
            Question(qid, query, tuple(sections[i] for i in gold), tuple(forbidden), tuple(old))
        )
    # Catalog pins the exact bytes of every referenced note.
    return questions, sha256(catalog + b"\0" + qrels).hexdigest()
