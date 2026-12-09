# ruff: noqa: E501
"""Synthetic vaults for the fix-cjk-short-term-scoring acceptance suite.

Everything is invented: no real vault, note, memory, title or path is used, and
nothing outside the temporary directory is read or written.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

import _cjk_surface as surface

#: A fixed instant, so nothing depends on the wall clock.
NOW = "2026-01-01T00:00:00.000000Z"


@dataclass(frozen=True)
class Memory:
    """One synthetic memory document."""

    id: str
    title: str
    body: str
    privacy: str = "public"
    source: str = "manual"
    tags: tuple[str, ...] = field(default_factory=tuple)
    created_at: str = NOW
    recorded_at: str = NOW
    #: Extra frontmatter lines, written verbatim before the closing `---`
    #: (`tenant: t-beta`, `superseded_by: st-a`, ...).  Used by the admission
    #: dimensions of the spec's Scenario Outline.
    extra_frontmatter: tuple[str, ...] = field(default_factory=tuple)


def write_memory(vault: Path, memory: Memory) -> Path:
    """Write one memory file with the frontmatter the projection reads."""
    lines = [
        "---",
        f"id: {memory.id}",
        f"title: {memory.title}",
        f"created_at: '{memory.created_at}'",
        f"updated_at: '{memory.created_at}'",
        "layer: current",
        "tier: hot",
        f"source: {memory.source}",
        "provenance: human-authored",
        "anchor: null",
        "tags:",
        f"- fleet_path:memories/{memory.id}.md",
        *[f"- {tag}" for tag in memory.tags],
        "version: 1",
        "summary: ''",
        "is_stub: false",
        "archive_ref: null",
        "archived_hash: null",
        "strength: 0.5",
        "reference_count: 0",
        "last_access_interval_days: null",
        "manually_marked: false",
        "group_key: null",
        f"recorded_at: '{memory.recorded_at}'",
        f"privacy: {memory.privacy}",
        *memory.extra_frontmatter,
        "---",
        "",
        memory.body,
    ]
    path = Path(vault) / "memories" / f"{memory.id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def build_vault(
    root: Path,
    memories: list[Memory],
    *,
    env: dict[str, str] | None = None,
    rebuild: bool = True,
) -> Path:
    """`memfw init`, write the memories, then `memfw index rebuild`."""
    root = Path(root)
    surface.run_cli("init", root, env=env)
    for memory in memories:
        write_memory(root, memory)
    if rebuild:
        surface.run_cli("index", "rebuild", "-r", root, env=env)
    return root


def copy_vault(template: Path, destination: Path) -> Path:
    """A private copy of a template vault (so tests never share state)."""
    shutil.copytree(template, destination)
    return destination


# --------------------------------------------------------------------------- #
# vault.yaml: the `search:` block
# --------------------------------------------------------------------------- #
_SEARCH_BLOCK = re.compile(r"(?m)^search:[^\n]*\n(?:[ \t]+[^\n]*\n|\n)*")


def clear_search_block(vault: Path) -> None:
    """Remove any `search:` block from `vault.yaml`."""
    path = Path(vault) / "vault.yaml"
    text = path.read_text(encoding="utf-8")
    path.write_text(_SEARCH_BLOCK.sub("", text), encoding="utf-8")


def write_search_block(vault: Path, raw_yaml: str) -> None:
    """Replace the `search:` block of `vault.yaml` with `raw_yaml` verbatim."""
    clear_search_block(vault)
    path = Path(vault) / "vault.yaml"
    text = path.read_text(encoding="utf-8")
    if not text.endswith("\n"):
        text += "\n"
    path.write_text(text + raw_yaml, encoding="utf-8")


def set_setting(vault: Path, literal: str) -> None:
    """`search.fts.cjk_short_scoring: <literal>` (`literal` is raw YAML)."""
    write_search_block(vault, f"search:\n  fts:\n    cjk_short_scoring: {literal}\n")


def set_setting_and_cap(vault: Path, setting_literal: str, cap_literal: str) -> None:
    write_search_block(
        vault,
        "search:\n  fts:\n"
        f"    cjk_short_scoring: {setting_literal}\n"
        f"    cjk_short_scoring_max_sections: {cap_literal}\n",
    )


def set_top_level_search(vault: Path, literal: str) -> None:
    """A top-level `search` that is not a mapping."""
    write_search_block(vault, f"search: {literal}\n")


def set_non_mapping_fts(vault: Path, literal: str) -> None:
    """A `search` mapping whose `fts` is not a mapping."""
    write_search_block(vault, f"search:\n  fts: {literal}\n")


# --------------------------------------------------------------------------- #
# The spec scenario vault ("只含短词的相关记忆排到前面")
# --------------------------------------------------------------------------- #
#: Every body is padded to the same length and every title has the same length,
#: so `dl` is identical and only the term frequencies differ.
SPEC_BODY_TARGET = 240


def _padded(core: str, target: int = SPEC_BODY_TARGET) -> str:
    body = core
    while len(body) < target:
        body += " pad"
    return body[:target]


#: 记忆 A: 3 x 迁移 + 1 x 备份.  记忆 B: 1 x scheduler.  6 fillers: 1 x 备份.
SPEC_MEMORIES: tuple[Memory, ...] = (
    Memory("spec-01", "合成记忆 01", _padded("迁移 迁移 迁移 备份")),
    Memory("spec-02", "合成记忆 02", _padded("scheduler")),
    Memory("spec-03", "合成记忆 03", _padded("备份")),
    Memory("spec-04", "合成记忆 04", _padded("备份")),
    Memory("spec-05", "合成记忆 05", _padded("备份")),
    Memory("spec-06", "合成记忆 06", _padded("备份")),
    Memory("spec-07", "合成记忆 07", _padded("备份")),
    Memory("spec-08", "合成记忆 08", _padded("备份")),
)

#: The spec's query.
SPEC_QUERY = "备份迁移 scheduler"

#: The two memories the spec's scenario names.
SPEC_A = "spec-01"
SPEC_B = "spec-02"


def assert_spec_vault_shape() -> None:
    """The scenario's preconditions, checked once per process."""
    bodies = {memory.id: memory.body for memory in SPEC_MEMORIES}
    lengths = {len(body) for body in bodies.values()}
    assert len(lengths) == 1, f"正文长度不一致: {lengths}"
    titles = {len(memory.title) for memory in SPEC_MEMORIES}
    assert len(titles) == 1, f"标题长度不一致: {titles}"
    assert bodies[SPEC_A].count("迁移") == 3, bodies[SPEC_A]
    assert bodies[SPEC_A].count("备份") == 1, bodies[SPEC_A]
    assert bodies[SPEC_B].count("scheduler") == 1, bodies[SPEC_B]
    assert "迁移" not in bodies[SPEC_B] and "备份" not in bodies[SPEC_B], bodies[SPEC_B]
    assert sum(body.count("迁移") for body in bodies.values()) == 3
    assert sum(body.count("scheduler") for body in bodies.values()) == 1
    assert sum(body.count("备份") for body in bodies.values()) == 7


# --------------------------------------------------------------------------- #
# The tie-break vault ("分数相同时按节 id 升序")
# --------------------------------------------------------------------------- #
TIE_QUERY = "备份"
TIE_BODY = _padded("备份 备份", 120)
#: Two memories with byte-identical title and body: their joint scores tie.
TIE_MEMORIES: tuple[Memory, ...] = (
    Memory("tie-a", "合成并列记忆", TIE_BODY),
    Memory("tie-b", "合成并列记忆", TIE_BODY),
)
#: The control: the *later* path is the better scoring document (6 occurrences
#: of 备份 against 1, same length), so the order must follow the score and not
#: the path / section id.
TIE_CONTROL_MEMORIES: tuple[Memory, ...] = (
    Memory("tie-a", "合成并列记忆", _padded("备份", 240)),
    Memory("tie-b", "合成并列记忆", _padded("备份 备份 备份 备份 备份 备份", 240)),
)


# --------------------------------------------------------------------------- #
# The rich vault used by the golden matrix and the non-CJK tests
# --------------------------------------------------------------------------- #
GOLDEN_MEMORIES: tuple[Memory, ...] = (
    Memory(
        "g-01",
        "Scheduler backup note",
        "The scheduler runs the backup job every night. AI helpers review the notes.",
    ),
    Memory(
        "g-02",
        "Moss Ladder note",
        "Moss Ladder uses 4 filaments. The lantern hangs over the harbor.",
    ),
    Memory(
        "g-03",
        "Cinder Aisle note",
        "Cinder Aisle keeps 7 drawers. Café notes are stored nearby.",
    ),
    Memory("g-04", "备份流程笔记", "备份 迁移 备份 迁移 这条记忆讨论备份与迁移的流程。"),
    Memory("g-05", "迁移窗口计划", "迁移 迁移 迁移 计划讨论 迁移 的窗口。"),
    Memory(
        "g-06",
        "人工智能与数据库",
        "人工智能 与 数据库 的索引策略，调度器 负责 增量同步。",
    ),
    Memory("g-07", "知识图谱快照", "知识图谱 的 快照管理 与 日志轮转 策略。"),
    Memory("g-08", "容灾演练校验", "容灾演练 需要 校验和 与 增量同步 的配合。"),
    Memory(
        "g-09",
        "多节记忆",
        "# 第一节\n备份 迁移 的小节\n\n# 第二节\nscheduler 与 备份 的小节\n\n# 第三节\n人工智能 讨论\n",
    ),
    Memory("g-10", "Short ASCII note", "AI AI AI scheduler backup notes."),
    Memory("g-11", "中英混合笔记", "迁移 scheduler 备份 notes 混合文本。"),
    Memory(
        "g-12",
        "Harbor lantern schedule",
        "The harbor lantern filament schedule is documented in the notes.",
    ),
)

#: The queries the golden matrix runs (spec: 纯英文、纯中文、中英混合、2 字中文、引号短语).
GOLDEN_QUERIES: tuple[str, ...] = (
    "scheduler backup notes",
    "人工智能 数据库",
    "备份迁移 scheduler",
    "备份",
    '"Moss Ladder"',
    "AI",
)


# --------------------------------------------------------------------------- #
# The admission vault ("不可见行不影响可见行的分数")
# --------------------------------------------------------------------------- #
ADMISSION_VISIBLE: tuple[Memory, ...] = (
    Memory("vis-01", "可见记忆 01", _padded("备份 迁移 备份"), privacy="public"),
    Memory("vis-02", "可见记忆 02", _padded("scheduler"), privacy="public"),
    Memory("vis-03", "可见记忆 03", _padded("备份"), privacy="shared"),
    Memory("vis-04", "可见记忆 04", _padded("迁移 迁移"), privacy="shared"),
    Memory("vis-05", "可见记忆 05", _padded("备份 迁移"), privacy="public"),
    Memory("vis-06", "可见记忆 06", _padded("scheduler 备份"), privacy="shared"),
)

#: The memory the scenario adds: same short terms, `local-private`.
ADMISSION_PRIVATE = Memory(
    "priv-01",
    "受限记忆 01",
    _padded("备份 迁移 迁移 备份 迁移"),
    privacy="local-private",
)

ADMISSION_QUERY = "备份迁移 scheduler"


def admission_memories(*, with_private: bool) -> list[Memory]:
    memories = list(ADMISSION_VISIBLE)
    if with_private:
        memories.append(ADMISSION_PRIVATE)
    return memories


# --------------------------------------------------------------------------- #
# The section-cap vault ("节数上限")
# --------------------------------------------------------------------------- #
def cap_memories(n_memories: int, sections_each: int, *, extra_sections: int = 0) -> list[Memory]:
    """`n_memories` notes with `sections_each` headings (plus `extra_sections`
    on the last note), so the notes index holds exactly
    `n_memories * sections_each + extra_sections` sections."""
    memories: list[Memory] = []
    for index in range(n_memories):
        count = sections_each + (extra_sections if index == n_memories - 1 else 0)
        body = "\n".join(
            f"# 小节{section}\n第{index}条记忆第{section}节 备份 迁移 filler 文本。\n"
            for section in range(count)
        )
        memories.append(Memory(f"cap-{index:05d}", f"合成记忆 {index:05d}", body))
    return memories


# --------------------------------------------------------------------------- #
# The latency corpus (2000 synthetic Chinese memories)
# --------------------------------------------------------------------------- #
_PERF_TOPICS: tuple[str, ...] = (
    "备份策略",
    "迁移窗口",
    "容灾演练",
    "增量同步",
    "快照管理",
    "日志轮转",
    "校验和",
    "调度器",
    "知识图谱",
    "人工智能",
    "数据库",
    "索引重建",
)

_PERF_FILLER: tuple[str, ...] = (
    "这条合成记忆记录了",
    "团队在例会上讨论了",
    "值班手册里写着",
    "复盘报告的结论是",
    "监控告警显示",
    "变更单里登记了",
)


def perf_memories(count: int) -> list[Memory]:
    """`count` synthetic Chinese memories, two sections each."""
    memories: list[Memory] = []
    for index in range(count):
        topic = _PERF_TOPICS[index % len(_PERF_TOPICS)]
        lead = _PERF_FILLER[index % len(_PERF_FILLER)]
        second = _PERF_TOPICS[(index * 7 + 3) % len(_PERF_TOPICS)]
        body = (
            f"# 背景\n{lead}{topic}的安排，编号 {index}。\n\n"
            f"# 结论\n{lead}{second}与{topic}的配合，编号 {index}。\n"
        )
        memories.append(Memory(f"perf-{index:05d}", f"合成记忆 {index:05d}", body))
    return memories


#: The queries the latency record uses (mixed Chinese, with 2-character words).
PERF_QUERIES: tuple[str, ...] = (
    "备份迁移 scheduler",
    "备份 迁移 窗口",
    "容灾 备份 演练",
    "增量 同步 快照",
    "日志 轮转 校验",
    "调度器 备份 策略",
    "知识 图谱 人工智能",
    "数据库 索引 重建",
    "迁移 窗口 变更",
    "备份 策略 值班",
)

# --------------------------------------------------------------------------- #
# The formula fixtures: vaults whose order the spec's constants decide
# --------------------------------------------------------------------------- #
def padded_terms(parts: list[str], length: int) -> str:
    """A body of exactly 'length' characters holding 'parts' in order.

    The terms are joined by one space, the rest is padded with ' x', and the
    result is cut to 'length' (a trailing term can therefore be dropped; the
    shape assertion below pins the counts that really reach the index).
    """
    text = " ".join(parts)
    while len(text) < length:
        text += " x"
    return text[:length]


def _fixture(memory_id: str, parts: list[str], length: int, privacy: str = "public") -> Memory:
    return Memory(
        memory_id, f"合成记忆 {memory_id}", padded_terms(parts, length), privacy=privacy
    )


#: k1 = 1.2: 13 x 备份 in a short document against 1 x 迁移 in a long one.
#: (With a single query term the order cannot depend on k1 at all, so the
#: fixture needs two terms.)
K1_MEMORIES: tuple[Memory, ...] = (
    _fixture("k1-b", ["备份"] * 13, 240),
    _fixture("k1-c3", ["备份"], 240),
    _fixture("k1-c4", ["备份"], 240),
    _fixture("k1-z", ["迁移"], 960),
)
K1_QUERY = "备份 迁移"
#: The order the spec formula gives for K1_MEMORIES (derivation in the test).
K1_EXPECTED_ORDER = ("k1-z", "k1-b", "k1-c3", "k1-c4")
#: The off-path order of the same vault (short-term hits in section-id order).
K1_OFF_ORDER = ("k1-b", "k1-c3", "k1-c4", "k1-z")

#: b = 0.75: the length normalisation decides the order of the two tail rows.
B_MEMORIES: tuple[Memory, ...] = (
    _fixture("b-a", ["备份"] * 8, 60),
    _fixture("b-b", ["备份"] * 2, 480),
    _fixture("b-filler", ["备份"], 120),
)
B_QUERY = "备份"
B_EXPECTED_ORDER = ("b-a", "b-filler", "b-b")
B_OFF_ORDER = ("b-a", "b-b", "b-filler")

#: tf counts non-overlapping occurrences: ov-b holds 'ababab'.
OVERLAP_MEMORIES: tuple[Memory, ...] = (
    _fixture("ov-a", ["备份"] * 2 + ["abab"], 60),
    _fixture("ov-b", ["ababab"], 480),
    _fixture("ov-filler", ["备份"], 240),
)
OVERLAP_QUERY = "备份 abab"
OVERLAP_EXPECTED_ORDER = ("ov-a", "ov-filler", "ov-b")

#: The statistics scope: one local-private memory that would move the visible
#: order if it were counted in N / avgdl.
STATS_VISIBLE_MEMORIES: tuple[Memory, ...] = (
    _fixture("st-a", ["备份"] * 2, 60, privacy="public"),
    _fixture("st-b", ["迁移"] * 2, 900, privacy="shared"),
    _fixture("st-c", ["备份"], 240, privacy="shared"),
)
#: The hidden memory of the statistics fixture: one 迁移 in a 60-character body.
#: Counting it in N / avgdl / df flips the visible order (derivation in
#: `test_admission.py`): df(备份) stays 2 while df(迁移) becomes 2, so st-a
#: (1.2221) overtakes st-b (0.6343).  A hidden row that only repeats 备份 would
#: *not* flip it (st-b 1.1015 stays above st-a 0.6288), which would make every
#: "the hidden row is not counted" assertion vacuous.
STATS_PRIVATE_MEMORY = _fixture("st-priv", ["迁移"], 60, privacy="local-private")
STATS_QUERY = "备份 迁移"
#: The order the spec formula gives for the admitted rows (derivation in the test).
STATS_EXPECTED_ORDER = ("st-b", "st-a", "st-c")
#: The off-path order of the same rows.
STATS_OFF_ORDER = ("st-a", "st-b", "st-c")
#: The order the spec formula gives once st-a is not admitted (a catalogue
#: tombstone on `mem:st-a`): N = 2, avgdl = (911 + 251) / 2 = 581,
#: df(备份) = 1, df(迁移) = 1, both idf = ln 2 = 0.693147,
#: st-b: dl 911, tf(迁移) 2, norm 1.711185 -> 0.821766
#: st-c: dl 251, tf(备份) 1, norm 0.688702 -> 0.902957
#: so st-c ranks above st-b.  This is the expectation a *stale* admitted set
#: (one that still counts st-a) cannot produce: with st-a in the statistics the
#: order stays st-b, st-c.
STATS_TOMBSTONED_ORDER = ("st-c", "st-b")


def stats_memories(*, with_private: bool) -> list[Memory]:
    memories = list(STATS_VISIBLE_MEMORIES)
    if with_private:
        memories.append(STATS_PRIVATE_MEMORY)
    return memories


#: The same shape as `STATS_PRIVATE_MEMORY` (one 迁移 in a 60 character body),
#: but **visible** to the caller.  Counting it in N / avgdl flips the visible
#: order exactly like the private row does, so a memory that is in the notes
#: index and unreadable at query time can be pinned as "not counted" --
#: `STATS_PRIVATE_MEMORY` cannot be used for that, because its clearance
#: filter would exclude it from the statistics anyway.
STATS_UNREADABLE_MEMORY = _fixture("st-unread", ["迁移"], 60, privacy="shared")


def stats_memories_unreadable() -> list[Memory]:
    """The visible rows plus the visible-but-unreadable row."""
    return list(STATS_VISIBLE_MEMORIES) + [STATS_UNREADABLE_MEMORY]


#: Per-field term frequency (docs: 「`tf` counts non-overlapping occurrences,
#: ignoring ASCII case, per field」): a term that only straddles the
#: content/title boundary must not be counted.  `bx-x`'s content ends with 备
#: and its title starts with 份, so a joined text *without* a field separator
#: would hold a third 备份; the field-wise count sees two.
BOUNDARY_QUERY = "备份"
BOUNDARY_MEMORIES: tuple[Memory, ...] = (
    Memory("bx-y", "合成记忆 bx-y", padded_terms(["备份", "备份"], 100)),
    Memory("bx-x", "份合成记忆 bx-x", padded_terms(["备份", "备份"], 128) + " 备"),
)
#: The order the spec formula gives (derivation in the test).
BOUNDARY_EXPECTED_ORDER = ("bx-y", "bx-x")


#: (body length, {term: non-overlapping occurrences}) every fixture must have.
_FIXTURE_SHAPES: dict[str, tuple[int, dict[str, int]]] = {
    "k1-b": (240, {"备份": 13}),
    "k1-c3": (240, {"备份": 1}),
    "k1-c4": (240, {"备份": 1}),
    "k1-z": (960, {"迁移": 1}),
    "b-a": (60, {"备份": 8}),
    "b-b": (480, {"备份": 2}),
    "b-filler": (120, {"备份": 1}),
    "ov-a": (60, {"备份": 2, "abab": 1}),
    "ov-b": (480, {"abab": 1}),
    "ov-filler": (240, {"备份": 1}),
    "st-a": (60, {"备份": 2}),
    "st-b": (900, {"迁移": 2}),
    "st-c": (240, {"备份": 1}),
    "st-priv": (60, {"迁移": 1}),
    "st-src": (60, {"迁移": 1}),
    "bx-y": (100, {"备份": 2}),
    "bx-x": (130, {"备份": 2}),
}


def assert_formula_fixture_shapes() -> None:
    """The term counts and body lengths the four fixtures were derived under.

    The expected orders are computed from exactly these numbers, so a drift in
    the padding helper must fail here instead of turning a ranking test into a
    test of something else.
    """
    everything = (
        list(K1_MEMORIES)
        + list(B_MEMORIES)
        + list(OVERLAP_MEMORIES)
        + list(STATS_VISIBLE_MEMORIES)
        + [STATS_PRIVATE_MEMORY, STATS_SOURCE_MEMORY]
        + list(BOUNDARY_MEMORIES)
    )
    assert {memory.id for memory in everything} == set(_FIXTURE_SHAPES)
    for memory in everything:
        length, counts = _FIXTURE_SHAPES[memory.id]
        assert len(memory.body) == length, (memory.id, len(memory.body))
        for term, count in counts.items():
            assert memory.body.count(term) == count, (
                memory.id,
                term,
                memory.body.count(term),
            )
    # The boundary the per-field fixture depends on: the content of bx-x ends
    # with 备 and its title starts with 份, and neither title holds a 备份 of
    # its own (so the field-wise count is exactly two).
    bx_x = next(memory for memory in BOUNDARY_MEMORIES if memory.id == "bx-x")
    assert bx_x.body.endswith("备"), "bx-x 的正文必须以 备 结尾"
    assert bx_x.title.startswith("份"), "bx-x 的标题必须以 份 开头"
    for memory in BOUNDARY_MEMORIES:
        assert "备份" not in memory.title, (memory.id, memory.title)


# --------------------------------------------------------------------------- #
# Changing a vault between two calls of the same process
# --------------------------------------------------------------------------- #
def memory_path(vault: Path, memory_id: str) -> Path:
    return Path(vault) / "memories" / f"{memory_id}.md"


def age_memory_mtimes(vault: Path, *, seconds: float = 3600.0) -> None:
    """Put every memory file's mtime in the past.

    The product keeps an admitted-id set only for a vault whose memory files are
    all older than two seconds (docs: "Files changed in the last two seconds are
    never cached"), so a test that wants the *cached* path has to age them.
    """
    stamp = time.time() - seconds
    for path in sorted((Path(vault) / "memories").glob("*.md")):
        os.utime(path, (stamp, stamp))


def touch_memory(vault: Path, memory_id: str) -> None:
    """mtime = now: the file sits inside the two-second window, so the admitted
    id set of this vault must not be kept (the *recomputed* arm of a test)."""
    now = time.time()
    os.utime(memory_path(vault, memory_id), (now, now))


def _split_frontmatter(text: str) -> tuple[str, str]:
    marker = "\n---\n"
    head, separator, tail = text.partition(marker)
    assert separator, "记忆文件没有 frontmatter 结束标记"
    return head + separator, tail


def rewrite_memory(
    vault: Path,
    memory_id: str,
    *,
    privacy: str | None = None,
    source: str | None = None,
    body: str | None = None,
) -> Path:
    """Rewrite one memory file in place (same inode)."""
    path = memory_path(vault, memory_id)
    text = path.read_text(encoding="utf-8")
    if privacy is not None:
        text = re.sub(r"(?m)^privacy: .*$", f"privacy: {privacy}", text, count=1)
    if source is not None:
        text = re.sub(r"(?m)^source: .*$", f"source: {source}", text, count=1)
    if body is not None:
        head, _ = _split_frontmatter(text)
        text = head + "\n" + body + "\n"
    path.write_text(text, encoding="utf-8")
    return path


def rewrite_memory_keeping_size_and_mtime(
    vault: Path,
    memory_id: str,
    *,
    privacy: str,
    must_keep: tuple[str, ...] = (),
) -> Path:
    """Rewrite the privacy field, then put size and mtime_ns back.

    spec Scenario Outline: "改写 M 后用 os.utime 把 mtime 恢复为原值且保持文件
    大小不变".  Only ctime still moves, so a generation that ignored ctime would
    serve the old admitted set here.
    """
    path = memory_path(vault, memory_id)
    before = path.read_bytes()
    stat_before = path.stat()
    text = before.decode("utf-8")
    text = re.sub(r"(?m)^privacy: .*$", f"privacy: {privacy}", text, count=1)
    head, tail = _split_frontmatter(text)
    body = tail[1:-1] if tail.endswith("\n") else tail[1:]
    delta = len(text.encode("utf-8")) - len(before)
    if delta > 0:
        assert len(body) > delta, f"正文太短，无法在保持大小的前提下改 privacy: {memory_id}"
        body = body[: len(body) - delta]
    elif delta < 0:
        body = body + " " * (-delta)
    for term in must_keep:
        assert term in body, f"改写后正文丢了查询词 {term!r}: {body!r}"
    data = (head + "\n" + body + "\n").encode("utf-8")
    assert len(data) == len(before), (len(data), len(before))
    path.write_bytes(data)
    os.utime(path, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
    return path


def atomic_replace_memory(vault: Path, memory_id: str, *, privacy: str) -> Path:
    """Write a temporary file and rename it over the memory (a new inode)."""
    path = memory_path(vault, memory_id)
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^privacy: .*$", f"privacy: {privacy}", text, count=1)
    temporary = path.with_name(path.name + ".acceptance-tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)
    return path


def remove_memory(vault: Path, memory_id: str) -> None:
    memory_path(vault, memory_id).unlink()


def set_memory_mode(vault: Path, memory_id: str, mode: int) -> None:
    os.chmod(memory_path(vault, memory_id), mode)


def rebuild_notes_index(vault: Path) -> None:
    """Refresh the notes index the way the spec says it is refreshed.

    Spec (r5 revision; design「minimax r3 验收 REJECT 的裁定」Q7): 「刷新 notes
    索引」指删除 `.memory-hybrid.sqlite` 与 `.memory-hybrid.manifest.json` 后由下一次
    `memory_search` 重建（或在全新目录构建一个新库）；`memfw index rebuild`
    不刷新该文件（见已知限制）。

    `memfw index rebuild` rebuilds `index.sqlite3` and leaves the notes index
    alone, so a memory that appears after the first search never reaches the
    notes index.  The projection is derived and rebuildable (docs), so deleting
    both files is how a test puts such a memory into the index.
    """
    for name in (surface.NOTES_INDEX_NAME, surface.NOTES_MANIFEST_NAME):
        path = Path(vault) / name
        if path.exists():
            path.unlink()


# --------------------------------------------------------------------------- #
# The hidden-memory flavours of the statistics fixture
# --------------------------------------------------------------------------- #
#: A source the visible memories do not carry: a memory the caller filters out
#: by source (the "remote" flavour of a hidden memory).
HIDDEN_SOURCE = "remote-conductor"


def stats_hidden_memory(kind: str) -> Memory:
    """The statistics fixture's hidden memory, hidden by privacy or by source.

    Both flavours have the same body (60 characters, one 迁移), the shape that
    flips the visible order when it is counted in N / avgdl / df.
    """
    base = STATS_PRIVATE_MEMORY
    if kind == "privacy":
        return base
    if kind == "source":
        return Memory(base.id, base.title, base.body, privacy="public", source=HIDDEN_SOURCE)
    raise ValueError(f"unknown hidden kind: {kind!r}")


def stats_memories_hidden(kind: str | None) -> list[Memory]:
    memories = list(STATS_VISIBLE_MEMORIES)
    if kind is not None:
        memories.append(stats_hidden_memory(kind))
    return memories


#: A second hidden row of the statistics fixture, hidden by `source` instead of
#: by privacy, so a vault can carry both flavours at once (the parameter-set
#: test needs a row for each admission dimension to bite).
STATS_SOURCE_MEMORY = Memory(
    "st-src",
    "合成记忆 st-src",
    padded_terms(["迁移"], 60),
    privacy="public",
    source=HIDDEN_SOURCE,
)


def stats_memories_both_hidden() -> list[Memory]:
    """The visible rows plus one `local-private` row and one other-source row."""
    return list(STATS_VISIBLE_MEMORIES) + [STATS_PRIVATE_MEMORY, STATS_SOURCE_MEMORY]


# --------------------------------------------------------------------------- #
# The section-cap fixture with hidden memories
# --------------------------------------------------------------------------- #
#: The graded term repetitions of the visible cap rows: row `index` repeats
#: "备份 迁移" `CAP_REPEATS[index % 3]` times per section and every visible
#: section is padded to `CAP_SECTION_CHARS` characters, so `dl` is identical
#: and only the term frequency differs.  Without the grading the rows tie on the
#: joint score, the tie-break is the section id, and the joint answer becomes
#: indistinguishable from the off answer: the response carries no positive
#: "joint scoring ran" field and its scores are rank-based (`1/(60+rank)`), so
#: only the order can tell the two apart.
CAP_REPEATS: tuple[int, ...] = (1, 2, 3)
CAP_SECTION_CHARS = 80

#: The joint order the spec formula gives for the three graded rows.  With equal
#: `dl` (`dl / avgdl = 1`) the saturated term score is
#: `f(r) = r (k1 + 1) / (r + k1)` = 1.0 / 1.375 / 1.5714 for r = 1 / 2 / 3, and
#: both terms have the same `df` (3 of 3 rows), so the two idf values are equal
#: and cannot change the order: cap-00002 > cap-00001 > cap-00000.
CAP_VISIBLE_EXPECTED_ORDER: tuple[str, ...] = ("cap-00002", "cap-00001", "cap-00000")
#: The off-path order of the same rows (short-term hits in section-id order).
CAP_VISIBLE_OFF_ORDER: tuple[str, ...] = ("cap-00000", "cap-00001", "cap-00002")


def _cap_visible_line(index: int, section: int, repeats: int) -> str:
    """One visible cap section, padded to `CAP_SECTION_CHARS` characters."""
    terms = "备份 迁移 " * repeats
    core = f"# 小节{section}\n第{index}条记忆第{section}节 {terms}filler 文本。"
    assert len(core) <= CAP_SECTION_CHARS, (index, section, len(core))
    return core + "填" * (CAP_SECTION_CHARS - len(core)) + "\n"


def cap_memories_mixed(
    n_visible: int,
    sections_each: int,
    *,
    n_hidden: int = 0,
    hidden_terms: bool = False,
    extra_visible_sections: int = 0,
) -> list[Memory]:
    """`n_visible` public memories plus `n_hidden` local-private ones.

    The hidden memories carry no query term unless `hidden_terms` is set: the
    spec's scenario adds "一条不含任何查询词的 local-private 记忆".  The visible
    rows are graded (see `CAP_REPEATS`) so that the joint ranking is observable.
    """
    memories: list[Memory] = []
    for index in range(n_visible):
        count = sections_each + (extra_visible_sections if index == n_visible - 1 else 0)
        repeats = CAP_REPEATS[index % len(CAP_REPEATS)]
        body = "\n".join(
            _cap_visible_line(index, section, repeats) for section in range(count)
        )
        memories.append(Memory(f"cap-{index:05d}", f"合成记忆 {index:05d}", body))
    for index in range(n_hidden):
        terms = "备份 迁移 " if hidden_terms else ""
        body = "\n".join(
            f"# 小节{section}\n第{index}条隐藏记忆第{section}节 {terms}filler 文本。\n"
            for section in range(sections_each)
        )
        memories.append(
            Memory(f"hid-{index:05d}", f"隐藏记忆 {index:05d}", body, privacy="local-private")
        )
    return memories


def assert_cap_fixture_shape() -> None:
    """The shape `CAP_VISIBLE_EXPECTED_ORDER` was derived under."""
    memories = cap_memories_mixed(3, 1)
    assert [memory.id for memory in memories] == list(CAP_VISIBLE_OFF_ORDER)
    assert len({len(memory.body) for memory in memories}) == 1, (
        f"可见行正文长度不一致: {[len(memory.body) for memory in memories]}"
    )
    assert len({len(memory.title) for memory in memories}) == 1
    for index, memory in enumerate(memories):
        repeats = CAP_REPEATS[index % len(CAP_REPEATS)]
        for term in ("备份", "迁移"):
            assert memory.body.count(term) == repeats, (
                memory.id,
                term,
                memory.body.count(term),
                repeats,
            )
    # The hidden rows of the same fixture (both flavours of the scenario).
    hidden_plain = cap_memories_mixed(3, 1, n_hidden=1)[-1]
    assert hidden_plain.id == "hid-00000" and hidden_plain.privacy == "local-private"
    for term in ("备份", "迁移"):
        assert hidden_plain.body.count(term) == 0, (term, hidden_plain.body)
    hidden_terms = cap_memories_mixed(3, 1, n_hidden=1, hidden_terms=True)[-1]
    assert hidden_terms.id == "hid-00000" and hidden_terms.privacy == "local-private"
    for term in ("备份", "迁移"):
        assert hidden_terms.body.count(term) == 1, (term, hidden_terms.body)


def perf_memories_mixed(count: int) -> list[Memory]:
    """`count` synthetic Chinese memories, two sections each, a quarter of them
    `local-private` and a quarter `shared` (the latency gate's corpus)."""
    memories: list[Memory] = []
    for index in range(count):
        topic = _PERF_TOPICS[index % len(_PERF_TOPICS)]
        lead = _PERF_FILLER[index % len(_PERF_FILLER)]
        second = _PERF_TOPICS[(index * 7 + 3) % len(_PERF_TOPICS)]
        body = (
            f"# 背景\n{lead}{topic}的安排，编号 {index}。\n\n"
            f"# 结论\n{lead}{second}与{topic}的配合，编号 {index}。\n"
        )
        slot = index % 4
        privacy = "local-private" if slot == 3 else ("shared" if slot == 1 else "public")
        memories.append(
            Memory(f"perf-{index:05d}", f"合成记忆 {index:05d}", body, privacy=privacy)
        )
    return memories
