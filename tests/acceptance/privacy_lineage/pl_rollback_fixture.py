"""Fixture and collectors for the T2 rollback suite (both switches off).

Requirement: 缺失与畸形隐私值统一判定 -- Scenario: 关闭开关回到基线
Requirement: 写入口拦截墓碑内容 -- Scenario: 关闭开关回到基线

``pl_golden_baseline.py`` holds what the pinned baseline commit produced with both
switches written as ``false``.  These helpers rebuild exactly the same inputs, so
any ref can be compared against the baseline.

Inputs (ruling glm-5, "最小输入清单"): one missing-key row, one malformed row,
one vanished file, one tombstone rewrite, one dream lesson, one handoff and one
candidate carrying ``tombstoned: true``.  The derived artefacts are collected for
all four places the ruling names -- lesson, skill draft, experience draft and
handoff pack -- so each of them can be checked for a ``privacy`` / ``memories``
key.  The three in-scope export entries of the privacy spec's entry table
(``okf export``, ``project obsidian``, ``projection export``) run over the same
vault, because the rollback scenario says the minimal inputs run "经上表在范围的
读入口与导出入口".

Comparison surface (ruling glm-5): with ``--now`` and the temporary paths fixed, each
command's stdout and exit code byte for byte, minus the documented timing keys
(whose subtree shape is checked separately); ``memories/*.md``, ``vault.yaml`` and the
index files by sha256; the event log only as the sequence of event kinds plus the
key set of every ``details`` object.

Recording environment (0.8.3 cifix, 2026-12-16): two parts of that surface depend
on the host, not on the ref.  SQLite stamps its own library version into bytes
96..99 of every database file it writes (``SQLITE_VERSION_NUMBER``, file format
section 1.3), and FTS5's ``bm25()`` goes through the platform's ``log()``, so a
``score`` can differ in its last bit or two between macOS and Linux.  On the 0.8.3
release PR's CI (Linux x86_64, SQLite 3.46.1) and in a Linux aarch64 container
(SQLite 3.45.1) the index file differed from the macOS golden (SQLite 3.53.1) in
exactly those four bytes, and the scores by at most 2.5e-16 relative (1 ulp);
nothing else differed.  The golden therefore records its environment
(:func:`recording_environment`) and, per database file, a sha256 with those four
bytes zeroed (``sha256_unstamped``).  Where the run's environment is the recorded
one, everything is compared exactly as before; elsewhere the comparison is
*portable*: database files by ``sha256_unstamped`` and size, and output text byte
for byte except the digits of ``score`` values, which must agree to
:data:`SCORE_REL_TOL` (:func:`scores_match`).  ``MEMFW_PRIVACY_LINEAGE_STRICT=1``
refuses the portable comparison (exact comparison everywhere, so a host that is
not the recording one fails).

r8 T (2026-12-15, card agy-sliceA-r8 「T 验收」T1): the golden is re-recorded on
``v0.8.2`` (``4438e615``) instead of ``afb90a55``, and the minimal inputs gain the
four samples the card adds to the rollback scenario:

* I3 -- a frontmatter ``privacy: null``, ``privacy: ~`` and a bare ``privacy:`` row,
  read with ``MEMFW_MCP_CLEARANCE=local-private`` and ``public,shared,local-private``
  through ``memfw search``, ``memfw recall --json``, native MCP ``memory_search``
  (``fts`` and ``two_stage``) and ``memory_get``; and again in a vault with
  ``legacy_privacy_default: public`` read with ``public,shared``
  (:func:`run_i3_scenario`);
* M2 -- ``projection export --skip-privacy`` writes ``export-failures.jsonl`` into
  its tree, which the export product comparison already covers; the projection
  export also runs with ``MEMFW_CATALOG_ADMIT_QMD=1`` with and without
  ``--skip-privacy`` (``EXPORT_LABELS``);
* M3 -- the ``related_not_found`` refusal of ``candidate-apply`` (dry run and
  ``--apply``), whose ``title`` key the baseline prints;
* M4 -- a successful ``candidate-apply`` dry run whose ``suggestions`` name a
  deleted memory (:func:`run_candidate_scenario`).

Only the public CLI, the public stdio MCP server (native and ``--fleet-compat``) and
files the vault itself writes are used; nothing under ``src/`` or ``packages/`` is
read.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pl_support as S
import yaml

TOKEN = "plrollback7q"
TOMB_TOKEN = "pltomb7q"
DREAM_TOKEN = "pldream7q"
HANDOFF_TOKEN = "plhandoff7q"
VANISH_TOKEN = "plvanish7q"
CAND_TOKEN = "pltombcand7q"

#: One row per privacy shape the specs care about, plus the positive controls
#: that must stay visible in every read entry.
ROWS: dict[str, dict[str, Any]] = {
    "rb-missing": {},
    "rb-null": {"privacy": None},
    "rb-empty": {"privacy": ""},
    "rb-blank": {"privacy": "   "},
    "rb-number": {"privacy": 7},
    "rb-list": {"privacy": ["public"]},
    "rb-bool": {"privacy": True},
    "rb-mapping": {"privacy": {"level": "public"}},
    "rb-public": {"privacy": "public"},
    "rb-shared": {"privacy": "shared"},
    "rb-local-private": {"privacy": "local-private"},
}

#: Labels whose bytes are stable on the baseline itself.
BYTE_STABLE_LABELS: tuple[str, ...] = (
    "cli_search",
    "cli_search_remote",
    "native_tools",
    "native_search_fts",
    "fleet_tools",
    "fleet_search",
    "fleet_explore",
)

#: Labels that carry a timing field; compared after dropping only those keys.
TIMING_LABELS: tuple[str, ...] = (
    "cli_recall",
    "cli_recall_remote",
    "native_search_two_stage",
    "fleet_recall",
    "vanish_cli_search",
    "vanish_fleet_search",
    "vanish_fleet_explore",
)

#: The only keys allowed to differ between two runs.  They differ on the
#: baseline itself, so a byte comparison that includes them can never hold.
VOLATILE_KEYS = frozenset({"recall_metrics", "elapsed_ms", "total_ms", "latency_ms"})

#: The two additions the rollback promise explicitly allows in ``--help``.
ALLOWED_HELP_ADDITIONS = ("audit", "--override-tombstone")

#: The export entries the privacy spec's entry table puts in scope.  The rollback
#: scenario runs the minimal inputs "经上表在范围的读入口与导出入口", so their
#: products belong to the comparison surface.
EXPORT_LABELS: tuple[str, ...] = (
    "export_okf",
    "export_obsidian",
    "export_projection",
    "export_projection_qmd1_skip",
    "export_projection_qmd1_default",
)

#: r8 (I3): the three YAML spellings of a null privacy value, written verbatim
#: into the frontmatter (``yaml.safe_dump`` would only ever write ``null``).
I3_TOKEN = "pli3null7q"
I3_RAW_ROWS: dict[str, str] = {
    "rb-i3-null": "privacy: null",
    "rb-i3-tilde": "privacy: ~",
    "rb-i3-bare": "privacy:",
}
#: Controls of the I3 vault (an explicit level each, plus a missing key).
I3_CONTROL_ROWS: dict[str, object] = {
    "rb-i3-public": "public",
    "rb-i3-private": "local-private",
    "rb-i3-missing": S.ABSENT,
}
#: ``(vault kind, clearance label, MEMFW_MCP_CLEARANCE)`` the I3 scenario reads with.
I3_READS: tuple[tuple[str, str, str], ...] = (
    ("default", "lp", "local-private"),
    ("default", "full", "public,shared,local-private"),
    ("legacy_public", "remote", "public,shared"),
)
#: The I3 read entries; the ``*_recall`` / ``*_two_stage`` ones carry timing keys.
I3_ENTRIES: tuple[str, ...] = (
    "cli_search",
    "cli_recall",
    "native_search_fts",
    "native_search_two_stage",
    "native_memory_get",
)
I3_LABELS: tuple[str, ...] = tuple(
    f"i3_{kind}_{clr}_{entry}" for kind, clr, _ in I3_READS for entry in I3_ENTRIES
)


def i3_label_has_timing(label: str) -> bool:
    """Whether an I3 label is compared with the volatile keys removed."""
    return label.endswith("_cli_recall") or label.endswith("_two_stage")


#: Set to 1 to refuse the portable comparison: every golden comparison is then
#: exact, as on the recording host, whatever the environment.
STRICT_ENV = "MEMFW_PRIVACY_LINEAGE_STRICT"

#: Relative tolerance of a ``score`` value in the portable comparison: the two
#: values must agree in about their first 12 significant digits.  The observed
#: host drift is at most 2.5e-16 relative (one ulp of ``log()`` inside FTS5's
#: ``bm25()``; a handful of terms cannot accumulate more than ~1e-14), so 1e-12
#: leaves two orders of magnitude of headroom, while any change of the scoring
#: itself (another formula or parameter, one token more or less in a document,
#: another term frequency) moves a score by far more than 1e-12 relative.  The
#: ranking is not covered by the tolerance: ids and their order are part of the
#: text that must match byte for byte.
SCORE_REL_TOL = 1e-12

#: A ``"score": <number>`` pair, also inside a JSON string (``\"score\": ...``).
_SCORE = re.compile(r'(\\*"score\\*":\s*)(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)')

#: The magic string every SQLite database file starts with, and the header bytes in
#: which SQLite records the version of the library that last wrote the file.
_SQLITE_MAGIC = b"SQLite format 3\x00"
_SQLITE_VERSION_FIELD = (96, 100)


def recording_environment() -> dict[str, str]:
    """What the exact parts of the golden depend on besides the ref and Python.

    ``platform`` and ``machine`` (the C library's ``log()`` behind the scores),
    and the SQLite library version (the version stamp in every database file,
    and FTS5 itself).  The Python minor is the key of the golden entry already.
    The CLI under test is assumed to run on this interpreter's SQLite (the
    console scripts live in the venv of the interpreter running pytest).
    """
    return {
        "platform": sys.platform,
        "machine": platform.machine(),
        "sqlite": sqlite3.sqlite_version,
    }


def strict_mode() -> bool:
    """True when MEMFW_PRIVACY_LINEAGE_STRICT=1."""
    return os.environ.get(STRICT_ENV, "").strip() == "1"


def sqlite_unstamped(data: bytes) -> bytes:
    """A SQLite database file with its library-version stamp zeroed.

    Bytes 96..99 hold ``SQLITE_VERSION_NUMBER`` of the library that last wrote
    the file; every other byte (pages, change counter, schema cookie, the
    ``version-valid-for`` number) is kept.  Anything that is not a SQLite file
    is returned unchanged.
    """
    lo, hi = _SQLITE_VERSION_FIELD
    if len(data) >= hi and data.startswith(_SQLITE_MAGIC):
        return data[:lo] + bytes(hi - lo) + data[hi:]
    return data


def portable_content(entry: Any) -> Any:
    """A :func:`content_hashes` entry without what the SQLite library stamps.

    A database file keeps its ``sha256_unstamped`` and ``size``; any other entry
    (memory files, ``vault.yaml``) is returned whole, so it is still compared by
    its full sha256.
    """
    if isinstance(entry, dict) and "sha256_unstamped" in entry:
        return {"sha256_unstamped": entry["sha256_unstamped"], "size": entry["size"]}
    return entry


def split_scores(text: str) -> tuple[str, list[float]]:
    """``text`` with every ``score`` value replaced by ``<score>``, and the values."""
    values: list[float] = []

    def keep(match: re.Match[str]) -> str:
        values.append(float(match.group(2)))
        return match.group(1) + "<score>"

    return _SCORE.sub(keep, text), values


def scores_match(got: str, want: str) -> tuple[bool, str]:
    """The portable comparison of one output text with its golden.

    Byte for byte once every ``score`` value is replaced by a placeholder (so
    keys, ids, their order, every other value and the number and position of
    the scores all match exactly), and then each pair of scores within
    :data:`SCORE_REL_TOL` (``math.isclose``, no absolute tolerance).
    """
    got_text, got_scores = split_scores(got)
    want_text, want_scores = split_scores(want)
    if got_text != want_text:
        return False, "text outside the score values differs\n" + first_diff(got_text, want_text)
    for index, (a, b) in enumerate(zip(got_scores, want_scores, strict=True)):
        if not math.isclose(a, b, rel_tol=SCORE_REL_TOL, abs_tol=0.0):
            return False, f"score #{index} differs beyond rel {SCORE_REL_TOL}: {a!r} != {b!r}"
    return True, ""


#: r8 (M3, M4): the candidate-apply outputs the rollback golden pins.
CANDIDATE_LABELS: tuple[str, ...] = (
    "m4_success_dry_run",
    "m3_related_not_found_dry_run",
    "m3_related_not_found_apply",
)

#: The fixed clock of the skill distillation (``--now``).
SKILL_NOW = "2026-01-20T00:00:00Z"

#: Synthetic sessions that satisfy the public skill thresholds (docs/dream.md):
#: three independent sessions over two UTC days, two of them with a passing
#: check, two shell steps each.  ``(session id, January day, hour, passing)``.
SKILL_SESSIONS: tuple[tuple[str, int, int, bool], ...] = (
    ("rb-s-001", 5, 9, True),
    ("rb-s-002", 5, 21, True),
    ("rb-s-003", 6, 9, False),
)

_DREAM_ID_HASH = re.compile(r"-[0-9a-f]{8,}$")

#: Wall-clock values a candidate file carries; they differ between two runs of
#: the baseline itself, so they are replaced before a byte comparison (the key
#: set is compared separately, so a ref cannot drop the keys unnoticed).
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
#: Candidate file names carry a compact wall-clock stamp (``20261205T225430Z``).
_COMPACT_TIMESTAMP = re.compile(r"\d{8}T\d{6}Z")
#: A dream id carries a content hash that is not pinned by any spec; it is
#: replaced so the candidate path stays comparable.
_DREAM_ID = re.compile(r"dream-\d{8}T\d{6}Z-[0-9a-f]+")
#: The random ids a write entry prints (a proposal id is ``mcp-<32 hex>``); they
#: differ between two runs of the baseline itself.
_LONG_HEX = re.compile(r"[0-9a-f]{16,}")
#: Content hashes and generation ids an export prints or writes (``manifest_sha256``,
#: ``authority_content_head``, ``tree-<ts>-<8 hex>``); they move with the
#: generation stamp, so two runs of the baseline itself differ.
_EXPORT_HEX = re.compile(r"[0-9a-f]{6,}")
#: The numeric members of ``VOLATILE_KEYS`` as they appear inside a JSON
#: text: an export answers with ``"elapsed_ms": 37`` and two runs of the
#: baseline itself differ.  Only the value is replaced; the key stays in
#: the compared text, so a ref cannot drop it unnoticed.
_TIMING_KEY = re.compile(r'"(elapsed_ms|total_ms|latency_ms)":\s*-?\d+(?:\.\d+)?')
#: The OKF bundle's update log heads its entry with the UTC day the export ran
#: (``## 2026-12-05``).  ``memfw okf export`` takes no ``--now``, so the heading
#: moves at the UTC day boundary and two runs of the baseline itself differ;
#: only the date is replaced, the heading and the entry itself stay compared
#: (ruling Q24, 2026-12-06, accepts this as the timing-key reading).  Whatever
#: follows the date on that heading line stays in the compared text, so a
#: heading that grows is still a difference; a word character right after the
#: date must not stop the masking, so the pattern ends at the date itself.
_LOG_DATE = re.compile(r"^(## )\d{4}-\d{2}-\d{2}", re.M)


def normalize_volatile(text: str) -> str:
    """Replace wall-clock timestamps, uuids and dream ids with placeholders."""
    text = _DREAM_ID.sub("dream-<id>", text)
    text = _COMPACT_TIMESTAMP.sub("<ts>", text)
    return _UUID.sub("<uuid>", _TIMESTAMP.sub("<ts>", text))


def normalize_export(text: str) -> str:
    """``normalize_volatile`` plus an export's hashes, ids, timings and log day.

    An export answers with a generation stamp, the hashes of what it just
    wrote, how long it took and the UTC day it ran on, so two runs of the
    baseline itself differ; the file set, the exported bodies and every other
    byte must not.
    """
    text = _TIMING_KEY.sub(r'"\1": <ms>', normalize_volatile(text))
    text = _LOG_DATE.sub(r"\1<date>", text)
    return _EXPORT_HEX.sub("<hex>", text)


def _root_variants(root_text: str) -> tuple[str, ...]:
    """Both macOS spellings of one temporary path (``/var/...``, ``/private/var/...``)."""
    variants = {root_text}
    if root_text.startswith("/private/"):
        variants.add(root_text[len("/private") :])
    elif root_text.startswith("/var/"):
        variants.add("/private" + root_text)
    return tuple(sorted(variants, key=len, reverse=True))


def _normalize_root(text: str, root_text: str) -> tuple[str, bool]:
    """Replace every spelling of the temporary root with ``<ROOT>`` (longest first)."""
    changed = False
    for variant in _root_variants(root_text):
        if variant in text:
            text = text.replace(variant, "<ROOT>")
            changed = True
    return text, changed


def normalize_ids(text: str) -> str:
    """``normalize_volatile`` plus the random hex ids a write entry prints.

    ``memfw candidate-apply --apply`` answers with the ids it minted (a memory
    uuid and a ``mcp-<32 hex>`` proposal id), which differ between two runs of
    the baseline itself; the printed structure around them must not change.
    """
    return _LONG_HEX.sub("<hex>", normalize_volatile(text))


def write_switches(vault: Path, *, off: bool = True) -> None:
    """Write both change switches into ``vault.yaml`` as nested mappings.

    Ruling mm-G1 / glm-5: the spelling is ``privacy: {missing_default_unified: <bool>}``
    and ``write: {tombstone_check: <bool>}`` -- nested only, no flat dotted keys.
    Only a real boolean ``false`` turns a switch off; the baseline ignores unknown
    keys, so this is a no-op there.
    """
    path = Path(vault) / "vault.yaml"
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(cfg, dict):
        raise AssertionError(f"vault.yaml is not a mapping: {cfg!r}")
    value = not off
    privacy = cfg.get("privacy")
    if not isinstance(privacy, dict):
        privacy = {}
    privacy["missing_default_unified"] = value
    cfg["privacy"] = privacy
    write = cfg.get("write")
    if not isinstance(write, dict):
        write = {}
    write["tombstone_check"] = value
    cfg["write"] = write
    path.write_text(yaml.safe_dump(cfg, sort_keys=True, allow_unicode=True), encoding="utf-8")


def build_vault(root: Path) -> Path:
    """Init a vault, write the fixture rows, switch both flags off, rebuild."""
    vault = S.init_vault(Path(root))
    for mid, kwargs in ROWS.items():
        S.write_memory(vault, mid, f"{TOKEN}-{mid}\n", **kwargs)
    write_switches(vault, off=True)
    S.rebuild_index(vault)
    return vault


def collect_outputs(vault: Path) -> dict[str, str]:
    """Run every read entry the specs name and return its raw output text."""
    v = str(vault)
    remote = {"MEMFW_MCP_CLEARANCE": S.REMOTE_CLEARANCE}
    out: dict[str, str] = {}
    cases = (
        ("cli_search", ("search", TOKEN, "-r", v, "-n", "50", "--json"), None),
        ("cli_search_remote", ("search", TOKEN, "-r", v, "-n", "50", "--json"), remote),
        ("cli_recall", ("recall", TOKEN, "-r", v, "-n", "50", "--json"), None),
        ("cli_recall_remote", ("recall", TOKEN, "-r", v, "-n", "50", "--json"), remote),
    )
    for label, args, env in cases:
        proc = S.run_cli(*args, env=env)
        out[label] = f"rc={proc.returncode}\n{proc.stdout}"
    with S.mcp_session(vault, clearance=S.REMOTE_CLEARANCE) as session:
        listed = session.request("tools/list", {})["result"]
        out["native_tools"] = json.dumps(listed, sort_keys=True)
        out["native_search_fts"] = session.call_text(
            "memory_search", {"query": TOKEN, "limit": 50, "mode": "fts"}
        )
        out["native_search_two_stage"] = session.call_text(
            "memory_search", {"query": TOKEN, "limit": 50, "mode": "two_stage"}
        )
    with S.mcp_session(vault, fleet=True) as fleet:
        out["fleet_tools"] = json.dumps(fleet.request("tools/list", {})["result"], sort_keys=True)
        out["fleet_search"] = fleet.call_text(
            "memory_search", {"query": TOKEN, "limit": 50, "mode": "fts"}
        )
        out["fleet_explore"] = fleet.call_text(
            "memory_explore", {"query": TOKEN, "top": 5, "max_tokens": 2000}
        )
        out["fleet_recall"] = fleet.call_text("recall", {"query": TOKEN, "limit": 50})
    return out


def _strip(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _strip(v) for k, v in node.items() if k not in VOLATILE_KEYS}
    if isinstance(node, list):
        return [_strip(v) for v in node]
    return node


def _shape(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _shape(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_shape(v) for v in node]
    if isinstance(node, bool) or node is None:
        return node
    if isinstance(node, (int, float)):
        return "<num>"
    return node


def _split(text: str) -> tuple[str, str]:
    """CLI outputs are stored as ``rc=<n>\\n<stdout>``; MCP payloads are pure JSON."""
    if text.startswith("rc="):
        head, _, body = text.partition("\n")
        return head, body
    return "", text


def canonical(text: str) -> str:
    """The output with only the documented volatile keys removed."""
    head, body = _split(text)
    prefix = f"{head}\n" if head else ""
    return prefix + json.dumps(_strip(json.loads(body)), sort_keys=True, ensure_ascii=False)


def volatile_shape(text: str) -> str:
    """Structure of the volatile subtrees (numbers replaced), so a ref that adds
    or drops a timing key cannot pass the canonical comparison unnoticed."""
    head, body = _split(text)
    payload = json.loads(body)
    found: dict[str, Any] = {}

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in VOLATILE_KEYS:
                    found[f"{path}.{key}"] = _shape(value)
                walk(value, f"{path}.{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{path}[{index}]")

    walk(payload, "$")
    return json.dumps({"head": head, "volatile": found}, sort_keys=True, ensure_ascii=False)


def content_hashes(vault: Path, *, include_config: bool = True) -> dict[str, Any]:
    """sha256 + size of ``vault.yaml``, every memory file and every index file.

    An index file also carries ``sha256_unstamped``: the sha256 of its bytes with
    the SQLite library-version stamp zeroed (:func:`sqlite_unstamped`).
    """
    snapshot = S.vault_snapshot(vault)
    out: dict[str, Any] = {}
    for rel, data in sorted(snapshot.items()):
        if rel == "vault.yaml":
            if include_config:
                out[rel] = {"sha256": S.sha256_bytes(data), "size": len(data)}
            continue
        if rel.endswith(".sqlite3"):
            out[rel] = {
                "sha256": S.sha256_bytes(data),
                "sha256_unstamped": S.sha256_bytes(sqlite_unstamped(data)),
                "size": len(data),
            }
        elif rel.startswith("memories/"):
            out[rel] = {"sha256": S.sha256_bytes(data), "size": len(data)}
    return out


def event_log(vault: Path) -> list[dict[str, Any]]:
    """Event kinds plus the key set of every ``details`` object (no values)."""
    rows: list[dict[str, Any]] = []
    for event in S.read_events(vault):
        details = event.get("details")
        rows.append(
            {
                "kind": event.get("kind"),
                "details_keys": sorted(details) if isinstance(details, dict) else None,
            }
        )
    return rows


def _candidate_frontmatter(path: Path) -> dict[str, Any]:
    return S.parse_frontmatter(path)


def run_tombstone_scenario(root: Path) -> dict[str, Any]:
    """Delete, rewrite, re-stage and hand-mark, with both switches off.

    Requirement: 写入口拦截墓碑内容 -- Scenario: 关闭开关回到基线: the behaviour
    must be the baseline one -- every write succeeds, no candidate carries a
    ``tombstoned`` key of its own, the DELETE event has no ``content_hash`` and no
    ``tombstone_override`` event appears.
    """
    vault = S.init_vault(Path(root))
    S.write_memory(vault, "rb-target", f"{TOMB_TOKEN}-rb-target\n", privacy="public")
    S.rebuild_index(vault)
    write_switches(vault, off=True)
    delete = S.run_cli("delete", "rb-target", "-r", vault, "--apply")
    readd = S.run_cli(
        "add",
        "--id",
        "rb-readd",
        "--title",
        "rb-target",
        "--body",
        f"{TOMB_TOKEN}-rb-target",
        "-r",
        vault,
        "--apply",
    )
    S.rebuild_index(vault)
    search = S.run_cli("search", TOMB_TOKEN, "-r", vault, "-n", "50", "--json")
    ids = S.result_ids(S.cli_json(search)) if search.returncode == 0 else []
    combined = S.strip_ansi(readd.stdout + readd.stderr)

    # A candidate for the same body, staged while the switch is off: it must not
    # gain a ``tombstoned`` key.
    with S.mcp_session(vault) as session:
        staged = session.call(
            "memory_remember",
            {"content": f"{TOMB_TOKEN}-rb-target", "title": "rb staged"},
        )
    staged_files = [p for p in S.candidate_files(vault) if "remember" in str(p)]
    staged_keys: list[str] = []
    staged_has_tombstoned = False
    if staged_files:
        fm = _candidate_frontmatter(staged_files[0])
        staged_keys = sorted(fm)
        staged_has_tombstoned = "tombstoned" in fm or (
            isinstance(fm.get("metadata"), dict) and "tombstoned" in fm["metadata"]
        )

    # A hand-marked candidate (real boolean ``tombstoned: true``) must be applied.
    with S.mcp_session(vault) as session:
        session.call(
            "memory_remember",
            {"content": f"{CAND_TOKEN} body", "title": "rb marked"},
        )
    marked_files = [
        p for p in S.candidate_files(vault) if CAND_TOKEN in p.read_text(errors="replace")
    ]
    marked_apply_rc = None
    marked_apply_status = None
    marked_search_hits = 0
    marked_marker_seen = False
    marked_apply_output = ""
    if marked_files:
        marked = marked_files[0]
        text = marked.read_text(encoding="utf-8")
        _, _, rest = text.partition("---\n")
        block, _, body_text = rest.partition("\n---\n")
        fm = yaml.safe_load(block)
        fm["tombstoned"] = True
        marked.write_text(
            "---\n" + yaml.safe_dump(fm, sort_keys=False, allow_unicode=True) + "---\n" + body_text,
            encoding="utf-8",
        )
        applied = S.run_cli("candidate-apply", marked, "-r", vault, "--apply")
        marked_apply_rc = applied.returncode
        marked_apply_output = f"rc={applied.returncode}\n{applied.stdout}"
        marked_marker_seen = "tombstoned" in S.strip_ansi(applied.stdout + applied.stderr)
        if applied.returncode == 0 and applied.stdout.strip():
            try:
                marked_apply_status = json.loads(applied.stdout).get("status")
            except json.JSONDecodeError:
                marked_apply_status = None
        S.rebuild_index(vault)
        hits = S.run_cli("search", CAND_TOKEN, "-r", vault, "-n", "50", "--json")
        if hits.returncode == 0:
            marked_search_hits = len(S.result_ids(S.cli_json(hits)))

    return {
        "delete_output": f"rc={delete.returncode}\n{delete.stdout}",
        "readd_output": f"rc={readd.returncode}\n{readd.stdout}",
        "marked_apply_output": marked_apply_output,
        "delete_rc": delete.returncode,
        "readd_rc": readd.returncode,
        "readd_mentions_id": "rb-readd" in combined,
        "tombstoned_marker_seen": "tombstoned" in combined,
        "search_ids": sorted(ids),
        "event_kinds": [event.get("kind") for event in S.read_events(vault)],
        "event_log": event_log(vault),
        "staged_candidate_count": len(staged_files),
        "staged_candidate_keys": staged_keys,
        "staged_candidate_has_tombstoned": staged_has_tombstoned,
        "staged_call_ok": "result" in staged,
        "marked_apply_rc": marked_apply_rc,
        "marked_apply_status": marked_apply_status,
        "marked_marker_seen": marked_marker_seen,
        "marked_search_hits": marked_search_hits,
    }


def run_dream_scenario(root: Path) -> dict[str, Any]:
    """One dream lesson, one skill draft and one experience draft, switches off."""
    vault = S.init_vault(Path(root))
    S.write_memory(
        vault,
        "rb-ev1",
        f"{DREAM_TOKEN} event one body\n",
        privacy="local-private",
        extra={"type": "event", "evidence": ["conv:rb-sess-a"]},
    )
    S.write_memory(
        vault,
        "rb-ev2",
        f"{DREAM_TOKEN} event two body\n",
        privacy="local-private",
        extra={"type": "event", "evidence": ["conv:rb-sess-b"]},
    )
    S.rebuild_index(vault)
    write_switches(vault, off=True)
    dream = S.run_cli(
        "dream", "run", "-r", vault, "--now", "2026-02-01T00:00:00Z", "--min-events", "2"
    )
    lesson_keys: list[str] = []
    lesson_frontmatter_keys: list[str] = []
    lesson_has_privacy = False
    frontmatter_has_privacy = False
    lesson_text = ""
    lesson_path = ""
    lesson_files = [
        p
        for p in S.candidate_files(vault)
        if p.suffix == ".md" and "dream" in str(p) and p.name != "report.json"
    ]
    for path in lesson_files:
        lesson_text = normalize_volatile(path.read_text(encoding="utf-8"))
        lesson_path = normalize_volatile(str(path.relative_to(vault)))
        data = S.parse_frontmatter(path)
        lesson_frontmatter_keys = sorted(data)
        frontmatter_has_privacy = "privacy" in data
        candidates = data.get("candidates")
        if isinstance(candidates, list):
            for candidate in candidates:
                if isinstance(candidate, dict):
                    changes = candidate.get("changes")
                    new_memory = changes.get("new_memory") if isinstance(changes, dict) else None
                    if isinstance(new_memory, dict):
                        lesson_keys = sorted(new_memory)
                        lesson_has_privacy = "privacy" in new_memory
    staged = ""
    if dream.returncode == 0 and dream.stdout.strip():
        try:
            staged = _DREAM_ID_HASH.sub("-<hash>", str(json.loads(dream.stdout).get("staged", "")))
        except json.JSONDecodeError:
            staged = ""

    # An experience draft over the same vault: its candidate frontmatter must not
    # gain a ``privacy`` key either.
    draft_input = root.parent / f"{root.name}-experience.json"
    draft_input.write_text(
        json.dumps(
            {
                "task": "Release the synthetic service after a passing test run",
                "conditions": ["The test suite passes"],
                "actions": ["Run the test suite", "Push the release branch"],
                "review": {
                    "reviewer": "synthetic-reviewer",
                    "scope_reviewed": ["The test run", "The release branch"],
                    "not_reviewed": ["Production rollout"],
                    "verdict": "accepted",
                },
                "version": 1,
                "evidence": ["mem:rb-ev1", "mem:rb-ev2"],
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    experience = S.run_cli("experience", "draft", "--from", draft_input, "--root", vault, "--apply")
    experience_keys: list[str] = []
    experience_has_privacy = False
    experience_text = ""
    experience_path = ""
    for path in S.candidate_files(vault):
        if path.suffix != ".md" or "experience" not in str(path):
            continue
        experience_text = normalize_volatile(path.read_text(encoding="utf-8"))
        experience_path = normalize_volatile(str(path.relative_to(vault)))
        data = S.parse_frontmatter(path)
        experience_keys = sorted(data)
        experience_has_privacy = "privacy" in data

    return {
        "dream_rc": dream.returncode,
        "staged": staged,
        "lesson_files": len(lesson_files),
        "lesson_new_memory_keys": lesson_keys,
        "lesson_frontmatter_keys": lesson_frontmatter_keys,
        "lesson_new_memory_has_privacy": lesson_has_privacy,
        "lesson_frontmatter_has_privacy": frontmatter_has_privacy,
        "lesson_text": lesson_text,
        "lesson_path": lesson_path,
        "experience_rc": experience.returncode,
        "experience_frontmatter_keys": experience_keys,
        "experience_frontmatter_has_privacy": experience_has_privacy,
        "experience_text": experience_text,
        "experience_path": experience_path,
        "content": content_hashes(vault),
    }


def run_handoff_scenario(root: Path) -> dict[str, Any]:
    """One handoff pack over a stored synthetic session, switches off."""
    vault = S.init_vault(Path(root))
    S.write_memory(vault, "rb-h-pub", f"{HANDOFF_TOKEN}public public body\n", privacy="public")
    S.write_memory(
        vault, "rb-h-prv", f"{HANDOFF_TOKEN}private private body\n", privacy="local-private"
    )
    S.rebuild_index(vault)
    write_switches(vault, off=True)
    store = Path(root).parent / f"{Path(root).name}-store" / "conversations.sqlite"
    store.parent.mkdir(parents=True, exist_ok=True)
    cfg_path = vault / "vault.yaml"
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    cfg["conversation_share"] = {"enabled": True}
    cfg["conversation_store"] = {"path": str(store)}
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=True, allow_unicode=True), encoding="utf-8")

    session = "pl-rb-handoff"
    croot = Path(root).parent / f"{Path(root).name}-claude"
    target = croot / "projects" / "demo"
    target.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "sessionId": session,
            "uuid": "u1",
            "parentUuid": None,
            "timestamp": "2026-01-01T00:00:00Z",
            "type": "user",
            "message": {"role": "user", "content": "continue the rollback check"},
        },
        {
            "sessionId": session,
            "uuid": "u2",
            "parentUuid": "u1",
            "timestamp": "2026-01-01T00:00:05Z",
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "sources are mem:rb-h-pub and mem:rb-h-prv"}],
            },
        },
    ]
    (target / f"{session}.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )
    index = S.run_cli("history", "index", "-r", vault, "--source", f"synthetic={croot}")
    ingest = S.run_cli("history", "ingest", "claude", "-r", vault, "--db", store, "--path", croot)
    pack = S.run_cli(
        "handoff",
        "claude",
        session,
        "--format",
        "json",
        "--no-git",
        "--no-save",
        "-r",
        vault,
        "--store",
        store,
        env={"MEMFW_MCP_CLEARANCE": S.REMOTE_CLEARANCE},
    )
    top_level_keys: list[str] = []
    has_privacy = False
    has_memories = False
    if pack.returncode == 0 and pack.stdout.strip():
        payload = json.loads(pack.stdout)
        top_level_keys = sorted(payload)
        has_privacy = "privacy" in payload
        has_memories = "memories" in payload
    return {
        "history_index_rc": index.returncode,
        "ingest_rc": ingest.returncode,
        "rc": pack.returncode,
        "stdout": pack.stdout,
        "top_level_keys": top_level_keys,
        "has_privacy": has_privacy,
        "has_memories": has_memories,
        "content": content_hashes(vault, include_config=False),
    }


def run_vanish_scenario(root: Path) -> dict[str, str]:
    """One indexed memory whose file disappears; read entries must match baseline."""
    vault = S.init_vault(Path(root))
    S.write_memory(vault, "rb-vanish", f"{VANISH_TOKEN} vanished body\n", privacy="public")
    S.write_memory(vault, "rb-stay", f"{VANISH_TOKEN} staying body\n", privacy="public")
    S.rebuild_index(vault)
    write_switches(vault, off=True)
    S.unlink_memory(vault, "rb-vanish")
    out: dict[str, str] = {}
    proc = S.run_cli("search", VANISH_TOKEN, "-r", vault, "-n", "50", "--json")
    out["vanish_cli_search"] = f"rc={proc.returncode}\n{proc.stdout}"
    with S.mcp_session(vault, fleet=True) as fleet:
        out["vanish_fleet_search"] = fleet.call_text(
            "memory_search", {"query": VANISH_TOKEN, "limit": 50, "mode": "fts"}
        )
        out["vanish_fleet_explore"] = fleet.call_text(
            "memory_explore", {"query": VANISH_TOKEN, "top": 5, "max_tokens": 2000}
        )
    return out


#: ANSI escape sequences: a ``--help`` panel may carry styling when the caller's
#: environment makes rich believe it writes to a terminal.
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def collect_help() -> dict[str, str]:
    """``--help`` of the two commands the rollback promise allows to grow.

    The panel width must not depend on the caller's environment.  rich answers
    80x25 for a *dumb* terminal it believes to be a terminal (``TERM=dumb`` plus
    an inherited ``FORCE_COLOR``), which silently re-wraps a panel and makes rich
    truncate words with an ellipsis; that turned this comparison red on a
    delivery that added nothing but the two documented entries.  The width is
    therefore pinned with a non-dumb ``TERM`` and an explicit ``COLUMNS``, and
    every inherited knob that would override that pin is dropped: ``FORCE_COLOR``
    and ``TTY_COMPATIBLE`` (both make rich believe it writes to a terminal),
    ``TERMINAL_WIDTH`` (typer passes it to rich as an explicit width, which wins
    over ``COLUMNS``) and ``LINES``.  Any styling that still shows up is stripped
    before the text is stored.
    """
    env = {"COLUMNS": "200", "TERM": "xterm-256color", "NO_COLOR": "1"}
    drop = ("FORCE_COLOR", "LINES", "TERMINAL_WIDTH", "TTY_COMPATIBLE")
    privacy = S.run_cli("privacy", "--help", env=env, drop=drop)
    apply = S.run_cli("candidate-apply", "--help", env=env, drop=drop)
    return {
        "privacy_help": f"rc={privacy.returncode}\n{_ANSI.sub('', privacy.stdout)}",
        "candidate_apply_help": f"rc={apply.returncode}\n{_ANSI.sub('', apply.stdout)}",
    }


def body_marker(mid: str) -> str:
    """The marker string ``write_memory`` put into one fixture row's body."""
    return f"{TOKEN}-{mid}"


def build_lifecycle_source(vault: Path, path: Path) -> Path:
    """The memory meta index ``memfw projection export --lifecycle-source`` reads."""
    items: list[dict[str, Any]] = []
    for mid, kwargs in ROWS.items():
        item: dict[str, Any] = {"path": f"memories/{mid}.md", "lifecycle": "active"}
        if "privacy" in kwargs:
            item["privacy"] = kwargs["privacy"]
        items.append(item)
    path.write_text(
        json.dumps(
            {
                "generated_at": "2026-01-01T00:00:00Z",
                "root": str(vault),
                "stats": {},
                "items": items,
            },
            ensure_ascii=False,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return path


def product_text(root: Path) -> str:
    """Every file under an export directory: normalised path plus normalised text.

    The path is normalised as well: a projection tree directory is named
    ``tree-<generation stamp>-<generation id>``, which moves with the run.
    """
    if not root.exists():
        return ""
    chunks: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        text = path.read_bytes().decode("utf-8", errors="replace")
        chunks.append(f"== {normalize_export(rel)}\n{normalize_export(text)}")
    return "\n".join(chunks)


def collect_exports(vault: Path, root: Path) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Run the three in-scope export entries; return their products and the ids in them."""
    v = str(vault)
    base = Path(root).parent
    stem = Path(root).name
    lifecycle = build_lifecycle_source(vault, base / f"{stem}-lifecycle.json")
    okf_out = base / f"{stem}-export-okf"
    obsidian_out = base / f"{stem}-export-obsidian"
    projection_out = base / f"{stem}-export-projection"
    qmd1_skip_out = base / f"{stem}-export-projection-qmd1-skip"
    qmd1_default_out = base / f"{stem}-export-projection-qmd1-default"
    qmd1 = {"MEMFW_CATALOG_ADMIT_QMD": "1"}
    plans = (
        (
            "export_okf",
            ("okf", "export", str(okf_out), "-r", v, "--clearance", S.REMOTE_CLEARANCE),
            okf_out,
            None,
        ),
        (
            "export_obsidian",
            (
                "project",
                "obsidian",
                "--out",
                str(obsidian_out),
                "-r",
                v,
                "--clearance",
                S.REMOTE_CLEARANCE,
            ),
            obsidian_out,
            None,
        ),
        (
            "export_projection",
            (
                "projection",
                "export",
                "-r",
                v,
                "--out",
                str(projection_out),
                "--lifecycle-source",
                str(lifecycle),
                "--skip-privacy",
                "local-private",
            ),
            projection_out,
            None,
        ),
        (
            "export_projection_qmd1_skip",
            (
                "projection",
                "export",
                "-r",
                v,
                "--out",
                str(qmd1_skip_out),
                "--lifecycle-source",
                str(lifecycle),
                "--skip-privacy",
                "local-private",
            ),
            qmd1_skip_out,
            qmd1,
        ),
        (
            "export_projection_qmd1_default",
            (
                "projection",
                "export",
                "-r",
                v,
                "--out",
                str(qmd1_default_out),
                "--lifecycle-source",
                str(lifecycle),
            ),
            qmd1_default_out,
            qmd1,
        ),
    )
    texts: dict[str, str] = {}
    ids: dict[str, list[str]] = {}
    for label, args, out_dir, env in plans:
        proc = S.run_cli(*args, env=env)
        blob = product_text(out_dir)
        texts[label] = (
            f"rc={proc.returncode}\n{normalize_export(proc.stdout)}\n--- products ---\n{blob}"
        )
        ids[label] = sorted(mid for mid in ROWS if body_marker(mid) in blob)
    return texts, ids


def _skill_session_jsonl(session_id: str, day: int, hour: int, passing_check: bool) -> str:
    """One synthetic Claude-Code style session (two shell steps, one check)."""
    lines: list[str] = []

    def add(uuid: str, minute: int, role: str, content: Any) -> None:
        stamp = f"2026-01-{day:02d}T{hour:02d}:{minute:02d}:00Z"
        lines.append(
            json.dumps(
                {
                    "sessionId": session_id,
                    "uuid": uuid,
                    "parentUuid": None,
                    "timestamp": stamp,
                    "type": role,
                    "message": {"role": role, "content": content},
                }
            )
        )

    add("u1", 0, "user", "Please run the project test suite and push the release branch")
    add(
        "u2",
        5,
        "assistant",
        [
            {"type": "text", "text": "Running the tests first."},
            {
                "type": "tool_use",
                "id": "t1",
                "name": "Bash",
                "input": {"command": "uv run pytest -q", "description": "Run the test suite"},
            },
        ],
    )
    result = "12 passed in 3.2s"
    if passing_check:
        result += "\ntests pass"
    add("u3", 20, "user", [{"type": "tool_result", "tool_use_id": "t1", "content": result}])
    add(
        "u4",
        60,
        "assistant",
        [
            {
                "type": "tool_use",
                "id": "t2",
                "name": "Bash",
                "input": {
                    "command": "git push origin main",
                    "description": "Push the release branch",
                },
            }
        ],
    )
    add(
        "u5",
        90,
        "user",
        [{"type": "tool_result", "tool_use_id": "t2", "content": "commit created\nTo main branch"}],
    )
    return "\n".join(lines) + "\n"


def _stable_id(text: str) -> str:
    """Replace content-hash-like runs so a candidate id stays comparable."""
    return re.sub(r"[0-9a-f]{6,}", "<hex>", normalize_volatile(text))


def run_skill_scenario(root: Path) -> dict[str, Any]:
    """One skill draft over synthetic transcripts, both switches off.

    Ruling glm-2 names four places that must stay free of ``privacy`` /
    ``memories`` with the switch off; the dream spec fixes the skill observation
    point as the ``privacy`` key of ``_candidates/skills/<id>/SKILL.md``.
    """
    root = Path(root)
    vault = S.init_vault(root)
    transcripts = root.parent / f"{root.name}-transcripts"
    transcripts.mkdir(parents=True, exist_ok=True)
    for session_id, day, hour, passing in SKILL_SESSIONS:
        (transcripts / f"{session_id}.jsonl").write_text(
            _skill_session_jsonl(session_id, day, hour, passing), encoding="utf-8"
        )
    cfg_path = vault / "vault.yaml"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8")
        + "\nhistory_sources:\n  - name: synthetic\n    path: "
        + str(transcripts)
        + "\n",
        encoding="utf-8",
    )
    index = S.run_cli("history", "index", "-r", vault)
    write_switches(vault, off=True)
    skills = S.run_cli("dream", "skills", "-r", vault, "--now", SKILL_NOW, "--min-sessions", "3")
    skills_root = vault / "_candidates" / "skills"
    drafts = sorted(skills_root.glob("*/SKILL.md")) if skills_root.exists() else []
    keys: list[str] = []
    has_privacy = False
    text = ""
    rel = ""
    if drafts:
        data = S.parse_frontmatter(drafts[0])
        keys = sorted(data)
        has_privacy = "privacy" in data
        text = _stable_id(drafts[0].read_text(encoding="utf-8"))
        rel = _stable_id(drafts[0].relative_to(vault).as_posix())
    return {
        "history_index_rc": index.returncode,
        "skills_rc": skills.returncode,
        "draft_count": len(drafts),
        "draft_frontmatter_keys": keys,
        "draft_has_privacy": has_privacy,
        "draft_text": text,
        "draft_path": rel,
    }


def _write_raw_privacy_row(vault: Path, mid: str, raw_line: str) -> None:
    """One memory whose frontmatter carries ``raw_line`` verbatim (I3 spellings)."""
    head = S.frontmatter(mid, title=f"pl-i3-title-{mid}")
    closing = "---\n\n"
    if not head.endswith(closing):  # pragma: no cover - defensive
        raise AssertionError(f"unexpected frontmatter layout: {head[-40:]!r}")
    text = head[: -len(closing)] + raw_line + "\n" + closing + f"{I3_TOKEN}-{mid}\n"
    memories = Path(vault) / "memories"
    memories.mkdir(parents=True, exist_ok=True)
    (memories / f"{mid}.md").write_text(text, encoding="utf-8")
    parsed = S.parse_frontmatter(memories / f"{mid}.md")
    if "privacy" not in parsed or parsed["privacy"] is not None:
        raise AssertionError(f"{raw_line!r} did not load as a YAML null privacy key: {parsed!r}")


def _build_i3_vault(root: Path, *, legacy_public: bool) -> Path:
    vault = S.init_vault(Path(root))
    for mid, raw_line in I3_RAW_ROWS.items():
        _write_raw_privacy_row(vault, mid, raw_line)
    for mid, level in I3_CONTROL_ROWS.items():
        S.write_memory(vault, mid, f"{I3_TOKEN}-{mid}\n", privacy=level, title=f"pl-i3-title-{mid}")
    if legacy_public:
        S.cli_ok("privacy", "legacy-default", "public", "--root", vault)
    write_switches(vault, off=True)
    S.rebuild_index(vault)
    return vault


def _mcp_result_text(response: dict[str, Any]) -> str:
    """A ``tools/call`` answer without its JSON-RPC id (result or error kept)."""
    kept = {key: response[key] for key in ("result", "error") if key in response}
    return json.dumps(kept, sort_keys=True, ensure_ascii=False)


def run_i3_scenario(root: Path) -> dict[str, str]:
    """I3: YAML-null spellings with both switches off, read as on the baseline.

    Card agy-sliceA-r8, Requirement「开关关闭时 null 隐私值按基线处理（I3）」--
    Scenario「完整 clearance 能读到自己的 null 条目」.  The outputs are compared
    with the v0.8.2 golden (byte for byte, timing keys removed where present).
    """
    root = Path(root)
    vaults = {
        "default": _build_i3_vault(root.parent / f"{root.name}-i3", legacy_public=False),
        "legacy_public": _build_i3_vault(
            root.parent / f"{root.name}-i3-legacy", legacy_public=True
        ),
    }
    ids = (*I3_RAW_ROWS, *I3_CONTROL_ROWS)
    out: dict[str, str] = {}
    for kind, clr, clearance in I3_READS:
        vault = vaults[kind]
        v = str(vault)
        env = {"MEMFW_MCP_CLEARANCE": clearance}
        prefix = f"i3_{kind}_{clr}"
        proc = S.run_cli("search", I3_TOKEN, "-r", v, "-n", "50", "--json", env=env)
        out[f"{prefix}_cli_search"] = f"rc={proc.returncode}\n{proc.stdout}"
        proc = S.run_cli("recall", I3_TOKEN, "-r", v, "-n", "50", "--json", env=env)
        out[f"{prefix}_cli_recall"] = f"rc={proc.returncode}\n{proc.stdout}"
        with S.mcp_session(vault, clearance=clearance) as session:
            out[f"{prefix}_native_search_fts"] = session.call_text(
                "memory_search", {"query": I3_TOKEN, "limit": 50, "mode": "fts"}
            )
            out[f"{prefix}_native_search_two_stage"] = session.call_text(
                "memory_search", {"query": I3_TOKEN, "limit": 50, "mode": "two_stage"}
            )
            gets = {
                mid: _mcp_result_text(session.call("memory_get", {"memory_id": mid})) for mid in ids
            }
        out[f"{prefix}_native_memory_get"] = json.dumps(gets, sort_keys=True, ensure_ascii=False)
    return out


def stage_remember_candidate(
    vault: Path, name: str, body: str, *, related: list[str], suggestions: list[tuple[str, str]]
) -> Path:
    """A ``_candidates/remember`` file of the shape ``memory_remember`` stages."""
    path = Path(vault) / "_candidates" / "remember" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        f"title: pl-rb-candidate-{name}",
        f"proposal_id: prop-rb-{name}",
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


#: Titles of the two memories the M3/M4 candidates suggest (unique markers).
CAND_DEAD_TITLE = "pl-rb-deleted-suggested-title"
CAND_LIVE_TITLE = "pl-rb-live-suggested-title"


def run_candidate_scenario(root: Path) -> dict[str, str]:
    """M3 and M4 with both switches off: candidate-apply prints the baseline bytes.

    Two candidates are staged while both suggested memories exist; one of the
    memories is then deleted.  ``ok`` has no ``related`` entry, so its dry run
    succeeds (M4); ``rel`` names a memory that does not exist, so it is refused
    with ``related_not_found`` (M3, dry run and ``--apply``).  Construction after
    the audit repro the card names (``tombstone/repro/D/r4x.py``), on synthetic
    data only.
    """
    vault = S.init_vault(Path(root).parent / f"{Path(root).name}-candidate")
    write_switches(vault, off=True)
    v = str(vault)
    S.cli_ok(
        "add",
        "--id",
        "rb-cand-dead",
        "--title",
        CAND_DEAD_TITLE,
        "--body",
        f"{CAND_TOKEN} body of the suggested memory that is deleted",
        "-r",
        v,
        "--apply",
    )
    S.cli_ok(
        "add",
        "--id",
        "rb-cand-live",
        "--title",
        CAND_LIVE_TITLE,
        "--body",
        f"{CAND_TOKEN} body of the suggested memory that stays",
        "-r",
        v,
        "--apply",
    )
    suggestions = [("rb-cand-dead", CAND_DEAD_TITLE), ("rb-cand-live", CAND_LIVE_TITLE)]
    ok = stage_remember_candidate(
        vault,
        "ok",
        f"{CAND_TOKEN} an unrelated note about kites",
        related=[],
        suggestions=suggestions,
    )
    rel = stage_remember_candidate(
        vault,
        "rel",
        f"{CAND_TOKEN} an unrelated note about tides",
        related=["00000000-0000-0000-0000-00000000dead"],
        suggestions=suggestions,
    )
    S.cli_ok("delete", "rb-cand-dead", "-r", v, "--apply")
    out: dict[str, str] = {}
    for label, args in (
        ("m4_success_dry_run", ("candidate-apply", ok, "-r", v)),
        ("m3_related_not_found_dry_run", ("candidate-apply", rel, "-r", v)),
        ("m3_related_not_found_apply", ("candidate-apply", rel, "-r", v, "--apply")),
    ):
        proc = S.run_cli(*args)
        out[label] = f"rc={proc.returncode}\n{proc.stdout}"
    return out


def product_chunks(text: str) -> dict[str, str]:
    """``== <path>`` sections of a stored export product, keyed by normalised path."""
    _, _, blob = text.partition("--- products ---\n")
    chunks: dict[str, str] = {}
    for part in re.split(r"(?m)^== ", blob):
        if not part:
            continue
        rel, _, body = part.partition("\n")
        chunks[rel] = body
    return chunks


def output_matches(got: str, want: str) -> tuple[bool, str]:
    """Compare two ``rc=<n>\n<stdout>`` blobs the way the rollback promise asks.

    Byte for byte after the wall-clock normalisation, and -- when the body is
    JSON -- again with only the documented volatile keys removed plus a shape
    check on exactly those subtrees.
    """
    got_n = normalize_ids(got)
    want_n = normalize_ids(want)
    if got_n != want_n:
        return False, "stdout differs from the baseline\n" + first_diff(got_n, want_n)
    try:
        got_c = canonical(got_n)
        want_c = canonical(want_n)
    except (json.JSONDecodeError, ValueError):
        return True, ""
    if got_c != want_c:
        return False, "stdout differs outside the volatile keys\n" + first_diff(got_c, want_c)
    if volatile_shape(got_n) != volatile_shape(want_n):
        return (
            False,
            "the shape of a volatile subtree changed\n"
            f"  got : {volatile_shape(got_n)}\n  want: {volatile_shape(want_n)}",
        )
    return True, ""


def first_diff(got: str, want: str, window: int = 120) -> str:
    """A short, printable description of the first differing byte."""
    limit = min(len(got), len(want))
    index = next((i for i in range(limit) if got[i] != want[i]), limit)
    lo = max(0, index - window)
    return (
        f"len got={len(got)} want={len(want)}; first diff at {index}\n"
        f"  got : {got[lo : index + window]!r}\n"
        f"  want: {want[lo : index + window]!r}"
    )


def snapshot_all(root: Path) -> dict[str, Any]:
    """Everything the rollback tests compare, collected from fresh vaults."""
    root = Path(root)
    vault = build_vault(root)
    before = content_hashes(vault)
    outputs = collect_outputs(vault)
    after = content_hashes(vault)
    outputs.update(run_vanish_scenario(root.parent / f"{root.name}-vanish"))
    exports, export_ids = collect_exports(vault, root)
    help_texts = collect_help()
    tombstone = run_tombstone_scenario(root.parent / f"{root.name}-tombstone")
    dream = run_dream_scenario(root.parent / f"{root.name}-dream")
    skill = run_skill_scenario(root.parent / f"{root.name}-skill")
    handoff = run_handoff_scenario(root.parent / f"{root.name}-handoff")
    i3 = run_i3_scenario(root)
    candidate = run_candidate_scenario(root)

    normalized: list[str] = []
    root_text = str(root)
    for label, text in list(outputs.items()):
        new_text, changed = _normalize_root(text, root_text)
        if changed:
            outputs[label] = new_text
            normalized.append(label)
    for label, text in list(exports.items()):
        new_text, changed = _normalize_root(text, root_text)
        if changed:
            exports[label] = new_text
            normalized.append(label)
    for section_name, section in (
        ("tombstone", tombstone),
        ("skill", skill),
        ("handoff", handoff),
        ("i3", i3),
        ("candidate", candidate),
    ):
        for key, value in list(section.items()):
            if not isinstance(value, str):
                continue
            new_value, changed = _normalize_root(value, root_text)
            if changed:
                section[key] = new_value
                normalized.append(f"{section_name}.{key}")
    return {
        "outputs": outputs,
        "exports": exports,
        "export_ids": export_ids,
        "content_before": before,
        "content_after": after,
        "tombstone": tombstone,
        "dream": dream,
        "skill": skill,
        "handoff": handoff,
        "help": help_texts,
        "i3": i3,
        "candidate": candidate,
        "normalized_labels": sorted(set(normalized)),
    }
