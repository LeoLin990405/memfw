"""Derive the answer and the evidence chain of every question with SQL.

Only the standard library ``sqlite3`` is used.  The input is
``facts.jsonl``: one row per relation edge plus one seed row per
question.  The answer entity and the evidence documents are derived by
joining the edge table along the relation path of the question's chain
length; they are never read back from the generator's bookkeeping.

Relation paths, one row per chain length and step:

======  =====  ================  ==========
chain   step   relation         direction
======  =====  ================  ==========
1       1      reports_to       fwd
2       1      owns             rev
2       2      reports_to       fwd
3       1      owns             fwd
3       2      project_site     fwd
3       3      site_region      fwd
======  =====  ================  ==========

Run:  python -m eval.risk_matrix.derive.gold [--root DIR] [--check]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
from typing import Any

from eval.risk_matrix.derive._inputs import validate_root

DEFAULT_ROOT = Path(__file__).resolve().parent
BANK_DIRNAME = "bank-v1"
FACTS_NAME = "facts.jsonl"
GOLD_NAME = "gold.jsonl"

CHAIN_PATH = (
    (1, 1, "reports_to", "fwd"),
    (2, 1, "owns", "rev"),
    (2, 2, "reports_to", "fwd"),
    (3, 1, "owns", "fwd"),
    (3, 2, "project_site", "fwd"),
    (3, 3, "site_region", "fwd"),
)
RULES = {
    1: "reports_to(start)",
    2: "reports_to(owns_inverse(start))",
    3: "site_region(project_site(owns(start)))",
}

SCHEMA = """
CREATE TABLE facts (
    kind TEXT NOT NULL,
    rel TEXT,
    subject TEXT,
    "object" TEXT,
    mem TEXT,
    question_id TEXT,
    chain_len INTEGER,
    start_entity TEXT
);
CREATE INDEX facts_edge ON facts (kind, rel);
CREATE INDEX facts_seed ON facts (kind, question_id);
"""

WALK_SQL = """
WITH RECURSIVE
chain_path(chain_len, step, rel, direction) AS (
    VALUES (1, 1, 'reports_to', 'fwd'),
           (2, 1, 'owns', 'rev'),
           (2, 2, 'reports_to', 'fwd'),
           (3, 1, 'owns', 'fwd'),
           (3, 2, 'project_site', 'fwd'),
           (3, 3, 'site_region', 'fwd')
),
walk(question_id, chain_len, step, node, mem) AS (
    SELECT s.question_id, s.chain_len, 1,
           CASE cp.direction WHEN 'fwd' THEN e."object" ELSE e.subject END,
           e.mem
      FROM facts s
      JOIN chain_path cp ON cp.chain_len = s.chain_len AND cp.step = 1
      JOIN facts e ON e.kind = 'edge' AND e.rel = cp.rel
           AND ((cp.direction = 'fwd' AND e.subject = s.start_entity)
             OR (cp.direction = 'rev' AND e."object" = s.start_entity))
     WHERE s.kind = 'seed'
    UNION ALL
    SELECT w.question_id, w.chain_len, w.step + 1,
           CASE cp.direction WHEN 'fwd' THEN e."object" ELSE e.subject END,
           e.mem
      FROM walk w
      JOIN chain_path cp ON cp.chain_len = w.chain_len AND cp.step = w.step + 1
      JOIN facts e ON e.kind = 'edge' AND e.rel = cp.rel
           AND ((cp.direction = 'fwd' AND e.subject = w.node)
             OR (cp.direction = 'rev' AND e."object" = w.node))
)
"""


def _load_facts(connection: sqlite3.Connection, path: Path) -> int:
    """Load the relation table into the in-memory database."""
    rows: list[tuple[Any, ...]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        row = json.loads(line)
        if row["kind"] == "edge":
            rows.append(
                ("edge", row["rel"], row["subject"], row["object"], row["mem"], None, None, None)
            )
        else:
            rows.append(
                (
                    "seed",
                    None,
                    None,
                    None,
                    None,
                    row["id"],
                    row["chain_len"],
                    row["start"],
                )
            )
    insert = (
        'INSERT INTO facts (kind, rel, subject, "object", mem, question_id, chain_len,'
        " start_entity) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
    )
    connection.executemany(insert, rows)
    connection.commit()
    return len(rows)


def derive(connection: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Derive one answer entity and one evidence chain per question."""
    gold: dict[str, dict[str, Any]] = {}
    cursor = connection.execute(
        f"{WALK_SQL} SELECT question_id, step, node, mem FROM walk ORDER BY question_id, step"
    )
    chains: dict[str, list[tuple[int, str, str]]] = {}
    chain_len: dict[str, int] = {}
    for question_id, step, node, mem in cursor.fetchall():
        chains.setdefault(question_id, []).append((step, node, mem))
    for question_id, chain in chains.items():
        steps = [step for step, _node, _mem in chain]
        answers = {node for step, node, _mem in chain if step == max(steps)}
        last_mem = next(mem for step, _node, mem in chain if step == max(steps))
        gold[question_id] = {
            "id": question_id,
            "chain_len": max(steps),
            "answer": sorted(answers)[0] if len(answers) == 1 else "",
            "answer_count": len(answers),
            "answer_mem": last_mem,
            "evidence": [mem for _step, _node, mem in chain],
            "rule": RULES[max(steps)],
        }
    for question_id, expected in connection.execute(
        "SELECT question_id, chain_len FROM facts WHERE kind = 'seed' ORDER BY question_id"
    ).fetchall():
        chain_len[question_id] = expected
    for question_id, expected in chain_len.items():
        record = gold.get(question_id)
        if record is None:
            raise ValueError(f"no_path:{question_id}")
        if record["chain_len"] != expected:
            raise ValueError(f"chain_len_mismatch:{question_id}")
        if len(record["evidence"]) != expected:
            raise ValueError(f"ambiguous_path:{question_id}")
        if record["answer_count"] != 1:
            raise ValueError(f"multiple_answers:{question_id}")
    return gold


def _read_bank_questions(bank: Path) -> dict[str, list[str]]:
    questions: dict[str, list[str]] = {}
    for line in (bank / "questions.jsonl").read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        row = json.loads(line)
        questions[row["id"]] = list(row["gt_memory"])
    return questions


def _gold_bytes(gold: dict[str, dict[str, Any]]) -> bytes:
    lines = []
    for question_id in sorted(gold):
        record = dict(gold[question_id])
        record.pop("answer_count", None)
        lines.append(json.dumps(record, sort_keys=True, ensure_ascii=False))
    return ("\n".join(lines) + "\n").encode("utf-8")


def _write_gold(path: Path, gold: dict[str, dict[str, Any]]) -> None:
    path.write_bytes(_gold_bytes(gold))


def _check(root: Path, gold: dict[str, dict[str, Any]]) -> int:
    """Compare SQL gold with both the bank questions and the committed gold."""
    problems: list[str] = []
    bank = root / BANK_DIRNAME
    questions = _read_bank_questions(bank)
    committed = root / GOLD_NAME
    if not committed.is_file():
        problems.append("missing_committed_gold")
    elif committed.read_bytes() != _gold_bytes(gold):
        problems.append("committed_gold_mismatch")
    for question_id, gt_memory in sorted(questions.items()):
        record = gold.get(question_id)
        if record is None:
            problems.append(f"missing_gold:{question_id}")
            continue
        if record["answer_count"] != 1:
            problems.append(f"multiple_answers:{question_id}")
        if [record["answer_mem"]] != gt_memory:
            problems.append(f"gold_mismatch:{question_id}")
    for question_id in sorted(gold):
        if question_id not in questions:
            problems.append(f"unknown_question:{question_id}")
    print(
        json.dumps(
            {"ok": not problems, "problems": problems, "questions": len(questions)},
            sort_keys=True,
        )
    )
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    """Build gold.jsonl from facts.jsonl, or check the bank against it."""
    parser = argparse.ArgumentParser(description="Derive the derive gold with SQL.")
    parser.add_argument(
        "--root", type=Path, default=DEFAULT_ROOT, help="directory with facts.jsonl"
    )
    parser.add_argument("--check", action="store_true", help="verify the bank against the SQL gold")
    args = parser.parse_args(argv)
    root: Path = args.root
    problems = validate_root(
        root,
        require_gold=args.check,
        ignore_gold=not args.check,
        facts_only=not args.check,
    )
    if problems:
        raise ValueError(";".join(problems))
    connection = sqlite3.connect(":memory:")
    connection.executescript(SCHEMA)
    rows = _load_facts(connection, root / FACTS_NAME)
    gold = derive(connection)
    if args.check:
        return _check(root, gold)
    _write_gold(root / GOLD_NAME, gold)
    print(
        json.dumps(
            {
                "root": str(root),
                "fact_rows": rows,
                "questions": len(gold),
                "gold": str(root / GOLD_NAME),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
