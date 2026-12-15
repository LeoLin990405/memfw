"""Read-entry privacy census for 'fix-privacy-fail-closed-and-lineage'.

Task card rev48 / 2026-12-05 review round, tester role, slice A.  Another
tester owns the seven named remote read entries (CLI 'search', CLI 'recall
--json', native MCP 'memory_search', Fleet 'memory_search' /
'memory_explore' / 'recall').  This file covers every *other* public read
entry that can be reached with a remote clearance ('public,shared') and can
expose an entry's existence or content:

* the clearance-bearing exports: CLI 'okf export --clearance', CLI 'project
  obsidian --clearance', CLI 'projection export';
* the remaining native MCP read tools: 'memory_get', 'memory_related',
  'memory_context';
* the remaining Fleet MCP read tools: 'memory_get', 'memory_related',
  'memory_context';
* the CLI related projection ('memfw memory-related');
* the notes MCP server ('memfw notes serve --clearance');
* two entries the spec puts *out of scope* ('memfw resolve
  --lifecycle-source', 'memfw catalog build').  They are recorded as
  informational guards: the command succeeds and no body leaves the machine,
  but no label value is pinned (ruling glm-10, spec '读/导出入口清单').

Categories follow the 2026-12-05 ruling: a node whose assertion fails on the
baseline is a '新行为' node and carried a strict xfail whose reason starts
with 'privacy-lineage:' until delivery (r6 T6, 2026-12-07: they XPASS(strict)
on the development tip cd1839e2, so the marks are gone -- 已交付，去标); a node
that already passes on the baseline is a '守卫' and carries no xfail.  The
CLI 'memfw memory-related' node (known gap G6) carries no Requirement:/
Scenario: keys.  r8 T (2026-12-15): G6 shipped in v0.8.2
('fix-memory-related-clearance'), so the node runs the command the way its
help documents it -- 'cwd=<vault>', no '--root' (default '.') -- and its
strict xfail is gone; it is a regression guard now.

Everything here is black box: only the public 'memfw' CLI, the public stdio
MCP servers ('memfw-mcp' native / '--fleet-compat', 'memfw notes serve') and
the files those commands write are touched.  No SQLite connection, no
'src/' or 'packages/' import.  All data is synthetic and every process runs
isolated through 'pl_support'.

The privacy level vocabulary used by the assertions is the one the public
docs describe: 'none' (no restriction, i.e. 'public' / 'shared'),
'local-private' and 'unknown'.  The spec's unified rule is: a missing or
YAML-null privacy value takes the vault's 'legacy_privacy_default'
('local-private' when unset); a malformed value (empty string, blank,
non-string) is fixed 'local-private' whatever the vault default is.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pl_support as P
import pytest

# --------------------------------------------------------------------------
# Fixture data (CONVENTIONS 6.1: the privacy-value shapes)
# --------------------------------------------------------------------------

#: Every privacy-value shape the unified rule has to cover: the key is
#: missing / YAML null / empty string / blank / non-string (number, list,
#: bool, mapping).  'pl_support.FIELD_SHAPES' holds the values.
SHAPES = ("absent", "null", "empty", "blank", "number", "list", "bool", "mapping")
SHAPE_IDS = {name: "m-" + name.replace("-", "") for name in SHAPES}

#: "键不存在 / YAML null": these take the vault's 'legacy_privacy_default'.
ABSENT_IDS = [SHAPE_IDS[name] for name in P.ABSENT_SHAPES]

#: "畸形值": fixed 'local-private', whatever the vault default is.
MALFORMED_IDS = [SHAPE_IDS[name] for name in P.MALFORMED_SHAPES]

#: Under the default vault ('legacy_privacy_default' unset -> 'local-private')
#: every shape is local-private, so every one of them must be withheld.
WITHHELD_IDS = [SHAPE_IDS[name] for name in SHAPES]

PUBLIC_ID = "m-public"
SHARED_ID = "m-shared"
PRIVATE_ID = "m-private"

#: Marker prefix that appears in every synthetic body.
MARKER = "plreadpathmarker"


def body_marker(mid: str) -> str:
    """The synthetic body marker of one memory (unique per id)."""
    return f"{MARKER} {mid} body"


def title_of(mid: str) -> str:
    """The synthetic title of one memory (unique per id, never equal to it)."""
    return f"pl-title-{mid}"


def _build_vault(root: Path) -> SimpleNamespace:
    """Create a synthetic vault with one memory per privacy-value shape."""
    vault = P.init_vault(root / "vault")
    for name in SHAPES:
        mid = SHAPE_IDS[name]
        P.write_memory(
            vault,
            mid,
            f"{body_marker(mid)}\n",
            privacy=P.FIELD_SHAPES[name],
            tags=["plgroup"],
            title=title_of(mid),
        )
    for mid, level in (
        (PUBLIC_ID, "public"),
        (SHARED_ID, "shared"),
        (PRIVATE_ID, "local-private"),
    ):
        P.write_memory(
            vault,
            mid,
            f"{body_marker(mid)}\n",
            privacy=level,
            tags=["plgroup"],
            title=title_of(mid),
        )
    P.rebuild_index(vault)
    # The related projection lives outside the vault by default; the MCP
    # server looks for it next to the vault root.
    P.cli_ok(
        "memory-related-build",
        "--root",
        str(vault),
        "--related-db",
        str(vault / ".memfw-related.sqlite"),
    )
    # Lifecycle source: one item per memory, keyed by the files/-relative
    # path, carrying the same privacy shape as the vault frontmatter.
    items: list[dict[str, Any]] = []
    for name in SHAPES:
        item: dict[str, Any] = {
            "path": f"memories/{SHAPE_IDS[name]}.md",
            "lifecycle": "active",
        }
        if name != "absent":
            item["privacy"] = P.FIELD_SHAPES[name]
        items.append(item)
    for mid, level in (
        (PUBLIC_ID, "public"),
        (SHARED_ID, "shared"),
        (PRIVATE_ID, "local-private"),
    ):
        items.append({"path": f"memories/{mid}.md", "lifecycle": "active", "privacy": level})
    lifecycle_source = root / "memory-meta-index.json"
    lifecycle_source.write_text(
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
    return SimpleNamespace(vault=vault, lifecycle_source=lifecycle_source, root=root)


@pytest.fixture(scope="module")
def vp(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    """Vault whose 'legacy_privacy_default' is unset (= 'local-private')."""
    return _build_vault(tmp_path_factory.mktemp("pl-readpaths"))


@pytest.fixture(scope="module")
def vp_anchor(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    """The same vault, but every privacy shape is an `anchor` layer memory.

    `memory_context` v2's `core` slot only carries anchors and procedural
    memories, so on the plain fixture the pack is empty and a "withheld rows are
    absent" assertion would pass vacuously.  Moving the admitted rows *and* every
    withheld row into the anchor layer makes the pack non-empty (the positive
    control) and puts the withheld rows into the slot's candidate set, so the
    negative assertion has teeth.
    """
    built = _build_vault(tmp_path_factory.mktemp("pl-readpaths-anchor"))
    for mid in (PUBLIC_ID, SHARED_ID, PRIVATE_ID, *WITHHELD_IDS):
        proc = P.run_cli("layer-set", mid, "anchor", "--root", str(built.vault), "--apply")
        assert proc.returncode == 0, (
            f"memfw layer-set {mid} anchor exited {proc.returncode}\n"
            f"stdout:\n{proc.stdout[-800:]}\nstderr:\n{proc.stderr[-800:]}"
        )
    return built


@pytest.fixture(scope="module")
def vp_public_default(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    """Same vault, but the operator set 'legacy_privacy_default: public'."""
    built = _build_vault(tmp_path_factory.mktemp("pl-readpaths-public"))
    proc = P.run_cli("privacy", "legacy-default", "public", "--root", str(built.vault))
    assert proc.returncode == 0, (
        f"memfw privacy legacy-default public exited {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-1500:]}\nstderr:\n{proc.stderr[-1500:]}"
    )
    return built


@pytest.fixture(scope="module")
def notes_tree(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    """A Markdown notes tree with one public and one privacy-less note."""
    root = tmp_path_factory.mktemp("pl-notes")
    (root / "pub.md").write_text(
        "---\ntitle: Note Public\nprivacy: public\n---\n\nplnotesmarker public note\n",
        encoding="utf-8",
    )
    (root / "abs.md").write_text(
        "---\ntitle: Note Absent\n---\n\nplnotesmarker absent note\n",
        encoding="utf-8",
    )
    db = root / "notes.sqlite"
    P.cli_ok("notes", "index", "-r", str(root), "--db", str(db))
    return SimpleNamespace(root=root, db=db)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _cli_json(proc: subprocess.CompletedProcess[str], what: str) -> Any:
    """Parse stdout as JSON, or fail with the captured evidence."""
    try:
        return json.loads(proc.stdout.strip())
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"{what} printed no JSON (rc={proc.returncode}): {exc}\n"
            f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-2000:]}"
        ) from exc


def _mcp_text(response: dict[str, Any]) -> str:
    """The text payload of a 'tools/call' response (errors included)."""
    if "error" in response:
        return json.dumps(response["error"])
    for item in response.get("result", {}).get("content", []):
        if item.get("type") == "text":
            return str(item.get("text", ""))
    return ""


def _tree_text(root: Path) -> str:
    """Every file under 'root' as text (binary files decoded leniently).

    A byte-level scan only: the suite never opens a SQLite connection, it
    just looks for a body marker inside the bytes a command wrote.
    """
    chunks: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            chunks.append(path.read_bytes().decode("utf-8", errors="replace"))
    return "\n".join(chunks)


def _artefact_files(root: Path) -> list[str]:
    """The artefact file names of an export (for failure messages)."""
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())[:40]


def _assert_export_fails_closed(out: Path, what: str) -> None:
    """No missing/malformed memory's body may reach an export artefact.

    The spec's THEN for '导出入口对缺失与畸形值失败关闭': the export products
    carry neither the marker string of the six missing/malformed memories nor
    anything else of them, while the explicit public control is exported.
    """
    blob = _tree_text(out)
    leaked = [mid for mid in WITHHELD_IDS if body_marker(mid) in blob]
    assert not leaked, (
        f"{what} must not write the body of a memory whose privacy value is "
        f"missing/null/empty/blank/non-string; leaked: {leaked}; "
        f"artefact files: {_artefact_files(out)}"
    )
    assert body_marker(PUBLIC_ID) in blob, (
        f"control: {what} must export the explicit public memory; "
        f"artefact files: {_artefact_files(out)}"
    )


def _assert_entry_withheld(text: str, mid: str, what: str) -> None:
    """A withheld memory must not bring its body or its title.

    The key names themselves are not banned: a refusal may legitimately carry a
    ``"title": null`` placeholder or the fields of another, released entry, and
    the requirement is about the withheld entry's values, not about the shape of
    the reply.
    """
    assert body_marker(mid) not in text, (
        f"{what} returned the body of a withheld memory (id={mid}); "
        f"response: {text[:800]!r}"
    )
    assert title_of(mid) not in text, (
        f"{what} returned the title of a withheld memory (id={mid}); "
        f"response: {text[:800]!r}"
    )


def _exported_ids(directory: Path) -> set[str]:
    """Ids of the memories an export wrote ('<id>.md' per memory)."""
    return {path.stem for path in directory.glob("*.md")}


# --------------------------------------------------------------------------
# Out of scope (ruling glm-10): the classification labels of 'memfw resolve'
#   --lifecycle-source.  Informational guard -- no Requirement:/Scenario:
#   keys, so this node does not count as scenario coverage.
# --------------------------------------------------------------------------


def test_resolve_labels_only_output_carries_no_body(vp: SimpleNamespace) -> None:
    """'memfw resolve --lifecycle-source' 的分类标签（spec 列为不在范围）。

    信息性守卫（不进 red-green，也不是场景覆盖）：spec 的「读/导出入口清单」
    表把 'memfw resolve --lifecycle-source' 的分类标签列为「不在范围：只是
    标签，不带正文出机；catalog 存的标签不改，由各出口重判」（2026-12-05
    裁定 glm-10）。所以这里只断言命令成功、正文不出现在输出里，**不**断言
    标签取值（'none' / 'unknown' / 'public' 都不钉）。'--max-lines 0' 是
    resolve 公开的「只要标签、不要正文」模式。

    本节点不挂 Requirement:/Scenario: 键：它测的是 spec 明确排除在范围外的
    入口，挂了只会虚增场景覆盖数。
    """
    ids = ABSENT_IDS + MALFORMED_IDS + [PUBLIC_ID, PRIVATE_ID]
    proc = P.run_cli(
        "resolve",
        "-r",
        str(vp.vault),
        "--lifecycle-source",
        str(vp.lifecycle_source),
        "--max-lines",
        "0",
        "--ids-stdin",
        stdin="\n".join(ids) + "\n",
    )
    assert proc.returncode == 0, (
        f"memfw resolve exited {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-2000:]}"
    )
    payload = _cli_json(proc, "memfw resolve")
    documents = payload.get("documents", [])
    labels = {doc.get("id"): doc.get("privacy_class") for doc in documents}
    assert SHAPE_IDS["absent"] in labels, (
        f"resolve must report the missing-privacy memory; labels: {labels}"
    )
    assert labels[SHAPE_IDS["absent"]] is not None, (
        "resolve must report a privacy label for the missing-privacy memory "
        f"(its value is not pinned); labels: {labels}"
    )
    for group, group_ids in (("missing/null", ABSENT_IDS), ("malformed", MALFORMED_IDS)):
        for mid in group_ids:
            assert body_marker(mid) not in proc.stdout + proc.stderr, (
                f"resolve must not emit the body of a {group} privacy value "
                f"({mid}); stdout:\n{proc.stdout[-1500:]}"
            )


# --------------------------------------------------------------------------
# Out of scope (ruling glm-10): the classification labels of 'memfw catalog
#   build'.  Informational guard -- no Requirement:/Scenario: keys, so this
#   node does not count as scenario coverage.
# --------------------------------------------------------------------------


def test_catalog_build_output_carries_no_body(
    vp: SimpleNamespace,
    tmp_path: Path,
) -> None:
    """'memfw catalog build' 的分类标签（spec 列为不在范围）。

    信息性守卫（同上，裁定 glm-10）：'memfw catalog build' 只写分类标签，
    不带正文出机；catalog 存的标签不改，由各出口重判。所以这里只断言命令
    成功、正文不出现在 stdout/stderr 与它写出的目录里，不钉任何标签取值。
    目录只做字节扫描，不连 SQLite（套件不直连内部库）。

    本节点不挂 Requirement:/Scenario: 键：它测的是 spec 明确排除在范围外的
    入口，挂了只会虚增场景覆盖数。
    """
    out = tmp_path / "catalog"
    out.mkdir()
    proc = P.run_cli(
        "catalog",
        "build",
        "--vault",
        str(vp.vault),
        "--meta-index",
        str(vp.lifecycle_source),
        "--db",
        str(out / "catalog.sqlite3"),
    )
    assert proc.returncode == 0, (
        f"memfw catalog build exited {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-2000:]}"
    )
    blob = _tree_text(out)
    for group, group_ids in (("missing/null", ABSENT_IDS), ("malformed", MALFORMED_IDS)):
        for mid in group_ids:
            assert body_marker(mid) not in blob, (
                f"the catalogue must not carry the body of a {group} privacy "
                f"value ({mid})"
            )
            assert body_marker(mid) not in proc.stdout + proc.stderr, (
                f"memfw catalog build must not print the body of a {group} "
                f"privacy value ({mid}); stdout:\n{proc.stdout[-1500:]}"
            )


# --------------------------------------------------------------------------
# Requirement: 缺失与畸形隐私值统一判定
#   Scenario: 导出入口对缺失与畸形值失败关闭
#   (the three clearance-bearing export entries)
# --------------------------------------------------------------------------


def test_okf_export_fails_closed_for_missing_and_malformed_privacy(
    vp: SimpleNamespace,
    tmp_path: Path,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 导出入口对缺失与畸形值失败关闭

    spec 的新行为节点：默认 vault 配置下，缺 privacy 键、null、空串、纯空白、
    数字、列表（外加布尔与映射两种非字符串形态）的记忆，其正文标记串不得
    出现在 OKF 导出产物里；显式 'privacy: public' 的对照记忆必须出现。
    """
    out = tmp_path / "okf"
    proc = P.run_cli(
        "okf",
        "export",
        str(out),
        "-r",
        str(vp.vault),
        "--clearance",
        P.REMOTE_CLEARANCE,
    )
    assert proc.returncode == 0, (
        f"memfw okf export exited {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-2000:]}"
    )
    _assert_export_fails_closed(out, "memfw okf export")


def test_project_obsidian_fails_closed_for_missing_and_malformed_privacy(
    vp: SimpleNamespace,
    tmp_path: Path,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 导出入口对缺失与畸形值失败关闭

    spec 的新行为节点：默认 vault 配置下，缺 privacy 键、null、空串、纯空白、
    数字、列表（外加布尔与映射两种非字符串形态）的记忆，其正文标记串不得
    出现在 Obsidian 看板里；显式 'privacy: public' 的对照记忆必须出现。
    """
    out = tmp_path / "obsidian"
    proc = P.run_cli(
        "project",
        "obsidian",
        "--out",
        str(out),
        "-r",
        str(vp.vault),
        "--clearance",
        P.REMOTE_CLEARANCE,
    )
    assert proc.returncode == 0, (
        f"memfw project obsidian exited {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-2000:]}"
    )
    _assert_export_fails_closed(out, "memfw project obsidian")


def test_projection_export_fails_closed_for_missing_and_malformed_privacy(
    vp: SimpleNamespace,
    tmp_path: Path,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 导出入口对缺失与畸形值失败关闭

    spec 的新行为节点：投影导出是离机召回的输入。默认 vault 配置下，缺
    privacy 键、null、空串、纯空白、数字、列表（外加布尔与映射两种非字符串
    形态）的记忆，其正文标记串不得出现在投影产物里；显式
    'privacy: public' 的对照记忆必须出现。'--skip-privacy local-private'
    就是 spec 为投影导出写明的远程 clearance 写法。
    """
    out = tmp_path / "projection"
    proc = P.run_cli(
        "projection",
        "export",
        "-r",
        str(vp.vault),
        "--out",
        str(out),
        "--lifecycle-source",
        str(vp.lifecycle_source),
        "--skip-privacy",
        "local-private",
    )
    assert proc.returncode == 0, (
        f"memfw projection export exited {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-2000:]}"
    )
    payload = _cli_json(proc, "memfw projection export")
    assert Path(payload["tree"]).is_dir(), (
        f"memfw projection export wrote no generation tree: {payload}"
    )
    _assert_export_fails_closed(out, "memfw projection export")


def test_projection_export_manifest_classifies_missing_and_malformed_privacy(
    vp: SimpleNamespace,
    tmp_path: Path,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 导出入口对缺失与畸形值失败关闭

    spec 的新行为节点：投影导出是离机召回的输入，它的 manifest 记录每个条目
    的隐私判定（'documents[*].meta.privacy_class'，下游 QMD 适配器读的就是
    它）。按 spec 的统一规则，缺 privacy 键 / YAML null 的条目取 vault 的
    'legacy_privacy_default'（本 vault 未配置 = 'local-private'），畸形值固定
    'local-private'；所以 manifest 不得把它们判成公开类（'none'），也不得
    当成公开条目留在里面。

    非空控制：manifest 必须真的有 documents；公开对照（显式 public 记忆）
    必须在 manifest 里且被判成公开类 —— 少了这两条，下面的断言就是空过的。
    """
    out = tmp_path / "projection-manifest"
    proc = P.run_cli(
        "projection",
        "export",
        "-r",
        str(vp.vault),
        "--out",
        str(out),
        "--lifecycle-source",
        str(vp.lifecycle_source),
        "--skip-privacy",
        "local-private",
    )
    assert proc.returncode == 0, (
        f"memfw projection export exited {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-2000:]}"
    )
    payload = _cli_json(proc, "memfw projection export")
    manifest_path = Path(payload["manifest_path"])
    assert manifest_path.is_file(), (
        f"memfw projection export wrote no manifest: {payload}"
    )
    manifest_text = manifest_path.read_text(encoding="utf-8")
    manifest = json.loads(manifest_text)
    documents = manifest.get("documents") or []
    assert documents, (
        f"the projection manifest has no documents, so every assertion below "
        f"would be vacuous; manifest keys: {sorted(manifest)}"
    )
    classes = {
        doc.get("id"): (doc.get("meta") or {}).get("privacy_class") for doc in documents
    }
    assert PUBLIC_ID in classes, (
        f"control: the explicit public memory is not in the projection manifest; "
        f"classes: {classes}"
    )
    assert classes[PUBLIC_ID] in ("none", "public"), (
        f"control: the explicit public memory must be classified as the public "
        f"class, not {classes[PUBLIC_ID]!r}; classes: {classes}"
    )
    wrong = {
        mid: classes.get(mid)
        for mid in WITHHELD_IDS
        if classes.get(mid) not in (None, "local-private", "unknown")
    }
    assert not wrong, (
        f"the projection manifest must not judge a missing / null / empty / "
        f"blank / non-string privacy value as a releasing class; 'local-private' "
        f"and the projection's documented fail-closed spelling 'unknown' are both "
        f"accepted, every other class is wrong: {wrong}; all classes: {classes}"
    )
    for group, group_ids in (("missing/null", ABSENT_IDS), ("malformed", MALFORMED_IDS)):
        for mid in group_ids:
            assert body_marker(mid) not in manifest_text, (
                f"the projection manifest must not carry the body of a {group} "
                f"privacy value ({mid})"
            )


# --------------------------------------------------------------------------
# Requirement: 缺失与畸形隐私值统一判定
#   Scenario: 缺字段条目不进远程视图
#   (native MCP read tools that are not memory_search)
# --------------------------------------------------------------------------


def test_native_mcp_memory_get_withholds_missing_and_malformed_privacy(
    vp: SimpleNamespace,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 缺字段条目不进远程视图

    守卫（基线已通过）：spec 的入口清单把原生 MCP 'memory_get' 列为在范围。
    远程 clearance 'public,shared' 下，缺键与畸形隐私值的记忆都不得返回正文
    或标题。

    已知回声：被拒绝时工具回一句 'Memory not found: <id>'，里面带有请求的
    id；本守卫只断言正文、标题与 body/title 字段不出现在回应里。规划方
    2026-12-06 裁定 Q16 认可这一口径：「出现」只扫合成标记串，调用方自己传入
    的裸 id 在拒绝信息里被回显不算出现。
    """
    with P.mcp_session(vp.vault, fleet=False, clearance=P.REMOTE_CLEARANCE) as session:
        for mid in WITHHELD_IDS:
            response = session.call("memory_get", {"memory_id": mid})
            _assert_entry_withheld(_mcp_text(response), mid, "native MCP memory_get")
        control = session.call("memory_get", {"memory_id": PUBLIC_ID})
        control_text = _mcp_text(control)
        assert body_marker(PUBLIC_ID) in control_text, (
            f"control: native MCP memory_get must return an explicit public memory; "
            f"response: {control_text[:800]!r}"
        )


def test_native_mcp_memory_related_withholds_missing_and_malformed_privacy(
    vp: SimpleNamespace,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 缺字段条目不进远程视图

    守卫（基线已通过）：原生 MCP 'memory_related' 在远程 clearance
    'public,shared' 下不得列出缺键或畸形隐私值的记忆（id 与标题都不行）。
    """
    with P.mcp_session(vp.vault, fleet=False, clearance=P.REMOTE_CLEARANCE) as session:
        response = session.call("memory_related", {"memory_id": PUBLIC_ID})
        text = _mcp_text(response)
        payload = json.loads(text)
        rows = payload.get("related", [])
        related_ids = [row.get("id") for row in rows]
        related_titles = [row.get("title") for row in rows]
        assert related_ids, (
            f"the related projection is empty, so this check would be vacuous; "
            f"response: {text[:800]!r}"
        )
        leaked_ids = P.leaked(related_ids, WITHHELD_IDS)
        assert not leaked_ids, (
            f"native MCP memory_related surfaced withheld memories; "
            f"leaked: {leaked_ids}; related: {related_ids}"
        )
        leaked_titles = [mid for mid in WITHHELD_IDS if title_of(mid) in related_titles]
        assert not leaked_titles, (
            f"native MCP memory_related surfaced the titles of withheld memories; "
            f"leaked: {leaked_titles}; related: {related_titles}"
        )


def _assert_context_pack_withholds(vp: SimpleNamespace, *, fleet: bool, label: str) -> None:
    """Assert the context pack carries the admitted rows and none of the withheld ones.

    The positive control comes first: an empty or failed pack cannot make this
    helper pass, because the explicit public / shared entries must be listed in the
    core slot's 'entries' and their bodies must be in the payload text.  The slot
    shape is pinned as well (name 'core', object entries, and a present list
    'truncated_ids'), so a shape change -- including renaming or dropping
    'truncated_ids', where a withheld id could otherwise hide -- fails loudly
    instead of silently turning the negative assertions into empty-list checks.
    A tool-level error arrives as a plain-text payload rather than as a JSON-RPC
    error, so the JSON parse below is where such a failure surfaces -- and it must
    surface as a failure, not as a pass.
    """
    with P.mcp_session(vp.vault, fleet=fleet, clearance=P.REMOTE_CLEARANCE) as session:
        response = session.call(
            "memory_context", {"v": 2, "slots": ["core"], "limit_tokens": 4000}
        )
    assert "error" not in response, (
        f"{label} answered a JSON-RPC error instead of a context pack: {response['error']}"
    )
    text = _mcp_text(response)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"{label} did not answer a JSON context pack (tool-level errors arrive as "
            f"text): {exc}; payload: {text[:800]!r}"
        ) from exc
    slots = payload.get("slots")
    assert isinstance(slots, list) and slots, f"{label} returned no slots: {text[:800]!r}"
    slot = slots[0]
    assert isinstance(slot, dict), f"{label} core slot is not an object: {slot!r}"
    assert slot.get("name") == "core", (
        f"{label} answered slot {slot.get('name')!r} instead of the requested 'core' slot; "
        f"response: {text[:800]!r}"
    )
    entries = slot.get("entries")
    assert isinstance(entries, list), (
        f"{label} core slot carries no 'entries' list, so this check would be vacuous; "
        f"slot keys: {sorted(slot)}; response: {text[:800]!r}"
    )
    assert all(isinstance(row, dict) for row in entries), (
        f"{label} core slot has a non-object entry, so this check cannot read ids; "
        f"entries: {entries!r}; response: {text[:800]!r}"
    )
    assert "truncated_ids" in slot, (
        f"{label} core slot has no 'truncated_ids' key, so a withheld memory could hide "
        f"in a renamed field; slot keys: {sorted(slot)}; response: {text[:800]!r}"
    )
    truncated = slot["truncated_ids"]
    assert isinstance(truncated, list), (
        f"{label} core slot has a non-list 'truncated_ids': {truncated!r}"
    )
    ids = [row.get("id") for row in entries]
    for mid in (PUBLIC_ID, SHARED_ID):
        assert mid in ids, (
            f"control: {label} must list the explicit {mid} entry in the core slot, "
            f"otherwise this check is vacuous; ids in the pack: {ids}; "
            f"response: {text[:800]!r}"
        )
        assert body_marker(mid) in text, (
            f"control: {label} must carry the explicit {mid} body, otherwise this "
            f"check is vacuous; ids in the pack: {ids}; response: {text[:800]!r}"
        )
    for mid in (*WITHHELD_IDS, PRIVATE_ID):
        assert mid not in ids, f"{label} listed a withheld memory (id={mid}); ids: {ids}"
        assert mid not in truncated, (
            f"{label} listed a withheld memory in truncated_ids (id={mid}); "
            f"truncated_ids: {truncated}"
        )
        assert body_marker(mid) not in text, (
            f"{label} put a withheld memory into the context pack (id={mid}); "
            f"response: {text[:800]!r}"
        )
        assert title_of(mid) not in text, (
            f"{label} put the title of a withheld memory into the context pack "
            f"(id={mid}); response: {text[:800]!r}"
        )


def test_native_mcp_memory_context_withholds_missing_and_malformed_privacy(
    vp_anchor: SimpleNamespace,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 缺字段条目不进远程视图

    守卫（基线已通过）：原生 MCP 'memory_context' 的上下文包不得包含缺键或
    畸形隐私值记忆的正文与标题。

    夹具 vp_anchor 把 public / shared 与全部被扣行都移到 anchor 层：core 槽位
    只装 anchors 与 procedural 记忆，不这样做包是空的、否定断言会空过。正对照
    断言 public 与 shared 的正文都在包里；被扣行虽在槽位的候选集里，仍不得出现
    在 entries、truncated_ids 或任何字符串里。
    """
    _assert_context_pack_withholds(vp_anchor, fleet=False, label="native MCP memory_context")


# --------------------------------------------------------------------------
# Requirement: 缺失与畸形隐私值统一判定
#   Scenario: 缺字段条目不进远程视图
#   (Fleet MCP read tools that are not memory_search / memory_explore / recall)
# --------------------------------------------------------------------------


def test_fleet_mcp_memory_get_withholds_missing_and_malformed_privacy(
    vp: SimpleNamespace,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 缺字段条目不进远程视图

    守卫（基线已通过）：Fleet MCP 'memory_get' 在远程 clearance
    'public,shared' 下不得返回缺键或畸形隐私值记忆的正文或标题。
    """
    with P.mcp_session(vp.vault, fleet=True, clearance=P.REMOTE_CLEARANCE) as session:
        for mid in WITHHELD_IDS:
            response = session.call("memory_get", {"memory_id": mid})
            _assert_entry_withheld(_mcp_text(response), mid, "Fleet MCP memory_get")
        control = session.call("memory_get", {"memory_id": PUBLIC_ID})
        control_text = _mcp_text(control)
        assert body_marker(PUBLIC_ID) in control_text, (
            f"control: Fleet MCP memory_get must return an explicit public memory; "
            f"response: {control_text[:800]!r}"
        )


def test_fleet_mcp_memory_related_withholds_missing_and_malformed_privacy(
    vp: SimpleNamespace,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 缺字段条目不进远程视图

    守卫（基线已通过）：Fleet MCP 'memory_related' 在远程 clearance
    'public,shared' 下不得列出缺键或畸形隐私值的记忆（id 与标题都不行）。
    """
    with P.mcp_session(vp.vault, fleet=True, clearance=P.REMOTE_CLEARANCE) as session:
        response = session.call("memory_related", {"memory_id": PUBLIC_ID})
        text = _mcp_text(response)
        payload = json.loads(text)
        rows = payload.get("related", [])
        related_ids = [row.get("id") for row in rows]
        related_titles = [row.get("title") for row in rows]
        assert related_ids, (
            f"the related projection is empty, so this check would be vacuous; "
            f"response: {text[:800]!r}"
        )
        leaked_ids = P.leaked(related_ids, WITHHELD_IDS)
        assert not leaked_ids, (
            f"Fleet MCP memory_related surfaced withheld memories; "
            f"leaked: {leaked_ids}; related: {related_ids}"
        )
        leaked_titles = [mid for mid in WITHHELD_IDS if title_of(mid) in related_titles]
        assert not leaked_titles, (
            f"Fleet MCP memory_related surfaced the titles of withheld memories; "
            f"leaked: {leaked_titles}; related: {related_titles}"
        )


def test_fleet_mcp_memory_context_withholds_missing_and_malformed_privacy(
    vp_anchor: SimpleNamespace,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 缺字段条目不进远程视图

    守卫（基线已通过）：Fleet MCP 'memory_context' 的上下文包不得包含缺键或
    畸形隐私值记忆的正文与标题。

    夹具与正对照同原生节点：vp_anchor 让包非空并把被扣行放进槽位候选集，
    否定断言因此有鉴别力。
    """
    _assert_context_pack_withholds(vp_anchor, fleet=True, label="Fleet MCP memory_context")


# --------------------------------------------------------------------------
# Requirement: 缺失与畸形隐私值统一判定
#   Scenario: vault 显式把默认设为公开
# --------------------------------------------------------------------------


def test_okf_export_with_public_vault_default_returns_missing_privacy(
    vp_public_default: SimpleNamespace,
    tmp_path: Path,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: vault 显式把默认设为公开

    守卫（基线已通过）：vault 显式把 'legacy_privacy_default' 设为 'public'
    时，缺隐私键的条目按 vault 默认判定，各出口结论一致 —— 导出入口必须返回
    它（畸形值另属 'legacy 默认公开时畸形值仍不返回'，不在本节点范围）。
    """
    out = tmp_path / "okf-public-default"
    proc = P.run_cli(
        "okf",
        "export",
        str(out),
        "-r",
        str(vp_public_default.vault),
        "--clearance",
        P.REMOTE_CLEARANCE,
    )
    assert proc.returncode == 0, (
        f"memfw okf export exited {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-2000:]}"
    )
    exported = sorted(_exported_ids(out))
    assert SHAPE_IDS["absent"] in exported, (
        f"with 'legacy_privacy_default: public' the missing-privacy memory must be "
        f"exported under clearance {P.REMOTE_CLEARANCE!r}; bundle files: {exported}"
    )
    assert PUBLIC_ID in exported, (
        f"control: an explicit public memory must be exported; bundle files: {exported}"
    )


# --------------------------------------------------------------------------
# Known gap G6: CLI 'memfw memory-related' ignored the clearance.  Closed by
#   'fix-memory-related-clearance' in v0.8.2; this node is now a regression
#   guard.  No spec scenario of this change covers it, so no Requirement:/
#   Scenario: keys here.
# --------------------------------------------------------------------------


def test_cli_memory_related_ignores_the_remote_clearance(vp: SimpleNamespace) -> None:
    """CLI 'memfw memory-related' 不看 clearance（缺口 G6，v0.8.2 已关闭）。

    2026-12-05 规划方裁定：CLI 'memfw memory-related' 完全不看 clearance，
    显式 'local-private' 的条目也返回 id 与标题；这不是缺失值问题，交后续
    change 'fix-memory-related-clearance'（缺口 G6），不进本 change 的
    red-green。spec 里没有对应场景，所以本测试不挂 Requirement:/Scenario:。

    断言写的是应有行为：远程 clearance 'public,shared' 下，显式 local-private
    条目的 id 与标题都不得出现。

    r8 T（2026-12-15，卡 agy-sliceA-r8「T 验收」T1）：G6 已随 v0.8.2 发布。
    按该版本 'memfw memory-related --help' 的公开写法调用：'--root' 默认 '.'，
    只在设了 'MEMFW_MCP_CLEARANCE' 时读取，所以在 vault 目录里运行（cwd=vault）、
    不传 '--root'。r7 的调用在隔离 HOME 里运行，'.' 不是 vault，命令拒绝，
    节点因此一直是 XFAIL —— 原因是调用方式，不是缺口。去掉 strict xfail，
    本节点改为回归守卫（v0.8.2 与交付 tip 都应为绿）。测试名沿用 r7，便于对照。
    """
    proc = P.run_cli(
        "memory-related",
        PUBLIC_ID,
        "--related-db",
        str(vp.vault / ".memfw-related.sqlite"),
        "--limit",
        "50",
        env={"MEMFW_MCP_CLEARANCE": P.REMOTE_CLEARANCE},
        cwd=vp.vault,
    )
    assert proc.returncode == 0, (
        f"memfw memory-related exited {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-2000:]}"
    )
    payload = json.loads(proc.stdout)
    rows = payload.get("related", [])
    related_ids = [row.get("id") for row in rows]
    related_titles = [row.get("title") for row in rows]
    assert related_ids, (
        f"the related projection is empty, so this check would be vacuous; "
        f"stdout: {proc.stdout[:800]!r}"
    )
    assert PRIVATE_ID not in related_ids, (
        f"memfw memory-related must not return the id of an explicit "
        f"local-private memory under clearance {P.REMOTE_CLEARANCE!r}; "
        f"related: {related_ids}"
    )
    assert title_of(PRIVATE_ID) not in related_titles, (
        f"memfw memory-related must not return the title of an explicit "
        f"local-private memory under clearance {P.REMOTE_CLEARANCE!r}; "
        f"related: {related_titles}"
    )


# --------------------------------------------------------------------------
# Out of scope: the notes MCP server ('memfw notes serve --clearance') has
#   its own clearance, which the spec's entry table puts out of scope.
#   Informational guard -- no Requirement:/Scenario: keys, so this node does
#   not count as scenario coverage.
# --------------------------------------------------------------------------


def test_notes_serve_clearance_excludes_note_without_privacy(
    notes_tree: SimpleNamespace,
) -> None:
    """'memfw notes serve --clearance' 的 'notes_search'（spec 列为不在范围）。

    守卫（基线已通过）：'memfw notes serve --clearance' 的 'notes_search'
    （公开的 stdio MCP 笔记入口）在远程 clearance 下不得返回缺隐私字段的
    笔记。spec 的入口清单把 notes 各自的 clearance 列为不在范围（已知
    边界），所以这里只守住现状，不钉新行为。

    本节点不挂 Requirement:/Scenario: 键：notes 各自的 clearance 明确不在
    本 change 的范围内，挂了只会虚增场景覆盖数。
    """
    session = P.McpSession(
        [
            P.BIN,
            "notes",
            "serve",
            "-r",
            str(notes_tree.root),
            "--db",
            str(notes_tree.db),
            "--clearance",
            P.REMOTE_CLEARANCE,
        ]
    )
    try:
        session.initialize()
        assert "notes_search" in session.tool_names(), (
            f"notes_search is not offered by 'memfw notes serve'; tools: "
            f"{session.tool_names()}"
        )
        response = session.call("notes_search", {"query": "plnotesmarker"})
        text = _mcp_text(response)
        payload = json.loads(text)
        paths = [str(row.get("path", "")) for row in payload.get("results", [])]
        assert "abs.md" not in paths, (
            f"a note without a privacy field must not be returned under clearance "
            f"{P.REMOTE_CLEARANCE!r}; paths: {paths}; response: {text[:800]!r}"
        )
        assert "pub.md" in paths, (
            f"control: an explicit public note must be returned; paths: {paths}; "
            f"response: {text[:800]!r}"
        )
    finally:
        session.close()


# --------------------------------------------------------------------------
# Unreachable / not privacy-graded entries (CONVENTIONS 6.1)
# --------------------------------------------------------------------------


def test_fleet_notes_search_needs_a_configured_notes_backend(vp: SimpleNamespace) -> None:
    """Fleet MCP 'notes_search'（同一 Requirement 的其他读入口）。

    信息性记录，不是场景覆盖：这个入口在本环境里不可达，所以本节点无条件
    skip（理由见下面的 skip 文案），也不挂 Requirement:/Scenario: 键 —— 挂了
    也不会执行，只会把场景覆盖数撑大。
    """
    with P.mcp_session(vp.vault, fleet=True, clearance=P.REMOTE_CLEARANCE) as session:
        response = session.call("notes_search", {"query": MARKER})
        text = _mcp_text(response)
    pytest.skip(
        "Fleet MCP notes_search is not reachable in this environment: the server "
        f"answers {text[:300]!r}; it needs a running QMD MCP service "
        "(notes source 'qmd' is not configured), and no local synthetic QMD "
        "backend exists."
    )


def test_fleet_notes_explore_needs_a_configured_notes_backend(vp: SimpleNamespace) -> None:
    """Fleet MCP 'notes_explore'（同一 Requirement 的其他读入口）。

    信息性记录，不是场景覆盖：这个入口在本环境里不可达，所以本节点无条件
    skip（理由见下面的 skip 文案），也不挂 Requirement:/Scenario: 键 —— 挂了
    也不会执行，只会把场景覆盖数撑大。
    """
    with P.mcp_session(vp.vault, fleet=True, clearance=P.REMOTE_CLEARANCE) as session:
        response = session.call("notes_explore", {"query": MARKER})
        text = _mcp_text(response)
    pytest.skip(
        "Fleet MCP notes_explore is not reachable in this environment: the server "
        f"answers {text[:300]!r}; it needs a running QMD MCP service "
        "(notes source 'qmd' is not configured), and no local synthetic QMD "
        "backend exists."
    )


def test_native_mcp_history_family_needs_history_sources(vp: SimpleNamespace) -> None:
    """原生 MCP 'history_list' / 'history_search' / 'history_read'
    （同一 Requirement 的其他读入口）。

    信息性记录，不是场景覆盖：这个入口在本环境里不可达，所以本节点无条件
    skip（理由见下面的 skip 文案），也不挂 Requirement:/Scenario: 键 —— 挂了
    也不会执行，只会把场景覆盖数撑大。
    """
    with P.mcp_session(vp.vault, fleet=False, clearance=P.REMOTE_CLEARANCE) as session:
        response = session.call("history_list", {})
        text = _mcp_text(response)
    pytest.skip(
        "native MCP history_list / history_search / history_read are not reachable "
        f"in this environment: the server answers {text[:300]!r}; they need "
        "'history_sources' in vault.yaml pointing at agent transcript stores "
        "(real HOME transcripts), and no synthetic transcript backend exists."
    )


def test_native_mcp_conversations_family_needs_a_shared_store(
    vp: SimpleNamespace,
) -> None:
    """原生 MCP 'conversations_list' / 'conversations_search' /
    'conversations_get' / 'conversations_handoff'
    （同一 Requirement 的其他读入口）。

    信息性记录，不是场景覆盖：这个入口在本环境里不可达，所以本节点无条件
    skip（理由见下面的 skip 文案），也不挂 Requirement:/Scenario: 键 —— 挂了
    也不会执行，只会把场景覆盖数撑大。
    """
    with P.mcp_session(vp.vault, fleet=False, clearance=P.REMOTE_CLEARANCE, app="claude") as s:
        response = s.call("conversations_list", {})
        text = _mcp_text(response)
    pytest.skip(
        "native MCP conversations_* are not reachable in this environment: the "
        f"server answers {text[:300]!r}; they need 'conversation_share.enabled' "
        "in vault.yaml plus a populated conversation store, and the store holds "
        "redacted transcripts (not privacy-graded memory entries)."
    )


def test_fleet_conversation_family_needs_a_shared_store(vp: SimpleNamespace) -> None:
    """Fleet MCP 'conversation_list' / 'conversation_search' /
    'conversation_get' / 'conversation_handoff'
    （同一 Requirement 的其他读入口）。

    信息性记录，不是场景覆盖：这个入口在本环境里不可达，所以本节点无条件
    skip（理由见下面的 skip 文案），也不挂 Requirement:/Scenario: 键 —— 挂了
    也不会执行，只会把场景覆盖数撑大。
    """
    with P.mcp_session(vp.vault, fleet=True, clearance=P.REMOTE_CLEARANCE) as session:
        response = session.call("conversation_list", {"limit": 3})
        text = _mcp_text(response)
    pytest.skip(
        "Fleet MCP conversation_* are not reachable in this environment: the server "
        f"answers {text[:300]!r}; they need 'conversation_share.enabled' in "
        "vault.yaml plus a populated conversation store, and the store holds "
        "redacted transcripts (not privacy-graded memory entries)."
    )


def test_native_mcp_dream_list_has_no_privacy_graded_entries(vp: SimpleNamespace) -> None:
    """原生 MCP 'dream_list'（同一 Requirement 的其他读入口）。

    信息性记录，不是场景覆盖：这个入口在本环境里不可达，所以本节点无条件
    skip（理由见下面的 skip 文案），也不挂 Requirement:/Scenario: 键 —— 挂了
    也不会执行，只会把场景覆盖数撑大。
    """
    with P.mcp_session(vp.vault, fleet=False, clearance=P.REMOTE_CLEARANCE) as session:
        response = session.call("dream_list", {})
        text = _mcp_text(response)
    pytest.skip(
        f"native MCP dream_list lists staged dream candidates only "
        f"({text[:300]!r}); it exposes no privacy field and no memory entry, and "
        "no candidate can be produced by a public read entry (memfw dream run is "
        "a write entry)."
    )


def test_fleet_memory_propose_resolves_no_vault_native_memory(vp: SimpleNamespace) -> None:
    """Fleet MCP 'memory_propose'（同一 Requirement 的其他读入口）。

    信息性记录，不是场景覆盖：这个入口在本环境里不可达，所以本节点无条件
    skip（理由见下面的 skip 文案），也不挂 Requirement:/Scenario: 键 —— 挂了
    也不会执行，只会把场景覆盖数撑大。
    """
    with P.mcp_session(vp.vault, fleet=True, clearance=P.REMOTE_CLEARANCE) as session:
        response = session.call(
            "memory_propose",
            {"path": f"memories/{SHAPE_IDS['absent']}.md", "lifecycle": "retired"},
        )
        text = _mcp_text(response)
    pytest.skip(
        f"Fleet MCP memory_propose cannot resolve a vault-native memory "
        f"({text[:300]!r}); it stages a lifecycle proposal in the Fleet memory "
        "authority (a write entry) and returns no memory content."
    )


def test_fleet_candidates_stats_reports_counts_only(vp: SimpleNamespace) -> None:
    """Fleet MCP 'candidates_stats'（同一 Requirement 的其他读入口）。

    信息性记录，不是场景覆盖：这个入口在本环境里不可达，所以本节点无条件
    skip（理由见下面的 skip 文案），也不挂 Requirement:/Scenario: 键 —— 挂了
    也不会执行，只会把场景覆盖数撑大。
    """
    with P.mcp_session(vp.vault, fleet=True, clearance=P.REMOTE_CLEARANCE) as session:
        response = session.call("candidates_stats", {})
        text = _mcp_text(response)
    pytest.skip(
        f"Fleet MCP candidates_stats reports aggregate counts only "
        f"({text[:300]!r}); it returns no entry id, title, body or path, so it "
        "cannot expose a privacy-misclassified entry."
    )


def test_fleet_okf_status_reports_bundles_only(vp: SimpleNamespace) -> None:
    """Fleet MCP 'okf_status'（同一 Requirement 的其他读入口）。

    信息性记录，不是场景覆盖：这个入口在本环境里不可达，所以本节点无条件
    skip（理由见下面的 skip 文案），也不挂 Requirement:/Scenario: 键 —— 挂了
    也不会执行，只会把场景覆盖数撑大。
    """
    with P.mcp_session(vp.vault, fleet=True, clearance=P.REMOTE_CLEARANCE) as session:
        response = session.call("okf_status", {})
        text = _mcp_text(response)
    pytest.skip(
        f"Fleet MCP okf_status reports OKF bundle proposals only "
        f"({text[:300]!r}); it takes no memory id and exposes no memory entry."
    )


def test_cli_card_lane_has_no_synthetic_cards(vp: SimpleNamespace) -> None:
    """CLI 'memfw card-search --clearance' / 'memfw card-read --clearance'
    （同一 Requirement 的其他读入口）。

    信息性记录，不是场景覆盖：这个入口在本环境里不可达，所以本节点无条件
    skip（理由见下面的 skip 文案），也不挂 Requirement:/Scenario: 键 —— 挂了
    也不会执行，只会把场景覆盖数撑大。
    """
    search = P.run_cli(
        "card-search", MARKER, "--root", str(vp.vault), "--clearance", P.REMOTE_CLEARANCE
    )
    read = P.run_cli(
        "card-read", "card-1", "--root", str(vp.vault), "--clearance", P.REMOTE_CLEARANCE
    )
    pytest.skip(
        "CLI card-search / card-read have no reachable card in this environment: "
        f"card-search answers {search.stdout.strip()[:200]!r} and card-read answers "
        f"{read.stderr.strip()[:200]!r}; no public CLI write path creates a card "
        "with a privacy field, and no synthetic card lane backend exists."
    )


def test_cli_local_reads_expose_no_privacy_classification(vp: SimpleNamespace) -> None:
    """CLI 'memfw list --json' / 'memfw show --json' / 'memfw stats'
    （同一 Requirement 的其他读入口）。

    信息性记录，不是场景覆盖：这个入口在本环境里不可达，所以本节点无条件
    skip（理由见下面的 skip 文案），也不挂 Requirement:/Scenario: 键 —— 挂了
    也不会执行，只会把场景覆盖数撑大。
    """
    listing = P.run_cli("list", "-r", str(vp.vault), "--json")
    showing = P.run_cli("show", SHAPE_IDS["absent"], "-r", str(vp.vault), "--json")
    stats = P.run_cli("stats", "-r", str(vp.vault))
    assert listing.returncode == 0 and showing.returncode == 0 and stats.returncode == 0, (
        f"the local read commands failed: list rc={listing.returncode} "
        f"{listing.stderr[-300:]!r}, show rc={showing.returncode} "
        f"{showing.stderr[-300:]!r}, stats rc={stats.returncode} "
        f"{stats.stderr[-300:]!r}"
    )
    assert "privacy" not in showing.stdout, (
        f"'memfw show --json' unexpectedly reports a privacy field: {showing.stdout[:400]!r}"
    )
    assert "privacy" not in listing.stdout, (
        f"'memfw list --json' unexpectedly reports a privacy field: {listing.stdout[:400]!r}"
    )
    pytest.skip(
        "CLI memfw list / show / stats are local reads with no clearance knob and "
        "no privacy field in their output (list: "
        f"{listing.stdout.strip()[:200]!r}; stats: {stats.stdout.strip()[:120]!r}); "
        "they neither accept a remote clearance nor determine a privacy level."
    )
