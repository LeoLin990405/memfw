"""Acceptance tests for ``memfw privacy audit --json`` (Requirement: 隐私审计命令).

Black-box suite: it drives the public ``memfw`` CLI through ``pl_support.run_cli`` and
never reads the implementation under ``src/`` or ``packages/``.  Every fixture is
synthetic and every process runs in the isolated HOME ``pl_support`` sets up.

Spec text covered here (openspec change ``fix-privacy-fail-closed-and-lineage``,
``specs/privacy/spec.md``, rewritten by the 2026-12-05 review rulings glm-9 /
mm-G15):

    ### Requirement: 隐私审计命令
    ``memfw privacy audit --json`` SHALL 只读运行（不写文件、不写事件），输出**恰为**
    ``{"entries": {"cli_search": n, "cli_recall": n, "mcp_memory_search": n,
    "mcp_memory_search_two_stage": n, "fleet_memory_search": n,
    "fleet_memory_explore": n, "fleet_recall": n}}``；七个值 SHALL 相同；计数与开关
    状态无关；畸形值计入；显式 ``public`` 不计；输出 SHALL NOT 含条目 id、标题、正文或
    路径。

The earlier revision of this file read the payload shape-neutrally because the
spec named no field.  The review round pinned the shape, so the assertions are
now exact: ``entries`` is the only top-level key, its keys are exactly the seven
counters, and every counter carries the same number.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pl_support
import yaml

# ---------------------------------------------------------------------------
# Fixture data (all synthetic)
# ---------------------------------------------------------------------------

#: Three entries without any privacy key (the entries the audit must count).
MISSING_IDS = ("audit-alpha-missing", "audit-beta-missing", "audit-gamma-missing")

#: Two explicitly public entries (visible before and after the switch).
PUBLIC_IDS = ("audit-delta-public", "audit-epsilon-public")

#: One explicitly local-private entry: it was never visible under the historic
#: open reading either, so it must not be counted.
LOCAL_PRIVATE_ID = "audit-zeta-localprivate"

#: Scenario "统计缺字段条目": 3 missing-key entries, 2 explicit public.
EXPECTED_AFFECTED = 3

#: Scenario "畸形值计入": 1 empty + 1 blank + 1 number + 1 missing key.
MALFORMED_PLAN: tuple[tuple[str, object], ...] = (
    ("audit-mal-empty", ""),
    ("audit-mal-blank", "   "),
    ("audit-mal-number", 7),
    ("audit-mal-missing", pl_support.ABSENT),
)
EXPECTED_MALFORMED_AFFECTED = 4


def _token(mid: str) -> str:
    """A distinctive, non-colliding marker for one fixture id."""
    return mid.replace("-", "")


def _write(vault: Path, mid: str, privacy: object) -> dict[str, str]:
    """Write one synthetic memory and return the strings that must never leak."""
    title = "AuditTitle" + _token(mid)
    marker = "AUDITBODYMARKER" + _token(mid)
    pl_support.write_memory(
        vault, mid, marker + " synthetic body text", privacy=privacy, title=title
    )
    return {
        "entry id": mid,
        "entry title": title,
        "body marker": marker,
        "vault relative path": "memories/" + mid + ".md",
    }


def _build_vault(
    root: Path, *, with_local_private: bool = False
) -> tuple[Path, dict[str, list[str]]]:
    """Create the synthetic vault plus the strings that must never leak.

    The index is rebuilt before the vault is handed back, so a later snapshot
    comparison measures the audit alone and not the index build.
    """
    vault = pl_support.init_vault(root / "vault")
    plan: list[tuple[str, object]] = [(mid, pl_support.ABSENT) for mid in MISSING_IDS]
    plan += [(mid, "public") for mid in PUBLIC_IDS]
    if with_local_private:
        plan.append((LOCAL_PRIVATE_ID, "local-private"))

    forbidden: dict[str, list[str]] = {
        "entry id": [],
        "entry title": [],
        "body marker": [],
        "vault relative path": [],
        "vault absolute path": [str(vault)],
    }
    for mid, privacy in plan:
        needles = _write(vault, mid, privacy)
        for kind, needle in needles.items():
            forbidden[kind].append(needle)

    pl_support.rebuild_index(vault)
    return vault, forbidden


def _build_malformed_vault(root: Path) -> tuple[Path, dict[str, list[str]]]:
    """The "畸形值计入" vault: 3 malformed, 1 missing key, 2 explicit public."""
    vault = pl_support.init_vault(root / "vault")
    forbidden: dict[str, list[str]] = {
        "entry id": [],
        "entry title": [],
        "body marker": [],
        "vault relative path": [],
        "vault absolute path": [str(vault)],
    }
    plan: list[tuple[str, object]] = list(MALFORMED_PLAN)
    plan += [(mid, "public") for mid in PUBLIC_IDS]
    for mid, privacy in plan:
        needles = _write(vault, mid, privacy)
        for kind, needle in needles.items():
            forbidden[kind].append(needle)
    pl_support.rebuild_index(vault)
    return vault, forbidden


def _switch_off(vault: Path) -> None:
    """Write ``privacy: {missing_default_unified: false}`` (nested, real boolean)."""
    path = vault / "vault.yaml"
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    privacy = cfg.get("privacy")
    if not isinstance(privacy, dict):
        privacy = {}
    privacy["missing_default_unified"] = False
    cfg["privacy"] = privacy
    path.write_text(yaml.safe_dump(cfg, sort_keys=True, allow_unicode=True), encoding="utf-8")


# ---------------------------------------------------------------------------
# Running the command
# ---------------------------------------------------------------------------


def _looks_like_usage_error(proc: subprocess.CompletedProcess[str]) -> bool:
    """True for a usage error about options/arguments, False for 'No such command'."""
    err = proc.stderr.lower()
    if "no such command" in err:
        return False
    markers = (
        "no such option",
        "unexpected extra argument",
        "got unexpected",
        "missing option",
        "missing argument",
    )
    return any(marker in err for marker in markers)


def _run_audit(vault: Path) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run ``memfw privacy audit --json`` against the synthetic vault.

    The spec pins the sub-command and ``--json`` but not how the vault is named, so
    the documented spellings are tried in order; a baseline that has no
    ``audit`` sub-command at all stops the loop immediately, so the failure stays
    an assertion about the missing command.
    """
    attempts: tuple[list[str], ...] = (
        ["privacy", "audit", "--json", "-r", str(vault)],
        ["privacy", "audit", "-r", str(vault), "--json"],
        ["privacy", "audit", "--json", "--root", str(vault)],
    )
    proc = pl_support.run_cli(*attempts[0])
    used = attempts[0]
    index = 1
    while proc.returncode != 0 and _looks_like_usage_error(proc) and index < len(attempts):
        proc = pl_support.run_cli(*attempts[index])
        used = attempts[index]
        index += 1
    if proc.returncode != 0 and _looks_like_usage_error(proc):
        proc = pl_support.run_cli(
            "privacy", "audit", "--json", env={"MEMFW_ROOT": str(vault)}
        )
        used = ["privacy", "audit", "--json", "(MEMFW_ROOT)"]
    return proc, used


def _evidence(
    argv: list[str],
    proc: subprocess.CompletedProcess[str],
    payload: Any = None,
) -> str:
    """Everything a reader needs to debug a failed assertion."""
    parts = [
        "argv: " + repr(argv),
        "rc: " + str(proc.returncode),
        "stdout: " + repr(proc.stdout[-1500:]),
        "stderr: " + repr(proc.stderr[-1500:]),
    ]
    if payload is not None:
        parts.append("payload: " + json.dumps(payload, ensure_ascii=False, default=str)[:3000])
    return "\n".join(parts)


def _strict_json(proc: subprocess.CompletedProcess[str], argv: list[str]) -> Any:
    """Parse the audit's stdout as exactly one JSON document.

    ``pl_support.cli_json`` falls back to the first line that looks like JSON,
    which would let a leading log line pass unnoticed; the spec says the output
    is **恰为** the pinned shape, so the whole stdout has to parse.
    """
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"memfw privacy audit --json must print exactly one JSON document: {exc}\n"
            + _evidence(argv, proc)
        ) from exc


def _assert_pinned_shape(payload: Any, expected: int, evidence: str) -> None:
    """The exact ``{"entries": {<seven counters>}}`` shape with equal values."""
    assert isinstance(payload, dict), f"audit output is not a JSON object\n{evidence}"
    assert sorted(payload) == ["entries"], (
        f"audit output must carry exactly the 'entries' key, got {sorted(payload)}\n{evidence}"
    )
    entries = payload["entries"]
    assert isinstance(entries, dict), f"'entries' is not an object\n{evidence}"
    assert sorted(entries) == sorted(pl_support.AUDIT_ENTRY_KEYS), (
        f"'entries' keys are {sorted(entries)}, expected exactly "
        f"{sorted(pl_support.AUDIT_ENTRY_KEYS)}\n{evidence}"
    )
    for key in pl_support.AUDIT_ENTRY_KEYS:
        value = entries[key]
        assert isinstance(value, int) and not isinstance(value, bool), (
            f"counter {key!r} is not an integer: {value!r}\n{evidence}"
        )
        assert value == expected, (
            f"counter {key!r} is {value}, expected {expected}\n{evidence}"
        )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_privacy_audit_prints_the_pinned_shape_with_three_per_entry(tmp_path):
    """Requirement: 隐私审计命令

    Scenario: 统计缺字段条目

    GIVEN 合成 vault 中 3 条缺隐私键、2 条显式 public
    WHEN memfw privacy audit --json
    THEN entries 下七个键的值都为 3
    """
    vault, _ = _build_vault(tmp_path)
    proc, argv = _run_audit(vault)
    assert proc.returncode == 0, "privacy audit must succeed\n" + _evidence(argv, proc)
    payload = _strict_json(proc, argv)
    _assert_pinned_shape(payload, EXPECTED_AFFECTED, _evidence(argv, proc, payload))


def test_privacy_audit_output_contains_no_entry_content(tmp_path):
    """Requirement: 隐私审计命令

    Scenario: 统计缺字段条目

    THEN 输出中不含任何条目的 id、标题、正文、路径: no entry id, no title, no
    body marker, no vault relative path and no vault absolute path may show up
    in stdout or stderr of the audit.
    """
    vault, forbidden = _build_vault(tmp_path)
    proc, argv = _run_audit(vault)
    assert proc.returncode == 0, "privacy audit must succeed\n" + _evidence(argv, proc)
    blob = proc.stdout + "\n" + proc.stderr
    for kind, needles in sorted(forbidden.items()):
        for needle in needles:
            assert needle not in blob, (
                f"the audit output leaks a {kind}: {needle!r}\n" + _evidence(argv, proc)
            )


def test_privacy_audit_is_read_only(tmp_path):
    """Requirement: 隐私审计命令

    Scenario: 统计缺字段条目

    ``memfw privacy audit`` SHALL 只读运行（不写文件、不写事件）: every vault file's
    sha256 is the same before and after, and no event is appended (the index is
    built before the snapshot, so the comparison measures the audit alone).
    """
    vault, _ = _build_vault(tmp_path)
    before = {
        rel: pl_support.sha256_bytes(data) for rel, data in pl_support.vault_snapshot(vault).items()
    }
    events_before = pl_support.read_events(vault)
    proc, argv = _run_audit(vault)
    assert proc.returncode == 0, "privacy audit must succeed\n" + _evidence(argv, proc)
    after = {
        rel: pl_support.sha256_bytes(data) for rel, data in pl_support.vault_snapshot(vault).items()
    }
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(rel for rel in set(before) & set(after) if before[rel] != after[rel])
    assert not (added or removed or changed), (
        f"privacy audit changed the vault (added={added}, removed={removed}, "
        f"changed={changed})\n" + _evidence(argv, proc)
    )
    assert pl_support.read_events(vault) == events_before, (
        "privacy audit appended events\n" + _evidence(argv, proc)
    )


def test_privacy_audit_does_not_count_explicit_local_private_entries(tmp_path):
    """Requirement: 隐私审计命令

    Scenario: 统计缺字段条目

    GIVEN 合成 vault 中 3 条缺隐私键、2 条显式 public，另加 1 条显式
    local-private 对照（场景 GIVEN 之外的控制行）

    The counter is "按历史失败开放读法远程可见、按统一规则远程不可见": an entry
    that is explicitly local-private was never visible under the historic open
    reading, so it must not be counted.  With one such entry added the count
    stays 3 (and must not become 4).
    """
    vault, _ = _build_vault(tmp_path, with_local_private=True)
    proc, argv = _run_audit(vault)
    assert proc.returncode == 0, "privacy audit must succeed\n" + _evidence(argv, proc)
    payload = _strict_json(proc, argv)
    _assert_pinned_shape(payload, EXPECTED_AFFECTED, _evidence(argv, proc, payload))


def test_privacy_audit_counts_malformed_values_with_and_without_the_switch(tmp_path):
    """Requirement: 隐私审计命令

    Scenario: 畸形值计入

    GIVEN 合成 vault 中 1 条空串、1 条纯空白、1 条数字隐私值，1 条缺隐私键，2 条显式 public
    WHEN 分别在开关开与 ``privacy: {missing_default_unified: false}`` 下运行
    THEN 两次输出相同，entries 下七个键的值都为 4
    """
    vault, _ = _build_malformed_vault(tmp_path)
    on_proc, on_argv = _run_audit(vault)
    assert on_proc.returncode == 0, "privacy audit must succeed\n" + _evidence(on_argv, on_proc)
    on_payload = _strict_json(on_proc, on_argv)
    _assert_pinned_shape(
        on_payload, EXPECTED_MALFORMED_AFFECTED, _evidence(on_argv, on_proc, on_payload)
    )

    _switch_off(vault)
    off_proc, off_argv = _run_audit(vault)
    assert off_proc.returncode == 0, (
        "privacy audit must succeed with the switch off\n" + _evidence(off_argv, off_proc)
    )
    off_payload = _strict_json(off_proc, off_argv)
    _assert_pinned_shape(
        off_payload, EXPECTED_MALFORMED_AFFECTED, _evidence(off_argv, off_proc, off_payload)
    )
    assert on_payload == off_payload, (
        "the audit count depends on the switch state, but the spec says it must not\n"
        f"switch on : {json.dumps(on_payload, ensure_ascii=False, sort_keys=True)}\n"
        f"switch off: {json.dumps(off_payload, ensure_ascii=False, sort_keys=True)}"
    )
