"""improve-memory-retrieval-perf (0.8.2), memory side: parse cache, libyaml + fallback, count cap.

Developer tests (the acceptance suite is written by a separate tester). Synthetic
vaults with invented words only; ``HOME`` is a temp dir.
"""

from __future__ import annotations

import json
import os
import random
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core import parse_cache
from memfw.core.markdown_parse import (
    _CUniqueKeyLoader,
    _UniqueKeyLoader,
    libyaml_safe,
    load_unique_frontmatter,
    parse_memory_markdown,
)
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.runtime import fleet_compat
from memfw.runtime.vault_yaml import UniqueSafeLoader


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


EN = "quartzel brimble voltane sprocket lumen ferrite cobalt glyph tundra mosaic".split()
ZH = "会话 检索 记忆 缓存 索引 超时 降级 排序".split()
QUERIES = ["quartzel brimble", "会话 检索", "ferrite glyph", "缓存 超时 降级", "tundra"]
VOLATILE = {"elapsed_ms"}


@pytest.fixture(autouse=True)
def _fresh_registry(monkeypatch: pytest.MonkeyPatch) -> Any:
    parse_cache.clear()
    # Files in these tests were written a moment ago; store them anyway (the
    # racy-window rule has its own test below).
    monkeypatch.setattr(parse_cache, "RACY_WINDOW_NS", 0)
    yield
    parse_cache.clear()


def test_a_file_changed_within_the_racy_window_is_not_stored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(parse_cache, "RACY_WINDOW_NS", 3600 * 10**9)
    cache = parse_cache.MemoryParseCache(tmp_path)
    path = tmp_path / "m1.md"
    path.write_text(_doc("m1", "fresh"), encoding="utf-8")
    assert _cached_read(cache, path, "m1").title == "fresh"
    assert _cached_read(cache, path, "m1").title == "fresh"
    assert cache.hits == 0 and len(cache) == 0


def test_deep_nesting_never_takes_the_libyaml_path() -> None:
    deep_flow = "x: " + "[" * 600 + "]" * 600 + "\n"
    deep_block = "x:\n" + "".join("  " * level + "-\n" for level in range(300))
    dash_chain = "x: 1\ny:\n" + "- " * 300 + "z\n"
    for text in (deep_flow, deep_block, dash_chain):
        assert not libyaml_safe(text)
    assert libyaml_safe("x: [1, [2, [3]]]\ny:\n- - a\n  - b\n")


def _strip(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in VOLATILE}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def _vault(root: Path, count: int = 40, *, cache: bool | None = None) -> Path:
    repo = Repository(root)
    repo.init()
    rng = random.Random(17)
    for index in range(count):
        words = " ".join(
            rng.choice(EN) if rng.random() < 0.6 else rng.choice(ZH) for _ in range(12)
        )
        repo.add(
            f"{rng.choice(EN)} {rng.choice(ZH)} note {index}",
            words,
            memory_id=f"mem-{index:03d}",
            tags=[rng.choice(EN)],
            privacy=rng.choice(["shared", "shared", "public"]),
        )
    config = repo.read_config()
    config.setdefault("mcp", {})["fleet_compat"] = True
    if cache is not None:
        config["runtime"] = {"memory_parse_cache": cache}
    repo.configure(config)
    return root


def _run(root: Path, rounds: int = 3) -> list[str]:
    handlers = Gateway(root, app="claude", fleet_compat=True).handlers()
    out = []
    for _ in range(rounds):
        for query in QUERIES:
            for tool, args in (
                ("memory_search", {"query": query, "limit": 10}),
                ("memory_explore", {"query": query}),
                ("recall", {"query": query, "intent": "any"}),
            ):
                result = handlers[tool](dict(args))
                out.append(json.dumps(_strip(result), sort_keys=True, ensure_ascii=False))
    return out


def test_cache_on_and_off_answer_byte_for_byte_alike(tmp_path: Path) -> None:
    base = _vault(tmp_path / "base", cache=False)
    on_root = tmp_path / "on"
    shutil.copytree(base, on_root)
    config = Repository(on_root).read_config()
    config.pop("runtime", None)  # absent: the default (on)
    Repository(on_root).configure(config)

    off = _run(base)
    on = _run(on_root)
    assert on == off
    cache = parse_cache.for_root(on_root.resolve())
    assert cache is not None and cache.hits > 0
    assert parse_cache.for_root(base.resolve()) is None
    assert any('"results": [{' in item for item in off)


def test_explicit_false_builds_no_cache_object(tmp_path: Path) -> None:
    root = _vault(tmp_path / "v", count=5, cache=False)
    Gateway(root, app="claude", fleet_compat=True).handlers()["memory_search"](
        {"query": "quartzel", "limit": 5}
    )
    assert parse_cache.for_root(root.resolve()) is None


def test_enabled_from_config_values() -> None:
    assert parse_cache.enabled_from_config({}) is True
    assert parse_cache.enabled_from_config({"runtime": {}}) is True
    assert parse_cache.enabled_from_config({"runtime": {"memory_parse_cache": True}}) is True
    assert parse_cache.enabled_from_config({"runtime": {"memory_parse_cache": False}}) is False
    assert parse_cache.enabled_from_config({"runtime": {"memory_parse_cache": "yes"}}) is False
    assert parse_cache.enabled_from_config({"runtime": "x"}) is False
    assert parse_cache.enabled_from_config(None) is False


def _doc(memory_id: str, title: str, privacy: str = "shared") -> str:
    return (
        f"---\nid: {memory_id}\ntitle: {title}\nlayer: current\ntier: hot\nsource: manual\n"
        "provenance: human-authored\nanchor: null\ntags:\n- alpha\nversion: 1\nsummary: ''\n"
        "is_stub: false\narchive_ref: null\narchived_hash: null\nstrength: 0.5\n"
        "reference_count: 0\nlast_access_interval_days: null\nmanually_marked: false\n"
        "group_key: null\ncreated_at: '2026-01-01T00:00:00Z'\n"
        f"updated_at: '2026-01-01T00:00:00Z'\nprivacy: {privacy}\n---\n\nbody words\n"
    )


def _cached_read(cache: parse_cache.MemoryParseCache, path: Path, memory_id: str) -> Any:
    def parse(text: str) -> Any:
        return parse_memory_markdown(text, expected_id=memory_id)

    return cache.read_document(path, memory_id, parse)


def test_same_size_rewrite_with_restored_mtime_is_seen(tmp_path: Path) -> None:
    cache = parse_cache.MemoryParseCache(tmp_path)
    path = tmp_path / "m1.md"
    path.write_text(_doc("m1", "first", "shared"), encoding="utf-8")
    assert _cached_read(cache, path, "m1").privacy == "shared"
    assert _cached_read(cache, path, "m1").privacy == "shared"
    assert cache.hits == 1
    info = path.stat()
    with path.open("r+b") as handle:  # same inode, same size
        handle.write(_doc("m1", "first", "public").encode())
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert path.stat().st_size == info.st_size
    assert _cached_read(cache, path, "m1").privacy == "public"


def test_delete_rename_and_symlink_are_never_served_from_cache(tmp_path: Path) -> None:
    cache = parse_cache.MemoryParseCache(tmp_path)
    path = tmp_path / "m1.md"
    path.write_text(_doc("m1", "first"), encoding="utf-8")
    assert _cached_read(cache, path, "m1").title == "first"
    moved = tmp_path / "m2.md"
    path.rename(moved)
    assert _cached_read(cache, path, "m1") is None  # gone: caller's own path decides
    with pytest.raises(Exception, match="does not match filename"):
        _cached_read(cache, moved, "m2")
    outside = tmp_path / "outside.md"
    outside.write_text(_doc("z", "outside"), encoding="utf-8")
    link = tmp_path / "z.md"
    link.symlink_to(outside)
    assert _cached_read(cache, link, "z") is None
    assert str(link) not in cache.cached_paths()


def test_returned_documents_are_independent_copies(tmp_path: Path) -> None:
    cache = parse_cache.MemoryParseCache(tmp_path)
    path = tmp_path / "m1.md"
    path.write_text(_doc("m1", "first"), encoding="utf-8")
    first = _cached_read(cache, path, "m1")
    first.tags.append("mutated")
    second = _cached_read(cache, path, "m1")
    assert second.tags == ["alpha"]
    second.tags.clear()
    assert _cached_read(cache, path, "m1").tags == ["alpha"]


def test_repository_get_sees_updates_and_deletes_through_the_cache(
    tmp_path: Path,
) -> None:
    root = _vault(tmp_path / "v", count=3)
    repo = Repository(root)
    parse_cache.configure(repo.root, True)
    assert repo.get("mem-001").title.endswith("note 1")
    assert repo.get("mem-001").title.endswith("note 1")
    repo.update("mem-001", title="renamed quartzel title")
    assert repo.get("mem-001").title == "renamed quartzel title"
    repo.delete("mem-002")
    with pytest.raises(Exception):  # noqa: B017 - the uncached path's own error
        repo.get("mem-002")


def test_live_reader_cache_follows_edits(tmp_path: Path) -> None:
    root = _vault(tmp_path / "v", count=3).resolve()
    cache = parse_cache.configure(root, True)
    assert cache is not None
    path = root / "memories" / "mem-000.md"

    def read() -> Any:
        return fleet_compat._inspect_live_memory_file(
            path,
            root,
            legacy_privacy="shared",
            expected_id="mem-000",
        )

    first = read()
    again = read()
    assert again == first and cache.hits >= 1
    again.frontmatter["tags"].append("mutated")
    assert read().frontmatter == first.frontmatter
    Repository(root).update("mem-000", title="edited title words")
    assert read().frontmatter["title"] == "edited title words"


def _py(text: str) -> tuple[str, Any]:
    try:
        return "ok", yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506
    except Exception as exc:  # noqa: BLE001
        return "err", f"{type(exc).__name__}: {exc}"


def _new(text: str) -> tuple[str, Any]:
    try:
        return "ok", load_unique_frontmatter(text)
    except Exception as exc:  # noqa: BLE001
        return "err", f"{type(exc).__name__}: {exc}"


def test_known_libyaml_differences_fall_back_to_python_text() -> None:
    cases = [
        "a: 1\na: 2\n",  # duplicate key
        "a: 1\n b: 2\n",  # bad indentation
        "title: bad \x07 char\n",  # control character
        'title: "\\ud800"\n',  # lone surrogate escape: libyaml rejects, PyYAML accepts
        "title: [unclosed\n",
        "- a\n- b\n",
    ]
    for text in cases:
        assert _new(text) == _py(text), text
    assert _new('title: "\\ud800"\n')[0] == "ok"


DAMAGE = [
    " ",
    "\t",
    ":",
    "-",
    '"',
    "'",
    "\n",
    "\x07",
    "\r",
    "%",
    "&",
    "*",
    "!",
    "|",
    ">",
    "?",
    "\x00",
    "\u2028",
    "\ufeff",
    "\x85",
    "\u00a0",
    "{",
    "[",
    ",",
    "#",
    "@",
    "`",
    "\\",
    "\ud800",
]


def _fuzz_samples(count: int, seed: int = 20261208) -> list[str]:
    rng = random.Random(seed)
    scalars = [
        "1",
        "-0",
        "0o17",
        "017",
        "0x1F",
        "1e3",
        "1.5",
        ".inf",
        "-.Inf",
        ".nan",
        "yes",
        "No",
        "on",
        "off",
        "~",
        "null",
        "true",
        "False",
        "2026-01-02",
        "2026-01-02T03:04:05Z",
        "2026-01-02 03:04:05.5 +08:00",
        "'single ''quoted'''",
        '"double \\t \\u00e9 \\x41"',
        "plain words here",
        "会话 检索",
        "émoji 🎉",
        "x---",
        "a: b",
        "'#not comment'",
        "value # comment",
        "|\n  block\n  text",
        ">\n  folded\n  text",
        "",
        "' '",
        "-",
        '"\\ud800"',
        "!!str 12",
        "!!int '7'",
        "&anchor v",
        "*alias",
        "{a: 1}",
        "[1, 2]",
        "\t tabbed",
        "trailing  ",
        "\u00a0nbsp",
        "\u2028sep",
        "\ufeffbom",
        "\x85nel",
    ]
    keys = ["id", "title", "tags", "privacy", "summary", "created_at", "x", "会话", "a b", "1", "?"]
    samples: list[str] = []
    while len(samples) < count:
        lines = []
        for _ in range(rng.randint(1, 8)):
            key = rng.choice(keys)
            shape = rng.random()
            if shape < 0.6:
                lines.append(f"{key}: {rng.choice(scalars)}")
            elif shape < 0.8:
                items = "\n".join(f"- {rng.choice(scalars)}" for _ in range(rng.randint(0, 3)))
                lines.append(f"{key}:\n{items}")
            else:
                inner = "\n".join(
                    f"  {rng.choice(keys)}: {rng.choice(scalars)}" for _ in range(rng.randint(1, 3))
                )
                lines.append(f"{key}:\n{inner}")
        text = "\n".join(lines) + "\n"
        if rng.random() < 0.3:  # random character-level damage
            position = rng.randrange(len(text))
            text = text[:position] + rng.choice(DAMAGE) + text[position + 1 :]
        samples.append(text)
    return samples


def test_differential_fuzz_libyaml_with_fallback_equals_python() -> None:
    samples = _fuzz_samples(6000)
    accepted = 0
    for text in samples:
        expected = _py(text)
        assert _new(text) == expected, repr(text)
        accepted += expected[0] == "ok"
    assert accepted > 1000


def test_live_strict_mapping_equals_python_only_path() -> None:
    for text in _fuzz_samples(1500, seed=7) + ["a: &x 1\nb: *x\n", "{a: 1}\n", "a:\n  b: 1\n"]:

        def python_only(text: str = text) -> tuple[str, Any]:
            try:
                return "ok", fleet_compat._strict_block_mapping_with(text, UniqueSafeLoader)
            except Exception as exc:  # noqa: BLE001
                return "err", f"{type(exc).__name__}: {exc}"

        try:
            got: tuple[str, Any] = ("ok", fleet_compat._strict_block_mapping(text))
        except Exception as exc:  # noqa: BLE001
            got = ("err", f"{type(exc).__name__}: {exc}")
        assert got == python_only(), repr(text)


def test_libyaml_loader_is_used_when_available() -> None:
    if not getattr(yaml, "__with_libyaml__", False):
        pytest.skip("libyaml not installed: only the Python loader runs")
    assert _CUniqueKeyLoader is not None
    # memfw's own frontmatter shape must take the fast path.
    assert libyaml_safe(_doc("m1", "plain title words").split("---\n")[1])


def test_count_admitted_notes_stops_at_cap(tmp_path: Path) -> None:
    from memfw.memory_hybrid import MemoryHybridRetriever

    root = _vault(tmp_path / "v", count=30)
    retriever = MemoryHybridRetriever(Repository(root), embedder=None)
    retriever._ensure_index()
    seen: list[str] = []

    def admit(path: str) -> bool:
        seen.append(path)
        return True

    full = retriever.notes_index.count_admitted_notes(admit, change_event_mode="include")
    assert full == 30 and len(seen) == 30
    seen.clear()
    capped = retriever.notes_index.count_admitted_notes(
        admit,
        change_event_mode="include",
        cap=7,
    )
    assert capped == 7 and len(seen) == 7
