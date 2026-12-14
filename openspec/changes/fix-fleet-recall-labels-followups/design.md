# fix-fleet-recall-labels-followups design

Target: `0.8.3-a`
Base: `STAGING_BASE` (`d1d53cbb57bf02298bd5df034d9d397e98890189`, `agy/083-a-staging` including `sliceA-r8` on `v0.8.2` `4438e615a4101b458a3a5213ad396710e2806d48`)

---

## 1. Problem (What this fixes and why)

G5 (`add-fleet-recall-labels`, switch `mcp.fleet_recall_labels`, default off) shipped in `v0.8.2` with four label-worker follow-ups (G5 r2 audit M1, M2, M5, M7, `%TAG`) plus one pre-existing non-label memory metadata worker bug (int082a M-9, incorporated via Planner Ruling Q3 as a default-on repair exception with rollback switch):

1. **M1 (oversized question file overruns deadline)**: `open_questions` and `read_hits` in `src/memfw/recall/builtin.py` check `deadline` before each file, then call `path.read_bytes()` / `repository.get()` with no size check. A 60 MB question file written directly to `memories/` (bypassing the write gate) drives the worker 1.3–1.4 s past `memory_labels: 0.3` and causes subsequent immediate retries under `max_inflight: 1` to fail with `source_busy:memory` (4/5 busy in D0).
2. **M2 (late worker exit holds `max_inflight` slot)**: `BoundedGatewayRunner` releases the `recall_inflight` slot only in `_worker`'s `finally:` block after `fn()` returns (`notes_gateway_loader.py:345-347`). `open_questions` only checks `deadline` before each file and `run_source` returns immediately on `pending.wait(cutoff)` timeout, so a worker finishing its current file 10–170 ms after `cutoff` still holds the slot when an immediate retry (< 10 ms) arrives (`busy >= 1` under `max_inflight: 1`).
3. **M5 (pending-transaction race silently drops labels)**: `open_questions` and `read_hits` catch `(MemfwError, OSError, UnicodeDecodeError, ValueError)` around `repository.get()` and then call `_raise_if_pending` (`repository.pending_path.exists()`). If a concurrent write transaction removes `.pending.json` after `repository.get()` failed in `assert_no_pending()` (`core/repository.py:690-696`) but before `_raise_if_pending` runs, labels are silently dropped with `degraded == {}`.
4. **`%TAG` bypasses byte prefilter**: In `open_question_labels_for` (`builtin.py:963-969`), `prefilter(raw)` checks `b"\\"`, `b"!!"`, `b"!<"`, and verbatim UTF-8 needles, missing YAML `%TAG` prefix redefinitions (e.g., `%TAG !e! tag:yaml.org,2002:` + `!e!binary ...`). Native `memory_search labels=true` labels the row while Fleet misses it.
5. **M7 (incomplete documentation)**: `docs/local-ops-config.md` lists only `archived` and `sensitivity` as cases where Fleet is stricter than native `labels=true`, omitting anchors/aliases, > 2 MB files, flow-map frontmatter, YAML directives rejected by Fleet row admission, and pending transactions.
6. **int082a M-9 (metadata worker ignores deadline)**: `_collect_visible_concept_latest` (`fleet_compat.py:2479-2569`, running as `source:memory_metadata` whenever Fleet recall returns memory hits, regardless of `mcp.fleet_recall_labels`) scans all `memories/*.md` without checking any deadline. On a 1,500-memory vault with `source_timeouts.memory: 0.3` (or `0.1`), `run_source` returns on time while the worker continues running for hundreds of milliseconds to seconds, causing immediate retries under `max_inflight: 1` to fail with `source_busy:memory` and zero memory rows (19/20 busy in D0).

Without these fixes, deployments setting `runtime.recall.max_inflight` periodically lose the entire `memory` source on moderate vaults (even with `mcp.fleet_recall_labels` off), and M5 silently drops labels during concurrent writes instead of reporting `source_error:memory_labels`.

---

## 2. Options & Design Decisions

### 2.1 M1: Pre-read `os.lstat` and 2 MiB size limit
- **Choice**: Add keyword-only `max_bytes: int | None = None` to `_scanned_question_ids`, `open_questions`, `open_question_index`, and `open_question_labels_for` (`read_hits`). When `max_bytes is not None`, stat each candidate path with `os.lstat(path)` before any `read_bytes()` or `repository.get()`: skip on `OSError`, non-regular files (`not stat.S_ISREG(info.st_mode)`), or `info.st_size > max_bytes`, without setting `degraded`. Fleet (`fleet_compat.py`) passes `max_bytes=_MAX_MEMORY_FILE_BYTES` (2 MiB, referencing the existing constant without duplicating its value). Native callers (`Runtime.open_question_labels`, `_with_open_question_labels`) do not pass `max_bytes` (`None`), preserving native behavior byte-for-byte.
- **Alternative rejected**: Adding a new `degraded` reason code for oversized files — rejected because Fleet row admission already excludes files > 2 MB, so skipping them does not alter labels and avoids changing the `mcp-fleet-compat-v1` contract.

### 2.2 M2 & M-9: Worker deadline checkpoints and bounded 0.1 s caller grace
- **Choice**:
  - Labels worker (`builtin.py`): keep existing pre-file `_check_deadline(deadline)` checks and add `_check_deadline(deadline)` immediately after every `repository.get()` call in `open_questions` and `read_hits`.
  - Metadata worker (`fleet_compat.py`): add keyword-only `deadline: float | None = None` to `_collect_visible_concept_latest` and check `if deadline is not None and time.monotonic() >= deadline: raise TimeoutError` before processing each directory entry.
  - Caller grace (`fleet_compat.py`): define module constant `RECALL_WORKER_GRACE_SECONDS = 0.1` and `_RECALL_GRACE_SOURCES = frozenset({"memory_labels", "memory_metadata"})`. In `run_source`, ONLY for `source in _RECALL_GRACE_SOURCES`, when `pending.wait(cutoff)` returns `"timeout"`, wait for worker completion up to `min(RECALL_WORKER_GRACE_SECONDS, max(0.0, recall_deadline + RECALL_WORKER_GRACE_SECONDS - time.monotonic()))` using `pending.add_done_callback(done_event.set)` + `done_event.wait(grace)`. Because `BoundedGatewayRunner._worker` (`notes_gateway_loader.py:345-347`) calls `registry.release(key)` in `finally` *before* `pending._fire_callbacks()`, `done_event.wait()` unblocks only after the `recall_inflight` slot is released. Any late result or exception is discarded and `run_source` still reports `SourceScope(source, "timeout", f"source_timeout:{source}", ...)`. When the worker itself raises `TimeoutError` within `cutoff`, `status == "error" and isinstance(value, TimeoutError)` already maps to `source_timeout:<source>` (not `source_error`).
- **Alternatives rejected**:
  - Releasing the `recall_inflight` slot in `run_source` on caller timeout: violates `max_inflight` concurrency cap while the daemon worker is still running.
  - Applying grace to all sources: explicitly out of scope; other sources (`memory`, `notes`, `conversations`, pointer adapters) keep zero diff.

### 2.3 M5: Typed `PendingTransactionError(IntegrityError)`
- **Choice**: Add `class PendingTransactionError(IntegrityError)` in `src/memfw/core/errors.py`. `Repository.assert_no_pending` (`src/memfw/core/repository.py:690-696`) raises `PendingTransactionError` with the exact `v0.8.2` message `"A pending transaction needs explicit \`memfw recover\`"`. In `builtin.py` (`open_questions` and `read_hits`), catch `except PendingTransactionError: if raise_pending: raise; continue` *before* `except (MemfwError, OSError, UnicodeDecodeError, ValueError): continue`, and delete `_raise_if_pending`.
- **Compatibility**: Because `PendingTransactionError` subclasses `IntegrityError` -> `MemfwError`, all existing `except IntegrityError` and `except MemfwError` callers retain identical behavior.

### 2.4 `%TAG` byte prefilter bypass
- **Choice**: Add `b"%TAG" in raw` to `prefilter(raw)` in `open_question_labels_for` (`builtin.py:963-969`), handing any file containing `%TAG` to full `repository.get()` parsing. Unparseable `%TAG` files still raise `IntegrityError` inside `repository.get()` and are silently skipped without `degraded`.

### 2.5 Rollback switch `runtime.recall.memory_metadata_deadline` (default-on repair exception)
- **Choice**: Add `_memory_metadata_deadline_enabled(vault_yaml: VaultYamlSnapshot | None) -> bool` adjacent to `_fleet_recall_labels_enabled` in `fleet_compat.py`. Reads `vault_yaml.config.get("runtime", {}).get("recall", {}).get("memory_metadata_deadline")` from the per-request `VaultYamlSnapshot` (no server restart needed): returns `False` **only** when `value is False` (including YAML 1.1 bare `false`/`no`/`off`), and `True` when missing, `True`, non-boolean (`"false"`, `0`, `null`, etc.), or unreadable/non-mapping. Does not emit `config_error`, is not registered in `recall_wiring.parse_wiring` (so `v0.8.2` can roll back without rejecting the key), and is not shown in `memory_status`.

---

## 3. Data Flow & Persistent State

- **Config**: `vault.yaml` (`mcp.fleet_recall_labels`, `runtime.recall.memory_metadata_deadline`, `runtime.recall.source_timeouts`, `runtime.recall.total_timeout_seconds`, `runtime.recall.max_inflight`) is read once per request via `self._runtime.fleet_recall_config(repo)` into `VaultYamlSnapshot` and `RecallWiring`.
- **Inflight slots**: `BoundedGatewayRunner.submit(..., registry=self._runtime.recall_inflight, key=f"source:{source}", total_limit=total_cap)` reserves a slot before spawning the worker and guarantees `registry.release(key)` runs before `pending._fire_callbacks()`, which wakes `done_event` in `run_source`'s grace wait.
- **Persistent state**: Zero new files, zero schema changes, zero writes to the vault during recall.

---

## 4. Failure Modes & Recovery

| Failure mode | Detection | Handling / Recovery |
|---|---|---|
| Worker overruns `cutoff` by more than `RECALL_WORKER_GRACE_SECONDS` (0.1 s) under heavy host load | `load_sensitive` timing tests / immediate retry `source_busy:memory` | Documented known issue; response still returns by `recall_deadline + 0.1 s`, slot releases when worker finishes. |
| Worker raises `TimeoutError` inside `cutoff` | `status == "error" and isinstance(value, TimeoutError)` in `run_source` | Mapped to `source_timeout:memory_metadata` / `source_timeout:memory_labels`, never `source_error`. |
| Operator sets `memory_metadata_deadline: "false"` (quoted) or `0` or `null` | Non-bool treated as enabled (`True`) | Documented in `docs/local-ops-config.md` (alongside YAML 1.1 bare `no`/`off` producing `bool False`). |
| Metadata deadline regression suspected | Operator sets `runtime.recall.memory_metadata_deadline: false` | Takes effect on next request without restart; restores `v0.8.2` metadata worker path. |

---

## 5. Deviations from OpenSpec Draft ("偏离")

1. **Native callers of `open_question_labels_for` and `max_bytes` parameter**:
   - **Fact**: `open_question_labels_for` in `src/memfw/recall/builtin.py` is also called by native paths in `src/memfw/runtime/runtime.py:3264` (`Runtime.open_question_labels`) and `src/memfw/runtime/runtime.py:4671` (`_with_open_question_labels`), neither of which passes `deadline`, `relevant_only`, `raise_pending`, or a size cap.
   - **Design**: `max_bytes: int | None = None` is added as a keyword-only parameter to `_scanned_question_ids`, `open_questions`, `open_question_index`, and `open_question_labels_for`. The `os.lstat` regular-file and size check runs only when `max_bytes is not None` (`fleet_compat.py` passes `max_bytes=_MAX_MEMORY_FILE_BYTES`), keeping native `memory_search labels=true` byte-for-byte unchanged and avoiding an L3→L4 import cycle.
2. **Full-repository grep of exception class-name outputs (`type(exc).__name__`, `__class__.__name__`, `repr(exc)`)**:
   - **Fact**: `grep -rnE 'type\([^)]*\)\.__name__|__class__\.__name__|repr\(' src/memfw` on `STAGING_BASE` (`d1d53cbb`) yielded 31 `type(*exc).__name__` sites and `repr(...)` calls on strings/tuples/values (none on exceptions). Reviewing every site:
     - `capture/review.py:67`, `meta/frontmatter_schema.py` (8 sites), `meta/ide_prereceive.py:599`, `meta/rulesync_bridge.py:1238`, `okf/normalize.py:435`, `okf/lint.py:86`, `retrieval/sparse_hybrid.py:303`, `conversations/worker.py:1156,1901`, `conversations/adapter.py:531,547`, `history/reredact.py:726-729`, `history/cli.py:260`, `ports/registry.py:160,217`, `dream/skills/draft.py:250`, `dream/dedup_lsh.py:705`, `context/slots.py:570`: operate on non-`Repository` exceptions (YAML, OSError, sqlite3, subprocess, adapter/thread start) where `assert_no_pending` cannot execute.
     - `conversations/cli.py:734,773,785`: `except (ConversationError, MemfwError, OSError)` precedes `except Exception`, so `PendingTransactionError` (subclass of `IntegrityError` -> `MemfwError`) is handled as `MemfwError` before `type(exc).__name__`.
     - `context/slots.py:545`: `_log.warning("context slot %s degraded: %s (%s)", provider.name, reason, type(exc).__name__)` logs to the `memfw.context.slots` Python logger. All `Repository`-reading slot providers (`CoreSlotProvider`, `TopicsSlotProvider`, `CurrentSlotProvider`) wrap reads in `_vault_read` (`context/slots.py:189-197`), which converts pending `IntegrityError` to `SlotDegraded("pending_recovery")` whenever `.pending.json` exists, so `type(exc).__name__` is `"SlotDegraded"` in steady state (and `RecallSlotProvider` catches `MemfwError` in `context_sources.py:198`; `DEFAULT_SLOTS` runs `core.build_raw` outside `assemble_pack`). Only if a concurrent write removes `.pending.json` in the microsecond window between `assert_no_pending()` and `_vault_read`'s `pending_path.exists()` could `PendingTransactionError` appear in that internal log line; no external JSON/CLI response exposes it.
   - **Conclusion**: Zero external outputs change class name; no HOLD required.
3. **Metadata deadline vs `run_source` `cutoff`**:
   - **Fact**: `run_source("memory_metadata", ..., deadline=...)` computes `cutoff = min(recall_deadline, deadline, started_mono + limits.timeout_for("memory_metadata", math.inf))`, whereas `memory_deadline` only folds `recall_deadline` and `source_timeouts.memory`.
   - **Design**: `_compat_recall_run` computes `metadata_deadline = min(memory_deadline, started_mono + limits.timeout_for("memory_metadata", math.inf))` and passes it as `deadline=metadata_deadline` to `run_source` AND (when `_memory_metadata_deadline_enabled(vault_yaml)` and `math.isfinite(metadata_deadline)`) as `deadline=metadata_deadline` to `_collect_visible_concept_latest`. Thus the worker deadline is identical to `run_source`'s `cutoff` even when `source_timeouts.memory_metadata` is configured explicitly.
4. **`PendingTransactionError` message**:
   - **Fact**: OpenSpec draft `design.md` §1 and §2.3 wrote `"pending transaction"` (the message of `builtin.py:713` `_raise_if_pending`), whereas `src/memfw/core/repository.py:696` (`assert_no_pending`) raises `"A pending transaction needs explicit \`memfw recover\`"`.
   - **Design**: `assert_no_pending` preserves the exact `v0.8.2` message `"A pending transaction needs explicit \`memfw recover\`"` so CLI/MCP pending outputs remain byte-for-byte identical.

---

## 6. Known Issues (Post-Merge)

- FTS worker blocked on SQLite `BEGIN EXCLUSIVE` still overruns its cutoff and holds its `max_inflight` slot until SQLite unlocks (int082a M-9 second half).
- Under heavy host load where a single file parse or callback release takes longer than `RECALL_WORKER_GRACE_SECONDS` (0.1 s), an immediate retry under `max_inflight: 1` can still see `source_busy:memory`.
- Native `labels: true` vs Fleet differences listed in `docs/local-ops-config.md` remain intentional by design.

---

## 7. Verification

- D0 baseline reproduction on `v0.8.2` (`4438e615`) across py3.14 & py3.11 (M1, M2, M5, `%TAG`, M-9).
- Canon TDD red → green regressions on py3.14 & py3.11 (`tests/test_fleet_recall_labels_followups_*.py`), with timing tests marked `@pytest.mark.load_sensitive`.
- Closed-state byte-for-byte parity vs `v0.8.2` (`4438e615`): dual-off normalized Fleet `recall`, native `memory_search labels=true`, `memory_status`, `tools/list`, `initialize`, and pending `memfw show` / MCP `memory_get`.
- G5 acceptance suite S (`194a9235`) overlaid & run on py3.14 & py3.11; `ruff check .`, `ruff format --check` on changed files, `mypy`, and full py3.14 suite via `full-run.py`.
