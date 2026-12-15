"""M19: ``admit()`` promoted to every projection, tombstones, projection accounting.

This milestone is unusual, and the file says so up front so that a reader never
mistakes a red test for a broken test.

**There is no M19 contract.**  ``admit()`` itself is specified by
``catalog-v1`` (M17, committed): sections 5 and 6 are what the tests in
group A below check.  What M19 is *supposed* to add -- promoting ``admit()``
to every projection, the architecture test, the tombstone landing, the
projection registry, the QMD ``skip_privacy`` default -- exists only in the
design draft and the developer task book:

* design draft ``inbox/memfw-data-architecture-v1.md`` (v1.1, approved):
  sections 5.1, 5.2, 5.5, 5.7; the negative-results list at lines 248-256;
  the step table's checkpoints at lines 273-282.
* developer task book ``inbox/.state/queue/kimi/08-dev-admit-everywhere.md``:
  line 13 (promotion), line 14 (architecture test), line 15 (projection
  registry), line 16 (tombstone), line 17 (``skip_privacy`` default),
  line 25 (byte-identical default).

**Corrected 2026-11-23: the development branch exists.**  ``kimi/admit-everywhere``
@ ``eaf3fe7a`` is real, and the migration has landed -- every projection calls
the unified ``admit()`` behind its own switch (the legacy path is kept as a
compat shim, not as a second judge), the judgment definitions outside the
whitelist are gone, and the architecture scan is 0.  On that ref this suite is
green apart from one open dispute --
``test_the_sidecar_path_is_the_vault_relative_path_the_contract_fixes`` in
``test_catalog_store.py`` -- which stays red on purpose.  (The paragraph this
one replaces said the branch did not exist; that was true when the file was
written and stopped being true when the branch landed.)

**Eight open questions** are answered where the evidence allows it and
otherwise marked ``xfail(strict=False)`` or ``skip``.  The answers are listed
in the module constants below and repeated in the docstring of each affected
test, so that a later run can retire them one by one.

Everything here is synthetic: no real vault, note tree, conversation store or
private evaluation set is read.  The only repository content this file reads
is *source text* for the architecture scan in group C, which is a static scan
by design and never interprets the code it finds.

Sources used, with the line numbers quoted in the test docstrings:

* ``inbox/contracts/catalog-v1.md`` -- sections 3, 4, 5, 6, 7.
* ``inbox/contracts/catalog-store-v1.md`` -- sections 2.1, 3.4, 3.5, 7, 8.
* ``inbox/contracts/searchable-memory-v1.md`` -- the change-event rule that
  ``catalog-v1`` section 5 folds in.
* ``inbox/contracts/memory-write-v1.md`` -- the write path that eventually
  feeds the catalogue.
* ``docs/qmd-projection.md`` -- the current ``skip_privacy`` carrier.
* ``docs/v1-integration.md`` -- the current ``forget residue`` coverage and
  its exit codes.
"""

from __future__ import annotations

import ast
import datetime as dt
import importlib.util
import json
import re
import sqlite3
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from catalog_support import HASH_A, NOW, PAST, record

UTC = dt.UTC


# ---------------------------------------------------------------------------
# Open question 1: how is a tombstone injected into ``admit()``?
# ---------------------------------------------------------------------------
#
# catalog-v1 :72-73 says "An active tombstone makes admit return ``tombstone``
# before any other profile rule", but the profile key table (catalog-v1
# :127-132) has no tombstone key.  Probing the package with
# ``inspect.signature`` answers it: ``admit(obj, profile)`` takes exactly two
# arguments and ``ObjectRecord`` carries a ``tombstone`` field.  The injection
# channel is therefore **the object**, not the profile.  This is asserted in
# ``test_the_tombstone_is_injected_through_the_object_not_the_profile`` so the
# answer is pinned by a test rather than by a comment.

# ---------------------------------------------------------------------------
# Open question 3: which package may keep its own privacy / lifecycle rules?
# ---------------------------------------------------------------------------
#
# The design draft is inconsistent here:
#
# * line 253 (negative results) says "except ``memfw-searchable``, nowhere else
#   may write its own privacy or lifecycle judgment";
# * section 7, line 219 (package boundaries) says the searchable judgment
#   functions are merged *into* ``memfw-catalog-contract`` and that no separate
#   searchable package is created ("the scale is small, no separate searchable
#   package; the searchable-memory-v1 judgment functions move in").
#
# The same design therefore names a package it decided not to create.  The
# committed contract (``catalog-v1`` section 1: "Package: memfw-catalog-contract
# 0.1.0") is the authoritative artifact, so the whitelist is the contract
# package.  It is a module-level constant so Leo or Kimi can correct it in one
# place if the design's other half wins.
WHITELISTED_PACKAGE_DIRS: tuple[str, ...] = (
    "memfw_catalog_contract",
    "memfw-catalog-contract",
)

#: The architecture scan's explicit scope.  ``src/memfw`` in full, plus every
#: ``src`` tree under ``packages/``.  Test directories and test modules are
#: excluded -- catalog-v1 :218-223 and section 8 require the contract tests to
#: call the *existing* functions for comparison, so the comparison side of this
#: suite is an allowed exception, not a violation.
ARCH_SCAN_ROOTS: tuple[str, ...] = (
    "src/memfw",
    "packages/*/src",
    "packages/adapters/*/src",
)

#: Privacy-classification entry points.  A definition of one of these outside
#: the whitelist is a second privacy vocabulary -- which is exactly what the
#: design draft lists as today's problem (line 20: "privacy is two word lists,
#: three copies"; line 164: "merge the privacy word lists into one").
PRIVACY_JUDGMENT_NAMES: frozenset[str] = frozenset(
    {
        "classify_privacy",
        "normalize_privacy",
        "tag_privacy_class",
        "tags_privacy_class",
        "metadata_privacy",
        "privacy_level",
        "legacy_privacy",
        "vault_legacy_privacy",
        "forced_privacy",
        "privacy_value",
    }
)

#: Lifecycle / admission-decision entry points.  A definition of one of these
#: outside the whitelist is a projection that decides for itself what is
#: retrievable -- the thing design draft line 253 forbids ("no projection may
#: bypass admit()") and line 162 describes ("kind is the first step").
LIFECYCLE_JUDGMENT_NAMES: frozenset[str] = frozenset(
    {
        "evaluate",
        "filter_decision",
        "_skip_reason",
        "is_change_event",
        "join_lifecycle",
        "_strict_lifecycle",
        "_visible",
        "_row_visible",
        "temporally_visible",
        "edge_visible",
        "visible_related",
        "_strongest_lifecycle",
        "_strictest_privacy",
        "load_lifecycle",
        "lifecycle_source_state",
    }
)

#: Every name the scan looks for, for the report and for the failure message.
JUDGMENT_NAMES: frozenset[str] = PRIVACY_JUDGMENT_NAMES | LIFECYCLE_JUDGMENT_NAMES

_DEF_RE = re.compile(
    r"^[ \t]*(?:async[ \t]+)?def[ \t]+([A-Za-z_][A-Za-z0-9_]*)[ \t]*\(", re.MULTILINE
)

#: Directories that hold tests and are therefore exempt from the scan.
_TEST_DIR_NAMES: frozenset[str] = frozenset({"tests", "test", "testing", "fixtures"})

#: Module names that hold tests and are therefore exempt from the scan.
_TEST_FILE_NAMES: frozenset[str] = frozenset({"conftest.py"})


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _repo_root() -> Path:
    """The checkout whose code is under test.

    Corrected 2026-11-26: the scan must look at the code under test, not at
    the checkout that happens to hold this test file.  When the suite runs
    from a separate test worktree with ``PYTHONPATH`` pointing at the ref
    under test, walking up from ``__file__`` scanned the *test* worktree's own
    (older) ``src`` -- that was the source of the 39 hits reported as the
    architecture-scan HOLD.  The importable ``memfw`` package is located
    without importing it (``find_spec``); its checkout root is used when it
    has the ``src/memfw`` layout.  Otherwise (``run_at_ref.sh`` copies the
    suite into the ref's own worktree) the old walk-up rule applies.
    """
    spec = importlib.util.find_spec("memfw")
    if spec is not None and spec.origin:
        package_dir = Path(spec.origin).resolve().parent
        if package_dir.name == "memfw" and package_dir.parent.name == "src":
            return package_dir.parent.parent
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "src" / "memfw").is_dir() or (parent / "packages").is_dir():
            return parent
    return here.parents[3]


def _tracked_files(root: Path) -> set[str] | None:
    """admit-everywhere-v1 §6 Baseline: only tracked files count.

    ``None`` when ``root`` is not a git checkout (a synthetic tree or an
    exported archive, where every file is by construction a source file).
    """
    if not (root / ".git").exists():
        return None
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=False
    )
    if proc.returncode != 0:
        return None
    return {name for name in proc.stdout.decode("utf-8", "replace").split("\0") if name}


def _scan_files(root: Path) -> list[Path]:
    """Every source file the architecture scan looks at.

    The scope is ``ARCH_SCAN_ROOTS`` and nothing else: the whole of
    ``src/memfw`` and every ``src`` tree under ``packages/``.
    """
    files: list[Path] = []
    for pattern in ARCH_SCAN_ROOTS:
        for matched in sorted(root.glob(pattern)):
            if not matched.is_dir():
                continue
            files.extend(sorted(matched.rglob("*.py")))

    # A file can be reached by two patterns; keep one copy of each.
    unique: dict[str, Path] = {}
    for path in files:
        unique.setdefault(path.as_posix(), path)
    tracked = _tracked_files(root)
    if tracked is not None:
        unique = {k: v for k, v in unique.items() if v.relative_to(root).as_posix() in tracked}
    return list(unique.values())


def _is_exempt(path: Path, root: Path) -> bool:
    """Test files and the whitelisted contract package are not scanned."""
    relative = path.relative_to(root)
    if any(part in _TEST_DIR_NAMES for part in relative.parts[:-1]):
        return True
    if relative.name in _TEST_FILE_NAMES or relative.name.startswith("test_"):
        return True
    if any(part in WHITELISTED_PACKAGE_DIRS for part in relative.parts):
        return True
    return False


def scan_judgment_definitions(root: Path | None = None) -> list[tuple[str, str, int]]:
    """Find privacy / lifecycle judgment entry points outside the whitelist.

    Returns ``(relative path, function name, line number)`` triples, sorted by
    path.  This is a static scan: it looks at definitions only and never
    interprets the body of what it finds.
    """
    root = root or _repo_root()
    hits: list[tuple[str, str, int]] = []
    for path in _scan_files(root):
        if _is_exempt(path, root):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:  # pragma: no cover - unreadable file
            continue
        for match in _DEF_RE.finditer(text):
            name = match.group(1)
            if name in JUDGMENT_NAMES:
                line = text.count("\n", 0, match.start()) + 1
                hits.append((path.relative_to(root).as_posix(), name, line))
    return sorted(hits)


#: admit-everywhere-v1 §6 Baseline: a byte-identical copy of
#: ``<inbox>/contracts/admit-everywhere-v1-baseline.txt``, kept in this
#: directory (and in MANIFEST.sha256) so the suite never reads the inbox.
BASELINE_FILE = Path(__file__).with_name("admit-everywhere-v1-baseline.txt")


def load_baseline() -> set[str]:
    """``<repo-relative path>::<qualified name>`` entries; blank lines ignored."""
    text = BASELINE_FILE.read_text(encoding="utf-8")
    return {line for line in text.splitlines() if line.strip()}


def qualified_judgment_definitions(root: Path | None = None) -> list[str]:
    """The scan result as ``<repo-relative path>::<qualified name>`` (sorted).

    Same files and names as ``scan_judgment_definitions``; the qualified name
    (``Class.method``, ``outer.<locals>.inner``) comes from ``ast``.  A file
    that does not parse falls back to the bare names the regex finds, so a
    broken file can never hide a definition.
    """
    root = root or _repo_root()
    out: set[str] = set()
    for rel, name, _line in scan_judgment_definitions(root):
        path = root / rel
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            out.add(f"{rel}::{name}")
            continue
        found = False

        def walk(
            node: ast.AST, prefix: str, *, name: str = name, rel: str = rel
        ) -> None:
            nonlocal found
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qual = f"{prefix}{child.name}"
                    if child.name == name:
                        out.add(f"{rel}::{qual}")
                        found = True
                    walk(child, f"{qual}.<locals>.")
                elif isinstance(child, ast.ClassDef):
                    walk(child, f"{prefix}{child.name}.")
                else:
                    walk(child, prefix)

        walk(tree, "")
        if not found:
            out.add(f"{rel}::{name}")
    return sorted(out)


def _assert_scan_within_baseline(root: Path | None = None) -> None:
    root = root or _repo_root()
    hits = qualified_judgment_definitions(root)
    baseline = load_baseline()
    new = [h for h in hits if h not in baseline]
    rendered = "\n".join(f"  {h}" for h in new)
    assert not new, (
        f"扫描根 {root}：白名单 {WHITELISTED_PACKAGE_DIRS} 之外出现了 {len(new)} 处"
        f"基线清单（{BASELINE_FILE.name}，{len(baseline)} 条）以外的隐私/生命周期判断定义：\n"
        f"{rendered}\n"
        "admit-everywhere-v1 §6 Baseline：清单外的定义一律失败；改名或移动算新增。"
    )


def _legacy_privacy_class(catalog_privacy: str) -> str:
    """Map the catalog privacy vocabulary onto the legacy one.

    The legacy projection chain reads ``privacy_class`` and speaks
    ``none``/``fleet``/``local-private``/``unknown``; the contract speaks
    ``public``/``shared``/``local-private``/``unknown`` (catalog-v1 :89-97).
    The two chains are compared on the *same logical object*, expressed in
    each chain's own vocabulary -- the legacy mapping is a data field, not a
    different object.
    """
    return {
        "public": "none",
        "shared": "fleet",
        "local-private": "local-private",
        "unknown": "unknown",
    }[catalog_privacy]


def _legacy_view(obj: Mapping[str, Any]) -> dict[str, Any]:
    """The same object in the vocabulary the legacy projection chain reads."""
    view = dict(obj)
    view["privacy_class"] = _legacy_privacy_class(view["privacy"])
    view.pop("privacy", None)
    return view


def _catalog_store_available() -> bool:
    """Is the M18 catalogue store (the SQLite implementation) importable?"""
    try:
        return importlib.util.find_spec("memfw_catalog") is not None
    except (ImportError, ValueError):  # pragma: no cover - defensive
        return False


#: Why the tombstone-landing tests cannot run yet.
M18_MISSING = (
    "依赖 M18 实现：目录库（memfw-catalog）的 SQLite 实现还没有落地，"
    "tombstone 的落地形态（行内容、同事务、规范化导出）无处可测。"
)

#: Why the QMD ``skip_privacy`` switch cannot be exercised.
SWITCH_UNDEFINED = (
    "开关未定义：契约和设计稿都没有规定这个开关叫什么名字、放在哪里"
    "（vault.yaml 键？环境变量？CLI flag？投影策略 JSON 键？）。"
    "docs/qmd-projection.md 里能找到的现有载体只有三处，而且都是 "
    "skip_privacy 的取值、不是开关本身：投影策略 JSON 的 skip_privacy 键"
    "（:156）、CLI 的 --skip-privacy a,b（:165-166）、"
    "ProjectionPolicy.skip_privacy 字段。"
    "契约包的 profile 键表（catalog-v1 :127-132）里也没有这样的开关键，"
    "而 admit() 拒绝未知键。"
)


def _app_and_runner() -> tuple[Any, Any]:
    """The memfw CLI app and a typer runner for it."""
    from typer.testing import CliRunner

    from memfw.cli import app

    return app, CliRunner()


def _synthetic_vault(root: Path, memory_id: str | None = None) -> Path:
    """A throwaway vault: ``vault.yaml`` plus a ``memories/`` directory.

    ``docs/ports-and-recall.md:214`` ("the vault root must hold vault.yaml")
    is the only layout requirement the CLI asks for; the memory file itself is
    synthetic.
    """
    vault = root / "vault"
    (vault / "memories").mkdir(parents=True, exist_ok=True)
    (vault / "vault.yaml").write_text("vault:\n  name: acceptance\n", encoding="utf-8")
    if memory_id is not None:
        (vault / "memories" / f"{memory_id}.md").write_text(
            "---\n"
            f"id: {memory_id}\n"
            "title: synthetic acceptance memory\n"
            "layer: current\n"
            "tier: hot\n"
            "status: unconfirmed\n"
            "privacy: public\n"
            "created_at: 2026-11-01T00:00:00Z\n"
            "updated_at: 2026-11-01T00:00:00Z\n"
            "---\n\n"
            "synthetic body\n",
            encoding="utf-8",
        )
    return vault


# ---------------------------------------------------------------------------
# A. the admission rules themselves (catalog-v1)
# ---------------------------------------------------------------------------


def test_the_tombstone_is_injected_through_the_object_not_the_profile(catalog) -> None:
    """Open question 1: the injection channel is the object, not the profile.

    catalog-v1 :72-73 requires an active tombstone to make ``admit`` return
    ``tombstone``, but the profile key table (catalog-v1 :127-132) has no
    tombstone key.  Probing settles it: ``admit`` takes two arguments and
    ``ObjectRecord`` carries a ``tombstone`` field.

    This test pins the answer so that a future refactor cannot move the
    channel without failing loudly.
    """
    import inspect

    parameters = list(inspect.signature(catalog.admit).parameters)
    assert parameters == ["obj", "profile"]

    assert "tombstone" in catalog.ObjectRecord.__dataclass_fields__

    # The profile mapping has no such key: passing one is a configuration
    # error, not a way to inject a tombstone.
    with pytest.raises(ValueError):
        catalog.admit(record(), {"name": "compat", "tombstone": "mem:alpha"})


def test_an_active_tombstone_outranks_every_other_rule(catalog) -> None:
    """catalog-v1 :70-71, :72-73: the tombstone rule comes first.

    The record below would be rejected by three different rules on its own
    (cold tier, stub, local-private) -- the tombstone has to beat all of them.
    """
    tombstoned = record(
        ref="mem:alpha",
        kind="memory",
        tier="cold",
        is_stub=True,
        privacy="local-private",
        lifecycle="retired",
        tombstone=catalog.Tombstone(ref="mem:alpha", reason="deleted", time=NOW),
    )
    verdict = catalog.admit(tombstoned, {"name": "projection", "stage": "build"})
    assert verdict.reason == "tombstone"


def test_a_tombstone_outranks_the_kind_rule(catalog) -> None:
    """catalog-v1 :113: "Kind admission is the first non-tombstone rule"."""
    tombstoned = record(
        ref="kh:catalog/note.md#Heading",
        kind="note",
        tombstone=catalog.Tombstone(ref="kh:catalog/note.md#Heading", reason="gone", time=NOW),
    )
    verdict = catalog.admit(tombstoned, {"name": "projection", "stage": "build"})
    assert verdict.reason == "tombstone"


def test_a_tombstone_outranks_the_off_host_safeguard(catalog) -> None:
    """catalog-v1 :178-184: off-host rejects, but a tombstone wins first."""
    tombstoned = record(
        privacy="local-private",
        tombstone=catalog.Tombstone(ref="mem:alpha", reason="deleted", time=NOW),
    )
    verdict = catalog.admit(tombstoned, {"name": "projection", "stage": "build", "off_host": True})
    assert verdict.reason == "tombstone"


def test_a_kind_outside_the_profile_kind_set_is_refused(catalog) -> None:
    """catalog-v1 :113-115: "any other kind outside kind_set returns kind"."""
    verdict = catalog.admit(record(ref="kh:catalog/note.md#Heading", kind="note"), "compat")
    assert verdict.reason == "kind"


def test_the_profile_kind_set_is_honoured(catalog) -> None:
    """catalog-v1 :113: "A profile declares kind_set (default memory)"."""
    verdict = catalog.admit(
        record(ref="kh:catalog/note.md#Heading", kind="note"),
        {"name": "projection", "stage": "build", "kind_set": ("memory", "note")},
    )
    assert verdict.reason != "kind"


def test_an_excluded_change_event_is_refused(catalog) -> None:
    """catalog-v1 :106-115: a marker-tagged memory is an event, not a memory.

    catalog-v1 :115: "An excluded change event returns ``change_event``".
    """
    marker = catalog.DEFAULT_CHANGE_EVENT_PREFIX + "acceptance"
    verdict = catalog.admit(
        record(tags=(marker,)),
        {"name": "projection", "stage": "build", "include_change_events": False},
    )
    assert verdict.reason == "change_event"


def test_a_change_event_is_admitted_when_events_are_enabled(catalog) -> None:
    """catalog-v1 :116-117: events are enabled by an explicit opt-in."""
    marker = catalog.DEFAULT_CHANGE_EVENT_PREFIX + "acceptance"
    verdict = catalog.admit(
        record(tags=(marker,)),
        {"name": "projection", "stage": "build", "include_change_events": True},
    )
    assert verdict.reason != "change_event"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "public"),
        ("", "public"),
        ("none", "public"),
        ("null", "public"),
        ("public", "public"),
        ("fleet", "shared"),
        ("shared", "shared"),
        ("local-private", "local-private"),
        ("something-else", "unknown"),
    ],
)
def test_the_privacy_vocabulary(catalog, raw, expected: str) -> None:
    """catalog-v1 :89-97: the legacy input table."""
    assert catalog.normalize_privacy(raw) == expected


def test_unknown_privacy_fails_closed_when_privacy_is_checked(catalog) -> None:
    """catalog-v1 :90: "Unknown always fails closed when privacy is checked".

    "When privacy is checked" is the operative phrase.  The compat profile
    checks privacy only when asked to, the strict profile always does, and
    the off-host safeguard is a privacy check that cannot be switched off.
    """
    for prof in (
        {"name": "compat", "check_privacy": True},
        {"name": "strict"},
        {"name": "projection", "stage": "build", "off_host": True},
        {"name": "projection", "stage": "resolve", "off_host": True},
    ):
        for raw in ("unknown", "something-else"):
            verdict = catalog.admit(record(privacy=raw), prof)
            assert verdict.reason is not None, (prof, raw)


def test_the_resolve_stage_fails_closed_on_unknown_privacy(catalog) -> None:
    """catalog-v1 :90: the resolve stage fails closed on unknown privacy.

    Historical note: this used to be a **product defect**.  In the resolve
    stage a clearance that names ``unknown`` admitted an object whose privacy
    class was ``unknown`` -- the verdict came back with ``reason=None``.
    Rev 26 reported it
    (``<inbox>/reports/minimax-rev26-20261123.md``
    section 3.1, measured on ``kimi/catalog-contract@7e7ab31f``), and the
    developer fixed it in ``8bc762ba`` ("fix: close catalog admission privacy
    gaps"), which is an ancestor of ``kimi/admit-everywhere`` @ ``eaf3fe7a``.
    The fix is read from that commit's diff -- the resolve stage gained
    ``if privacy == "unknown" or ...`` -- not from a runtime experiment at
    that commit.

    On ``eaf3fe7a`` this test XPASSed -- that was measured in rev 32
    (2026-11-23) by running this suite at that ref; the ``xfail`` marker was
    therefore removed on that date and the assertion became a hard one: a
    regression is now a failure, not an expected outcome.

    (On a ref older than ``8bc762ba`` this one **fails** instead of xfail --
    that is the state before the defect was fixed, and it is expected.)
    """
    verdict = catalog.admit(
        record(privacy="unknown"),
        {
            "name": "projection",
            "stage": "resolve",
            "clearance": ("public", "shared", "unknown"),
        },
    )
    assert verdict.reason is not None


def test_the_build_stage_skips_exactly_the_privacy_classes_it_is_given(
    catalog,
) -> None:
    """catalog-v1 :176-178: the build stage's last rule is the skipped privacy class.

    "skipped privacy class" -- the build stage rejects the classes its
    ``skip_privacy`` names and nothing else.  That is the current behaviour
    the task book's line 17 wants to change *behind a switch*.
    """
    for skipped in ("local-private", "unknown"):
        verdict = catalog.admit(
            record(privacy=skipped),
            {"name": "projection", "stage": "build", "skip_privacy": (skipped,)},
        )
        assert verdict.reason is not None, skipped

    # A class that is not named is exported.
    for privacy in ("public", "shared"):
        verdict = catalog.admit(
            record(privacy=privacy),
            {"name": "projection", "stage": "build", "skip_privacy": ("local-private",)},
        )
        assert verdict.reason is None, privacy


def test_public_and_shared_produce_no_privacy_label(catalog) -> None:
    """catalog-v1 :100-102: "public/shared produce no privacy label"."""
    for raw in ("public", "shared"):
        verdict = catalog.admit(record(privacy=raw), {"name": "strict"})
        assert "privacy:public" not in tuple(verdict.labels)
        assert "privacy:shared" not in tuple(verdict.labels)


def test_local_private_produces_a_privacy_label(catalog) -> None:
    """catalog-v1 :101-102: "local-private produces ``privacy:local-private``"."""
    verdict = catalog.admit(
        record(privacy="local-private"),
        {"name": "strict", "clearance": ("local-private",)},
    )
    assert verdict.reason is None
    assert "privacy:local-private" in tuple(verdict.labels)


def test_legacy_clearance_none_expands_to_public_and_shared(catalog) -> None:
    """catalog-v1 :99-101: "Legacy clearance ``none`` expands to {public, shared}"."""
    for raw in ("public", "shared"):
        verdict = catalog.admit(record(privacy=raw), {"name": "strict", "clearance": ("none",)})
        assert verdict.reason is None, raw
    for raw in ("local-private", "unknown"):
        verdict = catalog.admit(record(privacy=raw), {"name": "strict", "clearance": ("none",)})
        assert verdict.reason is not None, raw


def test_the_compat_profile_keeps_the_legacy_defaults(catalog) -> None:
    """catalog-v1 :138-142: compat's defaults are the old ``compat_fts`` ones.

    Privacy check off, status check off, archived dropping off, disputed
    weight 1.0.  "Archived" is the legacy chain's ``meta_valid_to`` (a closed
    memory), not the ``layer`` field -- measured: the legacy ``evaluate``
    with ``drop_archived=False`` admits it and the strict one rejects it.
    """
    # privacy check off
    assert catalog.admit(record(privacy="local-private"), "compat").reason is None
    # status check off
    assert catalog.admit(record(status="not-a-status"), "compat").reason is None
    # archived dropping off
    assert catalog.admit(record(meta_valid_to=PAST), "compat").reason is None
    # disputed weight 1.0
    verdict = catalog.admit(record(status="disputed"), "compat")
    assert verdict.reason is None
    assert verdict.weight == 1.0
    assert "disputed" in tuple(verdict.labels)


def test_the_strict_profile_halves_the_disputed_weight(catalog) -> None:
    """catalog-v1 :157-158: "strict ... disputed weight 0.5"."""
    verdict = catalog.admit(record(status="disputed"), "strict")
    assert verdict.reason is None
    assert verdict.weight == 0.5
    assert "disputed" in tuple(verdict.labels)


def test_the_strict_profile_checks_privacy_and_drops_archived(catalog) -> None:
    """catalog-v1 :159-167: strict's privacy, lifecycle and temporal rules.

    Strict uses the strict lifecycle mode: it drops archived objects
    (``meta_valid_to``) and parses every temporal field, failing
    ``expiry_unparsable`` on any error.
    """
    # privacy is checked
    assert catalog.admit(record(privacy="local-private"), "strict").reason is not None
    # archived dropping
    archived = catalog.admit(record(meta_valid_to=PAST), "strict")
    assert archived.reason == "expired"
    # strict temporal parsing
    unparsable = catalog.admit(record(valid_to="not-a-timestamp"), "strict")
    assert unparsable.reason == "expiry_unparsable"


@pytest.mark.parametrize("stage", ["build", "resolve"])
def test_off_host_admission_permits_only_public_and_shared(catalog, stage: str) -> None:
    """catalog-v1 :181-184: off-host permits only public and shared.

    "In both build and resolve stages, off-host admission permits only public
    and shared; local-private and unknown are rejected regardless of
    skip_privacy or clearance.  Callers cannot override this safeguard."
    """
    prof = {"name": "projection", "stage": stage, "off_host": True}
    for raw in ("public", "shared"):
        assert catalog.admit(record(privacy=raw), prof).reason is None, (stage, raw)
    for raw in ("local-private", "unknown", "something-else"):
        assert catalog.admit(record(privacy=raw), prof).reason is not None, (stage, raw)


@pytest.mark.parametrize("stage", ["build", "resolve"])
@pytest.mark.parametrize(
    "widen",
    [
        {"clearance": ("local-private", "unknown")},
        {"skip_privacy": ()},
        {"skip_privacy": ("local-private", "unknown")},
        {"clearance": ("public", "shared", "local-private", "unknown")},
    ],
)
def test_off_host_cannot_be_widened_by_clearance_or_skip_privacy(
    catalog, stage: str, widen: dict
) -> None:
    """catalog-v1 :182-184: "Callers cannot override this safeguard"."""
    prof = {"name": "projection", "stage": stage, "off_host": True, **widen}
    for raw in ("local-private", "unknown"):
        assert catalog.admit(record(privacy=raw), prof).reason is not None, (stage, raw)


# ---------------------------------------------------------------------------
# B. the default stays byte-identical (design :255, task book line 25)
# ---------------------------------------------------------------------------
#
# The comparability caveat, stated once here and repeated in each test:
# ``admit()`` has a kind step that the three existing chains do not have
# (design draft :162: "kind is the first step").  So the equivalence is only
# asserted for objects whose kind is inside the profile's ``kind_set`` and
# which are not change events -- otherwise the new path would legitimately
# return ``kind`` or ``change_event`` where the old path has no opinion.
# Every object in the corpora below is a plain ``memory`` with no change-event
# marker, so the condition holds for all of them.

#: ``(name, legacy overrides, catalog overrides)``.  The two sides express the
#: same logical object in each chain's own privacy vocabulary.
COMPAT_CASES: tuple[tuple[str, dict, dict], ...] = (
    ("plain", {}, {}),
    ("public", {"privacy": "public"}, {"privacy": "public"}),
    ("legacy none", {"privacy": "none"}, {"privacy": "none"}),
    ("legacy fleet", {"privacy": "fleet"}, {"privacy": "shared"}),
    ("local-private", {"privacy": "local-private"}, {"privacy": "local-private"}),
    ("unknown", {"privacy": "mystery"}, {"privacy": "unknown"}),
    ("disputed", {"status": "disputed"}, {"status": "disputed"}),
    ("consolidated layer", {"layer": "consolidated"}, {"layer": "consolidated"}),
    ("archived (meta_valid_to)", {"meta_valid_to": PAST}, {"meta_valid_to": PAST}),
    ("tenant mismatch", {"tenant": "other"}, {"tenant": "other"}),
    ("source mismatch", {"source": "other"}, {"source": "other"}),
    ("retired lifecycle", {"lifecycle": "retired"}, {"lifecycle": "retired"}),
)


def _meta(overrides: Mapping[str, Any]) -> Any:
    """The same object as the legacy recall chain wants it."""
    import memfw.recall.policy as policy

    base: dict[str, Any] = {
        "memory_id": "alpha",
        "tenant": "",
        "source": "",
        "privacy": None,
        "status": "unconfirmed",
        "lifecycle": None,
        "tier": "hot",
        "is_stub": False,
        "layer": "current",
        "lifecycle_join": "",
    }
    base.update(overrides)
    return policy.MemoryMeta(**base)


@pytest.mark.parametrize(
    ("case", "legacy_overrides", "catalog_overrides"),
    COMPAT_CASES,
    ids=[case[0] for case in COMPAT_CASES],
)
def test_the_compat_profile_matches_the_existing_recall_chain(
    catalog, legacy, case: str, legacy_overrides: dict, catalog_overrides: dict
) -> None:
    """catalog-v1 :138-155 and :154: compat "is recall.policy.evaluate with compat_fts".

    This is the byte-identical claim of design draft :158 ("compat: exactly
    reproduces today's default compat_fts ... guarantee the default output is
    byte-identical") and of the task book's line 25.

    Both sides run on the same synthetic object; the recall side speaks the
    legacy privacy vocabulary, the contract side the catalog vocabulary
    (catalog-v1 :89-97).
    """
    assert case  # the name is the parameterisation label

    legacy_verdict = legacy.evaluate(
        _meta(legacy_overrides),
        legacy.FilterPolicy.compat_fts(tenant=""),
        now=NOW,
    )
    new_verdict = catalog.admit(record(**catalog_overrides), "compat")

    assert new_verdict.reason == legacy_verdict.reason
    assert tuple(new_verdict.labels) == tuple(legacy_verdict.labels)
    assert new_verdict.weight == legacy_verdict.weight


@pytest.mark.parametrize(
    ("case", "legacy_overrides", "catalog_overrides"),
    COMPAT_CASES,
    ids=[case[0] for case in COMPAT_CASES],
)
def test_the_strict_profile_matches_the_existing_recall_chain(
    catalog, legacy, case: str, legacy_overrides: dict, catalog_overrides: dict
) -> None:
    """catalog-v1 :157-169: strict "is recall.policy.evaluate with a strict FilterPolicy"."""
    assert case

    strict_policy = legacy.FilterPolicy(
        tenant="",
        privacy_clearance=frozenset({"none"}),
        allowed_sources=(),
        source="",
        as_of=None,
        include_history=False,
        include_retired=False,
        excluded_statuses=frozenset(),
        drop_archived=True,
        check_privacy=True,
        check_status=True,
        temporal_mode="strict",
        disputed_weight=0.5,
        status_weights={},
    )
    legacy_verdict = legacy.evaluate(_meta(legacy_overrides), strict_policy, now=NOW)
    new_verdict = catalog.admit(record(**catalog_overrides), "strict")

    assert new_verdict.reason == legacy_verdict.reason
    assert tuple(new_verdict.labels) == tuple(legacy_verdict.labels)
    assert new_verdict.weight == legacy_verdict.weight


#: The resolve-stage corpus.  ``privacy`` is the catalog vocabulary on the new
#: side and ``privacy_class`` the legacy vocabulary on the old side.
RESOLVE_CASES: tuple[tuple[str, dict, dict], ...] = (
    ("plain", {}, {}),
    ("local-private", {"privacy": "local-private"}, {"privacy": "local-private"}),
    ("unknown", {"privacy": "unknown"}, {"privacy": "unknown"}),
    ("tenant mismatch", {"tenant": "other"}, {"tenant": "other"}),
    ("retired", {"lifecycle": "retired"}, {"lifecycle": "retired"}),
    ("superseded", {"lifecycle": "superseded"}, {"lifecycle": "superseded"}),
    ("cold tier", {"tier": "cold"}, {"tier": "cold"}),
    ("stub", {"is_stub": True}, {"is_stub": True}),
    ("unknown lifecycle", {"lifecycle": "mystery"}, {"lifecycle": "mystery"}),
    ("disputed", {"status": "disputed"}, {"status": "disputed"}),
    ("epistemic fact", {"epistemic": "fact"}, {"epistemic": "fact"}),
    ("causal hypothesis", {"causal": "hypothesis"}, {"causal": "hypothesis"}),
)


@pytest.mark.parametrize(
    ("case", "legacy_overrides", "catalog_overrides"),
    RESOLVE_CASES,
    ids=[case[0] for case in RESOLVE_CASES],
)
def test_the_resolve_stage_matches_the_existing_projection_chain(
    catalog, legacy, case: str, legacy_overrides: dict, catalog_overrides: dict
) -> None:
    """catalog-v1 :186-199: the resolve stage "is projection.filter_decision".

    "and preserves its reason codes and labels" -- so the reason code and the
    labels have to match, not just the admit/reject decision.
    """
    assert case

    obj = record(**catalog_overrides)
    legacy_verdict = legacy.filter_decision(_legacy_view(obj), legacy.FilterSettings())
    new_verdict = catalog.admit(obj, {"name": "projection", "stage": "resolve", "now": NOW})

    assert new_verdict.reason == legacy_verdict[0]
    assert list(new_verdict.labels) == list(legacy_verdict[1])


def test_the_resolve_stage_widens_the_legacy_none_clearance(catalog, legacy) -> None:
    """The one documented deviation between the two projection chains.

    catalog-v1 :99-101 says the legacy clearance ``none`` expands to
    ``{public, shared}``.  The legacy *recall* chain honours that (measured:
    ``evaluate`` with ``privacy_clearance={"none"}`` admits privacy ``fleet``),
    but the legacy *projection* chain does not: its clearance lives in the
    ports vocabulary, where ``none`` means the ``public`` level only.

    So for a ``shared`` object the new path admits and the old projection
    chain refused.  This is the contract's own widening, not a bypass --
    but it is a difference, so it is pinned by a test of its own instead of
    being hidden inside the equivalence corpus above.
    """
    obj = record(privacy="shared")
    legacy_verdict = legacy.filter_decision(_legacy_view(obj), legacy.FilterSettings())
    new_verdict = catalog.admit(obj, {"name": "projection", "stage": "resolve", "now": NOW})

    assert legacy_verdict[0] == "filtered_privacy"
    assert new_verdict.reason is None


#: The build-stage corpus, for the QMD export chain.
BUILD_CASES: tuple[tuple[str, dict, dict], ...] = (
    ("plain", {}, {}),
    ("stub", {"is_stub": True}, {"is_stub": True}),
    ("cold tier", {"tier": "cold"}, {"tier": "cold"}),
    ("local-private", {"privacy": "local-private"}, {"privacy": "local-private"}),
    ("unknown", {"privacy": "unknown"}, {"privacy": "unknown"}),
    ("shared", {"privacy": "shared"}, {"privacy": "shared"}),
)


@pytest.mark.parametrize(
    ("case", "legacy_overrides", "catalog_overrides"),
    BUILD_CASES,
    ids=[case[0] for case in BUILD_CASES],
)
def test_the_build_stage_matches_the_existing_qmd_export_chain(
    catalog, legacy, case: str, legacy_overrides: dict, catalog_overrides: dict
) -> None:
    """catalog-v1 :171-178: the build stage "is the QMD export _skip_reason chain".

    The legacy chain needs the same object as a document and as a record; the
    privacy class is spelled the legacy way in the record half.
    """
    import memfw.core.models as models

    assert case

    obj = record(**catalog_overrides)
    document = models.MemoryDocument(
        id="alpha",
        title="synthetic",
        created_at=NOW,
        updated_at=NOW,
        body="",
        tier=obj["tier"],
        is_stub=obj["is_stub"],
        privacy=obj["privacy"],
    )
    legacy_skip = legacy.skip_reason(document, _legacy_view(obj), legacy.ProjectionPolicy())
    new_verdict = catalog.admit(obj, {"name": "projection", "stage": "build"})

    assert new_verdict.reason == legacy_skip


def test_the_qmd_export_still_exports_every_privacy_class_by_default(catalog, legacy) -> None:
    """Task book line 17: the new default is behind a switch that is off.

    "The QMD projection's ``skip_privacy`` default changes to not export
    local-private and unknown (this is a behaviour change: it goes behind a
    switch, the switch is off by default)" -- so with the switch off the
    current behaviour stands: ``skip_privacy`` is empty and every privacy
    class is exported.

    Measured on ``kimi/catalog-contract@7e7ab31f``: ``ProjectionPolicy()`` has
    ``skip_privacy=()`` and ``_skip_reason`` returns ``None`` for a
    ``local-private`` document, i.e. it is exported.
    """
    import memfw.core.models as models

    obj = record(privacy="local-private")
    document = models.MemoryDocument(
        id="alpha",
        title="synthetic",
        created_at=NOW,
        updated_at=NOW,
        body="",
        privacy="local-private",
    )

    assert legacy.ProjectionPolicy().skip_privacy == ()
    assert legacy.skip_reason(document, _legacy_view(obj), legacy.ProjectionPolicy()) is None

    # The contract's build stage agrees while the switch is off.
    assert catalog.admit(obj, {"name": "projection", "stage": "build"}).reason is None


@pytest.mark.xfail(
    strict=False,
    reason=SWITCH_UNDEFINED,
)
def test_the_new_skip_privacy_default_is_reachable_by_some_documented_switch(
    catalog,
) -> None:
    """Task book line 17: the new default must be reachable by turning a switch on.

    The switch changes the *default*: with it on, the QMD projection stops
    exporting ``local-private`` and ``unknown`` **without** the caller naming
    those classes in ``skip_privacy``.

    The assertion is therefore an existence probe over the contract package's
    own configuration surface: some documented profile setting must make the
    build stage drop both classes *by naming them as the skip reason* while
    ``skip_privacy`` stays empty.  The reason code has to be the privacy
    class itself (catalog-v1 :178: "skipped privacy class"), so that other
    rejections -- the kind rule, the off-host safeguard -- do not count.
    """
    import dataclasses

    field_names = [f.name for f in dataclasses.fields(catalog.AdmissionProfile)]

    for name in field_names:
        if name in ("skip_privacy", "kind_set", "off_host"):
            continue
        for value in (True, ("local-private", "unknown")):
            prof = {"name": "projection", "stage": "build", name: value}
            try:
                verdicts = [
                    catalog.admit(record(privacy=raw), prof) for raw in ("local-private", "unknown")
                ]
            except ValueError:
                continue  # not a usable value for this key
            if [v.reason for v in verdicts] == ["local-private", "unknown"]:
                return  # the switch exists

    pytest.fail(
        "契约包里没有任何一个已记载的 profile 配置能打开新的 skip_privacy 默认值："
        f"已记载的键有 {sorted(field_names)}。"
        "开关的名字和载体必须先定下来（契约或设计稿），本测试才能写成实断言。"
    )


def test_importing_the_contract_package_does_not_change_the_legacy_chain(catalog, legacy) -> None:
    """catalog-v1 :10-13: "the legacy call paths remain byte-identical".

    "Installing or discovering the package does not change an existing search
    or projection.  Each caller opts in by importing and calling it."

    The contract package is already imported by the ``catalog`` fixture, so
    the check is that the legacy chain still produces the same verdicts with
    the package present -- the opt-in is the *call*, not the import.
    """
    obj = record(status="disputed")
    legacy_verdict = legacy.evaluate(
        _meta({"status": "disputed"}),
        legacy.FilterPolicy.compat_fts(tenant=""),
        now=NOW,
    )
    assert legacy_verdict.reason is None
    assert legacy_verdict.weight == 1.0

    # The same object through the contract: identical, so nothing was changed
    # underneath the legacy path.
    new_verdict = catalog.admit(obj, "compat")
    assert new_verdict.reason == legacy_verdict.reason
    assert new_verdict.weight == legacy_verdict.weight


# ---------------------------------------------------------------------------
# C. the architecture test (design :253, task book line 14)
# ---------------------------------------------------------------------------


def test_only_the_contract_package_may_judge_privacy_and_lifecycle() -> None:
    """Design draft :253 and task book line 14.

    "No projection may bypass ``admit()`` (add an architecture test: except
    for the contract package, nowhere else may write its own privacy or
    lifecycle judgment)."

    This is a static scan of the source tree.  It is expected to FAIL on the
    baseline: the migration has not happened yet, and the baseline still
    carries its own privacy vocabulary in three copies (design draft :20,
    :164).  That failure is the point of the test -- it locks in "after the
    migration, nothing outside the whitelist judges privacy or lifecycle".

    The exemptions are deliberate and documented:
    * the contract package itself (see ``WHITELISTED_PACKAGE_DIRS``);
    * test directories and test modules -- catalog-v1 :218-223 and section 8
      require the contract tests to call the *existing* functions for
      comparison, so the comparison side of the suite is an allowed
      exception, not a violation.
    """
    # Aligned 2026-11-26 to admit-everywhere-v1 §6 Baseline (Leo: fixed
    # baseline, only new definitions are forbidden): scan result ⊆ baseline.
    _assert_scan_within_baseline()


def test_the_architecture_scan_finds_nothing_after_the_migration(tmp_path) -> None:
    """RETIRED 2026-11-23: the reverse assertion this test used to carry.

    What it used to assert
    ----------------------
    "the architecture scan must hit at least one judgment definition" -- i.e.
    the scan must not be vacuous.  It was written against the *un-migrated*
    tree, where the design draft's three copies of the privacy vocabulary were
    still there (design draft :20, :164).  Its own docstring said it "has to
    be retired together with the migration, not left to fail forever".

    Why it is retired
    -----------------
    The migration landed on ``kimi/admit-everywhere`` @ ``eaf3fe7a``: every
    projection calls the unified ``admit()`` behind its own switch (the
    legacy path is kept as a compat shim, not as a second judge), the
    judgment definitions outside the whitelist are gone, and the guard scan is
    **0** -- which is exactly what the old assertion was waiting for.  At
    ``eaf3fe7a`` this was the last remaining failure of the reverse kind (Kimi
    D19 milestone and the rev 35 report; both live under
    ``<inbox>/`` -- ``milestones/kimi-D19.md`` and
    ``reports/kimi-rev35-20261123.md`` -- and neither file is inside this
    repository).

    What replaces it
    ----------------
    The *intent* -- "the guard must not pass for the wrong reason" -- survives,
    in the only form that still means something once the tree is clean: the
    scan must find nothing **and** must still be looking.  Two of the ways it
    could pass for the wrong reason are closed below:

    1. the scope broke -- the real tree's files are no longer under
       ``ARCH_SCAN_ROOTS``: checked by asserting the scan really looked at a
       non-empty file set;
    2. the scanner went blind -- the keyword table was emptied or the
       definition regex broke: checked by scanning a synthetic tree that does
       contain a judgment definition and requiring it to be found.

    What this does not cover
    -------------------------
    The scanner exempts, by design, test directories (``tests`` / ``test`` /
    ``testing`` / ``fixtures``) and files whose name starts with ``test_`` --
    see ``_is_exempt()`` in this module.  A privacy or lifecycle judgment
    definition placed under those paths is therefore **not** caught by this
    guard.

    That exemption is the scanner's pre-existing boundary, not something this
    change introduced, and it is deliberate: catalog-v1 section 8 and
    :218-223 require the contract tests to call the *existing* functions for
    comparison, so the comparison side of the suite is an allowed exception.
    This test guards one thing only -- no privacy or lifecycle judgment of
    the product's own remains outside the whitelist -- and it does not cover
    the exempted paths.

    (On a ref older than the migration this one **fails** instead: the scan
    still finds the pre-migration judgment definitions there.  That is the
    expected state of an unmigrated tree.)

    Retired on 2026-11-23 by the MiniMax acceptance suite owner.
    """
    root = _repo_root()

    # (1) The migration goal: no judgment definition outside the whitelist.
    # Aligned 2026-11-26 to admit-everywhere-v1 §6 Baseline: nothing outside
    # the frozen baseline (at 5ba8117a the baseline is empty, so this is
    # still "the scan finds nothing").
    _assert_scan_within_baseline(root)

    # (2a) The scope is not broken: the scan really looked at the tree.
    scanned = _scan_files(root)
    assert scanned, (
        "架构扫描一个文件都没看到：扫描范围（ARCH_SCAN_ROOTS）坏了，"
        "「白名单外不许有自有判断」这条测试就成了空断言。"
    )

    # (2b) The scanner is not blind: a judgment definition planted in a
    #      synthetic tree is still found.
    synthetic_root = tmp_path / "synthetic"
    rogue = synthetic_root / "src" / "memfw" / "rogue.py"
    rogue.parent.mkdir(parents=True)
    rogue.write_text(
        "def classify_privacy(raw):\n    return raw\n",
        encoding="utf-8",
    )
    found = scan_judgment_definitions(synthetic_root)
    assert [name for _, name, _ in found] == ["classify_privacy"], (
        "架构扫描在一个确定含判断定义的合成树上什么都没找到："
        "关键字表或定义正则坏了，「扫描为 0」这条断言就成了空断言。"
    )
    assert qualified_judgment_definitions(synthetic_root) == [
        "src/memfw/rogue.py::classify_privacy"
    ], "限定名扫描在合成树上没给出 src/memfw/rogue.py::classify_privacy：基线比对会失明。"


# ---------------------------------------------------------------------------
# D. the tombstone landing (catalog-store-v1 :59-65, :178-188)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _catalog_store_available(), reason=M18_MISSING)
def test_a_tombstone_row_carries_no_body(tmp_path) -> None:
    """catalog-store-v1 :59-61 and :180-184: a tombstone row is ref/reason/time.

    "The builder ... writes a ``tombstones`` row containing only ``ref``,
    ``reason`` and ``time``.  No content hash or body is added to the
    tombstone."  The implementation must not add a body column either.
    """
    app, runner = _app_and_runner()
    vault = _synthetic_vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"

    result = runner.invoke(
        app, ["catalog", "build", "--vault", str(vault), "--database", str(database)]
    )
    assert result.exit_code == 0, result.stdout

    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(tombstones)")}
    assert columns == {"ref", "reason", "time"}
    for forbidden in ("body", "text", "content", "content_hash", "legacy_id"):
        assert forbidden not in columns


@pytest.mark.skipif(not _catalog_store_available(), reason=M18_MISSING)
def test_several_tombstone_events_for_one_ref_are_permitted(tmp_path) -> None:
    """catalog-store-v1 :180-182: "multiple historical events for one ref are permitted".

    The table therefore must not carry a uniqueness constraint on ``ref``.
    """
    app, runner = _app_and_runner()
    vault = _synthetic_vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"

    result = runner.invoke(
        app, ["catalog", "build", "--vault", str(vault), "--database", str(database)]
    )
    assert result.exit_code == 0, result.stdout

    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        indexes = list(connection.execute("PRAGMA index_list(tombstones)"))
    for index in indexes:
        unique = bool(index[2])
        columns = [row[2] for row in connection.execute(f"PRAGMA index_info('{index[1]}')")]
        if unique and columns == ["ref"]:
            pytest.fail("tombstones.ref 必须是唯一的：契约允许同一 ref 的多条历史事件")


@pytest.mark.skipif(not _catalog_store_available(), reason=M18_MISSING)
def test_the_deletion_is_processed_in_the_same_transaction(tmp_path) -> None:
    """catalog-store-v1 :65-66: "Deletion processing is part of the same transaction".

    The observable consequence: a generation is all-or-nothing.  A build that
    fails leaves the previous catalogue and its generation untouched
    (catalog-store-v1 :294-300), so a tombstone can never appear next to the
    objects of a half-written generation.
    """
    app, runner = _app_and_runner()
    vault = _synthetic_vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"

    first = runner.invoke(
        app, ["catalog", "build", "--vault", str(vault), "--database", str(database)]
    )
    assert first.exit_code == 0, first.stdout
    before = runner.invoke(
        app, ["catalog", "export", "--vault", str(vault), "--database", str(database)]
    )
    assert before.exit_code == 0, before.stdout

    # A sidecar that the contract rejects (catalog-store-v1 :228-234).
    sidecar = vault / "note-meta"
    sidecar.mkdir(parents=True, exist_ok=True)
    (sidecar / f"{'0' * 64}.md").write_text(
        '---\npath: relative/note.md\ntenant: ""\nprivacy: nonsense\n---\n',
        encoding="utf-8",
    )

    second = runner.invoke(
        app, ["catalog", "build", "--vault", str(vault), "--database", str(database)]
    )
    assert second.exit_code != 0, "非法旁车必须让这次构建失败"

    after = runner.invoke(
        app, ["catalog", "export", "--vault", str(vault), "--database", str(database)]
    )
    assert after.exit_code == 0, after.stdout
    assert json.loads(after.stdout) == json.loads(before.stdout)


@pytest.mark.skipif(not _catalog_store_available(), reason=M18_MISSING)
def test_the_canonical_export_carries_only_ref_and_reason_per_tombstone(
    tmp_path,
) -> None:
    """catalog-store-v1 :344: "``tombstones``: objects with only ``ref`` and
    ``reason``, sorted by ``(ref, reason)``".

    And :346-348: the export excludes "tombstone observation ``time``".
    """
    app, runner = _app_and_runner()
    vault = _synthetic_vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"

    result = runner.invoke(
        app, ["catalog", "build", "--vault", str(vault), "--database", str(database)]
    )
    assert result.exit_code == 0, result.stdout

    exported = runner.invoke(
        app, ["catalog", "export", "--vault", str(vault), "--database", str(database)]
    )
    assert exported.exit_code == 0, exported.stdout
    document = json.loads(exported.stdout)

    assert set(document) == {
        "format",
        "authority_head",
        "objects",
        "links",
        "legacy_ids",
        "projections",
        "tombstones",
    }
    tombstones = document["tombstones"]
    for entry in tombstones:
        assert set(entry) == {"ref", "reason"}
        assert "time" not in entry
    keys = [(entry["ref"], entry["reason"]) for entry in tombstones]
    assert keys == sorted(keys)


@pytest.mark.xfail(
    strict=False,
    reason=(
        "契约未规定：catalog-store-v1 §2.1 规定了「L0 记录删除/遗忘/退役时写一行 "
        "tombstone」，但没有规定 L0 怎么记录一次删除（事件格式、标记文件、"
        "frontmatter 字段都没有给出），所以造不出一个带删除的 L0 快照。"
        "等 L0 删除事件的格式确定后，本测试改成实断言。"
    ),
)
def test_a_deleted_object_leaves_a_tombstone_in_the_export(tmp_path) -> None:
    """catalog-store-v1 :59-61: a deletion leaves a body-free tombstone."""
    app, runner = _app_and_runner()
    vault = _synthetic_vault(tmp_path, "f0123456789ab")
    database = tmp_path / "catalog.sqlite3"

    built = runner.invoke(
        app, ["catalog", "build", "--vault", str(vault), "--database", str(database)]
    )
    assert built.exit_code == 0, built.stdout

    # Delete the object at L0.  The contract does not fix how an L0 deletion
    # is recorded, so this is written as the most likely shape and left
    # xfail until the format is specified.
    (vault / "memories" / "f0123456789ab.md").unlink()

    rebuilt = runner.invoke(
        app, ["catalog", "build", "--vault", str(vault), "--database", str(database)]
    )
    assert rebuilt.exit_code == 0, rebuilt.stdout

    exported = runner.invoke(
        app, ["catalog", "export", "--vault", str(vault), "--database", str(database)]
    )
    assert exported.exit_code == 0, exported.stdout
    tombstones = json.loads(exported.stdout)["tombstones"]
    assert any(entry["ref"] == "mem:f0123456789ab" for entry in tombstones)


# ---------------------------------------------------------------------------
# E. the projection registry (design :169-170, catalog-v1 :67-69, :79-83)
# ---------------------------------------------------------------------------


def _projection_record(catalog, **overrides: Any) -> Any:
    base: dict[str, Any] = {
        "name": "qmd",
        "kind_set": ("memory",),
        "generation": 7,
        "built_at": NOW,
        "authority_head": HASH_A,
        "embedder_fingerprint": HASH_A,
        "counts": {"admitted": 2, "skipped": {"kind": 1}},
        "status": "ok",
    }
    base.update(overrides)
    return catalog.ProjectionRecord(**base)


def test_the_projection_record_counts_have_the_contract_shape(catalog) -> None:
    """catalog-v1 :69-71 and design :169: the counts shape.

    "``counts`` has ``admitted`` and nested ``skipped{reason:n}``".
    """
    record = _projection_record(catalog)
    assert record.counts["admitted"] == 2
    assert record.counts["skipped"]["kind"] == 1


@pytest.mark.parametrize("status", ["ok", "stale", "failed"])
def test_the_projection_status_is_one_of_three(catalog, status: str) -> None:
    """catalog-v1 :71 and design :169: status is ok|stale|failed."""
    record = _projection_record(catalog, status=status)
    assert record.status == status


def test_the_projection_accounting_invariant_is_enforced(catalog) -> None:
    """catalog-v1 :81-85: "admitted + sum(skipped.values()) == projected_objects".

    A mismatch raises ``ValueError("projection_accounting_mismatch")``.
    """
    record = _projection_record(catalog)
    assert record.validate(3) is None

    with pytest.raises(ValueError) as excinfo:
        record.validate(4)
    assert "projection_accounting_mismatch" in str(excinfo.value)

    with pytest.raises(ValueError) as excinfo:
        record.validate(2)
    assert "projection_accounting_mismatch" in str(excinfo.value)


def test_a_projection_record_carries_no_body_field(catalog) -> None:
    """catalog-v1 :58-59 and design :256: the catalogue stores metadata and hashes only."""
    fields = set(catalog.ProjectionRecord.__dataclass_fields__)
    for forbidden in ("body", "text", "content"):
        assert forbidden not in fields


def test_the_tombstone_record_carries_only_ref_reason_and_time(catalog) -> None:
    """catalog-v1 :72-73: "``Tombstone``: ``ref, reason, time``, with no body"."""
    fields = set(catalog.Tombstone.__dataclass_fields__)
    assert fields == {"ref", "reason", "time"}


# ---------------------------------------------------------------------------
# F. the coverage of ``memfw forget residue`` (design :187, docs/v1-integration.md)
# ---------------------------------------------------------------------------


def _residue(app: Any, runner: Any, memory_id: str, vault: Path, *extra: str) -> Any:
    result = runner.invoke(app, ["forget", "residue", memory_id, "--root", str(vault), *extra])
    return result


def test_forget_residue_reports_the_documented_exit_codes(tmp_path, monkeypatch) -> None:
    """docs/v1-integration.md :513-527: 0 clean, 1 residue, 2 usage error, 3 live.

    Measured on ``main@2eae7a8a``.

    HOME is isolated (0.8.3-a card ``agy-g3f``, question QT1): residue of an
    absent id also scans the other vault keys under ``~/.local/share/memfw``
    (``edges`` since ``fix-delete-cascade-followups``), so files an earlier
    run left in the process HOME used to turn "clean" into residue for this
    in-process call.  Measured: those stores follow ``$HOME``, not
    ``XDG_*``; the XDG directories are pinned under the same HOME anyway.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name, sub in (
        ("XDG_DATA_HOME", ".local/share"),
        ("XDG_CACHE_HOME", ".cache"),
        ("XDG_CONFIG_HOME", ".config"),
        ("XDG_STATE_HOME", ".local/state"),
    ):
        monkeypatch.setenv(name, str(home / sub))
    monkeypatch.delenv("MEMFW_CACHE_DIR", raising=False)
    app, runner = _app_and_runner()
    vault = _synthetic_vault(tmp_path)

    # 2 -- usage error: an invalid memory id.
    bad_id = _residue(app, runner, "not a valid id", vault)
    assert bad_id.exit_code == 2

    # 2 -- usage error: a vault root that does not exist.
    missing = runner.invoke(
        app,
        ["forget", "residue", "f0123456789ab", "--root", str(tmp_path / "nope")],
    )
    assert missing.exit_code == 2

    # 0 -- clean: nothing carries the id.
    clean = _residue(app, runner, "f0123456789ab", vault)
    assert clean.exit_code == 0
    assert json.loads(clean.stdout)["clean"] is True

    # 3 -- the memory is still live.
    live_vault = _synthetic_vault(tmp_path / "live", "f0123456789ab")
    live = _residue(app, runner, "f0123456789ab", live_vault)
    assert live.exit_code == 3
    assert json.loads(live.stdout)["state"] == "live"

    # 1 -- residue: a derived store still carries the id.
    related_db = tmp_path / "related.sqlite"
    connection = sqlite3.connect(related_db)
    connection.execute("CREATE TABLE related_edges (memory_id TEXT)")
    connection.execute("INSERT INTO related_edges VALUES (?)", ("f0123456789ab",))
    connection.commit()
    connection.close()
    residue = _residue(app, runner, "f0123456789ab", vault, "--related-db", str(related_db))
    assert residue.exit_code == 1


def test_forget_residue_covers_the_new_projections(tmp_path, monkeypatch) -> None:
    """The residue check now covers the catalogue, bm25s and the candidates.

    This test used to be the current-state tripwire
    ``test_forget_residue_does_not_cover_the_new_projections_yet``: it asserted
    that the report named exactly ``{index, related, corroboration, usage,
    vault}`` and said in its docstring that it would turn red when the
    extension landed, as the reminder to update it.

    The extension landed with ``fix-delete-derived-cascade``.  Its
    ``forget-residue`` spec delta requires that, with the cascade switch on
    (the default), ``memfw forget residue <id>`` additionally checks, with no
    path argument at all:

    * the registered and default related and catalog stores;
    * every bm25s build under the default data directory of this vault;
    * the Markdown and JSON candidates under ``<vault>/_candidates/**``;

    and that each related, catalog and bm25s check carries an ``origin`` of
    ``flag``, ``default`` or ``registered``.  This case passes no path argument
    at all, so that origin must be ``default``, and each store must be checked
    exactly once: a second check for the same store must not be able to hide
    behind the last one.  A default or registered position with no file is not
    listed as its own check, but related, catalog and bm25s each keep at least
    one check with ``present: false`` so the caller can always see the three
    stores were looked at.

    Qdrant, QMD, entities and the three new explicit stores (summaries,
    handoff, okf_export) stay explicit-only and must still be absent.

    ``fix-delete-cascade-followups`` (0.8.3-a, card ``agy-g3f``, its question
    Q4) adds one more default store.  Its ``forget-residue`` spec delta,
    Requirement "residue 检查 typed-edge 投影", requires that with the switch on
    ``memfw forget residue <id>`` also checks the typed-edge projection as
    store ``edges``, and that when the projection does not exist the report
    keeps exactly one ``edges`` check with ``present: false`` (Scenario
    "从未建过投影": that check is not residue).  This vault never ran
    ``memfw graph rebuild``, so the default set is now the eight stores above
    plus ``edges``, and ``edges`` must be that single placeholder.  The spec
    gives the ``edges`` check no ``origin`` of its own (the ``fix-delete-
    derived-cascade`` delta only puts ``flag``/``default``/``registered`` on
    related, catalog and bm25s); with no path argument and no other vault key
    the only origin it could truthfully carry is ``default``, so an ``origin``
    is allowed to be absent or ``default`` and nothing else.

    HOME is isolated (question QT1): with no other vault key in it, the
    ``edges`` check is the single placeholder no matter what an earlier run
    left in the process HOME.  Measured: the per-user stores follow
    ``$HOME``, not ``XDG_*``; the XDG directories are pinned under it anyway.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name, sub in (
        ("XDG_DATA_HOME", ".local/share"),
        ("XDG_CACHE_HOME", ".cache"),
        ("XDG_CONFIG_HOME", ".config"),
        ("XDG_STATE_HOME", ".local/state"),
    ):
        monkeypatch.setenv(name, str(home / sub))
    monkeypatch.delenv("MEMFW_CACHE_DIR", raising=False)
    app, runner = _app_and_runner()
    vault = _synthetic_vault(tmp_path)

    result = _residue(app, runner, "f0123456789ab", vault)
    assert result.exit_code == 0
    report = json.loads(result.stdout)
    checks = report["checks"]
    stores = {check["store"] for check in checks}

    assert stores == {
        "index",
        "related",
        "corroboration",
        "usage",
        "catalog",
        "bm25s",
        "candidates",
        "edges",
        "vault",
    }, f"forget residue 的默认检查集合已变：{sorted(stores)}"

    grouped: dict[str, list[dict]] = {}
    for check in checks:
        grouped.setdefault(check["store"], []).append(check)

    for store in ("related", "catalog", "bm25s"):
        entries = grouped.get(store, [])
        assert len(entries) == 1, (
            f"{store} 在不带任何路径参数时应当恰好一项检查，实际 {len(entries)} 项：{entries}"
        )
        check = entries[0]
        assert check["origin"] == "default", (
            f"这个用例没有传任何路径参数，{store} 的 origin 应为 default：{check}"
        )
        assert check["present"] is False, (
            f"这个合成 vault 没有 {store} 文件，检查应为 present: false：{check}"
        )
        assert check["residue"] is False, f"{store} 不应有残留：{check}"

    candidate_entries = grouped.get("candidates", [])
    assert len(candidate_entries) == 1, (
        f"candidates 应当恰好一项检查，实际 {len(candidate_entries)} 项：{candidate_entries}"
    )
    assert candidate_entries[0]["residue"] is False

    edge_entries = grouped.get("edges", [])
    assert len(edge_entries) == 1, (
        f"从未 graph rebuild 时 edges 应恰好一项占位，实际 {len(edge_entries)} 项：{edge_entries}"
    )
    edge_check = edge_entries[0]
    assert edge_check["present"] is False, (
        f"这个合成 vault 从未建过 typed-edge 投影，edges 检查应为 present: false：{edge_check}"
    )
    assert edge_check["residue"] is False, f"edges 占位不应算残留：{edge_check}"
    assert edge_check.get("origin", "default") == "default", (
        f"不带任何路径参数时 edges 的 origin 只能缺省或为 default：{edge_check}"
    )
    assert "edges" not in report["residue"], f"residue 列表不应含 edges：{report['residue']}"
    assert report["clean"] is True

    for expected in ("qdrant", "qmd", "entities", "summaries", "handoff", "okf_export"):
        assert expected not in stores, (
            f"{expected} 只能由显式参数给出，不应出现在默认检查集合里：{sorted(stores)}"
        )
