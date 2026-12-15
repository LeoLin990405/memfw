"""Acceptance nodes for the r6 T6 residues R2(b), R3 and R4 of the openspec
change 'fix-privacy-fail-closed-and-lineage' (planner ruling「依据 Claude T6
r6」, 2026-12-07).  Written by the independent acceptance author (Claude, r7
T6); the development side did not write or see these nodes.

Black box only: the public 'memfw' CLI through 'pl_support'.  No product
module is imported.  Every process runs in the isolated HOME 'pl_support'
sets up; all data is synthetic.

Spec text covered here (requirement and scenario titles quoted verbatim from
'specs/privacy/spec.md' and 'specs/memory-write/spec.md'):

    ### Requirement: 缺失与畸形隐私值统一判定
    #### Scenario: 导出入口对缺失与畸形值失败关闭
    ### Requirement: 写入口拦截墓碑内容
    #### Scenario: 候选先于删除生成，apply 时被拒

The nodes carry no xfail: they were written after the development tip
5f9b1cf6 delivered these fixes and pass there.  Measured 2026-12-07 on the
previous tip cd1839e2 they fail (R2(b): malformed shapes were withheld while
explicit 'local-private' was written; R3: 'confidential' body written under
'--skip-privacy local-private' with QMD unset/0; R4: the deleted memory's
title echoed in 'suggestions[].title').

One parameter carries a strict xfail: the r7 T6 residue of R2(b) found on
5f9b1cf6 (QMD=0 '--skip-privacy unknown' with a lifecycle source that
mirrors a malformed frontmatter value -> row skipped as 'unknown').  Its
'meta-public' twin -- the original r6 trigger -- passes.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pl_support as P
import pytest

MARK = "plr7residue"

#: Privacy shapes of the projection vault (switch on = default vault config).
R7_SHAPES: dict[str, object] = {
    "public": "public",
    "shared": "shared",
    "private": "local-private",
    "unknown": "confidential",
    "absent": P.ABSENT,
    **{name: P.FIELD_SHAPES[name] for name in P.MALFORMED_SHAPES},
}


def _mid(name: str) -> str:
    return f"m-r7-{name}"


def _body(name: str) -> str:
    return f"{MARK} {name} body"


def _build_projection_vault(root: Path, *, meta_mirrors: bool) -> SimpleNamespace:
    """``meta_mirrors``: the lifecycle source carries the same privacy value as
    the frontmatter (what a generated memory-meta-index holds); otherwise every
    lifecycle item says ``public`` and only the document decides."""
    vault = P.init_vault(root / "vault")
    items: list[dict[str, Any]] = []
    for name, privacy in R7_SHAPES.items():
        P.write_memory(
            vault, _mid(name), _body(name) + "\n", privacy=privacy, title=f"pl-r7-{name}"
        )
        item: dict[str, Any] = {"path": f"memories/{_mid(name)}.md", "lifecycle": "active"}
        if not meta_mirrors:
            item["privacy"] = "public"
        elif privacy is not P.ABSENT:
            item["privacy"] = privacy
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


@pytest.fixture(scope="module", params=["meta-mirrors", "meta-public"])
def r7_vault(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> SimpleNamespace:
    vp = _build_projection_vault(
        tmp_path_factory.mktemp("r7-projection"), meta_mirrors=request.param == "meta-mirrors"
    )
    vp.meta = request.param
    return vp


def _export(vp: SimpleNamespace, out: Path, skip: str | None, qmd: str | None) -> dict[str, bool]:
    """Run 'memfw projection export'; return name -> body written anywhere in the tree."""
    args: list[object] = [
        "projection",
        "export",
        "-r",
        vp.vault,
        "--out",
        out,
        "--lifecycle-source",
        vp.lifecycle_source,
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
    return {name: _body(name) in blob for name in R7_SHAPES}


#: r7 T6 new residue (found 2026-12-07 on tip 5f9b1cf6): with QMD=0 and
#: '--skip-privacy unknown', a lifecycle source that carries the same malformed
#: value (blank / number / list / bool / mapping) makes the projection skip the
#: row as 'unknown' although an explicit local-private row is written.  Fail
#: closed (over-withholding), not a leak.  The 'meta-public' twin passes.
_R2B_META_RESIDUE = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=P.xfail_reason(
        "r7 T6 residue R2(b) (found 2026-12-07 on tip 5f9b1cf6): QMD=0 "
        "--skip-privacy unknown still reads a malformed lifecycle-source privacy "
        "value as 'unknown' and withholds the row, while explicit local-private "
        "is written (over-withholding, not a leak)"
    ),
)


def _r2b_params() -> list[Any]:
    out: list[Any] = []
    for skip, qmd, sid in (
        (None, "0", "qmd0-noskip"),
        ("unknown", "0", "qmd0-skip-unknown"),
        ("unknown", "1", "qmd1-skip-unknown"),
    ):
        out.append(pytest.param(skip, qmd, id=sid))
    return out


@pytest.mark.parametrize(("skip", "qmd"), _r2b_params())
def test_projection_reads_malformed_privacy_like_explicit_local_private(
    request: pytest.FixtureRequest,
    r7_vault: SimpleNamespace,
    tmp_path: Path,
    skip: str | None,
    qmd: str,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 导出入口对缺失与畸形值失败关闭

    Supplementary node (ruling R2(b)): in a projection mode that writes an
    explicit 'local-private' body, a malformed value (空串 / 纯空白 / 数字 /
    列表 / 布尔 / 映射) SHALL be written the same way (it *is* local-private
    while the switch is on), and a missing key with the legacy default unset
    as well; an unknown string such as 'confidential' is never written.

    GIVEN 默认 vault（开关开，未设 legacy_privacy_default）：public / shared /
    local-private / confidential / 缺键 / 六种畸形值各一条；lifecycle source
    两种：与 frontmatter 同值（meta-mirrors）或一律 public（meta-public）
    WHEN 'memfw projection export'（QMD=0 不带 skip；QMD=0 或 1 带
    '--skip-privacy unknown'）
    THEN 显式 local-private 被写出（前提）；六种畸形值与缺键同样被写出；
    confidential 不写出；public 与 shared 写出
    """
    if r7_vault.meta == "meta-mirrors" and skip == "unknown" and qmd == "0":
        request.applymarker(_R2B_META_RESIDUE)
    written = _export(r7_vault, tmp_path / "out", skip, qmd)
    assert written["private"], (
        f"precondition: this mode must write the explicit local-private body; written={written}"
    )
    assert written["public"] and written["shared"], f"public/shared controls missing: {written}"
    differ = [n for n in (*P.MALFORMED_SHAPES, "absent") if written[n] != written["private"]]
    assert not differ, (
        f"malformed/missing shapes {differ} are not treated like explicit local-private "
        f"(skip={skip!r}, QMD={qmd!r}); written={written}"
    )
    assert not written["unknown"], (
        f"the unknown string 'confidential' was written (skip={skip!r}, QMD={qmd!r})"
    )


@pytest.mark.parametrize(
    ("skip", "qmd"),
    [("local-private", None), ("local-private", "0"), ("local-private", "1"), (None, "1")],
    ids=["qmd-unset-skip-lp", "qmd0-skip-lp", "qmd1-skip-lp", "qmd1-default"],
)
def test_projection_skipping_local_private_also_skips_unknown_strings(
    r7_vault: SimpleNamespace, tmp_path: Path, skip: str | None, qmd: str | None
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 导出入口对缺失与畸形值失败关闭

    Supplementary node (ruling R3): '--skip-privacy local-private' is the
    projection's remote mode (spec line 58); an unknown level string is
    never admitted, so it is skipped with local-private -- including the
    default QMD=0 legacy path (QMD unset or '0').  The QMD=1 default export
    is covered too (N1).

    GIVEN 同上一节点的合成 vault
    WHEN 'memfw projection export --skip-privacy local-private'（QMD 未设 / 0 /
    1），以及 QMD=1 不带 skip；lifecycle source 两种（同上）
    THEN confidential、显式 local-private、缺键、六种畸形值的正文都不写出；
    public 与 shared 写出
    """
    written = _export(r7_vault, tmp_path / "out", skip, qmd)
    assert written["public"] and written["shared"], f"public/shared controls missing: {written}"
    leaked = [n for n in ("unknown", "private", "absent", *P.MALFORMED_SHAPES) if written[n]]
    assert not leaked, (
        f"projection (skip={skip!r}, QMD={qmd!r}) wrote bodies that must be withheld: {leaked}"
    )


# ---------------------------------------------------------------------------
# R4: refusal JSON must not repeat a deleted memory's title
# ---------------------------------------------------------------------------


def _stage_candidate(
    vault: Path, name: str, body: str, *, related: list[str], suggestions: list[tuple[str, str]]
) -> Path:
    path = vault / "_candidates" / "remember" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        f"title: pl-r7-candidate-{name}",
        f"proposal_id: prop-r7-{name}",
        "source: synthetic",
        "content_hash: sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest(),
    ]
    if related:
        lines.append("related:")
        lines += [f"  - {r}" for r in related]
    if suggestions:
        lines.append("suggestions:")
        for mid, title in suggestions:
            lines += [
                f"  - memory_id: {mid}",
                f"    title: {title}",
                "    kind: lexical",
                "    score: 0.5",
            ]
    lines += ["---", "", body]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _add(vault: Path, title: str, body: str) -> str:
    proc = P.cli_ok("add", "--title", title, "--body", body, "-r", vault, "--apply")
    mid = proc.stdout.strip().splitlines()[-1].strip()
    assert (vault / "memories" / f"{mid}.md").is_file(), f"memfw add printed {proc.stdout!r}"
    return mid


@pytest.mark.parametrize("mode", ["apply", "dry-run"])
def test_candidate_refusal_omits_the_title_of_a_deleted_suggested_memory(
    tmp_path: Path, mode: str
) -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: 候选先于删除生成，apply 时被拒

    Supplementary node (ruling R4): a candidate staged while a memory still
    existed names it in 'suggestions'.  After 'memfw delete --apply' the
    candidate-apply refusal SHALL NOT carry that memory's title (an id or no
    entry is fine).  A live memory's suggestion title is the positive control.

    GIVEN 两条合成记忆（待删 / 存活），候选在删除前暂存，'suggestions' 列出
    两条（含标题），'related' 指向不存在的 id（使 apply 被拒）
    WHEN 'memfw delete <待删> --apply' 后运行 'memfw candidate-apply'（带或不带
    '--apply'）
    THEN 退出码非 0；stdout+stderr 不含待删记忆的标题；存活记忆的标题仍在
    （正对照，证明 suggestions 被输出、本节点不空真）
    """
    vault = P.init_vault(tmp_path / "vault")
    t_dead = f"pl-r7-deleted-title-{MARK}"
    t_live = f"pl-r7-live-title-{MARK}"
    m_dead = _add(vault, t_dead, f"{MARK} synthetic body of the memory that is deleted")
    m_live = _add(vault, t_live, f"{MARK} synthetic body of the memory that stays")
    cand = _stage_candidate(
        vault,
        "r4",
        f"{MARK} an unrelated synthetic follow-up about tide tables",
        related=["00000000-0000-0000-0000-00000000dead"],
        suggestions=[(m_dead, t_dead), (m_live, t_live)],
    )
    P.cli_ok("delete", m_dead, "-r", vault, "--apply")
    assert not (vault / "memories" / f"{m_dead}.md").exists(), "precondition: memory not deleted"
    args: list[object] = ["candidate-apply", cand, "-r", vault]
    if mode == "apply":
        args.append("--apply")
    proc = P.run_cli(*args)
    out = proc.stdout + proc.stderr
    assert proc.returncode != 0, f"candidate-apply was expected to refuse: rc=0\n{out[-1500:]}"
    assert t_live in out, (
        f"positive control: the live memory's suggestion title is not in the refusal, so the "
        f"check below would be vacuous\n{out[-1500:]}"
    )
    assert t_dead not in out, (
        f"the refusal repeats the title of the deleted memory {m_dead}\n{out[-1500:]}"
    )
