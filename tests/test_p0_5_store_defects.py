"""P0-5 defect checks: three suspected store defects, each red first, then fixed.

(a) the bm25s adapter admitted a wiki page without checking its ``source_hash``;
(b) a bm25s delta overlay scored its rows with its own statistics, so its scores
    were not comparable with the base rows it was ranked against;
(d) ``WikiStore.put`` renamed an unsynced temporary file (no fsync). The "no lock"
    half of (d) is pinned as a regression guard: the rename is atomic and every
    reader re-verifies the source, so a lost update fails closed.

All fixtures are synthetic. Nothing here reads a real vault.
"""

from __future__ import annotations

import itertools
import os
import re
import stat
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.ports import RecallBudget
from memfw.wiki import WikiError, WikiRecallProvider, WikiStore, approve, build_jobs, check, stage

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "packages/adapters/memfw-adapter-bm25s/src")
)
pytest.importorskip("bm25s")
pytest.importorskip("jieba")
from memfw_adapter_bm25s import factory as bm25s_factory  # noqa: E402

SECTION = "The orchid greenhouse keeps humidity near seventy percent overnight."


# --- (a) bm25s wiki admission must check source_hash ----------------------------------


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "vault"
    repo = Repository(root)
    repo.init()
    repo.add(
        "Greenhouse notes",
        f"## Humidity\n\n{SECTION}\n",
        memory_id="pub-1",
        privacy="public",
    )
    return root


def _approve_all(vault: Path) -> list[str]:
    plan = build_jobs(vault)
    stage(vault, plan.candidates)
    ids = [candidate.id for candidate in plan.candidates]
    assert not check(vault)["failed"]
    assert approve(vault, ids) == ids
    return ids


def _wiki_refs(vault: Path, data_dir: Path, query: str = "orchid humidity") -> list[str]:
    provider = bm25s_factory({"vault": vault, "data_dir": data_dir, "include_wiki": True})
    found = provider.search(query, tenant="", budget=RecallBudget(), limit=20, as_of=None)
    return [item.ref for item in found if item.ref.startswith("wiki/")]


def _edit_source_body(vault: Path) -> None:
    path = Repository(vault).memories_dir / "pub-1.md"
    path.write_text(path.read_text(encoding="utf-8").replace(SECTION, SECTION + " Edited."))


def test_a_bm25s_drops_wiki_page_when_source_body_changed(vault: Path, tmp_path: Path) -> None:
    ids = _approve_all(vault)
    data_dir = tmp_path / "bm25s"
    assert _wiki_refs(vault, data_dir) == [f"wiki/{ids[0]}.md"]  # control: served while fresh
    _edit_source_body(vault)
    # Same memory id, tenant and privacy, so only the source_hash tells the page is stale.
    assert (
        WikiRecallProvider(vault).search(
            "orchid humidity",
            limit=5,
            budget=RecallBudget(timeout_seconds=1.0, max_candidates=10),
            tenant="",
            as_of=None,
        )
        == []
    )  # core already refuses it ...
    assert _wiki_refs(vault, data_dir) == []  # ... so the adapter (delta path) must too
    assert _wiki_refs(vault, tmp_path / "bm25s-fresh") == []  # and a full build as well


def test_a_bm25s_drops_wiki_page_with_forged_or_missing_source_hash(
    vault: Path, tmp_path: Path
) -> None:
    ids = _approve_all(vault)
    page = vault / "wiki" / f"{ids[0]}.md"
    original = page.read_text(encoding="utf-8")
    assert _wiki_refs(vault, tmp_path / "one") == [f"wiki/{ids[0]}.md"]

    forged = re.sub(r"source_hash: \S+", "source_hash: sha256:" + "0" * 64, original)
    assert forged != original
    page.write_text(forged, encoding="utf-8")
    assert _wiki_refs(vault, tmp_path / "two") == []

    page.write_text(re.sub(r"source_hash: .*\n", "", original), encoding="utf-8")
    assert WikiStore(vault).get(ids[0]) is None  # core cannot even parse it
    assert _wiki_refs(vault, tmp_path / "three") == []


def test_a_bm25s_keeps_wiki_page_when_only_source_front_matter_changed(
    vault: Path, tmp_path: Path
) -> None:
    ids = _approve_all(vault)
    path = Repository(vault).memories_dir / "pub-1.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("Greenhouse notes", "Greenhouse notes v2"),
        encoding="utf-8",
    )
    # source_hash covers the body only (memfw.wiki.job_builder.source_hash).
    assert _wiki_refs(vault, tmp_path / "bm25s") == [f"wiki/{ids[0]}.md"]


# --- (b) delta rows must be scored on the base statistics -----------------------------


def _write_memory(root: Path, ref: str, text: str) -> None:
    (root / "memories" / f"{ref}.md").write_text(
        f"---\nid: {ref}\ntenant: a\nprivacy: public\n---\n{text}\n", encoding="utf-8"
    )


def _ranking(provider, query: str) -> list[str]:  # type: ignore[no-untyped-def]
    found = provider.search(
        query, tenant="a", budget=RecallBudget(max_candidates=100), limit=100, as_of=None
    )
    return [item.ref for item in found]


def _inversion_rate(candidate: list[str], reference: list[str]) -> float:
    """Share of document pairs the candidate orders opposite to the reference."""

    position = {ref: index for index, ref in enumerate(reference)}
    shared = [ref for ref in candidate if ref in position]
    pairs = list(itertools.combinations(shared, 2))
    wrong = sum(1 for first, second in pairs if position[first] > position[second])
    return wrong / len(pairs) if pairs else 0.0


def test_b_delta_ranking_matches_a_full_rebuild(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "vault"
    Repository(root).init()
    filler = "alpha beta gamma delta epsilon zeta".split()
    for number in range(200):
        words = [filler[(number * 7 + step * 3) % len(filler)] for step in range(12)]
        if number % 25 == 0:
            words.append("rare")
        _write_memory(root, f"m{number:03d}", " ".join(words))
    overlay = bm25s_factory({"vault": root, "data_dir": tmp_path / "overlay"})
    assert overlay.refresh().base is None  # the first build is the static base
    # Three new rows and one edited row: a small overlay on the 200-row base.
    _write_memory(root, "n1", "alpha rare rare rare")
    _write_memory(root, "n2", "alpha beta")
    _write_memory(root, "n3", "rare alpha alpha")
    _write_memory(root, "m005", "alpha alpha alpha rare")

    overlay = bm25s_factory({"vault": root, "data_dir": tmp_path / "overlay"})
    built = overlay.refresh()
    assert built.base is not None and built.rows  # the overlay path, not a rebuild
    reference = bm25s_factory({"vault": root, "data_dir": tmp_path / "reference"})
    assert reference.refresh().base is None  # a from-scratch build of the same vault

    rates: dict[str, float] = {}
    for query in ("rare", "alpha", "alpha rare", "beta rare", "gamma"):
        expected = _ranking(reference, query)
        got = _ranking(overlay, query)
        assert set(got) == set(expected)
        rates[query] = _inversion_rate(got, expected)
    # Mixed scales put the best rows of the overlay below base rows that only
    # mention the term; on shared statistics the clear winners stay on top.
    for query in ("rare", "alpha rare", "beta rare"):
        assert _ranking(overlay, query)[:3] == _ranking(reference, query)[:3], query
    # What stays is near-ties moving a place when document frequencies drift.
    assert max(rates.values()) <= 0.05, rates


def test_b_overlay_row_scores_like_the_same_text_in_the_base(
    tmp_path: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "vault"
    Repository(root).init()
    for number in range(60):
        rare = "rare " if number % 20 == 0 else ""
        _write_memory(root, f"m{number:02d}", f"alpha beta {rare}x{number}")
    bm25s_factory({"vault": root, "data_dir": tmp_path / "d"}).refresh()
    _write_memory(root, "clone", "alpha beta rare x0")  # same text as m00, now in the overlay
    provider = bm25s_factory({"vault": root, "data_dir": tmp_path / "d"})
    assert provider.refresh().base is not None
    scores = {
        item.ref: item.score
        for item in provider.search(
            "rare", tenant="a", budget=RecallBudget(max_candidates=100), limit=100, as_of=None
        )
    }
    assert scores["clone"] == pytest.approx(scores["m00"], abs=1e-5)


def test_b_overlay_is_not_used_on_a_base_without_recorded_mean_length(
    tmp_path: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """A generation from before this fix lacks ``avg_doc_len``: rebuild, never mix scales."""

    import json

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "vault"
    Repository(root).init()
    for number in range(30):
        _write_memory(root, f"m{number:02d}", f"alpha beta x{number}")
    provider = bm25s_factory({"vault": root, "data_dir": tmp_path / "d"})
    provider.refresh()
    manifest = next(provider.index_dir().glob("idx-*/manifest.json"))
    data = json.loads(manifest.read_text())
    assert data["avg_doc_len"] > 0
    del data["avg_doc_len"]
    manifest.write_text(json.dumps(data))
    _write_memory(root, "added", "alpha beta fresh")
    rebuilt = bm25s_factory({"vault": root, "data_dir": tmp_path / "d"}).refresh()
    assert rebuilt.base is None and "added" in rebuilt.ids  # a full rebuild, not an overlay


# --- (d) WikiStore.put: fsync, and no lock needed for atomicity -----------------------


def _entry(vault: Path):  # type: ignore[no-untyped-def]
    _approve_all(vault)
    (entry,) = WikiStore(vault).list("approved")
    return entry


def test_d_put_syncs_the_file_before_rename_and_the_directory_after(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _entry(vault)
    store = WikiStore(vault)
    events: list[tuple[str, int]] = []
    synced: set[int] = set()
    real_fsync, real_replace = os.fsync, os.replace

    def spy_fsync(descriptor: int) -> None:
        info = os.fstat(descriptor)
        kind = "fsync-dir" if stat.S_ISDIR(info.st_mode) else "fsync-file"
        events.append((kind, info.st_ino))
        synced.add(info.st_ino)
        real_fsync(descriptor)

    def spy_replace(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
        events.append(("replace", os.stat(source).st_ino))
        real_replace(source, target)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(os, "replace", spy_replace)
    store.put(replace(entry, title="Retitled"))

    kinds = [kind for kind, _ in events]
    assert "replace" in kinds
    replaced_inode = next(inode for kind, inode in events if kind == "replace")
    before = events[: kinds.index("replace")]
    after = events[kinds.index("replace") + 1 :]
    assert ("fsync-file", replaced_inode) in before  # data durable before it gets the name
    assert any(kind == "fsync-dir" for kind, _ in after)  # the rename itself is durable
    assert (store.dir.stat().st_ino) in {inode for kind, inode in after if kind == "fsync-dir"}
    reread = store.get(entry.id)
    assert reread is not None and reread.title == "Retitled"


def test_d_put_failure_leaves_old_entry_and_no_temp_file(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _entry(vault)
    store = WikiStore(vault)
    before = (store.dir / f"{entry.id}.md").read_bytes()

    def broken(descriptor: int) -> None:
        raise OSError("disk says no")

    monkeypatch.setattr(os, "fsync", broken)
    with pytest.raises(OSError, match="disk says no"):
        store.put(replace(entry, title="Never lands"))
    monkeypatch.undo()
    assert (store.dir / f"{entry.id}.md").read_bytes() == before
    assert not list(store.dir.glob(".tmp-*"))


def test_d_concurrent_puts_never_tear_the_file(vault: Path) -> None:
    """No lock is needed for atomicity: the last complete writer wins, never a mix."""

    entry = _entry(vault)
    store = WikiStore(vault)
    titles = {f"writer-{number}" for number in range(8)}
    errors: list[BaseException] = []

    def work(title: str) -> None:
        try:
            for _ in range(25):
                store.put(replace(entry, title=title, text=SECTION + " " + title * 40))
                seen = store.get(entry.id)
                assert seen is not None  # never a partial or empty file
                assert seen.title in titles | {entry.title}
                assert seen.text.endswith(seen.title * 40) or seen.text == entry.text
        except BaseException as error:  # noqa: BLE001 - surfaced below
            errors.append(error)

    threads = [threading.Thread(target=work, args=(title,)) for title in sorted(titles)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors, errors
    final = store.get(entry.id)
    assert final is not None and final.title in titles
    assert not list(store.dir.glob(".tmp-*"))


def test_d_lost_update_fails_closed_without_a_lock(vault: Path) -> None:
    """A stale ``checked`` write over a newer entry cannot reach approval or serving."""

    entry = _entry(vault)
    store = WikiStore(vault)
    stale_checked = replace(entry, status="checked")
    _edit_source_body(vault)  # the source moves on; the old entry is now stale
    store.put(stale_checked)  # a racing writer lands the stale state last (lost update)
    with pytest.raises(WikiError) as refused:
        approve(vault, [entry.id])
    assert refused.value.code == "verification_failed"
    served = WikiRecallProvider(vault).search(
        "orchid",
        limit=5,
        budget=RecallBudget(timeout_seconds=1.0, max_candidates=10),
        tenant="",
        as_of=None,
    )
    assert served == []
