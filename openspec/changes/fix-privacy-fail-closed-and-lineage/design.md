# fix-privacy-fail-closed-and-lineage (r8) design

Target: `0.8.3-a`
Port merge base: `grok/sliceA-r7` (`5f9b1cf6a0d739d841ed503fc2487a9d5e728bc7`) + `v0.8.2` (`4438e615a4101b458a3a5213ad396710e2806d48`)

> Prior r7 architecture and golden notes remain in `docs/fix-privacy-fail-closed-and-lineage-design.md` and `docs/fix-privacy-fail-closed-and-lineage-goldens.md`. This document records the r8 remediation design for Audit #2 (`claude-082-audit-slicea.review.md`), Planner Rulings Batch 1 (`planner-rulings-082-audit-batch1-20261208.md`), and the v0.8.2 port merge.

---

## 1. Problem (What r8 fixes and why)

Audit #2 on r7 (`5f9b1cf6`) ended in **FAIL (0C / 7I / 14M)**:

- **I1 (leak)**: With `MEMFW_CATALOG_ADMIT_QMD=1`, `src/memfw/projection.py:_legacy__skip_reason` discarded catalog `privacy` rejections whenever `_unified_should_skip` allowed the frontmatter, allowing memories whose lifecycle meta-index marked them `local-private`, `unknown`, or malformed to export body text.
- **I2 + N-r7-1 (leak + over-withhold, same root)**: `src/memfw/projection.py:_legacy_skip_reason` classified `record["privacy_raw"]` via `_document_privacy_class` instead of the unified rule. Under `--skip-privacy local-private` (`QMD=0`), malformed or `confidential` meta entries leaked bodies (I2); under `--skip-privacy unknown` (`QMD=0`), `meta-mirrors-qmd0-skip-unknown` over-withheld (N-r7-1).
- **M13 (leak / over-withhold)**: `_document_privacy_class("")` returned `None` (no tightening) instead of failing closed as `local-private`, and `QMD=0` without `--skip-privacy` leaked `meta=confidential` on missing/malformed frontmatter.
- **I3 (regression, rollback contract)**: When `privacy.missing_default_unified: false`, `Runtime.privacy_admits` and `catalog_admit._resolved_privacy` still forwarded `present=True` from `privacy_inputs(document)` for YAML `null` / `~` / empty `privacy:` keys, causing `effective_level(None, present=True)` to return `unknown` instead of `legacy_privacy_default` (violating byte-for-byte parity with `v0.8.2`).
- **I4 (bypass)**: `Gateway._tool_handler` (`src/memfw/mcp/server.py`) dispatched Fleet `recall` directly to `FleetCompatEngine._compat_recall`, bypassing `FleetCompatEngine.handlers()`'s `_guarded` wrapper, so `bind_unified` never ran and `current_unified()` stayed `False`.
- **I5 (TOCTOU leak)**: `src/memfw/handoff/cli.py` called `load_session` once for `scrub_plan`, and `src/memfw/handoff/pack.py:build_pack` called `load_session` a second time, allowing turns ingested between the two reads to carry un-scrubbed private citations into a pack labeled `public`.
- **I6 (pre-existing leak)**: `FleetCompatEngine._probe_row_to_search_row` (`src/memfw/runtime/fleet_compat.py`) preferred `probe_item.get("summary")` from a stale FTS index row after `memfw update --privacy public --body <new>`, leaking the old private body text and allowing queries matching only the old body to return the updated memory.
- **Switch literal unification**: `config_flag` (`src/memfw/ports/privacy.py`) silently treated non-boolean values as `True` instead of raising `config_error` per Ruling `:91-93`.
- **M2 / M3 / M4 (closed-state & dry-run parity)**: `export-failures.jsonl` count-only mode (M2) and `candidate-apply` refusal title stripping (M3) were active even when switches were `false`, and `candidate-apply` successful dry-run echoed deleted suggestion titles when `write.tombstone_check: true` (M4).
- **M10 (hardlink safety)**: `src/memfw/core/content_tombstone.py` checked `S_ISREG` on `.memfw/content-tombstones.jsonl` without checking `st_nlink != 1`, allowing hardlinks to append outside the vault.
- **M14 (formatting)**: Unformatted r7/r8 files flagged by `ruff format --check`.

Not fixing these keeps private body leaks open in `projection export`, `handoff`, and Fleet `memory_search`, breaks rollback parity (`v0.8.2`), and blocks `agy-risk` and `0.8.3-a` integration.

---

## 2. Options & Design Decisions

### 2.1 Switch literals & `config_error` propagation (Q1, Q2, Ruling `:91-93`)
- **Rule**: `config_flag(config, section, key, *, default=True)` checks:
  1. If `config` is not a `Mapping`, or `config.get(section)` is not a `Mapping`, or `key` is absent from that section mapping → return `default` (`True`).
  2. Otherwise `value = block[key]`. If `not isinstance(value, bool)` → raise `ConfigFlagError()` (a `ValueError` subclass whose message is `"config_error"`).
  3. Because `yaml.safe_load` parses YAML 1.1 `yes`/`no`/`on`/`off` as Python `bool`, those remain valid booleans; `"false"`, `0`, `null` (`None`), `"y"`, lists, and dicts raise `ConfigFlagError`.
- **Alternative rejected**: Treating non-booleans as `True` (old r7 behavior) violates Ruling `:91-93` and prevents operators from detecting typos in `vault.yaml`. Putting the check in `Repository._validate_config_mapping` was also rejected because unrelated commands (e.g., `memfw init`, `memfw stats`) that do not consult these switches should stay decoupled, matching G6 r3 `related_clearance_enabled` (`src/memfw/runtime/memories.py:296-325`).
- **Entry points (Q2)**: Every CLI and MCP entry that reads `privacy.missing_default_unified` or `write.tombstone_check` (including `memfw search`, `recall`, `privacy audit`, `add`, `delete`, `forget run`, `candidate-apply`, `okf export`, `okf import`, `project obsidian`, `projection export`, `dream run`, `dream skills`, `experience draft`, `conversations worker`, `handoff`, and native/Fleet MCP handlers) reads the flag eagerly and lets `ConfigFlagError` surface as:
  - CLI: single stderr line `error: config_error`, exit code `2`, zero vault writes.
  - MCP: `ValueError("config_error")` handled by the existing protocol boundary (`"config_error"`).

### 2.2 Projection meta + frontmatter unification (I1, I2, N-r7-1, M13)
- When `current_unified()` is `True`, both QMD=1 (`_legacy__skip_reason`) and QMD=0 (`_legacy_skip_reason`) classify:
  1. Frontmatter + tags + top-level `sensitivity` via `_catalogue_unified_level` / `_unified_should_skip` (malformed → `local-private`; missing/null → `legacy_privacy_default`; `"none"`/`"null"` → `public`; unknown string → `unknown`).
  2. Meta `privacy_raw = record.get("privacy_raw")`:
     - Absent or `None` (`null`): does not tighten (`None`, per M13 ruling).
     - `malformed_privacy(meta_raw, present=True)` (`""`, whitespace-only, non-string): `local-private`.
     - Otherwise non-empty string: `normalize_privacy(meta_raw)` (`"public"`/`"none"`/`"null"` → `"public"`, `"shared"`/`"fleet"` → `"shared"`, `"local-private"` → `"local-private"`, anything else → `"unknown"`).
  3. Take `strictest` over frontmatter unified level and meta unified level (when meta is not `None`), and apply one decision rule for QMD=1 default (skip `local-private`, `unknown`, and missing/null frontmatter), `off_host` (skip `local-private` and `unknown`), `policy.skip_privacy` (with R3: skipping `local-private` also skips `unknown`), and QMD=0 default (skip `unknown`).
- In QMD=1 (`_legacy__skip_reason`), non-privacy catalog exclusions (`stub`, `cold`, `tombstone`, `lifecycle`, `unjoined`, `change_event`) are preserved directly; only `reason in (None, "privacy")` delegates to the unified privacy rule.

### 2.3 Switch-off null handling & `_preserve_privacy_presence` (I3)
- When `unified=False`:
  - `Runtime.privacy_admits` uses the `v0.8.2` call shape: if `self._preserve_privacy_presence` (used only by `_HookRuntime`), `present = "privacy" in document.model_fields_set` and `raw = document.privacy` with `effective_level`; otherwise `present = None` and `raw = document.privacy`.
  - `catalog_admit._resolved_privacy(..., unified=False)` and `admit_document_privacy` / `document_privacy_class` / `_privacy_object_record` do NOT pull `bound=True` from `privacy_inputs(document)` when `unified=False` and `present is None`; they pass `document.privacy` and `present=None`, matching `v0.8.2` byte-for-byte.

### 2.4 Fleet `recall` binding (I4) and stale-index summary / live verification (I6)
- **I4**: `Gateway._tool_handler` (`src/memfw/mcp/server.py`) wraps the Fleet `recall` fast-path with `bind_unified(_request_unified(self._engine()))` and `reset_unified` (matching `_guarded` in `FleetCompatEngine.handlers()`). `_request_unified` re-raises `ConfigFlagError` instead of swallowing `ValueError`.
- **I6**:
  - `_probe_row_to_search_row` builds `"title"` and `"summary"` exclusively from `live.frontmatter` and `live.body` (`fm.get("summary") or " ".join(live.body.split())[:500]`), never from `probe_item`.
  - In `_compat_memory_search`, `evaluate_and_keep` refreshes `"title"` and `"summary"` (if present) from `live` on every admitted row, AND when a hit comes from lexical/stale index (`from_probe` or `row.get("stale")` or hash mismatch between `row["content_hash"]` and `live` or `mode in ("fts", "hybrid")` when index is stale), verifies that `query` matches the live document's searchable text (title, summary, body, tags, about, applies_to) before admitting the row.

### 2.5 Handoff single session read (I5)
- `src/memfw/handoff/pack.py:build_pack` accepts an optional `loaded_session: StoredSession | None = None` (or `cli.run` loads `loaded = load_session(db, name, session)` once unconditionally when lineage or pack needs it and passes a copy / single `StoredSession` to `build_pack`), eliminating the second `load_session` call. If `loaded` is `None`, `build_pack` raises `HandoffError(EXIT_NOT_INDEXED)` without re-reading.

### 2.6 M2, M3, M4, M10
- **M2**: `projection.py` passes `filtering=bool(unified_on)` (instead of `bool(unified_on or policy.skip_privacy or off_host)`) so `privacy.missing_default_unified: false` emits per-item `export-failures.jsonl` lines matching `v0.8.2` byte-for-byte even when `--skip-privacy` or `off_host=True` is set, while switch-on (`True`) emits aggregated `{"count", "reason"}` lines.
- **M3**: `_drop_deleted_suggestion_titles` in `cli.py` is called inside `_candidate_rejection_details` only when `redact` (`repository.tombstone_check_enabled()`) is `True`.
- **M4**: `candidate_apply` dry-run success output filters `suggestions` through `_drop_deleted_suggestion_titles(repository, payload)` when `repository.tombstone_check_enabled()` is `True`, and leaves `payload` unchanged when `False`.
- **M10**: `content_tombstone.py:_sidecar_append_fd` and `ensure_sidecar_append_safe` check `info.st_nlink != 1` (in addition to `S_ISREG`) and raise `TombstoneUnreadable()`, preventing writes through external hardlinks.

---

## 3. Data Flow & Persistent State

- **Config**: `vault.yaml` (`privacy.missing_default_unified`, `write.tombstone_check`). Read once per request via `VaultYamlSnapshot` / `Repository.read_config()`.
- **Request context**: `memfw.ports.privacy._UNIFIED` `ContextVar` bound at request entry (`Projection`, `FleetCompatEngine.handlers()`, and `Gateway._tool_handler` for Fleet `recall`) and reset in `finally`.
- **Truth & derived state**: Unchanged from `docs/fix-privacy-fail-closed-and-lineage-design.md` (`events.jsonl` `DELETE` `details.content_hash` and `tombstone_override`, `.memfw/content-tombstones.jsonl`, catalog `tombstone_hashes`).

---

## 4. Failure Modes & Recovery

- **Non-bool switch**: Immediate fail-closed `ConfigFlagError` → CLI stderr `error: config_error` rc=2 (no vault mutations), MCP `"config_error"`. Operator fixes `vault.yaml` to `true`/`false`/`yes`/`no`/`on`/`off`.
- **Hardlinked / symlinked / corrupt sidecar**: `TombstoneUnreadable` → `add --apply` / `candidate-apply --apply` return `{"error":"tombstone_unreadable","status":"tombstone_unreadable"}` rc=1 without writing; `delete --apply` aborts before appending `DELETE` event.
- **Rollback**: Set `privacy: {missing_default_unified: false}` and `write: {tombstone_check: false}` in `vault.yaml`.

---

## 5. Deviations from OpenSpec Draft

1. **Non-boolean switch values raise `config_error`**: `openspec-draft/changes/fix-privacy-fail-closed-and-lineage/{proposal.md:34, specs/privacy/spec.md:11, specs/memory-write/spec.md:5, specs/dream/spec.md:5}` currently state that non-boolean switch values keep the switch on. Per Planner Ruling `planner-rulings-082-audit-batch1-20261208.md:91-93` and `agy-083-slicea-r8.md`, non-boolean values (`"false"`, `0`, `null`, `"y"`, `[false]`, etc.) raise `config_error` on every entry point that reads the switch. Missing keys and non-mapping sections remain `True` (on).
2. **Handoff R1 body matching (M5–M7)**: Per Ruling `:60`, R1 remains scoped to parsed `mem:<id>` tokens (`specs/dream/spec.md:75`); redaction-boundary / malformed-token edge cases (M5–M7) remain documented as Known Issues.

---

## 6. Expected Test Changes (Q4)

| Test file & node | Change | Spec / Ruling basis |
| --- | --- | --- |
| `tests/test_privacy_missing_unified.py::test_only_a_real_false_turns_a_switch_off` | Expect `ConfigFlagError("config_error")` on non-boolean switch values instead of `True` | `planner-rulings-082-audit-batch1-20261208.md:91-93`; `agy-083-slicea-r8.md` Q1/Q2 |
| `tests/test_projection.py` (`PROJECTED`, `test_export_counts_on_synthetic_vault`, `test_export_manifest_meta_carries_lifecycle_privacy_validity`, `test_export_skip_privacy_opt_in`) | Remove `privacy_unknown` from default `PROJECTED` (`14` → `13`, `skipped["privacy"] == 1`) under QMD=0 + `missing_default_unified: true` | Audit #2 M13 (`claude-082-audit-slicea.review.md:191`); Ruling `:62` (`meta` `unknown` fails closed in QMD=0 default) |
| `tests/test_sliceA_r6_projection.py::test_skip_and_off_host_failures_stay_switch_gated` | Expect per-item `export-failures.jsonl` lines when `missing_default_unified: false`, even with `--skip-privacy` or `off_host=True` | Audit #2 M2; Ruling `:61` (`export-failures.jsonl` tied strictly to switch) |
| `tests/test_gemini3_070_projection_export_privacy.py::test_b1_control_empty_or_absent_meta_privacy_remains_admitted_off_host[meta-empty-0/1]` | Expect `meta_privacy=""` to be withheld (`projected == 0, skipped["privacy"] == 1`) under `off_host=True` & default `missing_default_unified: true`, while `meta-null`/`meta-absent` remain admitted | Audit #2 I1/I2/M13 (`claude-082-audit-slicea.review.md:191`); Ruling `:62` (`meta` `""` → `local-private`) |

---

## 7. Verification

- Canon TDD regressions in `tests/test_sliceA_r8_*.py` (red on port merge `9e709c27`, green on r8 tip, both Python 3.14 and Python 3.11) covering I1–I6, N-r7-1, M2–M4, M10, M13, and the `config_flag` matrix.
- Port check + overlaid acceptance suites (`privacy_lineage` `ec5dc384`, `catalog` + I7 `0009179c`, G3 `ce214e6a` & in-repo, G5 `194a9235`, G6 `46fdff1f`, ctx `36c7dee0` & `acc6a8da`, `conv_truncation`) on Python 3.14 & Python 3.11.
- Closed-state byte-for-byte comparison against `v0.8.2` (`4438e615`) across `--help` (`COLUMNS=200`), CLI/MCP read/export/write/handoff/dream commands, and all YAML null forms (`null`, `~`, empty).
- Full Python 3.14 suite via `full-run.py`, `ruff check .`, `ruff format --check` on changed files (M14), and `mypy src`.
