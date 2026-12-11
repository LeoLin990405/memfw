# Context Pack Extensions (`memory_context` v=2)

This document describes the opt-in extensions to MCP `memory_context` v=2 introduced by `extend-memory-context` (ADR-engine-02): per-slot budgets, phase-based assembly (`start`, `query`, `closing`), optional `task` and `recall` slots, advisory writeback checklists, and assembly metering.

All extensions are **off by default**. When all four switches below are unset or false, `memory_context` v1/v2 responses, `tools/list`, and `resources/list` remain byte-identical to v0.8.0.

## 1. Configuration Switches (`vault.yaml`)

Configure under `runtime.context` in `<vault>/vault.yaml`:

```yaml
runtime:
  usage:
    enabled: true            # required for metering and memory_used
  context:
    extended: true           # enables slot_budgets, phase, query, session_ref
    recall: true             # enables recall slot (requires extended: true)
    metering: true           # enables v=2 assembly metering (requires runtime.usage.enabled: true)
    task:
      view_file: <task-view> # path to read-only memfw-task-view/1 JSON file
      max_items: 5           # optional positive integer, default 5
      privacy: local-private # optional: public | shared | local-private (default local-private)
```

Fail-closed rules:
- `extended`, `recall`, and `metering` are enabled **only** when set to YAML boolean `true`. Strings (e.g. `"true"`), integers (`1`), `null`, or lists are treated as off.
- `recall` is active only when `extended` is also `true`.
- `metering` is active only when `runtime.usage.enabled` is also `true`.
- `task` requires a mapping with a non-empty string `view_file`; otherwise the `task` slot does not exist.
- `task.privacy` defaults to `local-private`. Empty strings, whitespace, `null`, non-strings, or unknown values fall back to `local-private`. Under default clearance (`public,shared`), `local-private` task entries are hidden (empty slot, not degraded).
- If the vault is missing or `vault.yaml` cannot be read, all switches fail closed.

## 2. Read-Only Task View Format (`memfw-task-view/1`)

The `task` slot reads a read-only JSON export produced by an external task ledger. memfw never writes this file and never infers tasks from memories, recall hits, or conversations.

```json
{
  "schema": "memfw-task-view/1",
  "generated_at": "2026-11-20T12:00:00+00:00",
  "tasks": [
    {
      "id": "task-1",
      "title": "Synthetic task title",
      "status": "in_progress",
      "next_step": "Verify contract tests",
      "updated_at": "2026-11-20T11:30:00+00:00",
      "branch": "feat/synthetic-task"
    }
  ]
}
```

Field rules:
- `schema`: must be `"memfw-task-view/1"`.
- `generated_at`: UTC ISO-8601 timestamp with timezone.
- `tasks[]`:
  - `id`: matches `^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$`.
  - `title`: string (truncated to 200 characters in `ContextItem.label`).
  - `status`: one of `open`, `in_progress`, `blocked`, `done`. Entries with `status == "done"` are excluded.
  - `next_step`: string (truncated to 1000 characters in `ContextItem.text`).
  - `updated_at`: ISO-8601 timestamp; unfinished tasks are sorted newest-first, capped at `max_items` (default 5).
  - `branch`: optional string (`null` when absent).
- Missing `view_file` degrades only the `task` slot with `degraded: "unavailable"`; invalid JSON or schema degrades it with `degraded: "error"`. Error messages and logs never include file paths.

## 3. `recall` Slot

When `extended: true` and `recall: true`, the `recall` slot calls `Runtime.recall_query` (`two_stage`) using the caller's policy and identity:
- Produces `ContextItem` cards (`kind: "card"`) in recall order.
- For vault memories, `text` is a verbatim prefix of `memory_get` body text (up to 1000 characters, no rewriting, no ellipsis).
- Each card carries `attrs` with keys `source`, `at`, `epistemic`, `stale`, `disputed`, and `score` (`null` when absent).
- `query` is never included in `pack_version` or responses.

## 4. Per-Slot Budgets (`slot_budgets`)

When `extended: true`, `memory_context` v=2 accepts an optional `slot_budgets` object mapping known slot names to integer token limits in `1..100000`. Slots omitted from `slot_budgets` continue using `limit_tokens`.

**`slot_budgets` has no default values — meter first.** By design (ADR-engine-02), this change sets **no** default per-slot budgets: omitting `slot_budgets` preserves v0.8.0 truncation for every slot. Operators should enable metering first, collect real session data, and review `memfw eval context-usage` before introducing default slot budgets in a follow-up change.

## 5. Phases and Advisory Closing Writeback (`memfw-writeback/1`)

When `extended: true`, `phase` accepts `start`, `query`, or `closing`:
- `start`: assembles opening slots (defaults to `["core"]`; `recall` and `query` are not allowed).
- `query`: assembles only `["recall"]` (requires `recall` enabled and non-empty `query` up to 512 chars).
- `closing`: assembles no slots and returns an advisory writeback checklist (`schema: "memfw-writeback/1"`, `advisory: true`).

**The writeback checklist is advisory only.** Calling `phase: "closing"` never writes to the vault, `events.jsonl`, `_candidates/`, or any proposal store. Each suggestion names a `kind`, `evidence` (formatted per the shared reference table, excluding `task:` items), optional `hint` / `text`, and `tool` (`"memory_remember"`).

## 6. Metering and `memfw eval context-usage`

When `runtime.usage.enabled: true` and `runtime.context.metering: true`:
- Every v=2 `memory_context` call (including `unchanged: true` and `closing`) records ids and numeric metrics into the vault's disposable usage store (`<usage-dir>/<vault-key>.sqlite3`, mode `0600`, directory `0700`, 90-day / 100k-row retention).
- Metering never records `query`, titles, body text, or `attrs` values. Write failures are swallowed without affecting responses.
- `memory_used` additionally accepts non-memory item ids (such as `task:<id>` or card refs) that were returned to the same `(session_ref, app)` within the retention window.

Summarize metering and item use rate read-only (never writes or updates file mtime):

```bash
memfw eval context-usage --vault <vault> --days 7 --json
```

- `--days` defaults to `7` (valid range `1..90`; invalid values exit with code `2`).
- If the usage store does not exist, prints `{"exists": false}` and exits with code `3`.
- Output contains only aggregate counts, token percentiles (`p50`/`p95`), and `use_rate` — never item ids, `session_ref`, or app names.

## 7. Extension Points

- `memfw.context.slots.OPTIONAL_SLOT_SPECS`: read-only mapping of slot name to `OptionalSlotSpec(name, phases, timeout_s, enabled)`. Phase checks, `tools/list` slot enums, and default timeouts are derived from this table.
- `memfw.context.writeback.WritebackGenerator` / `WRITEBACK_GENERATORS`: ordered read-only registry consulted by `closing`; the fixed `memfw-writeback/1` outer envelope is always assembled by memfw, with `free` registered last.
