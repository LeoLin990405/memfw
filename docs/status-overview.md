# Vault status overview

Run `memfw status --root ./vault --full` for the human-readable view.
Add `--json` to get the same collected overview as structured data.
`memfw status` by itself reports the memory and event-log summary.

The overview reads local metadata. Add `--probe` to test recall explicitly.
This submits one fixed synthetic query through the public recall implementation.
It can contact configured retrieval services that support the read-only probe.
The output contains retrieval mode, reason codes and elapsed milliseconds.

The probe loads `vault.yaml` `runtime.recall.adapters` with the loader that
`two_stage` uses: each `module:factory` is imported and built as described in
[ports and recall §4.1b](ports-and-recall.md#41b-operator-configured-recall-adapters).
A configured adapter therefore receives the synthetic query once, so its
factory and lookup must not write to the vault. Bundled adapters whose lookup
can write are not imported. These are BM25S, PageIndex outside `mode: titles`,
and QMD or Qdrant when catalog admission is enabled. An entry belongs to a
bundled adapter by the top-level package of its spec, so
`memfw_adapter_bm25s.provider:factory` is held back like
`memfw_adapter_bm25s:factory`. When the installed adapter registrations cannot
be read or verified, every bundled adapter package is held back. A held entry
still gets the checks `two_stage` can make without importing it: its provider
name must be valid and unique. It is then reported as
`source_degraded:<name>`, so a configured BM25S adapter with
`adapter_mode: on` and a `weight` above 0 means `--probe` is never `ok` (with
`adapter_mode: off` or `shadow` it does not take part and the probe can be
`ok`; with `weight: 0.0` the probe reads `probe_failed`). Everything else
about a held entry is not checked: a missing or
non-callable factory, options that only the adapter validates, PageIndex
without options, or QMD and Qdrant with an incomplete catalog configuration
still read `source_degraded:<name>` where `two_stage` stops with
`config_error`. The overview's state and exit code are then those it gives
when the probe itself meets `config_error` (exit 1); `two_stage` itself exits
2, so only the probe's own outcome is matched, not `two_stage`'s. An entry that is not held and fails to load, such as a
module that cannot be imported, a missing factory or a duplicate provider
name, stops the probe as `two_stage` does. The retrieval segment is then
`degraded` with `probe_failed`, and `data.error` is `config_error`. An empty
vault without an FTS index reports retrieval `degraded` and exits with code 1.
When the FTS index answers and no semantic source is configured (no embedder
and no recall adapter), the missing semantic side is not a degradation:
retrieval is `ok` and `data.semantic` is `"none"`.

`--deadline-ms` accepts integers from 1 through 60000 and defaults to 5000.
The clock starts with section collection, after CLI startup. Each collected
section gets an equal base share of the deadline (an unprobed retrieval takes
no share). The boundaries are cumulative: section *i* must finish within *i*
shares of the start, so time an earlier section leaves unused carries over to
the next ones. The last section runs to the overall deadline. The
order is memories, conversations, notes, tiers, catalog, candidates,
retrieval and cost. A timed-out operation may finish in its daemon thread
after its result has been discarded. The process can exit without joining it.
The elapsed process budget allows up to two additional seconds for startup
and output.

`--runs` accepts integers from 1 through 100 and defaults to 20. Numeric
values must be ASCII digits only (no `_`, full-width digits or surrounding
spaces). The four overview options `--probe`, `--deadline-ms`, `--runs` and
`--watch` require `--full`. When the arguments include `--full` or one of
these options, a status argument error emits one stderr line,
`error: <code>`, with exit code 2. Other argument errors keep the standard
usage message of plain `memfw status`. The codes are `requires_full`, `invalid_deadline_ms`,
`invalid_runs`, `invalid_watch`, `invalid_now` and `invalid_status_arguments`.

## Output fields

The document has `schema`, UTC `generated_at`, `overall` and `segments`.
The schema identifier is `status-overview/1`. The `overall` object has
`state` and a `reasons` array. Each segment has these two keys and puts its
details under `data`. The `deadline` segment omits `data`.

| Section | Details |
| --- | --- |
| `memories` | Visible memory and change-event counts, layer and tier counts, index presence, event count and log head. |
| `conversations` | Jobs and episodes by state, last-run metadata, summaries written in the last 24 hours, recent run health, bad-output share, per-issue counts and shares, and failed jobs grouped by kind and error code. Uses the worker-state location from conversation configuration. |
| `notes` | Counts of notes, sections and vectors, plus tokenizer and vector availability. Reads `.memfw-notes.sqlite` under the vault root. |
| `tiers` | Hot and cold counts, body bytes and physical disk bytes. |
| `catalog` | Schema, generation, counts and safe projection metadata for `catalog.sqlite3` under the vault root. The core wheel includes the shared read-only catalog reader. |
| `candidates` | Pending total and oldest pending age in whole days. |
| `retrieval` | Probe mode, reasons and elapsed milliseconds. `by_provider` keeps each safely identified adapter separate. `by_source` groups by source category. Defaults to `not_probed`. |
| `cost` | `utc_day` and `last_7_days` usage from run-report `backend_usage`. `tokens` is the sum of recorded `tokens_in` and `tokens_out`. An unrecorded metric is `null`. |

### Overview fields

The collector takes one UTC timestamp for the frame. The global
`memfw --now <ISO-8601 timestamp> status --full` option can fix that timestamp.

| Path under `segments` | Meaning |
| --- | --- |
| `memories.data.changed_7d` | Integer `added`, `updated` and `retired` counts from log events in the inclusive rolling seven-day window. `retired` counts a transition to that lifecycle. |
| `memories.data.conflicts_open` | Visible memories with a nonempty `open_question.conflicts` list and no `resolved_by`. |
| `notes.data.index` | `notes`, `sections`, UTC `last_indexed_at` and `pending_embeddings` for the vault's single index. The database modification time supplies the timestamp. A vector index counts sections without a vector. An FTS-only index has zero pending embeddings. |
| `conversations.data.backends` | Backends sorted by reported ID. Each has `queue` counts (`pending`, `running`, `failed`), `runs` (`n`, `done`, `issues`, `success_rate`) and `last_run` (`finished_at`, `state`). |
| `conversations.data.summary_failed` | Number of failed chunk and session summary jobs in the state database. |
| `cost.data.by_backend` | Recorded `tokens_in`, `tokens_out` and `cost_usd` per backend for `today` (UTC) and `last_7d`. |
| `candidates.data.pending_count` | Count from the default `candidates-review` list. |
| `candidates.data.oldest_age_days` | Whole days since the oldest reviewable candidate's `created_at`. A timezone-less value is UTC. An unavailable age is `null`. |

New log summaries retain the lifecycle state needed to count retirements.
An older compacted record can contribute a retirement only if it still
contains that lifecycle evidence.

Backend run outcomes use the selected global run window. The success rate
is `done / (done + issues)`, or zero when there are no outcomes. Queue
counts include the full state database. A job uses the backend of its
recorded attempt, including active attempts. An attempt deferred for budget
keeps the previous association. Unattributed jobs are displayed under the latest reported
backend, or only under the aggregate job counts if there are no backend
reports. The overview keeps the backend's logical ID. Absolute paths and
hosts in that field become `<root>` and `<host>`. Invalid or secret-shaped
IDs are grouped under `other`.

The cost window uses the run start time. Older report rows with the
combined `tokens` estimate contribute no usage. The current worker can
provide the run and queue details even when its run report has no
`backend_usage` object. The cost segment is `unknown` in that case.

`segments.conversations.data.issue_rates` uses the selected run window. For each output
issue the share is its count divided by all output issues plus successful
chunk and session summaries from those runs. It is 0 when the denominator
is 0 and otherwise rounds to four decimals. For example, three truncations
and 97 successful summaries with no other output issues give
`"truncated": {"count": 3, "share": 0.03}`.

Both stdout and stderr use the privacy rules. Free text, result bodies,
queries, raw diagnostic exceptions and unrecognized metadata are omitted.
An absolute path or hostname in a retrieval source label is replaced with
`<root>` or `<host>`, respectively. The other source labels are fixed public
provider names or source categories. Unrecognized job and error labels
are grouped under `other`.
The diagnostic uses committed, stable database files. If a pending SQLite
journal prevents a stable read without filesystem writes, that reader reports
`unreadable`. The notes segment reports `error` with `corrupt` when its index
cannot be opened or parsed. A pending `-wal` or `-journal`, a source that
changes during the read, or an unavailable sqlite-vec reader reports
`degraded` with `unreadable`. The collector opens stable snapshots without
checkpointing.
A custom summary backend is checked against recent run and summary identity.
The conversations segment and `memfw conversations status` share one
`backend_not_in_use` rule: `expect_backend` must be the configured spec or
the backend's model name, and the last 24 hours must hold at least one
summary of the prompt version that backend speaks. `conversations status`
learns the model name and prompt version by building the backend. The
overview never builds it and reads both from the configured spec's latest
worker run (finished runs first; new reports store `backend_spec` and
`prompt_version`), so the state of that run (`ok`, `running`, `degraded`)
does not matter. A run the worker recorded with the backend refused (a
missing API key, `cloud` turned off, an adapter that cannot be imported) is
the spec's latest run as well: both commands then name the backend
`refused:<spec>`, so an `expect_backend` that names the model reports
`backend_not_in_use` until a run succeeds again. When the backend's configuration or version changed after
its last worker run (a new model name in its options, an upgrade that changes
its prompt version), the overview still uses what that run recorded, so the
two commands can differ until the next worker run. The same holds in both
directions when the backend's availability changes between worker runs: after
a lost API key or an uninstalled backend adapter the overview still shows `ok`
(exit 0) while `memfw conversations status` reports the code, and after the
key comes back the overview still shows `backend_not_in_use` while
`conversations status` is `ok`. The next worker run, at most one worker
interval later, settles both. With no worker run of the
spec recorded at all (for example only backfilled summaries), an
`expect_backend` that names the model reads as not in use in the overview
until the first run. The overview looks for the spec's latest run among the
newest 200 runs.
Backend ids hide Google-style API keys (`AIza…`) as `other`, and `host:port`
forms (ports 80 and 443, or 1024 and above except year-like numbers, or any
port after a dotted host) and `127.x` shorthand addresses as `<host>`.
Single-label host names (`nas`, `nas:22`) cannot be told apart from model
names by a general rule and are shown as written; a context-length tag such
as `llama3:8192` reads as `<host>`.
New worker reports record their factory alias in the local database.
Older reports can establish the logical model name. A factory alias requires
a report that identifies its producer.

## States, reasons and exit codes

| State | Effect |
| --- | --- |
| `ok` | The section returned its available status. |
| `degraded` | The section encountered a timeout or reported reduced availability. |
| `error` | The section could not be collected. |
| `absent` | The optional local data source does not exist. |
| `unknown` | Usage has not been recorded in a usable form. |
| `not_probed` | The user did not request a retrieval probe. |

The top-level `overall.state` is the worst section state, treating `absent`,
`unknown` and `not_probed` as neutral. `overall.reasons` lists unique
`<segment>:<code>` values from degraded and errored sections in segment
collection order (memories, conversations, notes, tiers, catalog, candidates,
retrieval, cost), keeping each segment's own reason order.

| Overall | Exit |
| --- | ---: |
| `ok` | 0 |
| `degraded` | 1 |
| `error` | 2 |

| Segment reason | Meaning |
| --- | --- |
| `deadline` | The collector did not return within its collection budget. |
| `corrupt` | The source could not be parsed or validated, or the notes index could not be opened. |
| `unreadable` | The source or its read-only reader is unavailable. |
| `backend_not_in_use` | The expected conversation backend lacks evidence of recent use. |
| `probe_failed` | The recall probe failed or reported degraded health without an identifiable source. `data.error` is `config_error` when an adapter entry could not be loaded. |
| `source_degraded:<source>` | The recall probe identified a degraded source. |
| `no_runs` | The conversation state database exists and has no worker runs. This is informational. |

Worker reason and error buckets recognize the output issue codes
`bad_enum`, `bad_output`, `bad_shape`, `item_looks_like_url`,
`missing_summary`, `missing_tag_key`, `not_json`, `secret`,
`summary_too_long` and `truncated`. They also recognize `backend_budget`,
`backend_deadline`, `backend_not_in_use`, `backend_refused`,
`backend_unavailable`, `worker_starved` and `other`.

Retrieval `data.health_reasons`, `data.by_provider` and `data.by_source` use these fixed heads from
[retrieval-health/1](retrieval-health-codes.json):

| Category | Reason heads |
| --- | --- |
| Retrieval capability | `adapters_busy`, `adapters_shadow`, `adapters_timeout`, `embedder_mismatch`, `expansion_empty`, `meta_index_stale`, `qmd_live_read_errors`, `resolver_error`, `semantic_empty`, `semantic_off`, `semantic_partial`, `semantic_unavailable`, `summaries_unavailable`, `vectors_partial` |
| Source health | `fallback_forced`, `fts_fallback`, `grep_fallback`, `route_fallback`, `source_busy`, `source_error`, `source_fallback`, `source_skipped`, `source_timeout`, `source_unavailable` |
| Empty and informational | `access_not_recorded`, `all_sources_failed`, `empty_degraded`, `keyword_only`, `no_match`, `page_empty`, `withheld`, `withheld_only` |

An empty synthetic lookup with healthy sources is OK. The overall probe keeps
the public recall health signal, except that `semantic_unavailable` is dropped
when no semantic source is configured (`data.semantic: "none"`); an empty
reply is then `no_match` instead of `empty_degraded`. When an embedder or a
recall adapter is configured, a missing semantic answer still degrades the
probe.

## Human-readable view

The view starts with `总体：<state>` and an optional list of reasons. The
`记忆` block holds memories, candidates, tiers and retrieval. The `知识库`
block holds notes and catalog. The `模型处理` block holds conversation and
cost data. A retrieval adapter configuration error (`data.error:
config_error`) is shown as `（配置错误）` after its reason code. The `需要你处理`
block shows applicable actions in the following order. Each command is text. For a non-default vault, the command includes
`--root <root>`.

| Rule | Trigger | Command |
| --- | --- | --- |
| `segment_error` | A segment is in the error state. | `memfw status --full --json` |
| `candidates_backlog` | At least one candidate awaits review. | `memfw candidates-review` |
| `summary_failed` | At least one chunk or session summary job failed. | `memfw conversations status` |
| `truncation_high` | The truncation share is at least 0.05. | `memfw conversations status` |
| `retrieval_degraded` | The explicit probe reports degraded retrieval. | `memfw status --full --probe` |

The view uses the numbers and ISO timestamps from the same collected frame.
In a pipe it emits plain text, and values stay whole at narrow widths.

## Watch mode

Use `memfw status --full --watch 5` for a five-second frame interval. A bare
`--watch` uses 30 seconds. Intervals must be integer seconds of five or more.
The interval starts at the beginning of each frame. Each view frame begins
with `memfw status <generated_at>`. With `--json`, each frame is one compact
JSON line. The command flushes each completed frame. Adding `--probe`
requests one probe per frame. A frame does not start a new probe while the
previous frame's probe is still running, including an adapter search that
the probe started and stopped waiting for; that frame reports retrieval as
`degraded` with `deadline`.

SIGINT and SIGTERM finish the current frame and exit with code 0. The
handlers are installed as soon as the command knows it is in watch mode, so a
signal before the first frame also exits with code 0 and no output. Test
runs can stop automatically after a positive number of frames with
`MEMFW_TESTING=1 MEMFW_STATUS_WATCH_FRAMES=<n>`. With `MEMFW_TESTING=1`,
`MEMFW_STATUS_WATCH_READY_FILE=<path>` makes the command create that file
after installing its handlers and wait for a signal before the first frame.

## Synthetic example

An initialized empty vault with no worker database or notes index has exit
code 0. This excerpt shows how optional sections are represented.

```json
{
  "schema": "status-overview/1",
  "generated_at": "2026-12-04T12:00:00+00:00",
  "overall": {"state": "ok", "reasons": []},
  "segments": {
    "notes": {"state": "absent", "reasons": [], "data": {}},
    "retrieval": {"state": "not_probed", "reasons": [], "data": {}},
    "cost": {
      "state": "unknown",
      "reasons": [],
      "data": {
        "utc_day": {"tokens": null, "cost_usd": null},
        "last_7_days": {"tokens": null, "cost_usd": null}
      }
    }
  }
}
```
