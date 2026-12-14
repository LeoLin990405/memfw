"""Completeness checks for the generated derive bank."""

from __future__ import annotations

import json
from pathlib import Path

BANK_DIRNAME = "bank-v1"
SIDE_TABLES = ("facts.jsonl", "chains.jsonl", "gold.jsonl")
BANK_FILES = ("manifest.json", "questions.jsonl", "aliases.json")
FIXED_FILES = tuple(f"{BANK_DIRNAME}/{name}" for name in BANK_FILES) + SIDE_TABLES[:2]
CODE_FILES = frozenset({"_inputs.py", "check.py", "generate.py", "gold.py", "score.py"})


def is_data_file(path: Path, root: Path) -> bool:
    relative = path.relative_to(root)
    source_root = root.resolve() == Path(__file__).resolve().parent
    source_cache = (
        source_root
        and len(relative.parts) > 1
        and relative.parts[0] == "__pycache__"
    )
    if source_root:
        if relative.as_posix() in CODE_FILES or relative.as_posix() == "arms/kernel-or-tokens.json":
            return False
    return path.is_file() and not source_cache


def _json_rows(path: Path) -> list[dict[str, object]]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("row_not_object")
            rows.append(row)
    return rows


def validate_chain_file(path: Path, seed_ids: list[object]) -> list[str]:
    problems: list[str] = []
    try:
        chains = _json_rows(path)
        chain_ids = [row.get("id") for row in chains]
        if len(chain_ids) != len(set(chain_ids)) or set(chain_ids) != set(seed_ids):
            problems.append("invalid_input:chain_ids")
        for row in chains:
            chain_len = row.get("chain_len")
            evidence = row.get("evidence")
            if (
                type(chain_len) is not int
                or chain_len not in {1, 2, 3}
                or not isinstance(evidence, list)
                or len(evidence) != chain_len
                or not all(isinstance(item, str) and item for item in evidence)
                or not isinstance(row.get("answer"), str)
                or not row["answer"]
                or not isinstance(row.get("rule"), str)
                or not isinstance(row.get("relation_path"), list)
            ):
                problems.append("invalid_input:chain_metadata")
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError, OSError):
        problems.append("invalid_input:chain_metadata")
    return problems


def fact_seed_ids(root: Path) -> list[object]:
    facts = _json_rows(root / "facts.jsonl")
    return [row.get("id") for row in facts if row.get("kind") == "seed"]


def validate_root(
    root: Path,
    *,
    require_gold: bool,
    ignore_gold: bool = False,
    facts_only: bool = False,
) -> list[str]:
    """Return missing, empty, malformed, or unexpected input problems."""
    if not root.is_dir():
        return ["missing_input:root"]
    actual = {
        path.relative_to(root).as_posix() for path in root.rglob("*") if is_data_file(path, root)
    }
    if ignore_gold:
        actual.discard("gold.jsonl")
    if facts_only:
        actual.intersection_update({"facts.jsonl"})
    required = {"facts.jsonl"} if facts_only else set(FIXED_FILES)
    if require_gold:
        required.add("gold.jsonl")
    expected = set(required)
    if "gold.jsonl" in actual:
        expected.add("gold.jsonl")

    problems: list[str] = []
    for name in sorted(required - actual):
        problems.append(f"missing_input:{name}")
    for name in sorted(actual):
        path = root / name
        try:
            text = path.read_text(encoding="utf-8")
            if path.stat().st_size == 0 or not text.strip():
                problems.append(f"empty_input:{name}")
            if path.suffix == ".json":
                json.loads(text)
            elif path.suffix == ".jsonl":
                rows = _json_rows(path)
                if facts_only and not any(row.get("kind") == "edge" for row in rows):
                    problems.append("empty_input:facts_relations")
                if facts_only and not any(row.get("kind") == "seed" for row in rows):
                    problems.append("empty_input:facts_relations")
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            problems.append(f"invalid_input:{name}")

    facts_path = root / "facts.jsonl"
    if not facts_only and facts_path.is_file() and facts_path.stat().st_size:
        try:
            facts = _json_rows(facts_path)
            edges = [row for row in facts if row.get("kind") == "edge"]
            seeds = [row for row in facts if row.get("kind") == "seed"]
            documents = set()
            for row in edges:
                mem = row.get("mem")
                if not isinstance(mem, str) or not mem:
                    problems.append("invalid_input:fact_mem")
                    continue
                documents.add(f"{BANK_DIRNAME}/vault/{mem.removeprefix('mem:')}.md")
            expected.update(documents)
            if not edges or not seeds:
                problems.append("empty_input:facts_relations")
            seed_ids = [row.get("id") for row in seeds]
            chains_path = root / "chains.jsonl"
            if chains_path.is_file() and chains_path.stat().st_size:
                problems.extend(validate_chain_file(chains_path, seed_ids))
            actual_documents = {
                name for name in actual if name.startswith(f"{BANK_DIRNAME}/vault/")
            }
            for name in sorted(documents - actual_documents):
                problems.append(f"missing_input:{name}")
            for name in sorted(actual_documents - documents):
                problems.append(f"unexpected_input:{name}")
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            pass

    for name in sorted(actual - expected):
        problems.append(f"unexpected_input:{name}")
    return problems
