"""Write the public-synthetic-v1 bank.

The seed is fixed. Running this module twice produces the same bytes.
It does not read a vault, a note tree, or the process environment.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
from pathlib import Path

from eval.banks.schema import CATEGORIES, INTENTS
from eval.banks.split import split_of

BANK_VERSION = "public-synthetic-v1"
SEED = 20261123
HELD_OUT_QUOTA = 9
DEV_QUOTA = 21

PAIRS: tuple[tuple[str, str], ...] = (
    ("Cinder Spiral", "evening card"),
    ("Moss Ladder", "river sketch"),
    ("Ink Petal", "harbor note"),
    ("Glass Finch", "cellar drawing"),
    ("Dock Lantern", "meadow sheet"),
    ("Vesper Coil", "orchard ticket"),
    ("Brine Lattice", "attic label"),
    ("Amber Stair", "quarry slip"),
    ("Quill Halo", "pantry tag"),
    ("Fern Wick", "maple memo"),
    ("Pebble Arc", "velvet card"),
    ("Soot Compass", "marble sketch"),
    ("Lumen Braid", "barley note"),
    ("Coral Hinge", "copper drawing"),
    ("Nimbus Cup", "willow sheet"),
    ("Thistle Frame", "fennel ticket"),
    ("Harbor Prism", "cobalt label"),
    ("Ivory Notch", "granite slip"),
    ("Cedar Loop", "saffron tag"),
    ("Moth Filigree", "juniper memo"),
    ("Ripple Clasp", "linen card"),
    ("Orchid Valve", "pewter sketch"),
    ("Basalt Crown", "poppy note"),
    ("Willow Gauge", "indigo drawing"),
    ("Ember Lattice", "topaz sheet"),
    ("Plum Socket", "russet ticket"),
    ("Gale Rib", "flint label"),
    ("Opal Thread", "yarrow slip"),
    ("Yarrow Shade", "kelp tag"),
    ("Kiln Whisper", "bison memo"),
)
ROOMS: tuple[str, ...] = (
    "Glass Court",
    "Ink Stair",
    "Moss Gallery",
    "Cinder Aisle",
    "Dock Ward",
    "Vesper Nook",
    "Brine Loft",
    "Amber Hall",
    "Quill Bay",
    "Fern Cloister",
    "Pebble Walk",
    "Soot Arcade",
    "Lumen Well",
    "Coral Landing",
    "Nimbus Porch",
    "Thistle Keep",
    "Harbor Fold",
    "Ivory Annex",
    "Cedar Gallery",
    "Moth Landing",
    "Ripple Cloister",
    "Orchid Walk",
    "Basalt Nook",
    "Willow Annex",
    "Ember Fold",
    "Plum Arcade",
    "Gale Landing",
    "Opal Keep",
    "Yarrow Bay",
    "Kiln Porch",
)
OLD_WORDS: tuple[str, ...] = (
    "elm", "ash", "fir", "oak", "pine", "cedar", "maple", "birch", "alder", "holly",
    "rowan", "hazel", "beech", "larch", "spruce", "yew", "lime", "plane", "chestnut", "poplar",
    "willow", "aspen", "hornbeam", "blackthorn", "whitethorn", "dogwood",
    "juniper", "cypress", "redwood", "sequoia",
)
NEW_WORDS: tuple[str, ...] = (
    "north", "south", "east", "west", "dawn", "dusk", "brook", "ridge", "vale", "field",
    "marsh", "cliff", "dune", "reef", "cove", "isle", "ford", "glen", "heath", "moor",
    "peak", "cape", "bay", "sound", "strait", "inlet", "bluff", "knoll", "hollow", "reach",
)
SPEAKERS = ("Mina Quill", "Otto Bramble", "Sera Fen", "Pim Ledger")
_BANNED_HOME = "/" + "users/"
_BANNED_VOLUME = "/vol" + "1/"
DENY = re.compile(
    rf"({_BANNED_HOME}|{_BANNED_VOLUME}|/srv/|127\.0\.0\.1|localhost|ha500|gen8|"
    r"typeless|knowledge-hub|obsidian|\bleo\b)",
    re.IGNORECASE,
)


def build_tree() -> dict[str, str]:
    """Return relative path → file text for the whole bank."""

    _assert_tables()
    rng = random.Random(SEED)
    files: dict[str, str] = {}
    questions: list[dict[str, object]] = []
    alias_items: list[dict[str, str]] = []
    for category in CATEGORIES:
        for slot, question_id in enumerate(_select_ids(category)):
            speaker = SPEAKERS[rng.randrange(len(SPEAKERS))]
            question, extra = _one(category, question_id, slot, speaker)
            questions.append(question)
            alias_items.extend(extra["aliases"])
            files.update(extra["files"])
    question_text = "".join(
        json.dumps(question, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        for question in questions
    )
    aliases = {"items": alias_items, "schema": "eval-bank-aliases-v1"}
    manifest = {
        "bank_version": BANK_VERSION,
        "questions_sha256": hashlib.sha256(question_text.encode("utf-8")).hexdigest(),
        "schema": "eval-bank-v1",
        "seed": SEED,
    }
    files["questions.jsonl"] = question_text
    rendered_aliases = json.dumps(aliases, ensure_ascii=False, indent=2, sort_keys=True)
    rendered_manifest = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True)
    files["aliases.json"] = rendered_aliases + "\n"
    files["manifest.json"] = rendered_manifest + "\n"
    blob = "\n".join(files.values())
    if DENY.search(blob):
        raise RuntimeError("private_marker")
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write or check public-synthetic-v1")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    tree = build_tree()
    if args.check:
        return _check(args.root, tree)
    for relative, text in tree.items():
        path = args.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return 0


def _check(root: Path, tree: dict[str, str]) -> int:
    on_disk = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    if on_disk != set(tree):
        return 1
    for relative, text in tree.items():
        if (root / relative).read_text(encoding="utf-8") != text:
            return 1
    return 0


def _select_ids(category: str) -> list[str]:
    chosen: list[str] = []
    held = 0
    dev = 0
    index = 0
    while held < HELD_OUT_QUOTA or dev < DEV_QUOTA:
        question_id = f"{category}-{index:04d}"
        index += 1
        if index > 20000:
            raise RuntimeError(category)
        bucket = split_of(question_id)
        if bucket == "held-out" and held < HELD_OUT_QUOTA:
            chosen.append(question_id)
            held += 1
        elif bucket == "dev" and dev < DEV_QUOTA:
            chosen.append(question_id)
            dev += 1
    return chosen


def _one(
    category: str,
    question_id: str,
    slot: int,
    speaker: str,
) -> tuple[dict[str, object], dict[str, object]]:
    pattern, alias = PAIRS[slot]
    room = ROOMS[slot]
    wicks = 3 + (slot % 5)
    new_id = f"mem:{question_id}-new"
    old_id = f"mem:{question_id}-old"
    files: dict[str, str] = {}
    aliases: list[dict[str, str]] = []
    gt_old: list[str] = []
    if category == "alias":
        query = f"How many filaments does the {alias} use?"
        fact = f"{pattern} uses {wicks} filaments."
        files[f"vault/{question_id}-new.md"] = _memory(new_id, "current", pattern, fact)
        aliases.append(
            {"alias": alias, "canonical": pattern, "memory_id": new_id, "question_id": question_id}
        )
    elif category == "stale":
        query = f"When does {room} open now?"
        fact = f"{room} opens at dusk."
        files[f"vault/{question_id}-new.md"] = _memory(new_id, "current", f"{room} hours", fact)
        files[f"vault/{question_id}-old.md"] = _memory(
            old_id, "retired", f"{room} hours", f"{room} opens at dawn."
        )
        gt_old = [old_id]
    elif category == "conflict":
        query = f"How many drawers does {room} keep?"
        fact = f"{room} keeps 7 drawers."
        files[f"vault/{question_id}-new.md"] = _memory(new_id, "current", f"{room} drawers", fact)
        files[f"vault/{question_id}-old.md"] = _memory(
            old_id, "disputed", f"{room} drawers", f"{room} keeps 4 drawers."
        )
        gt_old = [old_id]
    elif category == "superseded":
        query = f"Who keeps {room} now?"
        keeper = f"Warden {NEW_WORDS[slot]}"
        fact = f"{keeper} keeps {room}."
        files[f"vault/{question_id}-new.md"] = _memory(new_id, "current", f"{room} keeper", fact)
        files[f"vault/{question_id}-old.md"] = _memory(
            old_id,
            "superseded",
            f"{room} keeper",
            f"Archivist {OLD_WORDS[slot]} keeps {room}.",
        )
        gt_old = [old_id]
    else:
        query = f"How many filaments does {pattern} use?"
        fact = f"{pattern} uses {wicks} filaments."
        files[f"vault/{question_id}-new.md"] = _memory(new_id, "current", pattern, fact)
    gt_notes: list[str] = []
    gt_conversations: list[str] = []
    if slot % 2 == 0:
        note_id = f"kh:catalog/{question_id}.md#Current"
        files[f"notes/catalog/{question_id}.md"] = f"# Current\n{fact}\n"
        gt_notes.append(note_id)
    if slot % 3 == 0:
        conv_id = f"conv:paper-lantern:sess-{question_id}@0"
        record = {"id": conv_id, "offset": 0, "speaker": speaker, "text": fact}
        line = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        files[f"conversations/sess-{question_id}.jsonl"] = line + "\n"
        gt_conversations.append(conv_id)
    question = {
        "category": category,
        "gt_conversations": gt_conversations,
        "gt_memory": [new_id],
        "gt_notes": gt_notes,
        "gt_old": gt_old,
        "id": question_id,
        "intent": INTENTS[category],
        "query": query,
        "tags": [category, "public-synthetic"],
    }
    return question, {"aliases": aliases, "files": files}


def _memory(memory_id: str, status: str, title: str, body: str) -> str:
    return f"---\nid: {memory_id}\nstatus: {status}\n---\n# {title}\n{body}\n"


def _assert_tables() -> None:
    if not (len(PAIRS) == len(ROOMS) == len(OLD_WORDS) == len(NEW_WORDS) == 30):
        raise RuntimeError("table_length")
    for canonical, alias in PAIRS:
        overlap = {token.casefold() for token in canonical.split()} & {
            token.casefold() for token in alias.split()
        }
        if overlap:
            raise RuntimeError("alias_overlap")


if __name__ == "__main__":
    raise SystemExit(main())
