"""M23 -- the derived ``placement`` field (black-box acceptance).

What is under test
------------------
Data architecture step 7 (0.8.0): a derived field, computed from ``links``,
that says where a memory sits (catalogue layer / metacognitive layer / plain
memory).  It is a *report only* field: it must not change any ranking or any
recall result, and it must not take over the name ``layer``.

The whole basis (no implementation source is read)
--------------------------------------------------
* design draft ``memfw-data-architecture-v1.md`` v1.1 line 139 -- the field is
  called ``placement`` and ``layer`` is already taken by
  current / consolidated / anchor; lines 140-142 -- the three layers; line 143 --
  the thresholds are to be measured, not guessed; lines 254-255 -- the guards
  ("embedder mismatch must not answer", "the default output stays byte
  identical before the switch is turned on"); line 299 -- the renaming.
* task book ``11-dev-placement.md`` line 13 (compute it from ``links``), line 14
  (the name is ``placement``, **not** ``layer``), line 15 (report only: counts
  by ``placement`` in ``memfw catalog status`` and ``retrieval_health``, and a
  test proving the recall result stays byte identical).
* ``contracts/catalog-v1.md`` line 63 -- ``ObjectRecord`` carries
  ``tier/stub/layer``; line 210-213 -- the fingerprint helpers (not used here).
* ``contracts/catalog-store-v1.md`` line 22-23 -- the catalogue performs **no**
  placement calculation; lines 353-357 -- deleting the catalogue and rebuilding
  produces byte identical canonical JSON; lines 371-373 -- what
  ``memfw catalog status`` reports.
* ``contracts/recall-kernel-v1.md`` lines 141-154 -- the ``retrieval_health``
  reason code table.

Discipline
----------
Black box: every observation goes through a published CLI or package surface.
No implementation source file is read to decide what is asserted, nothing is
downloaded, and every input is synthetic and lives under ``tmp_path``.

Where the contract does not fix something, the test says so: those cases are
marked ``xfail(strict=False)`` or ``skip`` and the reason names the contract
line that is missing.  The known gaps are:

* the *value vocabulary* of ``placement`` (the design draft names the layers in
  prose, never as a fixed word list);
* the *storage location* (column, JSON key, table) -- and
  ``catalog-store-v1.md:22-23`` explicitly excludes placement calculation from
  the catalogue, so where it lands is still undecided;
* the *count key name* in ``memfw catalog status`` and ``retrieval_health``;
* the *switch name* that turns the report on;
* the *comparison object* of "byte identical": the task book means the recall
  result, which has no fixed byte form in any contract.  The closest operable
  yardstick is the canonical JSON of ``memfw catalog export``
  (``catalog-store-v1.md:355-357``, :374-376) -- that is an **inference**, and
  the test says so.  See ``test_the_export_is_byte_identical_with_the_placement_switch_off_and_on``.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
from v08_support import require_attr, require_module, run_cli

# ---------------------------------------------------------------------------
# contract literals
# ---------------------------------------------------------------------------

#: design draft :139 and :299 -- ``layer`` is the current/consolidated/anchor
#: axis and must stay that axis.
LAYER_AXIS = ("current", "consolidated", "anchor")

#: The field name the derived value must carry (design draft :139, :299;
#: task book 11:14).
PLACEMENT_KEY = "placement"

#: The memory frontmatter the product's own loader accepts.
VAULT_YAML = """schema_version: 1
content_format: markdown-frontmatter
default_layer: current
default_tier: hot
permissions: propose_then_confirm
legacy_privacy_default: shared
runtime.recall.notes.tenant: default
"""

MEMORY_TEMPLATE = """---
id: {mid}
title: Memory {mid}
created_at: '2026-11-23T00:00:00.000000Z'
updated_at: '2026-11-23T00:00:00.000000Z'
layer: {layer}
tier: hot
tenant: default
source: manual
provenance: human-authored
anchor: null
tags: []
version: 1
summary: ''
is_stub: false
archive_ref: null
archived_hash: null
strength: 0.5
reference_count: 0
last_access_interval_days: null
manually_marked: false
group_key: null
recorded_at: '2026-11-23T00:00:00.000000Z'
---

body of {mid}
"""

NOTE_BODY = "# Acceptance\n\nA synthetic note body.\n"


# ---------------------------------------------------------------------------
# the synthetic vault
# ---------------------------------------------------------------------------


class SyntheticVault:
    """A throwaway vault under ``tmp_path``; nothing else is ever read."""

    def __init__(self, root: Path) -> None:
        self.root = root
        for name in ("memories", "notes", "note-meta", "_candidates/links"):
            (root / name).mkdir(parents=True, exist_ok=True)
        (root / "vault.yaml").write_text(VAULT_YAML, encoding="utf-8")

    def add_memory(self, mid: str, *, layer: str = "current") -> Path:
        path = self.root / "memories" / f"{mid}.md"
        path.write_text(
            MEMORY_TEMPLATE.format(mid=mid, layer=layer), encoding="utf-8"
        )
        return path

    def add_note(self, rel_path: str) -> Path:
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(NOTE_BODY, encoding="utf-8")
        return path

    def database(self) -> Path:
        return self.root / "catalog.sqlite3"


@pytest.fixture
def vault(tmp_path: Path) -> SyntheticVault:
    """One memory on the ``current`` layer and one note."""
    v = SyntheticVault(tmp_path / "vault")
    v.add_memory("m-alpha")
    v.add_note("notes/acceptance.md")
    return v


# ---------------------------------------------------------------------------
# CLI drivers
# ---------------------------------------------------------------------------


def _text(proc: Any, limit: int = 2000) -> str:
    raw = (proc.stdout + b"\n" + proc.stderr).decode("utf-8", "replace")
    return raw[-limit:]


def catalog_build(vault: SyntheticVault, *extra: str) -> Any:
    return run_cli(
        ["catalog", "build", "--vault", str(vault.root), *extra], cwd=vault.root
    )


def catalog_export(vault: SyntheticVault, *extra: str) -> Any:
    return run_cli(
        ["catalog", "export", "--vault", str(vault.root), *extra], cwd=vault.root
    )


def catalog_status(vault: SyntheticVault, *extra: str) -> Any:
    return run_cli(
        ["catalog", "status", "--vault", str(vault.root), *extra], cwd=vault.root
    )


def catalogue_product(vault: SyntheticVault) -> tuple[bytes, Any]:
    """Build the catalogue and return ``(export stdout bytes, status JSON)``.

    The build must succeed; ``catalog-store-v1.md:370-373`` says ``build`` is
    the only command that writes, and a failed build leaves no catalogue
    behind to look at.
    """
    build = catalog_build(vault)
    assert build.returncode == 0, (
        f"`memfw catalog build` 应当成功，却退出码 {build.returncode}：\n{_text(build)}"
    )
    export = catalog_export(vault)
    assert export.returncode == 0, (
        f"`memfw catalog export` 应当成功，却退出码 {export.returncode}：\n{_text(export)}"
    )
    status = catalog_status(vault)
    assert status.returncode == 0, (
        f"`memfw catalog status` 应当成功，却退出码 {status.returncode}：\n{_text(status)}"
    )
    try:
        status_json = json.loads(status.stdout.decode("utf-8"))
    except Exception as exc:
        raise AssertionError(
            f"catalog status 的 stdout 不是合法 JSON：{exc}\n{_text(status)}"
        ) from exc
    return export.stdout, status_json


def export_document(vault: SyntheticVault) -> Any:
    """The parsed canonical export document."""
    export = catalog_export(vault)
    assert export.returncode == 0, (
        f"`memfw catalog export` 应当成功，却退出码 {export.returncode}：\n{_text(export)}"
    )
    try:
        return json.loads(export.stdout.decode("utf-8"))
    except Exception as exc:
        raise AssertionError(
            f"export 的 stdout 不是合法 JSON：{exc}\n{_text(export)}"
        ) from exc


def _all_keys(document: Any) -> set[str]:
    """Every object key in a JSON document."""
    found: set[str] = set()
    stack: list[Any] = [document]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            found.update(str(key) for key in item)
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return found


# ---------------------------------------------------------------------------
# 1. the name: placement, never layer
# ---------------------------------------------------------------------------


def test_memfw_layer_set_rejects_a_value_outside_the_three_layer_values(
    vault: SyntheticVault,
) -> None:
    """design draft :139 and :299; task book 11:14 -- ``layer`` keeps its axis.

    The ``layer`` argument of ``memfw layer-set`` must still accept exactly
    current / consolidated / anchor.  If the derived field had taken the name
    over, the accepted values would have changed, and this test fails.
    """
    proc = run_cli(
        ["layer-set", "m-alpha", "not-a-layer", "--root", str(vault.root)],
        cwd=vault.root,
    )
    assert proc.returncode != 0, (
        "`memfw layer-set` 应当拒绝不在 current/consolidated/anchor 里的值，"
        f"却退出码 0：\n{_text(proc)}"
    )
    output = _text(proc)
    for value in LAYER_AXIS:
        assert value in output, (
            f"错误信息里没有列出 layer 轴的取值 {value!r}：\n{output}"
        )


def test_memfw_layer_set_still_moves_a_memory_across_the_layer_axis(
    vault: SyntheticVault,
) -> None:
    """design draft :139 -- the layer axis is still current/consolidated/anchor.

    The command still reports the same ``before`` / ``after`` pair, which is
    what a caller of the layer axis depends on.
    """
    proc = run_cli(
        [
            "layer-set",
            "m-alpha",
            "consolidated",
            "--root",
            str(vault.root),
            "--dry-run",
        ],
        cwd=vault.root,
    )
    assert proc.returncode == 0, (
        f"`memfw layer-set` 应当成功，却退出码 {proc.returncode}：\n{_text(proc)}"
    )
    try:
        payload = json.loads(proc.stdout.decode("utf-8"))
    except Exception as exc:
        raise AssertionError(
            f"layer-set 的 stdout 不是合法 JSON：{exc}\n{_text(proc)}"
        ) from exc
    assert payload["memory_id"] == "m-alpha", payload
    assert payload["before"] == "current", payload
    assert payload["after"] == "consolidated", payload


def test_the_contract_record_keeps_the_layer_axis_on_the_layer_field() -> None:
    """catalog-v1.md:63 with design draft :139 -- ``layer`` is the layer axis.

    ``ObjectRecord`` carries ``tier/stub/layer`` as admission metadata; the
    derived placement value must not land on that field.
    """
    package = require_module(
        "memfw_catalog_contract",
        why="catalog-v1.md:63 规定 ObjectRecord 带 tier/stub/layer 字段",
    )
    record_class = require_attr(
        package,
        "ObjectRecord",
        why="catalog-v1.md:63 规定 ObjectRecord 带 tier/stub/layer 字段",
    )
    default = record_class(ref="mem:probe", kind="memory")
    assert default.layer == "current", (
        f"ObjectRecord.layer 的默认值是 {default.layer!r}，layer 轴的默认值是 'current'"
    )
    for value in LAYER_AXIS:
        record = record_class(ref="mem:probe", kind="memory", layer=value)
        assert record.layer == value, (
            f"ObjectRecord(layer={value!r}).layer 是 {record.layer!r}"
        )


def test_the_catalogue_export_keeps_layer_on_the_layer_axis(vault: SyntheticVault) -> None:
    """design draft :139 and :299; task book 11:14 -- ``layer`` is not reused.

    Every ``layer`` the catalogue publishes must still be one of
    current / consolidated / anchor.  If the derived value had been written
    under the name ``layer``, the export would carry a value outside this set.
    """
    _stdout, _status = catalogue_product(vault)
    document = export_document(vault)
    objects = document.get("objects") or []
    assert objects, "导出的 objects 为空，这个断言没有测到东西"
    for row in objects:
        assert "layer" in row, f"导出的对象没有 layer 字段：{row}"
        assert row["layer"] in LAYER_AXIS, (
            f"导出的 layer 值 {row['layer']!r} 不在 layer 轴 {LAYER_AXIS} 里：{row}"
        )


# ---------------------------------------------------------------------------
# 2. byte identical output
# ---------------------------------------------------------------------------


def test_the_catalogue_export_is_byte_identical_across_a_rebuild(
    vault: SyntheticVault,
) -> None:
    """catalog-store-v1.md:353-357 -- a rebuild reproduces the same bytes.

    This is the yardstick the "byte identical" requirement needs: the export
    has to have a stable byte form before two runs can be compared at all.
    """
    _stdout, _status = catalogue_product(vault)
    first = catalog_export(vault).stdout
    vault.database().unlink()
    rebuilt = catalog_build(vault)
    assert rebuilt.returncode == 0, (
        f"重建应当成功，却退出码 {rebuilt.returncode}：\n{_text(rebuilt)}"
    )
    second = catalog_export(vault).stdout
    assert first == second, (
        "删掉目录库再重建，导出的 stdout 不是逐字节相同：\n"
        f"第一次 {first[:400]!r}\n第二次 {second[:400]!r}"
    )


def _discover_placement_switch() -> tuple[str, str] | None:
    """Look for a public switch that turns the placement report on.

    Only published surfaces are inspected: the CLI help texts and the process
    environment.  Returns ``("cli", token)`` or ``("env", name)``, or ``None``.

    No contract names the switch, so the test has to find it before it can
    compare the two arms.  A switch that lives in ``vault.yaml`` cannot be
    discovered this way -- no public surface lists the vault's keys -- and the
    test then reports that gap instead of guessing a key name.
    """
    help_commands = (
        ["--help"],
        ["catalog", "--help"],
        ["catalog", "build", "--help"],
        ["catalog", "status", "--help"],
        ["catalog", "export", "--help"],
    )
    for command in help_commands:
        proc = run_cli(command)
        text = _text(proc, limit=8000)
        for match in re.finditer(r"--[a-z0-9-]*placement[a-z0-9-]*", text):
            return ("cli", match.group(0))

    for name in os.environ:
        if "PLACEMENT" in name.upper():
            return ("env", name)

    return None


def test_the_export_is_byte_identical_with_the_placement_switch_off_and_on(
    vault: SyntheticVault,
) -> None:
    """task book 11:15 -- turning the report on must not change the output.

    **The comparison object is an inference.**  The task book means the recall
    result ("打开以后召回结果逐字节不变"), but no contract fixes a byte form for
    a recall result.  The closest operable yardstick is the canonical JSON of
    ``memfw catalog export`` (catalog-store-v1.md:355-357, :374-376), so that
    is what is compared here.

    Known risk, stated on purpose: the catalogue is explicitly *not* allowed to
    calculate a placement (catalog-store-v1.md:22-23), so a report that lives
    outside the catalogue keeps the export unchanged; but if the placement
    report is added to the export itself, the two arms legitimately differ and
    the byte identical requirement has to be read against the recall result
    instead.  The failure message says so.
    """
    switch = _discover_placement_switch()
    if switch is None:
        pytest.xfail(
            "契约没有规定 placement 开关的名字（design draft :139 只规定字段名，"
            "任务书 11:15 只说「只进报告」）；公开的 CLI 帮助、环境变量和模块属性里"
            "都没有找到带 placement 的开关，无法构造「开」的那一臂"
        )

    kind, token = switch
    if kind == "cli":
        off_args: list[str] = []
        on_args: list[str] = [token]
        off_env: dict[str, str] = {}
        on_env: dict[str, str] = {}
    else:
        off_args = []
        on_args = []
        off_env = {}
        on_env = {token: "1"}

    off_build = run_cli(
        ["catalog", "build", "--vault", str(vault.root), *off_args],
        cwd=vault.root,
        env=off_env,
    )
    assert off_build.returncode == 0, (
        f"关着开关的 build 应当成功，却退出码 {off_build.returncode}：\n"
        f"{_text(off_build)}"
    )
    off_export = run_cli(
        ["catalog", "export", "--vault", str(vault.root), *off_args],
        cwd=vault.root,
        env=off_env,
    ).stdout

    on_build = run_cli(
        ["catalog", "build", "--vault", str(vault.root), *on_args],
        cwd=vault.root,
        env=on_env,
    )
    assert on_build.returncode == 0, (
        f"开着开关的 build 应当成功，却退出码 {on_build.returncode}：\n"
        f"{_text(on_build)}"
    )
    on_export = run_cli(
        ["catalog", "export", "--vault", str(vault.root), *on_args],
        cwd=vault.root,
        env=on_env,
    ).stdout

    assert off_export == on_export, (
        "打开 placement 开关前后，`memfw catalog export` 的 stdout 不是逐字节相同。"
        "注意：口径是推断的（任务书 11:15 说的是召回结果，这里比的是导出）；"
        "如果差异只在新增的 placement 报告字段上，那么「逐字节不变」应当针对召回结果，"
        "而不是针对导出——这一点需要 Leo/Codex 裁定。"
        f"\n关：{off_export[:400]!r}\n开：{on_export[:400]!r}"
    )


# ---------------------------------------------------------------------------
# 3. the report
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=False,
    reason=(
        "契约没有规定 placement 的存储位置：design draft :139 只说「存在 L1」，"
        "没有说是哪张表、哪一列或哪个 JSON 键；catalog-store-v1.md:22-23 明确写着"
        "目录库不做 placement 计算，所以它落在哪里还没有定"
    ),
)
def test_the_placement_field_appears_in_the_catalogue_products(
    vault: SyntheticVault,
) -> None:
    """design draft :139 -- the derived field is called ``placement``.

    The name is the one thing the task book does fix (task book 11:14), so
    wherever the value ends up, the key must be spelled ``placement``.
    """
    _stdout, status_json = catalogue_product(vault)
    document = export_document(vault)
    keys = _all_keys(document)
    assert PLACEMENT_KEY in keys, (
        f"导出的 JSON 里没有 {PLACEMENT_KEY!r} 这个键；现有的键是 {sorted(keys)}"
    )
    assert PLACEMENT_KEY in _all_keys(status_json), (
        f"catalog status 的 JSON 里没有 {PLACEMENT_KEY!r} 这个键：{status_json}"
    )


@pytest.mark.xfail(
    strict=False,
    reason=(
        "契约没有规定计数的键名：任务书 11:15 说「memfw catalog status、"
        "retrieval_health 里按 placement 分别计数」，但 catalog-store-v1.md:371-373 "
        "列出的 status 字段里没有 placement，键名也没有写"
    ),
)
def test_the_placement_counts_appear_in_catalog_status(
    vault: SyntheticVault,
) -> None:
    """task book 11:15 -- the counts by placement show up in the status report."""
    _stdout, status_json = catalogue_product(vault)
    counts = status_json.get("counts")
    found = PLACEMENT_KEY in status_json or (
        isinstance(counts, dict) and PLACEMENT_KEY in counts
    )
    assert found, (
        f"catalog status 里没有按 placement 的计数；status 的键是 "
        f"{sorted(status_json)}，counts 是 {counts}"
    )


@pytest.mark.xfail(
    strict=False,
    reason=(
        "retrieval_health 的结构没有规定：recall-kernel-v1.md:141-154 只收现有的"
        "来源原因码，没有 placement 码；任务书 11:15 说「按 placement 分别计数」，"
        "但计数放在哪个字段、叫什么名字都没有写"
    ),
)
def test_the_placement_counts_appear_in_retrieval_health() -> None:
    """task book 11:15 -- ``retrieval_health`` also counts by placement.

    The published code table is the only fixed surface of ``retrieval_health``
    that can be read without a live recall, so it is what the test looks at.
    """
    health = require_module(
        "memfw.retrieval.health",
        why="recall-kernel-v1.md:141-154 规定 retrieval_health 的收码规则",
    )
    export = require_attr(
        health,
        "export_codes_json",
        why="retrieval_health 的唯一固定公开面是它的码表导出",
    )
    payload = export()
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    assert "placement" in text, (
        "retrieval_health 的码表里没有 placement 相关的条目："
        f"{text[:400]!r}"
    )
