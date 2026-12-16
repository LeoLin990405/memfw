"""T2 -- both switches off: outputs, artefacts, events and help match the baseline.

Requirement: 缺失与畸形隐私值统一判定
Scenario: 关闭开关回到基线

Requirement: 写入口拦截墓碑内容
Scenario: 关闭开关回到基线

These are the "关闭态金样" nodes of CONVENTIONS 6.1: the golden was recorded on
the pinned baseline, so they are green there by definition and must stay green
on the delivery commit.  They therefore carry no xfail marker.

What is compared (ruling glm-5):

* byte for byte: CLI ``search --json`` (local and remote clearance), native MCP
  ``memory_search`` (mode=fts), Fleet ``memory_search`` / ``memory_explore``, both
  ``tools/list`` payloads;
* after dropping only the documented volatile keys (``recall_metrics``,
  ``elapsed_ms``, ``total_ms``, ``latency_ms``): CLI ``recall --json``, native MCP
  ``mode=two_stage``, Fleet ``recall`` and the three vanished-file reads.  The
  structure of the dropped subtrees is compared separately, so a ref cannot add
  or drop a timing key unnoticed;
* by sha256: ``vault.yaml``, every ``memories/*.md`` and every index file;
* the event log only as the sequence of event kinds plus the key set of every
  ``details`` object;
* the derived artefacts (dream lesson, skill draft, experience draft, handoff
  pack) must not gain ``privacy`` / ``memories`` keys, and candidates must not
  gain a ``tombstoned`` key.  The lesson, skill and experience candidate files
  are compared byte for byte after replacing wall-clock timestamps, uuids and
  content-hash-like ids with placeholders (their key sets are compared
  separately); the handoff pack is compared byte for byte as printed;
* byte for byte: the products of the three in-scope export entries (``okf
  export``, ``project obsidian``, ``projection export``) over the same vault --
  the rollback scenario runs the minimal inputs through the in-scope read
  entries and export entries;
* byte for byte: the stdout of the three write entries the memory-write
  rollback scenario names (``delete --apply``, ``add --apply``,
  ``candidate-apply --apply``), with the volatile keys removed and their subtree
  shape checked when the body is JSON;
* ``--help`` may only gain the two documented additions (``memfw privacy audit``
  and ``candidate-apply --override-tombstone``): the inventory of options,
  sub-commands and arguments is compared, and no word the baseline documented
  may disappear; the MCP tool lists are unchanged.

Exact or portable (0.8.3 cifix, 2026-12-16; details in ``pl_rollback_fixture``):
the golden records the environment it was recorded in (platform, machine,
SQLite version; the Python minor is its key).  On that environment the read
outputs and the index files are compared exactly as described above.  On any
other host (CI runs Linux) two host-dependent details cannot hold byte for
byte, so those nodes compare portably instead, and say so with a
``GoldenEnvironmentWarning``: an index file by its sha256 with the 4-byte SQLite
library-version stamp zeroed (plus its size), and a read output byte for byte
except the digits of its ``score`` values, which must agree to a relative 1e-12.
Nothing is skipped.  ``MEMFW_PRIVACY_LINEAGE_STRICT=1`` refuses the portable
comparison: every node then compares exactly, so a host that is not the
recording one fails.

r8 T (2026-12-15, card agy-sliceA-r8 「T 验收」T1): the golden is re-recorded on
``v0.8.2`` (``4438e615``) -- the r7 golden was recorded on ``afb90a55`` and its
index bytes drifted with v0.8.2 itself (基线漂移, not a delivery defect).  The
card adds four samples to the rollback scenario, each compared here:

* I3 -- ``privacy: null`` / ``~`` / bare ``privacy:`` read with a full and a
  ``local-private`` clearance, and under ``legacy_privacy_default: public`` with
  ``public,shared`` (``memfw search``, ``memfw recall --json``, native MCP
  ``memory_search`` fts/two_stage, ``memory_get``);
* M2 -- the ``export-failures.jsonl`` a ``--skip-privacy`` projection export
  writes (also with ``MEMFW_CATALOG_ADMIT_QMD=1``);
* M3 -- the ``title`` key of a ``related_not_found`` refusal;
* M4 -- a successful ``candidate-apply`` dry run that names a deleted memory.
"""

from __future__ import annotations

import json
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pl_rollback_fixture as F
import pl_support as S
import pytest
from pl_golden_baseline import GOLDEN_BY_PY

PY_KEY = f"{sys.version_info.major}.{sys.version_info.minor}"
BASELINE_REF_PREFIX = "4438e615"
#: Sections the review round added; a golden without them predates this suite.
REQUIRED_SECTIONS = (
    "candidate",
    "dream",
    "exports",
    "export_ids",
    "handoff",
    "help",
    "i3",
    "skill",
    "tombstone",
)


@pytest.fixture(scope="module")
def golden() -> dict[str, Any]:
    if PY_KEY not in GOLDEN_BY_PY:
        raise AssertionError(
            f"no baseline golden recorded for interpreter {PY_KEY}; "
            f"have {sorted(GOLDEN_BY_PY)} -- run pl_record_golden.py with this interpreter"
        )
    entry = GOLDEN_BY_PY[PY_KEY]
    missing = [section for section in REQUIRED_SECTIONS if section not in entry]
    if missing:
        raise AssertionError(
            f"the golden for {PY_KEY} predates the review round (missing {missing}); "
            "re-record it on the pinned baseline with pl_record_golden.py"
        )
    if set(entry["meta"].get("env") or {}) != set(F.recording_environment()):
        raise AssertionError(
            f"the golden for {PY_KEY} does not record its environment (meta.env); "
            "re-record it on the pinned baseline with pl_record_golden.py"
        )
    return entry


class GoldenEnvironmentWarning(UserWarning):
    """The golden was recorded on another environment: portable comparison."""


@dataclass(frozen=True)
class Mode:
    """How the host-dependent nodes compare: exactly, or portably (see module doc)."""

    exact: bool
    note: str


@pytest.fixture(scope="module")
def mode(golden: dict[str, Any]) -> Mode:
    """Exact on the recorded environment or under MEMFW_PRIVACY_LINEAGE_STRICT=1,
    portable (with a GoldenEnvironmentWarning) anywhere else."""
    recorded = golden["meta"]["env"]
    here = F.recording_environment()
    where = f"golden recorded on {recorded}, this run on {here}"
    if here == recorded:
        return Mode(True, "exact comparison: this run is on the recorded environment")
    if F.strict_mode():
        return Mode(True, f"exact comparison forced by {F.STRICT_ENV}=1; {where}")
    note = (
        f"portable comparison ({where}): index files without the SQLite version stamp, "
        f"score values to rel {F.SCORE_REL_TOL}; {F.STRICT_ENV}=1 makes these nodes exact"
    )
    warnings.warn(note, GoldenEnvironmentWarning, stacklevel=1)
    return Mode(False, note)


def _text_matches(got: str, want: str, mode: Mode) -> tuple[bool, str]:
    """One read output against its golden, exactly or portably (``mode``)."""
    if mode.exact:
        return got == want, F.first_diff(got, want) + f"\n[{mode.note}]"
    ok, detail = F.scores_match(got, want)
    return ok, f"{detail}\n[{mode.note}]"


@pytest.fixture(scope="module")
def current(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return F.snapshot_all(tmp_path_factory.mktemp("rollback") / "vault")


def _words(text: str) -> set[str]:
    """Every word of a ``--help`` text that carries an alphanumeric character.

    Two filters keep the comparison independent of the rendered width: a token
    rich truncated with an ellipsis is not the word the golden recorded, and a
    token made of box-drawing characters only is a panel border, whose length is
    the console width -- keeping it would turn any width change into a
    difference.
    """
    return {
        word for word in text.split() if "…" not in word and any(char.isalnum() for char in word)
    }


def _help_inventory(text: str) -> set[str]:
    """Options, sub-commands and arguments a ``--help`` text documents.

    Description wording is deliberately not compared token by token: rich
    re-wraps a description when a new option widens a column, which is not a
    behavioural difference.  What must not change is the inventory of options,
    sub-commands and arguments -- a new sub-command has no hyphen in its name,
    so it is read from the first column of the rendered panels, not from a
    flag-shaped token scan.
    """
    inventory: set[str] = set()
    for line in text.splitlines():
        for word in line.replace("│", " ").split():
            token = word.strip(",.;:[]()")
            if token.startswith("-") and len(token) > 1:
                inventory.add(token)
        if not line.startswith("│"):
            continue
        cell = line[1:]
        if not cell.startswith(" ") or len(cell) < 2:
            continue
        first = cell[1:]
        if not first or first[0].isspace():
            continue  # a wrapped description line: the first column is empty
        parts = first.split()
        token = parts[0].strip(",.;:")
        if token == "*" and len(parts) > 1:
            token = parts[1].strip(",.;:")
        if token.startswith("-"):
            continue  # already collected as an option
        inventory.add(token)
    return inventory


def test_rollback_golden_was_recorded_on_the_pinned_baseline(golden: dict[str, Any]) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 关闭开关回到基线

    Metadata self-consistency: the golden file must say it was recorded on the
    pinned baseline commit.  This is not provenance proof on its own (a
    hand-edited golden could claim anything); the proof is that the byte
    comparison nodes below reproduce the baseline's own bytes from the pinned
    ref, so a golden recorded anywhere else would fail them.
    """
    ref = golden["meta"]["ref"]
    assert ref.startswith(BASELINE_REF_PREFIX), (
        f"golden recorded from {ref}, expected {BASELINE_REF_PREFIX}*"
    )


@pytest.mark.parametrize("label", F.BYTE_STABLE_LABELS)
def test_rollback_outputs_are_byte_identical_to_baseline(
    current: dict[str, Any], golden: dict[str, Any], mode: Mode, label: str
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 关闭开关回到基线

    With ``privacy.missing_default_unified`` and ``write.tombstone_check`` both
    false, this read entry prints exactly the bytes the baseline printed
    (portably on a host that is not the recording one: see the module doc).
    """
    got = current["outputs"][label]
    want = golden["outputs"][label]
    ok, detail = _text_matches(got, want, mode)
    assert ok, f"{label} differs from the baseline golden\n{detail}"


@pytest.mark.parametrize("label", F.TIMING_LABELS)
def test_rollback_recall_outputs_match_baseline_excluding_timing(
    current: dict[str, Any], golden: dict[str, Any], mode: Mode, label: str
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 关闭开关回到基线

    This entry carries a timing field that differs between two runs of the
    baseline itself, so it is compared with only the volatile keys removed,
    plus a shape check on exactly those subtrees (the rest portably on a host
    that is not the recording one: see the module doc).
    """
    got = current["outputs"][label]
    want = golden["outputs"][label]
    ok, detail = _text_matches(F.canonical(got), F.canonical(want), mode)
    assert ok, f"{label} differs from the baseline outside the volatile keys\n{detail}"
    assert F.volatile_shape(got) == F.volatile_shape(want), (
        f"{label} changed the shape of a volatile subtree\n"
        f"  got : {F.volatile_shape(got)}\n  want: {F.volatile_shape(want)}"
    )


def test_rollback_tool_lists_are_unchanged(current: dict[str, Any], golden: dict[str, Any]) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 关闭开关回到基线

    The tool lists (native and Fleet) are part of the promised byte-identical
    surface.
    """
    for label in ("native_tools", "fleet_tools"):
        got = json.loads(current["outputs"][label])
        want = json.loads(golden["outputs"][label])
        got_names = [tool["name"] for tool in got["tools"]]
        want_names = [tool["name"] for tool in want["tools"]]
        assert got_names == want_names, f"{label} tool names changed: {got_names} != {want_names}"
        assert current["outputs"][label] == golden["outputs"][label], (
            f"{label} payload differs from the baseline golden\n"
            f"{F.first_diff(current['outputs'][label], golden['outputs'][label])}"
        )


def test_rollback_index_and_memory_files_are_byte_identical(
    current: dict[str, Any], golden: dict[str, Any], mode: Mode
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 关闭开关回到基线

    Index content and memory files are compared by sha256 before and after
    the read entries run.  On a host that is not the recording one an index
    file is compared without the 4 bytes in which SQLite stamps its own
    library version (``sha256_unstamped``, plus the size); memory files and
    ``vault.yaml`` are compared by their full sha256 everywhere.
    """
    for phase in ("content_before", "content_after"):
        if mode.exact:
            got = current[phase]
            want = golden[phase]
        else:
            got = {rel: F.portable_content(entry) for rel, entry in current[phase].items()}
            want = {rel: F.portable_content(entry) for rel, entry in golden[phase].items()}
        differing = sorted(rel for rel in set(got) | set(want) if got.get(rel) != want.get(rel))
        assert not differing, (
            f"{phase}: {differing} differ from the baseline\n"
            f"  got : {json.dumps({k: got.get(k) for k in differing}, sort_keys=True)}\n"
            f"  want: {json.dumps({k: want.get(k) for k in differing}, sort_keys=True)}\n"
            f"[{mode.note}]"
        )


def test_rollback_tombstone_write_matches_baseline(
    current: dict[str, Any], golden: dict[str, Any]
) -> None:
    """Requirement: 写入口拦截墓碑内容

    Scenario: 关闭开关回到基线

    With ``write.tombstone_check: false`` the delete + rewrite of the same
    content behaves as on the baseline: the write succeeds, the content is
    searchable again and no tombstone marker appears.
    """
    got = current["tombstone"]
    want = golden["tombstone"]
    assert got["delete_rc"] == 0, f"delete exited {got['delete_rc']}"
    assert got["readd_rc"] == 0, f"re-add exited {got['readd_rc']} (baseline: {want['readd_rc']})"
    assert got["readd_mentions_id"], f"re-add output does not mention the new id: {got}"
    assert not got["tombstoned_marker_seen"], "a tombstoned marker appeared with the switch off"
    assert "rb-readd" in got["search_ids"], (
        f"rewritten content is not searchable: {got['search_ids']}"
    )
    assert got["event_kinds"] == want["event_kinds"], (
        f"event kinds changed: {got['event_kinds']} != baseline {want['event_kinds']}"
    )


def test_rollback_staged_candidate_carries_no_tombstoned_key(
    current: dict[str, Any], golden: dict[str, Any]
) -> None:
    """Requirement: 写入口拦截墓碑内容

    Scenario: 关闭开关回到基线

    A candidate staged while the switch is off SHALL NOT carry a
    ``tombstoned`` key, and its frontmatter key set is the baseline one.
    """
    got = current["tombstone"]
    want = golden["tombstone"]
    assert got["staged_call_ok"], "memory_remember did not answer with a result"
    assert got["staged_candidate_count"] >= 1, (
        "memory_remember staged no candidate, the fixture cannot measure the switch"
    )
    assert not got["staged_candidate_has_tombstoned"], (
        f"a candidate gained a tombstoned key with the switch off: {got['staged_candidate_keys']}"
    )
    assert got["staged_candidate_keys"] == want["staged_candidate_keys"], (
        f"candidate frontmatter keys changed: {got['staged_candidate_keys']} != "
        f"baseline {want['staged_candidate_keys']}"
    )


def test_rollback_marked_candidate_is_applied(
    current: dict[str, Any], golden: dict[str, Any]
) -> None:
    """Requirement: 写入口拦截墓碑内容

    Scenario: 关闭开关回到基线

    Ruling glm-6: with ``write.tombstone_check: false`` a candidate that already
    carries a real boolean ``tombstoned: true`` is applied as on the baseline --
    the switch off means ``candidate-apply`` ignores the marker.
    """
    got = current["tombstone"]
    want = golden["tombstone"]
    assert got["marked_apply_rc"] == want["marked_apply_rc"], (
        f"candidate-apply exited {got['marked_apply_rc']}, baseline {want['marked_apply_rc']}"
    )
    assert got["marked_apply_rc"] == 0, "a marked candidate was refused with the switch off"
    assert got["marked_apply_status"] == want["marked_apply_status"], (
        f"apply status {got['marked_apply_status']!r} != baseline {want['marked_apply_status']!r}"
    )
    assert got["marked_search_hits"] >= 1, (
        "the applied candidate's content is not searchable with the switch off"
    )
    assert not got["marked_marker_seen"], (
        "candidate-apply mentioned the tombstone with the switch off"
    )


def test_rollback_event_log_matches_baseline(
    current: dict[str, Any], golden: dict[str, Any]
) -> None:
    """Requirement: 写入口拦截墓碑内容

    Scenario: 关闭开关回到基线

    The event log is compared as the sequence of event kinds plus the key set
    of every ``details`` object: with the switch off the DELETE event carries no
    ``content_hash`` and no ``tombstone_override`` event appears.
    """
    got = current["tombstone"]["event_log"]
    want = golden["tombstone"]["event_log"]
    assert got == want, f"event log shape changed:\n  got : {got}\n  want: {want}"
    for row in got:
        keys = row["details_keys"] or []
        assert "content_hash" not in keys, (
            f"a {row['kind']} event carries content_hash with the switch off: {keys}"
        )
        assert row["kind"] != "tombstone_override", (
            "a tombstone_override event appeared with the switch off"
        )


def test_rollback_derived_artifacts_carry_no_privacy_keys(
    current: dict[str, Any], golden: dict[str, Any]
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 关闭开关回到基线

    Ruling glm-2: G2 is governed by the privacy switch, so with both switches
    off the lesson candidate, the experience draft and the handoff pack are the
    baseline ones -- none of them carries ``privacy`` / ``memories``.
    """
    got = current["dream"]
    want = golden["dream"]
    assert got["dream_rc"] == want["dream_rc"], (
        f"dream run exited {got['dream_rc']}, baseline {want['dream_rc']}"
    )
    assert got["lesson_files"] == want["lesson_files"], (
        f"dream staged {got['lesson_files']} lesson files, baseline {want['lesson_files']}"
    )
    assert got["lesson_new_memory_keys"] == want["lesson_new_memory_keys"], (
        f"lesson changes.new_memory keys changed: {got['lesson_new_memory_keys']} != "
        f"baseline {want['lesson_new_memory_keys']}"
    )
    assert not got["lesson_new_memory_has_privacy"], (
        f"the lesson candidate gained a privacy key: {got['lesson_new_memory_keys']}"
    )
    assert not got["lesson_frontmatter_has_privacy"], (
        f"the lesson candidate frontmatter gained a privacy key: {got['lesson_frontmatter_keys']}"
    )
    assert not got["experience_frontmatter_has_privacy"], (
        f"the experience candidate gained a privacy key: {got['experience_frontmatter_keys']}"
    )
    assert got["experience_frontmatter_keys"] == want["experience_frontmatter_keys"], (
        f"experience frontmatter keys changed: {got['experience_frontmatter_keys']} != "
        f"baseline {want['experience_frontmatter_keys']}"
    )
    # The candidate files themselves are compared byte for byte once the
    # wall-clock timestamps and uuids are replaced by placeholders.
    assert got["lesson_text"] == want["lesson_text"], (
        "the lesson candidate text differs from the baseline\n"
        + F.first_diff(got["lesson_text"], want["lesson_text"])
    )
    assert got["lesson_path"] == want["lesson_path"], (
        f"the lesson candidate path changed: {got['lesson_path']} != {want['lesson_path']}"
    )
    assert got["experience_text"] == want["experience_text"], (
        "the experience candidate text differs from the baseline\n"
        + F.first_diff(got["experience_text"], want["experience_text"])
    )
    assert got["experience_path"] == want["experience_path"], (
        f"the experience candidate path changed: {got['experience_path']} != "
        f"{want['experience_path']}"
    )

    pack = current["handoff"]
    want_pack = golden["handoff"]
    assert pack["rc"] == want_pack["rc"], f"handoff exited {pack['rc']}, baseline {want_pack['rc']}"
    assert pack["top_level_keys"] == want_pack["top_level_keys"], (
        f"handoff top-level keys changed: {pack['top_level_keys']} != "
        f"baseline {want_pack['top_level_keys']}"
    )
    assert not pack["has_privacy"], "the handoff pack gained a privacy key with the switch off"
    assert not pack["has_memories"], "the handoff pack gained a memories key with the switch off"
    assert pack["stdout"] == want_pack["stdout"], (
        "the handoff pack text differs from the baseline\n"
        + F.first_diff(pack["stdout"], want_pack["stdout"])
    )


def test_rollback_help_only_gains_the_two_documented_additions(
    current: dict[str, Any], golden: dict[str, Any]
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 关闭开关回到基线

    The only difference ``--help`` may show is the new ``memfw privacy audit``
    sub-command and the new ``candidate-apply --override-tombstone`` option:
    nothing the baseline documented may disappear, and no other option or
    sub-command may appear.
    """
    allowed = set(F.ALLOWED_HELP_ADDITIONS)
    for label in ("privacy_help", "candidate_apply_help"):
        got = current["help"][label]
        want = golden["help"][label]
        assert _words(want) and _words(want) <= _words(got), (
            f"{label} lost content the baseline documented\n"
            f"  lost: {sorted(_words(want) - _words(got))}"
        )
        got_inventory = _help_inventory(got)
        want_inventory = _help_inventory(want)
        assert want_inventory <= got_inventory, (
            f"{label} lost options, sub-commands or arguments the baseline documented: "
            f"{sorted(want_inventory - got_inventory)}"
        )
        added = got_inventory - want_inventory
        assert added <= allowed, (
            f"{label} gained options or sub-commands beyond the documented two: {sorted(added)}"
        )


@pytest.mark.parametrize("label", F.EXPORT_LABELS)
def test_rollback_export_products_match_baseline(
    current: dict[str, Any], golden: dict[str, Any], label: str
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 关闭开关回到基线

    The rollback scenario runs the minimal inputs through the in-scope read
    entries and export entries, so with both switches off the three export
    products are the baseline ones byte for byte.
    """
    got = current["exports"][label]
    want = golden["exports"][label]
    assert got == want, f"{label} differs from the baseline golden\n{F.first_diff(got, want)}"


def test_rollback_exports_keep_the_baseline_failed_open_reading(
    current: dict[str, Any], golden: dict[str, Any]
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 关闭开关回到基线

    The privacy requirement says the unified rule is what the switch turns on
    (with ``privacy.missing_default_unified`` off the behaviour SHALL be
    byte-identical to the baseline), so with both switches off the exports still
    carry the malformed row the baseline exported.  A delivery that withholds it
    with the switch off breaks the rollback promise.
    """
    got = current["export_ids"]
    want = golden["export_ids"]
    assert got == want, f"the ids an export wrote changed: {got} != baseline {want}"
    for label in ("export_okf", "export_obsidian"):
        assert "rb-empty" in got[label], (
            f"{label} no longer exports the malformed row with both switches off; "
            f"the baseline exported {want[label]}"
        )


def test_rollback_skill_draft_carries_no_privacy_key(
    current: dict[str, Any], golden: dict[str, Any]
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 关闭开关回到基线

    Ruling glm-2 names four places that must stay free of ``privacy`` /
    ``memories`` with the switch off; the dream spec fixes the skill observation
    point as the ``privacy`` key of ``_candidates/skills/<id>/SKILL.md``.
    """
    got = current["skill"]
    want = golden["skill"]
    assert got["skills_rc"] == want["skills_rc"], (
        f"dream skills exited {got['skills_rc']}, baseline {want['skills_rc']}"
    )
    assert got["draft_count"] == want["draft_count"], (
        f"dream skills staged {got['draft_count']} drafts, baseline {want['draft_count']}"
    )
    assert got["draft_count"] >= 1, (
        "the fixture staged no skill draft, so the switch cannot be measured"
    )
    assert not got["draft_has_privacy"], (
        f"the skill draft gained a privacy key with the switch off: {got['draft_frontmatter_keys']}"
    )
    assert got["draft_frontmatter_keys"] == want["draft_frontmatter_keys"], (
        f"skill draft frontmatter keys changed: {got['draft_frontmatter_keys']} != "
        f"baseline {want['draft_frontmatter_keys']}"
    )
    assert got["draft_text"] == want["draft_text"], (
        "the skill draft text differs from the baseline\n"
        + F.first_diff(got["draft_text"], want["draft_text"])
    )
    assert got["draft_path"] == want["draft_path"], (
        f"the skill draft path changed: {got['draft_path']} != {want['draft_path']}"
    )


@pytest.mark.parametrize("label", ("delete_output", "readd_output", "marked_apply_output"))
def test_rollback_write_entry_stdout_matches_baseline(
    current: dict[str, Any], golden: dict[str, Any], label: str
) -> None:
    """Requirement: 写入口拦截墓碑内容

    Scenario: 关闭开关回到基线

    The memory-write rollback scenario asks for the stdout and exit code of
    every step to be byte identical to the baseline: delete, re-add and the
    candidate apply.  An empty capture must not pass silently, so the label is
    required to carry something.
    """
    got = current["tombstone"][label]
    want = golden["tombstone"][label]
    assert got, f"{label} captured no stdout, the comparison would be vacuous"
    ok, detail = F.output_matches(got, want)
    assert ok, f"{label}: {detail}"


def test_rollback_switch_config_is_accepted_by_the_ref(tmp_path: Path) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 关闭开关回到基线

    The rollback path must be usable: with both switches written as false the
    CLI still serves reads and the Fleet layer still lists its tools.
    """
    vault = F.build_vault(tmp_path / "vault")
    stats = S.run_cli("stats", "-r", vault)
    assert stats.returncode == 0, f"stats exited {stats.returncode}: {stats.stderr[-800:]}"
    listing = S.run_cli("list", "--json", "-r", vault)
    assert listing.returncode == 0, f"list exited {listing.returncode}: {listing.stderr[-800:]}"
    with S.mcp_session(vault, fleet=True) as fleet:
        names = fleet.tool_names()
    assert "recall" in names, f"Fleet tools disappeared with the switches off: {names}"


# ---------------------------------------------------------------------------
# r8 T (2026-12-15): the samples card agy-sliceA-r8 adds to the rollback golden
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("label", F.I3_LABELS)
def test_rollback_null_privacy_spellings_read_as_on_the_baseline(
    current: dict[str, Any], golden: dict[str, Any], mode: Mode, label: str
) -> None:
    """Requirement: 开关关闭时 null 隐私值按基线处理（I3）

    Scenario: 完整 clearance 能读到自己的 null 条目

    Both switches false; three rows whose frontmatter says ``privacy: null``,
    ``privacy: ~`` and a bare ``privacy:`` (plus public / local-private /
    missing-key controls).  Read with ``MEMFW_MCP_CLEARANCE=local-private`` and
    ``public,shared,local-private`` -- and, in a vault with
    ``legacy_privacy_default: public``, with ``public,shared`` -- through
    ``memfw search``, ``memfw recall --json``, native MCP ``memory_search``
    (``fts`` and ``two_stage``) and ``memory_get``: the output is the v0.8.2
    one byte for byte (recall and two_stage with only the documented timing
    keys removed, plus a shape check on exactly those subtrees; portably on a
    host that is not the recording one, see the module doc).
    """
    got = current["i3"][label]
    want = golden["i3"][label]
    if F.i3_label_has_timing(label):
        ok, detail = _text_matches(F.canonical(got), F.canonical(want), mode)
        assert ok, f"{label} differs from the v0.8.2 golden outside the volatile keys\n{detail}"
        assert F.volatile_shape(got) == F.volatile_shape(want), (
            f"{label} changed the shape of a volatile subtree\n"
            f"  got : {F.volatile_shape(got)}\n  want: {F.volatile_shape(want)}"
        )
    else:
        ok, detail = _text_matches(got, want, mode)
        assert ok, f"{label} differs from the v0.8.2 golden\n{detail}"


@pytest.mark.parametrize("clr", ["lp", "full"])
def test_rollback_full_clearance_reads_its_own_null_rows(current: dict[str, Any], clr: str) -> None:
    """Requirement: 开关关闭时 null 隐私值按基线处理（I3）

    Scenario: 完整 clearance 能读到自己的 null 条目

    The scenario title, asserted directly (and the non-vacuity check of the
    byte comparison above): with both switches false and a clearance that
    admits ``local-private``, ``memfw search`` returns every one of the three
    null spellings -- they take the legacy default (``local-private`` when
    unset), as on the baseline.
    """
    text = current["i3"][f"i3_default_{clr}_cli_search"]
    head, _, body = text.partition("\n")
    assert head == "rc=0", f"memfw search failed: {text[:600]}"
    ids = S.result_ids(json.loads(body))
    missing = sorted(set(F.I3_RAW_ROWS) - set(ids))
    assert not missing, (
        f"clearance {clr!r}: memfw search does not return the null rows {missing}; got {ids}"
    )


@pytest.mark.parametrize("label", F.CANDIDATE_LABELS)
def test_rollback_candidate_apply_outputs_match_baseline(
    current: dict[str, Any], golden: dict[str, Any], label: str
) -> None:
    """Requirement: candidate-apply 成功预演不带出已删记忆标题（M4，随开关）

    Scenario: 成功预演的输出过滤已删标题

    The "AND 两个开关都关时 ... 与 v0.8.2 逐字节一致" half of the scenario
    (M4), plus the card's M3 sample of the rollback scenario: the
    ``related_not_found`` refusal (dry run and ``--apply``) keeps every key the
    baseline prints, ``title`` included.  Compared byte for byte after the
    wall-clock / random-id normalisation, then again as JSON.
    """
    got = current["candidate"][label]
    want = golden["candidate"][label]
    assert got, f"{label} captured no stdout, the comparison would be vacuous"
    ok, detail = F.output_matches(got, want)
    assert ok, f"{label}: {detail}"


def test_rollback_candidate_golden_carries_what_the_switch_governs(
    golden: dict[str, Any],
) -> None:
    """Requirement: candidate-apply 成功预演不带出已删记忆标题（M4，随开关）

    Scenario: 成功预演的输出过滤已删标题

    Self-consistency of the v0.8.2 golden: the baseline dry run *does* print
    the deleted memory's suggestion title, and the ``related_not_found``
    refusal *does* carry a ``title`` key -- otherwise the byte comparison above
    could not tell a delivery that filters with the switch off.
    """
    m4 = golden["candidate"]["m4_success_dry_run"]
    assert m4.startswith("rc=0\n"), f"the baseline dry run did not succeed: {m4[:300]}"
    assert F.CAND_DEAD_TITLE in m4, "the baseline dry run does not print the deleted title"
    for label in ("m3_related_not_found_dry_run", "m3_related_not_found_apply"):
        payload = json.loads(golden["candidate"][label].partition("\n")[2])
        assert payload.get("status") == "related_not_found", f"{label}: {payload}"
        assert "title" in payload, f"{label}: the baseline refusal has no title key: {payload}"


@pytest.mark.parametrize("label", ["export_projection", "export_projection_qmd1_skip"])
def test_rollback_projection_export_failures_match_baseline(
    current: dict[str, Any], golden: dict[str, Any], label: str
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 关闭开关回到基线

    The card's M2 sample: a ``--skip-privacy`` projection export writes
    ``export-failures.jsonl``; with both switches false the file is the v0.8.2
    one (after the export normalisation).  The whole product is compared by
    ``test_rollback_export_products_match_baseline``; this node makes sure the
    file is actually part of that comparison.
    """
    name = "export-failures.jsonl"
    got = {k: v for k, v in F.product_chunks(current["exports"][label]).items() if k.endswith(name)}
    want = {k: v for k, v in F.product_chunks(golden["exports"][label]).items() if k.endswith(name)}
    assert want, f"the v0.8.2 golden of {label} has no export-failures.jsonl"
    assert got == want, (
        f"{label}: export-failures.jsonl differs from the v0.8.2 golden\n"
        f"  got : {got}\n  want: {want}"
    )
