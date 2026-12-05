"""Fail the generated derive bank if it contains anything private.

The scan covers every generated file: the bank (manifest, questions,
aliases, vault documents) and the side tables (facts, chains, gold).  A hit
on any forbidden pattern exits non-zero.

Forbidden: real home paths, NAS volume paths, loopback and private IP
literals, the two local host names, the knowledge-base product names and
the repository owner's name.

Run:  python -m eval.risk_matrix.derive.check [--root DIR]
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

DEFAULT_ROOT = Path(__file__).resolve().parent
BANK_DIRNAME = "bank-v1"
SIDE_TABLES = ("facts.jsonl", "chains.jsonl", "gold.jsonl")

FORBIDDEN: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("home_path", re.compile(r"/users/", re.IGNORECASE)),
    ("home_user", re.compile(r"/home/[a-z]", re.IGNORECASE)),
    ("volume_prefix", re.compile(r"/vol1/")),
    ("srv_path", re.compile(r"/srv/")),
    ("volumes", re.compile(r"/volumes", re.IGNORECASE)),
    ("loopback", re.compile(r"127\.0\.0\.1|localhost", re.IGNORECASE)),
    ("private_10", re.compile(r"(?<!\d)10\.\d{1,3}\.\d{1,3}\.\d{1,3}")),
    ("private_192", re.compile(r"192\.168\.\d{1,3}\.\d{1,3}")),
    ("private_172", re.compile(r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}")),
    ("hostname", re.compile(r"ha500|gen8", re.IGNORECASE)),
    ("product", re.compile(r"typeless|knowledge-hub|obsidian|qmd|memfw", re.IGNORECASE)),
    ("owner_name", re.compile(r"\bleo\b", re.IGNORECASE)),
)


def _files(root: Path) -> list[Path]:
    """Every generated file under the root, in a stable order."""
    paths: list[Path] = []
    bank = root / BANK_DIRNAME
    if bank.is_dir():
        paths.extend(path for path in sorted(bank.rglob("*")) if path.is_file())
    for name in SIDE_TABLES:
        path = root / name
        if path.is_file():
            paths.append(path)
    return paths


def scan_text(text: str) -> list[dict[str, Any]]:
    """Return one finding per forbidden pattern hit."""
    findings: list[dict[str, Any]] = []
    for label, pattern in FORBIDDEN:
        for match in pattern.finditer(text):
            findings.append({"pattern": label, "match": match.group(0)})
    return findings


def scan_root(root: Path) -> list[dict[str, Any]]:
    """Scan every generated file under the root."""
    findings: list[dict[str, Any]] = []
    for path in _files(root):
        text = path.read_text(encoding="utf-8", errors="replace")
        for finding in scan_text(text):
            findings.append({"file": path.relative_to(root).as_posix(), **finding})
    return findings


def main(argv: list[str] | None = None) -> int:
    """Scan the generated files and exit non-zero on any hit."""
    parser = argparse.ArgumentParser(description="Scan the derive bank for private markers.")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="directory with the bank")
    args = parser.parse_args(argv)
    root: Path = args.root
    findings = scan_root(root)
    print(
        json.dumps(
            {
                "ok": not findings,
                "root": str(root),
                "files": len(_files(root)),
                "findings": findings,
            },
            sort_keys=True,
        )
    )
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
