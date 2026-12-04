# Status overview design

## Command and callers

The existing `status` command keeps its existing handler when `--full` is absent. The new branch runs before the legacy repository opener. JSON and indented output use the same `status-overview/1` document. The MCP surface stays as it is. Dashboard callers can read this document with no dependency on the CLI presentation.

| Section | Reads and returns |
| --- | --- |
| `memories` | Runtime status and its visible memory counts, layer and tier counts, index existence and event log count and head |
| `conversations` | Worker status, job/episode counts, last-run metadata, summaries by recognized prompt version, run reasons and issue rates over up to 20 runs. Also groups failed jobs by kind and error code. |
| `notes` | The notes status counts, known tokenizer, vector flag and documented typed metadata from the vault's `.memfw-notes.sqlite` |
| `tiers` | The tier status counts, body bytes and physical disk bytes |
| `catalog` | Catalog status for `catalog.sqlite3`, including schema, generation, counts and recognized projection metadata |
| `candidates` | Candidate status totals and oldest pending age in whole days |
| `retrieval` | With `--probe`, one call to the public recall entry with a fixed synthetic query and a limit of one. Publish only health mode, fixed reasons and elapsed milliseconds for the overall probe and its reported source categories. |
| `cost` | Totals for the current UTC day and the rolling 7 days, from recorded run-report token counts or explicit comparable amounts. An unrecorded metric is unknown. |

Use the existing path resolver for worker state and the existing vault-relative defaults for notes and catalog. Compute each issue's share as its count divided by the sum of all output-issue counts and successful chunk and session summaries from the same window. Use four decimal places and zero for an empty denominator. Always include `truncated`, even with count zero. Run status retains safe legacy fields. Where its metadata is user-controlled, retain values only when their type and provenance can be expressed with a fixed vocabulary or a canonical typed form. Omit unrecognized names and free text, or group unrecognized job and error labels under `other`. Never publish raw exceptions, hit data, paths, provider identifiers, config text or bodies. Log heads may use the verified event digest format.

## State and reason codes

Every section carries `state` and `reasons`. Field-level issue counts use `bad_enum`, `bad_output`, `bad_shape`, `item_looks_like_url`, `missing_summary`, `missing_tag_key`, `not_json`, `secret`, `summary_too_long` and `truncated` from the worker's output issue set. Known worker health codes are `backend_budget`, `backend_deadline`, `backend_not_in_use`, `backend_refused`, `backend_unavailable` and `worker_starved`. Failed job and run reason buckets use those known codes and `other` for other values.

| Reason | State and meaning |
| --- | --- |
| `deadline` | degraded. The section used its available time. |
| `collection_failed` | error. The source could not be read or parsed. |
| `backend_not_in_use` | degraded. The worker expected another backend or it produced no recent summary. |
| `worker_starved` | degraded. Recent runs made no progress on a backlog. |
| `worker_degraded` | degraded. A recent run was degraded or refused. |
| `source_unavailable` | degraded. A required reader or retrieval source was unavailable. |
| `probe_failed` | degraded. The explicit recall call did not produce usable health. |
| `usage_unrecorded` | unknown. Existing reports provided no usable usage data. |

A missing optional source is `absent` with an empty reason list. Retrieval without a probe is `not_probed` with an empty list. Retrieval reasons additionally use the static reason heads in `retrieval-health/1`: `access_not_recorded`, `adapters_busy`, `adapters_shadow`, `adapters_timeout`, `all_sources_failed`, `embedder_mismatch`, `empty_degraded`, `expansion_empty`, `fallback_forced`, `fts_fallback`, `grep_fallback`, `keyword_only`, `meta_index_stale`, `no_match`, `page_empty`, `qmd_live_read_errors`, `resolver_error`, `route_fallback`, `semantic_empty`, `semantic_off`, `semantic_partial`, `semantic_unavailable`, `source_busy`, `source_error`, `source_fallback`, `source_skipped`, `source_timeout`, `source_unavailable`, `summaries_unavailable`, `vectors_partial`, `withheld` and `withheld_only`. Drop reason parameters even when upstream validates them. A healthy empty synthetic lookup is OK. A fallback or unhealthy empty reply is degraded.

The top-level state takes the worst section state in the order `error`, `degraded`, `ok`. Absence, unknown usage and an omitted probe are neutral. Top-level `reasons` is the sorted union of reasons from degraded or errored sections. Exit codes are 2, 1 and 0 for error, degraded and ok respectively.

## Deadline, storage and recovery

Start one monotonic collection deadline, 5000 ms by default and configurable from 1 through 60000 ms. Start independent collectors under the shared deadline so a slow section spends only its own remaining time and leaves results from other sections available. Use bounded daemon workers and collect only results completed before the deadline. An expired section publishes `degraded` with `deadline`. Workers hold no writable state and provide no shutdown join that can extend the CLI response. Cancellation of arbitrary Python or native I/O is best effort. The caller can retry with a higher deadline.

Repository status, tier measurements and candidate statistics use read-only Markdown, log and filesystem metadata operations. Reuse the existing SQLite status queries with explicitly read-only connections. Use SQLite URI `mode=ro` with an immutable read where appropriate to prevent SQLite from creating or updating WAL shared-memory sidecars. Treat sources changing during an unlocked read as unsafe to report when a source change is detected. Diagnostic reads never initialize, migrate, rebuild or repair a database. An unreadable or corrupt source degrades only its own section's availability, with an error state and a fixed reason.

The recall probe uses the public recall path with index preparation, usage and access recording, and shadow logging disabled. It reads only existing local projections and may contact retrieval backends configured for the vault. The ordinary collection invokes neither recall nor network. No status data is persisted. A caller can repeat it after fixing an unavailable source or rebuilding a projection through the existing maintenance commands.

Use synthetic tests to check missing and corrupt sources, typed projections, issue-rate arithmetic, fixed probe input, degraded health, deadline isolation, filesystem bytes and mtimes and the privacy canary. Compare stdout, stderr and exit code for both legacy formats using the same synthetic fixture across pinned revisions. Independent spec acceptance is a separate task.
