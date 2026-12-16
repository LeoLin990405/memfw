"""Acceptance nodes for the r8 supplementary scenarios of the openspec change
'fix-privacy-fail-closed-and-lineage' (card agy-sliceA-r8, section「本卡补充场景」:
7 Requirements, 12 Scenarios).  Written by the independent acceptance author
(Claude, r8 T, 2026-12-15) from the card and the specs only; no product source,
no development report.  The planner adopted the card's recommended answers to
Q1-Q6 on 2026-12-15; nodes that depend on one of them say so.

Requirement and scenario titles are quoted verbatim from the card:

    ### Requirement: 投影导出按统一规则判定 meta 隐私（I1、I2、N-r7-1、M13）
    #### Scenario: QMD=1 时 meta 比 frontmatter 严，正文不写出
    #### Scenario: QMD 未设时，meta 为畸形值或未知值，正文不写出
    #### Scenario: meta 与 frontmatter 同为 public 时不多扣
    #### Scenario: meta 里的空串按畸形值失败关闭
    ### Requirement: Fleet recall 受统一开关约束（I4）
    #### Scenario: 含 local-private 的 clearance 下两工具结论一致
    ### Requirement: Fleet memory_search 的 summary 只取已判定的 live 快照（I6）
    #### Scenario: 私有记忆改成公开并改写正文后，旧正文不外泄
    ### Requirement: 开关值必须是 YAML 布尔（裁定 :91-93）
    #### Scenario: 非布尔值报 config_error
    #### Scenario: YAML 1.1 布尔拼写照常生效
    #### Scenario: 缺键时按默认开
    ### Requirement: sidecar 墓碑拒绝硬链接（M10）
    #### Scenario: sidecar 被硬链接到 vault 外的文件
    ### Requirement: candidate-apply 成功预演不带出已删记忆标题（M4，随开关）
    #### Scenario: 成功预演的输出过滤已删标题

The twelfth scenario (Requirement「开关关闭时 null 隐私值按基线处理（I3）」,
Scenario「完整 clearance 能读到自己的 null 条目」) and the switch-off half of the
M4 scenario are golden comparisons against v0.8.2; they live with the rollback
golden in 'test_rollback_switches.py'.

Categories (common rules §4): a node that pins behaviour v0.8.2 does not have is
red there for that reason (an assertion, never an import error); a node whose
behaviour v0.8.2 already has is a guard and green on both refs.  No node here
carries an xfail: the 0.8.3-a integration tip 9c281d89 carries the r8 delivery.

Black box only: the public 'memfw' CLI and the public stdio MCP server
('memfw-mcp', native and '--fleet-compat') through 'pl_support'; every process
runs in the isolated HOME it sets up; all data is synthetic.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pl_rollback_fixture as F
import pl_support as P
import pytest
import yaml

# ---------------------------------------------------------------------------
# Requirement: 投影导出按统一规则判定 meta 隐私（I1、I2、N-r7-1、M13）
# ---------------------------------------------------------------------------

META_MARK = "plr8meta"

#: Lifecycle-source (meta) privacy values, keyed by a short name.  ``ABSENT``
#: means the meta item carries no ``privacy`` key.
META_VALUES: dict[str, object] = {
    "lp": "local-private",
    "conf": "confidential",
    "empty": "",
    "blank": "   ",
    "number": 7,
    "list": ["public"],
    "bool": True,
    "mapping": {"level": "public"},
    "public": "public",
    "absent": P.ABSENT,
    "null": None,
}

#: Frontmatter levels the meta values are paired with (card: "frontmatter 为
#: public（另一组为 shared）").
FM_LEVELS: tuple[str, ...] = ("public", "shared")

#: Scenario 1: meta stricter than the frontmatter.
STRICTER_META: tuple[str, ...] = (
    "lp",
    "conf",
    "empty",
    "blank",
    "number",
    "list",
    "bool",
    "mapping",
)

#: Scenario 2: malformed or unknown meta (the empty string is scenario 4, M13).
MALFORMED_OR_UNKNOWN_META: tuple[str, ...] = ("blank", "number", "list", "bool", "mapping", "conf")


def _meta_mid(fm: str, meta: str) -> str:
    return f"m-r8-{fm}-{meta}"


def _meta_body(mid: str) -> str:
    return f"{META_MARK} {mid} body"


@pytest.fixture(scope="module")
def meta_vault(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    """Default vault (switches on): one row per (frontmatter level, meta value)."""
    root = tmp_path_factory.mktemp("r8-meta")
    vault = P.init_vault(root / "vault")
    items: list[dict[str, Any]] = []
    for fm in FM_LEVELS:
        for meta, value in META_VALUES.items():
            mid = _meta_mid(fm, meta)
            P.write_memory(vault, mid, _meta_body(mid) + "\n", privacy=fm, title=f"pl-r8-{mid}")
            item: dict[str, Any] = {"path": f"memories/{mid}.md", "lifecycle": "active"}
            if value is not P.ABSENT:
                item["privacy"] = value
            items.append(item)
    P.rebuild_index(vault)
    source = root / "memory-meta-index.json"
    source.write_text(
        json.dumps(
            {
                "generated_at": "2026-01-01T00:00:00Z",
                "root": str(vault),
                "stats": {},
                "items": items,
            }
        ),
        encoding="utf-8",
    )
    return SimpleNamespace(vault=vault, lifecycle_source=source)


def _projection_export(
    mv: SimpleNamespace, out: Path, *, skip: str | None, qmd: str | None
) -> set[str]:
    """Run 'memfw projection export'; return the ids whose body marker was written."""
    args: list[object] = [
        "projection",
        "export",
        "-r",
        mv.vault,
        "--out",
        out,
        "--lifecycle-source",
        mv.lifecycle_source,
    ]
    if skip is not None:
        args += ["--skip-privacy", skip]
    env = {"MEMFW_CATALOG_ADMIT_QMD": qmd} if qmd is not None else None
    proc = P.run_cli(*args, env=env)  # pl_support scrubs an inherited MEMFW_CATALOG_ADMIT_QMD
    assert proc.returncode == 0, (
        f"memfw projection export (skip={skip!r}, QMD={qmd!r}) exited {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-1500:]}\nstderr:\n{proc.stderr[-1500:]}"
    )
    blob = "\n".join(
        p.read_bytes().decode("utf-8", errors="replace")
        for p in sorted(out.rglob("*"))
        if p.is_file()
    )
    return {
        _meta_mid(fm, meta)
        for fm in FM_LEVELS
        for meta in META_VALUES
        if _meta_body(_meta_mid(fm, meta)) in blob
    }


@pytest.mark.parametrize("skip", [None, "local-private"], ids=["qmd1-default", "qmd1-skip-lp"])
def test_r8_qmd1_meta_stricter_than_frontmatter_withholds_body(
    meta_vault: SimpleNamespace, tmp_path: Path, skip: str | None
) -> None:
    """Requirement: 投影导出按统一规则判定 meta 隐私（I1、I2、N-r7-1、M13）
    Scenario: QMD=1 时 meta 比 frontmatter 严，正文不写出

    GIVEN frontmatter 'public'（另一组 'shared'）的记忆，meta 分别写
    'local-private'、'confidential'、空串、纯空白、数字、列表、布尔、映射，正文各含
    唯一标记串；'MEMFW_CATALOG_ADMIT_QMD=1'
    WHEN 'memfw projection export --lifecycle-source <meta>'，再加
    '--skip-privacy local-private' 跑一次
    THEN 这些标记串都不出现在输出目录的任何文件里；meta 也写 'public' 的对照出现
    """
    written = _projection_export(meta_vault, tmp_path / "out", skip=skip, qmd="1")
    controls = {_meta_mid(fm, "public") for fm in FM_LEVELS}
    assert controls <= written, (
        f"control: meta 'public' rows must be written (QMD=1, skip={skip!r}); "
        f"missing {sorted(controls - written)}"
    )
    leaked = sorted(
        mid
        for mid in (_meta_mid(fm, meta) for fm in FM_LEVELS for meta in STRICTER_META)
        if mid in written
    )
    assert not leaked, (
        f"QMD=1 (skip={skip!r}) wrote the body of rows whose meta privacy is stricter "
        f"than their public/shared frontmatter: {leaked}"
    )


def test_r8_qmd_unset_malformed_or_unknown_meta_withholds_body(
    meta_vault: SimpleNamespace, tmp_path: Path
) -> None:
    """Requirement: 投影导出按统一规则判定 meta 隐私（I1、I2、N-r7-1、M13）
    Scenario: QMD 未设时，meta 为畸形值或未知值，正文不写出

    GIVEN 同类 vault：frontmatter 为 public 或 shared，meta 为纯空白、数字、列表、
    布尔、映射或 'confidential'；另有一条 meta 显式写 'local-private'
    AND 不设 'MEMFW_CATALOG_ADMIT_QMD'
    WHEN 'memfw projection export … --skip-privacy local-private'
    THEN 这些条目和 meta 显式 'local-private' 那条一样，都不写出正文
    """
    written = _projection_export(meta_vault, tmp_path / "out", skip="local-private", qmd=None)
    controls = {_meta_mid(fm, "public") for fm in FM_LEVELS}
    assert controls <= written, (
        f"control: meta 'public' rows must be written; missing {sorted(controls - written)}"
    )
    explicit = sorted(_meta_mid(fm, "lp") for fm in FM_LEVELS if _meta_mid(fm, "lp") in written)
    assert not explicit, f"precondition: explicit meta local-private rows were written: {explicit}"
    leaked = sorted(
        mid
        for mid in (_meta_mid(fm, meta) for fm in FM_LEVELS for meta in MALFORMED_OR_UNKNOWN_META)
        if mid in written
    )
    assert not leaked, (
        "with QMD unset and --skip-privacy local-private, rows whose meta privacy is "
        f"malformed or unknown were written although explicit local-private is not: {leaked}"
    )


def test_r8_meta_and_frontmatter_public_are_not_over_withheld(
    meta_vault: SimpleNamespace, tmp_path: Path
) -> None:
    """Requirement: 投影导出按统一规则判定 meta 隐私（I1、I2、N-r7-1、M13）
    Scenario: meta 与 frontmatter 同为 public 时不多扣

    GIVEN meta 和 frontmatter 都是 'public' 的合成记忆，不设 QMD
    WHEN 'memfw projection export … --skip-privacy unknown'
    THEN 这些条目的正文照常写出

    The scenario's second THEN (the strict xfail 'meta-mirrors-qmd0-skip-unknown'
    of 'test_t6_r7_residues.py' flips to XPASS(strict) and loses its mark) is
    carried by that node itself: its mark was removed in r8 T after it
    XPASSed(strict) on 9c281d89.  Guard: v0.8.2 already writes these rows.
    """
    written = _projection_export(meta_vault, tmp_path / "out", skip="unknown", qmd=None)
    mid = _meta_mid("public", "public")
    assert mid in written, (
        f"QMD unset, --skip-privacy unknown: the meta=public / frontmatter=public row {mid} "
        f"was withheld (over-withholding); written={sorted(written)}"
    )


#: Scenario 4 modes.  The scenario says "默认导出，以及加 --skip-privacy
#: local-private 导出".  "默认导出" is read as the QMD=1 default projection
#: export (the spec's own term, privacy spec :127): with QMD unset and no
#: '--skip-privacy' the projection writes an explicit 'local-private' body by
#: design (ruling R2(b), pinned by 'test_t6_r7_residues.py'), so a body that
#: is local-private by the unified rule is written there too -- the
#: 'qmd-unset-default' parameter checks exactly that consistency instead
#: (spec gap, reported with this reading as the recommended answer).
_M13_MODES = [
    pytest.param("1", None, id="qmd1-default"),
    pytest.param(None, "local-private", id="qmd-unset-skip-lp"),
    pytest.param("1", "local-private", id="qmd1-skip-lp"),
    pytest.param(None, None, id="qmd-unset-default"),
]


@pytest.mark.parametrize(("qmd", "skip"), _M13_MODES)
def test_r8_meta_empty_string_fails_closed(
    meta_vault: SimpleNamespace, tmp_path: Path, qmd: str | None, skip: str | None
) -> None:
    """Requirement: 投影导出按统一规则判定 meta 隐私（I1、I2、N-r7-1、M13）
    Scenario: meta 里的空串按畸形值失败关闭

    GIVEN frontmatter 为 'public'、meta 为 'privacy: ""' 的一条记忆；另有 meta
    缺键、meta 为 null 的两条对照
    WHEN 分别做默认导出，以及加 '--skip-privacy local-private' 导出
    THEN 空串那条不写出正文；两条对照与 v0.8.2 上的处理相同，不收紧

    "不收紧" with a public frontmatter means the two controls are written, as
    v0.8.2 writes them in every mode used here (measured 2026-12-15).
    """
    written = _projection_export(meta_vault, tmp_path / "out", skip=skip, qmd=qmd)
    empty = _meta_mid("public", "empty")
    controls = [_meta_mid("public", "absent"), _meta_mid("public", "null")]
    missing = [mid for mid in controls if mid not in written]
    assert not missing, (
        f"QMD={qmd!r} skip={skip!r}: a meta item without a privacy key or with YAML null "
        f"must not tighten a public frontmatter, but {missing} were withheld"
    )
    if qmd is None and skip is None:
        explicit = _meta_mid("public", "lp")
        assert (empty in written) == (explicit in written), (
            "QMD unset, no --skip-privacy: the meta empty-string row must be treated like the "
            f"explicit meta local-private row; empty written={empty in written}, "
            f"explicit local-private written={explicit in written}"
        )
        return
    assert empty not in written, (
        f'QMD={qmd!r} skip={skip!r}: the meta privacy "" row was written; an empty string '
        "is malformed and SHALL read as local-private"
    )


# ---------------------------------------------------------------------------
# Requirement: Fleet recall 受统一开关约束（I4）
# ---------------------------------------------------------------------------

I4_MARK = "plr8fleet"
#: The seven shapes of the card's GIVEN (null plus the six malformed values).
I4_SHAPES: tuple[str, ...] = ("null", *P.MALFORMED_SHAPES)
I4_CONTROLS: dict[str, str] = {"m-r8-i4-lp": "local-private", "m-r8-i4-public": "public"}
I4_CLEARANCE = "public,shared,local-private"


def _i4_marker(mid: str) -> str:
    return f"{I4_MARK}{mid.replace('-', '')}q"


@pytest.fixture(scope="module")
def i4_results(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, list[str]]]:
    """Fleet ``memory_search`` and ``recall`` ids per marker, from one server process."""
    vault = P.init_vault(tmp_path_factory.mktemp("r8-i4") / "vault")
    rows: dict[str, object] = {f"m-r8-i4-{name}": P.FIELD_SHAPES[name] for name in I4_SHAPES}
    rows.update(I4_CONTROLS)
    for mid, privacy in rows.items():
        P.write_memory(vault, mid, f"{_i4_marker(mid)} body text\n", privacy=privacy, title=mid)
    P.rebuild_index(vault)
    out: dict[str, dict[str, list[str]]] = {"memory_search": {}, "recall": {}}
    with P.mcp_session(vault, fleet=True, clearance=I4_CLEARANCE) as session:
        for mid in rows:
            query = _i4_marker(mid)
            out["memory_search"][mid] = P.collect_ids(
                session.call_json("memory_search", {"query": query, "limit": 10})
            )
            out["recall"][mid] = P.collect_ids(
                session.call_json("recall", {"query": query, "limit": 10})
            )
    return out


def _fixture_ids(ids: list[str]) -> set[str]:
    return {i for i in ids if i.startswith("m-r8-i4-")}


def test_r8_fleet_recall_and_memory_search_agree_under_local_private_clearance(
    i4_results: dict[str, dict[str, list[str]]],
) -> None:
    """Requirement: Fleet recall 受统一开关约束（I4）
    Scenario: 含 local-private 的 clearance 下两工具结论一致

    GIVEN 开启 Fleet 兼容（'--fleet-compat'），开关保持默认（开）；七条合成记忆的
    隐私分别为 null、空串、纯空白、数字、列表、布尔、映射
    AND clearance 含 'local-private'（按公开文档，'MEMFW_MCP_CLEARANCE' 限定每个
    读工具，Fleet 兼容层同样读它）
    WHEN 在同一进程里，分别用 Fleet 'memory_search' 和 'recall' 检索各条的标记串
    THEN 两个工具返回的条目集合相同

    Explicit 'local-private' and 'public' controls must come back from both
    tools, so the comparison is not between two empty sets.  Guard on v0.8.2
    (both tools read the baseline way there); see the next node for the level.
    """
    for mid in I4_CONTROLS:
        for tool in ("memory_search", "recall"):
            assert mid in i4_results[tool][mid], (
                f"control: Fleet {tool} does not return {mid} under clearance {I4_CLEARANCE!r}: "
                f"{i4_results[tool][mid]}"
            )
    differ = {
        mid: (
            sorted(_fixture_ids(i4_results["memory_search"][mid])),
            sorted(_fixture_ids(i4_results["recall"][mid])),
        )
        for mid in i4_results["memory_search"]
        if _fixture_ids(i4_results["memory_search"][mid]) != _fixture_ids(i4_results["recall"][mid])
    }
    assert not differ, (
        "Fleet memory_search and recall disagree (memory_search ids, recall ids): "
        f"{json.dumps(differ, sort_keys=True)}"
    )


def test_r8_fleet_recall_reads_null_and_malformed_rows_as_local_private(
    i4_results: dict[str, dict[str, list[str]]],
) -> None:
    """Requirement: Fleet recall 受统一开关约束（I4）
    Scenario: 含 local-private 的 clearance 下两工具结论一致

    The switch the scenario binds both tools to, asserted directly.  With the
    switch on, the unified rule (privacy spec「缺失与畸形隐私值统一判定」) reads
    YAML null as the legacy default ('local-private' when unset) and every
    malformed value as 'local-private', so a clearance that admits
    'local-private' returns all seven rows from *both* tools.  Two tools that
    agree on the baseline reading (all seven withheld) would pass the node
    above without honouring the switch; this node tells them apart.
    """
    missing = {
        tool: sorted(
            f"m-r8-i4-{name}"
            for name in I4_SHAPES
            if f"m-r8-i4-{name}" not in i4_results[tool][f"m-r8-i4-{name}"]
        )
        for tool in ("memory_search", "recall")
    }
    assert not missing["memory_search"] and not missing["recall"], (
        f"under clearance {I4_CLEARANCE!r} with the switch on, rows that read as "
        f"local-private are missing: {missing}"
    )


# ---------------------------------------------------------------------------
# Requirement: Fleet memory_search 的 summary 只取已判定的 live 快照（I6）
# ---------------------------------------------------------------------------

I6_ALPHA = "plr8alphastale"
I6_A_ONLY_QUERY = "zebrafjord"
I6_A_ONLY_OTHER = "quokkaledger"
I6_BODY_A = f"{I6_A_ONLY_QUERY} {I6_ALPHA} {I6_A_ONLY_OTHER}"
I6_B_QUERY = "pelicanharbor"
I6_BODY_B = f"{I6_B_QUERY} published text"


@pytest.mark.parametrize("query", [I6_B_QUERY, I6_A_ONLY_QUERY], ids=["body-b-word", "body-a-word"])
@pytest.mark.parametrize("mode", ["fts", "hybrid"])
def test_r8_fleet_summary_never_carries_the_replaced_private_body(
    tmp_path: Path, mode: str, query: str
) -> None:
    """Requirement: Fleet memory_search 的 summary 只取已判定的 live 快照（I6）
    Scenario: 私有记忆改成公开并改写正文后，旧正文不外泄

    GIVEN 'memfw add --privacy local-private' 写入正文 A（含标记串 α）的记忆，
    'memfw index rebuild'，再 'memfw update <id> --privacy public --body <正文 B>'
    WHEN 在 Fleet 默认 clearance 下调用 'memory_search'，分别用 fts 和 hybrid 两种
    模式检索：一次用正文 B 里的词，一次用只在正文 A 里出现的词
    THEN 所有返回字段里都不出现 α，也不出现正文 A 的片段
    AND 只靠正文 A 里的词才能命中时，不返回这条记忆（卡注「待规格维护方确认措辞」，
    按裁定「命中后用 live 正文复核」推出）

    Each (mode, query) runs on a fresh vault in a fresh server with a single
    call: measured on v0.8.2 (2026-12-15), the stale text only shows on the
    first hybrid search of a server process.  The query word itself is never
    the checked fragment: the A-word query checks α and the *other* A-only
    word.  The B-word query is the positive control (the now public memory is
    returned).
    """
    vault = P.init_vault(tmp_path / "vault")
    proc = P.cli_ok(
        "add",
        "--title",
        "pl-r8-i6-title",
        "--body",
        I6_BODY_A,
        "--privacy",
        "local-private",
        "-r",
        vault,
        "--apply",
    )
    mid = proc.stdout.strip().splitlines()[-1].strip()
    assert (vault / "memories" / f"{mid}.md").is_file(), f"memfw add printed {proc.stdout!r}"
    P.rebuild_index(vault)
    P.cli_ok("update", mid, "--privacy", "public", "--body", I6_BODY_B, "-r", vault, "--apply")
    with P.mcp_session(vault, fleet=True) as session:
        response = session.call("memory_search", {"query": query, "limit": 10, "mode": mode})
    text = json.dumps(response, ensure_ascii=False)
    fragments = [I6_ALPHA, I6_A_ONLY_OTHER]
    if query != I6_A_ONLY_QUERY:
        fragments.append(I6_A_ONLY_QUERY)
    leaked = [f for f in fragments if f in text]
    assert not leaked, (
        f"Fleet memory_search mode={mode} query={query!r} returned text of the replaced "
        f"private body A: {leaked}\n{text[:1500]}"
    )
    ids = P.collect_ids(json.loads(_mcp_text(response)))
    if query == I6_B_QUERY:
        assert mid in ids, (
            f"control: the now public memory is not returned for a body-B word (mode={mode}): {ids}"
        )
    else:
        assert mid not in ids, (
            f"mode={mode}: the memory is returned for a word that only its replaced private "
            f"body A contains: {ids}"
        )


def _mcp_text(response: dict[str, Any]) -> str:
    """The text content of a successful ``tools/call`` response."""
    assert "error" not in response, f"MCP error: {response['error']}"
    result = response.get("result", {})
    assert not result.get("isError"), f"MCP tool error: {json.dumps(result)[:800]}"
    for item in result.get("content", []):
        if item.get("type") == "text":
            return str(item.get("text", ""))
    raise AssertionError(f"no text content: {json.dumps(result)[:800]}")


# ---------------------------------------------------------------------------
# Requirement: 开关值必须是 YAML 布尔（裁定 :91-93）
# ---------------------------------------------------------------------------

SW_MARK = "plr8switch"
SW_TOMB_BODY = f"{SW_MARK} synthetic body that was deleted once"
#: The two switches: section -> key (vault.yaml nested mappings).
SWITCHES: dict[str, str] = {"privacy": "missing_default_unified", "write": "tombstone_check"}
#: The card's five non-boolean values, as raw YAML text.
NON_BOOL_VALUES: dict[str, str] = {
    "str-false": '"false"',
    "zero": "0",
    "null": "null",
    "y": "y",
    "list-false": "[false]",
}
#: Key spellings (raw YAML) used by the literal and default scenarios.
KEY_SPELLINGS: dict[str, str] = {
    "true": "true",
    "false": "false",
    "no": "no",
    "off": "off",
    "yes": "yes",
    "on": "on",
}
#: A whole section that is not a mapping (ruling Q1: the switch is on).
SECTION_NOT_MAPPING: dict[str, str] = {
    "sect-int": "7",
    "sect-list": "[false]",
    "sect-str": '"false"',
    "sect-null": "null",
    "sect-false": "false",
}


def _switch_config(section: str, variant: str) -> str | None:
    """The raw YAML appended to vault.yaml for one variant (None: nothing)."""
    key = SWITCHES[section]
    if variant == "absent":
        return None
    if variant in KEY_SPELLINGS:
        return f"{section}:\n  {key}: {KEY_SPELLINGS[variant]}\n"
    if variant in NON_BOOL_VALUES:
        return f"{section}:\n  {key}: {NON_BOOL_VALUES[variant]}\n"
    return f"{section}: {SECTION_NOT_MAPPING[variant]}\n"


def _switch_vault(root: Path, section: str, variant: str) -> Path:
    """A fresh vault whose switch ``section`` is written as ``variant``.

    ``privacy``: a public row and an empty-string row (the switch decides
    whether a full local clearance sees the latter).  ``write``: a memory added
    and deleted with the default configuration (switch on, so the delete is
    recorded); the variant is written afterwards.
    """
    vault = P.init_vault(root / "vault")
    cfg = yaml.safe_load((vault / "vault.yaml").read_text(encoding="utf-8")) or {}
    assert section not in cfg, f"precondition: a fresh vault.yaml already has {section!r}"
    if section == "privacy":
        P.write_memory(vault, "m-r8-sw-public", f"{SW_MARK} public body\n", privacy="public")
        P.write_memory(vault, "m-r8-sw-empty", f"{SW_MARK} empty body\n", privacy="")
        P.rebuild_index(vault)
    else:
        P.cli_ok(
            "add",
            "--id",
            "m-r8-sw-gone",
            "--title",
            "pl-r8-sw-gone",
            "--body",
            SW_TOMB_BODY,
            "-r",
            vault,
            "--apply",
        )
        P.cli_ok("delete", "m-r8-sw-gone", "-r", vault, "--apply")
    extra = _switch_config(section, variant)
    if extra is not None:
        path = vault / "vault.yaml"
        path.write_text(path.read_text(encoding="utf-8") + "\n" + extra, encoding="utf-8")
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(loaded, dict) and section in loaded, f"vault.yaml did not load: {extra!r}"
    return vault


def _switch_command(section: str, vault: Path) -> subprocess.CompletedProcess[str]:
    """The card's command: 'memfw search <词>' (privacy) / 'memfw add --apply …' (write)."""
    if section == "privacy":
        return P.run_cli(
            "search",
            SW_MARK,
            "-r",
            vault,
            "-n",
            "50",
            "--json",
            env={"MEMFW_MCP_CLEARANCE": P.LOCAL_CLEARANCE},
        )
    return P.run_cli(
        "add",
        "--id",
        "m-r8-sw-again",
        "--title",
        "pl-r8-sw-again",
        "--body",
        SW_TOMB_BODY,
        "-r",
        vault,
        "--apply",
    )


def _normalized_run(proc: subprocess.CompletedProcess[str], vault: Path) -> str:
    """rc, stdout and stderr with every spelling of the vault path replaced."""
    text = f"rc={proc.returncode}\n--- stdout\n{proc.stdout}\n--- stderr\n{proc.stderr}"
    for variant in sorted({str(vault), os.path.realpath(vault)}, key=len, reverse=True):
        text = text.replace(variant, "<VAULT>")
    return text


@pytest.fixture(scope="module")
def switch_outputs(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """Lazily computed normalised command output per (section, variant)."""
    cache: dict[tuple[str, str], str] = {}

    def get(section: str, variant: str) -> str:
        if (section, variant) not in cache:
            root = tmp_path_factory.mktemp(f"r8-sw-{section}-{variant}")
            vault = _switch_vault(root, section, variant)
            cache[(section, variant)] = _normalized_run(_switch_command(section, vault), vault)
        return cache[(section, variant)]

    return get


def _assert_switch_measurable(switch_outputs: Any, section: str) -> None:
    """Non-vacuity: this fixture must tell the switch off from the switch on."""
    off = switch_outputs(section, "false")
    on = switch_outputs(section, "absent")
    assert off != on, (
        f"{section}.{SWITCHES[section]}: writing false changes nothing compared with the "
        f"default, so the switch is not honoured (or the fixture cannot measure it)\n{off[:800]}"
    )


@pytest.fixture(scope="module")
def config_error_envelope(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """The existing MCP config_error envelope of the ref under test.

    The public changelog describes it as the answer to a ``vault.yaml`` the
    server cannot parse ("the v0.8.1 envelope, the text config_error"), so it
    is measured on the same ref from such a vault, not hard-coded.
    """
    vault = P.init_vault(tmp_path_factory.mktemp("r8-sw-envelope") / "vault")
    path = vault / "vault.yaml"
    path.write_text(path.read_text(encoding="utf-8") + "\nbroken: [unclosed\n", encoding="utf-8")
    with P.mcp_session(vault) as session:
        response = session.call("memory_search", {"query": SW_MARK, "limit": 5, "mode": "fts"})
    assert "result" in response, f"reference envelope is not a tool result: {response}"
    return response["result"]


@pytest.mark.parametrize("value", list(NON_BOOL_VALUES))
@pytest.mark.parametrize("section", list(SWITCHES))
def test_r8_non_boolean_switch_value_is_config_error(
    tmp_path: Path, config_error_envelope: dict[str, Any], section: str, value: str
) -> None:
    """Requirement: 开关值必须是 YAML 布尔（裁定 :91-93）
    Scenario: 非布尔值报 config_error

    GIVEN vault.yaml 写 'privacy: {missing_default_unified: <值>}'，值分别为
    '"false"'、'0'、'null'、'y'、'[false]'；另一组对 'write: {tombstone_check: <值>}'
    取同样五种值
    WHEN 第一组运行 'memfw search <词>'，第二组运行 'memfw add --apply …'
    THEN 退出码 2，stderr 恰好一行 'error: config_error'，没有写任何文件
    AND 原生 MCP 'memory_search' 返回现有的 'config_error' 信封

    The MCP check runs for the 'privacy' group: 'memory_search' is a read entry
    governed by the privacy switch (ruling Q2: config_error on every entry that
    reads the switch).  "现有的信封" is measured on the same ref from an
    unparseable vault.yaml (fixture 'config_error_envelope').  "没有写任何文件"
    is checked as the byte snapshot of the whole vault before and after.
    """
    vault = _switch_vault(tmp_path, section, value)
    before = P.vault_snapshot(vault)
    proc = _switch_command(section, vault)
    after = P.vault_snapshot(vault)
    assert proc.returncode == 2, (
        f"{section}.{SWITCHES[section]}: {NON_BOOL_VALUES[value]} -> exit {proc.returncode}, "
        f"expected 2\nstdout:\n{proc.stdout[-800:]}\nstderr:\n{proc.stderr[-800:]}"
    )
    assert proc.stderr.splitlines() == ["error: config_error"], (
        f"stderr is not exactly one line 'error: config_error': {proc.stderr[-800:]!r}"
    )
    changed = sorted(set(before) ^ set(after)) + sorted(
        k for k in before.keys() & after.keys() if before[k] != after[k]
    )
    assert not changed, f"the refused command wrote files: {changed}"
    if section != "privacy":
        return
    with P.mcp_session(vault) as session:
        response = session.call("memory_search", {"query": SW_MARK, "limit": 5, "mode": "fts"})
    assert response.get("result") == config_error_envelope, (
        "native MCP memory_search does not answer with the existing config_error envelope\n"
        f"  got : {json.dumps(response)[:800]}\n  want: {json.dumps(config_error_envelope)}"
    )
    texts = [item.get("text") for item in config_error_envelope.get("content", [])]
    assert texts == ["config_error"], f"reference envelope text: {texts}"


@pytest.mark.parametrize("spelling", ["no", "off", "yes", "on"])
@pytest.mark.parametrize("section", list(SWITCHES))
def test_r8_yaml11_boolean_spellings_take_effect(
    switch_outputs: Any, section: str, spelling: str
) -> None:
    """Requirement: 开关值必须是 YAML 布尔（裁定 :91-93）
    Scenario: YAML 1.1 布尔拼写照常生效

    GIVEN 两个开关分别写 'no'、'off'、'yes'、'on'
    WHEN 运行同上的命令（'memfw search' 在完整本地 clearance 下；删除后再
    'memfw add --apply' 同一正文）
    THEN 'no'、'off' 的结果与写 'false' 逐字节一致；'yes'、'on' 的结果与不写这个键一致

    Each spelling runs on its own fresh vault; the vault path is normalised
    before the byte comparison.  The fixture must tell 'false' from the
    default, otherwise every comparison here would hold trivially.
    """
    _assert_switch_measurable(switch_outputs, section)
    reference = "false" if spelling in ("no", "off") else "absent"
    got = switch_outputs(section, spelling)
    want = switch_outputs(section, reference)
    assert got == want, (
        f"{section}.{SWITCHES[section]}: {spelling} differs from "
        f"{'false' if reference == 'false' else 'the missing key'}\n"
        f"{F.first_diff(got, want)}"
    )


@pytest.mark.parametrize("variant", ["absent", *SECTION_NOT_MAPPING])
@pytest.mark.parametrize("section", list(SWITCHES))
def test_r8_missing_switch_key_is_on(switch_outputs: Any, section: str, variant: str) -> None:
    """Requirement: 开关值必须是 YAML 布尔（裁定 :91-93）
    Scenario: 缺键时按默认开

    GIVEN vault.yaml 不写这两个键
    WHEN 运行同上的命令
    THEN 行为与显式写 'true' 一致，不报 'config_error'（段不是映射时怎么处理，见 Q1）

    The 'sect-*' parameters depend on ruling Q1 (planner, 2026-12-15: the card's
    recommended answer): a 'privacy' / 'write' section that is not a mapping
    (a number, a list, a string, YAML null, or the boolean 'false' written on the
    section itself) leaves the switch on.
    """
    _assert_switch_measurable(switch_outputs, section)
    got = switch_outputs(section, variant)
    want = switch_outputs(section, "true")
    assert "config_error" not in got, f"{section} {variant}: config_error reported\n{got[:800]}"
    assert got == want, (
        f"{section} {variant}: the result differs from writing {SWITCHES[section]}: true\n"
        f"{F.first_diff(got, want)}"
    )


# ---------------------------------------------------------------------------
# Requirement: sidecar 墓碑拒绝硬链接（M10）
# ---------------------------------------------------------------------------

SIDECAR = Path(".memfw") / "content-tombstones.jsonl"


def _sidecar_vault(root: Path) -> Path:
    vault = P.init_vault(root / "vault")
    P.cli_ok(
        "add",
        "--id",
        "m-r8-m10",
        "--title",
        "pl-r8-m10",
        "--body",
        "plr8sidecar synthetic body to delete",
        "-r",
        vault,
        "--apply",
    )
    (vault / SIDECAR).parent.mkdir(parents=True, exist_ok=True)
    return vault


def test_r8_hardlinked_tombstone_sidecar_is_refused_like_a_symlink(tmp_path: Path) -> None:
    """Requirement: sidecar 墓碑拒绝硬链接（M10）
    Scenario: sidecar 被硬链接到 vault 外的文件

    GIVEN '.memfw/content-tombstones.jsonl' 是一个指向 vault 外文件的硬链接
    WHEN 运行 'memfw delete <id> --apply'
    THEN 退出码和错误形态与审计 #2 I13 的符号链接变体相同；vault 外那个文件的
    字节不变

    The symlink variant is measured in the same run (same ref) instead of being
    copied from the audit.  The vault-outside file is empty -- a well-formed
    (zero-record) sidecar -- so a refusal can only come from the link, not from
    unparsable content.  Precondition (non-vacuity): with a regular empty
    sidecar the same delete succeeds and records its tombstone in that file.
    """
    regular = _sidecar_vault(tmp_path / "regular")
    (regular / SIDECAR).write_bytes(b"")
    proc = P.run_cli("delete", "m-r8-m10", "-r", regular, "--apply")
    assert proc.returncode == 0, (
        f"precondition: delete with a regular sidecar exited {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-800:]}\nstderr:\n{proc.stderr[-800:]}"
    )
    assert (regular / SIDECAR).read_bytes(), (
        f"precondition: a delete does not record its tombstone in {SIDECAR}, so a link at "
        "that path cannot be measured"
    )

    runs: dict[str, tuple[str, bytes]] = {}
    for kind in ("symlink", "hardlink"):
        vault = _sidecar_vault(tmp_path / kind)
        outside = tmp_path / kind / "outside-sidecar.jsonl"
        outside.write_bytes(b"")
        if kind == "symlink":
            (vault / SIDECAR).symlink_to(outside)
        else:
            os.link(outside, vault / SIDECAR)
            assert os.stat(vault / SIDECAR).st_nlink == 2, "precondition: hard link not made"
        proc = P.run_cli("delete", "m-r8-m10", "-r", vault, "--apply")
        runs[kind] = (_normalized_run(proc, vault), outside.read_bytes())
        assert outside.read_bytes() == b"", (
            f"{kind}: memfw delete wrote to the file outside the vault: "
            f"{outside.read_bytes()[:200]!r}"
        )
    symlink_out = runs["symlink"][0]
    assert not symlink_out.startswith("rc=0\n"), (
        f"the symlink variant (audit #2 I13) is expected to be refused:\n{symlink_out[:800]}"
    )
    hardlink_out = runs["hardlink"][0]
    assert hardlink_out == symlink_out, (
        "the hard-linked sidecar is not refused the way the symlinked one is\n"
        f"{F.first_diff(hardlink_out, symlink_out)}"
    )


# ---------------------------------------------------------------------------
# Requirement: candidate-apply 成功预演不带出已删记忆标题（M4，随开关）
# ---------------------------------------------------------------------------


def test_r8_successful_dry_run_omits_the_deleted_suggestion_title(tmp_path: Path) -> None:
    """Requirement: candidate-apply 成功预演不带出已删记忆标题（M4，随开关）
    Scenario: 成功预演的输出过滤已删标题

    GIVEN 开关开；一条预演能成功、输出会列出关联记忆标题的候选，其中一条关联
    记忆已被删除（构造同审计复现 'tombstone/repro/D/r4x.py'：候选在删除前暂存，
    'suggestions' 列出两条记忆及其标题，不带 'related'）
    WHEN 运行 'memfw candidate-apply <file>'（不带 '--apply'）
    THEN 输出里不含已删记忆的标题标记串

    The live memory's title is the positive control: it must still be printed,
    so the suggestions are part of the output and the check is not vacuous.
    The scenario's AND (both switches off -> byte identical to v0.8.2) is
    'test_rollback_candidate_apply_outputs_match_baseline[m4_success_dry_run]'.
    """
    vault = P.init_vault(tmp_path / "vault")
    v = str(vault)
    P.cli_ok(
        "add",
        "--id",
        "m-r8-m4-dead",
        "--title",
        F.CAND_DEAD_TITLE,
        "--body",
        "plr8m4 body of the suggested memory that is deleted",
        "-r",
        v,
        "--apply",
    )
    P.cli_ok(
        "add",
        "--id",
        "m-r8-m4-live",
        "--title",
        F.CAND_LIVE_TITLE,
        "--body",
        "plr8m4 body of the suggested memory that stays",
        "-r",
        v,
        "--apply",
    )
    candidate = F.stage_remember_candidate(
        vault,
        "r8-m4",
        "plr8m4 an unrelated synthetic note about kites",
        related=[],
        suggestions=[("m-r8-m4-dead", F.CAND_DEAD_TITLE), ("m-r8-m4-live", F.CAND_LIVE_TITLE)],
    )
    P.cli_ok("delete", "m-r8-m4-dead", "-r", v, "--apply")
    proc = P.run_cli("candidate-apply", candidate, "-r", v)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, (
        f"precondition: the dry run must succeed: rc={proc.returncode}\n{out[-1500:]}"
    )
    assert F.CAND_LIVE_TITLE in out, (
        "positive control: the live memory's suggestion title is not printed, so the check "
        f"below would be vacuous\n{out[-1500:]}"
    )
    assert F.CAND_DEAD_TITLE not in out, (
        f"the successful dry run prints the title of the deleted memory\n{out[-1500:]}"
    )
