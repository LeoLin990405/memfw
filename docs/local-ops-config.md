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
  (Note: `memfw candidates-review` enforces its own literal fail-closed rule per
  `write-gate-wiring-v1` §4.5 where any set non-`"human"` value blocks agent overrides.)
- `MEMFW_CACHE_DIR`: Optional absolute directory overriding the root of rebuildable
  per-vault derived projections/caches (default when unset or blank:
  `<home>/.local/share/memfw`). Relative paths, `..` traversal segments, symlinks,
  control characters, and paths inside the vault root are rejected fail-closed.

### `vault.yaml` Keys

```yaml
runtime:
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
   integer counts—never raw filesystem paths or arbitrary strings.
