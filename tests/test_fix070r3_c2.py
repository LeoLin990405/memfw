"""fix070r3 C2 (070-N18): deep JSON encoding is not by itself an encrypted envelope.

Contract typeless-ingest-v1 §4.2: plaintext objects/strings are rendered, only empty
values and nested encrypted content are filtered; an envelope (``_encrypted``/
``encrypted`` true, or either ``_key`` / ``_data`` present) is ignored at any depth.
Synthetic ``tmp_path`` SQLite fixtures only; no real Typeless store is touched.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from memfw.history.sources.typeless import (
    READER,
    _parse_audio_context,
    memory_candidates_from_records,
)

# Marker strings built at runtime so nothing secret-shaped sits in source.
K = "KEYMARK" + "c2Q"
D = "DATAMARK" + "c2W"
E = "ENCMARK" + "c2E"
PLAIN = "plainmarker" + "c2"

DEPTHS = (5, 6, 8)


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdgc"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for name in list(os.environ):
        if name.startswith(("MEMFW_", "FLEET_MEMORY_")):
            monkeypatch.delenv(name, raising=False)
    return home


def _enc(value: Any, levels: int) -> str:
    """JSON-encode ``value`` ``levels`` times (1 = plain ``json.dumps``)."""

    out = json.dumps(value)
    for _ in range(levels - 1):
        out = json.dumps(out)
    return out


def _clean(triple: tuple[str, str, str]) -> None:
    joined = "\n".join(triple)
    for marker in (K, D, E):
        assert marker not in joined


PLAIN_VALUES: list[Any] = [
    {"note": PLAIN, "app": "Notes"},
    PLAIN,
    [PLAIN, "ok"],
]

ENVELOPES: list[Any] = [
    {"_key": K},
    {"_data": D},
    {"_encrypted": True, "payload": E},
    {"encrypted": True, "payload": E},
    {"wrap": {"_key": K}},
    [{"_data": D}],
]


# --- counter-examples: legit deep plaintext is kept --------------------------

@pytest.mark.parametrize("levels", DEPTHS)
@pytest.mark.parametrize("value", PLAIN_VALUES, ids=["obj", "str", "list"])
def test_deep_plaintext_top_level_kept(levels: int, value: Any) -> None:
    triple = _parse_audio_context(_enc(value, levels))
    assert PLAIN in triple[2]


@pytest.mark.parametrize("levels", DEPTHS)
@pytest.mark.parametrize("value", PLAIN_VALUES, ids=["obj", "str", "list"])
def test_deep_plaintext_nested_field_kept(levels: int, value: Any) -> None:
    raw = json.dumps({"cwd": "/tmp/w/proj", "app": "Mail", "blob": _enc(value, levels)})
    cwd, project, summary = _parse_audio_context(raw)
    assert cwd == "/tmp/w/proj" and project == "proj"
    assert "Mail" in summary and PLAIN in summary


@pytest.mark.parametrize("levels", DEPTHS)
def test_deep_plaintext_cwd_kept(levels: int) -> None:
    deep_cwd = _enc("/tmp/w/" + PLAIN, levels)
    cwd, _project, summary = _parse_audio_context(json.dumps({"cwd": deep_cwd}))
    assert PLAIN in cwd and PLAIN in summary


# --- safety: envelopes at the same depths are still dropped ------------------

@pytest.mark.parametrize("levels", DEPTHS)
@pytest.mark.parametrize("env", ENVELOPES)
def test_deep_envelope_top_level_dropped(levels: int, env: Any) -> None:
    triple = _parse_audio_context(_enc(env, levels))
    _clean(triple)
    assert triple == ("", "", "")


@pytest.mark.parametrize("levels", DEPTHS)
@pytest.mark.parametrize("env", ENVELOPES)
def test_deep_envelope_nested_dropped(levels: int, env: Any) -> None:
    for field in ("blob", "cwd", "project", "workspace"):
        raw = json.dumps({field: _enc(env, levels), "app": "Notes"})
        triple = _parse_audio_context(raw)
        _clean(triple)
        assert "Notes" in triple[2]


@pytest.mark.parametrize("levels", DEPTHS)
def test_deep_envelope_beside_plaintext(levels: int) -> None:
    mixed = [PLAIN, {"inner": _enc({"_key": K}, 2)}]
    raw = json.dumps({"app": "Notes", "blob": _enc(mixed, levels)})
    triple = _parse_audio_context(raw)
    _clean(triple)
    assert "Notes" in triple[2]


# --- end to end: reader + candidates -----------------------------------------

def _read(tmp_path: Path, rows: list[tuple[str, Any]]) -> tuple[list[str], str]:
    root = tmp_path / "typeless_root"
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(root / "typeless.db")
    try:
        conn.executescript(
            "CREATE TABLE history_v2 (id TEXT PRIMARY KEY, refined_text TEXT, "
            "created_at TEXT, audio_context TEXT, status TEXT);"
        )
        for i, (text, ctx) in enumerate(rows):
            conn.execute(
                "INSERT INTO history_v2 VALUES (?, ?, ?, ?, ?)",
                (f"rec-{i}", text, f"2026-11-22T03:{i:02d}:00Z", ctx, "completed"),
            )
        conn.commit()
    finally:
        conn.close()
    records = [r for loc in READER.sessions(root) for r in READER.read(loc)]
    blob = json.dumps(
        [(r.text, r.cwd, r.project) for r in records]
        + memory_candidates_from_records(records),
        ensure_ascii=False,
    )
    return [r.text for r in records], blob


def test_reader_end_to_end(tmp_path: Path) -> None:
    rows: list[tuple[str, Any]] = []
    for levels in DEPTHS:
        for env in ENVELOPES:
            rows.append((f"Env {levels}.", _enc(env, levels)))
            rows.append((f"Nested {levels}.", json.dumps({"app": "Notes", "b": _enc(env, levels)})))
            rows.append((_enc(env, levels), None))  # envelope as refined_text: row dropped
    plain_rows = [(f"Plain {levels}.", _enc(PLAIN_VALUES[0], levels)) for levels in DEPTHS]
    plain_rows += [(_enc(PLAIN, levels), None) for levels in DEPTHS]
    texts, blob = _read(tmp_path, rows + plain_rows)
    for marker in (K, D, E):
        assert marker not in blob
    plain_texts = [t for t in texts if PLAIN in t]
    assert len(plain_texts) == 2 * len(DEPTHS)
    for levels in DEPTHS:
        assert any(t.startswith(f"Plain {levels}.\n[audio_context] ") for t in plain_texts)
    assert PLAIN in blob


# --- bounded scan: typeless-ingest-v1 §4.2 解码层数 (Leo 2026-11-26) -------------

import logging  # noqa: E402
import time  # noqa: E402

from memfw.history.sources import typeless as _tl  # noqa: E402

_LOGGER = "memfw.history.sources.typeless"
EMPTY = ("", "", "")


def _limits(caplog: pytest.LogCaptureFixture, field: str = "audio_context") -> list[str]:
    return [
        getattr(r, "limit", "")
        for r in caplog.records
        if getattr(r, "reason", "") == "audio_context_too_deep"
        and getattr(r, "field", "") == field
    ]


def test_contract_constants() -> None:
    assert _tl.AUDIO_CONTEXT_TOO_DEEP == "audio_context_too_deep"
    assert _tl._MAX_ENVELOPE_DECODE_DEPTH == 64


def test_max_real_encoding_levels_within_input_cap() -> None:
    # Each re-encoding at least doubles the backslashes, so 64 real levels would need
    # ~2**64 chars; the deepest encoding that fits the 64K input cap must be kept.
    value: Any = PLAIN
    levels = 0
    while len(nxt := json.dumps(value)) <= _tl.MAX_AUDIO_CONTEXT_INPUT_CHARS:
        value, levels = nxt, levels + 1
    assert 8 < levels < _tl._MAX_ENVELOPE_DECODE_DEPTH
    t0 = time.perf_counter()
    assert _tl._contains_envelope(value) is False
    assert _parse_audio_context(value)[2]  # kept (escapes fill the 1024-char summary)
    assert time.perf_counter() - t0 < 2.0


CAP = 6  # stands in for 64: same code path, physically constructible input


@pytest.mark.parametrize("value", PLAIN_VALUES, ids=["obj", "str", "list"])
def test_exactly_cap_levels_kept_cap_plus_one_dropped(
    value: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    monkeypatch.setattr(_tl, "_MAX_ENVELOPE_DECODE_DEPTH", CAP)
    assert PLAIN in _parse_audio_context(_enc(value, CAP))[2]
    assert _limits(caplog) == []
    assert _parse_audio_context(_enc(value, CAP + 1)) == EMPTY
    assert _limits(caplog) == ["decode_depth"]


def test_over_cap_nested_field_drops_whole_audio_context(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    monkeypatch.setattr(_tl, "_MAX_ENVELOPE_DECODE_DEPTH", CAP)
    # outer object = 1 load; field encoded CAP-1 times -> CAP loads total: kept
    ok = json.dumps({"cwd": "/tmp/w/proj", "app": "Notes", "b": _enc(PLAIN, CAP - 1)})
    cwd, project, summary = _parse_audio_context(ok)
    assert cwd == "/tmp/w/proj" and project == "proj" and PLAIN in summary
    for value in (PLAIN, {"note": PLAIN}, {"_key": K}):
        raw = json.dumps({"cwd": "/tmp/w/proj", "app": "Notes", "b": _enc(value, CAP)})
        assert _parse_audio_context(raw) == EMPTY  # cwd/project not extracted either
    assert _limits(caplog) == ["decode_depth"] * 3


@pytest.mark.parametrize("depth", [300, 5_000, 30_000])
def test_malicious_deep_brackets_dropped_fast(
    depth: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    deep = "[" * depth + json.dumps({"_key": K}) + "]" * depth
    plain_deep = "[" * depth + json.dumps(PLAIN) + "]" * depth
    raws = [
        json.dumps({"cwd": "/tmp/w/proj", "blob": deep}),
        json.dumps({"cwd": "/tmp/w/proj", "blob": plain_deep}),
        json.dumps(deep),
        json.dumps(plain_deep),
        json.dumps({"app": "Notes", "blob": json.dumps(json.dumps(deep))}),
    ]
    if depth >= 1_000:  # raw top-level brackets: used to raise RecursionError
        raws += [deep, plain_deep]
    t0 = time.perf_counter()
    for raw in raws:
        assert _parse_audio_context(raw) == EMPTY
    assert time.perf_counter() - t0 < 2.0
    limits = _limits(caplog)
    assert len(limits) == len(raws)
    assert set(limits) <= {"nest_depth", "recursion"}
    if depth >= 1_000:
        assert "recursion" in limits


@pytest.mark.parametrize(
    ("attr", "value", "limit"),
    [("_MAX_ENVELOPE_SCAN_ITEMS", 50, "scan_items"), ("_ENVELOPE_WORK_FACTOR", 0, "work_budget")],
)
def test_item_and_work_budgets_drop_whole_audio_context(
    attr: str,
    value: int,
    limit: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    monkeypatch.setattr(_tl, attr, value)
    monkeypatch.setattr(_tl, "_ENVELOPE_WORK_SLACK", 64)
    wide = json.dumps([PLAIN] * 200)
    raw = json.dumps({"cwd": "/tmp/w/proj", "app": "Notes", "b": wide})
    assert _parse_audio_context(raw) == EMPTY
    assert _limits(caplog) == [limit]


def test_reader_survives_too_deep_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    deep = "[" * 5_000 + json.dumps({"_key": K}) + "]" * 5_000
    rows: list[tuple[str, Any]] = [
        ("Before.", json.dumps({"app": "Mail"})),
        ("Raw brackets.", deep),
        ("Raw plain brackets.", "[" * 5_000 + json.dumps(PLAIN) + "]" * 5_000),
        ("Nested brackets.", json.dumps({"cwd": "/tmp/w/proj", "b": deep})),
        ("After.", json.dumps({"cwd": "/tmp/w/proj", "note": _enc(PLAIN, 5)})),
    ]
    t0 = time.perf_counter()
    texts, blob = _read(tmp_path, rows)
    assert time.perf_counter() - t0 < 2.0
    assert texts[:4] == [
        "Before.\n[audio_context] app: Mail",
        "Raw brackets.",
        "Raw plain brackets.",
        "Nested brackets.",
    ]
    assert texts[4].startswith("After.\n[audio_context] cwd: /tmp/w/proj") and PLAIN in texts[4]
    for marker in (K, D, E):
        assert marker not in blob
    assert '"/tmp/w/proj", "proj"' in blob  # only the After row carries cwd/project
    assert blob.count('"/tmp/w/proj", "proj"') == 1
    limits = _limits(caplog)  # rows may be parsed more than once by the reader
    assert len(limits) >= 3 and set(limits) <= {"nest_depth", "recursion"}


def test_refined_text_over_limit_dropped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    monkeypatch.setattr(_tl, "_MAX_ENVELOPE_DECODE_DEPTH", CAP)
    assert _tl._looks_encrypted_text(_enc(PLAIN, CAP)) is False
    assert _tl._looks_encrypted_text(_enc(PLAIN, CAP + 1)) is True
    assert _limits(caplog, "refined_text") == ["decode_depth"]


# --- self-reference / non-shrinking inputs ----------------------------------
# A JSON string literal decodes to at most len - 2 chars (two delimiting quotes,
# escapes never expand), so no input can decode to itself or to an equal-length
# string. The closest cases are chains that shrink by exactly two each step.

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('"\\"x\\""', '"x"'),  # -> '"x"' -> 'x' (plain, stops)
        ('"\\"\\""', '""'),  # -> '""' -> '' (empty, stops)
        ('""', ""),
        ('"[x"', "[x"),  # decodes to malformed JSON: kept as plain text
        ('"{\\"a\\""', '{"a"'),
        ('"\\"\\\\\\"\\\\\\"\\""', '"\\"\\""'),  # 3-step chain to ''
    ],
)
def test_shrinking_chains_terminate(raw: str, expected: str) -> None:
    t0 = time.perf_counter()
    assert _tl._contains_envelope(raw) is False
    assert json.loads(raw) == expected and len(expected) <= len(raw) - 2
    summary = _parse_audio_context(raw)[2]
    assert summary == " ".join(expected.split())
    assert time.perf_counter() - t0 < 2.0


def test_shrinking_chain_ending_in_envelope_dropped() -> None:
    raw = _enc({"_data": D}, 3)
    assert _tl._contains_envelope(raw) is True
    assert _parse_audio_context(raw) == EMPTY
