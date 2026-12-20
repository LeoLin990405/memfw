"""v0.8.5 fusion: BM25S delta -> tiered recall + SAG -> LLM Wiki -> OKF -> MCP read-only wiki.

One synthetic vault walks the whole chain the three v0.8.5 lines share. Nothing
here reads a real vault, transcript or per-user directory: every path and
environment variable is redirected into ``tmp_path`` first.
"""

from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.ports import RecallBudget
from memfw.runtime import build_runtime
from memfw.wiki import WikiRecallProvider, WikiStore

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "packages/adapters/memfw-adapter-bm25s/src")
)
np = pytest.importorskip("numpy")
pytest.importorskip("bm25s")
pytest.importorskip("jieba")
from memfw_adapter_bm25s import factory as bm25s_factory  # noqa: E402
from memfw_adapter_bm25s import store as bm25s_store  # noqa: E402

NEEDLE = "orchidzephyr"
PUBLIC_TEXT = f"The {NEEDLE} greenhouse keeps humidity near seventy percent overnight."
PRIVATE_MARKER = "SECRET-PRIVATE-MARKER-locksmith-blue-drawer"
RUNNER = CliRunner()


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect every per-user location and drop every inherited memfw setting."""

    for name in list(os.environ):
        if name.startswith(("MEMFW_", "SA_MEMFW", "XDG_")):
            monkeypatch.delenv(name)
    home = tmp_path / "home"
    scratch = tmp_path / "tmp"
    home.mkdir()
    scratch.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setenv("MEMFW_HOME", str(tmp_path / "memfw-home"))
    monkeypatch.setenv("SA_MEMFW_VAULT", str(tmp_path / "unused-vault"))
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    repo = Repository(root)
    repo.init()
    repo.add(
        "Greenhouse",
        f"## Humidity\n\n{PUBLIC_TEXT}\n",
        memory_id="seed",
        privacy="public",
        related=["linked", "secret"],
    )
    # One hop from the seed; it has none of the query words.
    repo.add(
        "Misting",
        "Misting runs twice a day, ten minutes each, from the north valve.",
        memory_id="linked",
        privacy="public",
        related=["far"],
    )
    # Two hops from the seed: SAG is one-hop, so this must never appear.
    repo.add(
        "Compost",
        "Compost tea is brewed on Fridays in the shed behind the garage.",
        memory_id="far",
        privacy="public",
    )
    repo.add(
        "Locksmith",
        f"## Code\n\n{PRIVATE_MARKER} {NEEDLE}\n",
        memory_id="secret",
        privacy="local-private",
    )
    repo.add(
        "Neighbour",
        f"## Plot\n\nThe other tenant also grows {NEEDLE} in a long raised bed.\n",
        memory_id="foreign",
        privacy="public",
        tenant="b",
    )
    config = repo.read_config()
    config["runtime"] = {
        "recall": {
            "adapters": [
                {
                    "factory": "memfw_adapter_bm25s:factory",
                    "options": {"data_dir": str(tmp_path / "bm25s-data"), "mmap": True},
                },
                {"factory": "memfw.wiki.provider:factory", "options": {}},
            ]
        }
    }
    config["mcp"] = {"wiki": True}
    repo.configure(config)
    return root


def bm25s_hits(root: Path, tmp_path: Path, query: str, tenant: str = "") -> list[str]:
    provider = bm25s_factory({"vault": root, "data_dir": tmp_path / "bm25s-data", "mmap": True})
    return [
        item.ref
        for item in provider.search(
            query, tenant=tenant, budget=RecallBudget(), limit=10, as_of=None
        )
    ]


def rows(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["id"]: row for row in payload["results"]}


def sources(payload: dict[str, Any]) -> dict[str, str]:
    return {row["source"]: row["status"] for row in payload["scopes"]}


def cli(*args: str) -> Any:
    result = RUNNER.invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result


def call(gateway: Gateway, capsys: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    reply = json.loads(capsys.readouterr().out)
    if "error" in reply:
        return {"isError": True, "text": reply["error"]["message"]}
    result = reply["result"]
    text = result["content"][0]["text"]
    if result["isError"]:
        return {"isError": True, "text": text}
    return {"isError": False, **json.loads(text)}


def tool_names(gateway: Gateway, capsys: Any) -> set[str]:
    gateway.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    return {tool["name"] for tool in json.loads(capsys.readouterr().out)["result"]["tools"]}


def approve_seed_entries(root: Path) -> list[str]:
    staged = json.loads(cli("wiki", "stage", "--root", str(root)).output)
    assert staged["withheld"] >= 1 and (staged["staged"] or staged["unchanged"])
    entries = WikiStore(root).list()
    assert {entry.source_id for entry in entries} <= {"seed", "linked", "far"}
    ids = [entry.id for entry in entries if entry.source_id == "seed"]
    assert ids
    checked = json.loads(cli("wiki", "check", "--root", str(root)).output)
    assert not checked["failed"] and set(ids) <= set(checked["checked"])
    approved = json.loads(cli("wiki", "approve", *ids, "--root", str(root)).output)
    assert approved["approved"] == ids
    return ids


def set_privacy(root: Path, memory_id: str, level: str) -> None:
    path = root / "memories" / f"{memory_id}.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("privacy: public", f"privacy: {level}")
    )


# --- 1. BM25S incremental write, mmap load ---------------------------------------


def test_bm25s_delta_and_mmap_load(vault: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "bm25s-data"
    baseline = bm25s_factory({"vault": vault, "data_dir": data_dir, "mmap": True})
    baseline.refresh()
    assert bm25s_hits(vault, tmp_path, NEEDLE) == ["seed"]

    # A fresh provider maps the persisted static index instead of reading it into memory.
    mapped = bm25s_factory({"vault": vault, "data_dir": data_dir, "mmap": True})
    assert isinstance(mapped.refresh().model.scores["data"], np.memmap)
    unmapped = bm25s_factory({"vault": vault, "data_dir": data_dir, "mmap": False})
    assert not isinstance(unmapped.refresh().model.scores["data"], np.memmap)
    inode = next(baseline.index_dir().glob("idx-*/data.csc.index.npy")).stat().st_ino

    Repository(vault).add(
        "Late note",
        "deltaneedle arrived after the static index.",
        memory_id="delta1",
        privacy="public",
    )
    with patch.object(bm25s_store, "build", wraps=bm25s_store.build) as build:
        assert bm25s_hits(vault, tmp_path, "deltaneedle") == ["delta1"]
        assert build.call_count == 0  # overlaid on the static index, not rebuilt
    reused = next(baseline.index_dir().glob("idx-*/data.csc.index.npy"))
    assert reused.stat().st_ino == inode  # the mapped static file was reused as it was
    assert next(baseline.index_dir().glob("idx-*/delta.json"))
    assert bm25s_hits(vault, tmp_path, NEEDLE) == ["seed"]  # tenant "" never sees "foreign"
    assert bm25s_hits(vault, tmp_path, NEEDLE, tenant="b") == ["foreign"]


# --- 2. RecallKernel tiers through Runtime.search, SAG one hop ---------------------


def test_balanced_and_accurate_recall_with_sag(vault: Path, tmp_path: Path) -> None:
    bm25s_factory({"vault": vault, "data_dir": tmp_path / "bm25s-data"}).refresh()
    runtime = build_runtime(vault)

    fast = runtime.search(NEEDLE, 10, mode="two_stage")
    assert "seed" in rows(fast) and "linked" not in rows(fast)  # no structure retrieval
    assert "tier" not in fast  # a default call carries no tier field

    for tier in ("balanced", "accurate"):
        payload = runtime.search(NEEDLE, 10, tier=tier)
        found = rows(payload)
        assert payload["tier"] == tier
        assert set(found) == {"seed", "linked"}, (
            tier,
            set(found),
        )  # one hop, no far/secret/foreign
        assert {"fts", "bm25s"} <= set(found["seed"]["providers"])
        assert found["linked"]["providers"] == ["sag"]
        assert sources(payload)["sag"] == "ok" and sources(payload)["bm25s"] == "ok"
        assert PRIVATE_MARKER not in json.dumps(payload)
    accurate = sources(runtime.search(NEEDLE, 10, tier="accurate"))
    assert [accurate[name] for name in ("pageindex", "lightrag", "graphrag")] == ["skipped"] * 3

    for bad in ("", "ACCURATE", "turbo", None, 3):
        with pytest.raises(ValueError, match="tier"):
            runtime.search(NEEDLE, 10, tier=bad)  # type: ignore[arg-type]


def test_default_tier_is_the_pre_tier_call(vault: Path) -> None:
    runtime = build_runtime(vault)
    plain = runtime.search(NEEDLE, 10)
    explicit = runtime.search(NEEDLE, 10, tier="fast")
    assert [row["id"] for row in plain["results"]] == [row["id"] for row in explicit["results"]]
    assert set(plain) == set(explicit)
    assert "tier" not in plain


# --- 3-5. Wiki stage/check/approve -> recall -> OKF -> MCP ------------------------


def test_wiki_chain_recall_okf_and_mcp(vault: Path, tmp_path: Path, capsys: Any) -> None:
    gateway = Gateway(vault, tenant="", entity_enabled=False, allowed_sources=())
    assert {"wiki_list", "wiki_search", "wiki_get"} <= tool_names(gateway, capsys)
    assert call(gateway, capsys, "wiki_list", {})["entries"] == []  # nothing approved yet

    ids = approve_seed_entries(vault)
    entry_id = ids[0]
    assert (vault / "wiki" / f"{entry_id}.md").read_text(encoding="utf-8").count("approved") >= 1

    # WikiRecallProvider: a hit names the source memory, never wiki text.
    provider = WikiRecallProvider(vault)
    found = provider.search(NEEDLE, limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert [(c.ref, c.extra["kind"], c.extra["locator"]) for c in found] == [
        ("seed", "wiki", entry_id)
    ]
    assert provider.search(NEEDLE, limit=5, budget=RecallBudget(), tenant="b", as_of=None) == []

    runtime = build_runtime(vault)
    balanced = runtime.search(NEEDLE, 10, tier="balanced")
    assert "wiki" in rows(balanced)["seed"]["providers"]
    assert sources(balanced)["wiki"] == "ok"

    # OKF export: wiki pages only with --include-wiki, and only what is releasable.
    plain = tmp_path / "okf-plain"
    cli("okf", "export", str(plain), "--root", str(vault))
    assert not any(path.name.startswith("w-") for path in plain.rglob("*.md"))
    bundle = tmp_path / "okf-wiki"
    cli("okf", "export", str(bundle), "--root", str(vault), "--include-wiki")
    exported = [path for path in bundle.rglob("*.md") if path.name.startswith("w-")]
    assert len(exported) == len(ids)
    text = exported[0].read_text(encoding="utf-8")
    assert "type: Wiki" in text and f"urn:memfw:wiki:{entry_id}" in text and NEEDLE in text
    assert "urn:memfw:seed" in text

    # MCP, read only, through the Runtime.
    listed = call(gateway, capsys, "wiki_list", {})
    assert [row["id"] for row in listed["entries"]] == ids
    assert listed["entries"][0]["source_id"] == "seed" and listed["authority"] is False
    searched = call(gateway, capsys, "wiki_search", {"query": NEEDLE})
    assert [row["id"] for row in searched["entries"]] == ids
    got = call(gateway, capsys, "wiki_get", {"id": entry_id})
    assert got["text"] == PUBLIC_TEXT and got["source_id"] == "seed"
    before = {p: p.read_bytes() for p in (vault / "wiki").glob("w-*.md")}
    call(gateway, capsys, "wiki_search", {"query": NEEDLE})
    assert {p: p.read_bytes() for p in (vault / "wiki").glob("w-*.md")} == before
    for argument in ({"id": "w-" + "0" * 16}, {"id": f"../{entry_id}"}):
        assert call(gateway, capsys, "wiki_get", argument)["isError"] is True
    assert call(gateway, capsys, "wiki_search", {"query": "  "})["isError"] is True
    assert call(gateway, capsys, "wiki_list", {"limit": 0})["isError"] is True
    assert PRIVATE_MARKER not in json.dumps([listed, searched, got])

    # Another tenant sees none of it, and cannot read it by id either.
    other = Gateway(vault, tenant="b", entity_enabled=False, allowed_sources=())
    assert call(other, capsys, "wiki_list", {})["entries"] == []
    assert call(other, capsys, "wiki_search", {"query": NEEDLE})["entries"] == []
    assert call(other, capsys, "wiki_get", {"id": entry_id})["isError"] is True


@pytest.mark.parametrize(
    ("cap", "expected_truncated", "expected_ids"),
    [
        (3, True, ["w-0000000000000001", "w-0000000000000003"]),
        (5, False, ["w-0000000000000001", "w-0000000000000003", "w-0000000000000005"]),
    ],
)
def test_wiki_tools_report_scan_truncation_without_withheld_counts(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    cap: int,
    expected_truncated: bool,
    expected_ids: list[str],
) -> None:
    ids = approve_seed_entries(vault)
    store = WikiStore(vault)
    template = store.get(ids[0])
    assert template is not None
    (store.dir / f"{template.id}.md").unlink()
    for suffix, privacy, tenant in (
        (1, "public", ""),
        (2, "local-private", ""),
        (3, "public", ""),
        (4, "public", "b"),
        (5, "public", ""),
    ):
        store.put(
            replace(
                template,
                id=f"w-{suffix:016x}",
                privacy=privacy,
                tenant=tenant,
            )
        )
    assert len(store.list("approved")) == 5
    monkeypatch.setattr("memfw.runtime.wiki.MAX_SCANNED", cap)
    runtime = build_runtime(vault)

    listed = runtime.wiki_list()
    searched = runtime.wiki_search(NEEDLE)
    unmatched = runtime.wiki_search("no-such-token")
    assert listed["truncated"] is expected_truncated
    assert searched["truncated"] is expected_truncated
    assert unmatched["truncated"] is expected_truncated
    assert [row["id"] for row in listed["entries"]] == expected_ids
    assert [row["id"] for row in searched["entries"]] == expected_ids
    assert unmatched["entries"] == []
    assert set(listed) == {"entries", "next_offset", "authority", "truncated"}
    assert set(searched) == {"entries", "authority", "truncated"}
    assert listed["next_offset"] is None
    assert listed["authority"] is False and searched["authority"] is False


# --- 6. Fail closed: a revoked source withdraws the page everywhere ---------------


def test_revoked_source_withdraws_wiki_everywhere(vault: Path, tmp_path: Path, capsys: Any) -> None:
    ids = approve_seed_entries(vault)
    gateway = Gateway(vault, tenant="", entity_enabled=False, allowed_sources=())
    assert call(gateway, capsys, "wiki_get", {"id": ids[0]})["isError"] is False

    set_privacy(vault, "seed", "local-private")  # after approval, the source became private

    assert call(gateway, capsys, "wiki_list", {})["entries"] == []
    assert call(gateway, capsys, "wiki_search", {"query": NEEDLE})["entries"] == []
    missing = call(gateway, capsys, "wiki_get", {"id": ids[0]})
    unknown = call(gateway, capsys, "wiki_get", {"id": "w-" + "0" * 16})
    assert missing["isError"] and unknown["isError"]
    assert missing["text"].replace(ids[0], "X") == unknown["text"].replace("w-" + "0" * 16, "X")
    assert (
        WikiRecallProvider(vault).search(
            NEEDLE, limit=5, budget=RecallBudget(), tenant="", as_of=None
        )
        == []
    )
    balanced = build_runtime(vault).search(NEEDLE, 10, tier="balanced")
    assert "seed" not in rows(balanced) and PRIVATE_MARKER not in json.dumps(balanced)

    bundle = tmp_path / "okf-revoked"
    cli("okf", "export", str(bundle), "--root", str(vault), "--include-wiki")
    assert not [path for path in bundle.rglob("*.md") if path.name.startswith("w-")]
    assert "urn:memfw:wiki:" not in "".join(
        path.read_text(encoding="utf-8") for path in bundle.rglob("*.md")
    )

    # BM25S with include_wiki reads the page as a path candidate: same rule.
    provider = bm25s_factory(
        {"vault": vault, "data_dir": tmp_path / "bm25s-wiki", "include_wiki": True}
    )
    assert [
        c.ref
        for c in provider.search(NEEDLE, tenant="", budget=RecallBudget(), limit=10, as_of=None)
    ] == []


def test_bm25s_include_wiki_serves_only_approved_with_a_live_source(
    vault: Path, tmp_path: Path
) -> None:
    def refs() -> list[str]:
        provider = bm25s_factory(
            {"vault": vault, "data_dir": tmp_path / "bm25s-wiki", "include_wiki": True}
        )
        return [
            c.ref
            for c in provider.search(NEEDLE, tenant="", budget=RecallBudget(), limit=10, as_of=None)
            if c.ref.startswith("wiki/")
        ]

    cli("wiki", "stage", "--root", str(vault))
    assert refs() == []  # staged is not approved
    ids = approve_seed_entries(vault)
    assert refs() == [f"wiki/{ids[0]}.md"]
    (vault / "memories" / "seed.md").unlink()  # the source disappears
    assert refs() == []


# --- 7. Derived state is deletable ------------------------------------------------


def test_derived_indexes_are_deletable(vault: Path, tmp_path: Path, capsys: Any) -> None:
    import shutil

    ids = approve_seed_entries(vault)
    runtime = build_runtime(vault)
    first = runtime.search(NEEDLE, 10, tier="balanced")
    wiki_before = (vault / "wiki" / f"{ids[0]}.md").read_bytes()

    shutil.rmtree(vault / "wiki" / ".derived")
    shutil.rmtree(tmp_path / "bm25s-data")
    gateway = Gateway(vault, tenant="", entity_enabled=False, allowed_sources=())
    again = build_runtime(vault).search(NEEDLE, 10, tier="balanced")
    assert set(rows(again)) == set(rows(first))
    assert call(gateway, capsys, "wiki_get", {"id": ids[0]})["text"] == PUBLIC_TEXT
    assert (
        vault / "wiki" / f"{ids[0]}.md"
    ).read_bytes() == wiki_before  # Markdown is the authority


# --- 8. MCP stays off by default and never touches memfw.wiki ----------------------


def test_wiki_tools_are_opt_in(vault: Path, capsys: Any) -> None:
    approve_seed_entries(vault)
    config = Repository(vault).read_config()
    config["mcp"] = {}
    Repository(vault).configure(config)
    gateway = Gateway(vault, tenant="", entity_enabled=False, allowed_sources=())
    assert not {"wiki_list", "wiki_search", "wiki_get"} & tool_names(gateway, capsys)
    assert call(gateway, capsys, "wiki_list", {})["isError"] is True
    with pytest.raises(ValueError, match="not enabled"):
        build_runtime(vault).wiki_list()


def test_mcp_package_does_not_import_the_wiki() -> None:
    root = Path(__file__).resolve().parents[1] / "src/memfw/mcp"
    for path in sorted(root.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = (
                [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            assert not [name for name in names if name.startswith("memfw.wiki")], path.name


def test_vault_yaml_switch_must_be_boolean(vault: Path) -> None:
    config = yaml.safe_load((vault / "vault.yaml").read_text(encoding="utf-8"))
    config["mcp"] = {"wiki": "yes"}
    with pytest.raises(Exception, match="mcp.wiki must be true or false"):
        Repository(vault).configure(config)
