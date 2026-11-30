"""Load a public eval bank from a directory."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eval.banks.schema import CATEGORIES, validate_question
from eval.banks.split import split_of

PUBLISHED_PER_CATEGORY = 30
PUBLISHED_HELD_OUT = 9


@dataclass(frozen=True)
class Bank:
    manifest: dict[str, Any]
    questions: list[dict[str, Any]]
    aliases: dict[str, Any]
    root: Path


def load_bank(root: str | Path) -> Bank:
    """Read ``manifest.json``, ``questions.jsonl`` and ``aliases.json``."""

    bank_root = Path(root)
    manifest = json.loads((bank_root / "manifest.json").read_text(encoding="utf-8"))
    raw = (bank_root / "questions.jsonl").read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest["questions_sha256"]:
        raise ValueError("questions_sha256")
    questions: list[dict[str, Any]] = []
    for line in raw.decode("utf-8").splitlines():
        if not line:
            raise ValueError("blank_line")
        question = json.loads(line)
        validate_question(question)
        questions.append(question)
    aliases = json.loads((bank_root / "aliases.json").read_text(encoding="utf-8"))
    _check_aliases(questions, aliases)
    if manifest.get("bank_version") == "public-synthetic-v1":
        _check_published_balance(questions)
    return Bank(manifest=manifest, questions=questions, aliases=aliases, root=bank_root)


def _check_aliases(questions: list[dict[str, Any]], aliases: dict[str, Any]) -> None:
    items = {item["question_id"]: item for item in aliases["items"]}
    for question in questions:
        if question["category"] != "alias":
            continue
        item = items[question["id"]]
        if item["alias"].casefold() not in question["query"].casefold():
            raise ValueError("alias_missing")
        for token in item["canonical"].split():
            if token.casefold() in question["query"].casefold():
                raise ValueError("alias_leaks_canonical")
        if item["memory_id"] not in question["gt_memory"]:
            raise ValueError("alias_memory")


def _check_published_balance(questions: list[dict[str, Any]]) -> None:
    for category in CATEGORIES:
        rows = [question for question in questions if question["category"] == category]
        if len(rows) != PUBLISHED_PER_CATEGORY:
            raise ValueError("category_count")
        held = sum(1 for question in rows if split_of(question["id"]) == "held-out")
        if held != PUBLISHED_HELD_OUT:
            raise ValueError("held_out_count")


__all__ = ["Bank", "load_bank"]
