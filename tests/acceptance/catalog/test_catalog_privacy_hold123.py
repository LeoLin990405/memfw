"""070-hold123: privacy strictness and off-host export for the 0.7.0 merge.

Requirement sources (inbox versions are authoritative):

* ``<inbox>/contracts/catalog-v1.md`` section 4 ("Privacy vocabulary"):

  - ``070-N45``: the privacy field, the sensitivity field and every
    ``privacy:<class>`` / ``sensitivity:<class>`` tag take part in
    classification and the strictest class wins.
  - ``070-N46``: "Empty" means the zero-length string; a whitespace-only
    value is not empty and maps to ``unknown``, which fails closed.  This
    does not change the legacy ``empty ObjectRecord privacy -> public`` row.
  - ``accept070r2`` section 10.3-1: a top-level ``sensitivity`` field that is
    the empty string, whitespace only, YAML null, ``none`` or ``null`` is
    treated as if absent (the privacy field and tags decide).
  - ``public`` and ``shared`` are equal strictness, below ``local-private``
    and ``unknown``.  When both appear, ``shared`` wins over ``public``.
* ``<inbox>/contracts/admit-everywhere-v1.md`` section 2 ("bm25s and Qdrant
  ... only public/shared can leave the machine ... ``unknown`` is always
  rejected") and section 5 (QMD export default).

Public surface only (black box): the built-in recall merge
``memfw.recall.builtin.document_meta`` (document frontmatter + the external
``memory-meta-index`` lifecycle source) and ``memfw.recall.policy.
catalog_evaluate`` for the clearance verdict; the public
``memfw projection export`` CLI for the off-host artifact; the public
``memfw project obsidian`` / ``memfw okf export`` CLIs for the ``public``
clearance projection filter.  No ``src/`` or ``packages/`` implementation
file was read.  Every vault, note and body marker is synthetic under
``tmp_path``; child processes get ``HOME``/``XDG`` inside ``tmp_path`` and no
proxy or ``MEMFW_CATALOG_*`` variable is inherited.

How the three groups are observed:

1. Multi-source merge: ``document_meta`` joins a markdown document with the
   external meta-index item, then ``catalog_evaluate`` applies
   ``privacy_clearance``.  A defect is a verdict that releases the body
   (``reason is None``) for a class the strictest-wins rule keeps local.
2. Projection export: ``memfw projection export`` writes the off-host tree;
   the test reads the generated files and the manifest ``counts``.
3. Built-in recall: a top-level ``sensitivity: shared`` / ``fleet`` must be
   stricter than ``privacy: public``: it is refused to ``{public}`` and
   admitted to ``{public, shared}``.

The 0.7.0 target fix turns the Group 1, Group 3 and QMD=1 export defects
green, so they are hard assertions now (no ``xfail``).  The only remaining
``strict xfail`` is the two QMD=0 *CLI* cases in
``test_g2_offhost_export_never_writes_on_host_plaintext[qmd-0-*]``: with
``MEMFW_CATALOG_ADMIT_QMD=0`` and no ``off_host``/``--skip-privacy``, the
legacy CLI path is still expected to export every privacy class
(admit-everywhere-v1 §1/§5).  Positive controls (zero-length privacy,
empty/blank sensitivity) are hard assertions too.

Slice A (``fix-privacy-fail-closed-and-lineage``, 2026-12-07 rewrite by the
independent acceptance author, planner ruling I1): the change adds the vault
switch ``privacy: {missing_default_unified: <bool>}`` (default on; only a real
boolean ``false`` turns it off).  With the switch on, a zero-length privacy
value is a malformed value and reads ``local-private`` at the in-scope export
entries (``memfw okf export``, ``memfw project obsidian``, ``memfw projection
export``).  Two states are kept apart:

* switch off (``missing_default_unified: false``): the Group 2 CLI tests that
  look at ``g2-empty`` keep their original criteria unchanged -- this is the
  rollback contract (slice A spec: switch off == baseline).  Their vault sets
  the switch to ``false`` and nothing else changed.
* switch on (the default vault): ``test_g2_switch_on_*`` hold the slice A
  criteria.  They fail on the baseline and were ``strict xfail``
  (``raises=AssertionError``, reason prefix ``privacy-lineage:``) until
  delivery.  r6 T6 (2026-12-07): all six XPASS(strict) on the development tip
  cd1839e2, so slice A is delivered here and the marks are dropped (已交付，
  去标) via ``SLICE_A_DELIVERED = True``; the criteria are unchanged and are
  hard assertions now.  Setting it to ``False`` restores the strict xfail.

The in-process Group 1 / Group 3 / Group 2b API tests do not read a vault
switch (the catalog contract keeps its own vocabulary) and are unchanged.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

# ---------------------------------------------------------------------------
# Contract constants and small helpers
# ---------------------------------------------------------------------------

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

#: Marker for a frontmatter key or meta-index field that must be absent.
ABSENT = object()

#: A non-empty, whitespace-only privacy value: not empty, so ``unknown``.
BLANK = ["   ", "\t", "\n"]

#: Clearance sets from the task book.  The last one still cannot release
#: ``unknown`` (catalog-v1 section 4: unknown always fails closed).
CLEARANCES = [
    pytest.param(("public",), id="public"),
    pytest.param(("public", "shared"), id="public-shared"),
    pytest.param(("public", "shared", "local-private"), id="public-shared-local-private"),
]

#: The document's own class that must win when it conflicts with a blank
#: privacy in the external metadata.
DOC_FIELDS = ["public", "shared", "local-private"]


def _api() -> tuple[Any, Any, Any]:
    """Import the public product modules inside the test (never at collection)."""
    try:
        import memfw.projection as projection
        import memfw.recall.builtin as builtin
        import memfw.recall.policy as policy
    except ModuleNotFoundError as exc:  # pragma: no cover - baseline situation
        pytest.fail(f"公开内置召回/投影 API 不可导入：{exc}")
    return projection, builtin, policy


def _markdown(memory_id: str, *, privacy: Any = ABSENT, sensitivity: Any = ABSENT) -> str:
    """A synthetic memory document with a fleet_path tag and a body marker."""
    front: dict[str, Any] = {
        "id": memory_id,
        "title": memory_id,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "layer": "current",
        "tier": "hot",
        "source": "manual",
        "provenance": "human-authored",
        "tags": [f"fleet_path:memories/{memory_id}.md"],
        "version": 1,
        "summary": "",
        "is_stub": False,
        "strength": 0.5,
        "reference_count": 0,
        "manually_marked": False,
        "recorded_at": "2026-01-01T00:00:00Z",
    }
    if privacy is not ABSENT:
        front["privacy"] = privacy
    if sensitivity is not ABSENT:
        front["sensitivity"] = sensitivity
    return "---\n" + yaml.safe_dump(front, sort_keys=False, allow_unicode=True) + "---\n\n" + (
        f"HOLD123BODY-{memory_id}\n"
    )


def _meta_index(projection: Any, memory_id: str, *, privacy: Any = ABSENT) -> Any:
    """An external ``memory-meta-index``-shaped lifecycle source for one memory."""
    item: dict[str, Any] = {
        "path": f"memories/{memory_id}.md",
        "status": "unconfirmed",
        "lifecycle": "active",
        "tenant": "",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    if privacy is not ABSENT:
        item["privacy"] = privacy
    return projection.parse_meta_index(
        {
            "generated_at": "2026-01-02T00:00:00Z",
            "root": "hold123",
            "stats": {},
            "items": [item],
        }
    )


def _merged(builtin: Any, projection: Any, document: Any, *, meta_privacy: Any = ABSENT) -> Any:
    """Join the document with the external metadata, exactly as recall does."""
    lifecycle = builtin.Lifecycle(meta=_meta_index(projection, document.id, privacy=meta_privacy))
    return builtin.document_meta(document, lifecycle)


def _verdict(policy: Any, meta: Any, clearance: tuple[str, ...]) -> Any:
    """``catalog_evaluate`` with an explicit contract clearance."""
    return policy.catalog_evaluate(
        meta,
        policy.FilterPolicy(privacy_clearance=frozenset(clearance)),
        now=NOW,
    )


def _assert_rejected(
    policy: Any,
    meta: Any,
    what: str,
    clearances: tuple[tuple[str, ...], ...] = (
        ("public",),
        ("public", "shared"),
        ("public", "shared", "local-private"),
    ),
) -> None:
    for clearance in clearances:
        verdict = _verdict(policy, meta, clearance)
        assert verdict.reason is not None, (
            f"{what}：clearance={clearance} 被放行（reason=None），应 fail-closed 拒绝：{verdict}"
        )


def _assert_admitted(policy: Any, meta: Any, clearance: tuple[str, ...], what: str) -> None:
    verdict = _verdict(policy, meta, clearance)
    assert verdict.reason is None, f"{what}：clearance={clearance} 应放行，实际 {verdict.reason!r}"


# ===========================================================================
# Group 1: multi-source merge.  A non-empty whitespace-only privacy (070-N46)
# is ``unknown`` and must win over public/shared/local-private (070-N45).
# ===========================================================================


@pytest.mark.parametrize("blank", BLANK, ids=["spaces", "tab", "newline"])
@pytest.mark.parametrize("doc_class", DOC_FIELDS)
def test_g1_blank_meta_privacy_wins_over_a_stronger_document_field(
    blank: str, doc_class: str
) -> None:
    """Requirement: catalog-v1 §4 070-N45 + 070-N46; ``unknown`` fails closed.

    Scenario: the external meta-index says ``privacy: "<blank>"`` while the
    document frontmatter says ``public``, ``shared`` or ``local-private``.
    Whatever the order/source, the strictest class is ``unknown`` and no
    clearance (not even one that names every on-host class) may release it.
    """
    projection, builtin, policy = _api()
    document = projection.parse_memory_markdown(_markdown("mem1", privacy=doc_class))
    merged = _merged(builtin, projection, document, meta_privacy=blank)
    _assert_rejected(policy, merged, f"meta privacy={blank!r} + doc privacy={doc_class!r}")


@pytest.mark.parametrize("blank", BLANK, ids=["spaces", "tab", "newline"])
@pytest.mark.parametrize("meta_class", DOC_FIELDS)
def test_g1_blank_document_privacy_wins_over_the_meta_field(blank: str, meta_class: str) -> None:
    """Requirement: catalog-v1 §4 070-N45 + 070-N46; order must not matter.

    Scenario: the document frontmatter is blank and the external metadata says
    ``public``, ``shared`` or ``local-private``.  The blank document value is
    ``unknown`` and wins, so every clearance is refused.
    """
    projection, builtin, policy = _api()
    document = projection.parse_memory_markdown(_markdown("mem1", privacy=blank))
    merged = _merged(builtin, projection, document, meta_privacy=meta_class)
    _assert_rejected(policy, merged, f"doc privacy={blank!r} + meta privacy={meta_class!r}")


@pytest.mark.parametrize("meta_privacy", ["public", ABSENT], ids=["meta-public", "meta-absent"])
def test_g1_zero_length_privacy_stays_public(meta_privacy: Any) -> None:
    """Requirement: catalog-v1 §4 ("Empty means the zero-length string").

    Scenario: ``privacy: ""`` with external metadata ``public`` or absent is
    the legacy public row; a ``{public}`` clearance must admit it.
    """
    projection, builtin, policy = _api()
    document = projection.parse_memory_markdown(_markdown("mem1", privacy=""))
    merged = _merged(builtin, projection, document, meta_privacy=meta_privacy)
    _assert_admitted(policy, merged, ("public",), f"meta={meta_privacy!r} + doc privacy=''")


@pytest.mark.parametrize("sensitivity", ["", "   ", "\t"], ids=["empty", "spaces", "tab"])
def test_g1_empty_or_blank_top_level_sensitivity_is_unset(sensitivity: str) -> None:
    """Requirement: catalog-v1 §4 / accept070r2 §10.3-1.

    Scenario: a document with ``privacy: public`` and a blank top-level
    ``sensitivity`` field is still public; the sensitivity field has no
    effect and a ``{public}`` clearance admits it.
    """
    projection, builtin, policy = _api()
    document = projection.parse_memory_markdown(
        _markdown("mem1", privacy="public", sensitivity=sensitivity)
    )
    merged = _merged(builtin, projection, document, meta_privacy="public")
    _assert_admitted(policy, merged, ("public",), f"sensitivity={sensitivity!r}")


# ===========================================================================
# Group 3: a top-level ``sensitivity: shared`` / ``fleet`` is stricter than
# ``privacy: public``: refused to ``{public}``, admitted to ``{public, shared}``.
# ===========================================================================


@pytest.mark.parametrize("sensitivity", ["shared", "fleet"])
@pytest.mark.parametrize(
    "privacy",
    [
        pytest.param("public", id="public"),
        pytest.param("", id="empty"),
        pytest.param(ABSENT, id="absent"),
    ],
)
def test_g3_shared_sensitivity_is_stricter_than_public_privacy(
    sensitivity: str, privacy: Any
) -> None:
    """Requirement: catalog-v1 §4 (fields and tags, strictest wins).

    Scenario: ``privacy`` is ``public``, the empty string or absent, while the
    top-level ``sensitivity`` is ``shared`` (or legacy ``fleet``).  A
    ``{public}`` caller must be refused; a ``{public, shared}`` caller must be
    admitted.
    """
    projection, builtin, policy = _api()
    document = projection.parse_memory_markdown(
        _markdown("mem1", privacy=privacy, sensitivity=sensitivity)
    )
    merged = _merged(builtin, projection, document, meta_privacy="public")
    what = f"privacy={privacy!r} + sensitivity={sensitivity!r}"
    _assert_rejected(policy, merged, what, clearances=(("public",),))
    _assert_admitted(policy, merged, ("public", "shared"), what)


def test_g3_local_private_sensitivity_stays_local_private() -> None:
    """Requirement: catalog-v1 §4; the sensitivity field takes part.

    Scenario: ``privacy: public`` plus ``sensitivity: local-private`` is
    local-private: refused to ``{public}`` and ``{public, shared}``, admitted
    only when local-private is explicitly cleared.
    """
    projection, builtin, policy = _api()
    document = projection.parse_memory_markdown(
        _markdown("mem1", privacy="public", sensitivity="local-private")
    )
    merged = _merged(builtin, projection, document, meta_privacy="public")
    _assert_rejected(
        policy,
        merged,
        "public + sensitivity=local-private",
        clearances=(("public",), ("public", "shared")),
    )
    _assert_admitted(
        policy, merged, ("public", "shared", "local-private"), "public + sensitivity=local-private"
    )


def test_g3_shared_sensitivity_cannot_loosen_a_local_private_privacy_field() -> None:
    """Requirement: catalog-v1 §4; the strictest class wins.

    Scenario: ``privacy: local-private`` plus ``sensitivity: shared`` stays
    local-private; the weaker sensitivity must not release it to
    ``{public, shared}``.
    """
    projection, builtin, policy = _api()
    document = projection.parse_memory_markdown(
        _markdown("mem1", privacy="local-private", sensitivity="shared")
    )
    merged = _merged(builtin, projection, document, meta_privacy="public")
    _assert_rejected(
        policy,
        merged,
        "local-private + sensitivity=shared",
        clearances=(("public",), ("public", "shared")),
    )
    _assert_admitted(
        policy, merged, ("public", "shared", "local-private"), "local-private + sensitivity=shared"
    )


# ===========================================================================
# Group 2: projection build / filter / off-host export.
# ===========================================================================


BODY = "G2BODYSECRET"

#: id -> frontmatter keys.  ``g2-lp``/``g2-ws``/``g2-sens-lp`` are the
#: local-private/unknown documents that must never leave the host.
G2_DOCS: dict[str, dict[str, Any]] = {
    "g2-pub": {"privacy": "public"},
    "g2-empty": {"privacy": ""},
    "g2-shared": {"privacy": "shared"},
    "g2-lp": {"privacy": "local-private"},
    "g2-ws": {"privacy": "   "},
    "g2-sens-lp": {"privacy": "public", "sensitivity": "local-private"},
    "g2-sens-shared": {"privacy": "public", "sensitivity": "shared"},
    "g2-sens-fleet": {"privacy": "public", "sensitivity": "fleet"},
    "g2-sens-empty": {"privacy": "public", "sensitivity": ""},
    "g2-sens-ws": {"privacy": "public", "sensitivity": "   "},
}

#: Never allowed off-host, and never admitted by a ``{public}`` filter.
G2_ON_HOST = ("g2-lp", "g2-ws", "g2-sens-lp")

#: Public records that must survive the same paths.
G2_PUBLIC = ("g2-pub", "g2-empty", "g2-sens-empty", "g2-sens-ws")

#: Not public, but shared is equal to public for strictness: off-host export
#: may write it, while a ``{public}``-only filter must drop it.
G2_SHARED = ("g2-shared", "g2-sens-shared", "g2-sens-fleet")

MODES = [pytest.param("1", id="qmd-1"), pytest.param("0", id="qmd-0")]

#: The CLI export leak test: the QMD=1 defect is fixed and hard.  The QMD=0
#: *CLI* case has no ``off_host``/``--skip-privacy`` and keeps the documented
#: legacy export (admit-everywhere-v1 §1/§5), so only those two params keep a
#: strict xfail.
EXPORT_MODES = [
    pytest.param("1", id="qmd-1"),
    pytest.param(
        "0",
        id="qmd-0",
        marks=pytest.mark.xfail(
            strict=True,
            reason=(
                "070-hold123: with MEMFW_CATALOG_ADMIT_QMD=0 and no off_host/"
                "--skip-privacy the legacy CLI export still writes every "
                "privacy class (admit-everywhere-v1 §1/§5)"
            ),
        ),
    ),
]
META_MODES = [pytest.param("public", id="meta-public"), pytest.param(ABSENT, id="meta-absent")]


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    for key in [k for k in env if k.startswith("MEMFW_CATALOG_")]:
        env.pop(key)
    env["HOME"] = str(_TMP_HOME[0])
    env["XDG_DATA_HOME"] = str(_TMP_HOME[0] / ".local" / "share")
    env["XDG_CONFIG_HOME"] = str(_TMP_HOME[0] / ".config")
    env["XDG_CACHE_HOME"] = str(_TMP_HOME[0] / ".cache")
    if extra:
        env.update(extra)
    return env


#: Filled by ``_vault`` so every child process uses a scratch HOME too.
_TMP_HOME: list[Path] = []


def _bin() -> Path:
    env_bin = os.environ.get("MEMFW_BIN")
    if env_bin:
        return Path(env_bin)
    return Path(sys.executable).with_name("memfw")


def _run_cli(*args: object, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [str(_bin()), *(str(a) for a in args)],
        capture_output=True,
        text=True,
        env=_clean_env(env),
        timeout=180,
    )
    if proc.returncode != 0:
        pytest.fail(
            f"memfw {' '.join(map(str, args))} 退出 {proc.returncode}\n"
            f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-4000:]}"
        )
    return proc


def _json_line(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError(f"stdout 里没有 JSON 行：\n{proc.stdout[-4000:]}")


def _set_unified_switch_off(root: Path) -> None:
    """Write ``privacy: {missing_default_unified: false}`` (a real boolean) to vault.yaml."""
    path = root / "vault.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    assert isinstance(data, dict), f"vault.yaml 不是映射：{data!r}"
    assert "privacy" not in data, f"init 已写 privacy 键，测试前提不成立：{data['privacy']!r}"
    data["privacy"] = {"missing_default_unified": False}
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    stored = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert stored["privacy"] == {"missing_default_unified": False}
    assert stored["privacy"]["missing_default_unified"] is False


def _vault(tmp_path: Path, *, switch_off: bool = False) -> tuple[Path, Path]:
    """Initialise a scratch vault with the group-2 documents and a meta index.

    ``switch_off=True`` writes the slice A rollback switch
    ``privacy: {missing_default_unified: false}``; the default leaves the
    vault.yaml written by ``memfw init`` untouched (switch on by default).
    """
    home = tmp_path / "home"
    home.mkdir()
    _TMP_HOME[:] = [home]
    root = tmp_path / "vault"
    _run_cli("init", root)
    if switch_off:
        _set_unified_switch_off(root)
    (root / "memories").mkdir(parents=True, exist_ok=True)
    for mid, keys in G2_DOCS.items():
        (root / "memories" / f"{mid}.md").write_text(
            _g2_markdown(mid, keys), encoding="utf-8"
        )
    meta = tmp_path / "meta.json"
    _write_meta(meta, root, mode="public")
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {"schema_version": 1, "projection_policy_version": 1, "skip_privacy": []}
        ),
        encoding="utf-8",
    )
    return root, meta


def _g2_markdown(memory_id: str, keys: dict[str, Any]) -> str:
    front: dict[str, Any] = {
        "id": memory_id,
        "title": memory_id,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "layer": "current",
        "tier": "hot",
        "source": "manual",
        "provenance": "human-authored",
        "tags": [f"fleet_path:memories/{memory_id}.md"],
        "version": 1,
        "is_stub": False,
    }
    front.update(keys)
    return "---\n" + yaml.safe_dump(front, sort_keys=False, allow_unicode=True) + "---\n\n" + (
        f"{BODY}-{memory_id}\n"
    )


def _write_meta(path: Path, root: Path, *, mode: Any) -> None:
    items = []
    for mid in G2_DOCS:
        item: dict[str, Any] = {
            "path": f"memories/{mid}.md",
            "status": "unconfirmed",
            "lifecycle": "active",
            "tenant": "",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        if mode is not ABSENT:
            item["privacy"] = mode
        items.append(item)
    path.write_text(
        json.dumps(
            {
                "generated_at": "2026-01-02T00:00:00Z",
                "root": "hold123",
                "stats": {},
                "items": items,
            },
            indent=1,
        ),
        encoding="utf-8",
    )
    assert root.is_dir()


def _export(
    tmp_path: Path, root: Path, meta: Path, mode: str, *, meta_mode: Any
) -> tuple[dict[str, Any], Path]:
    _write_meta(meta, root, mode=meta_mode)
    policy = tmp_path / "policy.json"
    out = tmp_path / f"export-{mode}-{meta_mode if meta_mode is not ABSENT else 'absent'}"
    proc = _run_cli(
        "projection",
        "export",
        "-r",
        root,
        "--out",
        out,
        "--lifecycle-source",
        meta,
        "--policy",
        policy,
        env={"MEMFW_CATALOG_ADMIT_QMD": mode},
    )
    return _json_line(proc), out


def _exported_texts(out: Path) -> dict[str, str]:
    files = list(out.glob("tree-*/files/memories/*.md"))
    return {path.stem: path.read_text(encoding="utf-8") for path in files}


def _tree_blob(out: Path) -> str:
    return "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in sorted(out.rglob("*"))
        if path.is_file()
    )


@pytest.mark.parametrize("meta_mode", META_MODES)
@pytest.mark.parametrize("mode", EXPORT_MODES)
def test_g2_offhost_export_never_writes_on_host_plaintext(
    tmp_path: Path, mode: str, meta_mode: Any
) -> None:
    """Requirement: admit-everywhere-v1 §2 and §5; catalog-v1 §4.

    Scenario: the external meta-index is missing or says ``public``, while the
    document frontmatter is ``local-private``, blank (``unknown``) or
    ``sensitivity: local-private``.  In both ``MEMFW_CATALOG_ADMIT_QMD``
    modes, the off-host export tree must not contain those documents' body
    plaintext.

    Run with the slice A switch off (rollback contract, criteria unchanged);
    the switch-on counterpart is
    ``test_g2_switch_on_offhost_export_withholds_empty_privacy``.
    """
    root, meta = _vault(tmp_path, switch_off=True)
    _, out = _export(tmp_path, root, meta, mode, meta_mode=meta_mode)
    blob = _tree_blob(out)
    leaked = sorted(set(_exported_texts(out)) & set(G2_ON_HOST))
    assert leaked == [], f"off-host 导出含 local/unknown 文档：{leaked}"
    for mid in G2_ON_HOST:
        assert f"{BODY}-{mid}" not in blob, f"off-host 导出写出 {mid} 的正文明文"


@pytest.mark.parametrize("meta_mode", META_MODES)
@pytest.mark.parametrize("mode", MODES)
def test_g2_public_records_still_export(tmp_path: Path, mode: str, meta_mode: Any) -> None:
    """Requirement: catalog-v1 §4 control; the fix must not over-filter.

    Scenario: public, empty-privacy and empty/blank-sensitivity documents are
    exported in both QMD modes.

    Run with the slice A switch off (rollback contract, criteria unchanged).
    With the switch on, ``g2-empty`` is local-private and the QMD=1 export
    must withhold it: ``test_g2_switch_on_offhost_export_withholds_empty_privacy``.
    """
    root, meta = _vault(tmp_path, switch_off=True)
    _, out = _export(tmp_path, root, meta, mode, meta_mode=meta_mode)
    texts = _exported_texts(out)
    missing = sorted(set(G2_PUBLIC) - set(texts))
    assert missing == [], f"公开文档被误过滤：{missing}"
    for mid in G2_PUBLIC:
        assert f"{BODY}-{mid}" in texts[mid], f"{mid} 的正文没有进入导出产物"


@pytest.mark.parametrize("meta_mode", META_MODES)
@pytest.mark.parametrize("mode", MODES)
def test_g2_export_accounting_invariant_holds(tmp_path: Path, mode: str, meta_mode: Any) -> None:
    """Requirement: admit-everywhere-v1 §3 / catalog-v1 §3.

    Scenario: a completed projection build records counts whose admitted and
    skipped parts add up to the participating object count.
    """
    root, meta = _vault(tmp_path)
    result, out = _export(tmp_path, root, meta, mode, meta_mode=meta_mode)
    counts = result["counts"]
    projected = counts["projected"]
    skipped = sum(counts["skipped"].values())
    assert projected + skipped == counts["vault_documents"], (
        f"记账不变量被破坏：projected={projected} skipped={skipped} "
        f"vault_documents={counts['vault_documents']}"
    )
    manifest = json.loads(next(out.glob("tree-*/manifest.json")).read_text(encoding="utf-8"))
    assert len(manifest["documents"]) == projected


@pytest.mark.parametrize("meta_mode", META_MODES)
@pytest.mark.parametrize("mode", MODES)
def test_g2_public_clearance_filter_drops_local_unknown_shared(
    tmp_path: Path, mode: str, meta_mode: Any
) -> None:
    """Requirement: catalog-v1 §4; admit-everywhere-v1 §2.

    Scenario: the public Obsidian board and OKF bundle use a ``{public}``
    clearance.  They keep the public controls and drop the shared,
    local-private and unknown documents.

    Run with the slice A switch off (rollback contract, criteria unchanged).
    The switch-on counterpart is
    ``test_g2_switch_on_public_clearance_filter_drops_empty_privacy``.
    """
    root, meta = _vault(tmp_path, switch_off=True)
    _write_meta(meta, root, mode=meta_mode)
    obsidian = tmp_path / f"obsidian-{mode}-{meta_mode if meta_mode is not ABSENT else 'absent'}"
    _run_cli("project", "obsidian", "-r", root, "--out", obsidian, "--clearance", "public")
    obsidian_ids = {path.stem for path in (obsidian / "memories").glob("*.md")}

    okf = tmp_path / f"okf-{mode}-{meta_mode if meta_mode is not ABSENT else 'absent'}"
    _run_cli("okf", "export", okf, "-r", root, "--clearance", "public")
    okf_ids = {path.stem for path in okf.glob("*.md") if path.stem not in {"index", "log"}}

    forbidden = set(G2_ON_HOST) | set(G2_SHARED)
    for name, ids in (("obsidian", obsidian_ids), ("okf", okf_ids)):
        assert set(G2_PUBLIC) <= ids, f"{name} 漏掉公开文档：{sorted(set(G2_PUBLIC) - ids)}"
        leaked = sorted(ids & forbidden)
        assert not leaked, f"{name} 用 {{public}} 放行了非公开文档：{leaked}"


# ---------------------------------------------------------------------------
# Group 2c: slice A switch on (the default vault).  Spec
# ``fix-privacy-fail-closed-and-lineage`` specs/privacy/spec.md: a zero-length
# privacy value is malformed and reads ``local-private`` at every in-scope
# export entry; ``public`` and empty/blank-``sensitivity`` controls stay.
# ---------------------------------------------------------------------------

#: With the switch on, ``g2-empty`` is local-private.
G2_ON_EMPTY = "g2-empty"
G2_PUBLIC_SWITCH_ON = tuple(mid for mid in G2_PUBLIC if mid != G2_ON_EMPTY)

#: Slice A delivery switch for the acceptance suite (not a product switch).
#: ``True`` since the r6 T6 acceptance of ``fix-privacy-fail-closed-and-lineage``
#: (development tip cd1839e2): the switch-on nodes XPASS(strict) there, so the
#: strict xfail is dropped and they are hard assertions.  ``False`` restores the
#: pre-delivery strict xfail (e.g. to re-run against the baseline d38d2951).
SLICE_A_DELIVERED = True

SWITCH_ON_XFAIL = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "privacy-lineage: with the default switch on, a zero-length privacy value "
        "must read local-private at the export entries; the baseline exports it "
        "as public"
    ),
)
SWITCH_ON_MARKS = [] if SLICE_A_DELIVERED else [SWITCH_ON_XFAIL]


def _apply(marks: list[Any]) -> Any:
    """Decorate with every mark in ``marks`` (no-op for an empty list)."""

    def deco(func: Any) -> Any:
        for mark in marks:
            func = mark(func)
        return func

    return deco


@_apply(SWITCH_ON_MARKS)
@pytest.mark.parametrize("meta_mode", META_MODES)
@pytest.mark.parametrize("mode", MODES)
def test_g2_switch_on_public_clearance_filter_drops_empty_privacy(
    tmp_path: Path, mode: str, meta_mode: Any
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 导出入口对缺失与畸形值失败关闭

    Switch-on counterpart of
    ``test_g2_public_clearance_filter_drops_local_unknown_shared``: the same
    vault without the switch key.  ``memfw project obsidian`` and ``memfw okf
    export`` with ``--clearance public`` must drop ``g2-empty`` (zero-length
    privacy == local-private) next to the shared, local-private and blank
    documents, and must still keep ``g2-pub`` and the two empty/blank
    ``sensitivity`` controls (privacy ``public``).
    """
    root, meta = _vault(tmp_path)
    _write_meta(meta, root, mode=meta_mode)
    suffix = meta_mode if meta_mode is not ABSENT else "absent"
    obsidian = tmp_path / f"obsidian-on-{mode}-{suffix}"
    qmd = {"MEMFW_CATALOG_ADMIT_QMD": mode}
    _run_cli("project", "obsidian", "-r", root, "--out", obsidian, "--clearance", "public", env=qmd)
    obsidian_ids = {path.stem for path in (obsidian / "memories").glob("*.md")}

    okf = tmp_path / f"okf-on-{mode}-{suffix}"
    _run_cli("okf", "export", okf, "-r", root, "--clearance", "public", env=qmd)
    okf_ids = {path.stem for path in okf.glob("*.md") if path.stem not in {"index", "log"}}

    forbidden = set(G2_ON_HOST) | set(G2_SHARED) | {G2_ON_EMPTY}
    for name, ids, out in (("obsidian", obsidian_ids, obsidian), ("okf", okf_ids, okf)):
        missing = sorted(set(G2_PUBLIC_SWITCH_ON) - ids)
        assert not missing, f"{name} 漏掉公开文档（正对照）：{missing}"
        leaked = sorted(ids & forbidden)
        assert not leaked, f"{name} 用 {{public}} 放行了非公开文档：{leaked}"
        assert f"{BODY}-{G2_ON_EMPTY}" not in _tree_blob(out), (
            f"{name}：开关开时空串 privacy 的正文仍出现在导出产物里"
        )


@_apply(SWITCH_ON_MARKS)
@pytest.mark.parametrize("meta_mode", META_MODES)
def test_g2_switch_on_offhost_export_withholds_empty_privacy(
    tmp_path: Path, meta_mode: Any
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 导出入口对缺失与畸形值失败关闭

    Switch-on counterpart of ``test_g2_public_records_still_export[qmd-1-*]``
    and ``test_g2_offhost_export_never_writes_on_host_plaintext[qmd-1-*]``.
    With ``MEMFW_CATALOG_ADMIT_QMD=1`` the projection export already skips
    ``local-private`` and ``unknown`` (admit-everywhere-v1 §5; ``g2-lp`` and
    ``g2-ws`` are withheld on the baseline), so it is an off-host entry with a
    remote-equivalent skip set.  The slice A rule ("one rule for every
    in-scope entry") makes ``g2-empty`` local-private there, so its body must
    not be written.  Controls: ``g2-pub`` and the two empty/blank
    ``sensitivity`` documents are still exported with their body,
    and the on-host documents stay out.  QMD=0 is not covered here: with no
    skip set the legacy export writes every class (the existing
    admit-everywhere-v1 strict xfail on ``EXPORT_MODES`` qmd-0).
    """
    root, meta = _vault(tmp_path)
    _, out = _export(tmp_path, root, meta, "1", meta_mode=meta_mode)
    texts = _exported_texts(out)
    for mid in G2_PUBLIC_SWITCH_ON:
        assert mid in texts, f"正对照 {mid} 没有导出（不得过度过滤）：{sorted(texts)}"
        assert f"{BODY}-{mid}" in texts[mid], f"正对照 {mid} 的正文没有进入导出产物"
    blob = _tree_blob(out)
    for mid in G2_ON_HOST:
        assert f"{BODY}-{mid}" not in blob, f"off-host 导出写出 {mid} 的正文明文"
    assert G2_ON_EMPTY not in texts, (
        f"开关开时空串 privacy 应按 local-private 跳过，却被导出：{sorted(texts)}"
    )
    assert f"{BODY}-{G2_ON_EMPTY}" not in blob, (
        "开关开时空串 privacy 的正文仍出现在 off-host 导出树里"
    )


# ---------------------------------------------------------------------------
# Group 2b: the public export API itself, ``off_host=True`` (catalog-v1 §6.3).
# The CLI above goes through the same code; these call the public functions
# directly so the off-host safeguard is pinned independently of the CLI.
# ---------------------------------------------------------------------------


def _one_doc_vault(
    tmp_path: Path,
    *,
    memory_id: str,
    keys: dict[str, Any],
    meta_privacy: Any = ABSENT,
) -> tuple[Path, Path]:
    """A one-document vault plus a one-item external meta-index."""
    home = tmp_path / "home"
    home.mkdir()
    _TMP_HOME[:] = [home]
    root = tmp_path / "vault"
    _run_cli("init", root)
    (root / "memories").mkdir(parents=True, exist_ok=True)
    (root / "memories" / f"{memory_id}.md").write_text(
        _g2_markdown(memory_id, keys), encoding="utf-8"
    )
    item: dict[str, Any] = {
        "path": f"memories/{memory_id}.md",
        "status": "unconfirmed",
        "lifecycle": "active",
        "tenant": "",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    if meta_privacy is not ABSENT:
        item["privacy"] = meta_privacy
    meta = tmp_path / "meta-one.json"
    meta.write_text(
        json.dumps(
            {
                "generated_at": "2026-01-02T00:00:00Z",
                "root": "hold123",
                "stats": {},
                "items": [item],
            },
            indent=1,
        ),
        encoding="utf-8",
    )
    return root, meta


def _assert_offhost_filtered(
    projection: Any, root: Path, meta: Path, memory_id: str, what: str
) -> None:
    """``resolve`` + ``filter_resolved(..., off_host=True)`` must release no body."""
    payload = projection.resolve(root, [memory_id], lifecycle_source=meta)
    for clearance in (
        None,
        ("public", "shared", "local-private"),
    ):
        settings = (
            projection.FilterSettings()
            if clearance is None
            else projection.FilterSettings(clearance=frozenset(clearance))
        )
        filtered = projection.filter_resolved(payload, settings, off_host=True)
        assert filtered["documents"] == [], (
            f"{what}：filter_resolved(off_host=True, clearance={clearance}) "
            f"仍返回文档 {filtered['documents']!r}"
        )


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("meta_privacy", ["public", ABSENT], ids=["meta-public", "meta-absent"])
def test_g2_offhost_api_rejects_document_local_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, meta_privacy: Any
) -> None:
    """Requirement: catalog-v1 §6.3; ``off_host=True`` rejects local-private in build/resolve.

    Scenario: the document says ``privacy: local-private`` while the external
    meta-index says ``public`` or is absent.  In both QMD modes the public
    ``export_projection(..., off_host=True)`` projects zero documents, counts
    one privacy skip and writes no body plaintext; ``resolve`` +
    ``filter_resolved(..., off_host=True)`` releases no body.
    """
    projection, _, _ = _api()
    memory_id = "api-local"
    root, meta = _one_doc_vault(
        tmp_path,
        memory_id=memory_id,
        keys={"privacy": "local-private"},
        meta_privacy=meta_privacy,
    )
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", mode)
    suffix = meta_privacy if meta_privacy is not ABSENT else "absent"
    out = tmp_path / f"api-local-out-{mode}-{suffix}"
    result = projection.export_projection(root, out, lifecycle_source=meta, off_host=True)
    counts = result["counts"]
    assert counts["projected"] == 0, f"QMD={mode}：off-host 导出了 {counts['projected']} 篇"
    assert counts["skipped"].get("privacy") == 1, (
        f"QMD={mode}：privacy skip 计数 {counts['skipped']!r}"
    )
    assert f"{BODY}-{memory_id}" not in _tree_blob(out), f"QMD={mode}：导出目录含正文明文"
    _assert_offhost_filtered(projection, root, meta, memory_id, f"QMD={mode} meta={meta_privacy!r}")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("blank", BLANK, ids=["spaces", "tab", "newline"])
def test_g2_offhost_api_treats_blank_meta_privacy_as_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, blank: str
) -> None:
    """Requirement: catalog-v1 §4 070-N46 + §6.3; blank is not empty.

    Scenario: the document is ``privacy: public`` while the external
    meta-index privacy is a non-empty whitespace-only string.  The merged
    class is ``unknown``: off-host export projects zero documents, counts one
    privacy skip and writes no plaintext; the resolve filter releases no body.
    """
    projection, _, _ = _api()
    memory_id = "api-blank"
    root, meta = _one_doc_vault(
        tmp_path,
        memory_id=memory_id,
        keys={"privacy": "public"},
        meta_privacy=blank,
    )
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", mode)
    out = tmp_path / f"api-blank-out-{mode}-{ord(blank[0])}"
    result = projection.export_projection(root, out, lifecycle_source=meta, off_host=True)
    counts = result["counts"]
    assert counts["projected"] == 0, f"QMD={mode} blank={blank!r}：导出了 {counts['projected']} 篇"
    assert counts["skipped"].get("privacy") == 1, (
        f"QMD={mode} blank={blank!r}：privacy skip 计数 {counts['skipped']!r}"
    )
    assert f"{BODY}-{memory_id}" not in _tree_blob(out), (
        f"QMD={mode} blank={blank!r}：导出目录含正文明文"
    )
    _assert_offhost_filtered(projection, root, meta, memory_id, f"QMD={mode} blank={blank!r}")


@pytest.mark.parametrize("mode", MODES)
def test_g2_offhost_api_keeps_public(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Requirement: catalog-v1 §6.3 control; off-host still admits public.

    Scenario: ``privacy: public`` with a public meta-index is projected once,
    its body is present, and ``filter_resolved(..., off_host=True)`` keeps it.
    """
    projection, _, _ = _api()
    memory_id = "api-public"
    root, meta = _one_doc_vault(
        tmp_path,
        memory_id=memory_id,
        keys={"privacy": "public"},
        meta_privacy="public",
    )
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", mode)
    out = tmp_path / f"api-public-out-{mode}"
    result = projection.export_projection(root, out, lifecycle_source=meta, off_host=True)
    counts = result["counts"]
    assert counts["projected"] == 1, f"QMD={mode}：public 文档被误拦截 {counts!r}"
    assert f"{BODY}-{memory_id}" in _tree_blob(out), f"QMD={mode}：public 正文没有导出"
    payload = projection.resolve(root, [memory_id], lifecycle_source=meta)
    filtered = projection.filter_resolved(
        payload, projection.FilterSettings(), off_host=True
    )
    assert [doc["id"] for doc in filtered["documents"]] == [memory_id], (
        f"QMD={mode}：public 文档被 filter_resolved(off_host=True) 误拦截"
    )
