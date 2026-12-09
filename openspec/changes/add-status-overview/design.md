# Status overview design

## Command and callers

The `--full` branch collects a single `status-overview/1` document before opening any sources for rendering. JSON prints that document. The Rich view reads the same document and formats four sections and the applicable operator actions. A watch repeats this collect-and-render cycle in the foreground and measures each interval from the start of its frame. Its signal handlers request a stop after the current frame. The existing `status` handler serves the legacy formats. Dashboard callers and MCP continue to use their existing entry points.

| Section | Reads and returns |
| --- | --- |
| `memories` | Runtime status and its visible memory counts, layer and tier counts, index existence and event log count and head |
| `conversations` | Worker status, job and episode counts, last-run metadata, recent summaries and issue rates. `--runs` sets the report window from 1 to 100 and defaults to 20. |
| `notes` | The notes status counts, known tokenizer, vector flag and documented typed metadata from the vault's `.memfw-notes.sqlite` |
| `tiers` | The tier status counts, body bytes and physical disk bytes |
| `catalog` | Catalog status for `catalog.sqlite3`, including schema, generation, counts and recognized projection metadata |
| `candidates` | Candidate status totals and oldest pending age in whole days |
| `retrieval` | With `--probe`, one call to the public recall entry with a fixed synthetic query and a limit of one. Publish only health mode, fixed reasons and elapsed milliseconds for the overall probe and its reported source categories. |
| `cost` | Totals for the current UTC day and rolling seven days, from `backend_usage` on run reports. A source with no usable usage is unknown. |

Use the existing path resolver for worker state and the existing vault-relative defaults for notes and catalog. Compute each issue's share as its count divided by the sum of all output-issue counts and successful chunk and session summaries from the same window. Use four decimal places and zero for an empty denominator. Always include `truncated`, even with count zero. Run status retains safe legacy fields. Where its metadata is user-controlled, retain values only when their type and provenance can be expressed with a fixed vocabulary or a canonical typed form. Omit unrecognized names and free text, or group unrecognized job and error labels under `other`. Never publish raw exceptions, hit data, paths, provider identifiers, config text or bodies. Log heads may use the verified event digest format.

## State and reason codes

The top-level document contains `schema`, UTC `generated_at`, `overall` and `segments`. Every segment has `state`, `reasons` and `data`. A segment that hits the deadline omits `data`. The published reason vocabulary and field-level worker and retrieval codes are in the [status overview guide](../../../../docs/status-overview.md).

`overall.state` takes the worst section state in the order `error`, `degraded`, `ok`. Absence, unknown usage and an omitted probe are neutral. `overall.reasons` contains sorted unique `<segment>:<code>` values from degraded or errored segments. Exit codes are 2, 1 and 0 for error, degraded and ok respectively. The CLI prints only a fixed single-line code for a status argument error.

## Deadline, storage and recovery

Start one monotonic deadline as section collection begins, 5000 ms by default and configurable from 1 through 60000 ms. Walk the declared section order. Give each collector the remaining time divided by the number of remaining sections. An expired section publishes `degraded` with `deadline` and collection advances. Each daemon worker has a separate result queue, so an unfinished call cannot publish after its budget or delay process exit. A test run with `MEMFW_TESTING=1` can delay one worker using `MEMFW_STATUS_SLOW_SEGMENT=<section>:<milliseconds>`.

Repository status, tier measurements and candidate statistics use read-only Markdown, log and filesystem metadata operations. Reuse the existing SQLite status queries with explicitly read-only connections. Use SQLite URI `mode=ro` with an immutable read where appropriate to prevent SQLite from creating or updating WAL shared-memory sidecars. Treat sources changing during an unlocked read as unsafe to report when a source change is detected. Diagnostic reads never initialize, migrate, rebuild or repair a database. An unreadable or corrupt source degrades only its own section's availability, with an error state and a fixed reason.

The recall probe uses the public recall path with index preparation, usage and access recording, and shadow logging disabled. It reads only existing local projections and may contact retrieval backends configured for the vault. The ordinary collection invokes neither recall nor network. No status data is persisted. A caller can repeat it after fixing an unavailable source or rebuilding a projection through the existing maintenance commands.

Use synthetic tests to check missing and corrupt sources, typed projections, issue-rate arithmetic, fixed probe input, degraded health, deadline isolation, filesystem bytes and mtimes and the privacy canary. Compare stdout, stderr and exit code for both legacy formats using the same synthetic fixture across pinned revisions. Independent spec acceptance is a separate task.
