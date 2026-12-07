"""Slice A round 7 regressions. Each one fails on cd1839e2 before the product fix.

R1: a ``mem:`` citation older than the 600-turn handoff tail still withholds
the quoted private body. R2: default FTS search under a full local clearance
returns malformed privacy rows, and a projection skip of only ``unknown``
does not withhold those rows. R3: QMD=0 ``--skip-privacy local-private``
withholds an unknown level string. R4: a refusal does not echo a deleted
memory's suggestion title. C2: a missing newest history object is not
replaced by an older public copy.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

import memfw.projection as projection
from memfw.cli import app
from memfw.core.repository import Repository
from memfw.history.conversations import ConversationStore
from memfw.history.sources.base import StoreRoot
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from tests.handoff_fixtures import ListReader, record
from tests.test_sliceA_r6_fleet import (
    PUBLIC_TITLE,
    _assert_absent,
    _call,
    _plant_index,
    _stub_search,
    _write_private_then_delete,
)
from tests.test_sliceA_r6_projection import (
    HIDDEN,
    LOCAL_BODY,
    NONE_BODY,
    NOW,
    PUBLIC_BODY,
    SHARED_BODY,
    _add,
    _configure,
    _meta,
    _prepare,
    _rewrite,
    _tree_text,
    _vault,
)

RUNNER = CliRunner()
PRIV_BODY = " ".join(f"pv{index:02d}secretword" for index in range(40))


def _handoff_turns(total: int) -> list:
    fillers = total - 4
    turns = [
        record("grok", "long", 0, "user", "start the privacy task"),
        record("grok", "long", 1, "assistant", "the source is mem:m-priv"),
    ]
    for index in range(fillers):
        role = "user" if index % 2 == 0 else "assistant"
        turns.append(record("grok", "long", 2 + index, role, f"filler {index} question"))
    quote_at = 2 + fillers
    turns.append(record("grok", "long", quote_at, "user", "quoted: " + PRIV_BODY))
    turns.append(
        record("grok", "long", quote_at + 1, "assistant", "ok, also see mem:m-pub")
    )
    assert len(turns) == total
    return turns


@pytest.mark.parametrize("total", [594, 604])
def test_handoff_withholds_a_body_cited_outside_the_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, total: int
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Private", PRIV_BODY, memory_id="m-priv", privacy="local-private")
    repository.add(
        "Public", "public synthetic body for the tail probe", memory_id="m-pub", privacy="public"
    )
    db = tmp_path / "conversations.sqlite"
    store = ConversationStore(db)
    root = tmp_path / "roots"
    root.mkdir()
    store.ingest(ListReader("grok", {"long": _handoff_turns(total)}), [StoreRoot(root, "worker")])
    result = RUNNER.invoke(
        app,
        [
            "handoff",
            "grok",
            "long",
            "--root",
            str(repository.root),
            "--store",
            str(db),
            "--format",
            "json",
            "--no-git",
            "--no-save",
            "--recent",
            "2",
        ],
        env={
            **os.environ,
            "HOME": str(tmp_path / "home"),
            "MEMFW_MCP_CLEARANCE": "public,shared",
        },
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    pack = json.loads(result.stdout)
    leaked = [
        PRIV_BODY[index : index + 16]
        for index in range(len(PRIV_BODY) - 15)
        if PRIV_BODY[index : index + 16] in result.stdout
    ]
    assert not leaked, f"total={total} leaked {leaked[:2]} privacy={pack.get('privacy')}"
    assert pack.get("privacy") != "public" or "m-priv" not in json.dumps(pack.get("memories"))
    ids = [item["id"] for item in pack.get("memories") or []]
    assert "m-priv" not in ids


def test_fts_search_returns_malformed_privacy_under_local_clearance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_FTS", raising=False)
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add(
        "Shown", "synthetic fts shown-marker-r7", memory_id="mem-shown", privacy="public"
    )
    repository.add(
        "Secret", "synthetic fts confidential-r7", memory_id="mem-secret", privacy="public"
    )
    path = repository.root / "memories" / "mem-secret.md"
    secret = path.read_text(encoding="utf-8").replace("privacy: public", "privacy: confidential")
    path.write_text(secret, encoding="utf-8")
    repository.add(
        "Number", "synthetic fts number-marker-r7", memory_id="mem-number", privacy="public"
    )
    path = repository.root / "memories" / "mem-number.md"
    number = path.read_text(encoding="utf-8").replace("privacy: public", "privacy: 1")
    path.write_text(number, encoding="utf-8")
    MemoryIndex(repository.index_path).rebuild(repository)
    result = RUNNER.invoke(
        app,
        ["search", "synthetic", "--root", str(repository.root), "--json", "--mode", "fts"],
        env={
            "HOME": str(tmp_path / "home"),
            "MEMFW_MCP_CLEARANCE": "public,shared,local-private",
            "PATH": os.environ.get("PATH", ""),
        },
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert "mem-shown" in result.stdout
    assert "mem-secret" not in result.stdout
    assert "mem-number" in result.stdout


def _export_skip(
    repository: Repository, meta: Path, out: Path, skip: tuple[str, ...] | None
) -> dict[str, object]:
    policy = projection.ProjectionPolicy()
    if skip is not None:
        data = policy.to_json()
        data["skip_privacy"] = list(skip)
        policy = projection.ProjectionPolicy.from_mapping(data)
    return projection.export_projection(
        repository.root, out, policy=policy, lifecycle_source=meta, now=NOW
    )


@pytest.mark.parametrize("qmd", ["0"])
def test_skip_unknown_keeps_malformed_with_local_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qmd: str
) -> None:
    _prepare(monkeypatch, qmd)
    repository = _vault(tmp_path)
    _configure(repository, unified=True, legacy="public")
    _add(repository, "public.md", PUBLIC_BODY, "public")
    _add(repository, "local.md", LOCAL_BODY, "local-private")
    number = _add(repository, "number.md", HIDDEN["number"])
    _rewrite(repository, number, "privacy: 1")
    missing = _add(repository, "missing.md", HIDDEN["missing"])
    _rewrite(repository, missing, None)
    secret = _add(repository, "confidential.md", HIDDEN["confidential"])
    _rewrite(repository, secret, "privacy: confidential")
    rels = ["public.md", "local.md", "number.md", "missing.md", "confidential.md"]
    meta = _meta(rels, tmp_path / "status" / "memory-meta-index.json")
    result = _export_skip(repository, meta, tmp_path / "out", ("unknown",))
    text = _tree_text(Path(str(result["tree"])))
    assert PUBLIC_BODY in text
    assert LOCAL_BODY in text
    assert HIDDEN["number"] in text
    assert HIDDEN["missing"] in text
    assert HIDDEN["confidential"] not in text


def test_qmd0_skip_local_private_withholds_unknown_string(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare(monkeypatch, "0")
    repository = _vault(tmp_path)
    _configure(repository, unified=True, legacy="public")
    _add(repository, "public.md", PUBLIC_BODY, "public")
    _add(repository, "shared.md", SHARED_BODY, "shared")
    _add(repository, "none.md", NONE_BODY, "public")
    none_id = projection.stable_id("none.md")
    _rewrite(repository, none_id, "privacy: none")
    _add(repository, "local.md", LOCAL_BODY, "local-private")
    for name, line in (
        ("empty", 'privacy: ""'),
        ("number", "privacy: 1"),
        ("confidential", "privacy: confidential"),
    ):
        body = "r7-empty-body" if name == "empty" else HIDDEN[name]
        memory_id = _add(repository, f"{name}.md", body)
        _rewrite(repository, memory_id, line)
    rels = [
        "public.md",
        "shared.md",
        "none.md",
        "local.md",
        "empty.md",
        "number.md",
        "confidential.md",
    ]
    meta = _meta(rels, tmp_path / "status" / "memory-meta-index.json")
    result = _export_skip(repository, meta, tmp_path / "out", ("local-private",))
    text = _tree_text(Path(str(result["tree"])))
    assert PUBLIC_BODY in text
    assert SHARED_BODY in text
    assert NONE_BODY in text
    assert LOCAL_BODY not in text
    assert "r7-empty-body" not in text
    assert HIDDEN["number"] not in text
    assert HIDDEN["confidential"] not in text


def test_qmd0_without_skip_writes_malformed_like_local_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare(monkeypatch, "0")
    repository = _vault(tmp_path)
    _configure(repository, unified=True, legacy="public")
    _add(repository, "local.md", LOCAL_BODY, "local-private")
    number = _add(repository, "number.md", HIDDEN["number"])
    _rewrite(repository, number, "privacy: 1")
    missing = _add(repository, "missing.md", HIDDEN["missing"])
    _rewrite(repository, missing, None)
    secret = _add(repository, "confidential.md", HIDDEN["confidential"])
    _rewrite(repository, secret, "privacy: confidential")
    rels = ["local.md", "number.md", "missing.md", "confidential.md"]
    meta = _meta(rels, tmp_path / "status" / "memory-meta-index.json")
    result = _export_skip(repository, meta, tmp_path / "out", None)
    text = _tree_text(Path(str(result["tree"])))
    assert LOCAL_BODY in text
    assert HIDDEN["number"] in text
    assert HIDDEN["missing"] in text
    assert HIDDEN["confidential"] not in text


def test_refusal_omits_a_deleted_suggestion_title(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    victim = "SYNTH-TOMB-R7-VICTIM-TITLE"
    memory_id = repository.add(victim, "victim body r7", privacy="public").id
    repository.delete(memory_id)
    path = repository.root / "_candidates" / "remember" / "cand.md"
    path.parent.mkdir(parents=True)
    body = "An unrelated synthetic follow-up note about tide tables."
    digest = "sha256:" + hashlib.sha256(body.encode()).hexdigest()
    path.write_text(
        "\n".join(
            [
                "---",
                "title: Follow-up",
                "proposal_id: proposal-r7",
                "source: synthetic",
                f"content_hash: {digest}",
                "related:",
                "  - 00000000-0000-0000-0000-00000000dead",
                "suggestions:",
                f"  - memory_id: {memory_id}",
                f"    title: {victim}",
                "    kind: lexical",
                "    score: 0.5",
                "---",
                "",
                body,
                "",
            ]
        ),
        encoding="utf-8",
    )
    result = RUNNER.invoke(
        app,
        ["candidate-apply", str(path), "--root", str(repository.root), "--apply"],
    )
    assert result.exit_code != 0
    assert victim not in result.stdout
    assert victim not in result.stderr


def test_missing_newest_history_does_not_fall_back_to_public(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    memory_id = "mem-r7-missing-newest"
    repository, newest = _write_private_then_delete(
        tmp_path, memory_id=memory_id, mode="schema3"
    )
    directory = repository.history_dir / memory_id
    removed = 0
    for path in directory.iterdir():
        if newest in path.name:
            path.unlink()
            removed += 1
    assert removed >= 1
    _plant_index(repository.root, memory_id, PUBLIC_TITLE, "public")
    gateway = Gateway(repository.root, fleet_compat=True)
    _stub_search(monkeypatch, gateway, memory_id)
    payload = _call(gateway, "memory_explore", {"query": "history-probe"}, capsys)
    _assert_absent(payload, memory_id)
