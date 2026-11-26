"""Shared helpers for the eval-tool 0.8.0 acceptance suites.

Written by the tester from the contracts only (eval-bank-v1.md §2-§5,
eval-tool-v1.md §7-§8).  No implementation code was read to write it.

* Every bank built here is fabricated: made-up topics, made-up people,
  no real host, path or note title.
* Nothing in this module imports ``eval`` or ``memfw`` at import time, so a
  ref that does not ship the eval tool yields *failed* tests (via
  :func:`require`), never collection errors.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import subprocess
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import pytest

# tests/acceptance/eval_tool_080/_synthbank.py -> repo root
REPO = Path(__file__).resolve().parents[3]

SPLIT_SALT = "eval-bank-v1:"
SPLIT_THRESHOLD = 0x4CCCCCCC

INTENT = {
    "alias": "alias",
    "stale": "staleness",
    "conflict": "conflict",
    "superseded": "supersede",
    "ordinary": "lookup",
}

PROXY_VARS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
)


# --------------------------------------------------------------------------
# import guard
# --------------------------------------------------------------------------

def require(module: str) -> Any:
    """Import *module* or fail the calling test (never a collection error)."""
    try:
        return importlib.import_module(module)
    except Exception as exc:  # noqa: BLE001 - any import problem is a failure
        pytest.fail(f"module {module!r} is not importable on this ref: {type(exc).__name__}: {exc}")


def require_attr(module: str, name: str) -> Any:
    mod = require(module)
    if not hasattr(mod, name):
        pytest.fail(f"{module}.{name} does not exist on this ref")
    return getattr(mod, name)


# --------------------------------------------------------------------------
# split (eval-bank-v1 §4) -- recomputed here, not imported
# --------------------------------------------------------------------------

def split_of(question_id: str) -> str:
    digest = hashlib.sha256((SPLIT_SALT + question_id).encode("utf-8")).hexdigest()
    return "held-out" if int(digest[:8], 16) < SPLIT_THRESHOLD else "dev"


def pick_ids(prefix: str, n: int, split: str, *, start: int = 1) -> list[str]:
    """First *n* ids ``<prefix>-NNNN`` (from *start*) that fall in *split*."""
    out: list[str] = []
    i = start
    while len(out) < n:
        qid = f"{prefix}-{i:04d}"
        if split_of(qid) == split:
            out.append(qid)
        i += 1
        if i > 9999:
            raise RuntimeError("ran out of ids")
    return out


# --------------------------------------------------------------------------
# bank writer (eval-bank-v1 §2, §3, §5)
# --------------------------------------------------------------------------

def question(
    qid: str,
    category: str,
    query: str,
    *,
    gt_memory: Sequence[str] = (),
    gt_notes: Sequence[str] = (),
    gt_conversations: Sequence[str] = (),
    gt_old: Sequence[str] = (),
    tags: Sequence[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": qid,
        "category": category,
        "query": query,
        "intent": INTENT[category],
        "gt_memory": list(gt_memory),
        "gt_notes": list(gt_notes),
        "gt_conversations": list(gt_conversations),
        "gt_old": list(gt_old),
        "tags": list(tags) if tags is not None else [category],
    }


def write_bank(
    root: Path,
    questions: Iterable[dict[str, Any]],
    *,
    memories: dict[str, str] | None = None,
    notes: dict[str, tuple[str, str]] | None = None,
    conversations: dict[str, str] | None = None,
    aliases: Sequence[dict[str, str]] = (),
    bank_version: str = "accept-synthetic-080",
) -> Path:
    """Write an eval-bank-v1 directory and return *root*.

    * ``memories``: ``{"mem:<slug>": body}`` -> ``vault/<slug>.md``
    * ``notes``: ``{"kh:catalog/<slug>.md#<Heading>": (heading, body)}``
    * ``conversations``: ``{"conv:paper-lantern:<session>@<offset>": text}``
    """
    root = Path(root)
    (root / "vault").mkdir(parents=True, exist_ok=True)
    (root / "notes" / "catalog").mkdir(parents=True, exist_ok=True)
    (root / "conversations").mkdir(parents=True, exist_ok=True)

    lines = [json.dumps(q, ensure_ascii=False, sort_keys=True) for q in questions]
    raw = ("\n".join(lines) + "\n").encode("utf-8")
    (root / "questions.jsonl").write_bytes(raw)
    manifest = {
        "schema": "eval-bank-v1",
        "bank_version": bank_version,
        "seed": 8008,
        "questions_sha256": hashlib.sha256(raw).hexdigest(),
    }
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (root / "aliases.json").write_text(
        json.dumps({"schema": "eval-bank-aliases-v1", "items": list(aliases)}, indent=2) + "\n",
        encoding="utf-8",
    )

    for mid, body in (memories or {}).items():
        slug = mid.split(":", 1)[1]
        (root / "vault" / f"{slug}.md").write_text(
            f"---\nid: {mid}\ntitle: {slug.replace('-', ' ')}\n---\n\n{body}\n", encoding="utf-8"
        )
    by_file: dict[str, list[tuple[str, str]]] = {}
    for nid, (heading, body) in (notes or {}).items():
        path = nid.split(":", 1)[1].split("#", 1)[0]  # catalog/<slug>.md
        by_file.setdefault(path, []).append((heading, body))
    for path, sections in by_file.items():
        text = "\n".join(f"# {h}\n\n{b}\n" for h, b in sections)
        (root / "notes" / path).write_text(text, encoding="utf-8")
    by_session: dict[str, list[dict[str, Any]]] = {}
    for cid, text in (conversations or {}).items():
        session = cid.split(":", 2)[2].split("@", 1)[0]
        by_session.setdefault(session, []).append(
            {"id": cid, "role": "user", "text": text, "content": text}
        )
    for session, rows in by_session.items():
        (root / "conversations" / f"{session}.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
        )
    return root


def default_bank(root: Path, *, per_category: int = 2, held_out: int = 1) -> dict[str, Any]:
    """A tiny fabricated bank: ``per_category`` dev + ``held_out`` held-out
    questions in each of the five categories.  Every question has a memory
    gold; even-numbered questions also have a note gold; questions numbered
    1, 4, 7, ... and 6, 12 also have a conversation gold.

    Returns ``{"root", "questions", "dev_ids", "held_out_ids", "aliases"}``.
    """
    topics = [
        ("copper kettle", "brews amber tea on the north balcony"),
        ("violet harbor", "keeps the ferry timetable for lantern crossings"),
        ("granite owl", "guards the archive of folded maps"),
        ("saffron loom", "weaves the river banners each spring"),
        ("quartz meadow", "hosts the slow bicycle picnic"),
        ("cobalt lantern", "lights the pier during fog drills"),
        ("maple compass", "points the hikers toward the ridge cabin"),
        ("ember garden", "grows pepper vines beside the kiln"),
        ("tidal abacus", "counts the shells for the market stall"),
        ("velvet anchor", "moors the reading barge at dusk"),
        ("hollow drum", "signals the noon bread delivery"),
        ("silver thicket", "shelters the fox survey crew"),
        ("paper comet", "carries messages between the twin towers"),
        ("marble kite", "flies over the salt flats festival"),
        ("indigo ferry", "crosses the canal with crates of pears"),
    ]
    questions: list[dict[str, Any]] = []
    memories: dict[str, str] = {}
    notes: dict[str, tuple[str, str]] = {}
    convs: dict[str, str] = {}
    aliases: list[dict[str, str]] = []
    dev_ids: list[str] = []
    ho_ids: list[str] = []
    t = 0
    seq = 0
    for cat in INTENT:
        prefix = {"alias": "alias", "stale": "stale", "conflict": "conflict",
                  "superseded": "superseded", "ordinary": "ordinary"}[cat]
        ids = [(q, "dev") for q in pick_ids(prefix, per_category, "dev")]
        ids += [(q, "held-out") for q in pick_ids(prefix, held_out, "held-out")]
        for qid, split in ids:
            name, fact = topics[t % len(topics)]
            t += 1
            seq += 1
            slug = name.replace(" ", "-")
            cur = f"mem:{slug}-now-{seq}"
            memories[cur] = f"The {name} {fact}. Current record {seq}."
            gt_old: list[str] = []
            if cat in ("stale", "conflict", "superseded"):
                old = f"mem:{slug}-old-{seq}"
                memories[old] = f"Formerly the {name} stored winter blankets. Old record {seq}."
                gt_old = [old]
            gt_notes: list[str] = []
            if seq % 2 == 0:
                nid = f"kh:catalog/{slug}-{seq}.md#{name.title()} Guide"
                notes[nid] = (f"{name.title()} Guide", f"The {name} {fact}.")
                gt_notes = [nid]
            gt_conv: list[str] = []
            if seq % 3 == 1 or seq % 6 == 0:
                cid = f"conv:paper-lantern:sess-{seq}@0"
                convs[cid] = f"Someone said the {name} {fact}."
                gt_conv = [cid]
            if cat == "alias":
                alias_phrase = f"zephyr token {seq}"
                query = f"What does the {alias_phrase} do"
                aliases.append({"question_id": qid, "alias": alias_phrase,
                                "canonical": name, "memory_id": cur})
            else:
                query = f"What does the {name} do now?"
            questions.append(question(qid, cat, query, gt_memory=[cur], gt_notes=gt_notes,
                                      gt_conversations=gt_conv, gt_old=gt_old))
            (dev_ids if split == "dev" else ho_ids).append(qid)
    # one distractor memory that matches no question
    memories["mem:unrelated-sundial"] = "A sundial in the courtyard is painted green."
    write_bank(
        root, questions, memories=memories, notes=notes, conversations=convs, aliases=aliases
    )
    return {"root": Path(root), "questions": questions, "dev_ids": dev_ids,
            "held_out_ids": ho_ids, "aliases": aliases}


# --------------------------------------------------------------------------
# CLI runner
# --------------------------------------------------------------------------

def clean_env(home: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in PROXY_VARS and not k.startswith("MEMFW_")
    }
    env["HOME"] = str(home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return env


def run_module(
    module: str,
    args: Sequence[str],
    *,
    home: Path,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
    timeout: float = 300,
) -> subprocess.CompletedProcess:
    """Run ``python -m <module> <args>`` from the repo root with a clean env."""
    return subprocess.run(
        [sys.executable, "-m", module, *args],
        cwd=str(cwd or REPO),
        env=clean_env(home, extra_env),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def write_arms(path: Path, arms: Sequence[dict[str, Any]]) -> Path:
    path.write_text(json.dumps(list(arms), indent=2) + "\n", encoding="utf-8")
    return path


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def file_bytes(out: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(Path(out).iterdir()) if p.is_file()}


def strip_timing(obj: Any) -> Any:
    """Drop every ``timing``/``timing_ms`` subtree (eval-tool-v1 §5: timing may differ)."""
    if isinstance(obj, dict):
        return {k: strip_timing(v) for k, v in obj.items() if not k.startswith("timing")}
    if isinstance(obj, list):
        return [strip_timing(v) for v in obj]
    return obj


# --------------------------------------------------------------------------
# the previous tool version (for "default unchanged" comparisons)
# --------------------------------------------------------------------------

# grok/eval-ablation tip: the common parent of all four 0.8.0 eval-tool
# features (query_shape, by-source, tuning, rerank).  It is the "previous
# tool version" the specs compare against.
PREVIOUS_TOOL = "332b735b9d2fc113a16b49cfb008155278f9a13d"


def export_ref(ref: str, dest: Path) -> Path:
    """``git archive`` *ref* of this repository into *dest* (no worktree)."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    archive = subprocess.run(
        ["git", "-C", str(REPO), "archive", "--format=tar", ref],
        capture_output=True, timeout=120,
    )
    if archive.returncode != 0:
        pytest.fail(f"git archive {ref} failed: {archive.stderr.decode(errors='replace')[-300:]}")
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout, check=True, timeout=120)
    return dest


def run_module_at(
    tree: Path,
    module: str,
    args: Sequence[str],
    *,
    home: Path,
    extra_env: dict[str, str] | None = None,
    timeout: float = 300,
) -> subprocess.CompletedProcess:
    """Run ``python -m <module>`` against the source tree *tree* (exported ref)."""
    tree = Path(tree)
    paths = [str(tree), str(tree / "src")]
    for pkg in (
        sorted((tree / "packages").glob("*/src"))
        + sorted((tree / "packages" / "adapters").glob("*/src"))
    ):
        paths.append(str(pkg))
    env = clean_env(home, extra_env)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    return subprocess.run(
        [sys.executable, "-m", module, *args],
        cwd=str(tree),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def run_python_at(
    tree: Path, code: str, *, home: Path, timeout: float = 300
) -> subprocess.CompletedProcess:
    """Run a snippet with ``python -c`` against the source tree *tree*."""
    tree = Path(tree)
    paths = [str(tree), str(tree / "src")]
    for pkg in (
        sorted((tree / "packages").glob("*/src"))
        + sorted((tree / "packages" / "adapters").glob("*/src"))
    ):
        paths.append(str(pkg))
    env = clean_env(home)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(tree),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
