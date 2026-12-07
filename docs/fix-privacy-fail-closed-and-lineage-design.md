# fix-privacy-fail-closed-and-lineage

Target 0.8.3. Baseline `afb90a5591f7ef435233fb28c2bace9459efbbe3`.
One pull request, three commit groups (G1 read rule, G2 derived privacy, G3 content tombstone).

## What this fixes

Three gaps stay open if this change is not made.

- G1. Some readers treat a missing privacy value as public (`recall` class `none`, catalog `normalize_privacy(None|"")`, and a Fleet hit whose Markdown disappeared after indexing, which is kept and labeled `public`). A remote clearance (`public,shared`) can then return an untagged or already-deleted memory.
- G2. A dream lesson, skill draft, or experience draft does not carry privacy, so a private source can be restated at a wider level. `memfw handoff` JSON has no privacy field and does not drop bodies the clearance forbids.
- G3. Delete tombstones record an id, not the content. `memfw add`, `memory_remember`, the session worker, dream, and OKF import can write the same body back under a new id.

## Switches

| Key | Default | Off means |
| --- | --- | --- |
| `privacy.missing_default_unified` | on | Read paths keep today's classifiers and the disappeared-file snippet. |
| `write.tombstone_check` | on | Deletes do not record a content hash, and no write entrance checks one. |

Both keys are nested mappings in `vault.yaml`. Absent config, a non-mapping section, a missing key, or a non-boolean value is **on**. Only a real boolean `false` turns a switch off. That is fail-closed: a typo cannot reopen the leak. `Repository._validate_config_mapping` still accepts the mapping; it does not reject the vault, because an invalid flag must not make an existing vault unreadable.

Product default is on. Rollback is setting both flags to `false`. With both off, search, recall, Fleet results, event details, candidate bytes, and index files match the baseline. The new read-only command `memfw privacy audit` is present either way; it does not write and it is not an MCP tool. MCP tool names are unchanged.

## Constitution §2

1. **Default bytes unchanged.** Involved. The constitution asks for new behavior behind a switch that defaults off. This change is a security fix, so constitution rule 6 wins and both switches default on (proposal). Rule 1 is met by the rollback: both flags `false` restores baseline bytes for outputs, the MCP tool list, and index contents. Comparison is in the delivery report (D6), not a wholesale re-record.
2. **Single admit path.** Involved. New vault writes still go through `Repository.add` → `memfw_catalog_contract.admit()`. Tombstone refusal happens before `admit()`. No second writer is added. `normalize_privacy` is not changed: callers that need the unified level substitute it before `admit()`.
3. **Layers.** Involved only as a constraint. No allowlist growth in `tests/test_architecture_layers.py`. The new helper `memfw.core.content_tombstone` is core. Dream and the worker call it; the catalog contract package does not import memfw.
4. **One package per PR.** Overridden by the proposal: one PR, three commit groups. `packages/memfw-catalog-contract` is not modified. `packages/memfw-catalog` gains an optional `tombstone_hashes` table created only when a delete records a hash. `SCHEMA_VERSION` stays 3.
5. **Mature open source.** Not involved. No new dependency. Hashing is `hashlib.sha256`. Text normalization is a local copy of `normalize_dedup_text` (`normalize_tombstone_text` in `memfw.core.content_tombstone`). Core is L2 and must not import dream (L3). A unit test asserts the two functions return the same text.
6. **Fail closed.** Involved. Unreadable tombstone state rejects the write with the fixed code `tombstone_unreadable` and no path, home directory, SQLite text, or stack. An unrecognised privacy value stays `unknown` and is never admitted. A missing-like value uses `legacy_privacy_default` only when the privacy switch is on; otherwise the baseline classifier remains. Errors from `memfw add --apply` use the fixed code `tombstoned` and do not echo the body.
7. **Embedding fingerprint.** Not involved. No embedder or index-route change. A disappeared file the clearance does not admit is dropped at admission, not replaced by another search path.
8. **Honest eval.** Involved as a constraint. The public bank is not retuned. `memfw privacy audit` is an impact estimate (below), not a quality score. The real-vault count (E3) is not run by this change.
9. **One source of truth.** Involved. The content hash is stored on the DELETE event (`details.content_hash`, hex only, no body). That event is the truth. Compaction keeps the key in the summary, and the write gate reads both the live `events.jsonl` tail and the compacted summaries under `.log/`. `.memfw/content-tombstones.jsonl` and the catalog table `tombstone_hashes` are derived. A missing sidecar is an empty derived index. They are written only when the write switch is on.
10. **One writer.** Involved. Only `Repository.delete` (which `memfw forget run --action hard` already calls) appends the hash, and it already holds `.memfw.lock`. The sidecar append happens in that same locked method. Agents still write only candidates. `candidate-apply` is still the admission path; `--override-tombstone` records a `tombstone_override` event through `Repository` and then calls `Repository.add`. Privacy of a memory is still decided by `admit()` after the tombstone gate.
11. **Author does not review their own code.** Involved as process. Delivery includes a fresh-context adversarial review. This document does not approve the merge.

## G1 — one read rule

`normalize_privacy` and `recall.policy.classify_privacy` keep their baseline return values. Changing them would relabel every catalog record and would make strict recall (`clearance {"none"}`) drop untagged memories even for a local caller with no remote clearance. The spec's "no clearance sees everything" rule stays.

The single function is `memfw.ports.privacy.unified_read_level`. When `unified` is false it is `effective_level`. When `unified` is true, an absent key or YAML null is read as absent, so the base level is `legacy_privacy_default` (`local-private` when unset). An empty string, whitespace-only value, or non-string (number, list, bool, mapping) is `local-private` even when that default is `public`. Tags and a top-level `sensitivity` still only tighten. The string `"secret"` stays `unknown`. The strings `"none"` and `"null"` stay catalogue spellings of public.

Call sites when the switch is on:

- `Runtime.privacy_admits` (CLI `search` / `recall`, native MCP `memory_search` including `two_stage`, and any other exit that uses the runtime clearance). It passes `unified` into `admit_privacy_values`. For a non-level string it re-reads the live frontmatter so a numeric or list value is judged before `MemoryDocument` stringifies it. A failed re-read does not widen access.
- Fleet live files: `FleetCompatEngine` binds the switch for the request; `_compat_privacy_level` / `_fm_privacy_level` then call `unified_read_level`. Unbound callers keep the baseline (the context default is off).
- Disappeared file: in `_compat_memory_search`, a hit whose Markdown is gone is classified from the newest history frontmatter, else the hybrid index frontmatter (section text is not read). No readable copy is `local-private`. If the newest history object named by the event log is missing, that copy is not readable and an older file is not used. When the switch is on and the clearance does not admit that level, the hit is dropped: no snippet, title, id, or `public` label, counted as a privacy withhold. An admitted `public` or `shared` copy keeps the previous row and is labeled no wider than the recovered level (a shared hit is not labeled `public`). A public file that disappears during search still reports `source_error`. `memory_explore` uses this search with `allow_missing_after_search=True`. The switch off keeps the previous snippet.
- `memfw okf export --clearance` and `memfw project obsidian` pass the same switch into `admit_document_for_clearance` / `document_privacy_class`. A malformed field is replaced with `local-private` before `admit()`, so `normalize_privacy("")` → public does not apply even when the legacy default is public. Absent and null take that default. Present strings stay raw: `none` and `null` remain catalogue spellings of public, and sensitivity can still tighten them. `memfw projection export` reads a malformed value (empty, whitespace, or non-string) as `local-private`, the same as an explicit `local-private`, not as `unknown`. An absent key or YAML null takes the legacy default. An unknown level string such as `confidential` stays `unknown`. QMD=1's default export skips a missing key, `local-private`, and `unknown`, so those bodies are not written. QMD=0 with no `--skip-privacy` writes malformed values the same way it writes explicit `local-private`, and still withholds an unknown string. `--skip-privacy local-private` also skips that unknown string. `--skip-privacy unknown` skips only unknown strings. A whitespace meta-index privacy is `unknown` and is skipped when that class is skipped or the export is off-host. Off-host still drops `local-private` and `unknown`. Public and shared are written unless the skip list names them. When the privacy switch is on, `resolve` stamps that missing-key level and `filter_decision` uses it for a clearance that names `public`, `shared`, or `local-private`, including off-host. A join that is not `ok` keeps the same internal key set to null and does not carry a level. A clearance of only `none` stays on the catalogue verdict. A clearance that also contains `none` expands it to `public` and `shared` before the membership check, matching catalogue admission, so `{none, local-private}` keeps a missing key whose legacy default is public or shared. Off-host still drops a stamped `local-private`. The printed `privacy_class` is unchanged. The switch off keeps the baseline. `normalize_privacy` itself is unchanged. A Fleet request reads this switch from the repository config and still accepts `vault.yaml` once. Fleet recall's worker threads copy the request context, so the switch bound on the request is visible on the recall and notes-gateway workers.

`memfw/index/read_path.py` is the stdlib copy of `effective_level` for the read-only HTTP service. It is not changed, so `tests/test_mm0_privacy_clearance.py` still matches. The HTTP service does not see the vault switch; remote MCP and CLI exits above are the spec's entrances.

## G2 — derived privacy

When `privacy.missing_default_unified` is on:

- A lesson's `new_memory.privacy` is `inherited_privacy` of its source documents, each source judged by `unified_read_level`. No source → `local-private`. `unknown` cannot be stored; it is stored as `local-private`.
- A skill draft's frontmatter gains `privacy`. Session records have no privacy field; a missing session privacy is `local-private`.
- An experience draft gains `privacy` on the payload, which is the dry-run JSON `document` object beside `title` and `tags`. `memfw experience draft --apply` also writes that same string at the candidate file's frontmatter top level. The only source token is `mem:<id>`. A bare id, or `memory:<id>`, is ordinary text and is not a source. No `mem:<id>` source → `local-private`. The input schema does not grow a required field.
- `memfw handoff --format json` gains `privacy` and `memories` after `build_pack`, so pack unit tests stay stable. References are `mem:<id>` tokens (`[A-Za-z0-9][A-Za-z0-9_-]{0,127}`) in any stored turn. The last 600 turns still bound `recent_turns`; they do not bound citation lookup. Clearance comes from `MEMFW_MCP_CLEARANCE` (`None` means no filter). Items the clearance rejects are omitted entirely (no title, no body). A withheld body of at least 8 stripped characters is removed even when `build_pack` already cut it to the 1024-byte turn or 2048-byte goal (the cut keeps the `…`). The longest withheld text is replaced first, and the scrub runs again after `memories` is attached. If any withheld text still remains, or a withheld body is shorter than that floor and cannot be scrubbed, `privacy` is `local-private` instead of the included level. Otherwise `privacy` is the strictest level among items actually included; if none are included it is `local-private`.

When the switch is off, those fields are not added. Open questions keep their existing "stricter of the two sides" rule.

## G3 — content tombstone

`content_hash` is the hex sha256 of `normalize_tombstone_text(body)` (NFKC, strip, casefold, collapsed whitespace, CJK gaps removed), the core copy of `normalize_dedup_text`. It is not the raw `body_content_hash` (`sha256:` prefix) used on candidates.

Writer: `Repository.delete`, under `.memfw.lock`. `memfw delete --apply` and `memfw forget run --action hard --apply` both call it. The DELETE event `details` gain `content_hash` only when `write.tombstone_check` is on. The body is not stored. The same method appends `.memfw/content-tombstones.jsonl` lines `{"event_id","hash","memory_id"}` and, if `MEMFW_CATALOG_DB` points at an existing catalog file, inserts into `tombstone_hashes(hash, deleted_at, event_id)` without bumping `SCHEMA_VERSION`.

Lookup unions the sidecar, DELETE events in the live `events.jsonl` and in compacted summaries, and the catalog table when that file exists. `content_hash` is on the summary whitelist, so `compact_log` does not drop it. A sidecar, catalog, or summary container that exists but cannot be parsed rejects the write (`tombstone_unreadable`). A missing sidecar is an empty derived index, not an error. No catalog file means no compacted deletes.

Gates when the switch is on:

- `memfw add --apply` refuses before `Repository.add`, exit code 1, JSON `{"error":"tombstoned","status":"tombstoned"}`, body not printed.
- `memory_remember`, OKF import, and dream staging still write the candidate and set a real boolean `tombstoned: true` when the normalized body (or the dream claim text) matches. On a dream concept file that flag is also the frontmatter top-level key, which is the observation point; the nested candidate object keeps its own copy.
- The conversation worker does not stage a claim that fails verify-first, including a verbatim copy of a deleted body. A claim that passes verify-first is staged by `DreamClaimStager`, and that stager sets `tombstoned: true` when the normalized claim matches a recorded hash. The worker does not modify `conversations/adapter.py` or `history/conversations.py`.
- `memfw add --apply` and `memfw candidate-apply --apply` refuse with one JSON object. The refusal code is the string `tombstoned` in both `error` and `status` (that string contains `tombstone`). When the tombstone state cannot be read, the same shape uses `tombstone_unreadable`, the body is not echoed, and nothing is admitted. Attachment source trust stays out of this change; the name reserved for that later change is `source_trust: untrusted`.
- `memfw candidate-apply --apply` refuses a candidate with `tombstoned: true` or a matching hash, unless `--override-tombstone`. The override admits through `Repository.add` and appends a `tombstone_override` event (`EventKind.TOMBSTONE_OVERRIDE`, classified non-memory) whose details are exactly three keys: `operation`, `memory_id`, and `content_hash`.

When the write switch is off, delete events do not record a hash, `is_tombstoned` is false and does not read the sidecar, dream staging does not mark candidates, and `candidate-apply` ignores a frontmatter `tombstoned: true`. `add` matches the baseline. Hashes written while the switch was off are not recorded, so turning it back on does not block those bodies. `memfw update --body`, `memfw supersede`, putting a file back by hand and running `fsck`, and a candidate that already holds a deleted body are outside this change. CLI `memfw memory-related` does not apply clearance (known gap G6, follow-up `fix-memory-related-clearance`).

## Audit

`memfw privacy audit --json` is read-only. It counts memories that the historical fail-open reading would show to a remote clearance and the unified reading would not. Fail-open means a missing-like field counts as `public` unless a tag or sensitivity is stricter. The unified reading is `unified_read_level`. Explicit `public` is not counted. The same count is reported for every remote entrance, because the rule is one function; it is not a live before/after of paths that already used `effective_level` (those already hide a missing key, so a live diff would be 0 and would not match the scenario). Entrances: `cli_search`, `cli_recall`, `mcp_memory_search`, `mcp_memory_search_two_stage`, `fleet_memory_search`, `fleet_memory_explore`, `fleet_recall`. The JSON has counts only: no id, title, body, or path.

## Failure

- Bad switch value → treated as on.
- Tombstone log unreadable → write rejected, code `tombstone_unreadable`, no path.
- Override without the flag → candidate stays unapplied, exit code 1, code `tombstoned`.
- Disappeared file under a local-private clearance → old snippet kept (the spec requires the remote drop only).
- Hash collision of unrelated text → `add --apply` refuses; a human can `candidate-apply --override-tombstone`. The event records the hash, not the text.
