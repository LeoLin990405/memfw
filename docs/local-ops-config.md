# Local Operational Configuration Separation

`memfw` separates **portable vault/runtime configuration** (kept in `<vault>/vault.yaml`
and `MEMFW_*` environment variables) from **host-specific operational topology**
(kept in unversioned, host-local `0600` `ops.toml` and `pipeline.toml` files outside
the public repository).

## 1. Configuration Layers

| Layer | File / Source | Ownership & Visibility | What Belongs Here |
|---|---|---|---|
| **Vault config** | `<vault>/vault.yaml` | Local per-vault (`0600` if sensitive paths are set) | Privacy defaults, budgets, `runtime.recall.*`, `runtime.status.*`, `runtime.ontology.concepts_dir`, `capture.git.*` |
| **Runtime env** | `MEMFW_*` (e.g. `memfw.env`, mode `0600`) | Process environment | `MEMFW_ROOT`, `MEMFW_APP`, `MEMFW_ACTOR`, `MEMFW_CACHE_DIR`, `MEMFW_MCP_CLEARANCE`, `MEMFW_EMBEDDING_*`, secrets/tokens |
| **Pipeline runner** | `<ops-config-dir>/pipeline.toml` (`0600`) | Host-local only, never committed to public repos | `memfw-pipeline` `[pipeline].state_dir`, stage targets, schedules, shrink guards (see `docs/pipeline.md`) |
| **Host ops** | `<ops-config-dir>/ops.toml` (`0600`) | Host-local only, never committed to public repos | Remote backup hosts, NAS mount points, GFS retention schedules, host-specific launchd/systemd units |

## 2. Supported `vault.yaml` & `MEMFW_*` Keys

All keys below are **optional** and default to `None` or neutral numeric thresholds.
No personal username, email, hostname, or absolute path is ever hardcoded as a default.

### Environment Variables

- `MEMFW_ACTOR`: Optional operator/actor identifier override. Empty or whitespace-only
  values are treated as unset (`None`). Control characters are rejected.
  Runtime settings parse and expose this value for consumers. In 0.8.1,
  ordinary runtime writes do not use it to select an actor. `memfw candidates-review`
  reads the environment separately and blocks overrides when the value is set
  to anything other than literal `"human"`.
- `MEMFW_CACHE_DIR`: Optional absolute directory overriding the root of rebuildable
  per-vault derived projections/caches (default when unset or blank:
  `<home>/.local/share/memfw`). An explicit override rejects relative paths,
  `..` traversal segments, symlinks, and control characters. On macOS, use the
  physical path for an override. The default resolves `HOME` to its physical
  location and supports existing cache links outside the vault. Projections
  check the filesystem identity of their actual destination directory before
  any creation or mode change. This check also covers case-insensitive volumes.
  The working graph store (`runtime.working.enabled`, off by default) uses the
  same data root: `<data root>/working/<vault key>.sqlite3`. Symlinks at or
  above the default data root (for example `~/.local` or
  `~/.local/share/memfw` linked to another disk) are followed, as for the other
  projections, as long as the resolved location is outside the vault. Below
  the resolved data root nothing is followed: a `working` that is a symlink or
  not a directory, a store file that is a symlink, a data root inside the
  vault, or an invalid `MEMFW_CACHE_DIR` makes the store unavailable
  (`store_unavailable`; in `memory_context` only the `working` slot degrades).
  The native hooks' usage reads do not take `MEMFW_CACHE_DIR` into account.

### `vault.yaml` Keys

Keep `vault.yaml` at or below 1 MiB (1,048,576 bytes). Fleet routing and notes
gateway setup use the same snapshot. Oversized or unreadable files produce
the public `config_error` code. The internal reasons are `config_too_large`
and `config_unreadable`.

Each memory search or Fleet recall checks the current configuration. The accepted
snapshot supplies recall budgets, adapter selection, lifecycle and privacy
defaults throughout that request. With `labels=true`, the sharing policy for
corroboration also comes from that snapshot. If a replacement is unreadable,
the next request reports `config_error`. Restoring valid YAML lets the following
request use it.

Restart the server to apply edits to `runtime.usage.enabled` (usage signals),
`runtime.search.record_access` (access recording), `runtime.context.current`
(the current context slot) or `runtime.context.current_ttl_days` (its lifetime
in days). Each Runtime keeps the options from its first successful read.

`runtime.memory_parse_cache` (default `true`) keeps parsed memory files in the
process, keyed by each file's device, inode, mode, size, mtime and ctime, so a
search re-parses only files that changed. Output is byte-identical either way;
`false` drops the cache on the next search (a rollback switch, no restart).
`runtime.conversations.list_timeout_ms` (default 20000, 1000 to 120000) stops a
conversation list with `conversation_list_timeout`.

```yaml
runtime:
  memory_parse_cache: true
  conversations:
    list_timeout_ms: 20000
  status:
    # Optional directory where memfw-pipeline writes <stage>/status.json files.
    # Unset (null): memory_status omits the pipeline block and keeps default output.
    pipeline_state_dir: null
    # Meta-index staleness threshold in hours (positive finite number; default 24).
    stale_after_hours: 24
    # Pending candidate backlog age threshold in days (positive finite number; default 7).
    backlog_min_days: 7
  ontology:
    # Optional concept directory override (relative to vault root or absolute).
    # Unset (null): defaults to <vault>/concepts.
    concepts_dir: null

capture:
  git:
    # Optional git commit identity overrides (default null; zero personal defaults).
    author_name: null
    author_email: null
```

In 0.8.1, `capture.git` is available to callers of the configuration parser and
`capture_git_env`. The shipped capture path does not set Git author identity
from these keys.

### Recall and notes gateway

- `runtime.recall.adapter_mode` accepts quoted YAML values `"off"`, `"on"` and
  `"shadow"`. Explicit off disables adapter calls. On includes configured
  adapters in primary recall. Shadow runs adapters separately and leaves
  primary results and health independent. Explicit shadow requires
  `runtime.recall.shadow_log`. Missing or null values for that path in shadow
  mode produce `config_error` at configuration load. An absent mode preserves legacy
  configured adapters in primary recall. In Fleet `recall` and
  `memory_search(mode=two_stage)`, each primary adapter supplies up to 50
  candidates per round. The request's eligibility checks precede fusion and
  paging for English and CJK queries alike.
- `runtime.recall.shadow_log` takes a dedicated absolute file path outside the
  vault. A directory with the vault's filesystem identity is inside that
  boundary under every spelling. On macOS, use the real absolute path.
  Run `pwd -P` in the intended parent directory to get its physical path.
  Its zero-body JSONL contains a query hash and up to 20 admitted IDs,
  with primary results first and distinct shadow IDs filling the remaining
  slots. Fleet checks both sets of hits against the request's visibility,
  lifecycle, time and status rules before logging. Each line also includes timing
  and safe reason codes. Existing parent modes are retained. Symlinks, hard links
  and non-regular files are refused.
  One-shot `memfw recall`, `memfw search --mode two_stage`, and `memfw-mcp` at
  stdin EOF finish an active shadow job after flushing the response. The wait
  uses at most the shadow timeout or two seconds, whichever is shorter. Fleet
  uses a separate bounded quota for optional log writes. A timed-out write
  keeps its log slot until it exits. A dropped write emits `shadow_log_failed`
  once per reason per process on stderr.
- `runtime.recall.provider_timeout_seconds` and `source_timeouts` set provider
  waits. `total_timeout_seconds` covers the recall round and reserves a short
  interval for resolving hits. Fleet recall measures its total deadline from
  request entry. It validates a budget snapshot at gateway startup and
  refreshes it when the configuration file identity, modification time,
  status-change time or size changes. A refresh uses the last validated total
  budget, or the default when no explicit total has been validated. Once read,
  the new limit applies from the original request start. `vault.yaml` has a
  1,048,576-byte limit. An unreadable or oversized current version returns
  `config_error` before a gateway call. Invalid recall settings also report
  `config_error` without echoing configuration values.
  For its notes gateway, the earliest notes source, gateway, or total
  deadline wins. `max_inflight` limits actual workers across overlapping
  requests, including the Fleet notes source. Shadow has its own total budget.
  A shadow job for a busy runtime is skipped. A worker that cannot be
  interrupted holds its slot until it exits; for Fleet `memory_labels` and
  `memory_metadata` (when its deadline is enabled), a timed-out call waits up
  to a `0.1` second grace period (never past `total_timeout_seconds + 0.1`
  seconds) for the worker to release its slot and discards any late result.
  Under heavy load, a worker that exceeds the `0.1` second grace still holds
  its slot until it returns.
  `runtime.recall.memory_metadata_deadline` is a default-on repair exception
  controlling whether the Fleet `memory_metadata` staleness scan stops at the
  same cutoff and uses that `0.1` second grace wait. Only YAML boolean `false`
  turns it off (`no` and `off` also parse as boolean `false` under YAML 1.1;
  quoted `"false"`, `0`, `null`, missing, `true`, or any non-boolean keeps it
  on without `config_error`). It is read per request without restarting the
  server and is not shown in `memory_status`.
- With Fleet compatibility enabled, `mcp.notes_gateway` takes
  `factory: module:callable`, `options`, and optional `timeout_seconds`
  above zero and at most 300 seconds. Omit the timeout to use its default.
  A null `timeout_seconds` produces `config_error`.
  Omit `mcp.notes_gateway` or set it to `null` to disable the gateway.
  Both forms return the same `not_supported` responses from `notes_search`
  and `notes_explore` when they select QMD. Removing the stanza or setting it
  to `null` takes effect on the next request. Restart MCP after changing the
  gateway factory or its options.
  The factory accepts one options mapping and
  provides `search(query, limit)` and `read(path)`.
  The gateway defaults to public/shared clearance, intersected with the
  server clearance. A `notes_search` coverage threshold applies to the
  fraction of query terms found in each hit's visible title and snippet.
- With Fleet compatibility enabled and `mcp.fleet_recall_labels: true`,
  `recall` fills `recall_labels` on memory rows with the open-question labels
  that native `memory_search` returns with `labels: true`:
  `open_question:<id>` and `conflicted`. It is off by default. They follow any
  filter labels the row already had. A question counts only when Fleet could
  return it as a row itself (tenant, source, clearance, lifecycle, and not
  archived as cold or a stub); `since` does not hide it. Fleet is stricter than
  native `labels: true` for questions with YAML anchors or aliases, files over
  2 MB (`2,097,152` bytes, skipped before reading without `degraded`), flow-map
  frontmatter (`{...}`), YAML directives rejected by Fleet row admission (such
  as `%TAG` files whose resolved form Fleet rejects; files containing `%TAG`
  still bypass the byte prefilter for full parsing), pending transactions
  (Fleet fails as `source_error:memory_labels`, while native skips the file),
  archived questions, and `sensitivity`.
  Leaving the key out, `false`, or any value that is not a boolean gives the
  0.8.1 reply. The string `"true"` (quoted) is not a boolean, so it also leaves
  labels off. The YAML loader follows YAML 1.1, so bare `yes`, `on`, `no` and
  `off` are booleans: `yes` and `on` turn labels on, as `true` does. `memory_status` shows the value in effect when the key is set:
  `fleet_recall_labels:on` or `fleet_recall_labels:off` in `info`, plus
  `fleet_recall_labels_not_boolean` when the value is not a boolean. The key
  is read on each request. The label lookup has its own 1.5 second budget,
  shortened by the memory deadline when one is configured and by
  `runtime.recall.source_timeouts.memory_labels` when that is earlier. The
  wait and the lookup worker use the same cutoff; the worker checks the
  cutoff before each file and after each full parse, and on timeout the caller
  waits up to a `0.1` second grace period (capped at `total_timeout_seconds +
  0.1` seconds) for the worker to release its slot and discards any late
  result. A
  lookup that fails, times out or finds no free worker keeps the rows
  unlabelled and reports `memory_labels` in `sources`, `degraded` and
  `retrieval_health` (`source_error:`, `source_timeout:` or
  `source_busy:memory_labels`), which also makes `retrieval_health.mode`
  `degraded`. A file that cannot be read because another process is in the
  middle of a write (a pending transaction) fails the lookup as
  `source_error:memory_labels` (detected by failure type rather than re-checking
  afterwards) rather than dropping only its labels; native
  `memory_search` with `labels: true` still skips such a file. A file that
  does not parse is skipped in both.
- Check new gateway wiring with `tools/list`, `notes_search`, `notes_explore`
  and `recall` using a synthetic public note. Check the server log for
  `shadow_log_failed` and inspect the shadow file separately. Set
  `adapter_mode: "off"` to stop evaluating adapters.

## 3. Security & Privacy Invariants

1. **Zero personal defaults**: Leaving all keys unset preserves existing behavior and
   never injects a personal hostname, volume name, username, or email address.
2. **Fail-closed validation**: Numeric thresholds reject `bool`, `NaN`, `Inf`, and
   values `<= 0`. Path keys reject `..` traversal segments, control characters, and
   symlinks. Unknown keys inside `runtime.status`, `runtime.ontology`, and
   `capture.git` are rejected.
3. **Redacted pipeline status**: When `runtime.status.pipeline_state_dir` is set,
   `memory_status` reads `<state_dir>/<stage>/status.json` using `O_NOFOLLOW` with a
   64 KiB cap and emits only allowlisted status codes, timestamps, booleans, and
   integer `items` and `skipped` counts. Unrecognized warning and error
   values use fixed redaction codes. Invalid numeric fields degrade the stage.
