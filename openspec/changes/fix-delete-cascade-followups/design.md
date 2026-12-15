# fix-delete-cascade-followups design

> Baseline: `v0.8.2` (`4438e615a4101b458a3a5213ad396710e2806d48`).
> Card: `agy-g3f` (`fix-delete-cascade-followups`, target `0.8.3-a`).

## 1. Problem (What and Why)

1. **Typed-edge projection (`K3`) missing from delete cascade and `forget residue`**:
   `memfw graph rebuild` builds `<cache root>/edges/<vault key>.sqlite3` (`src/memfw/edges.py`), recording `edges(relation, source, target, source_kind, target_kind, ..., source_tenant, target_tenant, source_privacy, target_privacy, ...)`. In `v0.8.2`, `storage/cascade.py`, `curation/residue.py`, and `storage/derived_read.py` do not inspect or clean this projection. D0 confirmed on both Python 3.14 and Python 3.11 that after `memfw delete m-del --apply`, all outgoing (`source_kind='memory' AND source='m-del'`) and incoming (`target_kind='memory' AND target='m-del'`) rows remain in the SQLite file, `graph_health.projections.load_typed_projection` still reads them, and `memfw forget residue m-del` reports `"clean": true`.
2. **OCR candidates inside `_candidates/` marked `target-deleted` (release audit M-9)**:
   `cascade.candidate_files` walks `<vault>/_candidates/**` skipping only top-level `CANDIDATE_SKIP_DIRS` (`forget`, `dream-rejections`, `approved`, `rejected`, `quarantine`). When an OCR ingest root is placed under `<vault>/_candidates/` (e.g. `_candidates/ocr/` with `ledger.jsonl`, `note.md`, `candidate.json`, `_trash/`), deleting a referenced memory rewrites `note.md` with `status: target-deleted` / `target_deleted: [<id>]` and fails on `candidate.json` (no `status`). Subsequent OCR approval copies `note.md` verbatim into the knowledge vault, permanently polluting notes with unrelated deletion markers.

Without this change: (a) deleted memory IDs, tenants, and privacy levels linger in the typed-edge projection while `forget residue` falsely reports clean; (b) vault-local OCR candidates are irreversibly contaminated by unrelated memory deletions.

## 2. D0 Fact Summary (Python 3.14.8 & Python 3.11.16 on `v0.8.2` `4438e615`)

| Item | Subject | Observed Result (both Python 3.14.8 & 3.11.16) |
|---|---|---|
| a-1 | `graph rebuild` → `delete m-del` (switch on) | 3 outgoing `memory` edges remain; `m-keep` (`about: [m-del]`) is `target_kind='concept'`; `forget residue` rc=0 (`clean: true`) |
| a-2 | `graph rebuild` → `delete m-del` (switch off) | Same 3 outgoing rows + 1 concept row remain; `forget residue` rc=0 |
| a-3 | `graph rebuild` after delete | 0 `memory`-endpoint edges for `m-del` return; only `m-keep -> m-del` (`concept`) remains |
| b | `m-keep` referencing `m-del` via `about` / `related` / `evidence` | Before delete: `about` → `concept`, `related` & `evidence` → `memory` (carrying `target_privacy`); after delete: all remain; after `graph rebuild`: `about` stays `concept`, `related` is dropped, `evidence` degrades to `external` (`target_privacy: null`) |
| c | `m-old` with `superseded_by: m-del` | `delete` clears `m-old.md` (`superseded_by: null`), but `(superseded_by, m-old, m-del, memory→memory)` remains in `edges`; `graph rebuild` drops it |
| d-1 | M-9: OCR root inside `<vault>/_candidates/ocr/` | `note.md` and `_trash/.../note.md` rewritten with `status: target-deleted`; `candidate.json` causes `(candidates)` warning; `forget residue` reports `marked: 3, pending: 1` (rc=1) |
| d-2 | M-9: OCR root outside vault | Files untouched; `delete` stderr empty; `forget residue` clean (rc=0) |
| d-3 | `trash_staged_file` into `<vault>/_candidates/_trash/` | `v0.8.2` rewrites staged JSON `status` to `target-deleted` and counts `marked: 1` in `forget residue` |
| e | `<vault>/.memfw-related.sqlite` mode `0000` (Q5) | Fails before commit in `transactions._tree_fingerprint` (`PermissionError` traceback, rc=1); `m-del.md` not deleted, cascade not reached |
| f | Lock & race window (`edges.rebuild` vs `delete`) | `rebuild` holds `host._locked()` during `read_vault`, releases lock before atomic replace (`edges.py:753-756`); concurrent `delete` in between is overwritten by stale edges |
| g | Node id representation & readers | Existing memories store bare id (`m-del`) even when referenced as `mem:m-del` / `memory:m-del`; deleted `evidence: ["mem:m-del"]` degrades to `external` (`mem:m-del`). `graph match` filters via live vault (`paths: []`); `graph_health.projections.load_typed_projection` still sees deleted edges (`stale`) |

## 3. Design and Alternatives

### 3.1 Typed-edge cascade (`_step("edges", ...)` in `cascade.py` + append-only helpers in `edges.py`)
- **Chosen**: Add `_step("edges", ...)` in `cascade_delete` after `candidates` and before the `other_key` scan. Append `verify_projection`, `count_memory_edges`, and `delete_memory_edges` to `src/memfw/edges.py` (strictly append-only; `collect_edges`, `rebuild`, and `query` untouched).
  - Resolve candidate paths via `cascade.projection_paths(vault, EDGES_KIND, home)` (`vault_keys` canonical + literal spelling) and validate outside-vault / non-symlink via `local_data.projection_file(vault, EDGES_KIND, home=home)` (in `residue.py`, via `edges.KIND` / `edges.projection_path`).
  - All filesystem checks go through `derived_read` (`regular_file`, `sqlite_check`, `attempt(..., location=True)`). Missing files (`ENOENT`/`ENOTDIR`) are no-ops.
  - Open RW only after `regular_file` & `sqlite_check`; verify schema (`meta` and `edges` tables and required columns), `schema_version == SCHEMA_VERSION`, and `vault_identity(_VaultIdentityHost(vault), config=config).mismatch(meta) is None` via `cascade._delete_edges_rows` (keeping `L2-kernel-parts` free of upward imports into `edges` or `Repository`; `residue.py` calls `edges.count_memory_edges` / `edges.verify_projection` with `Repository`). On mismatch or SQLite error, do not modify the file and fail the step (`_step` records `"edges"`).
  - Delete rows matching `(source_kind = 'memory' AND source = ?) OR (target_kind = 'memory' AND target = ?)` with `PRAGMA secure_delete=ON` in a single transaction, only committing when at least one row matches (so a projection with zero matching rows is byte-unchanged). Do not `VACUUM`, and do not rewrite `meta.version` (see Deviation Q7).
  - `other_key` handling matches `usage`: `other_key_stores` scans `<cache root>/edges/<key>.sqlite3` for keys outside `vault_keys(root)`. Any other-key store listing `memory_id` (outgoing or incoming `memory` endpoint) or unreadable is left untouched (`claimed=False`), fails `"edges"` in `cascade_delete`, and is reported by `forget residue` with `origin: "other_key"`.
  - `memfw recover` already replays `cascade_delete` (`transactions.py:389`), requiring no change to `transactions.py`.
- **Alternatives rejected**:
  - Deleting or invalidating the whole projection file on memory delete: forces full `graph rebuild` after every single delete and breaks the G3 per-memory row-deletion model.
  - Checking only in `forget residue` without cascade deletion: leaves users with residue after every normal delete.

### 3.2 `forget residue` `edges` check (`src/memfw/curation/residue.py`)
- **Chosen**: Under `delete.cascade_derived` on (`_cascade_checks`), check all paths for this vault's `edges` projection (same `vault_keys` pattern as `corroboration`/`usage`).
  - Missing file: single placeholder `StoreCheck(store="edges", present=False)`.
  - Present & verified: `rows = {"outgoing": outgoing, "incoming": incoming}`.
    - For `state in ("deleted", "absent")`: **both** `outgoing > 0` and `incoming > 0` count as `residue: true` (see Deviation Q2).
    - For `state == "closed"`: `retained = outgoing > 0 or incoming > 0` (`residue: false`).
    - For `state == "live"`: `residue: false`, `retained: false` (`clean: None`).
  - Any read/location/schema/identity failure maps via `_strict("edges", None, ...)` to `error: "unverified"`, fixed `reason` (`permission_denied`, `os_error`, `parse_error`), `residue: true`, and appends `edges: <reason>` to the single stderr summary line (`unverified_warning`).
  - `REMEDIES["edges"] = "memfw graph rebuild"` (see Deviation Q6).
  - With `delete.cascade_derived: false`, `_baseline_checks` is untouched (no `edges` check).
- **Alternatives rejected**:
  - Marking `rows.incoming` as `retained` only: disproved by D0(b) and waived under Q2.

### 3.3 Candidate scan skipping (`derived_read.walk_files` + `cascade.candidate_files`)
- **Chosen**: Add optional `skip_dir: Callable[[Path, list[os.DirEntry[str]] | None], bool] | None = None` to `derived_read.walk_files` (default `None` preserves all other callers). `cascade.candidate_files` passes `_skip_candidate_dir`, which:
  1. Skips any directory (below base) whose name is exactly `_trash` (`directory.name == "_trash"`) before calling `entries()` (so even an unreadable `_trash` directory is skipped without error).
  2. Skips any directory (and its subtree) whose `os.scandir` listing directly contains an entry named `ledger.jsonl` regardless of entry type (regular file, symlink, broken symlink, directory, etc.), without ever opening or `stat`-ing `ledger.jsonl`.
  - Unlistable non-`_trash` directories (e.g. `_candidates/ocr/` mode `0000`) fail `entries()`, failing the `candidates` step in `cascade_delete` and reporting `unreadable >= 1` in `forget residue`, because whether `ledger.jsonl` is inside cannot be determined.
  - `residue._strict_candidates` calls `cascade.candidate_files`, so both delete and residue share the exact same rule.
  - **Repair round 1 (2026-12-15, 0.8.3-a audit I-1; planner ruling)**: the scan root `<vault>/_candidates/` itself never takes part in rules 1–2; they apply only to directories below it, at any depth. Before this, a `ledger.jsonl` directly in the root skipped the whole candidate tree, so a delete left memfw's own pending candidates unmarked and `forget residue` reported `clean: true` where v0.8.2 reported the pending candidates. `walk_files` no longer passes its base to `skip_dir`; `candidate_files` is its only caller that passes one.
- **Alternatives rejected**:
  - Skipping only `_trash`: still marks live OCR `note.md` and fails on `candidate.json`.
  - Only marking candidates with frontmatter `status`: breaks G3 coverage of non-OCR Markdown candidates lacking `status`.

## 4. Data Flow and State

- **Cascade write path**: `Repository.delete` commits DELETE event → `cascade_delete` checks `cascade_enabled` → `candidates` (`candidate_files` → `walk_files` with `_skip_candidate_dir`) → `edges` (`projection_paths` → `derived_read` checks → `_connect_rw` → `cascade._delete_edges_rows`) → `other_key_stores` (includes `edges`, read-only count via `_ro_count`).
- **Residue read path**: `projection_residue` → `_cascade_checks` → `edges` (`projection_paths` → `derived_read.regular_file` & `sqlite_check` → `_read_stable` (`immutable=1` or temp copy with `-wal`/`-journal`) → `edges.count_memory_edges`) and `candidates` (`cascade.candidate_files`).
- **State**: `<cache root>/edges/<vault key>.sqlite3` (`meta` and `edges` tables); `<vault>/_candidates/**`. No new config keys, registry entries, or files created.

## 5. Failure Modes, Discovery, and Recovery

| Failure | Discovery | Behavior / Recovery |
|---|---|---|
| Projection `0000` / dir `0000` / symlink / non-SQLite / schema or `vault_identity` mismatch | `derived_read` + `edges.verify_projection` / `cascade._delete_edges_rows` | File bytes untouched; `delete` exits 0 with 1 warning line naming `edges`; `forget residue` exits 1 with `error: "unverified"` + `reason` (`permission_denied` / `os_error` / `parse_error`); user fixes permissions or runs `memfw graph rebuild` |
| Process killed after DELETE commit before `edges` step completes | `cascade._STEP_HOOK` / crash | `memfw recover -r <vault>` replays `cascade_delete` and cleans `edges`; second `recover` is a no-op |
| Concurrent `memfw graph rebuild` writes stale edges after `delete` | `forget residue` checks `edges` | `forget residue` detects `rows.outgoing` / `rows.incoming` > 0 and reports `edges` residue with remedy `memfw graph rebuild` |
| Unlistable `_candidates/ocr/` (`0000`) | `derived_read.entries` raises `Unverified` | `delete` warns `(candidates)` without touching files; `forget residue` reports `candidates` `unreadable >= 1` |
| `delete.cascade_derived: false` | Switch check | Cascade skipped (`cascade_delete` returns immediately); `_baseline_checks` omits `edges`; zero difference vs `v0.8.2` |

## 6. Invariants

1. When `delete.cascade_derived` is boolean `false`, `delete`, `recover`, and `forget residue` stdout, stderr, exit codes, projection sha256, and candidate sha256 match `v0.8.2` byte-for-byte.
2. `src/memfw/edges.py` diff against `v0.8.2` (`4438e615`) contains strictly appended lines only (zero deletions/modifications).
3. Cascade and residue never read, open, or `stat` `ledger.jsonl`, and never read or modify OCR roots outside `<vault>`.
4. No traceback or host path appears in CLI `delete` warnings or `forget residue` output.
5. Non-endpoint `edges` rows (including `target_kind='concept'` where `target=<id>`, e.g. `about: [m-del]`) and unrelated edges are byte-identical after cascade.

## 7. Known Issues (Remaining)

- **Rebuild vs delete race window**: `edges.rebuild` holds the vault lock only during `read_vault` and replaces the projection file after releasing the lock. A concurrent `delete` between read and replace can leave deleted edges in the projection; `forget residue` detects this and advises `memfw graph rebuild`.
- **Pre-existing v0.8.2 marks**: OCR candidates or notes already marked `target-deleted` under v0.8.2 are not cleaned up automatically.
- **Directory convention dependency**: Skipping relies on `_trash` directory name and `ledger.jsonl` entry presence; future adapters under `_candidates/` using other layouts must either include `ledger.jsonl` or stage outside the vault.
- **OCR root set to `<vault>/_candidates` itself** (a layout the OCR adapter README already advises against): the root is always scanned (repair round 1), so OCR candidates written directly into it are marked `target-deleted` exactly as in v0.8.2, and an approval can carry that mark into the note. Put the OCR `candidates_dir` outside the vault, or in a subdirectory of `_candidates/` (which keeps its `ledger.jsonl` and is skipped).

## 8. D0 Ruling & Deviations (偏离节)

- **D0 Facts Location**: `inbox/reports/agy-g3f-d0-20261211.md` §1 (and final report §1).
- **D0 Counts**: `m-del` outgoing: `3` rows / `m-del` incoming (`memory` kind): `0` in (a), `2` (`related` + `evidence`) + `1` (`superseded_by`) in (b)/(c); `graph rebuild` after delete: `0` memory-endpoint rows regenerated (`related` and `superseded_by` dropped; `evidence` degraded to `external`).
- **Ruling**: **Implement full `edges` cascade + `edges` residue + M-9 skip rule** (NOT downgraded; waived/ruled by Leo on 2026-12-13).
- **Deviations from draft (`inbox/openspec-draft/changes/fix-delete-cascade-followups/`)**:
  1. **Q2 — `rows.incoming` (`target_kind='memory'`) counts as `residue: true`**: Draft `design.md §3` and `forget-residue/spec.md` assumed `graph rebuild` regenerates incoming edges from live memories and therefore marked `rows.incoming` as `retained` only. D0(b) proved `graph rebuild` drops dangling `memory` targets (`related`, `superseded_by`) and degrades `evidence` to `external`, so retained `target_kind='memory'` rows carry deleted `target_privacy`/`target_tenant` and never reappear on rebuild. Per ruling Q2, both `rows.outgoing > 0` and `rows.incoming > 0` report `residue: true` (when `state` is `deleted` or `absent`) with remedy `memfw graph rebuild`. (`closed` state retains `retained: true`, `residue: false`.)
  2. **Q1 — Incoming memory edge fixture uses `related: [m-del]`**: `about: [m-del]` generates `target_kind='concept'` (`edges.py:332-340`), which is not a `memory` endpoint and is intentionally preserved by cascade and ignored by `rows.incoming`/`rows.outgoing`.
  3. **Q3 — `_trash` skip applies to `<vault>/_candidates/_trash/` as well**: `memfw.ports.staging.trash_staged_file` places staged JSON files in `<vault>/_candidates/_trash/`. Under the any-depth `_trash` skip rule, these files are also skipped by cascade marking and `residue.candidates` (default-state exception E4).
  4. **Q5 — Unrelated failure isolation fixture**: Using `<vault>/.memfw-related.sqlite` mode `0000` fails pre-commit in `transactions._tree_fingerprint`, never reaching cascade; an external registered `related` projection (`0000`) reaches cascade and exercises warning isolation (`related` only, without `edges`).
  5. **Q6 — Remedy literal**: `REMEDIES["edges"]` is `"memfw graph rebuild"` (without leading `run `), matching all other CLI remedies in `residue.py`.
  6. **Q7 — `meta.version` not rewritten on delete**: Deleting rows from `edges` does not modify `meta.version`, so `graph_health.projections.load_typed_projection` (`projections.py:198`) continues detecting `stale` and prompting `memfw graph rebuild`.
  7. **Node ID form**: `edges.py:250-258` strips `mem:`/`memory:` prefixes for existing memories, storing bare IDs with `kind='memory'`. After deletion, `evidence: ["mem:m-del"]` rebuilds as `target_kind='external'` (`target='mem:m-del'`), which is not a memory endpoint. Cascade and residue match `source_kind='memory' AND source=<id>` and `target_kind='memory' AND target=<id>`.
  8. **Locking**: `edges.rebuild` and `delete` do not share a lock during the SQLite file replacement (`edges.py:753-756`); left unlocked per Non-Goals and documented in §7.
  9. **Identity/schema mismatch reason**: Mapped via `ValueError` in `edges.verify_projection` to `derived_read.REASON_PARSE_ERROR` (`"parse_error"`).
