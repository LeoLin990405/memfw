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
        [(r.text, r.cwd, r.project) for r in records] + memory_candidates_from_records(records),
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
        if getattr(r, "reason", "") == "audio_context_too_deep" and getattr(r, "field", "") == field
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
    assert _limits(caplog) == ["decode_layers"]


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
    assert _limits(caplog) == ["decode_layers"] * 3


NEST = 512  # _MAX_JSON_BRACKET_DEPTH: one expectation on every interpreter


def _nest(depth: int, inner: Any) -> str:
    return "[" * depth + json.dumps(inner) + "]" * depth


def _bracket_forms(depth: int, inner: Any) -> list[str]:
    deep = _nest(depth, inner)
    return [
        deep,  # top-level path
        json.dumps(deep),  # JSON string path
        json.dumps({"app": "Notes", "b": deep}),  # string field path
        json.dumps({"app": "Notes", "b": json.dumps(json.dumps(deep))}),
    ]


def test_bracket_cap_constant() -> None:
    assert _tl._MAX_JSON_BRACKET_DEPTH == NEST
    assert _tl._bracket_depth(_nest(NEST, "x")) == NEST
    assert _tl._bracket_depth(json.dumps(["[[[", {"k": '\\"[[['}])) == 2  # literals skipped


@pytest.mark.parametrize("depth", [257, 300, NEST])
def test_brackets_up_to_cap_kept(depth: int, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    for raw in _bracket_forms(depth, PLAIN):
        assert _parse_audio_context(raw)[2]  # kept on every path
    # envelope object adds one nesting level itself: depth - 1 brackets + {...} = depth
    for raw in _bracket_forms(depth - 1, {"_key": K}):
        triple = _parse_audio_context(raw)
        _clean(triple)
        assert "[[[" not in triple[2]  # envelope inside still dropped
    assert _limits(caplog) == []


@pytest.mark.parametrize("depth", [NEST + 1, 5_000, 30_000])
def test_brackets_over_cap_dropped(depth: int, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    forms = _bracket_forms(depth, PLAIN) + _bracket_forms(depth, {"_key": K})
    t0 = time.perf_counter()
    for raw in forms:
        assert _parse_audio_context(raw) == EMPTY  # whole audio_context, every path
    assert time.perf_counter() - t0 < 2.0
    assert _limits(caplog) == ["nest_depth"] * len(forms)
    assert _tl._looks_encrypted_text(_nest(depth, PLAIN)) is True  # refined_text too


def test_i1_review_repro_257_brackets_kept() -> None:
    deep = "[" * 257 + '"x"' + "]" * 257
    assert _parse_audio_context(json.dumps(deep))[2]  # unwrapped to the list, rendered
    assert _parse_audio_context(json.dumps({"app": "Notes", "b": deep}))[2].startswith(
        "app: Notes; b:"
    )
    assert _parse_audio_context(deep)[2]  # top level, same content: also kept


def test_decode_layers_64_kept_65_dropped() -> None:
    # Real input cannot reach 64 encoding layers: each layer at least doubles the
    # backslashes, so 64 layers need ~2**64 chars (64K input fits ~13). The
    # ``decodes`` argument says how many loads already happened, so starting at 62
    # puts the real boundary (load #64 vs load #65) on a tiny input, no monkeypatch.
    assert _tl._contains_envelope(_enc(PLAIN, 1), 63) is False  # 63 + 1 = 64 loads
    assert _tl._contains_envelope(_enc(PLAIN, 2), 62) is False  # 62 + 2 = 64 loads
    with pytest.raises(_tl._DecodeLimitExceeded) as exc:
        _tl._contains_envelope(_enc(PLAIN, 3), 62)  # 65th load
    assert exc.value.limit == "decode_layers"
    with pytest.raises(_tl._DecodeLimitExceeded):
        _tl._contains_envelope(_enc(PLAIN, 1), 64)
    assert _tl._contains_envelope('"not closed', 64) is False  # load #65 fails: plain text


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
        ("Nested brackets.", json.dumps({"app": "Notes", "b": deep})),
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
    assert len(limits) >= 3 and set(limits) == {"nest_depth"}


def test_refined_text_over_limit_dropped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    monkeypatch.setattr(_tl, "_MAX_ENVELOPE_DECODE_DEPTH", CAP)
    assert _tl._looks_encrypted_text(_enc(PLAIN, CAP)) is False
    assert _tl._looks_encrypted_text(_enc(PLAIN, CAP + 1)) is True
    assert _limits(caplog, "refined_text") == ["decode_layers"]


# --- self-reference / non-shrinking inputs ----------------------------------
# A JSON string literal decodes to at most len - 2 chars (two delimiting quotes,
# escapes never expand), so no input can decode to itself or to an equal-length
# string. The closest cases are chains that shrink by exactly two each step.


@pytest.mark.parametrize(
    ("raw", "expected", "final"),
    [
        ('"\\"x\\""', '"x"', "x"),  # -> '"x"' -> 'x' (plain, stops)
        ('"\\"\\""', '""', ""),  # -> '""' -> '' (empty, stops)
        ('""', "", ""),
        ('"[x"', "[x", "[x"),  # decodes to malformed JSON: kept as plain text
        ('"{\\"a\\""', '{"a"', '{"a"'),
        ('"\\"\\\\\\"\\\\\\"\\""', '"\\"\\""', ""),  # 3-step chain to ''
    ],
)
def test_shrinking_chains_terminate(raw: str, expected: str, final: str) -> None:
    t0 = time.perf_counter()
    assert _tl._contains_envelope(raw) is False
    assert json.loads(raw) == expected and len(expected) <= len(raw) - 2
    summary = _parse_audio_context(raw)[2]  # whole audio_context unwrapped to the end
    assert summary == final
    assert time.perf_counter() - t0 < 2.0


def test_shrinking_chain_ending_in_envelope_dropped() -> None:
    raw = _enc({"_data": D}, 3)
    assert _tl._contains_envelope(raw) is True
    assert _parse_audio_context(raw) == EMPTY


# --- review round: I2 unparsable JSON-looking text, I3 keys, BOM -------------


def _unparsable(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        getattr(r, "limit", "")
        for r in caplog.records
        if getattr(r, "reason", "") == "audio_context_unparsable"
    ]


def _i2_forms() -> list[str]:
    env = {"_key": K, "_data": D, "_encrypted": True, "payload": E}
    return [
        json.dumps(json.dumps({"_key": K, "pad": "x" * 70_000})),  # oversize, re-encoded
        '"' + json.dumps(env).replace('"', '\\"'),  # unterminated JSON string
        '"' + json.dumps(json.dumps(env))[1:-1],  # quote opened, never closed
        json.dumps(json.dumps(env))[:-1],  # truncated before the closing quote
        json.dumps(env)[:-1],  # truncated object
    ]


def test_i2_unparsable_json_looking_dropped_whole(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    forms = _i2_forms()
    for raw in forms:
        assert _parse_audio_context(raw) == EMPTY
    assert sorted(set(_unparsable(caplog))) == ["malformed_json", "malformed_string", "oversize"]
    assert len(_unparsable(caplog)) == len(forms)


def test_i2_nested_unterminated_envelope_text_dropped() -> None:
    for inner in ('{"_key": "' + K, '{\\"_data\\": \\"' + D, '["x", {"_encrypted": tr'):
        triple = _parse_audio_context(json.dumps({"app": "Notes", "b": inner}))
        _clean(triple)
        assert "Notes" in triple[2]
    assert _tl._looks_encrypted_text('"' + json.dumps({"_key": K}).replace('"', '\\"')) is True


@pytest.mark.parametrize(
    "raw",
    [
        "plain text {x",
        'note: [draft] "quoted" words',
        "an encrypted backup was made",
        "x" * 70_000,  # oversize plain text: truncated, kept
    ],
)
def test_i2_plain_non_json_text_unchanged(raw: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    summary = _parse_audio_context(raw)[2]
    assert summary and summary[:10] == " ".join(raw.split())[:10]
    assert _unparsable(caplog) == []


def test_i2_nested_plain_malformed_strings_still_kept() -> None:
    summary = _parse_audio_context(json.dumps({"app": "Notes", "s": "{x", "t": '"open'}))[2]
    assert "{x" in summary and "open" in summary


def test_i3_envelope_in_key_dropped() -> None:
    for key in (
        json.dumps({"_key": K}),
        json.dumps(json.dumps({"_data": D})),
        json.dumps([{"_key": K}]),
    ):
        triple = _parse_audio_context(json.dumps({key: "v", "app": "Notes"}))
        _clean(triple)
        assert triple[2] == "app: Notes"
        assert _tl._contains_envelope(json.dumps({key: "v"})) is True
    nested = json.dumps({"app": "Notes", "m": {json.dumps({"_key": K}): {"x": 1}}})
    _clean(_parse_audio_context(nested))


def test_i3_plain_json_keys_kept() -> None:
    summary = _parse_audio_context(json.dumps({json.dumps({"k": PLAIN}): "v", "app": "Notes"}))[2]
    assert PLAIN in summary and "Notes" in summary


def test_bom_prefixed_envelope_dropped() -> None:
    bom = "\ufeff"
    for raw in (bom + json.dumps({"_key": K}), bom + " " + json.dumps(json.dumps({"_data": D}))):
        assert _parse_audio_context(raw) == EMPTY
    triple = _parse_audio_context(json.dumps({"app": "Notes", "b": bom + json.dumps({"_key": K})}))
    _clean(triple)
    assert triple[2] == "app: Notes"
    assert _tl._looks_encrypted_text(bom + json.dumps({"_key": K})) is True
    assert _parse_audio_context(bom + json.dumps({"app": "Mail"}))[2] == "app: Mail"


def test_review_round_end_to_end(tmp_path: Path) -> None:
    rows: list[tuple[str, Any]] = [(f"I2 {i}.", raw) for i, raw in enumerate(_i2_forms())]
    rows += [
        ("I3.", json.dumps({json.dumps({"_key": K}): "v", "app": "Notes"})),
        ("BOM.", "\ufeff" + json.dumps({"_key": K})),
        ("\ufeff" + json.dumps({"_data": D}), None),  # BOM envelope as refined_text
        ("Deep.", json.dumps({"app": "Notes", "b": "[" * 257 + '"x"' + "]" * 257})),
        ("Plain.", "plain text {x"),
        ("Plain key.", json.dumps({json.dumps({"k": PLAIN}): "v"})),
    ]
    texts, blob = _read(tmp_path, rows)
    for marker in (K, D, E):
        assert marker not in blob
    n = len(_i2_forms())
    assert texts[:n] == [f"I2 {i}." for i in range(n)]
    assert texts[n:] == [
        "I3.\n[audio_context] app: Notes",
        "BOM.",
        texts[n + 2],
        "Plain.\n[audio_context] plain text {x",
        texts[n + 4],
    ]
    assert texts[n + 2].startswith("Deep.\n[audio_context] app: Notes; b:")
    assert texts[n + 4].startswith("Plain key.\n[audio_context] ") and PLAIN in texts[n + 4]
    assert len(texts) == len(rows) - 1


# --- acceptance round: unwrap the whole audio_context layer by layer ----------
# typeless-ingest-v1 §4.2: decode until it is no longer a JSON string (<= 64 layers).


def _max_layers(base: Any) -> int:
    value, layers = json.dumps(base), 1
    while len(nxt := json.dumps(value)) <= _tl.MAX_AUDIO_CONTEXT_INPUT_CHARS:
        value, layers = nxt, layers + 1
    return layers


TEXT = "hello plain"
OBJ = {"app": "Notes", "cwd": "/tmp/w/proj", "note": "hello"}
LAYERS_TEXT = list(range(1, _max_layers(TEXT) + 1))  # 1..14 within 64K
LAYERS_OBJ = list(range(1, _max_layers(OBJ) + 1))  # 1..13 within 64K


@pytest.mark.parametrize("levels", LAYERS_TEXT)
def test_unwrap_text_every_layer(levels: int) -> None:
    assert _parse_audio_context(_enc(TEXT, levels)) == ("", "", TEXT)


@pytest.mark.parametrize("levels", LAYERS_OBJ)
def test_unwrap_object_every_layer(levels: int) -> None:
    cwd, project, summary = _parse_audio_context(_enc(OBJ, levels))
    assert (cwd, project) == ("/tmp/w/proj", "proj")  # taken from the unwrapped dict
    assert summary == "app: Notes; cwd: /tmp/w/proj; note: hello"
    assert "\\" not in summary


def test_unwrap_list_and_reach() -> None:
    assert len(LAYERS_TEXT) >= 14 and len(LAYERS_OBJ) >= 9
    for levels in (1, 5, 10):
        summary = _parse_audio_context(_enc([TEXT, "ok"], levels))[2]
        assert TEXT in summary and "\\" not in summary


ENVS = [{"_key": K}, {"_data": D}, {"_encrypted": True, "p": E}, {"app": "N", "x": {"_key": K}}]


@pytest.mark.parametrize("levels", LAYERS_OBJ)
@pytest.mark.parametrize("env", ENVS)
def test_unwrap_envelope_every_layer_dropped(levels: int, env: Any) -> None:
    triple = _parse_audio_context(_enc(env, levels))
    joined = "\n".join(triple)
    for bad in (K, D, E, "_key", "_data", "_encrypted"):
        assert bad not in joined  # never in plain or escaped form
    # the envelope check is independent of the unwrap: it decodes to the end itself
    assert _tl._contains_envelope(_enc(env, levels)) is True


def test_unwrap_layer_limits(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    monkeypatch.setattr(_tl, "_MAX_ENVELOPE_DECODE_DEPTH", CAP)
    assert _parse_audio_context(_enc(TEXT, CAP)) == ("", "", TEXT)
    assert _parse_audio_context(_enc(OBJ, CAP))[0] == "/tmp/w/proj"
    assert _parse_audio_context(_enc(TEXT, CAP + 1)) == EMPTY
    assert _parse_audio_context(_enc(OBJ, CAP + 1)) == EMPTY
    assert _limits(caplog) == ["decode_layers", "decode_layers"]


def test_unwrap_intermediate_layer_unparsable() -> None:
    # layer 2 is JSON-looking but broken: kept as text unless it has an envelope key
    assert _parse_audio_context(json.dumps("[draft")) == ("", "", "[draft")
    assert _parse_audio_context(json.dumps(json.dumps("{oops"))) == ("", "", "{oops")
    broken_env = '{"_key": "' + K
    assert _parse_audio_context(json.dumps(broken_env)) == EMPTY
    assert _parse_audio_context(json.dumps(json.dumps(broken_env))) == EMPTY


def test_unwrap_end_to_end(tmp_path: Path) -> None:
    rows: list[tuple[str, Any]] = [(f"T{n}.", _enc(TEXT, n)) for n in LAYERS_TEXT]
    rows += [(f"O{n}.", _enc(OBJ, n)) for n in LAYERS_OBJ]
    rows += [(f"E{n}.", _enc({"_key": K}, n)) for n in LAYERS_OBJ]
    texts, blob = _read(tmp_path, rows)
    for bad in (K, "_key"):
        assert bad not in blob
    nt, no = len(LAYERS_TEXT), len(LAYERS_OBJ)
    assert texts[:nt] == [f"T{n}.\n[audio_context] {TEXT}" for n in LAYERS_TEXT]
    assert texts[nt : nt + no] == [
        f"O{n}.\n[audio_context] app: Notes; cwd: /tmp/w/proj; note: hello" for n in LAYERS_OBJ
    ]
    assert texts[nt + no :] == [f"E{n}." for n in LAYERS_OBJ]
    assert blob.count('"/tmp/w/proj", "proj"') == no
