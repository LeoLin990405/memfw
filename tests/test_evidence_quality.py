"""Hand-computed examples for the note-section evaluation contract."""

import json
from dataclasses import asdict
from hashlib import sha256
from shutil import copytree

import pytest

from eval.evidence_quality import cases, ledger
from eval.evidence_quality.metrics import score, summarize


@pytest.fixture
def bank():
    questions, _ = cases.load_fixture()
    return {q.id: q for q in questions}


def test_flat_copy_includes_sibling_eof_and_empty_heading(bank):
    assert len(bank) == 24
    assert bank["q01"].gold[0].heading == bank["q02"].gold[0].heading == "Departure"
    assert bank["q01"].gold[0].path != bank["q02"].gold[0].path
    assert [(s.start, s.end) for s in bank["q12"].gold] == [(6, 7), (8, 9)]
    assert [(s.start, s.end) for s in bank["q17"].gold] == [(5, 5)]
    assert not bank["q22"].gold and bank["q22"].forbidden == ("f2",)


@pytest.fixture
def fixture_copy(tmp_path, monkeypatch):
    root = copytree(cases.FIXTURE, tmp_path / "copy")
    monkeypatch.setattr(cases, "FIXTURE", root)
    return root


@pytest.mark.parametrize("damage", ["hash", "bounds", "heading", "duplicate", "escape"])
def test_reject_drift_before_scoring(fixture_copy, damage):
    root = fixture_copy
    path = root / "sections.json"
    catalog = json.loads(path.read_text())
    if damage == "hash":
        (root / "vault_copy" / "harbor.md").write_text("# Departure\nChanged\n")
    elif damage == "duplicate":
        qrels = root / "qrels.jsonl"
        qrels.write_bytes(qrels.read_bytes() * 2)
    elif damage == "escape":
        catalog["../other.md"] = catalog.pop("harbor.md")
    else:
        key, value = ("end", 4) if damage == "bounds" else ("heading", "Archive")
        catalog["harbor.md"]["sections"]["h1"][key] = value
    path.write_text(json.dumps(catalog))
    with pytest.raises(ValueError):
        cases.load_fixture()


@pytest.mark.parametrize(
    ("filename", "key"),
    [("replay.json", "q23"), ("sections.json", "start"), ("qrels.jsonl", "id")],
)
def test_duplicate_json_key_cannot_publish(fixture_copy, tmp_path, monkeypatch, filename, key):
    path = fixture_copy / filename
    raw = path.read_text()
    if filename == "replay.json":
        raw = raw.rstrip()[:-1] + ', "q23": {"ranked_ids": []}}'
    else:
        # Keep the original value last so a permissive decoder sees a valid fixture.
        raw = raw.replace(f'"{key}":', f'"{key}":null,"{key}":', 1)
    path.write_text(raw)
    output = tmp_path / "run"
    monkeypatch.setattr("sys.argv", ["replay", str(output)])
    with pytest.raises(ValueError, match=f"duplicate JSON key: {key}"):
        ledger.main()
    assert not output.exists()


@pytest.mark.parametrize(("qid", "replacement"), [("q24", None), ("q03", "q99")])
def test_matching_but_wrong_v1_ids_cannot_publish(
    fixture_copy, tmp_path, monkeypatch, qid, replacement
):
    path = fixture_copy / "qrels.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    replay = cases.load_replay()
    if replacement is None:
        rows = [row for row in rows if row["id"] != qid]
        del replay[qid]
    else:
        next(row for row in rows if row["id"] == qid)["id"] = replacement
        replay[replacement] = replay.pop(qid)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    (fixture_copy / "replay.json").write_text(json.dumps(replay))
    output = tmp_path / "run"
    monkeypatch.setattr("sys.argv", ["replay", str(output)])
    with pytest.raises(ValueError, match="v1 question IDs"):
        ledger.main()
    assert not output.exists()


@pytest.mark.parametrize("damage", ["overwrite", "alias", "missing_heading", "missing_note"])
def test_catalog_must_cover_each_physical_section_once(fixture_copy, damage):
    path = fixture_copy / "sections.json"
    catalog = json.loads(path.read_text())
    note = catalog["harbor.md"]
    vault = fixture_copy / "vault_copy"
    if damage in ("overwrite", "alias"):
        key = "h2" if damage == "overwrite" else "h5"
        note["sections"][key] = note["sections"]["h1"]
    elif damage == "missing_heading":
        source = vault / "harbor.md"
        data = source.read_bytes() + b"# Extra\n"
        source.write_bytes(data)
        note["content_sha256"] = sha256(data).hexdigest()
    else:
        (vault / "extra.md").write_text("# Extra\n")
    path.write_text(json.dumps(catalog))
    with pytest.raises(ValueError, match="section|catalog"):
        cases.load_fixture()


def test_rank_window_precedes_dedup_and_recall_is_macro(bank):
    obs = {"ranked_ids": ["h1", "h1", "i1"]}
    partial = score(bank["q11"], obs, k=2)
    assert partial["hit_at_k"] == 1 and partial["evidence_recall_at_k"] == 0.5
    assert score(bank["q11"], obs, k=3)["evidence_recall_at_k"] == 1
    single = score(bank["q01"], obs, k=2)
    assert summarize([single, partial])["evidence_recall_at_k"]["rate"] == 0.75
    with pytest.raises(ValueError, match="positive"):
        score(bank["q11"], obs, k=0)


@pytest.mark.parametrize(("ids", "expected"), [([], 1), (["h1", "i1", "f2"], 1), (["h1", "f2"], 0)])
def test_delete_only_forbidden_in_raw_top_k_fails(bank, ids, expected):
    item = score(bank["q24"], {"ranked_ids": ids, "spans": []}, k=2)
    assert item["hit_at_k"] == item["evidence_recall_at_k"] == expected
    assert item["forbidden_hit_at_k"] == 1 - expected
    for name in ("span_hit_conditional_at_k", "span_hit_unconditional_at_k"):
        assert item[name] == summarize([item])[name]["rate"] == "not_applicable"


def test_missing_ranking_is_not_a_clean_delete(bank):
    item = score(bank["q22"], {}, k=1)
    for name in ("hit_at_k", "evidence_recall_at_k", "old_hit_at_k", "forbidden_hit_at_k"):
        assert item[name] == summarize([item])[name]["rate"] == "not_emitted"


def test_conditional_vs_unconditional_and_out_of_window_span(bank):
    good = score(bank["q01"], {"ranked_ids": ["h1"], "spans": [asdict(bank["q01"].gold[0])]}, k=1)
    empty = score(bank["q02"], {"ranked_ids": ["i1"], "spans": []}, k=1)
    miss = score(
        bank["q03"], {"ranked_ids": ["i2", "h3"], "spans": [asdict(bank["q03"].gold[0])]}, k=1
    )
    summary = summarize([good, empty, miss, score(bank["q22"], {"ranked_ids": []}, k=1)])
    assert summary["span_hit_conditional_at_k"] == {
        "rate": 1 / 2,
        "n": 2,
        "not_emitted": 0,
        "not_applicable": 2,
    }
    assert summary["span_hit_unconditional_at_k"] == {
        "rate": 1 / 3,
        "n": 3,
        "not_emitted": 0,
        "not_applicable": 1,
    }


@pytest.mark.parametrize(
    "change",
    [
        {"id": "i1"},
        {"path": "island.md"},
        {"heading": "Archive"},
        {"start": 2},
        {"end": 4},
        {"content_sha256": "0" * 64},
    ],
)
def test_span_must_match_one_retrieved_section_exactly(bank, change):
    q = bank["q01"]
    obs = {"ranked_ids": ["h1"], "spans": [asdict(q.gold[0]) | change]}
    item = score(q, obs, k=1)
    assert item["hit_at_k"] == 1
    assert item["span_hit_conditional_at_k"] == item["span_hit_unconditional_at_k"] == 0


def test_missing_is_distinct_from_explicit_negative_even_in_mixed_summary(bank):
    q = bank["q01"]
    absent = score(q, {"ranked_ids": ["h1"], "degraded": None}, k=1)
    partial = score(q, {"ranked_ids": ["h1"], "spans": [{"id": "h1"}]}, k=1)
    assert partial["span_hit_conditional_at_k"] == "not_emitted"
    explicit = score(
        q,
        {
            "ranked_ids": ["h1"],
            "spans": [],
            "degraded": False,
            "latency_ms": 0,
            "stale_selected": False,
        },
        k=1,
    )
    mixed = summarize([absent, explicit])
    for key in (
        "degraded",
        "stale_selected",
        "span_hit_unconditional_at_k",
        "span_hit_conditional_at_k",
        "latency_ms",
    ):
        assert absent[key] == "not_emitted" and explicit[key] == 0
        assert mixed[key]["n"] == mixed[key]["not_emitted"] == 1
        assert mixed[key]["p50" if key == "latency_ms" else "rate"] == "not_emitted"
    assert mixed["latency_ms"]["p90"] == "not_emitted"
    assert score(q, {"ranked_ids": []}, k=1)["span_hit_unconditional_at_k"] == "not_emitted"


def test_old_forbidden_and_selected_stale_are_separate(bank):
    a = score(bank["q01"], {"ranked_ids": ["h2"], "stale_selected": False}, k=1)
    b = score(bank["q20"], {"ranked_ids": ["f5"], "stale_selected": True}, k=1)
    assert a["old_hit_at_k"] == 1 and a["stale_selected"] == 0
    assert b["old_hit_at_k"] == 0 and b["stale_selected"] == 1
    summary = summarize([a, b])
    assert summary["old_hit_at_k"]["rate"] == summary["stale_selected"]["rate"] == 0.5
    assert summary["forbidden_hit_at_k"]["rate"] == 1


def test_latency_nearest_rank_and_per_question_degradation(bank):
    items = [
        score(q, {"latency_ms": ms, "degraded": ms > 2}, k=1)
        for q, ms in zip(list(bank.values())[:4], [0, 2, 3, 12], strict=True)
    ]
    summary = summarize(items)
    assert summary["latency_ms"] == {
        "n": 4,
        "not_emitted": 0,
        "not_applicable": 0,
        "p50": 2,
        "p90": 12,
    }
    assert summary["degraded"]["rate"] == 0.5


@pytest.mark.parametrize(
    "bad",
    [{"degraded": "false"}, {"latency_ms": -1}, {"latency_ms": float("nan")}, {"ranked_ids": "h1"}],
)
def test_invalid_observation_is_not_silently_coerced(bank, bad):
    with pytest.raises(ValueError):
        score(bank["q01"], bad, k=1)


def test_offline_ledger_is_deterministic_and_pairable(tmp_path, monkeypatch, bank):
    monkeypatch.setenv("HOME", str(tmp_path / "absent-home"))
    first, second = tmp_path / "one", tmp_path / "two"
    for path in (first, second):
        monkeypatch.setattr("sys.argv", ["replay", str(path), "--seed", "17"])
        ledger.main()
    assert not (tmp_path / "absent-home").exists()
    assert {p.name for p in first.iterdir()} == {"manifest.json", "summary.json", "items.jsonl"}
    for path in first.iterdir():
        assert path.read_bytes() == (second / path.name).read_bytes()
    manifest = json.loads((first / "manifest.json").read_text())
    assert manifest["seed"] == 17 and manifest["k"] == 2
    assert manifest["tier"] == "fixture" and manifest["arm"] == "scripted"
    assert manifest["mode"] == "offline_replay"
    assert manifest["baseline_commit"] == "fdae74303091cd47f55791b9112d1ce98f8a7f00"
    assert manifest["fixture_sha256"] == cases.load_fixture()[1]
    rows = [json.loads(line) for line in (first / "items.jsonl").read_text().splitlines()]
    assert len(rows) == len(bank) and {r["id"] for r in rows} == bank.keys()
    assert all("query" not in r for r in rows)
    summary = json.loads((first / "summary.json").read_text())
    assert summary == summarize(rows)
    assert summary["span_hit_unconditional_at_k"]["rate"] == 4 / 21
    assert summary["latency_ms"]["p50"] == "not_emitted"
    with pytest.raises(FileExistsError):
        ledger.main()


def test_incomplete_pair_cannot_publish(tmp_path):
    output = tmp_path / "run"
    with pytest.raises(ValueError, match="IDs"):
        ledger.write_run(
            output, {}, seed=1, tier="fixture", arm="test", baseline_commit=ledger.BASELINE, k=2
        )
    assert not output.exists()


def test_replay_refuses_symlink(tmp_path, monkeypatch):
    (tmp_path / "replay.json").symlink_to(cases.FIXTURE / "replay.json")
    monkeypatch.setattr(cases, "FIXTURE", tmp_path)
    with pytest.raises(ValueError, match="regular fixture"):
        cases.load_replay()


def test_two_scripted_arms_pair_on_question_not_rank_or_result(tmp_path):
    responses = cases.load_replay()
    runs = []
    for label in ("a", "b"):
        target = tmp_path / label
        ledger.write_run(
            target,
            responses,
            seed=42,
            tier="fixture",
            arm=label,
            baseline_commit=ledger.BASELINE,
            k=2,
        )
        manifest = json.loads((target / "manifest.json").read_text())
        rows = [json.loads(line) for line in (target / "items.jsonl").read_text().splitlines()]
        runs.append((manifest, {row["id"]: row["hit_at_k"] for row in rows}))
        responses["q01"] = {"ranked_ids": []}
    (left, hits_a), (right, hits_b) = runs
    assert left["arm"] != right["arm"] and left["responses_sha256"] != right["responses_sha256"]
    for key in ("fixture_sha256", "baseline_commit", "schema", "seed", "k"):
        assert left[key] == right[key]
    assert hits_a.keys() == hits_b.keys()
    assert [key for key in hits_a if hits_a[key] != hits_b[key]] == ["q01"]
