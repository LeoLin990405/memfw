"""fix080/evalsrc: scope counts given as None, and empty / None channel names.

Contract source-split-report-v1 §5.1 and §6 (fourth and fifth bullets).
All data here is made up.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from eval.tool.runner import run_questions
from eval.tool.sources import question_split, scope_breakdown

COUNTS = ("hit_count", "candidate_count")
QUESTION = {"id": "ordinary-0001", "gt_memory": ["mem:a"]}


def _row(**over):
    row = {"source": "fts", "status": "ok", "reason": "", "candidate_count": 2, "hit_count": 1}
    row.update(over)
    return row


def _providers(split):
    return {name: counts for entry in split.values() for name, counts in entry["providers"].items()}


# -- §6 fourth bullet + §5.1: an explicit None count is rejected ------------


@pytest.mark.parametrize("field", COUNTS)
def test_scope_breakdown_explicit_none_count_raises(field):
    with pytest.raises(ValueError) as info:
        scope_breakdown([_row(**{field: None})])
    assert str(info.value) == "scope"


@pytest.mark.parametrize("field", COUNTS)
def test_question_split_explicit_none_count_raises(field):
    channel = {"name": "memory", "hits": [], "scope": [_row(**{field: None})]}
    with pytest.raises(ValueError) as info:
        question_split(QUESTION, [channel], [])
    assert str(info.value) == "scope"


@pytest.mark.parametrize("field", COUNTS)
@pytest.mark.parametrize("value", [0, 1, 7])
def test_valid_counts_still_accepted(field, value):
    out = scope_breakdown([_row(**{field: value})])
    assert out["memory"][field] == value
    assert out["memory"]["status"] == "ok"


@pytest.mark.parametrize("field", COUNTS)
def test_missing_count_key_still_counts_zero(field):
    row = _row()
    del row[field]
    assert scope_breakdown([row])["memory"][field] == 0


@pytest.mark.parametrize("field", COUNTS)
def test_attribute_none_count_is_absent(field):
    # §5.1: for attribute rows only ``value is not None`` is checked.
    attrs = {"source": "fts", "status": "ok", "reason": "", "candidate_count": 2, "hit_count": 1}
    attrs[field] = None
    assert scope_breakdown([SimpleNamespace(**attrs)])["memory"][field] == 0


def test_question_split_attribute_none_count_is_absent():
    row = SimpleNamespace(
        source="fts", status="ok", reason="", candidate_count=None, hit_count=None
    )
    split = question_split(QUESTION, [{"name": "memory", "hits": [], "scope": [row]}], [])
    assert split["memory"]["providers"] == {"fts": {"ok": 1}}
    assert split["memory"]["candidates"] == 0


# -- §6 fifth bullet: an empty or None channel name is recorded as invalid ---


# "", blank, None and True all leaked before the fix ("unnamed", "None",
# "True"); 5 and ["memory"] were already invalid and guard against regressions.
@pytest.mark.parametrize(
    "name",
    ["", "   ", None, True, b"memory", 5, ["memory"]],
    ids=["empty", "blank", "none", "true", "bytes", "int", "list"],
)
def test_bad_channel_name_recorded_invalid(name):
    split = question_split(QUESTION, [{"name": name, "hits": [{"id": "mem:a"}]}], [])
    providers = _providers(split)
    assert providers and set(providers) == {"invalid"}
    for entry in split.values():
        assert not {"None", "unnamed", ""} & set(entry["providers"])


def test_missing_channel_name_recorded_invalid():
    split = question_split(QUESTION, [{"hits": [{"id": "mem:a"}]}], [])
    assert set(_providers(split)) == {"invalid"}


@pytest.mark.parametrize("name", ["memory", "bm25s", "qdrant", "notes-fts", "conv_x", "Vault2"])
def test_valid_channel_name_kept(name):
    split = question_split(QUESTION, [{"name": name, "hits": [{"id": "mem:a"}]}], [])
    assert set(_providers(split)) == {name}


def test_padded_valid_channel_name_kept_stripped():
    split = question_split(QUESTION, [{"name": " bm25s ", "hits": [{"id": "mem:a"}]}], [])
    assert set(_providers(split)) == {"bm25s"}


ARM = {
    "name": "solo",
    "memory": True,
    "bm25s": False,
    "qdrant": False,
    "multihop": False,
    "fusion": "fill",
    "weights": {},
    "rerank": False,
}


class _Nameless:
    def __init__(self, name):
        self.name = name

    def retrieve(self, q, arm):
        return [{"name": self.name, "hits": [{"id": "mem:gold-0"}]}]


@pytest.mark.parametrize("name", ["", None], ids=["empty", "none"])
def test_run_questions_records_bad_channel_name_as_invalid(name):
    question = {
        "id": "ordinary-0001",
        "category": "ordinary",
        "query": "synthetic question",
        "intent": "lookup",
        "gt_memory": ["mem:gold-0"],
        "gt_notes": [],
        "gt_conversations": [],
        "gt_old": [],
        "tags": ["ordinary"],
    }
    summary = run_questions([question], [ARM], _Nameless(name), split="all", k=10)
    statuses = summary["by_source"]["other"]["solo"]["source_statuses"]
    assert statuses == {"invalid": {"ok": 1}}
    for category in ("memory", "notes", "conversations"):
        assert "invalid" not in summary["by_source"][category]["solo"]["source_statuses"]
