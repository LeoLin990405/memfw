# Contract: searchable-memory-v1

Status: v1.0, 2026-11-22. Author: Claude. Plan: `change-event-separation-plan-20261123.md`.

## Purpose
A vault holds two kinds of documents. **Memories** are what agents recall. **Change events** are structured operational audit records: target, reason, before/after, rollback and validation. Both stay in the vault unchanged. Every search projection returns memories by default and change events only when asked.

## 1. Definition (one predicate, one place)
- `memfw.searchable.is_change_event(memory) -> bool` returns True **iff** at least one of the memory's tags starts with the `ChangeEventMarker.tag_prefix` already defined in `memfw/projection.py` (currently `fleet_path:feedback-change-event-`).
- There is no second definition. The QMD projection's `include_change_events` and this predicate read the same `ChangeEventMarker`. The projection code is changed to call the predicate.
- **Fail-open toward keeping**: a malformed tag, a tag merely containing the prefix (not at the start), a title starting with "Fleet change event" without the tag, or a `type: change-event` key without the tag all count as **not** a change event. This means the document is treated as an ordinary memory. A wrong exclusion would hide a real memory, and that is the worse error.
- The prefix match is case-sensitive and checked on the raw tag string after NFC normalisation. Path traversal or a prefix in any other field does not count.

## 2. Default exclusion
Every projection below excludes change events unless the caller opts in:

| Projection | Opt-in |
| --- | --- |
| Built-in FTS5 search (`memfw search`, MCP `memory_search`) | `scope="events"` or `include_change_events=True` |
| Recall kernel memory list (`recall`) | `scope="events"` (events only) or `scope="all"` (events listed separately, see §3) |
| bm25s adapter index build | not indexed by default; adapter setting `include_change_events: true` |
| Qdrant adapter sync | same as bm25s |
| QMD projection | unchanged (`include_change_events`, default false) |

An excluded document is never deleted, rewritten or moved. Excluding it only affects what a projection indexes or returns.

## 3. Opt-in behaviour
- `scope="events"` returns **only** change events. Each row carries `kind: "change-event"`.
- `scope="all"` returns memories and events as **two separate lists** (`results` and `events`). They are never interleaved or fused into one ranking.
- `recall(intent="progress")` keeps returning memories in `results` and additionally fills `events` (max 5). Other intents never fill `events`.
- Invalid `scope` values are rejected with reason `invalid_scope`. Unknown values do not fall back to the default.
- Each channel reports its own scope `hit_count`. The events channel is one extra scope row, source `events`, and that row's `hit_count` counts only the events round. Memory, notes and conversation rows count only their own channel, whether or not events are open. The events row is absent when events are off (the default).

## 4. Accounting
- Every index build and sync report has `skipped.change_event: <int>`.
- `retrieval_health` (and `memfw status`) reports `memory_documents` and `change_event_documents` separately.
- Invariant: `memory_documents + change_event_documents == vault_documents_considered`. A build that breaks the invariant fails with reason `searchable_accounting_mismatch` and keeps the previous index.

## 5. Must not
- Change, move or delete any vault file, the git history, or any change event.
- Weaken an existing privacy, retired or withheld rule. Exclusion is applied **after** those rules, never instead of them.
- Add a network call or a new dependency.
- Change any existing test. New tests only.

## 6. Acceptance (black box)
A synthetic vault holds memories, change events, near-misses and one private event:
- 3 memories.
- 2 change events (tag `fleet_path:feedback-change-event-…`).
- 1 near-miss title-only (title "Fleet change event x", no tag).
- 1 near-miss mid-string tag (`note:fleet_path:feedback-change-event-x`).
- 1 private change event.

| Case | Expected |
| --- | --- |
| default search for a term in all docs | 3 memories + 2 near-misses; 0 events |
| `scope="events"` | 2 events (private one withheld per existing rules), each `kind: change-event` |
| `scope="all"` | `results` as default; `events` as `scope="events"`; no id in both |
| bm25s / Qdrant build | `skipped.change_event == 2` (the private one counted under privacy, not here) |
| `recall(intent="progress")` | `events` non-empty, ≤ 5; `intent="fact"` → `events` empty |
| `scope="bogus"` | rejected, `invalid_scope` |
| accounting | memory + event counts sum to considered; tampered count → `searchable_accounting_mismatch`, old index kept |
