"""Pair a read-only fleet CLI arm with the recall kernel. The live binary is not called."""

from __future__ import annotations

import json
import socket
from pathlib import Path

from eval.banks.split import split_of
from eval.tool.__main__ import main as tool_main
from eval.tool.arms import validate_arm
from eval.tool.fake_fleet import main as fake_main
from eval.tool.fleet import FleetPair
from eval.tool.runner import run_questions

FLEET = {
    "name": "fleet-recall",
    "fleet": "recall",
    "memory": False,
    "bm25s": False,
    "qdrant": False,
    "multihop": False,
    "fusion": "fill",
    "weights": {},
    "rerank": False,
}
KERNEL = {
    "name": "kernel",
    "memory": True,
    "bm25s": False,
    "qdrant": False,
    "multihop": False,
    "fusion": "fill",
    "weights": {},
    "rerank": False,
}


def test_fleet_arm_accepts_a_cli_command_without_a_kernel_channel() -> None:
    arm = validate_arm(dict(FLEET))
    assert arm["fleet"] == "recall"
    assert arm["memory"] is False
    try:
        validate_arm(
            {
                "name": "empty",
                "memory": False,
                "bm25s": False,
                "qdrant": False,
                "fusion": "fill",
                "rerank": False,
            }
        )
    except ValueError as exc:
        assert str(exc) == "invalid_arm"
    else:
        raise AssertionError("empty arm")


def test_fake_cli_does_not_open_a_socket(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "bank"
    _write_bank(root)
    monkeypatch.setenv("EVAL_FLEET_BANK", str(root))
    monkeypatch.setattr(socket, "socket", _refuse_socket)
    lines: list[str] = []
    monkeypatch.setattr("sys.stdout", _Collect(lines))
    assert fake_main(["recall", "filaments", "--limit", "10"]) == 0
    payload = json.loads("".join(lines))
    assert payload["ok"] is True
    assert payload["results"][0]["eval_id"] == "mem:other-new"
    assert "evening card" not in "".join(lines)


def test_live_binary_name_is_refused_without_fleet_live(tmp_path: Path) -> None:
    root = tmp_path / "bank"
    _write_bank(root)
    code = tool_main(
        [
            "run",
            "--backend",
            "fleet",
            "--bank",
            str(root),
            "--arms",
            str(_arms(tmp_path)),
            "--out",
            str(tmp_path / "out"),
            "--fleet-arg",
            "memfw-fleet",
        ]
    )
    assert code == 2


def test_pair_reports_exclusive_ids_and_an_unset_latency_target(tmp_path: Path) -> None:
    root = tmp_path / "bank"
    _write_bank(root)
    hit_id = _dev("fleet-hit")
    miss_id = _dev("fleet-miss")
    stub = _stub(
        tmp_path,
        {
            "filaments": [],
            "evening card": ["mem:alias-0000-new"],
        },
    )
    summary = run_questions(
        [
            _question(hit_id, "filaments", ["mem:other-new"], "ordinary"),
            _question(miss_id, "where is the evening card", ["mem:alias-0000-new"], "alias"),
        ],
        [FLEET, KERNEL],
        FleetPair(root, ["python3", stub], live=False),
        split="dev",
        k=10,
        results_dir=tmp_path / "out",
        bank_version="inline",
    )
    assert summary["schema"] == "eval-fleet-arm-v1"
    exclusive = summary["exclusive"]
    assert exclusive["kernel_only"] == 1
    assert exclusive["fleet_only"] == 1
    gate = summary["gate"]
    assert gate["hit_at_10"] == "pass"
    assert gate["latency"] == "target_unset"
    assert gate["met"] is False
    text = (tmp_path / "out" / "summary.json").read_text(encoding="utf-8")
    assert "evening card" not in text
    assert hit_id not in text
    assert miss_id not in text
    items = (tmp_path / "out" / "items.jsonl").read_text(encoding="utf-8")
    assert hit_id in items
    assert miss_id in items
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == "eval-fleet-arm-v1"
    assert all("/Users/" not in json.dumps(row) for row in manifest["adapters"])


def test_latency_ratio_is_a_caller_input(tmp_path: Path) -> None:
    root = tmp_path / "bank"
    _write_bank(root)
    question_id = _dev("fleet-fast")
    stub = _stub(tmp_path, {"filaments": []})
    summary = run_questions(
        [_question(question_id, "filaments", ["mem:other-new"], "ordinary")],
        [FLEET, KERNEL],
        FleetPair(root, ["python3", stub], live=False, latency_ratio=0.5),
        split="dev",
        k=10,
        clock=_clock(fleet_retrieve=0.020, kernel_retrieve=0.002),
    )
    assert summary["gate"]["latency"] == "pass"
    assert summary["gate"]["met"] is True
    slow = run_questions(
        [_question(question_id, "filaments", ["mem:other-new"], "ordinary")],
        [FLEET, KERNEL],
        FleetPair(root, ["python3", stub], live=False, latency_ratio=0.5),
        split="dev",
        k=10,
        clock=_clock(fleet_retrieve=0.002, kernel_retrieve=0.020),
    )
    assert slow["gate"]["latency"] == "fail"
    assert slow["gate"]["met"] is False


def test_broken_cli_degrades_and_keeps_the_kernel_hit(tmp_path: Path) -> None:
    root = tmp_path / "bank"
    _write_bank(root)
    question_id = _dev("fleet-broken")
    stub = tmp_path / "broken.py"
    stub.write_text("print('not-json')\n", encoding="utf-8")
    summary = run_questions(
        [_question(question_id, "filaments", ["mem:other-new"], "ordinary")],
        [FLEET, KERNEL],
        FleetPair(root, ["python3", str(stub)], live=False),
        split="dev",
        k=10,
    )
    assert summary["arms"]["fleet-recall"]["degraded"]["reasons"]["fleet_unavailable"] == 1
    assert summary["arms"]["kernel"]["hit_at_10"] == 1
    assert summary["exclusive"]["kernel_only"] == 1


def test_search_id_and_unmapped_path(tmp_path: Path) -> None:
    root = tmp_path / "bank"
    _write_bank(root)
    question_id = _dev("fleet-search")
    stub = tmp_path / "search.py"
    stub.write_text(
        "import json,sys\n"
        "print(json.dumps({'ok': True, 'degraded': [], 'results': ["
        "{'id': 'mem:other-new'}, {'path': 'notes/private.md'}]}))\n",
        encoding="utf-8",
    )
    arm = {**FLEET, "name": "fleet-search", "fleet": "search"}
    summary = run_questions(
        [_question(question_id, "filaments", ["mem:other-new"], "ordinary")],
        [arm, KERNEL],
        FleetPair(root, ["python3", str(stub)], live=False),
        split="dev",
        k=10,
    )
    assert summary["arms"]["fleet-search"]["hit_at_10"] == 1
    assert summary["arms"]["fleet-search"]["degraded"]["reasons"]["fleet_unmapped"] == 1


def test_dev_split_does_not_retrieve_held_out(tmp_path: Path) -> None:
    root = tmp_path / "bank"
    _write_bank(root)
    held = _held("fleet-held")
    calls = tmp_path / "calls"
    stub = tmp_path / "count.py"
    stub.write_text(
        "from pathlib import Path\n"
        f"Path({str(calls)!r}).write_text('called', encoding='utf-8')\n"
        'print(\'{"ok": true, "degraded": [], "results": []}\')\n',
        encoding="utf-8",
    )
    run_questions(
        [_question(held, "filaments", ["mem:other-new"], "ordinary")],
        [FLEET, KERNEL],
        FleetPair(root, ["python3", str(stub)], live=False),
        split="dev",
        k=10,
    )
    assert not calls.exists()


class _Collect:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines

    def write(self, text: str) -> int:
        self.lines.append(text)
        return len(text)


def _refuse_socket(*_args, **_kwargs):
    raise AssertionError("socket")


def _dev(prefix: str) -> str:
    return _split_id(prefix, "dev")


def _held(prefix: str) -> str:
    return _split_id(prefix, "held-out")


def _split_id(prefix: str, split: str) -> str:
    number = 0
    while number < 10000:
        candidate = f"{prefix}-{number}"
        if split_of(candidate) == split:
            return candidate
        number += 1
    raise AssertionError(split)


def _question(question_id: str, query: str, gold: list[str], category: str) -> dict:
    return {
        "id": question_id,
        "query": query,
        "category": category,
        "gt_memory": gold,
        "gt_notes": [],
        "gt_conversations": [],
    }


def _clock(fleet_retrieve: float, kernel_retrieve: float):
    times = [
        0.0,
        0.0,
        0.0,
        fleet_retrieve,
        fleet_retrieve,
        fleet_retrieve,
        fleet_retrieve,
        fleet_retrieve + kernel_retrieve,
        fleet_retrieve + kernel_retrieve,
        fleet_retrieve + kernel_retrieve,
    ]
    cursor = {"n": 0}

    def now() -> float:
        value = times[cursor["n"]]
        cursor["n"] += 1
        return value

    return now


def _stub(root: Path, mapping: dict[str, list[str]]) -> str:
    path = root / "stub.py"
    path.write_text(
        "import json, sys\n"
        f"mapping = {mapping!r}\n"
        "query = sys.argv[sys.argv.index('recall') + 1]\n"
        "found = []\n"
        "for needle, ids in mapping.items():\n"
        "    if needle in query:\n"
        "        found = ids\n"
        "print(json.dumps({'ok': True, 'degraded': [], "
        "'results': [{'eval_id': item, 'source': 'memory'} for item in found]}))\n",
        encoding="utf-8",
    )
    return str(path)


def _arms(root: Path) -> Path:
    path = root / "arms.json"
    path.write_text(json.dumps([FLEET, KERNEL]), encoding="utf-8")
    return path


def _write_bank(root: Path) -> None:
    vault = root / "vault"
    vault.mkdir(parents=True)
    (vault / "alias.md").write_text(
        "---\n"
        "id: mem:alias-0000-new\n"
        "status: current\n"
        "---\n"
        "# Cinder Spiral\n"
        "Cinder Spiral keeps four coils.\n",
        encoding="utf-8",
    )
    (vault / "other.md").write_text(
        "---\nid: mem:other-new\nstatus: current\n---\n# Other\nOther uses 9 filaments.\n",
        encoding="utf-8",
    )
    (root / "aliases.json").write_text('{"items": []}\n', encoding="utf-8")
