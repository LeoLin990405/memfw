"""070-N18: an object holding ``_key`` or ``_data`` (either one) is an encrypted envelope.

Contract typeless-ingest-v1 §4.2 (Leo 2026-11-25, 070-N18): such objects are ignored as a
whole and never rendered into the ``[audio_context]`` summary or candidate body.
Synthetic ``tmp_path`` SQLite fixtures only; no real Typeless store is touched.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from memfw.history.sources.typeless import (
    READER,
    _is_encrypted_mapping,
    _parse_audio_context,
    memory_candidates_from_records,
)

# Marker strings built at runtime so nothing secret-shaped sits in source.
K = "KEYMARK" + "x7Q"
D = "DATAMARK" + "z9W"


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    import os

    for name in list(os.environ):
        if name.startswith(("MEMFW_", "FLEET_MEMORY_")):
            monkeypatch.delenv(name, raising=False)
    return home


SCHEMA = """
CREATE TABLE history_v2 (
    id TEXT PRIMARY KEY,
    refined_text TEXT,
    created_at TEXT,
    audio_context TEXT,
    status TEXT
);
"""


def _read(tmp_path: Path, rows: list[tuple[str, Any]]) -> list[str]:
    root = tmp_path / "typeless_root"
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(root / "typeless.db")
    try:
        conn.executescript(SCHEMA)
        for i, (text, ctx) in enumerate(rows):
            conn.execute(
                "INSERT INTO history_v2 (id, refined_text, created_at, audio_context, status) "
                "VALUES (?, ?, ?, ?, ?)",
                (f"rec-{i}", text, f"2026-11-22T02:{i:02d}:00Z", ctx, "completed"),
            )
        conn.commit()
    finally:
        conn.close()
    records = [r for loc in READER.sessions(root) for r in READER.read(loc)]
    candidates = memory_candidates_from_records(records)
    blob = json.dumps(candidates, ensure_ascii=False)
    assert K not in blob and D not in blob
    return [r.text for r in records]


# --- unit: envelope predicate -------------------------------------------------

@pytest.mark.parametrize(
    "mapping",
    [
        {"_key": K},
        {"_data": D},
        {"_key": ""},
        {"_data": None},
        {"_key": K, "_data": D},
        {"_encrypted": True},
        {"encrypted": True},
        {"_v": 1, "_type": "json", "_data": D},
    ],
)
def test_envelope_detected(mapping: dict[str, Any]) -> None:
    assert _is_encrypted_mapping(mapping) is True


@pytest.mark.parametrize(
    "mapping",
    [{}, {"app": "Notes"}, {"key": K, "data": D}, {"_encrypted": False, "app": "Notes"}],
)
def test_plain_mapping_not_envelope(mapping: dict[str, Any]) -> None:
    assert _is_encrypted_mapping(mapping) is False


# --- unit: audio_context parsing ---------------------------------------------

@pytest.mark.parametrize(
    "ctx",
    [
        {"_key": K},
        {"_data": D},
        {"_key": K, "cwd": "/tmp/w/proj", "app": "Notes"},
        {"_data": D, "app": "Notes"},
        {"_key": ""},
    ],
)
def test_top_level_single_key_envelope_ignored(ctx: dict[str, Any]) -> None:
    assert _parse_audio_context(json.dumps(ctx)) == ("", "", "")


@pytest.mark.parametrize(
    "ctx",
    [
        {"app": "Notes", "env": {"_key": K, "note": "n"}},
        {"app": "Notes", "env": {"_data": D}},
        {"app": "Notes", "items": [{"_key": K}, "ok"]},
        {"app": "Notes", "items": [{"x": {"_data": D}}]},
    ],
)
def test_nested_single_key_envelope_stripped(ctx: dict[str, Any]) -> None:
    triple = _parse_audio_context(json.dumps(ctx))
    summary = triple[2]
    assert "Notes" in summary
    _clean(triple)
    assert "note" not in summary


@pytest.mark.parametrize(
    "ctx",
    [[{"_key": K}, {"app": "Mail"}], [{"_data": D}, {"app": "Mail"}]],
)
def test_list_with_single_key_envelope(ctx: list[Any]) -> None:
    triple = _parse_audio_context(json.dumps(ctx))
    assert "Mail" in triple[2]
    _clean(triple)


@pytest.mark.parametrize(
    "raw",
    [
        json.dumps(json.dumps({"_key": K})),
        json.dumps(json.dumps({"_data": D})),
        json.dumps(json.dumps({"_encrypted": True, "_data": D})),
        json.dumps({"app": "Notes", "blob": json.dumps({"_key": K})}),
        json.dumps({"app": "Notes", "blob": json.dumps({"_data": D})}),
        json.dumps([json.dumps({"_key": K}), "ok"]),
    ],
)
def test_json_string_form_envelope_ignored(raw: str) -> None:
    _clean(_parse_audio_context(raw))


def test_plain_json_still_rendered() -> None:
    cwd, project, summary = _parse_audio_context(
        json.dumps({"cwd": "/tmp/w/proj", "app": "Notes", "meta": {"key": "k1", "data": "d1"}})
    )
    assert cwd == "/tmp/w/proj"
    assert project == "proj"
    assert "Notes" in summary and "k1" in summary and "d1" in summary


def test_plain_json_string_literal_still_rendered() -> None:
    assert _parse_audio_context(json.dumps("hello there"))[2] == "hello there"
    assert "x" in _parse_audio_context(json.dumps({"app": "Notes", "s": "{x"}))[2]


# --- end to end: reader + candidates -----------------------------------------

def test_reader_end_to_end(tmp_path: Path) -> None:
    texts = _read(
        tmp_path,
        [
            ("Only key.", json.dumps({"_key": K, "app": "Notes"})),
            ("Only data.", json.dumps({"_data": D})),
            ("Nested.", json.dumps({"app": "Notes", "env": {"_key": K}})),
            ("Listed.", json.dumps({"app": "Notes", "items": [{"_data": D}]})),
            ("Stringified.", json.dumps({"app": "Notes", "blob": json.dumps({"_key": K})})),
            ("Both keys.", json.dumps({"_key": K, "_data": D})),
            ("Flagged.", json.dumps({"_encrypted": True, "_data": D})),
            (json.dumps({"_key": K}), None),
            (json.dumps({"_data": D}), None),
            ("Plain.", json.dumps({"app": "Mail"})),
        ],
    )
    assert texts == [
        "Only key.",
        "Only data.",
        "Nested.\n[audio_context] app: Notes",
        "Listed.\n[audio_context] app: Notes",
        "Stringified.\n[audio_context] app: Notes",
        "Both keys.",
        "Flagged.",
        "Plain.\n[audio_context] app: Mail",
    ]


# --- review round: I1 / I2 / I3 ----------------------------------------------

def _clean(triple: tuple[str, str, str]) -> None:
    joined = "\n".join(triple)
    assert K not in joined and D not in joined


_DD = json.dumps  # shorthand

LEAK_FORMS = [
    # I1: cwd / project taken from an envelope-bearing string
    _DD({"cwd": _DD({"_key": K}), "x": 1}),
    _DD({"project": _DD({"_data": D}), "x": 1}),
    _DD({"workspace": _DD([{"_key": K}]), "app": "Notes"}),
    _DD({"cwd": _DD(_DD({"_data": D})), "app": "Notes"}),
    # I2: array strings, double/triple encoding, nested inside lists
    _DD({"note": _DD([{"_key": K}])}),
    _DD({"note": _DD(_DD({"_key": K}))}),
    _DD({"note": _DD(_DD(_DD({"_data": D})))}),
    _DD({"note": _DD({"inner": {"_data": D}})}),
    _DD({"note": _DD({"inner": _DD([1, {"_key": K}])})}),
    _DD([_DD([{"_key": K}]), "ok"]),
    _DD(_DD([{"_key": K}])),
    _DD(_DD(_DD({"_key": K}))),
    _DD(_DD({"a": [{"_data": D}]})),
]


@pytest.mark.parametrize("raw", LEAK_FORMS)
def test_review_forms_never_leak(raw: str) -> None:
    _clean(_parse_audio_context(raw))


def test_review_cwd_falls_back_past_envelope_value() -> None:
    cwd, project, summary = _parse_audio_context(
        _DD({"cwd": _DD({"_key": K}), "workspace": "/tmp/w/proj", "app": "Notes"})
    )
    assert cwd == "/tmp/w/proj"
    assert project == "proj"
    assert "Notes" in summary
    _clean((cwd, project, summary))


def test_review_plain_forms_still_rendered() -> None:
    cwd, project, summary = _parse_audio_context(
        _DD({"cwd": "/tmp/w/proj", "note": _DD([1, 2, "three"]), "app": "Notes"})
    )
    assert cwd == "/tmp/w/proj" and project == "proj"
    assert "three" in summary and "Notes" in summary
    assert "three" in _parse_audio_context(_DD(_DD(["three"])))[2]
    assert "inner" in _parse_audio_context(_DD({"n": _DD(_DD({"inner": "v"}))}))[2]


def test_review_reader_end_to_end(tmp_path: Path) -> None:
    rows: list[tuple[str, Any]] = [(f"Row {i}.", raw) for i, raw in enumerate(LEAK_FORMS)]
    rows += [
        (_DD([{"_key": K}]), None),
        (_DD(_DD({"_data": D})), None),
        (_DD({"a": {"_key": K}}), None),
        ("Plain cwd.", _DD({"cwd": "/tmp/w/proj", "note": _DD(["three"])})),
        (_DD(["plain", "array"]), None),
    ]
    texts = _read(tmp_path, rows)  # _read asserts candidates JSON has no marker
    joined = "\n".join(texts)
    assert K not in joined and D not in joined
    assert "Plain cwd.\n[audio_context] cwd: /tmp/w/proj" in texts[-2]
    assert "three" in texts[-2]
    assert texts[-1] == _DD(["plain", "array"])
    assert len(texts) == len(LEAK_FORMS) + 2
