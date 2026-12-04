# Vault status overview

Run `memfw status --root ./vault --full --json` to get a machine-readable
overview. Omit `--json` for the same document with indentation. The original
`memfw status` command is still the memory and event-log summary.

The overview reads local metadata. Add `--probe` to test recall explicitly.
This submits one fixed synthetic query through the public recall implementation.
It can contact configured retrieval services that support the read-only probe.
The output contains retrieval mode, reason codes and elapsed milliseconds.

`--deadline-ms` sets the shared collection budget. It accepts 1 through 60000
and defaults to 5000. A slow section can time out while other sections return
their results. A timed-out I/O operation may finish after its result was
discarded.

## Output fields

The JSON schema identifier is `status-overview/1`. Every section has a
`state` and a `reasons` array. Section details depend on what is available.

| Section | Details |
| --- | --- |
| `memories` | Visible memory and change-event counts, layer and tier counts, index presence, event count and log head. |
| `conversations` | Jobs and episodes by state, last-run metadata, summaries written in the last 24 hours, recent run health, bad-output share, per-issue counts and shares, and failed jobs grouped by kind and error code. Uses the worker-state location from conversation configuration. |
| `notes` | Counts of notes, sections and vectors, plus tokenizer and vector availability. Reads `.memfw-notes.sqlite` under the vault root. |
| `tiers` | Hot and cold counts, body bytes and physical disk bytes. |
| `catalog` | Schema, generation, counts and safe projection metadata for `catalog.sqlite3` under the vault root. The core wheel includes the shared read-only catalog reader. |
| `candidates` | Pending total and oldest pending age in whole days. |
| `retrieval` | Probe mode, reasons and elapsed milliseconds, with a breakdown by source category when available. Defaults to `not_probed`. |
| `cost` | `utc_day` and `last_7_days` usage from worker run reports. `tokens` are the run's combined token count, which can be an estimate made by the worker. `cost_usd` is present only as a recorded amount or `null`. |

`conversations.issue_rates` uses the last 20 runs by default. For each output
issue the share is its count divided by all output issues plus successful
chunk and session summaries from those runs. It is 0 when the denominator
is 0 and otherwise rounds to four decimals. For example, three truncations
and 97 successful summaries with no other output issues give
`"truncated": {"count": 3, "share": 0.03}`.

Free-text fields and unrecognized metadata are omitted. Where the published
schema counts occurrences by label, an unrecognized label is grouped under
`other`. Source names and parameters in retrieval reasons are removed.
The diagnostic uses committed, stable database files. If a pending SQLite
journal prevents a stable read without filesystem writes, that reader reports
`source_unavailable`. It does not checkpoint or repair the database.
An existing sqlite-vec projection also reports `source_unavailable` when its
extension cannot be loaded. A custom summary backend is checked against the
identity recorded by recent runs. A factory alias alone cannot establish that
the currently configured backend produced those summaries.

## States, reasons and exit codes

| State | Effect |
| --- | --- |
| `ok` | The section returned its available status. |
| `degraded` | The section encountered a timeout or reported reduced availability. |
| `error` | The section could not be collected. |
| `absent` | The optional local data source does not exist. |
| `unknown` | Usage has not been recorded in a usable form. |
| `not_probed` | The user did not request a retrieval probe. |

The top-level `overall` is the worst section state, treating `absent`,
`unknown` and `not_probed` as neutral. `reasons` lists the unique reasons
from degraded and errored sections in lexical order.

| Overall | Exit |
| --- | ---: |
| `ok` | 0 |
| `degraded` | 1 |
| `error` | 2 |

| Reason | Meaning |
| --- | --- |
| `deadline` | The collector did not return within its collection budget. |
| `collection_failed` | The section's status source could not be read or parsed. |
| `backend_not_in_use` | The expected conversation backend lacks evidence of recent use. |
| `worker_starved` | The worker's recent runs did not advance its backlog. |
| `worker_degraded` | A recent worker run was degraded or refused. |
| `source_unavailable` | A source or its read-only reader was unavailable. |
| `probe_failed` | The explicit recall call did not yield usable health. |
| `usage_unrecorded` | No usable usage values are recorded. |

Worker reason and error buckets recognize the output issue codes
`bad_enum`, `bad_output`, `bad_shape`, `item_looks_like_url`,
`missing_summary`, `missing_tag_key`, `not_json`, `secret`,
`summary_too_long` and `truncated`. They also recognize `backend_budget`,
`backend_deadline`, `backend_not_in_use`, `backend_refused`,
`backend_unavailable`, `worker_starved` and `other`.

Retrieval reasons use these fixed heads from
[retrieval-health/1](retrieval-health-codes.json):

| Category | Reason heads |
| --- | --- |
| Retrieval capability | `adapters_busy`, `adapters_shadow`, `adapters_timeout`, `embedder_mismatch`, `expansion_empty`, `meta_index_stale`, `qmd_live_read_errors`, `resolver_error`, `semantic_empty`, `semantic_off`, `semantic_partial`, `semantic_unavailable`, `summaries_unavailable`, `vectors_partial` |
| Source health | `fallback_forced`, `fts_fallback`, `grep_fallback`, `route_fallback`, `source_busy`, `source_error`, `source_fallback`, `source_skipped`, `source_timeout`, `source_unavailable` |
| Empty and informational | `access_not_recorded`, `all_sources_failed`, `empty_degraded`, `keyword_only`, `no_match`, `page_empty`, `withheld`, `withheld_only` |

An empty synthetic lookup with healthy sources is OK. The overall probe keeps
the public recall health signal. For example, a lexical lookup can report
`empty` with `no_match` in its source category while the overall probe
reports `semantic_unavailable` because an embedder is absent.

## Synthetic example

An initialized empty vault with no worker database or notes index has exit
code 0. The following excerpt shows how optional sections are represented.

```json
{
  "schema": "status-overview/1",
  "overall": "ok",
  "reasons": [],
  "conversations": {"state": "absent", "reasons": []},
  "notes": {"state": "absent", "reasons": []},
  "retrieval": {"state": "not_probed", "reasons": []},
  "cost": {"state": "unknown", "reasons": ["usage_unrecorded"]}
}
```
