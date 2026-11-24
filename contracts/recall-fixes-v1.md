# `recall-fixes-v1` Contract (0.6.0 Recall Fixes & Evidence Ledger)

- **Version**: `recall-fixes/1` (`v1.0`)
- **Scope**: Targeted `0.6.0` recall hardening & switchable reservation mechanism in `memfw.recall` and `memfw.runtime`:
  1. **Zero-Weight Provider / Adapter Execution Skip** (`weight == 0.0` does not run, consumes zero worker threads/budget, and is never reported as degraded or partial).
  2. **Configurable `fill` Fusion & `memory_reserved_slots`** (switchable reservation policy, default `mode="rrf"` byte-identical to existing behavior).
  3. **Documented Evidence-Backed Skips** for Note Path Spaces/CJK (M8) and Write-Norm Enforcement in Shadow Gate (M3/M9).

---

## §1 Zero-Weight Provider / Adapter Skip (`weight == 0.0`)

### 1.1 Rationale

Evaluation (`recall-eval-20261122-adapters/report.md`, Recommendation #2) established that assigning `weight: 0.0` in fused scoring still executes the disabled provider (for example `multihop`), consuming bounded wait budget / worker slots and marking the run degraded on timeouts.

### 1.2 Normative Behavior

1. **Pre-Execution Filtering (`Coordinator` & `RecallKernel`)**:
   - Any configured provider/adapter whose `ProviderConfig.weight == 0.0` (equivalently `<= 0.0` since negative weights are rejected by `ProviderConfig`) **MUST NOT execute** during `Coordinator.search`, `RecallKernel.search`, `Runtime.recall_query`, or `Runtime.build_recall_kernel`.
   - Specifically:
     - Neither `provider.available()` nor `provider.search(...)` is invoked.
     - Zero worker threads, zero `InflightRegistry` slots, and zero deadline budget are allocated to it.
     - `DefaultRouter` and custom `Router` implementations only receive active (`weight > 0.0`) providers; if a custom router returns a zero-weight provider name, `Coordinator` still filters it out before `_recall(...)`.
     - If all active providers fail, the fallback wave in `Coordinator.search` considers **only** remaining active (`weight > 0.0`) providers and never invokes zero-weight providers.
2. **No False Degradation / No Partial Flag**:
   - Zero-weight providers **MUST NOT** appear in `Coordinator`'s `RecallLabels.degraded`, `RecallLabels.providers`, or `RecallMetrics.providers`.
   - Zero-weight providers **MUST NOT** appear in `RecallOutcome.scope` or cause `RecallOutcome.partial = True` (unless all remaining requested active providers are skipped/failed, or another active source failed/skipped).
   - `health_for_outcome(...)` (`retrieval_health`) **MUST NOT** emit `source_error:<name>` or `source_skipped:<name>` for a `weight == 0.0` provider, nor downgrade healthy calls to `degraded`/`partial`.
   - When `weight == 0.0` disables every provider on a call (`active_order == ()`), `Coordinator` fails closed safely (`fail_closed=True`, `hits=()`, `degraded={}`, `fallback_reason="all_providers_failed"`).
3. **Escalation Compatibility (`search_with_escalation`)**:
   - Catalog sources (`SourceHint`) matching a zero-weight provider in `kernel.provider_configs` **MUST** be ignored by escalation selection so escalation never selects or retries a disabled source.
4. **Pure Unit API Preservation (`rrf_fuse`)**:
   - Direct calls to `memfw.recall.fusion.rrf_fuse(lists, weights={"p": 0.0})` retain existing unit behavior (removing score contribution while keeping `providers` labels).

---

## §2 Configurable `fill` Fusion & `memory_reserved_slots`

### 2.1 Rationale

`recall-eval-20261122-adapters/report.md` (Recommendation #4) observed `fill` fusion reserving 7 slots for primary memory providers while filling remaining top-10 slots from adapters, pushing rank 8–10 memory hits (e.g. C02) out of the top 10. This contract introduces the configuration mechanism behind a default-off switch (`mode="rrf"`); the final reservation threshold is left to offline bank tuning.

### 2.2 Public Types & Constants (`memfw.recall.fusion` & `memfw.recall`)

- `FusionMode = Literal["rrf", "fill"]`
- `DEFAULT_FUSION_MODE: FusionMode = "rrf"`
- `DEFAULT_FILL_MEMORY_RESERVED_SLOTS: int = 7`
- `DEFAULT_PRIMARY_MEMORY_PROVIDERS: frozenset[str] = frozenset({"fts", "hybrid", "memory"})`
- `MAX_RESERVED_SLOTS: int = 200`
- `@dataclass(frozen=True, slots=True) class FusionConfig`:
  - `mode: FusionMode = "rrf"`
  - `memory_reserved_slots: int | None = None`
  - `primary_providers: tuple[str, ...] | None = None`
  - **Fail-Closed Validation (`ValueError`)**:
    - `mode` must be `"rrf"` or `"fill"`.
    - `memory_reserved_slots`, when not `None`, must be an `int` (not `bool`) in `[0, MAX_RESERVED_SLOTS]` (`0..200`), and **MUST NOT** be set when `mode != "fill"`.
    - `primary_providers`, when not `None`, must be a non-empty sequence/set of valid provider names (`check_name` rules; strings/bytes or empty collections are rejected), normalized to a deduplicated `tuple[str, ...]`.
  - Property `effective_reserved_slots -> int | None`: returns `DEFAULT_FILL_MEMORY_RESERVED_SLOTS` when `mode == "fill"` and `memory_reserved_slots is None`, else `memory_reserved_slots`.

### 2.3 `fill_fuse(...)` Ordering & Provenance Invariant

```python
fill_fuse(
    lists: Sequence[tuple[str, Sequence[str]]],
    *,
    primary_providers: Collection[str] | None = None,
    memory_reserved_slots: int | None = None,
    weights: Mapping[str, float] | None = None,
    item_weights: Mapping[str, float] | None = None,
    k: int = DEFAULT_RRF_K,
    limit: int | None = None,
) -> list[FusedHit]
```

1. **Determinism**: Uses `rrf_fuse` total order (`-score`, `best_rank`, `first_provider`, `memory_id`), independent of Python dict/thread ordering.
2. **Partitioning**: Providers in `lists` are partitioned into `primary_lists` (`provider in primary_set`) and `secondary_lists` (`provider not in primary_set`), defaulting `primary_set` to `DEFAULT_PRIMARY_MEMORY_PROVIDERS` and `memory_reserved_slots` to `DEFAULT_FILL_MEMORY_RESERVED_SLOTS` (`7`).
3. **3-Phase Selection** (`cap = len(combined)` if `limit is None` else `max(0, limit)`):
   - **Phase 1 (Primary Reservation)**: Select up to `min(reserved, cap)` top hits from `rrf_fuse(primary_lists, ...)`.
   - **Phase 2 (Secondary / Adapter Fill)**: While `len(selected) < cap`, append unseen hits from `rrf_fuse(secondary_lists, ...)`.
   - **Phase 3 (Primary Backfill)**: While `len(selected) < cap`, backfill remaining slots from unseen tail of `rrf_fuse(primary_lists, ...)`.
4. **Full Provenance Preservation**: Every returned `FusedHit` comes from the combined `rrf_fuse(lists, ...)` index so its `score`, `providers`, and `ranks` preserve complete cross-provider overlap attribution even when ordered by `fill` phases.
5. **Segment Separation Invariant**: Non-memory `SegmentHit` results (e.g. `kh:` note sections) remain fused separately via `rrf_fuse` in `Coordinator.search` and never consume memory reservation slots.
6. **Escalation & Change-Events Channels**: `search_with_escalation` forwards `kernel.fusion` when fusing memory hits; `RecallKernel`'s dedicated `change_event_mode == "only"` events channel keeps `rrf_fuse`.

### 2.4 `vault.yaml` Configuration (`runtime.recall.fusion`)

```yaml
runtime:
  recall:
    fusion:
      mode: fill                  # optional: "rrf" (default) | "fill"
      memory_reserved_slots: 8    # optional (only valid with mode: fill): int 0..200
      primary_providers:          # optional: list[str]
        - fts
        - hybrid
```

- **Default Byte-Identical Guarantee**: When `runtime.recall.fusion` is absent or `None`, `RecallWiring.fusion` is `None` (`RecallWiring()` equality unchanged), `Coordinator`/`RecallKernel` use `FusionConfig(mode="rrf")`, and every output matches `rrf_fuse` byte-for-byte.
- **Fail-Closed Validation (`RecallAdapterError("bad_fusion")`)**:
  - Rejects non-mapping `fusion`, unknown keys outside `{"mode", "memory_reserved_slots", "primary_providers"}`, invalid `mode`, `bool`/negative/`>200`/float/string `memory_reserved_slots`, `memory_reserved_slots` with `mode="rrf"`, or malformed/empty/non-list `primary_providers`.

---

## §3 Documented Evidence-Backed Skips (Items 3 & 4)

1. **Item 3 — Note Paths with Spaces & CJK Characters (Already Fixed by M8)**:
   - Commit `b068e6bf55512b6da1617a671c5247453e06bf68` (`feat/recall-kernel`, ancestor of `release/0.6.0-merge`) implemented `memfw.notes.path_map` (`handelize`, `NotePathMap`, `exact_disk_file`) and hardened `NotesGateway.call("notes_get")` in `src/memfw/notes/mcp.py`.
   - Verified by `tests/test_note_ingest_m8.py` (including `test_handelize_parity_with_qmd_adapter`, `test_note_path_map_strict_exact_handelized_case_and_collision`, `test_notes_get_deterministic_handelized_and_fail_closed`).
   - Action in `recall-fixes`: verify & cite evidence; skip re-implementing.
2. **Item 4 — Write-Norm Checks & Non-Blocking Shadow Gate (Already Implemented by M3/M9)**:
   - Commits `3692af6e` (M3 `WriteGate`), `863a2ded..15fc0f9a` (M9 wiring), and `0d82b5c7` (M14 signer audit) on branch `gemini/memory-write` enforce server-rendered `# title` + `missing_title`, server-stamped `source_app`/`source_session`/`source_path` + `unknown_source_app`, `fact_without_raw_evidence`/`unrecognized_evidence_prefix`, and `privacy` + `missing_fields` (defaulting to `"local-private"`), logging `memory-write-shadow/1` `shadow.jsonl` across all 6 entry paths without blocking in `shadow` mode.
   - Verified by `tests/test_memory_write_v1.py` & `tests/test_m9_write_gate_wiring.py`.
   - Action in `recall-fixes`: verify & cite evidence; skip duplicating on `gemini/recall-fixes`.
