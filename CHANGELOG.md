# Changelog

All notable changes to memfw. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/). Entries name the pull request that
carried the change; `#N` links to `LeoLin990405/memfw` pull request `N`.

The vault format did not change in `0.4.0` or `0.5.0` either: `vault.yaml`
stays at `schema_version: 1`, and files written by an earlier version keep their
bytes. `0.5.0` changes no memfw data format; MCP replies gain one key (see the
[0.5.0 upgrade notes](#upgrade-notes-040--050)). `0.4.0` adds attachments (a
vault with an `attach` event cannot go back to 0.3.0) and moves two derived
projections out of the vault; see the 0.4.0
[Upgrade notes](#upgrade-notes), the 0.3.0
[Compatibility / upgrade notes](#compatibility--upgrade-notes) and, for
`0.1.x` → `0.2.0`, [Compatibility and upgrade](#compatibility-and-upgrade). Unreleased changes are listed under [`[Unreleased]`](#unreleased) at the end of this file; that section is kept at the end so the line numbers of earlier entries stay stable for `tests/docs_leak_allowlist.json`.

## [0.8.7] — 2026-12-20

Adds four opt-in Mirabase-inspired context compilation, MCP slimming, provenance sync, and evaluation capabilities while preserving byte-identical closed-state defaults (#141).

### Added
- **MCP Toolset Profiles (`--profile lean` / `--toolsets`)** (`src/memfw/mcp/profiles.py`, `src/memfw/mcp/server.py`, `src/memfw/mcp/protocol.py`): opt-in schema slimming via `--profile lean` (`MEMFW_MCP_PROFILE`) exposing 6 high-signal tools (>50% schema size reduction in native mode, >65% in Fleet compat mode) and composable `--toolsets` (`MEMFW_MCP_TOOLSETS`) groups; fails closed on unknown profile/toolset (exit 2) and returns `tool_not_enabled` when calling disabled tools. Default unfiltered mode stays byte-identical.
- **Graded Detail Context Compiler & Prompt-Cache Ordering** (`src/memfw/context/compiler.py`, opt-in `graded_detail` / `cache_friendly_order` on `memory_context`): places slow-changing prefixes (`anchor` → `core` → `memory` → `wiki`) ahead of volatile tails (`notes` → `conversations` → `changes`) with `prefix_fingerprint`, allocates 3-tier detail (`full` → query-focused ±1 paragraph `excerpt` with CJK support → single-line `pointer`) under `limit_tokens`, and explicitly tags superseded items (`newer_source: "older than [cM]"`).
- **In-memory provenance helpers** (`src/memfw/curation/provenance_sync.py`): the library has no runtime caller or persistent state in this release. It deterministically migrates unchanged whitespace-normalized quotes to `new_version` with zero LLM calls, moves altered quotes into a recallable 6-hour `stale` grace window until atomic replacement (`replace_stale_atomically`) or expiry sweep (`sweep_expired_stale`), and preserves multi-source contradictions with `conflict_sources` rather than silently overwriting.
- **C5-Bench 5-Dimensional Context Evaluator** (`eval/c5_bench.py`, `python -m eval.c5_bench --json`): zero-network, zero-LLM evaluator measuring **Complete / Current / Cited / Compact / Consistent** on compiled context packs with deterministic end-to-end synthetic fixtures.

## [0.8.6] — 2026-12-20

Hardens the v0.8.5 BM25S / tiered RecallKernel / extractive wiki fusion stack (#139).

### Added
- **BM25S model file integrity & fsync (`INDEX_FORMAT` 3 → 4)** (`packages/adapters/memfw-adapter-bm25s`): `fsync`s every `*.index.*` matrix file and directory before atomic publish, writes a `{size, sha256}` inventory to `manifest.json` while keeping `docs.json` schema unchanged for closed-state forget-residue parity, verifies files before `bm25s.BM25.load(mmap=True)`, and selects the newest matching base generation by `mtime_ns` descending.
- **BM25S automatic corruption quarantine & rebuild**: `Bm25sProvider.refresh()` catches `ModelIntegrityError` from `store.load()` and falls through to `store.update()` + `store.save()`, quarantining truncated or tampered generations before atomically publishing a clean rebuild; legacy format-3 generations without `model_files` fail closed to eager `mmap=False`.
- **Extractive wiki strict read-only recall & truncation observability** (`src/memfw/wiki/`, `src/memfw/runtime/wiki.py`): `WikiStore.index_rows(readonly=True)` uses SQLite `mode=ro` and falls back to in-memory Markdown scanning on missing, stale, or read-only (`0o555`) vaults without writing; runtime wiki tools surface `truncated: bool` without leaking withheld page counts.
- **Recall `balanced` tier observability & parameter parity** (`src/memfw/recall/`, `src/memfw/runtime/`): records `SourceScope(name, "skipped", "tier", 0, 0)` (registered in `SKIP_REASONS`) without flipping `partial=True` when `tier="balanced"` receives explicit heavy sources; expands `HEAVY_SOURCES` exclusively on `tier="accurate"`; fixed-wave tiers reject invalid `rounds` with `ValueError` and cleanly ignore `shadow_*` hooks.

## [0.8.5] — 2026-12-19

Fuses BM25S delta+mmap indexing, tiered `RecallKernel` with 1-hop SAG escalation, and the extractive wiki (W1–3) with OKF/MCP integration (#138). The date above records the work (#138 `130dbe32`). It first shipped with `v0.8.6` (`2daf910b`, 2026-12-20). There was no separate `v0.8.5` tag.

### Added
- **BM25S delta overlay & mmap loading** (`packages/adapters/memfw-adapter-bm25s`): reuses static matrix hard links across incremental updates via `delta.json` tombstones and token overlays, compacts automatically above `delta_threshold`, and supports optional `include_cards` / `include_wiki` with source revocation checks.
- **Tiered `RecallKernel` (`fast` / `balanced` / `accurate`) + 1-hop SAG** (`src/memfw/recall/sag.py`, `src/memfw/recall/escalate.py`, `packages/memfw-recall`): bounded multi-wave recall with deterministic 1-hop entity/edge expansion, accurate-tier heavy-source gating (`pageindex`, `lightrag`, `graphrag`), and caller clearance preservation across native and Fleet-compatible search paths.
- **Extractive wiki (W1–3) + OKF/MCP** (`src/memfw/wiki/`, `src/memfw/runtime/wiki.py`): curated Markdown wiki pages under `wiki/` with symlink guards, approval/clearance enforcement, optional OKF export (`--include-wiki` intersecting `--clearance`), and MCP recall/read tools.

## [0.8.4] — 2026-12-19

P0 security, transaction, privacy, and CI release-readiness hardening plus Dream `SystemOneShadow` MVP (#136, #137). The date above records the work (#136 `930dae83`, #137 `5cbd58b0`). It first shipped with `v0.8.6` (`2daf910b`, 2026-12-20). There was no separate `v0.8.4` tag.

### Added & Fixed
- **P0 release-blocker closures**: enforced transaction ownership on candidate/write operations, default-deny privacy gates on attachment proxies (`source_trust: "untrusted"` closing risk gap G4), OKF scratch-directory safety, Fleet busy-lock isolation, and CI gate portability.
- **Dream `SystemOneShadow` MVP**: opt-in shadow-mode decision scoring for dream candidates without mutating authoritative vault state.

## [0.8.3] — 2026-12-16

Integration branch on top of `v0.8.2`. What this release adds is read-only or
opt-in (`memfw privacy audit`, `memfw candidate-apply --override-tombstone`,
`python -m eval.risk_matrix`, the `zero_flip` gate). The fixes listed under
"On by default" take effect on upgrade, and each has a rollback setting in
`vault.yaml`. With those fixes rolled back, the CLI and MCP answers stay
byte-for-byte those of 0.8.2, except:

- `memfw --version` and the MCP `initialize` `serverInfo.version` report
  0.8.3;
- `memfw privacy --help` lists the new `audit` command, `memfw privacy audit
  --help` is new, and `memfw candidate-apply --help` lists
  `--override-tombstone` (the rest of that option table realigns); every
  other `--help` output, `memfw-mcp --help` included, is unchanged;
- `fix-delete-apply-unreadable-traceback` (under Fixed), which has no switch.
  In a vault with a regular file outside `concepts/` that cannot be read,
  `memfw delete --apply` prints one stderr line, `error: vault_unreadable`,
  with exit 2 (0.8.2 printed a Python traceback that named the file, exit 1),
  and on a read-only vault `memfw graph rebuild` and `memfw corroboration
  rebuild` print `error: vault_unreadable` instead of `error: [Errno 13]
  Permission denied: '<path>'`. The traceback that `memfw add` and `memfw
  update` still print there ends in `vault_unreadable` and no longer names
  the file. On Python 3.11, an entry whose metadata cannot be read (a symlink
  into a directory without permission, a file in a directory that can be
  listed but not searched) is skipped as on Python 3.14, so those commands
  no longer fail on it;
- `unify-sqlite-snapshot` (under Fixed), which has no switch: with the
  working graph enabled, its snapshot read stops at the caller's deadline
  instead of running up to 5 seconds past it; graph health reads as before;
- Fleet `memory_search` and `memory_explore` take a hit's title and summary
  from the live memory file and keep a lexical hit only when the query
  matches the live text (slice A I6, which has no switch; see Fixed);
- native MCP `memory_related` answers `config_error` when `vault.yaml` cannot
  be read or parsed (it reads its rollback switch from that file), as the
  other memory tools and Fleet already did (`fix-related-projection-staleness`
  exception E8);
- a value of `privacy.missing_default_unified`, `write.tombstone_check` or
  `privacy.related_from_vault` that is not a YAML boolean is `config_error`
  where the switch is read (0.8.2 did not read these keys).

### On by default

Each fix below takes effect on upgrade; the rollback is in brackets, and the
details are under Fixed and Upgrade notes.

- `fix-privacy-fail-closed-and-lineage` (slice A): a missing, null or
  malformed privacy value is read by one rule on the search, recall, Fleet,
  export and handoff paths, and dream lessons, skill and experience drafts
  and handoff packs take the strictest privacy of their sources
  [`privacy.missing_default_unified: false`]. A deleted memory's text is
  recorded as a content tombstone that `memfw add --apply` and `memfw
  candidate-apply --apply` refuse [`write.tombstone_check: false`; a delete
  made while it is off is never recorded]. For both switches a missing key,
  or a `privacy` or `write` section that is not a mapping, leaves the switch
  on; only a YAML boolean false (`false`, `no`, `off`) turns it off; any
  other value is `config_error` at every CLI and MCP entry that reads it,
  and nothing is written.
- `fix-related-projection-staleness` (follow-up to gap G6): on the judged
  path (native and Fleet MCP `memory_related`, and `memfw memory-related`
  with `MEMFW_MCP_CLEARANCE` set), neighbour titles and paths come from the
  vault, the related projection is opened read-only and never changed,
  `evidence` has a fixed order, the CLI stops reading at `--limit`, and a
  projection that cannot be read or holds a malformed row is
  `related_unavailable` on all three entries [`privacy.related_from_vault:
  false`; the same YAML boolean rule, and any other value is `config_error`
  on the judged path]. Without a clearance, `memfw memory-related` is
  unchanged.
- `fix-delete-cascade-followups` (gap G3 follow-ups): a hard delete also
  removes the memory's rows from the typed-edge projection, `memfw forget
  residue` checks that projection, and the candidate scan skips `_trash`
  directories and OCR ingest roots [no switch of its own: `delete:
  {cascade_derived: false}` turns off the whole cascade, which then behaves
  as 0.8.2 does with that switch off].
- `fix-fleet-recall-labels-followups` (integration audit int082a M-9): the
  Fleet `recall` worker that reads memory metadata stops at the request's
  cutoff, and the request waits up to 0.1 s longer for it to free its slot
  [`runtime.recall.memory_metadata_deadline: false` turns off both the
  cutoff and the wait; only a YAML boolean false (also a bare `no` or `off`)
  does, and any other value keeps it on without `config_error`]. The label
  fixes take effect only with `mcp.fleet_recall_labels: true`, which is off
  by default, and have no switch of their own.

### Added

- `memfw privacy audit`: read-only; prints how many memories a remote
  clearance would lose under the unified privacy reading, malformed values
  included, as counts only. Run it before upgrading (see Upgrade notes).
- `memfw candidate-apply --override-tombstone` applies a candidate whose text
  matches a deleted memory and records a `tombstone_override` event (the
  override, not the body).
- `python -m eval.risk_matrix` runs the risk matrix acceptance suite
  (`tests/acceptance/risk_matrix/`, channels R1, R2, R3, R3b, R4) and prints a
  per-channel JSON report: cases, passed, failed, known gaps (one
  unconditional `xfail(strict=True, raises=GapAssertionError)` with a
  `known gap G<n>` reason) and new failures. A strict XPASS, a known gap that
  fails with anything but `GapAssertionError`, and a test whose channel or
  xfail marker breaks the contract (including a known-gap xfail without
  `raises=`, `xfail_missing_raises`, and a repeated `risk_channel` marker) go
  into `new_failures`. Contract problems also go into `contract_errors`, which
  alone carries channel-level problems such as an empty enabled channel.
  Callers decide on `ok` or the exit code (1 when either array is non-empty).
  Parametrized cases appear as `test[p<n>]`, never with their parameter text.
  `--disable <channel> --reason <text>` switches one channel off and records
  the reason. The child pytest gets 7200 seconds by default, for headroom on
  a heavily loaded machine; `--timeout <seconds>` overrides it, and a run
  that does not finish in time exits 3 with no report. No product code
  changes.
- `zero_flip` gate for the eval tool: every question the baseline got right
  must stay right; flipped question ids are listed.
  `python -m eval.tool.tuning zero-flip --baseline <run> --candidate <run>`
  compares two `items.jsonl` files, and `accept(..., zero_flip=True)` adds it
  to a held-out acceptance. A result directory with `manifest.json` and
  `summary.json` must hold `summary.n` distinct questions for every arm, or
  the command exits 2 (`items_incomplete`). `no_regression` and the default
  `eval.tool.tune` output are unchanged.

### Changed

- Ruff: the blanket exemption for `tests/acceptance/**` in `pyproject.toml`
  is narrowed to the four suites that need one (`add-native-hooks`,
  `conv_truncation`, `delete_cascade`, `fix-cjk-short-term-scoring`), each
  limited to the rules it actually breaks, so a new acceptance suite is
  checked with the full rule set.
- Tests: the 6 developer tests that need a case-insensitive file system (in
  `tests/test_delete_cascade.py`, `tests/test_delete_cascade_r4.py` and
  `tests/test_gemini7_working_graph_rev3_fixes.py`) name
  `MEMFW_REQUIRE_CASE_INSENSITIVE_FS` in their skip reason, and setting it to
  `1` turns those skips into failures. Older tests of the same kind still
  skip without a switch (see Known issues).
- Tests: the `delete_cascade` acceptance suite with
  `MEMFW_DELETE_CASCADE_STRICT=1` now also requires the bm25s and tailnet
  adapters' console scripts: a case that would run an adapter from its
  source tree fails and names the missing script. Without the variable, that
  source-tree fallback still runs and now emits a warning that names the
  interpreter, the module and the source directory (release review r3 m-2).
- Tests: developer tests that depended on the wall clock or on a hard-coded
  `2030-01-01` use a pinned or relative clock, and the review-clock test also
  checks a dry run inside and past the 30-day candidate expiry; checked with
  the clock moved to dates from 2029-12-31 to 2045-06-01. Product code and
  acceptance suites are unchanged (`fix-test-date-bombs`).

### Upgrade notes

- Run `memfw privacy audit` before upgrading. It is read-only and prints counts
  only. Historically untagged memories disappear from remote views (CLI search,
  recall, MCP, and Fleet) because a missing privacy field is now
  `local-private`. Explicit `public` memories stay visible. The two switches
  are independent. Only a YAML boolean `false` turns a switch off, a missing
  key leaves it on, and any other value is `config_error`.
  - `privacy.missing_default_unified: false` restores the previous remote
    *read* behavior and nothing else. Leave `write.tombstone_check` on unless
    you mean to stop recording deletes.
  - `write.tombstone_check: false` stops tombstone checks. A delete performed
    while it is off is never recorded, and turning the switch back on does
    not block that text. Do not turn it off to recover the old remote reads.
  - A candidate file may still contain a deleted body. `candidate-apply`
    judges the body again; the stored flag is not the only check.
- With `privacy.missing_default_unified` on, an OKF v0.2 package writes a
  malformed privacy value (empty, whitespace-only, or non-string) as the
  literal `local-private`. The switch off keeps the baseline bytes.
- Derived lessons, skills, experience drafts, and handoff JSON gain a privacy
  field. Open questions keep their existing stricter-of-the-two rule. A deleted
  memory's normalized text cannot be added again until
  `memfw candidate-apply --override-tombstone`, which records the override and
  not the body. A delete performed while `write.tombstone_check` is false is
  not recorded, and turning the switch back on does not block that text.
  `memfw update --body`, `memfw supersede`, restoring a file by hand, and a
  candidate that already contains a deleted body are not covered. The
  strings `none` and `null` remain explicit public spellings. The read-only
  HTTP service is unchanged.
- `memfw-catalog` 0.3.0 (from this tree) adds a `tombstone_hashes` table to
  the catalog that `MEMFW_CATALOG_DB` names, created only when a delete
  records a hash there (a catalog that has not seen one keeps its schema-3
  bytes). If you set `MEMFW_CATALOG_DB`, install `memfw-catalog` 0.3.0
  together with memfw 0.8.3: with `memfw-catalog` 0.2.0 and an existing
  catalog file, every hard delete (`memfw delete --apply`, `memfw forget run
  --action hard --apply`, an approved delete proposal) refuses with
  `tombstone_unreadable` and writes nothing, while `write.tombstone_check` is
  on.
- Related neighbours: `privacy.related_from_vault: false` returns the judged
  path to the 0.8.2 reads (titles and paths from the projection, `ALTER
  TABLE` on a projection built before the `tenant`/`scope` columns, SQLite's
  row order). With the switch on, such an old projection is read as it is
  and never changed; the path without a clearance still adds those columns
  on read, as before.
- Typed-edge projection: a hard delete leaves its `meta.version` as it was,
  so `memfw graph health` reports the projection `stale` after a delete until
  `memfw graph rebuild`. Keep the OCR ingest's `candidates_dir` outside the
  vault, as its README says: an OCR root in a subdirectory of
  `<vault>/_candidates/` is now skipped by the cascade, but
  `<vault>/_candidates` itself is still scanned (see Known issues).
- Fleet `recall`: `runtime.recall.memory_metadata_deadline` is read from
  `vault.yaml` on every request, so a change needs no restart. Unlike the
  privacy switches, a value that is not a YAML boolean keeps it on without
  `config_error`, and `memory_status` does not report it.
- `filelock` must be 4.3.0 or later (see Security). On macOS, filelock 4.5.3
  briefly creates and removes a `.filelock-probe-<hex>` file in the vault
  root when it first creates `.memfw.lock` (also from a read-only command
  such as `memfw search` when the lock file is missing); nothing is left
  behind.

### Fixed

- An absent privacy key or YAML null is read as the vault's legacy default
  (`local-private` unless configured otherwise) on CLI search, CLI recall,
  MCP search, and Fleet search, explore, and recall. An empty string, a
  whitespace-only value, or a non-string (number, list, bool, mapping) is
  `local-private` even when that default is `public`. A Fleet hit whose file
  disappeared after indexing is withheld from a remote clearance when its
  last history or index frontmatter is not admitted (missing copies count as
  `local-private`). An admitted public or shared copy still returns, labeled
  no wider than that level, including a transient `source_error`. Fleet
  recall workers see the same switch as the request. A Fleet `recall` hit
  whose file is still there but that Fleet's strict parse refuses (an
  anchor, flow-map frontmatter, more than 200 frontmatter lines) is withheld
  as before and is now counted under `privacy` instead of `other`; the rows
  returned do not change. Set `privacy.missing_default_unified: false` to
  restore the previous reading, including that `other` count.
- Dream lessons, skill drafts, and experience drafts take the strictest privacy
  of their sources. An applied experience candidate stores that value at the
  frontmatter top level; the dry-run JSON keeps it on `document` beside
  `title` and `tags`. Evidence tokens are `mem:<id>`. With no traceable source
  they are `local-private`. `memfw
  handoff --format json` reports that level and, under `MEMFW_MCP_CLEARANCE`,
  omits memories the clearance cannot read, including a body `build_pack` has
  already cut to the turn or goal limit. A withheld body shorter than eight
  characters cannot be scrubbed, so the pack is `local-private`. The same
  switch turns this off. `memfw handoff` reads the session once and builds
  the pack from that read, so a turn appended while it runs cannot reach the
  pack unchecked.
- Deleting a memory records a normalized content hash. `memfw add --apply` and
  `memfw candidate-apply --apply` refuse that text. Remember, dream, and OKF
  import still stage a candidate, marked with a real boolean `tombstoned:
  true` on the candidate file's frontmatter when the body matches.
  The conversation worker marks only a claim that already passed verify-first,
  and that mark is the same frontmatter boolean. A refusal is JSON
  `{"error":"tombstoned","status":"tombstoned"}`; an unreadable tombstone
  state uses `tombstone_unreadable` in those two fields and stores nothing.
  `candidate-apply --override-tombstone` admits it and writes a
  `tombstone_override` event. The hash survives log compaction. The
  tombstone sidecar is read only when it is a regular file (a symlink to one
  is followed); anything else, such as a FIFO, is `tombstone_unreadable`
  instead of blocking the command. The append that records a delete also
  refuses a sidecar that is a symlink or has more than one hard link, so
  nothing is written outside the vault; `memfw delete --apply` then stops
  before recording the DELETE, with a usage error naming
  `tombstone_unreadable` (exit 2). Set
  `write.tombstone_check: false` to skip the check: a `tombstoned: true`
  candidate is applied, and old sidecars are not read. `memfw okf export`,
  `memfw project obsidian`, and `memfw projection export` (`--skip-privacy
  local-private`, or an off-host export) treat an empty, whitespace-only, or
  non-string privacy value as `local-private` under the privacy switch. A
  missing key does the same unless the vault legacy default says otherwise.
  The QMD=1 default projection export withholds an empty, whitespace,
  missing, non-string, or unknown privacy body even when that legacy default
  is public. QMD=0 with no `--skip-privacy` writes a malformed value the same
  way as explicit `local-private`. A missing key follows the legacy default.
  An unknown string such as `confidential` is still withheld. `--skip-privacy
  local-private` also withholds that unknown string. `--skip-privacy unknown`
  withholds unknown strings and writes a malformed value like an explicit
  `local-private`. `memfw projection export` reads the privacy in the
  lifecycle metadata (`--lifecycle-source`) by the same rule (a malformed
  value is `local-private`; an absent or null one does not tighten), and the
  stricter of the two decides, with QMD on or off. `memfw search` (FTS)
  under a full local clearance returns a malformed privacy row, because that
  row is `local-private`. Handoff resolves `mem:<id>` in every stored turn,
  not only the last 600. A disappeared file whose newest history object is
  missing is withheld instead of falling back to an older copy. A
  candidate-apply refusal, and a successful dry run, omit
  `suggestions[].title` when that memory is gone (with
  `write.tombstone_check: false` both keep it, as in 0.8.2). In that
  filtering mode, and for `--skip-privacy` or off-host,
  `export-failures.jsonl` stores counts by reason and not per-item ids (per
  item again with `privacy.missing_default_unified: false`).
  A resolve filter whose clearance names `public`, `shared`, or
  `local-private` uses that missing-key level, so it does not keep a body
  the export withheld. A clearance of only `none` stays on the catalogue
  verdict. A clearance that also says `none` expands it to `public` and
  `shared` before that check, so `{none, local-private}` keeps a missing
  key whose legacy default is public or shared. Off-host still drops a
  stamped `local-private`. The strings `none` and `null` stay catalogue
  spellings of public.
  `memfw privacy
  audit` prints how many memories a remote clearance would lose under the new
  reading. Malformed values are included in that count.
- Fleet `memory_search` and `memory_explore` fill a hit's title and summary
  from the live memory file only. In `fts` and `hybrid` mode, and whenever a
  hit's index entry no longer matches its file, a lexical hit is kept only
  when the query, or one of its terms, appears in the live title, summary,
  tags, `about`, `applies_to` or body. So after `memfw update` (for example
  to `public` with a new body) a stale index neither returns nor matches the
  old body; a semantic hit whose content hash still matches the file is
  kept.
- Related neighbours on the judged path (`fix-related-projection-staleness`:
  native and Fleet MCP `memory_related`, and `memfw memory-related` with
  `MEMFW_MCP_CLEARANCE` set and `privacy.related_clearance` on). Differences
  from 0.8.2, E1 to E8:
  - E1: each neighbour's `title` and `path` (`memories/<id>.md`) come from
    the vault memory that passed the visibility check, not from the derived
    projection, so a projection not rebuilt after a title change, or
    `--related-db` naming another vault's projection, no longer prints stale
    or foreign titles. The `evidence` values still come from the projection
    (see Known issues).
  - E2: `evidence` and `methods` list outgoing before incoming entries, then
    by method, where 0.8.2 followed SQLite's scan order.
  - E3: MCP answers `related_unavailable` when the projection cannot be read,
    is locked, lacks its table or holds a malformed row (0.8.2: `internal
    error (details in server log)`); the CLI already said
    `related_unavailable` (exit 2). With `MEMFW_CATALOG_EMBEDDER_RELATED=1`,
    MCP still reports `embedder_mismatch`, now checked over every semantic
    row.
  - E4: the projection is opened read-only; one built before the
    `tenant`/`scope` columns is read without adding them, so the file is
    never changed and a read-only file works.
  - E5: a NaN or ±Infinity `score` or `evidence` value is
    `related_unavailable` instead of non-standard JSON, and so is `evidence`
    nested deeply enough to overflow the JSON decoder (MCP answered with
    Python's stack-overflow message, also in 0.8.2).
  - E6: the CLI stops reading once `--limit` visible neighbours are found
    instead of reading every neighbour first; MCP keeps its 50-row window.
  - E7: only the rows actually read (in batches) are checked, so a malformed
    row that a call never reaches no longer fails it; for example `--limit 0`
    prints nothing where 0.8.2 answered `related_unavailable` for a
    projection with a malformed row. Every row printed is checked in full.
  - E8: native MCP `memory_related` answers `config_error` when `vault.yaml`
    cannot be read or parsed, as the other tools do.

  Without a clearance, `memfw memory-related` keeps its 0.8.2 output, which
  is that of 0.8.1.
- Delete cascade follow-ups (`fix-delete-cascade-followups`, gap G3; under
  `delete.cascade_derived`):
  - A hard delete (`memfw delete --apply`, `memfw forget run --action hard
    --apply`, an approved delete proposal) and `memfw recover` also remove
    from the typed-edge projection (`<cache root>/edges/<vault key>.sqlite3`)
    every row with the deleted memory at either end (a `memory` source or
    target). Rows whose target is a concept (such as `about: [<id>]`) and
    unrelated rows stay, and `meta.version` is not rewritten, so `memfw graph
    health` reports the projection `stale` until `memfw graph rebuild`. A
    projection that cannot be read, is a symlink, is not SQLite, or has
    another schema or vault identity is left unchanged, and the delete's
    stderr line names `edges`; a projection under another vault key is never
    changed and is reported like `usage`. No projection is created where
    there is none.
  - `memfw forget residue <id>` checks `edges`: rows in either direction
    (`rows.outgoing`, `rows.incoming`) are residue for a deleted or absent
    memory (remedy `memfw graph rebuild`) and `retained` for a closed one; a
    missing projection is one entry with `present: false`, and one that
    cannot be read or does not match is `error: "unverified"` with its
    `reason`. With the switch off the check is left out.
  - The candidate scan of the cascade and of `forget residue` skips `_trash`
    directories at any depth (memfw's own `_candidates/_trash/` included) and
    any directory below `_candidates/` whose listing directly holds an entry
    named `ledger.jsonl` (an OCR ingest root; that entry is neither opened
    nor stat-ed), so OCR candidates kept inside the vault are no longer
    marked `target-deleted` (release audit M-9). The scan root `_candidates/`
    itself never takes part in that rule. A subdirectory that cannot be
    listed still fails closed.
- `memfw delete --apply` with a regular file outside `concepts/` that cannot
  be read (a memory, an attachment, a symlink to such a file) now fails
  before the transaction starts, also when the id does not exist: one stderr
  line `error: vault_unreadable`, exit 2, no `.pending.json`, and the vault
  and derived stores unchanged (`fix-delete-apply-unreadable-traceback`).
  0.8.2 printed a Python traceback that named the file. The error carries no
  path. Entries whose metadata cannot be read stay out of the transaction
  check, as directories without permission already were, now alike on
  Python 3.11 and 3.14. `memfw graph rebuild` and `memfw corroboration
  rebuild` on a read-only vault use the same check (see the exceptions at
  the top of this section). `memfw delete --dry-run` is unchanged.
- Fleet `recall` workers (`fix-fleet-recall-labels-followups`):
  - The worker that reads memory metadata outside the label lookup now
    checks the request's cutoff before each vault entry, and the request
    waits up to 0.1 s more (never past the recall deadline plus 0.1 s) for
    it to give back its slot before reporting
    `source_timeout:memory_metadata`; a result that arrives in that grace is
    dropped. An immediate retry under `max_inflight: 1` therefore no longer
    gets `source_busy:memory` from the previous request's metadata worker
    (integration audit int082a M-9). `runtime.recall.memory_metadata_deadline:
    false` turns off both.
  - Labels (`mcp.fleet_recall_labels: true`): the label worker gets the same
    0.1 s grace; an open-question or row file that is not a regular file or
    is larger than 2 MiB is skipped before it is read (native `memory_search
    labels=true` is unchanged); the worker also checks the cutoff after each
    full parse; a pending transaction is recognised from the failed read
    itself, so a write that ends between the failed read and the check no
    longer leaves labels silently missing (`source_error:memory_labels`; the
    message is unchanged); and a question file that uses a YAML `%TAG`
    directive reaches the full parse and labels as native does (G5 audit r2
    M1, M2, M5). A single parse longer than the grace can still leave the
    next request `source_busy:memory` (see Known issues).
  - `docs/local-ops-config.md` and §4(9) of the Fleet compatibility contract
    (`contracts/mcp-fleet-compat-v1.md`) describe these rules.
- SQLite snapshots (`unify-sqlite-snapshot`, integration audit int082a M-8):
  graph health and the working graph share one read-only snapshot
  implementation. Its unanchored mode, which graph health uses, keeps graph
  health's checks (an active writer is detected, a WAL's page size is checked
  before it is applied, and committed WAL frames beside a database that is
  not in WAL mode are refused), so the two defects listed for that mode in
  0.8.2 are gone; graph health reads as before. The working graph's snapshot
  subprocess gets the caller's remaining time (at most 5 seconds) instead of
  a fixed 5 seconds, is not started when that time is already used up, and a
  timeout ends as the working graph's own timeout error; it no longer
  imports `typing`, which saves about 3 ms per snapshot. The usage
  projection keeps its own, stricter reader (it refuses any side file and
  never applies a WAL); that is a different kind of snapshot, not a second
  copy.

### Security

- `filelock`: the dependency floor in `pyproject.toml` is raised from
  `>=3.15` to `>=4.3.0`, and `uv.lock` pins 4.5.3 (was 4.2.1). This closes
  GHSA-386w-3w6q-9c53 (a cross-user race in Unix `FileLock` in shared
  directories) and the other open Dependabot alerts against `filelock`, 30
  in all. memfw uses only `FileLock`; its behaviour there (reentrancy, thread
  and process exclusion, timeouts, lock file permissions) is unchanged.
  filelock 4.5.3 is MIT-licensed, requires Python 3.11 or later and has no
  runtime dependencies.

### Not included

- `ci-install-agent-native-wheel` (CI installs the optional agent-native
  adapter wheel so that about 50 hook tests run there) is a separate
  CI-only change to `main` and is not part of the 0.8.3 tree; see Known
  issues.
- Planned for 0.8.3 but not merged; they move to a later release:
  `fix-pageindex-read-path-chmod`, `fix-cjk-scoring-followups`,
  `fix-cli-error-width-non-tty`, `wire-request-snapshot-new-paths`,
  `add-conversation-search-index` rev8, `fix-related-semantic-rebuild`,
  `fix-fleet-recall-concurrency` (D3/D4), `fix-recall-access-readonly`,
  `add-conversation-sort-key-and-bigram-index`, `add-activity-feed` (phase A
  r3), `add-risk-matrix-runtime-arm` and the optional
  `wire-candidates-invocation-clock`. Their status is tracked in [`docs/ROADMAP.md`](docs/ROADMAP.md).
- `add-experience-store` r12 and the router and projection work that merges
  onto it follow the release plan's schedule for the experience store (a
  later 0.8.x or 0.9.0). `decouple-kb-from-core` P0 belongs to the 0.9.0
  line.
- `assess-ocr-backup-verification` was a read-only assessment and changes no
  code in this release.
- `fix-vault-config-type-errors` and the status-watch test clock fix shipped
  in 0.8.2.

### Known issues

This is the full list for 0.8.3. Items from 0.8.2 that this release fixed are
gone, and items whose status changed are rewritten; the others keep their
0.8.2 wording. Where no release is named, no fix is scheduled yet.

- Privacy and tombstones (`fix-privacy-fail-closed-and-lineage`):
  - Handoff lineage recognises only the literal `mem:<id>` form. A reference
    cut at a redaction boundary, wrapped as `_mem:<id>_`, or written another
    way (`MEM:`, a full-width colon, URL-encoded, split across lines, inside a
    tool call's input, in a turn suppressed for a secret, or in reflowed
    text) is not traced: its privacy does not count toward the pack and its
    text is not scrubbed. By spec only `mem:<id>` is parsed.
  - `memfw handoff` scans every stored turn for `mem:<id>` with no cap and no
    time budget, so a very long session makes it slow.
  - `memfw project obsidian` reads a bare `privacy:` (YAML null) as `unknown`
    and withholds it, where the other entries apply the legacy default
    (stricter; nothing leaks).
  - One memory file that cannot be read (`EACCES`) makes `memfw search` and
    `memfw recall` fail as a whole (exit 2) with an error that names the
    file's absolute path; `memfw privacy audit` skips such a file without
    counting it.
  - Some tombstone states are not reported: a `.memfw` that is a regular file
    or a dangling symlink reads as "no sidecar" (the DELETE events still
    block the text), and the catalog's tombstone table silently drops values
    that are not 64 hex digits.
  - A sidecar swapped for a FIFO between a delete's check and its append can
    still block that delete. It takes write access to the vault's `.memfw/`
    at that moment, and nothing leaks. Planned for 0.8.4.
  - If `MEMFW_CATALOG_DB` points at a file that exists but is not a usable
    catalog database, `memfw delete --apply` can record the DELETE and then
    leave a pending transaction. That case is a separate change.
  - Context built for the native hooks keeps the 0.8.2 privacy reading and
    does not follow `privacy.missing_default_unified`. It is stricter there,
    not looser: in the slice A audit's probes malformed values and missing
    keys were withheld, and with a legacy default of `public` a hook
    withholds `privacy: null` where the other entries return it.
- Fleet `recall`, `memory_search` and `memory_explore` fail as a whole
  (`isError` with a JSON serialisation message, no path) for any query that
  hits a memory whose frontmatter `type`, `okf_type` or `trust` YAML loads as
  something other than text, such as `trust: 2026-01-01` (a date) or a
  `!!binary` value. Native MCP, Fleet `memory_get` and the CLI read that file
  normally. memfw's own writers never produce such a file (it takes writing
  `memories/` directly); fix the file to recover. Also in 0.8.2; planned for
  0.8.4 (g5f audit F-1).
- Unreadable files in the vault (`fix-delete-apply-unreadable-traceback`
  covers `delete --apply` only):
  - `memfw delete --dry-run` for a memory whose own file cannot be read still
    prints a Python traceback that names the file, with exit 1, as in 0.8.2
    (left out of that change by ruling).
  - `memfw add` and `memfw update` with a regular file outside `concepts/`
    that cannot be read still end with a Python traceback and exit 1; it now
    ends in `vault_unreadable` and no longer names the vault file, but it
    still shows source paths. `memfw forget run --action hard --apply` stops
    earlier when a memory file cannot be read, while it lists the memories,
    with a permission-error traceback that names the file (as in 0.8.2).
  - If a file becomes unreadable while a delete is already under way (after
    its first check), the CLI prints `error: vault_unreadable` in place of
    the original failure and leaves `.pending.json`; run `memfw recover`.
    Only such a race leads here, and no path is shown.
- Context (`extend-memory-context`, off by default):
  - closing can still name a memory deleted during generation as a bare id in
    `text`/`hint`/extension fields when it is not in `cited_ids`;
  - the authorization read reads a large frontmatter without an end marker to
    the end of the file, and accepts a file ending the full parser rejects;
  - with admission on, a symlinked catalog (or an active WAL or writer that the
    strict read-only open refuses) leaves search answering while the summary
    and closing fail closed (reported earlier as "all three agree"; that was
    not so);
  - closing reads every tombstone up to three times, with no deadline, so its
    cost grows with the number of tombstones;
  - one malformed tombstone row makes admission fail closed as a whole;
  - closing may cite an expired memory seen in the session history, while the
    summary and search do not count expired entries.
- One `vault.yaml` read per request (0.8.1 fix A) covers memory search, Fleet
  recall and `tools/list`, as the 0.8.1 upgrade notes say. The new 0.8.2 paths
  (all off by default) still read `vault.yaml` more than once in one request:
  `memory_context` with `runtime.context.extended` (`phase="closing"`, the
  `task`, `recall` and `working` slots), the `working_update` /
  `working_read` tools and a handoff with the working graph attached. When
  `vault.yaml` is replaced or becomes unreadable in the middle of such a
  request, it can fail with `config_error` or `unknown slot` instead of
  finishing on the configuration it started with, and the `task` slot can use
  the newer file while the rest of the request uses the older one. Failures
  are fail-closed (nothing hidden is shown). Wiring these paths to the request
  snapshot (`wire-request-snapshot-new-paths`) is not in 0.8.3 (integration
  audit int082a I-2).
- Working graph (`add-session-working-graph`, off by default): the snapshot
  read path loads the whole store into memory (about four times its size);
  the closing read budget is shared with the history stage.
- SQLite snapshot readers: the working graph store reads with
  `mode=ro&nolock=1`, so an outside `sqlite3` writer that bypasses the
  directory lock can be seen mid-write. memfw's own writers hold the directory
  lock; no other principal or session is involved (integration audit int082a
  M-8 (b); (a) and (c) are fixed, see Fixed).
- The `core` context slot (MCP `memory_context` and the hooks' session start)
  does not apply catalog delete markers: an entry tombstoned in the catalog or
  marked `deleted: true` can appear there while the `working` slot, closing and
  search of the same answer exclude it. Present in 0.8.1; fixing it would
  change the closed-state output (integration audit int082a M-7).
- Fleet `recall`: an FTS index held by `BEGIN EXCLUSIVE` keeps the FTS worker
  running after the caller has returned, so requests in that window can get
  `source_busy:memory` and no memory rows. Present in 0.8.1; the
  memory-metadata worker that did the same now stops at the request's cutoff
  (see Fixed). See the `docs/local-ops-config.md` note on `max_inflight` and
  workers that cannot be interrupted (integration audit int082a M-9).
- Native hooks (`add-native-hooks`, off by default):
  - the 0.3 s record budget includes the notice line and the stderr line; with
    stdout blocked the net write time can be about 0.1 s;
  - global options written before `hook` (`memfw --now … hook …`) start the
    timer about 0.5 s late; `print-config` never writes that form;
  - after `degraded.jsonl` grows past 1 MiB (only by outside appends or
    damage) no further degradation is recorded;
  - the gemini-cli declaration says `stdout_injects_context: true`, but its
    SessionStart needs JSON output; the declaration is `verified: false`;
  - CI does not install the optional `memfw-adapter-agent-native` wheel by
    default, so about 50 hook tests that need its declarations are skipped
    there; they run where the wheel is installed. A separate CI-only change
    that installs the wheel is pending and is not part of the 0.8.3 tree;
  - a directory named like a memory file (`memories/<name>.md`) leaks one
    file descriptor each time a hook lists the memories (since 0.8.2). Each
    hook event is a short process bounded by `--timeout`, so nothing builds
    up; running out of descriptors would only skip context injection for
    that event.
- `fix-cjk-short-term-scoring` acceptance suite
  (`tests/acceptance/fix-cjk-short-term-scoring/`): its byte-identity goldens
  are recorded per `sqlite<version>+py<major.minor>` environment, and only two
  are recorded (`sqlite3.53.1+py3.11`, `sqlite3.54.1+py3.14`). In any other
  environment, CI included, the 14 tests that compare against a golden are
  skipped, with the missing environment key in the reason. Set
  `MEMFW_CJK_GOLDEN_STRICT=1` to make them fail there instead (release audit
  r2 I-5).
- Tests on a CI-style install (Linux, `pip install -e '.[dev]'` without the
  adapter packages, unpinned Typer 0.29 without Click, `GITHUB_ACTIONS=true`)
  do not depend on the lock: help and error text is compared without ANSI
  styles and without Typer's own option-row layout, the `delete_cascade` suite
  runs the bm25s/tailnet adapters from their source trees when their console
  scripts are not installed (with a warning since 0.8.3), and the status probe
  test registers its source-tree adapters itself. Since 0.8.3,
  `MEMFW_DELETE_CASCADE_STRICT=1` refuses that source-tree fallback (each case
  that needs it fails and names the missing console script), so set it only
  where the adapter packages are installed. Precondition skips remain on a
  case-sensitive Linux host without `uv`:
  - 7 `delete_cascade` scenarios need a case-insensitive volume
    (`MEMFW_DELETE_CASCADE_STRICT=1` makes them fail);
  - 6 developer tests in `tests/test_delete_cascade.py`,
    `tests/test_delete_cascade_r4.py` and
    `tests/test_gemini7_working_graph_rev3_fixes.py` need one too
    (`MEMFW_REQUIRE_CASE_INSENSITIVE_FS=1` makes them fail);
  - 8 older developer tests (0.8.1 and earlier) also need a case-insensitive
    volume and skip with no switch; planned for 0.8.4;
  - the standalone notebook-catalog wheel build needs `uv` on `PATH`
    (`MEMFW_REQUIRE_UV=1` makes it fail) (release CI simulation C-2).

  The acceptance suites added in 0.8.3 follow the same rules. `delete_unreadable`,
  `related_staleness`, `privacy_lineage` and `risk_matrix` drop the variables
  that make Typer and Rich render for a terminal (`GITHUB_ACTIONS`,
  `FORCE_COLOR`, `TERM`, `COLUMNS` and the like) from the commands they start,
  and strip ANSI styles before substring checks. The `privacy_lineage`
  rollback goldens record where they were made (platform, architecture,
  SQLite version): there they compare byte for byte; elsewhere the SQLite
  file is compared with its 4-byte library-version stamp zeroed, and BM25
  `score` values to a relative 1e-12 with the rest of the output byte for
  byte, and a warning says so (`MEMFW_PRIVACY_LINEAGE_STRICT=1` refuses the
  portable comparison). `risk_matrix` runs the bm25s adapter from its source
  tree with a warning when its console script is missing
  (`MEMFW_RISK_MATRIX_STRICT=1` refuses that fallback).
- Running the developer tests with `MEMFW_CACHE_DIR` set fails 12 of them
  (11 in `tests/test_gemini7_working_graph_rev3_fixes.py` and one in
  `tests/test_m9_write_gate_wiring.py`): they isolate `HOME` but not that
  variable. Also in 0.8.2; unset it when running the tests.
- Graph health (`add-graph-health-report`): an empty main file with committed
  WAL frames is reported unavailable (the r4 code applied the WAL).
- Tier decay (`add-tiered-decay-policy`, off by default): `tiers plan --table`
  pointing at a FIFO blocks; `tiers plan` reads the table and the budget limits
  from two `vault.yaml` reads, so a replacement between them mixes two
  generations in one preview.
- Tier decay table (`tiers plan --table`): the table file is read under the
  same alias and nesting caps as `vault.yaml` (alias expansion at most
  1,000,000 extra nodes, unfolded scalars at most 8 MiB, nesting at most 64
  when the file uses an alias). A table over a cap is refused with the generic
  `config_error` and a Python traceback that names only source paths (not the
  table path), where `vault.yaml` over the same cap reports
  `bad_option: yaml_alias_expansion_limit`. Ordinary tables (hundreds of rows,
  dozens of aliases, `<<` merges) are not affected (release audit M-7).
- Context metering (opt-in) can drop a write (`context_metering_dropped`) on a
  heavily loaded host (seen at load 100+); the 0.8.1 usage-path checks also run
  inside the 50 ms metering budget. Answers are unchanged; only the metering
  row is lost.
- Fleet `recall` labels read a question's `about` and `conflicts` and its
  privacy in two separate file reads. A question switched from private to
  public in the moment between them can label with its previous relations; it
  is public by the time of the reply, so no hidden question id is shown
  (add-fleet-recall-labels audit M1).
- Fleet `recall` labels (`mcp.fleet_recall_labels`, off by default):
  - a single open-question file whose full parse takes longer than the 0.1 s
    grace (a frontmatter of up to 2 MiB, which only a direct write to the
    vault can produce, or heavy load) can still keep the label worker running
    after the request returns, and an immediate retry under the default
    `max_inflight: 1` then sees `source_busy:memory` with no memory rows; a
    file over 2 MiB is skipped before it is read. Planned for 0.8.4: a
    frontmatter line-count check before the parse, as Fleet row admission
    already has (g5f audit M-1);
  - Fleet is stricter than native for questions with anchors/aliases, over
    2 MiB, or flow-map frontmatter (no Fleet label, native labels) (M7).
- `memfw memory-related` and MCP `memory_related` (`fix-memory-related-clearance`,
  gap G6; `fix-related-projection-staleness`):
  - On the judged path (MCP; the CLI with a clearance) `title` and `path` now
    come from the vault, but the `entity` and `tag` values in a row's
    `evidence` still come from the derived related projection. After words or
    tags are removed from memories without a `memfw memory-related-build`,
    every entry (CLI, native MCP, Fleet) can still print the old words under a
    remote clearance, including words removed for privacy; rebuild the
    projection to drop them. Also in 0.8.2, where the titles leaked as well.
    Planned for 0.8.4 (g6f audit I-1).
  - `--related-db` pointing at another vault's derived projection: titles and
    paths now come from this vault, but that projection's `evidence` `entity`
    and `tag` values can print words from the other vault's memories, private
    ones included; the projection is a file the caller names and can read.
    Planned for 0.8.4 with the item above.
  - Without a clearance (CLI only) the output stays that of 0.8.1 by ruling:
    titles and paths from the projection (stale or foreign as above), `ALTER
    TABLE` adding the `tenant`/`scope` columns to a projection built before
    them (the vault Markdown is never written), `evidence` in SQLite's scan
    order, a stored NaN or ±Infinity `score` printed as `NaN` / `Infinity`
    (not standard JSON), and a damaged or locked projection ending with exit
    1 and a Python traceback that names source paths. That traceback's
    `cli.py` frame line numbers move with any change to `cli.py`, so a
    byte-for-byte comparison of that output must normalise them (audit M-9).
    `privacy.related_from_vault: false` returns the judged path to the 0.8.2
    reads as well (titles, paths, `ALTER TABLE`, scan order, NaN).
  - With a clearance, a withheld memory and an id that does not exist both
    read as `Memory not found`, but in-process the first takes longer
    (measured on 0.8.2: median about 4.3 ms against 1.3 ms); one CLI call's
    start-up (about 3.4 s) hides the difference, and native MCP has the same
    order (audit M-4n).
  - When another process holds a lock on the related projection, the three
    entries report the error only after SQLite's default lock wait (the CLI
    takes about 8 to 9 s, start-up included).
- Status overview (`add-status-overview`, `memfw status --full`, opt-in):
  - `memfw status --full`: in a log compacted by 0.8.0 or earlier, archived
    events lost their `lifecycle` detail. Retiring an already retired memory
    again can then count one extra `memories.data.changed_7d.retired`. Archives
    written by the current compactor are not affected.
  - `memfw conversations worker` links a job to its run (`tried_run`) when the
    run starts. If the worker crashes, that run keeps its start-time report,
    which names only the backend, and `memfw status --full` groups the job's
    failure under that backend. The effect is limited to such crashed runs.
  - `memfw status --full --probe`: a bundled adapter that the probe holds back
    (it could write) is not imported, so only its provider name is checked. A
    missing or non-callable factory, options that only the adapter validates,
    PageIndex without options, and QMD or Qdrant with an incomplete catalog
    configuration read `source_degraded:<name>` where `memfw search --mode
    two_stage` reports `config_error`; the overview's state and exit code are
    those it gives when the probe itself meets `config_error` (exit 1), not
    those of `two_stage` (exit 2). A configured BM25S keeps `--probe` from
    `ok` only with `adapter_mode: on` and a `weight` above 0 (`off` or
    `shadow`: the probe can be `ok`; `weight: 0.0`: `probe_failed`) (r6 audit
    M-6).
  - `memfw status --full`: the conversations segment reads the expected
    backend's model name and prompt version from the configured spec's latest
    worker run instead of building the backend. If the backend's configuration
    or version changed after that run (a new model name, a new prompt version),
    or no run of the spec exists yet, it can differ from `memfw conversations
    status` until the next worker run. A run recorded with the backend refused
    counts as that latest run, so a refused backend is reported as
    `backend_not_in_use` by both commands once a worker run has recorded it.
    Between worker runs the two can disagree in either direction: after a
    lost key or an uninstalled backend adapter the overview still shows `ok`
    (exit 0) while `conversations status` reports the code, and after the key
    comes back the overview still shows `backend_not_in_use` while
    `conversations status` is `ok`. The next worker run, at most one worker
    interval later, settles both (r6 audit M-2).
  - `memfw status --full --watch`: a SIGINT or SIGTERM that arrives during
    interpreter start-up or CLI import, before the command has parsed its
    arguments, still gets Python's default handling. The window grows with
    machine load (several seconds under heavy load).
  - `memfw status --full`: backend ids show single-label host names (`nas`,
    `nas:22`) as written, because a general rule cannot tell them from model
    names; a context-length tag such as `llama3:8192` reads as `<host>`.
  - `memfw status --full --probe`: output a configured adapter itself writes to
    stdout or stderr while it is built or queried is not captured and can mix
    into the command's output.
  - `memfw status --full --probe` with PageIndex in `mode: titles`: the
    adapter tightens an existing `index_dir` that others can read to `0700`
    when it opens it, as it does for `memfw search --mode two_stage`. Contents
    are not changed; the directory is outside the vault.
  - A configured backend spec longer than 200 characters, with `expect`
    written as its first 200 characters, makes the two commands disagree for
    good: `conversations status` names the truncated spec, the overview the
    full one (M-3).
  - `memfw --now <invalid> status --probe` (or another `--full`-only option
    without `--full`) renders the `--now` error as Click's multi-line usage box
    with exit 2, not a one-line fixed code, and does not report
    `requires_full`. The path without `--full` must stay byte-for-byte the
    v0.8.0 output, so it keeps Click's rendering (spec known limitation 11,
    accepted by the planner).
  - `--watch`: the probe guard recognises its own recall threads by name, so
    another `memfw-recall-*` thread started in the same process while a probe
    runs is counted as the probe still running, and later frames report
    `deadline` until it ends. The CLI process has no other recall caller
    (M-4).
- Retrieval performance and CJK joint scoring (`improve-memory-retrieval-perf`,
  `fix-cjk-short-term-scoring`):
  - `cjk_short_scoring_failed` (the joint scoring failed in SQLite) is still
    counted by `retrieval_health` as `source_error:unknown`: the
    `qdrant-recall-v1` reason table is still fixed at 32 codes. It gets its
    own name with the contract revision in `fix-cjk-scoring-followups`, which
    is not in 0.8.3. The two skips,
    `cjk_short_scoring_skipped:size` and `cjk_short_scoring_skipped:admission`,
    are not counted as `source_error`.
  - CJK joint scoring latency is gated at 4,000 sections. At 10,000 sections
    (the default cap) it was measured only, at about +177 ms p95 on native MCP.
  - With the setting `off` (or a query that does not take the joint path),
    native MCP with a clearance still ranks long terms with FTS5 `bm25()` over
    the whole index and reports `score` as the rank before the clearance
    removes rows (unchanged from 0.8.1; Fleet compatibility does not have this
    issue for CJK queries). See `docs/cjk-short-term-scoring.md`.
  - `memfw index rebuild` recreates only the FTS5 index; it does not refresh
    the notes index `.memory-hybrid.sqlite` that the joint scoring reads.
  - In a process that only serves `memory_search`, the parse cache keeps its
    default 4,096 entries. With more memories than that, the first query after
    any memory change re-parses every memory for the joint admission (no cache
    hits). Capacity has not been evaluated yet (planned with
    `fix-cjk-scoring-followups`, which is not in 0.8.3).
  - The memory parse cache has no byte limit; it holds about 9.5 times the
    memories' size on disk per process (about 12.7 KB per memory).
  - `_cached_cjk_live_metadata` (Fleet CJK path) is still its own
    `lru_cache(4096)` and is swapped out as a whole above 4,096 memories.
  - The `conversation_sessions` table is not tied to the `memfw_ts_key`
    version. A change to `ts_key` must require `memfw conversations sessions
    rebuild`.
  - On file systems without a real ctime (FAT/exFAT, some SMB/NFS mounts), an
    in-place rewrite of the same length that restores the mtime can be served
    from the parse cache. Not measured.
  - The parse-cache switch takes effect when `Runtime.search`/`recall` runs;
    other entry points keep using an existing cache object until then (output
    is unchanged).
  - `MEMFW_CATALOG_DB` must name the catalog file by its absolute path (see
    Fixed under 0.8.2). If a symlinked catalog is retargeted away and back while one CJK
    admission is being computed, the admitted ids computed against the other
    file can be cached under the first file's signature. After switching a
    catalog symlink (blue-green), restart the serving processes.
  - Read-only search and the CJK joint admission: with both
    `MEMFW_CATALOG_ADMIT_HYBRID=1` and `MEMFW_CATALOG_DB` set, a direct Python
    call `Runtime.search(read_only=True)` checks visibility in the joint
    admission with the non-strict catalog read, and its cache key does not
    include `read_only`. A catalog with an active WAL is then opened
    read-only in a way that can touch its `-shm` file. No shipped read-only
    entry point reaches this path, and no hidden entry is returned
    (release audit M-8).
  - `conversation_sessions`: the whole-table re-aggregation after a
    hand-edited generation runs inside the writer's transaction; on a large
    store it holds the store's writer lock for seconds (about as long as a
    `rebuild`). Run `memfw conversations sessions rebuild` instead of waiting
    for an ingest to do it.
  - `conversation_sessions` still reads `ok` after two hand edits: a
    generation moved by hand while a dirty session is pending (the sync then
    re-aggregates only the dirty sessions), and a trigger whose body was
    replaced under the same name (only trigger names and their table are
    checked). Both need someone editing the store by hand; `rebuild` repairs
    them.
  - `memfw conversations sessions status` reports `"repair": "sync"` in two
    states that only `rebuild` repairs: `conversation_sessions_dirty` dropped
    by hand (every ingest then fails its sessions, as before 0.8.2), and a
    generation moved by hand together with a `ts` that `memfw_ts_key` cannot
    read; in the second, every ingest without a changed session retries the
    whole-table re-aggregation and fails it, holding the writer lock for
    seconds, until a session changes. Both need hand edits (review #5 M1,
    M2).
  - On Python 3.11, the QMD adapter resolves `MEMFW_CATALOG_DB` outside its
    error handling, so a catalog symlink loop raises `RuntimeError` there
    instead of its `cannot read catalog tombstones` error (memfw's own catalog
    readers fail closed since 0.8.2). Planned with `fix-cjk-scoring-followups`,
    which is not in 0.8.3 (review #5 nit).
- Derived-store cascade on delete (`fix-delete-derived-cascade`, gap G3; `delete.cascade_derived`, on by default):
  - Two vaults that record the same related file path share it: a delete in one vault also
    removes the other vault's projection rows with the same memory id (derived, rebuildable).
  - Marking a candidate can race with a writer that rewrites it at the same moment (the window
    is narrowed by re-reading before the atomic replace, as `candidates-expire` does).
  - A JSON record with a `status` is marked as a whole: a claims batch that cites the deleted
    memory in one of its items is marked `target-deleted` entirely.
  - A candidate file just under the 4 MiB scan limit can take tens of seconds to parse before it
    is reported unreadable, and there is no limit on the number of such files.
  - The bm25s adapter never reclaims a `.tmp-*` directory a killed build left, so `forget
    residue` keeps reporting it (for this vault, and for every vault on the machine when it is
    under another vault's key) until it is removed by hand: first make sure no bm25s build is
    running, then delete it (an interrupted build is never read).
  - With the switch on, a `.memfw-related.sqlite` or `catalog.sqlite3` in the vault that is a
    symlink to an unrecorded store keeps the delete step failed and `forget residue` unverified
    until the link is replaced by the file or the target is recorded by a build.
  - `forget residue` with the switch on and a vault named in another letter case lists the
    corroboration and usage checks twice (canonical key and the key of that spelling).
  - Spec and implementation still differ on details the spec maintainer will settle: a
    candidate counts as marked whenever `target_deleted` names the id, whatever the top-level
    status; Markdown `applied: true` and expiry settle a candidate before its `status`; the
    catalog is `VACUUM`-ed only when rows were removed; a concurrent rewrite of a candidate is
    detected by comparing its bytes; the corroboration and usage checks of a projection whose
    directory cannot be used are `unverified` without `origin`.
  - Not covered by tests yet: the one stderr line of `forget run`, `approve-proposal`, `review`
    and `curation review` (they share the CLI wrapper `delete` uses).
  - The vector owner rows trust the related file: an owner row edited by hand to name another
    memory (digest unchanged) makes a delete keep the original memory's vector. A closed
    (superseded) memory's vector is not counted by `forget residue` after a lexical rebuild.
  - Candidate scan scope: only lower-case `.md` and `.json` files are read; files whose name
    starts with `.` are skipped while directories whose name starts with `.` are walked; other
    extensions (`.MD`, `.yaml`, `.jsonl`) are not read. No memfw writer produces those.
  - Vault key upgrade path (switch on): usage rows, bm25s builds and registered related/catalog
    files that an earlier release wrote under the key of another spelling of this vault carry
    no vault path, so a delete cannot prove they are this vault's: it leaves them unchanged and
    fails the step, and `forget residue` reports each one that lists the memory (`other_key`)
    until it is removed by hand (see "Cleaning up `other_key` stores by hand" under 0.8.2). An
    unmounted volume holding a recorded store reads as "no file" (`ENOENT`), not `unverified`.
  - `other_key` reports are broader than "this vault under another spelling": any other vault on
    the machine whose corroboration, usage, bm25s or recorded stores list a memory with the same
    id keeps this vault's `forget residue` not clean (a `cp -R` copy of the vault, or an
    independent vault given the same `--id`), even a vault that never had the memory (state
    `absent`). `detail` gives only the key hash, not which vault it is, and the remedy tells to
    delete the memory "there" without a way to look it up; confirm which vault owns the key
    first (see the cleanup steps under 0.8.2). Any store under another key that cannot be
    read (another vault's file left without permission, say) keeps every deleted memory of
    this vault `unverified` until it is readable again. Failing closed was chosen over
    reporting clean.
  - Removing a `.corrupt-*` registry backup stops the stores it listed from being checked: if one
    of them still holds the memory, `forget residue` then reports clean. Check (or rebuild) the
    stores the backup lists before removing it; the build's stderr line says so.
  - A registry backup of another vault key that cannot be read (`<key>.json.corrupt-*`, set
    aside by that vault's build) keeps every deletion in every other vault on the machine
    `unverified` (`registry backup` in `detail`) until that vault checks the stores it lists
    and removes it; this vault cannot tell what it lists (audit g3-r6 M-1).
  - A registry that cannot be written (not unreadable: for example a file made immutable with
    `chflags uchg`, or a directory that cannot be locked) makes `memory-related-build --related-db`
    and `catalog build --db` skip recording the store silently (debug log only); later deletes do
    not clean that store and `forget residue` does not check it unless named with an option.
  - A `vault.yaml` that cannot be read or parsed turns the switch on (fail closed). For a vault
    named in another letter case that then differs from 0.8.2 builds before this change: the
    registry file name and the extra corroboration and usage checks follow the canonical key.
    The delete itself stops on the configuration error and nothing is deleted.
  - `forget residue` options that name a file or directory (`--related-db`, `--catalog-db`,
    `--entities-db`, the manifests, `--worker-state`, `--handoff-dir`, `--okf-export`) are checked
    by Click (`readable=True`) before the command runs: one that exists without read permission
    exits 2 with Click's multi-line usage error, which echoes the path, and stdout is not JSON.
    It fails closed (no clean report); unchanged since before this change.
  - In tests, `tests/real_home_guard` refuses reads of the real home: a test that runs
    `forget residue` for a forgotten memory without its own `HOME`, on a machine whose real
    `~/.local/share/memfw` has projection, registry or bm25s directories, sees those as
    `other_key` `unverified`. The repository's own tests of `forget residue` set their own
    `HOME`, and since 0.8.3 so do the two `forget residue` cases of the catalog acceptance
    suite; still run the acceptance suites with an isolated `HOME` (a fresh temporary
    directory, as CI does).
  - Only the CLI entry points print the stderr line; deletes through MCP, HTTP or budget
    enforcement outside the CLI cascade the same way but report a failed step only in the
    debug log (run `memfw forget residue <id>` to check).
  - An OCR ingest whose `candidates_dir` is `<vault>/_candidates` itself (the OCR README's
    counter-example) puts `ledger.jsonl` in the candidate scan root. The root is still
    scanned, so OCR items there are marked `target-deleted` as in 0.8.2, along with memfw's
    own candidates; only OCR roots below `<vault>/_candidates/` are skipped. Keep the OCR root
    outside the vault.
  - `memfw graph rebuild` holds the vault lock only while it reads the vault, and writes the
    typed-edge projection after releasing it, so a delete that lands in between can be undone
    by the rebuild; `memfw forget residue` then reports the restored rows (remedy
    `memfw graph rebuild`).
  - A vault whose event catalog has no `first_hash` in its first segment (schema 1, seen only
    in test fixtures; every catalog memfw has written since 0.1.0 has it), or that has no
    event catalog and a damaged first line in `events.jsonl`, cannot be identified by the
    typed-edge step: every delete then fails that step (the stderr line names `edges`) and
    leaves the rows. `forget residue` still reports them, and `memfw graph rebuild` removes
    them.
- Conversation summary limits and `vault.yaml` money keys (`fix-conv-summary-truncation`):
  - A vault.yaml with no alias and several hundred nested collections can hit
    `嵌套过深` sooner than v0.8.1 (about 320 levels, where v0.8.1 still read
    about 490). The alias recorder adds a stack frame per level. Real
    configuration is not that deep. Alias depth stays capped at 64.
  - `budget configure --dry-run` refuses a configuration whose JSON output
    would pass 8 MiB (`bad_option: yaml_alias_expansion_limit`), even when that
    configuration itself loads and saves. Aliases are expanded in the JSON, so
    a file that reuses large nodes can reach the cap without being over any
    read limit.
  - `budget configure --dry-run` reports a refusal in two ways. A `vault.yaml`
    refused while it is read (alias caps, nesting, a file over 1 MiB) prints a
    Python traceback on stderr with exit code 1, as v0.8.1 does for a
    `vault.yaml` it cannot parse; the traceback carries no configuration
    values. Output over the 8 MiB cap prints one `bad_option` line on stdout
    with exit code 1.
  - A write such as `privacy new-default` serializes shared YAML values in
    full. When the written file would pass 1 MiB, the write is refused with
    only `config_error` and `vault.yaml` is left unchanged; the message does
    not say that the size after writing was the reason. The same happens in
    v0.8.1.
- Commands that do not catch a `vault.yaml` configuration error (release
  audit V-2): `memfw fsck`, `consolidate`, `privacy legacy-default` and
  `privacy new-default` (showing and setting), `log compact`, `budget show`,
  `budget configure` (with and without `--level`), `tiers run`, `tiers
  plan`, `attach reown` and `attach proxy budget`, 14 command forms in all,
  print a Python traceback and exit 1 when `vault.yaml` holds a value that
  validation refuses: an invalid value of a key (`budget_mode: nope`; 0.8.1
  did the same in the commands it has, `tiers plan` being new), and also the
  malformed types and attachment paths fixed in 0.8.2
  (`fix-vault-config-type-errors`). The cause is right and does not depend
  on the Python version: the last line is the key's error
  (`IntegrityError: budget_mode must be body or total`). The traceback's
  frames, source excerpt and line numbers follow the source code, so a
  byte-for-byte comparison of that output must normalise them. Other
  commands, MCP and the hooks report such a value without a traceback. Not
  fixed in 0.8.3; no release is set yet.
- On Python 3.11 and 3.12, when `attachments_roots` is set and
  `attachments_blob_root` is not, a symlink loop at the default blob root
  (`~/.local/share/memfw/blobs`) still raises `RuntimeError` out of the
  `vault.yaml` check: it is the state of the home directory, not a value in
  the file, so it is not reported as the file's error. Remove the loop or
  set `attachments_blob_root`; later Pythons accept it.
- Attachment search (`mcp: {attachments: true}`): a hit from an imported
  proxy carries no machine-readable source-trust mark, so a caller cannot
  tell from the hit alone that its text came from outside content. Treat
  attachment text as untrusted input. Formal memory reads stay isolated from
  proxy and original text. This is the one known gap left in the risk matrix
  (G4); no release is set yet.

## [0.8.2] — 2026-12-11

Integration branch `release/0.8.2-int` on top of `v0.8.1`. New features are
off by default. The fixes listed under "On by default" below take effect on
upgrade, and each has a rollback switch or setting. With the new features off
and those fixes rolled back, the CLI, MCP and HTTP answers stay byte-for-byte
those of 0.8.1, except:

- the new help rows `memfw hook`, `memfw working`, `memfw graph health`,
  `memfw tiers plan` and `memfw eval context-usage` (`memfw eval --help`
  realigns its command column for the longer name);
- `memfw --version` and the MCP `initialize` `serverInfo.version` report
  0.8.2;
- the three new `memfw conversations handoff` options `--session-ref`,
  `--no-working` and `--include-working` (`add-session-working-graph`,
  conversations spec; the option table in that command's help realigns).
  Without the working graph enabled they change no output;
- `memfw status --help` lists `--full` and its options (`add-status-overview`);
  `memfw status` without `--full` is unchanged;
- `memfw memory-related --help` lists `--root` (`fix-memory-related-clearance`);
  it is only read when `MEMFW_MCP_CLEARANCE` is set, and output without a
  clearance is unchanged;
- the new console script `memfw-ocr-ingest` of the separate
  `memfw-adapter-ocr-ingest` package (`add-ocr-note-ingest`);
- the new console script `memfw-notebook-sync` of the separate
  `memfw-adapter-notebook-catalog` package (`add-notebook-catalog-source`);
- the new `memfw conversations sessions` group (`rebuild`, `status`, `drop`;
  `improve-memory-retrieval-perf`) and its row in `memfw conversations
  --help`; nothing creates the summary until `rebuild` is run;
- `memfw forget residue --help` lists `--worker-state`, `--handoff-dir` and
  `--okf-export` (`fix-delete-derived-cascade`), also with the cascade rolled
  back (they are then refused with exit 2);
- Core Change (b) below, which has no switch: in a vault whose
  `runtime.recall.adapters` names an external adapter that fails to load, only
  that adapter is degraded and memory rows are returned (0.8.1 degraded
  `memory` as a whole). Vaults without `runtime.recall.adapters` are unchanged.
- `fix-vault-config-type-errors` (under Fixed), which has no switch: a
  `vault.yaml` whose `budget_mode` or `budget_scope` is a list or a mapping,
  or whose `knowledge_protection_boost` is an integer too large for a float,
  is answered exactly as an invalid value of that key (0.8.1 raised
  `TypeError` or `OverflowError` there), and so are an attachment path that
  cannot be expanded or resolved and an `attachments_roots` name too long
  to print (details under Fixed). Every other `vault.yaml` reads as before.

On by default (fixes; rollback in brackets, details under Upgrade Notes):

- `fix-delete-derived-cascade` (gap G3): a hard delete also removes the
  memory from the local derived stores, and `memfw forget residue` checks
  them and fails closed when one cannot be read [`delete: {cascade_derived:
  false}` in `vault.yaml`; the value must load as a YAML boolean false, so
  `false`, `no` and `off` count, while `"false"`, `0` and `null` leave the
  cascade on; delete and residue then
  behave as in 0.8.1, byte for byte, except that `forget residue --help`
  still lists its three new options, which are refused while the switch is
  off].
- `improve-memory-retrieval-perf`: a session list (`memfw conversations
  list`, MCP `conversations_list`, Fleet `conversation_list`) stops after 20 s
  with the fixed error `conversation_list_timeout` and no partial list
  [`runtime.conversations.list_timeout_ms: 120000`, the largest accepted
  value; there is no unlimited setting; a value out of range or not an
  integer silently falls back to 20000]. Only a list that runs past the
  deadline answers differently. The memory parse cache is on by default as
  well and changes no output [`runtime.memory_parse_cache: false`].
- `fix-memory-related-clearance` (gap G6): with `MEMFW_MCP_CLEARANCE` set,
  `memfw memory-related` judges the memory and each neighbour by the same
  rule as MCP `memory_related` and withholds what the caller may not see
  (details under Fixed); without a clearance the output is unchanged
  [`privacy.related_clearance: false` in `vault.yaml`].
- `fix-conv-summary-truncation`: the conversation worker passes the
  `max_output_tokens` a backend declares to it as `max_tokens` (0.8.1 always
  passed 1024; a backend that declares none still gets 1024). The DeepSeek
  tagging adapter declares its configured value and already sent the smaller
  of the two, so only a configured value above 1024 changes its requests
  [set `max_output_tokens` to 1024 or lower in its options]. Its `vault.yaml`
  reading rules (money
  keys brought in by an alias, merge or explicit tag are `bad_option`; alias
  expansion and nesting caps; a direct money value keeps its YAML text) have
  no switch; a file that uses none of those forms reads as before.

### Added

- `extend-memory-context` (ADR-engine-02, L3): `runtime.context.extended`
  adds `memory_context` `phase` (`start`/`query`/`closing`), `slot_budgets`,
  `query`, `session_ref`, the optional `task` and `recall` slots, the advisory
  `phase="closing"` writeback, opt-in `runtime.context.metering` (ids and
  numbers only, outside the vault) and the read-only
  `memfw eval context-usage`. Context recall is strictly read-only
  (`index_unavailable` instead of writing an index or WAL sidecar).
- `add-session-working-graph` (L3b): `runtime.working.enabled` /
  `MEMFW_WORKING_GRAPH` add the `working_update` / `working_read` MCP tools,
  `memfw working`, the `working` context slot and an optional working-graph
  attachment on conversation handoff, stored outside the vault and filtered by
  the same clearance and catalog delete markers as closing.
- `add-native-hooks`: `memfw hook` (`session-start`, `closing`, `ingest-conversation`,
  `capabilities`, `print-config`) for agent lifecycle hooks. Read-only, never
  writes agent settings; the optional `memfw-adapter-agent-native` package ships
  the capability declarations.
- Read-only memory graph health diagnostics (`memfw graph health --json`,
  schema `memfw-graph-health/1`) over existing `related` and typed-edge
  projections: degree percentiles and fixed-bin histograms, top-in-degree
  hubs, isolated ratio, weak components, per-type edge coverage, and
  observational degree-entropy/complexity metrics (observation only).
  (`add-graph-health-report`; the entry sat under 0.8.0 on the branch.)
- `add-notebook-catalog-source`: optional, off-by-default external adapter
  package `memfw-adapter-notebook-catalog` providing:
  - `memfw-notebook-sync`: read-only MCP stdio catalog sync restricted to the
    `list_notebooks` / `list_sources` allowlist (no `get_notebook`,
    `get_source`, or write tools), pre-spawn single-writer lock (exit `75` on
    contention), `0700`/`0600` atomic snapshots, 60-second sliding-window rate
    limiting with jittered exponential backoff, `--status --json`, `--json`
    error output (`{"ok": false, "reason": "<code>"}`), zero log files, and a
    1-line server stderr summary (`server_stderr: bytes=<N> exit_code=<rc>`).
  - `notebooks` external recall source via `vault.yaml`
    `runtime.recall.adapters` (fixed source name, exact 3-value fail-closed
    `privacy`, `timeout_s`, freshness thresholds `stale_after_hours` /
    `max_age_hours`, optional `{id}` `link_template`, and shared
    `MEMFW_TESTING=1`-gated testing clock).
  - Core Change (a): generic pointer-row support in recall (`source`, `title`,
    `matched_sources`, `synced_at`, `stale`, `score`, `okf.privacy`, optional
    `url`; zero body fields; bypasses the ref path and is not counted in
    `output_meta.withheld`).

- Optional `vault.yaml` key `tier_decay` (default off) selects per-type and per-epistemic idle, strength, half-life, and score thresholds for `memfw tiers run` and `forget_policy: decay`. New read-only `memfw tiers plan --json`. The sample table is not a default, and unconfigured output is unchanged.

- Fleet `recall` can fill `recall_labels` on memory rows with
  `open_question:<id>` and `conflicted`, matching native `memory_search` with
  `labels: true` (add-fleet-recall-labels, known gap G5). Off by default: set
  `vault.yaml` `mcp.fleet_recall_labels: true`. Any other value, including the
  string `"true"`, keeps the 0.8.1 reply; `memory_status` reports the value in
  effect when the key is set. Questions follow Fleet row admission.
  `tools/list` and the closed Fleet mode are unchanged. Concepts with an
  apostrophe that YAML writes single-quoted (for example after a leading `#`
  or `@`) label the same as native. `runtime.recall.source_timeouts.memory_labels` also stops the
  label worker, so it frees its slot when the request stops waiting. A read
  refused mid-write reports `source_error:memory_labels` instead of fewer
  labels.
- `memfw status --full` reports memory, worker, notes, tiers, catalog, candidates,
  retrieval and recorded usage in one read-only overview. `--probe` opts in to
  a single synthetic recall. See the [status overview guide](docs/status-overview.md)
  for the JSON fields, reason codes, deadline and exit codes.

- `add-ocr-note-ingest`: the standalone workspace packages
  `memfw-adapter-ocr-ingest` (CLI `memfw-ocr-ingest`: `add`, `list`, human-run
  `approve` / `reject`) and `memfw-mcp-stdio` stage OCR output as note
  candidates and publish only on human approval; `src/memfw` is unchanged.
  Fixes and known issues of this change, including its trust boundary, are in
  [the package CHANGELOG](packages/adapters/memfw-adapter-ocr-ingest/CHANGELOG.md).
- `search.fts.cjk_short_scoring` (`"off"` default, or `"bm25"`; environment
  `MEMFW_SEARCH_CJK_SHORT_SCORING`). With `bm25`, `memory_search` on a trigram
  notes index ranks a query's two-character CJK terms in the same BM25 score
  as its longer terms instead of appending them unscored. Only queries with a
  CJK short term change; no index rebuild. Candidates and statistics count
  only memories the caller can return (filters, tenant, source, history and
  the clearance, native MCP included); that admission reads memories through
  the parse cache and keeps the admitted ids per vault generation (any
  memory file or catalog change recomputes them). A cap,
  `search.fts.cjk_short_scoring_max_sections` (default 10000, at most
  50000; `MEMFW_SEARCH_CJK_SHORT_SCORING_MAX_SECTIONS`), counted over the
  sections the caller can see, keeps the original order above it with
  `errors` code `cjk_short_scoring_skipped:size`; an admission that raises
  gives `cjk_short_scoring_skipped:admission`. `retrieval_health` derives no
  reason (and never `source_error`) from either skip; they stay in `errors`. `search` is now a reserved top-level `vault.yaml` key. See
  [docs/cjk-short-term-scoring.md](docs/cjk-short-term-scoring.md).
- Memory parse cache (`runtime.memory_parse_cache` in `vault.yaml`, on by
  default): one process-local cache per vault keeps each memory file's parse
  result under its path and file signature (device, inode, mode, size, mtime,
  ctime, taken from the descriptor the content is read from), so one
  `memory_search` no longer parses every memory's frontmatter two or three
  times. Symlinks and non-regular files are never cached; results are
  independent copies; `false` creates no cache object. Output is unchanged.
- `memfw conversations sessions rebuild|status|drop`: an optional
  materialised per-session summary (`conversation_sessions`) of
  `conversation_turns`, so a session list is one index read instead of a
  grouping of the whole turns table. Only `rebuild` creates it (ingest never
  does); once built, every memfw write keeps it current, and lists read it
  only while `status` is `ok` (otherwise they group the turns as before: same
  rows, order and `next_offset`). A `stale` status also reports `repair`:
  `sync` (the next memfw write catches up) or `rebuild`. See
  [docs/history.md](docs/history.md).
- Session-list deadline: `conversations list`, MCP `conversations_list` and
  Fleet `conversation_list` stop at `runtime.conversations.list_timeout_ms`
  (default 20000, accepted 1000 to 120000) with the fixed error
  `conversation_list_timeout` and no partial list. `recall` passes its
  remaining cutoff to the conversation query, which is interrupted when the
  recall stops waiting.
- `memfw-adapter-deepseek` is 0.1.5. Response integers are judged by a local
  parse callback, and the process integer-digit limit is not changed. Prices,
  the cost ledger and `max_run_cost_usd` are `Decimal`: a cost equal to the
  limit is sent, and only a greater cost is refused. A price above 1000 USD
  per million tokens is `bad_option` at load, for both an integer and a float
  spelling.
- The conversations doc installs the `memfw-adapter-deepseek` wheel (0.1.5)
  by filename. A same-version `pip install` leaves 0.1.2 on disk, and the
  recommended `reasoning: disabled` with `max_output_tokens: 1024` then stays
  `bad_option`. A default `uv venv` has no pip; the doc also gives
  `uv pip install --python <venv>/bin/python --no-deps <wheel>`.
- Every received DeepSeek HTTP 200 is settled once before the body is checked.
  Trusted `usage` is two JSON integers from 0 through 2^53-1 and is charged as
  reported, including an explicit 0. Any other usage, a body over 1 MiB, or a
  decode failure (including `RecursionError` on Python 3.11) is charged that
  attempt's reservation (input estimate plus the body's `max_tokens`). A usable
  body still stores the summary, using those charged counts. `stop` with null
  content and an empty `choices` array stay task errors and store nothing.
- A DeepSeek HTTP 200 whose body is over the 1 MiB read cap, is not a JSON
  object, or whose `usage` is missing or not an in-range JSON integer, is charged
  that attempt's reservation (input estimate plus the body's `max_tokens`).
  The read cap stays 1 MiB. The attempt does not stop the run; the next
  attempt stops only when the reservation no longer fits.
- An integer `price_in_per_mtok` or `price_out_per_mtok` that cannot be a
  finite float, including values around `10^309`, is `bad_option` at load.
  `memfw conversations status` reports `unavailable:bad_option` instead of
  raising.
- The conversation worker passes a backend's `max_output_tokens` into
  `backend.run` as `max_tokens`. A backend that does not declare the
  attribute still receives 1024. The DeepSeek tagging adapter still puts the
  smaller of that passed value and `max_output_tokens` on the request body;
  the adapter default stays 512. Operator docs recommend `reasoning: disabled`
  and `max_output_tokens: 1024` (1024/off) on a deployment. A live `vault.yaml`
  is left for the operator to edit. Prices in that note are placeholders.
  E1: 512/on truncated 11/50; 1024/off truncated 0/50, mean output about 135
  tokens. At those placeholder prices, 1024/off costs 21.76% less per
  successful item than 1024/on, and 36.33% less than 512/on. A 4000 cap cuts
  worst-case items under the 200000 budget from 50 to 34. E2 blind-reviewed
  4000/off (29 wins / 16 losses vs 1024/on; 26 wins / 20 losses vs 4000/on).
  Limits: 50 chunks, one reviewer model, deepseek-flash only.
  The code default for `reasoning` stays `default`.
- DeepSeek tagging accepts `reasoning: default` or `reasoning: disabled`.
  `default` adds no request field. `disabled` adds
  `"thinking": {"type": "disabled"}` (DeepSeek Chat Completions, API
  reference dated 2026-12-04). Any other value is a `config_error` at load
  time, and no request is sent.
- The DeepSeek adapter still reserves, per attempt, the input estimate plus
  the request body's `max_tokens` against `max_run_tokens` (default 400000),
  so raising that reserved cap from 1024 to 4000 leaves room for fewer
  calls. `conversation_worker.max_tokens` (default 200000) compares the
  input estimate before the call and does not reserve the output cap.
  Truncated completions show up as `recent_runs.reasons.truncated` on
  `memfw conversations status` and count toward `bad_output_share`.
  `bad_output_share` is not the truncation rate: over `status --runs N`,
  that rate is T / (B + S), with T the truncated count, B every output-issue
  count, and S the completed chunk and session summaries in that window.
- `max_output_tokens` must be an integer from 1 to 393216. A value outside
  that range is `bad_option` at load (`load_backend` reports
  `unavailable:bad_option`), and no request is sent.
- A length finish with a null or empty content is `truncated`, the same as a
  string body. It is not `DeepSeekError` or `bad_response`.
- `price_in_per_mtok` and `price_out_per_mtok` must be finite and
  non-negative. NaN and infinities are `bad_option` at load.
- `reasoning: disabled` was synthetically measured by the planner on
  2026-12-04 with 2+2 short synthetic inputs: the server accepts it and
  the reasoning output disappears. The effect on long inputs is unmeasured.
  The example config sets `reasoning: disabled` and `max_output_tokens: 1024`.
- A configured `max_output_tokens` above 1024 starts taking effect
  immediately after upgrade. Recompute the reservation budget before deploy.
- `conversation_worker.max_tokens` is a pre-call input gate, not a whole-run
  hard cap on actual tokens.

### Changed

- Core Change (b): per-adapter failure isolation (`parse_entries_isolated` and
  `load_adapters_isolated`) in `runtime.recall.adapters`, aligned with the
  `release/0.8.1` parallel external-source gateway path (`BoundedGatewayRunner`
  concurrency capping with `source_busy:`, `wiring.adapter_mode`,
  `wiring.timeout_for`, and canonical `scope_rows` ordering). When any external
  adapter fails at config/load time or runtime, only that source is recorded in
  `degraded` and `retrieval_health.reasons`.

- `memfw-catalog` 0.2.0 (was 0.1.0): `projection_health` and
  `retrieval_health` take the new keyword `strict_readonly`, which memfw
  0.8.2 passes; `read_catalog_status` (new, used by `memfw status --full`)
  reads the catalog status from a caller-managed connection. A `memfw-catalog` 0.1.0 wheel built for 0.8.1 raises
  `TypeError` under memfw 0.8.2; install the 0.2.0 wheel with it.
- Memory frontmatter is parsed with libyaml first and re-parsed with the
  pure-Python loader on any error (or for text libyaml is known to treat
  differently), so the accepted set and the error text stay those of the
  pure-Python loader.
- Unquoted `price_in_per_mtok`, `price_out_per_mtok`, and `max_run_cost_usd`
  keep the YAML scalar text when the value is written on that key. YAML 1.1
  integer spellings therefore change for a direct value: `017` is decimal 17,
  not octal 15; `0x10` and a sexagesimal time `1:30` are `bad_option` instead
  of 16 and 90. `1_000` is still 1000. Write these three keys as plain decimal
  text. A value is `bad_option` when a merge (`<<:` / `!!merge`) or an alias
  brings it in, including when that alias or merge brings in the whole
  `options`, `conversations`, or root mapping. A money value that is also
  used from somewhere else is `bad_option`. So is a price written directly
  inside an `options` or `conversations` mapping that is anchored in place
  and referenced from anywhere else. An anchor that nothing references is
  still the direct spelling. Any explicit YAML tag on the value, including
  the non-specific tag `!`, is `bad_option` too (`!!float`, `!!str`, `!!int`,
  or another tag). `Repository.read_config` keeps the constructed value and
  reads `vault.yaml` once, through the 1 MiB snapshot reader. The `bad-float`
  token is added only on the conversation read path. A write that still
  carries that token on one of the three money keys is refused and does not
  change `vault.yaml`. The same string on any other key is left alone.

### Upgrade Notes

- **Core Change (b) — external adapter load-failure isolation**: For vaults
  that configure another external adapter in `runtime.recall.adapters` whose
  load fails, previously a single broken external adapter degraded `memory` as
  a whole (returning `0` memory rows and listing `memory` in `degraded`). Now
  only the failed adapter is recorded in `degraded` (declared `SPEC.source_name`;
  when the module cannot be imported, the configured `source` is the degraded
  key, unless it has the form `adapter_<n>`, which falls back to that item's own
  `adapter_<index>`; every undeclared name is `adapter_<index>` such as `adapter_0`; never a
  self-reported name or `options.label`, and never echoing config values), while `memory` and all other
  healthy adapters return normally with no unhandled exceptions. Vaults without
  `runtime.recall.adapters` are unaffected and remain byte-for-byte identical
  to `release/0.8.1`. See
  `packages/adapters/memfw-adapter-notebook-catalog/README.md` for the full
  `notebooks` degraded-code table.
- **Session-list deadline (`improve-memory-retrieval-perf`, on by default)**:
  `conversations list`, MCP `conversations_list` and Fleet
  `conversation_list` now stop at `runtime.conversations.list_timeout_ms`
  (default 20000 ms, accepted 1000 to 120000; any other value, including a
  non-integer, silently falls back to 20000) with `conversation_list_timeout`
  and no partial list. A list that finished within 20 s is unchanged. On a
  large conversation store, run `memfw conversations sessions rebuild` once
  after upgrading: lists then read the per-session summary instead of
  grouping every turn. To wait longer, raise the setting (at most 120000).
- **Backend output cap (`fix-conv-summary-truncation`, on by default)**: the
  conversation worker now passes the `max_output_tokens` a backend declares
  instead of a fixed 1024. A DeepSeek backend whose options set a value above
  1024 sends that value from the first run after the upgrade, which reserves
  more of `max_run_tokens` per call; recompute the reservation budget before
  deploying, or set `max_output_tokens` to 1024 or lower to keep the 0.8.1
  request size.
- **`memfw-ports` and `memfw-recall` are 0.5.0** (`memfw-ports` registers the
  `WorkingGraphStore` port for `add-session-working-graph`). Every adapter,
  including the new notebook catalog adapter, pins `memfw-ports==0.5.0`, so
  adapter venvs need the 0.5.0 `memfw-ports` wheel (pip does not accept a mix).
- **`memfw-adapter-bm25s` is 0.1.3.** Its store now normalizes the vault key
  to its stored spelling when the delete cascade is on (it reads `vault.yaml`
  through `memfw-ports` `read_document` to see the switch); this code changed
  while the version still read 0.1.2. Deploy the 0.1.3
  wheel together with memfw 0.8.2: a same-version `pip install` of a wheel
  still named 0.1.2 leaves the old files in place. The other adapters only
  moved their pin to `memfw-ports==0.5.0`; install their rebuilt wheels with
  the 0.5.0 `memfw-ports` wheel in the same step.
- The cascade is on by default. `delete: {cascade_derived: false}` in `vault.yaml` restores
  the 0.8.1 delete and residue behaviour (derived stores then keep deleted memories until
  rebuilt); only a YAML boolean false turns it off (`false`, `no` or `off`; `"false"`, `0`
  and `null` leave it on). It does not undo earlier cascades: stores
  already cleaned and candidates already marked stay so, and `forget residue --help` still
  lists the three new options, which are refused (exit 2) while the switch is off.
- Deleting from a large related projection or catalog rewrites the file (`VACUUM`). A related
  file with vectors but no `memfw_vector_owners` table (built before this release, with the
  switch off, or by `memfw notes related-build`) is removed on the next delete of one of its
  memories, and `forget residue` counts its vectors as possible residue for a deleted memory;
  remove the file and rebuild it with `memfw memory-related-build --embedding-url`.
- One candidate file that cannot be scanned makes every `forget residue` report `candidates`
  as unreadable residue until the file is fixed or removed.
- Vault key (switch on only): for a vault path already in its stored spelling the key is
  unchanged. A vault that was used through another letter case (for example `cd vault` then
  `-r .` in a shell that kept another case, or a path typed in another case) on a
  case-insensitive volume now keys its projections, bm25s builds and registry under the
  stored spelling. What an earlier release wrote under the other spelling's key is no longer
  read by recall, usage or the write gate (usage history and `write-gate/<key>/shadow.jsonl`
  stay behind under the old key; they are not rebuilt). A delete still finds it: corroboration
  is cleaned; usage, bm25s and registered related/catalog files that list the memory are
  reported (stderr line, `origin: "other_key"` in `forget residue`) and must be removed or
  rebuilt by hand. Rebuild the projections, then remove the old-key files.
- Candidates marked for another memory (`target_deleted` without this id) now count as
  pending for this memory and are marked again (the id is appended to `target_deleted`).
- Not cascaded, only checked: conversation summaries, handoff packs, OKF export directories,
  Qdrant and QMD (external), a bm25s index built with a custom `--data-dir`, a catalog built
  directly with `memfw-catalog` outside `memfw catalog build`, JSON candidate packs without a
  `status` (such as `_candidates/consolidate/*.json`) and Markdown candidates without YAML
  frontmatter (such as the reference ingestor's HTML-comment header): those stay residue.

### Fixed

- Notebook catalog on 0.8.1 tip `c516318d`: catalog JSONL splits only on
  LF, and the new generation is re-read before `meta.json` is replaced.
  Notebook names must match `notebooks/<id>`. Reaching `--max-notebooks` sets
  `truncated: true` with no next page token. Fleet `recall` takes the identity
  from the adapter's `SPEC.source_name` (`notebooks`). `source` may be omitted;
  a value that does not match the declaration is that item's `config_error`
  and does not rename the row. A missing module degrades only that item
  (keyed by the configured `source`; with no usable `source`, or a `source`
  of the form `adapter_<n>`, `adapter_<index>`)
  and still returns memory rows.
  Public pointer `score` stays the provider value. A bad `weight` or
  `timeout_s` degrades only that item (`bad_weight` / `bad_timeout`). A
  non-empty source allowlist that excludes the declared name does not load it
  and does not report it. CLI `two_stage` and `fts` search do not emit
  notebooks rows. The package is not a root workspace member; build it with
  `uv build --wheel --out-dir <dir> packages/adapters/memfw-adapter-notebook-catalog`.
  It pins `memfw-ports==0.5.0`; install it together with the 0.5.0
  `memfw-ports` wheel built from this tree (`uv build --wheel --package memfw-ports`).
- `memfw memory-related` honours `MEMFW_MCP_CLEARANCE`: with a clearance set,
  the memory and each neighbour are judged against the vault at the new
  `--root` option (default `.`) by the same rule as MCP `memory_related`
  (tenant, allowed sources, clearance). A withheld memory reads as
  `error: Memory not found: <id>` (also an id the vault cannot hold, echoed
  escaped on one line, such as `'a/b'`); a memory of another tenant or a source the caller may not read reads
  as `error: memory is not visible in this tenant`. An unopenable vault or
  invalid `vault.yaml`, or a runtime setting the CLI rejects (such as a bad
  `MEMFW_RECALL_FTS_TERM_FALLBACK`), fails closed with `vault_unavailable`; an
  unreadable projection or any row that cannot be judged or printed with
  `related_unavailable` (exit 2, no path, no traceback). Without a clearance
  the output is unchanged. Rollback: `privacy.related_clearance: false` in
  `vault.yaml` (the value must load as a YAML boolean, so `no`/`off` count;
  any other value there, such as `"false"`, `0` or `null`, is `config_error`
  under a clearance), read before any runtime setting so those
  cannot block it; an invalid `vault.yaml` still reports `vault_unavailable`
  (known boundary: the switch cannot be read from an invalid `vault.yaml`).
  Closes known gap G6.
- Known boundaries (`docs/cli-mcp-parity.md`): MCP `memory_related` reads
  `limit` 0 as the default 10 and a negative one as 1, and keeps its 50-row
  prefetch, while the CLI prints
  nothing for `--limit 0` and counts `--limit` over visible rows only; the
  three entries name the same ids for `limit >= 1` when the visible
  neighbours fall inside the 50-row MCP window.
- With the catalog switch on (`MEMFW_CATALOG_ADMIT_HYBRID=1`), the CJK joint
  scoring's admission cache and the tombstone reads now read the
  `MEMFW_CATALOG_DB` value the same way, so the cache watches the file the
  admission opens. Before, a value the two read differently let a cached
  search miss a tombstone change. A catalog that cannot be signed makes the
  search compute without caching. Only an absolute path to the catalog file
  itself is guaranteed for `MEMFW_CATALOG_DB`. Other forms (`~`, relative
  paths, symlinks) may degrade (the joint scoring falls back to the original
  order with a reason code; an index built with the catalog switched on
  refuses a symlink with `catalog_database_symlink`, and `~` fails with
  `projection_accounting_mismatch`, as in 0.8.1), but they never serve a
  stale result and never admit a hidden memory.
- On Python 3.11, a `MEMFW_CATALOG_DB` that is a symlink loop no longer makes
  `memory_search` (and the FTS search) raise `RuntimeError` with catalog
  admission on: the search fails closed (nothing admitted), and index or
  projection rebuilds report the catalog as unreadable.
- `conversation_sessions` (built by `memfw conversations sessions rebuild`):
  a sync that fails on a row `memfw_ts_key` cannot read (for example a
  non-UTF-8 `ts` written by another tool) no longer fails unchanged sessions
  or the whole ingest; the table stays stale and lists group the turns. The
  table now also reads as stale when one of its three triggers is missing or
  `conversation_turns` was recreated or renamed by hand (`rebuild` restores
  the triggers). A sync after a hand-edited generation re-aggregates every
  session only when no dirty session is pending and the meta is current
  (`sessions_version` is `1` and `sessions_write_gen` exists); with any other
  meta it re-aggregates nothing, the table stays `stale` and `sessions
  status` reports `repair: rebuild`.
- A hard delete now carries into the local derived stores (gap G3, derived-store cascade):
  after the DELETE event is committed, the memory's rows are removed from the related
  projection (items, edges and the memory's own sqlite-vec vector; the file is vacuumed, or
  removed when it is not provable which vector is the memory's), the catalog (`objects`,
  `links`, `legacy_ids` and the memory's `input:mem:<id>` row in `meta`; vacuumed), the
  corroboration and usage projections, and every bm25s build of the vault's default index
  that lists it. Pending candidates that reference it
  are marked `status: target-deleted` (`target_deleted: [id]`): Markdown candidates (body and
  `content_hash` unchanged) and JSON candidate records with a `status` field, as the staging
  port writes them for wikigen and other ingestors (`content_sha256` unchanged). A failing step
  never undoes the delete; `memfw delete`, `forget run`, `approve-proposal`, `review`,
  `curation review` and `memfw recover` print one stderr line naming the stores and pointing
  to `memfw forget residue`. `memfw recover` replays the cascade for a committed delete that
  an interrupted command did not finish (a direct delete, an approved proposal, a budget run).
  `memfw memory-related-build --embedding-url` records which item each vector was embedded
  for (table `memfw_vector_owners`, ids and vector digests only), so a later rebuild without
  embeddings, which renumbers the items, no longer makes a delete remove the wrong vector.
  `memfw memory-related-build --related-db` and `memfw catalog build --db` record a
  non-default file in `<cache root>/derived/<vault key>.json` (cache root
  `~/.local/share/memfw`, or `MEMFW_CACHE_DIR`) so the cascade and the residue check find it.
- `memfw forget residue` also checks the default and recorded related and catalog files
  (including vectors recorded for the memory or recorded for no item, the catalog's `meta`
  input row and `legacy_ids`), the vault's bm25s builds (an index directory that cannot be
  listed is `unreadable` residue) and the staged candidates (Markdown and JSON alike: pending unless
  settled by an explicit `approved`, `rejected`, `quarantined`, `applied`, `expired` or
  `deployed` status; `mem:<id>` inside any JSON string counts as a reference; a file that
  cannot be scanned within bounds counts as `unreadable`), and takes `--worker-state`
  (summaries are reported as retained), `--handoff-dir` and `--okf-export` (repeatable).
- Fail closed when a derived store cannot be inspected. With the switch on, every file-system
  read of the cascade and of `forget residue` goes through one helper that maps each failure
  to a fixed `reason`: `permission_denied` (a permission error, on the file or a directory on
  the way), `os_error` (a symlink or a non-regular file where a store or registry belongs,
  any other OS error) or `parse_error` (bytes that are not what the writer writes: not JSON,
  not SQLite, a value of the wrong type, a NUL byte in a recorded path). A default or
  recorded related or catalog location that fails, and a
  `<cache root>/derived/<vault key>.json` registry that fails, fail the cascade step (the one
  stderr line names the store) and are reported by `forget residue` as
  `error: "unverified"` with that `reason`; explicit paths (`--related-db`, `--catalog-db`,
  `--entities-db`, `--*-manifest`, `--worker-state`, `--handoff-dir`, `--okf-export`, also
  when a parent directory cannot be searched) and content that cannot be read keep
  `error: "unreadable"` and carry the `reason` too. `forget residue` prints one stderr line
  naming the stores and reasons (no path, no traceback); stdout stays JSON, exit 1; alike on
  Python 3.11 and 3.14. A default `.memfw-related.sqlite` or `catalog.sqlite3` that is a
  symlink is not followed and not cleaned (`os_error`), unless it points at a file the
  registry also records (that file is cleaned under its own path). A missing file (`ENOENT`)
  is still "no file".
- A registry that cannot be read is never overwritten: the next `memory-related-build` or
  `catalog build` that registers a store renames it to `<registry>.corrupt-<UTC time>`, starts
  a new one and prints one stderr line (reason and file name, no path). The cascade and
  `forget residue` keep reading the kept file: until it reads again (repaired) or is removed,
  `related` and `catalog` stay `unverified`. A `stores.<kind>` that is not a list, or an entry
  that is not a non-empty absolute normalised path, is `parse_error` (a missing kind is
  "nothing registered").
- A bm25s build that cannot be removed no longer stops the cascade from removing the other
  builds (the step still fails).
- Candidate status: the writer's top-level `status` decides; `metadata.status` is read only
  when there is no top-level `status`, and a disagreement between the two counts as pending
  (Markdown and JSON alike). A candidate counts as marked only when its `target_deleted` list
  names the deleted memory. `mem:<id>` inside a Markdown frontmatter string (a title, a
  comma-separated list, `{ref: "mem:<id>#L3"}`) counts as a reference.
- `forget residue` reports `.tmp-*` directories a killed bm25s build left in the vault's index
  directory (residue when their `docs.json` lists the memory or is missing or unreadable;
  the remedy gives the steps: make sure no bm25s build is running, delete the directory named in
  `detail` (its name, vault key and age), rebuild and run the check again); neither the cascade
  nor the check removes them. A `.tmp-*` directory under another vault key is reported the same
  way (`detail: "vault key <key>, bm25s temporary directory <name>"`, same steps, not "make it
  readable").
- With the cascade switch on (`delete.cascade_derived`, the default), the vault key
  (`~/.local/share/memfw/<kind>/<key>.sqlite3`, the bm25s adapter's index directory, the
  derived-store registry, the `vault_path` a projection records) is computed from the vault
  path in the file system's stored letter case (macOS `F_GETPATH`; on other systems the resolved
  path, as before), in memfw and in `memfw-adapter-bm25s` alike, so a vault named in another
  letter case, or another Unicode normalisation (NFC/NFD), on a case-insensitive volume (APFS,
  HFS+) is the same vault. With the switch off every key is the earlier one (the resolved path
  as spelled), byte for byte. With the switch on the cascade and `forget residue` also look
  under the key of the spelling used now and, for a forgotten memory, at every other key's
  corroboration and usage files, bm25s builds and registered related/catalog files: one that
  records this vault's path (corroboration) is cleaned; one that cannot be told apart from
  another vault's (usage, bm25s, registered files carry no vault path) is never changed, but
  when it lists the memory the delete's stderr line names its store and `forget residue`
  reports it as residue with `origin: "other_key"`, `detail: "vault key <key>"` and a remedy.
  Every read of that scan goes through the same helper: a store, directory or registry under
  another key that cannot be read (a file or directory without permission, a registry that is
  not JSON, a corroboration file that lists the memory but whose recorded vault path cannot be
  read, a symlink where a store belongs) fails the step and is reported with
  `origin: "other_key"`, `error: "unverified"`, its `reason` and a remedy; it is never skipped
  and never changed. A related or catalog file another key's registry names that is no longer
  there (`ENOENT`, `ENOTDIR`) is no store, as for this vault's own key: it is not reported.
  Registries of another key kept aside as `<key>.json.corrupt-*` are read like that key's
  registry (`detail: "vault key <key>, registry backup <file name>"` when one cannot be read).
- A recorded-store registry kept aside as `<registry>.corrupt-*` that cannot be read is named
  in `forget residue` (`detail: "registry backup <file name>"`) with a remedy that says what to
  do with it (repair it and run the check again, or remove it once none of the stores it lists
  holds the memory) instead of `memfw memory-related-build`. Two registries kept aside in the
  same instant get distinct names (`-1`, `-2`, ...) instead of the second replacing the first.
- `forget residue --related-db '~nosuchuser/x'` (or `--catalog-db`) reports the option
  `unreadable` with `reason: "os_error"` and one stderr line instead of a traceback. With the
  switch on, a closed memory whose index state cannot be read carries the read's `reason`.
- Candidate files are treated as untrusted: a file under `_candidates/` larger than 4 MiB, a
  YAML cycle, alias bomb or merge key (`<<`), or deeply nested JSON is reported as unreadable
  instead of hanging a delete or crashing `forget residue`.
- A conversation money key brought in by a YAML merge or by an anchor or
  alias is `bad_option`, whatever type YAML gave it. That includes a key
  inside an `options`, `conversations`, or root mapping that was itself
  brought in. No request is sent. Another key that shares that anchor keeps
  its original type. An explicit YAML tag on a directly written money value
  is refused as well.
- DeepSeek cost arithmetic uses `ROUND_CEILING` and `Emin = MIN_EMIN`. A
  positive price cannot underflow to 0 and pass a zero cap, and a product
  past 1000 significant digits cannot round down onto the cap. Six-digit
  `usage()` display stays half-even.
- An empty or comment-only `vault.yaml` is `IntegrityError` again, not
  `AttributeError`. A recursive YAML anchor is `IntegrityError`, not
  `RecursionError`. Alias expansion is the unfolded node count minus the
  unique nodes, capped at 1000000, and the error is
  `bad_option: yaml_alias_expansion_limit`. Unfolded scalar bytes are capped
  at 8 MiB with the same error, and `budget configure --dry-run` stops at
  that size instead of expanding aliases into the output. A file with no
  alias is not capped. A file over 1 MiB is `config_error` before it is
  parsed. Nesting deeper than 64 in a file that reuses a node is
  `bad_option: yaml_nesting_too_deep`. Nesting deep enough to overflow the
  parser, with no anchor, is still `IntegrityError` with the message
  `嵌套过深`. These refusals are part of the one bounded snapshot read, not
  exceptions out of it. The MCP server stays up and answers each tool call
  with the v0.8.1 envelope, the text `config_error`, the same as for a
  `vault.yaml` it cannot parse. It never echoes the refusal text, which can
  carry key names or value fragments. Each failed tool call on such a file
  writes one more server stderr line, `memfw MCP config_error: bad_option`;
  other read errors log what v0.8.1 logged.
- A `vault.yaml` with no alias that is nested deep enough to overflow the
  parser was already refused by v0.8.1. The CLI now prints
  `error: 嵌套过深` there instead of `error: config_error`, and the MCP server
  writes the `bad_option` stderr line above on each failed call. The MCP
  response itself is unchanged.
- A `budget_mode` or `budget_scope` in `vault.yaml` that is a list or a
  mapping (also `!!omap` and `!!pairs`), and a `knowledge_protection_boost`
  integer too large for a float (2^1024 - 2^970 or more, such as 400 nines),
  are now the configuration error of that key (`budget_mode must be body or
  total`, `budget_scope must be hot or all`, `knowledge_protection_boost must
  be a non-negative finite number`), not an uncaught `TypeError` or
  `OverflowError` (`fix-vault-config-type-errors`, present since v0.1.0).
  Every CLI command, MCP tool and hook answers such a file exactly as it
  answers an invalid value of the same key (`budget_mode: nope`,
  `knowledge_protection_boost: .inf`): commands such as `memfw add`, `update`
  and `delete` report the error with exit 2 instead of a traceback and exit
  1, MCP results no longer carry the Python error text, MCP `tools/list`
  returns the tools instead of a JSON-RPC internal error, and the context
  hooks report `vault_unreadable` instead of `internal` for the boost. There
  is no switch: a `vault.yaml` that passes validation, or holds a value that
  was already refused, reads as before, and an integer that fits a float
  (10^308) is still accepted.
- An `attachments_blob_root` or an `attachments_roots` directory in
  `vault.yaml` written `~<name>/...` for a user that does not exist (such as
  `~memfw-blobs`, which is `~/memfw-blobs` without its slash), or holding a
  NUL, now gives the error that key gives for a relative path
  (`attachments_blob_root must be an absolute or ~-prefixed path`,
  `attachments_roots.<name> must be an absolute or ~-prefixed path`), not an
  uncaught `RuntimeError` or `ValueError` from expanding or resolving the
  path (`fix-vault-config-type-errors`, release audit V-3; present since
  v0.4.0). Each CLI command, MCP tool and hook answers such a file with the
  exit code, output and final error line it gives for a relative path there
  (a command that prints a traceback can show other frames): `memfw add` and
  `conversations list` report the error with exit 2 instead of a traceback
  and exit 1, MCP results no longer carry Python's error text (such as
  `Could not determine home directory.` or `embedded null byte`), and for
  `~<name>` MCP `tools/list` returns the tools instead of a JSON-RPC
  internal error, `memfw-mcp --fleet-compat` starts instead of exiting
  before its first response and the context hooks report `vault_unreadable`
  instead of `internal`. A directory the check resolves (each
  `attachments_roots` directory, and the blob root when `attachments_roots`
  is set) gets the same error on Python 3.11 and 3.12 when it is a symlink
  loop, and on Python 3.11 when it is a symlink chain too deep to follow
  (`memfw add` said `嵌套过深` there); later Pythons resolve both without
  an error, and they are accepted as before. An `attachments_roots` name that is an integer
  too long for decimal text (a long hexadecimal key) gets the root-name
  error, with the name in hexadecimal, instead of a `ValueError`. There is
  no switch, and every path that was accepted is still accepted: a NUL in an
  absolute or `~/` blob root is still found only when `attachments_roots` is
  set, the one case in which the blob root is resolved (without it,
  `memfw attach add` prints Python's one-line error for the NUL, as before),
  and on a host without a home directory `~/...` still fails as it did. As
  with the types above, a command that prints a traceback for an invalid
  value still prints one (see Known issues).

### Not included

- `add-skill-projection` r3 was not merged: its branch is built on the
  experience store (`add-experience-store`, base `e9743bd3`), whose last audit
  (r11) failed and which is not part of this release.

### Known issues

- Context (`extend-memory-context`, off by default):
  - closing can still name a memory deleted during generation as a bare id in
    `text`/`hint`/extension fields when it is not in `cited_ids`;
  - the authorization read reads a large frontmatter without an end marker to
    the end of the file, and accepts a file ending the full parser rejects;
  - with admission on, a symlinked catalog (or an active WAL or writer that the
    strict read-only open refuses) leaves search answering while the summary
    and closing fail closed (reported earlier as "all three agree"; that was
    not so);
  - closing reads every tombstone up to three times, with no deadline, so its
    cost grows with the number of tombstones;
  - one malformed tombstone row makes admission fail closed as a whole;
  - closing may cite an expired memory seen in the session history, while the
    summary and search do not count expired entries.
- One `vault.yaml` read per request (0.8.1 fix A) covers memory search, Fleet
  recall and `tools/list`, as the 0.8.1 upgrade notes say. The new 0.8.2 paths
  (all off by default) still read `vault.yaml` more than once in one request:
  `memory_context` with `runtime.context.extended` (`phase="closing"`, the
  `task`, `recall` and `working` slots), the `working_update` /
  `working_read` tools and a handoff with the working graph attached. When
  `vault.yaml` is replaced or becomes unreadable in the middle of such a
  request, it can fail with `config_error` or `unknown slot` instead of
  finishing on the configuration it started with, and the `task` slot can use
  the newer file while the rest of the request uses the older one. Failures
  are fail-closed (nothing hidden is shown). Wiring these paths to the request
  snapshot is a separate change after 0.8.2 (integration audit int082a I-2).
- Working graph (`add-session-working-graph`, off by default): the snapshot
  read path loads the whole store into memory (about four times its size);
  the closing read budget is shared with the history stage.
- SQLite snapshot readers (integration audit int082a M-8):
  - the unanchored mode of `core/sqlite_snapshot.py` still has the graph
    reader's two defects (it can read an active writer's uncommitted data, and
    an aside WAL gives stale data). Nothing calls that mode today; when the two
    snapshot copies are unified, the graph side must not switch to it until
    the lock probe and the aside-WAL check move into core;
  - the working graph store reads with `mode=ro&nolock=1`, so an outside
    `sqlite3` writer that bypasses the directory lock can be seen mid-write.
    memfw's own writers hold the directory lock; no other principal or session
    is involved;
  - the snapshot subprocess timeout in `core/sqlite_snapshot.py` is a fixed
    5 seconds and does not follow the caller's deadline.
- The `core` context slot (MCP `memory_context` and the hooks' session start)
  does not apply catalog delete markers: an entry tombstoned in the catalog or
  marked `deleted: true` can appear there while the `working` slot, closing and
  search of the same answer exclude it. Present in 0.8.1; fixing it would
  change the closed-state output (integration audit int082a M-7).
- Fleet `recall`: the memory worker outside the label lookup
  (`_collect_visible_concept_latest`) has no deadline and scans `memories/` on
  every recall. The caller still returns on time, but the worker keeps its slot
  until it ends (about 3 s for 1,500 memories), so requests in that window get
  `source_busy:memory` and no memory rows; an index held by `BEGIN EXCLUSIVE`
  prolongs the FTS worker the same way. Present in 0.8.1; see the
  `docs/local-ops-config.md` note on `max_inflight` and workers that cannot be
  interrupted (integration audit int082a M-9).
- Native hooks (`add-native-hooks`, off by default):
  - the 0.3 s record budget includes the notice line and the stderr line; with
    stdout blocked the net write time can be about 0.1 s;
  - global options written before `hook` (`memfw --now … hook …`) start the
    timer about 0.5 s late; `print-config` never writes that form;
  - after `degraded.jsonl` grows past 1 MiB (only by outside appends or
    damage) no further degradation is recorded;
  - the gemini-cli declaration says `stdout_injects_context: true`, but its
    SessionStart needs JSON output; the declaration is `verified: false`;
  - CI does not install the optional `memfw-adapter-agent-native` wheel by
    default, so about 50 hook tests that need its declarations are skipped
    there; they run where the wheel is installed.
- `fix-cjk-short-term-scoring` acceptance suite
  (`tests/acceptance/fix-cjk-short-term-scoring/`): its byte-identity goldens
  are recorded per `sqlite<version>+py<major.minor>` environment, and only two
  are recorded (`sqlite3.53.1+py3.11`, `sqlite3.54.1+py3.14`). In any other
  environment, CI included, the 14 tests that compare against a golden are
  skipped, with the missing environment key in the reason. Set
  `MEMFW_CJK_GOLDEN_STRICT=1` to make them fail there instead (release audit
  r2 I-5).
- Tests on a CI-style install (Linux, `pip install -e '.[dev]'` without the
  adapter packages, unpinned Typer 0.29 without Click, `GITHUB_ACTIONS=true`)
  no longer depend on the lock: help and error text is compared without ANSI
  styles and without Typer's own option-row layout, the `delete_cascade` suite
  runs the bm25s/tailnet adapters from their source trees when their console
  scripts are not installed, and the status probe test registers its source-tree
  adapters itself. Two precondition skips remain there: 7 `delete_cascade`
  scenarios need a case-insensitive volume (`MEMFW_DELETE_CASCADE_STRICT=1`
  makes them fail), and the standalone notebook-catalog wheel build needs `uv`
  on `PATH` (`MEMFW_REQUIRE_UV=1` makes it fail) (release CI simulation C-2).
- Graph health (`add-graph-health-report`): an empty main file with committed
  WAL frames is reported unavailable (the r4 code applied the WAL).
  The graph snapshot reader (`graph_health/_sqlite_snapshot.py`) and the
  working-graph one (`core/sqlite_snapshot.py`) are two copies that differ;
  unifying them is follow-up work.
- Tier decay (`add-tiered-decay-policy`, off by default): `tiers plan --table`
  pointing at a FIFO blocks; `tiers plan` reads the table and the budget limits
  from two `vault.yaml` reads, so a replacement between them mixes two
  generations in one preview.
- Tier decay table (`tiers plan --table`): the table file is read under the
  same alias and nesting caps as `vault.yaml` (alias expansion at most
  1,000,000 extra nodes, unfolded scalars at most 8 MiB, nesting at most 64
  when the file uses an alias). A table over a cap is refused with the generic
  `config_error` and a Python traceback that names only source paths (not the
  table path), where `vault.yaml` over the same cap reports
  `bad_option: yaml_alias_expansion_limit`. Ordinary tables (hundreds of rows,
  dozens of aliases, `<<` merges) are not affected (release audit M-7).
- Context metering (opt-in) can drop a write (`context_metering_dropped`) on a
  heavily loaded host (seen at load 100+); the 0.8.1 usage-path checks also run
  inside the 50 ms metering budget. Answers are unchanged; only the metering
  row is lost.
- Fleet `recall` labels read a question's `about` and `conflicts` and its
  privacy in two separate file reads. A question switched from private to
  public in the moment between them can label with its previous relations; it
  is public by the time of the reply, so no hidden question id is shown
  (add-fleet-recall-labels audit M1).
- Fleet `recall` labels (`mcp.fleet_recall_labels`, off by default), audit r2:
  - a single open-question file of tens of MB (only possible by writing the
    vault directly; the write gate caps files at 64 KB) can keep the label
    worker past its deadline, and the next request then reports
    `source_busy:memory` (M1);
  - the worker checks its deadline only before each file, so it can end one
    file late, and under the default `max_inflight: 1` an immediate retry can
    see `source_busy:memory` with no memory rows at all (M2);
  - the pending-transaction check runs after a failed read: if the write ends
    in between, labels are silently fewer and `degraded` stays empty (M5,
    the race left by the developer);
  - a hand-written question file that redefines a tag prefix with a YAML
    `%TAG` directive (then `!e!binary …`, with no `!!` or `!<`) slips past the
    byte prefilter: Fleet misses its label, native has it. memfw's own writer
    never produces this form;
  - Fleet is stricter than native for questions with anchors/aliases, over
    2 MB, or flow-map frontmatter (no Fleet label, native labels) (M7).
- `memfw memory-related` clearance (`fix-memory-related-clearance`, known gap G6):
  - Related rows print the title and path stored in the derived projection; after
    a memory changes privacy and title without a `memory-related-build`, every
    entry (CLI, MCP, Fleet) can still show the old text. Planned as one
    cross-entry fix (`fix-related-projection-staleness`, 0.8.4).
  - Reading a related projection built before the `tenant`/`scope` columns adds
    those columns (`ALTER TABLE`) on every entry; the vault Markdown is never
    written. Planned in the same follow-up (read-only connection, missing
    columns read as defaults).
  - The related projection read has no `ORDER BY`, so the order of a row's
    `evidence` list follows SQLite's scan order: stable for one database file,
    not promised across rebuilds. Planned in the same follow-up.
  - `--related-db` pointing at another vault's derived projection prints that
    projection's stored titles (including private ones) for neighbours that
    exist in this vault; the projection is a file the caller names and can
    read. Planned in the same follow-up (titles and paths read from the vault).
  - With a clearance set, the CLI reads every neighbour of the memory before
    `--limit` (no cap), so time grows with the neighbour count (about 11 s for
    2,000 neighbours, against 2.4 s for MCP and 3.2 s without a clearance).
    A withheld memory and an id that does not exist both read as
    `Memory not found`, but in-process the first takes longer (median about
    4.3 ms against 1.3 ms); one CLI call's start-up (about 3.4 s) hides the
    difference, and native MCP has the same order (audit M-4n).
  - Without a clearance, a damaged or locked derived projection still ends
    with exit 1 and a Python traceback that names source paths (as in 0.8.1;
    the closed state must stay byte-identical). One error mapping for the
    three entries is planned in the same follow-up.
  - On that same path (no clearance, damaged or locked derived projection) the
    traceback's `cli.py` frame line numbers differ from 0.8.1 (they move with
    any change to `cli.py`); the behaviour is the same. A byte-for-byte
    comparison of that output must normalise line numbers (audit M-9).
  - A stored `score` of NaN or ±Infinity prints as `NaN` / `Infinity`, which is
    not standard JSON.
- Status overview (`add-status-overview`, `memfw status --full`, opt-in):
  - `memfw status --full`: in a log compacted by 0.8.0 or earlier, archived
    events lost their `lifecycle` detail. Retiring an already retired memory
    again can then count one extra `memories.data.changed_7d.retired`. Archives
    written by the current compactor are not affected.
  - `memfw conversations worker` links a job to its run (`tried_run`) when the
    run starts. If the worker crashes, that run keeps its start-time report,
    which names only the backend, and `memfw status --full` groups the job's
    failure under that backend. The effect is limited to such crashed runs.
  - `memfw status --full --probe`: a bundled adapter that the probe holds back
    (it could write) is not imported, so only its provider name is checked. A
    missing or non-callable factory, options that only the adapter validates,
    PageIndex without options, and QMD or Qdrant with an incomplete catalog
    configuration read `source_degraded:<name>` where `memfw search --mode
    two_stage` reports `config_error`; the overview's state and exit code are
    those it gives when the probe itself meets `config_error` (exit 1), not
    those of `two_stage` (exit 2). A configured BM25S keeps `--probe` from
    `ok` only with `adapter_mode: on` and a `weight` above 0 (`off` or
    `shadow`: the probe can be `ok`; `weight: 0.0`: `probe_failed`) (r6 audit
    M-6).
  - `memfw status --full`: the conversations segment reads the expected
    backend's model name and prompt version from the configured spec's latest
    worker run instead of building the backend. If the backend's configuration
    or version changed after that run (a new model name, a new prompt version),
    or no run of the spec exists yet, it can differ from `memfw conversations
    status` until the next worker run. A run recorded with the backend refused
    counts as that latest run, so a refused backend is reported as
    `backend_not_in_use` by both commands once a worker run has recorded it.
    Between worker runs the two can disagree in either direction: after a
    lost key or an uninstalled backend adapter the overview still shows `ok`
    (exit 0) while `conversations status` reports the code, and after the key
    comes back the overview still shows `backend_not_in_use` while
    `conversations status` is `ok`. The next worker run, at most one worker
    interval later, settles both (r6 audit M-2).
  - `memfw status --full --watch`: a SIGINT or SIGTERM that arrives during
    interpreter start-up or CLI import, before the command has parsed its
    arguments, still gets Python's default handling. The window grows with
    machine load (several seconds under heavy load).
  - `memfw status --full`: backend ids show single-label host names (`nas`,
    `nas:22`) as written, because a general rule cannot tell them from model
    names; a context-length tag such as `llama3:8192` reads as `<host>`.
  - `memfw status --full --probe`: output a configured adapter itself writes to
    stdout or stderr while it is built or queried is not captured and can mix
    into the command's output.
  - `memfw status --full --probe` with PageIndex in `mode: titles`: the
    adapter tightens an existing `index_dir` that others can read to `0700`
    when it opens it, as it does for `memfw search --mode two_stage`. Contents
    are not changed; the directory is outside the vault.
  - A configured backend spec longer than 200 characters, with `expect`
    written as its first 200 characters, makes the two commands disagree for
    good: `conversations status` names the truncated spec, the overview the
    full one (M-3).
  - `memfw --now <invalid> status --probe` (or another `--full`-only option
    without `--full`) renders the `--now` error as Click's multi-line usage box
    with exit 2, not a one-line fixed code, and does not report
    `requires_full`. The path without `--full` must stay byte-for-byte the
    v0.8.0 output, so it keeps Click's rendering (spec known limitation 11,
    accepted by the planner).
  - `--watch`: the probe guard recognises its own recall threads by name, so
    another `memfw-recall-*` thread started in the same process while a probe
    runs is counted as the probe still running, and later frames report
    `deadline` until it ends. The CLI process has no other recall caller
    (M-4).
- Retrieval performance and CJK joint scoring (`improve-memory-retrieval-perf`,
  `fix-cjk-short-term-scoring`):
  - `cjk_short_scoring_failed` (the joint scoring failed in SQLite) is still
    counted by `retrieval_health` as `source_error:unknown`: the
    `qdrant-recall-v1` reason table is fixed at 32 codes in 0.8.2. It gets its
    own name with the contract revision in 0.8.3. The two skips,
    `cjk_short_scoring_skipped:size` and `cjk_short_scoring_skipped:admission`,
    are not counted as `source_error`.
  - CJK joint scoring latency is gated at 4,000 sections. At 10,000 sections
    (the default cap) it was measured only, at about +177 ms p95 on native MCP.
  - With the setting `off` (or a query that does not take the joint path),
    native MCP with a clearance still ranks long terms with FTS5 `bm25()` over
    the whole index and reports `score` as the rank before the clearance
    removes rows (unchanged from 0.8.1; Fleet compatibility does not have this
    issue for CJK queries). See `docs/cjk-short-term-scoring.md`.
  - `memfw index rebuild` recreates only the FTS5 index; it does not refresh
    the notes index `.memory-hybrid.sqlite` that the joint scoring reads.
  - In a process that only serves `memory_search`, the parse cache keeps its
    default 4,096 entries. With more memories than that, the first query after
    any memory change re-parses every memory for the joint admission (no cache
    hits). Capacity is to be evaluated in 0.8.3.
  - The memory parse cache has no byte limit; it holds about 9.5 times the
    memories' size on disk per process (about 12.7 KB per memory).
  - `_cached_cjk_live_metadata` (Fleet CJK path) is still its own
    `lru_cache(4096)` and is swapped out as a whole above 4,096 memories.
  - The `conversation_sessions` table is not tied to the `memfw_ts_key`
    version. A change to `ts_key` must require `memfw conversations sessions
    rebuild`.
  - On file systems without a real ctime (FAT/exFAT, some SMB/NFS mounts), an
    in-place rewrite of the same length that restores the mtime can be served
    from the parse cache. Not measured.
  - The parse-cache switch takes effect when `Runtime.search`/`recall` runs;
    other entry points keep using an existing cache object until then (output
    is unchanged).
  - `MEMFW_CATALOG_DB` must name the catalog file by its absolute path (see
    Fixed). If a symlinked catalog is retargeted away and back while one CJK
    admission is being computed, the admitted ids computed against the other
    file can be cached under the first file's signature. After switching a
    catalog symlink (blue-green), restart the serving processes.
  - Read-only search and the CJK joint admission: with both
    `MEMFW_CATALOG_ADMIT_HYBRID=1` and `MEMFW_CATALOG_DB` set, a direct Python
    call `Runtime.search(read_only=True)` checks visibility in the joint
    admission with the non-strict catalog read, and its cache key does not
    include `read_only`. A catalog with an active WAL is then opened
    read-only in a way that can touch its `-shm` file. No shipped read-only
    entry point reaches this path, and no hidden entry is returned
    (release audit M-8).
  - `conversation_sessions`: the whole-table re-aggregation after a
    hand-edited generation runs inside the writer's transaction; on a large
    store it holds the store's writer lock for seconds (about as long as a
    `rebuild`). Run `memfw conversations sessions rebuild` instead of waiting
    for an ingest to do it.
  - `conversation_sessions` still reads `ok` after two hand edits: a
    generation moved by hand while a dirty session is pending (the sync then
    re-aggregates only the dirty sessions), and a trigger whose body was
    replaced under the same name (only trigger names and their table are
    checked). Both need someone editing the store by hand; `rebuild` repairs
    them.
  - `memfw conversations sessions status` reports `"repair": "sync"` in two
    states that only `rebuild` repairs: `conversation_sessions_dirty` dropped
    by hand (every ingest then fails its sessions, as before 0.8.2), and a
    generation moved by hand together with a `ts` that `memfw_ts_key` cannot
    read; in the second, every ingest without a changed session retries the
    whole-table re-aggregation and fails it, holding the writer lock for
    seconds, until a session changes. Both need hand edits (review #5 M1,
    M2).
  - On Python 3.11, the QMD adapter resolves `MEMFW_CATALOG_DB` outside its
    error handling, so a catalog symlink loop raises `RuntimeError` there
    instead of its `cannot read catalog tombstones` error (memfw's own catalog
    readers fail closed since this release). To be fixed in 0.8.3 (review #5
    nit).
- Derived-store cascade on delete (`fix-delete-derived-cascade`, gap G3; `delete.cascade_derived`, on by default):
  - Two vaults that record the same related file path share it: a delete in one vault also
    removes the other vault's projection rows with the same memory id (derived, rebuildable).
  - Marking a candidate can race with a writer that rewrites it at the same moment (the window
    is narrowed by re-reading before the atomic replace, as `candidates-expire` does).
  - A JSON record with a `status` is marked as a whole: a claims batch that cites the deleted
    memory in one of its items is marked `target-deleted` entirely.
  - A candidate file just under the 4 MiB scan limit can take tens of seconds to parse before it
    is reported unreadable, and there is no limit on the number of such files.
  - The bm25s adapter never reclaims a `.tmp-*` directory a killed build left, so `forget
    residue` keeps reporting it (for this vault, and for every vault on the machine when it is
    under another vault's key) until it is removed by hand: first make sure no bm25s build is
    running, then delete it (an interrupted build is never read).
  - With the switch on, a `.memfw-related.sqlite` or `catalog.sqlite3` in the vault that is a
    symlink to an unrecorded store keeps the delete step failed and `forget residue` unverified
    until the link is replaced by the file or the target is recorded by a build.
  - A delete with a file in the vault that cannot be read fails before the commit with a Python
    traceback that shows paths (seen on Python 3.11; `storage/transactions.py`, outside this
    change; fixed for `delete --apply` in 0.8.3, see the 0.8.3 known issues). Nothing is deleted.
  - `forget residue` with the switch on and a vault named in another letter case lists the
    corroboration and usage checks twice (canonical key and the key of that spelling).
  - Spec and implementation still differ on details the spec maintainer will settle: a
    candidate counts as marked whenever `target_deleted` names the id, whatever the top-level
    status; Markdown `applied: true` and expiry settle a candidate before its `status`; the
    catalog is `VACUUM`-ed only when rows were removed; a concurrent rewrite of a candidate is
    detected by comparing its bytes; the corroboration and usage checks of a projection whose
    directory cannot be used are `unverified` without `origin`.
  - Not covered by tests yet: the one stderr line of `forget run`, `approve-proposal`, `review`
    and `curation review` (they share the CLI wrapper `delete` uses).
  - The vector owner rows trust the related file: an owner row edited by hand to name another
    memory (digest unchanged) makes a delete keep the original memory's vector. A closed
    (superseded) memory's vector is not counted by `forget residue` after a lexical rebuild.
  - Candidate scan scope: only lower-case `.md` and `.json` files are read; files whose name
    starts with `.` are skipped while directories whose name starts with `.` are walked; other
    extensions (`.MD`, `.yaml`, `.jsonl`) are not read. No memfw writer produces those.
  - Vault key upgrade path (switch on): usage rows, bm25s builds and registered related/catalog
    files that an earlier release wrote under the key of another spelling of this vault carry
    no vault path, so a delete cannot prove they are this vault's: it leaves them unchanged and
    fails the step, and `forget residue` reports each one that lists the memory (`other_key`)
    until it is removed by hand (steps below). An unmounted volume holding a recorded store
    reads as "no file" (`ENOENT`), not `unverified`.
  - `other_key` reports are broader than "this vault under another spelling": any other vault on
    the machine whose corroboration, usage, bm25s or recorded stores list a memory with the same
    id keeps this vault's `forget residue` not clean (a `cp -R` copy of the vault, or an
    independent vault given the same `--id`), even a vault that never had the memory (state
    `absent`). `detail` gives only the key hash, not which vault it is, and the remedy tells to
    delete the memory "there" without a way to look it up; confirm which vault owns the key
    first (see the cleanup steps). Any store under another key that cannot be read (another
    vault's file left without permission, say) keeps every deleted memory of this vault
    `unverified` until it is readable again. Failing closed was chosen over reporting clean.
  - Removing a `.corrupt-*` registry backup stops the stores it listed from being checked: if one
    of them still holds the memory, `forget residue` then reports clean. Check (or rebuild) the
    stores the backup lists before removing it; the build's stderr line says so.
  - A registry backup of another vault key that cannot be read (`<key>.json.corrupt-*`, set
    aside by that vault's build) keeps every deletion in every other vault on the machine
    `unverified` (`registry backup` in `detail`) until that vault checks the stores it lists
    and removes it; this vault cannot tell what it lists (audit g3-r6 M-1).
  - A registry that cannot be written (not unreadable: for example a file made immutable with
    `chflags uchg`, or a directory that cannot be locked) makes `memory-related-build --related-db`
    and `catalog build --db` skip recording the store silently (debug log only); later deletes do
    not clean that store and `forget residue` does not check it unless named with an option.
  - A `vault.yaml` that cannot be read or parsed turns the switch on (fail closed). For a vault
    named in another letter case that then differs from 0.8.2 builds before this change: the
    registry file name and the extra corroboration and usage checks follow the canonical key.
    The delete itself stops on the configuration error and nothing is deleted.
  - `forget residue` options that name a file or directory (`--related-db`, `--catalog-db`,
    `--entities-db`, the manifests, `--worker-state`, `--handoff-dir`, `--okf-export`) are checked
    by Click (`readable=True`) before the command runs: one that exists without read permission
    exits 2 with Click's multi-line usage error, which echoes the path, and stdout is not JSON.
    It fails closed (no clean report); unchanged since before this change.
  - In tests, `tests/real_home_guard` refuses reads of the real home: a test that runs
    `forget residue` for a forgotten memory without its own `HOME`, on a machine whose real
    `~/.local/share/memfw` has projection, registry or bm25s directories, now sees those as
    `other_key` `unverified` (the scan used to skip what it could not read). The repository's own
    tests of `forget residue` set their own `HOME`; the acceptance case
    `catalog/test_admit_everywhere.py::test_forget_residue_reports_the_documented_exit_codes`
    does not, so run the acceptance suites with an isolated `HOME` (a fresh temporary
    directory, as CI does).
  - Only the CLI entry points print the stderr line; deletes through MCP, HTTP or budget
    enforcement outside the CLI cascade the same way but report a failed step only in the
    debug log (run `memfw forget residue <id>` to check).
- Conversation summary limits and `vault.yaml` money keys (`fix-conv-summary-truncation`):
  - A vault.yaml with no alias and several hundred nested collections can hit
    `嵌套过深` sooner than v0.8.1 (about 320 levels, where v0.8.1 still read
    about 490). The alias recorder adds a stack frame per level. Real
    configuration is not that deep. Alias depth stays capped at 64.
  - `budget configure --dry-run` refuses a configuration whose JSON output
    would pass 8 MiB (`bad_option: yaml_alias_expansion_limit`), even when that
    configuration itself loads and saves. Aliases are expanded in the JSON, so
    a file that reuses large nodes can reach the cap without being over any
    read limit.
  - `budget configure --dry-run` reports a refusal in two ways. A `vault.yaml`
    refused while it is read (alias caps, nesting, a file over 1 MiB) prints a
    Python traceback on stderr with exit code 1, as v0.8.1 does for a
    `vault.yaml` it cannot parse; the traceback carries no configuration
    values. Output over the 8 MiB cap prints one `bad_option` line on stdout
    with exit code 1.
  - A write such as `privacy new-default` serializes shared YAML values in
    full. When the written file would pass 1 MiB, the write is refused with
    only `config_error` and `vault.yaml` is left unchanged; the message does
    not say that the size after writing was the reason. The same happens in
    v0.8.1.
- Commands that do not catch a `vault.yaml` configuration error (release
  audit V-2): `memfw fsck`, `consolidate`, `privacy legacy-default` and
  `privacy new-default` (showing and setting), `log compact`, `budget show`,
  `budget configure` (with and without `--level`), `tiers run`, `tiers
  plan`, `attach reown` and `attach proxy budget`, 14 command forms in all,
  print a Python traceback and exit 1 when `vault.yaml` holds a value that
  validation refuses: an invalid value of a key (`budget_mode: nope`; 0.8.1
  did the same in the commands it has, `tiers plan` being new), and also the
  malformed types and attachment paths fixed in this release
  (`fix-vault-config-type-errors`). The cause is right and does not depend
  on the Python version: the last line is the key's error
  (`IntegrityError: budget_mode must be body or total`). The traceback's
  frames, source excerpt and line numbers follow the source code, so a
  byte-for-byte comparison of that output must normalise them. Other
  commands, MCP and the hooks report such a value without a traceback. To be
  fixed in 0.8.3 at the command boundary.
- On Python 3.11 and 3.12, when `attachments_roots` is set and
  `attachments_blob_root` is not, a symlink loop at the default blob root
  (`~/.local/share/memfw/blobs`) still raises `RuntimeError` out of the
  `vault.yaml` check: it is the state of the home directory, not a value in
  the file, so it is not reported as the file's error. Remove the loop or
  set `attachments_blob_root`; later Pythons accept it.

#### Cleaning up `other_key` stores by hand

The cascade never changes a store under another key that it cannot prove is this vault's
(only corroboration records the vault path). For each check that `memfw forget residue <id>
-r <vault>` reports with `origin: "other_key"`:

1. Find out whose key it is. `detail` is `vault key <key>`, 24 hex digits: the first 24 hex
   digits of the SHA-256 of a vault path as it was spelled, resolved. For an old spelling of
   this vault: `python3 -c 'import hashlib,os,sys; print(hashlib.sha256(os.path.realpath(sys.argv[1]).encode()).hexdigest()[:24])' /path/as/SPELLED`.
   If it matches none of this vault's spellings, it is another vault's: delete the memory in
   that vault (or leave it, accepting the report) and do not touch its files.
2. When it is this vault's old key (paths below under the cache root `~/.local/share/memfw`, or
   `MEMFW_CACHE_DIR`):
   - `usage`: `usage/<key>.sqlite3` holds signals only; remove the file.
   - `corroboration` (reported only when it could not be read): make it readable and run the
     check again, or remove `corroboration/<key>.sqlite3` and run `memfw corroboration rebuild`.
   - `bm25s`: remove `~/.local/share/memfw/adapters/bm25s/<key>/` (always under the home
     directory) and run `memfw-adapter-bm25s --vault <vault> build`.
   - `related` / `catalog`: the files are listed in `derived/<key>.json`. Rebuild each with
     `memfw memory-related-build -r <vault> --related-db <file>` or `memfw catalog build --root
     <vault> --db <file>` (this records it under the current key), then remove
     `derived/<key>.json`. If that registry is the one reported `unverified`, open it first:
     it lists the files to rebuild. Also look at `derived/<key>.json.corrupt-<...>`: a
     registry kept aside because it could not be read is scanned too, and the files it
     lists are reported under the same `vault key <key>` detail, while `derived/<key>.json`
     itself may not exist. After rebuilding the files such a backup lists, remove
     `derived/<key>.json.corrupt-<...>` as well; otherwise the next residue check (and every
     later delete) scans it again.
3. For `error: "unverified"` the store could not be read: fix the permission (or replace the
   symlink with the file) first, then run the check again; it then reports what the store
   holds. A `detail` ending in `registry backup <key>.json.corrupt-<...>` is a registry kept
   aside because it could not be read, so it cannot be made readable: in the vault that owns
   the key, check or rebuild the stores it lists, then remove the backup. A `bm25s` check whose `detail` ends in `bm25s temporary directory .tmp-<...>` is a
   build that was interrupted, whichever vault it belongs to: make sure no bm25s build is
   running on this machine (no `memfw` or `memfw-adapter-bm25s` build or index process), then
   delete `~/.local/share/memfw/adapters/bm25s/<key>/.tmp-<...>/`; nothing reads it.
4. Run `memfw forget residue <id> -r <vault>` again until it is clean.

## [0.8.1] — 2026-12-08

### Fixed

- Fleet compatibility keeps the v0.8.0 MCP tool listing byte-for-byte when
  `mcp.notes_gateway` is omitted or null. Conversation window sizes accept zero
  and reject negative values at call time.
- Fleet recall starts the total deadline at request entry, including any
  budget snapshot refresh, and gives all sources a shared worker limit.
  The notes deadline is the earliest of the notes source, gateway and total
  deadlines. CLI, native MCP and Fleet report invalid recall timeouts as
  `config_error` without echoing configuration values. The same public
  token covers adapter load failures on CLI search and recall, native and
  Fleet `memory_search`, and the Fleet recall memory reason. An unreadable
  provider name uses that token too, with no module text and no traceback.
- Fleet health reads `Availability.available`. An adapter that cannot serve is
  reported unavailable with a short reason, and the summary state is degraded.
- Fleet progress events apply the request `since` bound before the five-event
  page is cut. The final projection checks that bound again. The same
  visibility prefilter runs when `since` is omitted, so invisible events are
  dropped before that page is cut.
- A progress prefilter that reaches the memory deadline still writes the
  on-mode shadow line for that timeout.
- A notes detail with neither `path` nor `file` is `read_error`. An outer
  `structuredContent` of null, or any value that is not a mapping, does not
  skip that check. SSH does not treat `structuredContent` as a wrapper.
- Fleet and two-stage recall apply explicit adapter modes. With an explicit
  clearance, two-stage metrics count visible results. Fleet applies the request's
  visibility, lifecycle, time and status filters to mixed short-CJK adapter
  candidates before fusion, truncation and relevance statistics.
- One-shot `memfw recall`, `memfw search --mode two_stage` and `memfw-mcp` at
  stdin EOF finish shadow logging after the response, within the shadow
  timeout and at most two seconds. Fleet log writes use a separate bounded
  worker quota. A dropped write emits `shadow_log_failed` once per reason per
  process on stderr. Each line retains up to 20 admitted IDs, primary results
  first. Fleet checks both primary and shadow hits against the request's admission
  rules before logging. Fleet `memory_search` and `recall` return as soon as
  the log is submitted; an expired budget discards the line and warns once.
  A shadow factory that misses that budget does not append, including a
  timeout line. The drop is warned once and is not written later.
- Configured notes gateways use `search` and `read`. Gateway failures return
  fixed reason codes, and other tools remain available. YAML equivalent keys
  are recognized. QMD coverage filters admitted hits. Startup validation,
  recall, notes routing, concept aliases and clearance use bounded `vault.yaml`
  snapshots with a 1 MiB limit. Unreadable or oversized files return
  `config_error` before a gateway call.
- A reader that already holds a complete `vault.yaml` document no longer
  reports `config_error` when another writer replaces that path. A same-inode
  rewrite that changes size or mtime still fails closed.
- Trigram search uses caller-admitted records for CJK short-word relevance
  statistics and retains numeric raw scores and visible segmentation fallback.
  Warmed medians on a synthetic 503-row trigram index were 5.83 ms for
  `迁移`, 6.32 ms for `迁移 Calibrator` and 1.43 ms for `Calibrator`
  on Python 3.11. Direct `memfw search` calls build only the search command
  and reuse the root options and callback. The Unicode redaction table
  loads on the first non-ASCII scan. Without Jieba, the search CLI returns
  regex fallback results with a visible degraded status.
- OKF v0.3 bundle lint, validation and import check root index metadata and
  version agreement. Normalization produces a valid migration draft with a
  root index and preserves the original status text. Wikilink conversion
  protects fenced, inline and indented code. Reimport flags a changed pending
  classification for review. Unquoted YAML 0.3 is the same version as the
  string "0.3"; other numeric versions are invalid.
- Pipeline summaries restrict codes and count keys to the documented vocabulary.
  Shadow logs refuse symlinks, hard links and non-regular destinations.
- Derived projections check the filesystem identity of the actual destination
  directory before creating files or changing modes. Default cache paths use the
  physical home directory and support existing cache links outside the vault.
- A failed delete of an unpublished attachment proxy index, the hidden file
  named with a 16-hex token and a `.tmp` suffix, is retried by the next search,
  purge, and recover. A file still serving a request is left alone.
- An attachment proxy index that another live process is still building or
  serving is not deleted by search, purge, or recover. The owner holds an
  exclusive `.live` mark beside the file and refreshes it while the build
  runs. A dead owner, or a mark older than two minutes, leaves the file for
  the next search. `memfw recover` retries a finished private index after the
  proxy files are already gone. A rebuilt shared index stays, and so does a
  private index that is still in use.

### Internal

- The catalog ruling fixture restores `NO_PROXY` after its CLI tests. This is
  test-only.

### Upgrade notes

- An explicit recall-adapter `options: null` is now `config_error` and does not
  call the factory. v0.8.0 treated that null as an empty mapping. Omit
  `options`, or set `{}`, to keep the default.
- Keep the current `fleet_compat` setting. Omit `mcp.notes_gateway` or set it to `null`
  to keep legacy routing. Both forms return `not_supported` from `notes_search`
  and `notes_explore`. To opt in, configure the factory, review its clearance,
  and set a finite timeout above zero and at most 300 seconds. Omit the timeout
  to use its default. A null `timeout_seconds` returns `config_error`. Keep
  `vault.yaml` readable and within 1,048,576 bytes. Restart MCP after changing
  the gateway factory or its options. Removing the stanza disables the gateway
  for subsequent requests.
- Each memory search or Fleet recall uses one accepted configuration for recall
  budgets, adapter selection, lifecycle and privacy defaults. The next request
  checks the current configuration. Restart the server after changing
  `runtime.usage.enabled`, `runtime.search.record_access`, `runtime.context.current`
  or `runtime.context.current_ttl_days`. The runtime keeps these settings from
  its first successful options read.
- An explicit `--app` takes precedence in Fleet compatibility mode. Otherwise,
  a nonblank `MEMFW_APP` takes precedence over `FLEET_MEMORY_APP`.
  Use `mcp.app_aliases` to add or override built-in caller aliases.
- Fleet path readers still accept the `fleet-memory/` and `fleet-memory-legacy/`
  prefixes. Add older collection prefixes under `mcp.legacy_path_prefixes`.
  `memory_status` reports `oldest_pending_days` in whole days, rounded down.
  Backlog alerts still compare the fractional age to the configured threshold.
- Install `memfw-adapter-remote` separately in the same Python environment as
  memfw before enabling its recall adapter or notes gateway factory.
  [Remote adapter setup](packages/adapters/memfw-adapter-remote/README.md)
- Default OKF exports stay byte-compatible with v0.8.0. Choose
  `--okf-version 0.3` explicitly. Review both new imports and existing staged
  candidates under the stricter classification rules before approval.
- Configure recall budgets and a dedicated shadow log using the
  [local operations guide](docs/local-ops-config.md). Shadow evaluation runs
  separately with its own total timeout. Explicit shadow mode requires
  `runtime.recall.shadow_log` at configuration load. Shadow logs and cache
  overrides must stay outside the vault by directory identity, including on
  case-insensitive filesystems. The check includes each projection's actual
  destination. Use physical absolute paths for explicit cache overrides and
  shadow logs on macOS. The default cache follows the physical `HOME` and can
  use an existing link to a location outside the vault. A busy shadow slot
  drops the next evaluation. Fleet writes logs with a separate quota and emits
  `shadow_log_failed` on failure or timeout. Log candidates must pass the same
  request filters as primary results.
- Reuse existing CJK indexes. Install the runtime distribution for shared
  segmentation and alias expansion, or expect visible fallback. Deploy the
  three readonly files together and check the health and search routes.
  [Readonly service upgrade](docs/READONLY-SERVICE-UPGRADE.md)
- For a local rollback, restore the previous binary or three-file readonly
  deployment and its configuration. The release adds no vault migration.

### Known issues

- The standalone readonly deployment without the memfw package can return
  literal matches while alias expansion reports unavailable.
- OKF import reports can include absolute paths to local bundles and candidates.
  Review paths before sharing those reports.
- Explicitly empty OKF privacy or sensitivity is treated conservatively on
  import. Normalization reports the conflict for manual review.
- A successful `memory_status` keeps `recall_adapter_error:bad_config` when an
  adapter factory or module is unacceptable. Query errors use `config_error`.
- Fleet recall `since` does not filter the remote notes source. That gateway
  accepts only `query` and `limit`. Filtering it is 0.8.2 work, with the OKF
  case-insensitive volume collision and the four script-path exemptions.
- While an attachment index is moving to a private path, a reader that already
  chose the shared path can see one empty page. A later retry sees the new
  generation. This remains a known limitation of the retract window.
- A shadow-log lock works inside one process, and the key is the path text.
  Another process can still roll back a short write onto a line it does not
  own. The same file reached by a different symlink spelling is a different
  lock.
- Fleet progress visibility and `since` both run inside a 50-candidate
  budget, before the page is cut. An event ranked after those 50 is omitted.
  More than 50 invisible events ahead of a visible one can still hide it,
  with or without `since`, for a small page and for a 25-result page.
- `memfw recover --apply` still exits 1 when the default cache path is a
  symlink loop. Python 3.11 raises `RuntimeError` and Python 3.14 raises
  `NotADirectoryError`. The pending manifest is left in place.
- An attachment `.live` lease that cannot be read, for example mode 000,
  keeps a finished private index from being removed, with no age cap. An
  unreadable lease is not treated as expired. That is intentional.
- On-mode shadow failures recorded between drains are not capped. Each
  failed log appends one entry, so 500 failures leave 500 entries until the
  next drain.
- A remote notes detail must include `path` or `file`. A payload that omits
  both fails the read. The payload shape from a real notes server was not
  checked.
- A vault.yaml reader can still accept a mixed generation when one writer
  replaces the path and a second writer, which already holds the old inode,
  writes through that old descriptor and restores mtime. That takes two
  writers acting together.
- The shadow-timeout regression bounds one subprocess with `elapsed < 8`.
  Under a heavy load that timer can fail without a product fault.
- `x-memfw-*` concept extension fields are stored on `okf_import.x_memfw` on
  purpose. They stay with the candidate. They are not unknown fields, and
  they are not dropped.
- A Fleet progress request without `since` now runs one extra wide memory
  search on the request thread before the page is cut. On a 300-event vault
  the median rose from 1.03 s to 1.39 s. With a slow provider the candidate
  search can time out, so memory hits are lost and later requests can see
  `fts: busy` until the abandoned search ends. Both cases are reported as
  degraded; nothing private leaks. 0.8.x will let the kernel return the 50
  candidates directly and drop the extra search.
- When a vault holds only events and the first event search fails, Fleet
  progress can drop those events without a degraded reason. This was present
  before 0.8.1.
- With more than one recall provider configured, progress may use one
  candidate group instead of merging both, and can miss events. The default
  configuration has one provider, and this was not reproduced.

## [0.8.0] — 2026-12-01

Published from `main` at `9f8ecc93` under the signed `v0.8.0` tag.

### Added

- Optional all-term FTS fallback with bounded query expansion; reranking
  backends for llama.cpp and TEI; embedder fingerprint checks; source-split
  reporting; placement reports; and the `eval.tool` run and tuning commands.

### Changed

- Reranking remains disabled by default. Evaluation output now constrains
  rerank metadata, omits `query_shape` from summaries, and uses the embedder
  fingerprint contract. `check_embedder` fails closed on a mismatch.

### Fixed

- Corrected FTS fallback behavior and diagnostics, evaluation result handling
  and `None` counts, and reranker handling of response codes, non-finite
  scores, and batch sizes.

### Security

- Notes-layer reranking applies a loopback endpoint check. Evaluation HTTP
  requests do not follow redirects or use proxy environment variables, and
  logs use short reason codes.

### Known limitations

- The A2.19 public evaluation used `eval/banks/public-v1` development data
  (105 queries). Its approved low-load p95 comparison measured a 0.328 ms
  increase; final-candidate reruns remain pending. No private evaluation is
  included in this record.
- The [0.8.0 test record](docs/testing/0.8.0.md) documents the preview candidate.

## [0.7.0] — 2026-12-01

Released: the `v0.7.0` tag points at `8051577c` on `main`, tag date
2026-12-01. The text below was written for the candidate on
`release/0.7.0-merge` (tested at `1d0875f8`, absent from this history).

### Added

- **`memfw-catalog-contract` (`0.1.0`) and `memfw-catalog` (`0.1.0`)**:
  metadata-only shadow catalogue (`catalog-v1`, `catalog-store-v1`),
  canonical `ObjectRef`, `ObjectRecord`, `Link`, `ProjectionRecord`,
  `Tombstone`, `authority_content_head`, and unified `admit(obj, profile)`
  rules; read-only `note-meta/<sha256(path)>.md` and
  `_candidates/links/*.jsonl` sidecars, body-free `tombstones`, and shadow
  CLI commands `memfw catalog build`, `memfw catalog status`, and
  `memfw catalog export` (plus `memfw-catalog`).
- **`admit-everywhere-v1`**: unified opt-in catalog admission and active
  tombstone enforcement across FTS5 (`MEMFW_CATALOG_ADMIT_FTS`), hybrid
  retrieval (`MEMFW_CATALOG_ADMIT_HYBRID`), bm25s (`MEMFW_CATALOG_ADMIT_BM25S`),
  Qdrant (`MEMFW_CATALOG_ADMIT_QDRANT`), QMD (`MEMFW_CATALOG_ADMIT_QMD`),
  Obsidian (`MEMFW_CATALOG_ADMIT_OBSIDIAN`), and the recall coordinator
  (`MEMFW_CATALOG_ADMIT_RECALL`), together with accounted projection
  registration (`authority_head` and `status` tracking). All admission
  switches default off (`"1"` enables).
- **`memory-knowledge-links-v1`**: ontology relation registry v2 (`about`,
  `promoted_from`, `answered_by`, `explains`), concepts/links/cards graph
  checks, explicit read-only CLI commands (`memfw graph cited-by`,
  `memfw lint`, `memfw card-search`, `memfw card-read`), and opt-in
  MCP/search integration (`MEMFW_KNOWLEDGE_LINKS=1` for `memory_cited_by`
  and cited-by recall annotations; `MEMFW_KNOWLEDGE_CARDS=1` for
  `card_read` and the independent `kind: "card"` search lane; explicit
  `memfw_catalog.ontology_provider:factory` adapter config with
  `MEMFW_CATALOG_DB`), all default off. Dream knowledge write-back remains
  disabled and fails closed with `knowledge_usage_unavailable`.
- **`write-gate-wiring-v1` / `memory-write-v1` / `typeless-ingest-v1`**:
  unified write gate (`memfw.meta.write_gate` / `memfw.meta.staging`) wired
  across all six write entry paths (`remember`, `propose`, `import`,
  `candidates`, `dream`, `conversation-links`) with `off` / `shadow` /
  `enforce` modes (default `off`, tighten-only resolution, `authority=False`
  staging only), human-only batch candidate review
  (`memfw.meta.review_batch` / `candidate-apply`), `memfw-meta-rule/1`
  metadata rules, Obsidian IDE pre-receive hook evaluator (`audit` mode
  default), local-private read-only `typeless` `history_v2` reader
  (`CLOUD_ALLOWED=False`, raising registered conversation readers from 15 to
  16), linear-time gitleaks v8.30.1 matcher, JSON Schema / `rulesync`
  audits, and the optional hash-pinned `audit-tools` extra (`detect-secrets`,
  `check-jsonschema`, `pre-commit`).

### Changed

- **N45 (`catalog-v1` §4 literal tag-class matching)**: after trimming
  surrounding whitespace and matching the `privacy:` or `sensitivity:` prefix
  case-insensitively, the `<class>` after the colon is matched literally
  without case-folding or inner trimming (case variants, space after colon,
  and empty classes map to `unknown`); privacy and sensitivity fields retain
  trimmed case-insensitive normalization, the strictest class wins, and a
  `public`/`shared` tie resolves to `shared` (`x-sensitivity:` does not
  qualify).
- **N46 (`catalog-v1` §4, `catalog-store-v1` §5)**: whitespace-only
  `privacy` maps to `unknown`, and `note-meta` sidecars require a valid
  non-empty, non-whitespace `privacy` (missing, null, empty, or
  whitespace-only values fail the build with `invalid_note_sidecar`; absent,
  null, or empty `ObjectRecord.privacy` stays `public` per C1).
- **N47 (`catalog-store-v1` §5)**: `note-meta` sidecars require canonical
  empty `tenant == ""`; missing or non-empty `tenant` fails the build with
  `invalid_note_sidecar`.
- **C1 / C5 / N50 (`admit-everywhere-v1` §1)**: `MEMFW_CATALOG_ADMIT_QMD` is
  strict: only exact `"1"` enables it; unset, `"0"`, `""`, and
  whitespace-only values stay off, and any other value raises `ValueError` in
  both projection and QMD provider.
- **K1 (`catalog-v1` §4 FTS `sensitivity`, `READ_PATH_VERSION` 2 → 3;
  `grok/fts-sensitivity` @ `f08c2e3d`)**: FTS read-path
  (`read_path.metadata_level` / `readonly.metadata_privacy`) classifies
  `sensitivity` fields (trimmed, case-insensitive) and `sensitivity:` tags
  (case-insensitive prefix, literal class after colon) per `catalog-v1` §4,
  resolving `public`/`shared` ties to `shared`; `privacy: fleet` also maps to
  `shared` on FTS / privacy read paths (admitted under `{public, shared}`,
  rejected under `{public}`, without adding `fleet` to `PRIVACY_LEVELS`).
  Top-level `sensitivity` fields that are empty, whitespace-only, YAML null,
  or `"none"` / `"null"` (trimmed, case-insensitive) are treated as absent per
  `catalog-v1` §4 "Empty sensitivity field" (tag classes remain literal). OKF
  concept exports fold stored `privacy` through `field_level()` before checking
  whether it is public-like, so non-canonical public spellings (`"PUBLIC"`,
  `" Public "`) or unset privacy are upgraded to `memfw.privacy = "shared"`
  when top-level `sensitivity` is `shared`/`fleet` (preserving stricter
  explicit privacy); Dream conflict open questions likewise map `shared` /
  `fleet` top-level `sensitivity` fields to `memfw.privacy = "shared"` when
  privacy is public or unset. `READ_PATH_VERSION` and
  `readonly.REQUIRED_READ_PATH_VERSION` advance from `2` to `3` and stay at `3`
  (`INDEX_SCHEMA_VERSION` stays `2`), while three-tier reference readers keep
  `shared`/`fleet` sensitivity fail-closed (`unknown`).
- **M9 signer precondition**: `write-gate-wiring-v1` v1.2 enforces
  unreachable signer private-key isolation (rejecting symlinked trust roots
  with `ValueError`) and adds opt-in key isolation auditing.
- **`admit-everywhere-v1` §6 baseline & 0.7.0 test alignment**: recorded
  `admit-everywhere-v1` §6 Baseline amendment 1 (the 3 post-`5ba8117a` merge
  definitions in `admit-everywhere-v1-baseline.txt`), aligned legacy
  developer tests (`gemini2/070-align-devtests` @ `572b8b42`), and aligned
  acceptance suites (`accept070/r2-cases` @ `26436632`).

### Fixed

- **C2 / N18 (`typeless-ingest-v1` §4.2)**: `audio_context` JSON-string
  unwrapping now decodes recursively layer by layer up to a 64-decode-layer
  cap and an interpreter-independent 512-bracket nesting cap across Python
  3.11 and 3.14; objects containing `_encrypted`/`encrypted: true`, `_key`,
  or `_data` are dropped as encrypted envelopes at every layer, and deeper
  payloads fail closed with `audio_context_too_deep`.
- **C3 / W1 (`memory-write-v1` §2.2)**: `coerce_write_request` rejects
  explicit `tenant: null` with `WriteValidationError` (absent `tenant`
  still defaults to `""`), rejects reserved `extra` keys (N36), and enforces
  timezone-aware `datetime` for `created_at` (N39).
- **C4 / N09 (`write-gate-wiring-v1` §4.5)**: `MEMFW_ACTOR` /
  `FLEET_MEMORY_ACTOR` set to any value other than `"human"` (including `""`)
  fails closed with `request_identity_override` (CLI exit 2).
- **K2 (`catalog-v1` §4 QMD resolve `sensitivity` & `shared` privacy)**:
  `joined_record` preserves raw tags in `admission_tags` (empty list on
  unjoined records; stripped in `filter_resolved` so public `tags` keep
  removing `sensitivity:*`) and preserves `shared`/`fleet` privacy fields
  without collapsing them to `none`, ensuring build and resolve agree on
  `sensitivity:public`, `sensitivity:shared`, `sensitivity:private`, and
  empty `sensitivity:`. Follow-up `grok/resolve-sensitivity` @ `e0459d23`
  aligns top-level empty, whitespace-only, `none`, and `null` `sensitivity`
  handling while keeping reference-reader `sensitivity:` tags fail-closed
  (`unknown` for non-literal, empty, `none`, or `null`).
- **C1 / C4 catalog alignment & validation fixes**: resolve stage treats
  absent/null/empty `ObjectRecord.privacy` as `public` while keeping legacy
  `privacy_class=None` as `unknown` (`filtered_privacy`), FTS admission
  delegates `privacy:`/`sensitivity:` tags to the contract, non-object
  candidate sidecar evidence fails with `invalid_candidate_evidence`,
  tenants on `compat`/`strict`/`resolve` profiles fail closed with
  `ValueError`, blank lifecycle/join values emit fixed reason codes, and
  C1/C4 catalog unit tests align with the contract fixtures.

### Upgrade notes

- **No FTS index rebuild for `READ_PATH_VERSION` 2 → 3**:
  `INDEX_SCHEMA_VERSION` stays `2`, and `READ_PATH_VERSION` is a code
  constant in `read_path.py` that is not written into FTS index databases.
  Existing FTS indexes are not marked `index_stale` and do not require
  `memfw index rebuild`.
- **Standalone read-only HTTP service deployment**: `readonly.py` bumps
  `REQUIRED_READ_PATH_VERSION` from `2` to `3`, so standalone read-only
  HTTP service deployments must deploy `memfw_readonly_service.py`,
  `readonly.py`, and `read_path.py` together from the same revision. Loading
  an older `read_path.py` (`< 3` or missing `READ_PATH_VERSION`) fails closed
  at startup with `ImportError` (`older than the 3`).
  (`scripts/memfw_readonly_service.py` retains `REQUIRED_READ_PATH_VERSION = 2`,
  so version `3` passes its check.)

Test results are in `docs/testing/0.7.0.md`.

## [0.6.0] — 2026-12-01

Released: the candidate on `release/0.6.0-r3` at `b7f1ee5f`, after four review
rounds (Codex round 4: MERGE), was merged; the `v0.6.0` tag points at
`ced29f6f` on `main`, tag date 2026-12-01. The package version is `0.6.0`
(`pyproject.toml`, `memfw.__version__`, and the `memfw` and `memfw-notes`
MCP `serverInfo` versions). The vault format is unchanged, and the
candidate text below is kept as written.

Default `memory_search` mode is still `hybrid`. It does not call the recall
kernel. `Runtime.build_recall_kernel()` builds the kernel, and
`RecallKernel.search` calls only the providers named by the boundary.

### Added

- Bounded recall kernel, as above.
- Unified `RecallProvider` adapters on that kernel: built-in FTS5 and the
  conversation store, plus QMD memory, QMD notes, bm25s, and Qdrant when
  configured. An adapter stays off until it is listed.
- Unified note chunking. One chunker feeds the QMD, bm25s, and Qdrant inputs.
- Conversations v3: generic ingest, sessions, memory and note links, a bounded
  worker scan, resumable backfill, and pure-Chinese query terms.
- Dream v0: retrieval-experience candidates, MinHash and LSH dedup, and
  conflict candidates.
- Shared fallback switch for recall and conversations.
- Qdrant recall from `gemini/qdrant` (`bc7ed773`): embedder fingerprint check,
  the in-flight unavailable reason, and the sparse-hybrid query path.
- Searchable memory: change events stay out of default recall. Callers opt in
  with `scope=events`, `scope=all`, or `intent=progress`. The events channel
  is its own scope row (`source=events`). That row's `hit_count` counts only
  the events round and is not added to memory, notes, or conversation rows.
  The row is absent when events are off, which is the default. Private
  events stay withheld even after opt-in (see Changed).
- Remote recall adapter `memfw-adapter-remote` 0.1.0 from `gemini/remote`
  (`230b1ac8`). The merge adds the package, the contract, and the tests.
  memfw does not import it. It stays off until configured. The CI wheel list
  does not build it.

### Changed

- FTS5: a valid MATCH expression now runs as written. The MATCH string, the
  hits, and their order match native SQLite. Only a query that SQLite rejects
  is cleaned and retried, once. A query runs at most two statements.
  `^term`, `^ term`, `+` phrase joins, and `NEAR(a b)` without a distance keep
  their native meaning. Results change for queries that used to be cleaned
  into plain terms, usually to fewer hits:
  - `^river + sketch` is a column-start phrase. It only matches documents
    that begin with "river sketch".
  - `x^2` and `alpha^beta` are valid FTS5, so `^` keeps its native meaning.
    They may return 0 hits.
  - `NEAR(north star)` now returns hits. It used to return none.
  To get a plain-term search, remove the FTS5 operators (`^`, `+`, `NEAR`)
  from the query, for example `river sketch`.
- FTS5 with the `simple` tokenizer: a query the tokenizer echoes back runs
  as written. The CJK fallback (unicode61 plus jieba) first runs AND, then OR,
  with the development-line term list. It switches to the filtered term list
  only when SQLite rejects the query.
- FTS5 term cap: when a query has more than 16 terms, terms made only of
  symbols (no letter, digit, underscore, or combining mark, such as `#` or
  `...`) are dropped first, then the rest is cut to 16. A run of `#` no longer
  pushes later Chinese terms out. Queries within the cap, or over it with no
  symbol-only terms, build the same MATCH string as before.
- `memfw recall` (two_stage) now prints a top-level `scopes` list. Each
  provider gets one row with `source`, `status`, `reason`, `candidate_count`, and
  `hit_count`. When events are on, one more row has `source: events`,
  which counts only the events round.
- Change events are withheld by default. With no clearance (the CLI
  default), `memfw search --scope events` or `--scope all`,
  `--include-change-events`, `--intent progress`, `memfw recall` with the
  default `compat_fts` policy, and MCP `memory_search` all withhold
  `local-private` and `sensitivity:private` change events, the same as
  `recall --policy strict`. If the event file or the meta index cannot be
  read, events are withheld too. Opt-in brings back public events only.
- Conversations v3: `conversations search` returns only the seven frozen
  contract fields per hit, plus `archived` with `with_archive_state`.
  `session_card` is no longer returned by default. To keep it, opt in:
  Python `with_session_card=True`, CLI `--with-session-card`, or MCP
  `conversations_search` with `with_session_card: true`. Both MCP handlers
  take the flag: the regular one and the Fleet-compatible
  `conversations_search` / `conversation_search`.
- MCP `with_session_card` must be a boolean. Any other value returns an
  `isError` result with `with_session_card must be a boolean`. Under
  two_stage, a non-boolean value used to be ignored. It is now an error too.
- The start that `conversations get --around` needs is the hit's own
  `offset`. The card's `session_card.suggested_start` held the same value.
  Callers that read `suggested_start` can read `offset` instead, or opt in
  to the card.
- `conversations get` fills a withheld turn's text with the fixed marker
  `[withheld: secret-shaped content]`. It used to be an empty string.
  `withheld=true` is unchanged. Keep checking the flag, not the text.
- Remote recall: a 400 from the remote returns the `bad_request` reason code.

### Fixed

- FTS5: three more SQLite rejections are now cleaned and retried instead of
  marking the provider unavailable: `expected integer` (a NEAR distance that
  is not an integer), `parser stack overflow`, and `queries are not
  supported` (tables with `detail=none` or `detail=column`).
- FTS5: a query with a lone surrogate character is cleaned and retried. It
  no longer crashes.
- Two_stage recall: the notes provider's scope row `hit_count` now counts the
  note chunks it returns in `payload["notes"]`. It was always 0. The count is
  taken after clearance and tenant filters, so it counts only what is
  returned. A provider that returns both memories and notes adds the two.
  Output is unchanged when notes are not configured.
- Remote recall: before building candidates, the adapter drops any row whose
  `uri`, `file`, or `path` points into a blocked collection (`fleet-memory`,
  `fleet-memory-legacy`). This covers the collection name used as a scheme,
  such as `fleet-memory://a.md`, `qmd://fleet-memory://a.md`, and
  `file:///fleet-memory/a.md`. Up to three rounds of percent-decoding are
  applied first.
- FTS5: one FTS query runs at most two MATCH statements, on its error paths
  too. The AND round, the OR round, and the compat retry share that one
  budget. When the budget is spent, the provider returns what it already
  has, or `unavailable` if it has nothing.
- `eval/stepG_runner.py` no longer rewrites `NO_PROXY` / `no_proxy` on
  import. It sets them only when it sends a request.

### Known limitations

- Remote recall: a full URL in `file` or `path` (such as
  `https://example.test/fleet-memory/a.md`) is not filtered as a blocked
  collection. The same value in `uri` is dropped.
- Plain (not two_stage) `memfw search` prints no `scopes`. Only two_stage
  recall has scope rows.
- `contracts/mcp-fleet-compat-v1.md` still describes `recall.query` as a
  path-shaped argument. The product accepts queries with `/`, `..`, and `\`
  for Fleet parity. The contract text and the behavior differ.
- Importing `eval/stepG_pipeline.py` still writes loopback addresses into
  `NO_PROXY` / `no_proxy` in the process environment.
- The last privacy filter runs after paging. A page can hold fewer items than
  `limit`.
- Items dropped by the privacy filter on the compat path are not counted in
  `recall_metrics.dropped.privacy`. That count can read 0.
- The Fleet-compatible probe re-checks clearance on its own. With a wider
  clearance, there is a code path that can return events the base result had
  withheld. Only the default, no-clearance case is verified.
- `scope=events` still returns `payload["notes"]`, and the events row total
  includes the notes provider. Pending a contract ruling.

Test results are in `docs/testing/0.6.0.md`.

## [0.5.1] — 2026-11-22

On `main` as `6a70e62d` (#122). Not tagged. The heading date is that commit's
date, not a release date.

### Added

- Conversation search hits carry a session card: summary, tags, and
  `suggested_start`. `suggested_start` is the store offset of the hit, or
  null when the result has no turn hit. `intent` and `outcome` are copied
  from stored tags when those strings are non-empty.
- Handoff packs always include the continuation keys `goal`, `decisions`,
  `open_questions`, `constraints`, `files`, `next_step`, and `evidence_refs`.
  Search, get, and handoff responses also name `redaction_policy` and
  `omitted_fields` (names only).
- `memfw conversations get --around` reads a window around a store offset
  (the number after `@` in a turn ref, and `session_card.suggested_start`),
  not a turn index.

The notes below were already on `main` and had no version heading. They are
not part of 0.6.0. Redaction gap fixes are #118. `conversations reredact` is
#119. The rest landed with #122.

### Fixed

- Handoff fitting reserved every `omitted_fields` name while measuring, so a
  pack that already fit after the model-field copies were dropped could lose
  one more `recent_turns` entry. The real list is written after the cut, and
  those turns are put back from newest to oldest while the rendered pack stays
  within `max_bytes`. The copies are still removed before any turn.
- Withheld conversation turns keep the row and set `withheld` true, but
  `text` is an empty string. It is not a `[withheld: ...]` marker. Readers
  must use the `withheld` flag and must not expect a marker string in `text`.
- `memfw conversations get --around` takes a store offset (the number after
  `@` in a turn ref, and `session_card.suggested_start`), not a turn index.
  Offsets are not contiguous. The command finds that turn, then returns it
  plus `--radius` turns on each side in session order. The reply names the
  center turn's `center_offset` and its 0-based `center_index`. An offset
  that is not in the session exits 2 instead of an empty window. `--start`
  and `--end` stay turn indexes and are ignored when `--around` is set.
- Redaction (`memfw.history.redact`): an IPv4 address inside a host name
  (`git.<ip>.sslip.io`) or at the end of a sentence is now masked; the dash
  and hex IP forms of `sslip.io` / `nip.io` / `xip.io` (any case), the tailnet
  label of `*.ts.net` names (also dash-encoded in project directories) and
  phone numbers (`[REDACTED:phone]`: Chinese mobiles, `+`-prefixed
  international numbers with a valid country code; see docs/history.md for
  the rules and the false-positive guards; glued letters, extensions,
  space runs and slashes are handled) are new, and leading-zero octets
  (`192.0.2.007`) count as addresses. Masking repeats until the text is
  stable, so redaction stays idempotent; hitting the pass limit is counted
  (`PASS_LIMIT_HITS`) and logged without text. Host names stay visible;
  `redact(..., redact_hostnames=True, hostnames=[...])` is an opt-in hook,
  default off.
- History search results and session lists apply the full redaction to the
  transcript path (was user names only) and redact stored snippets again on
  read; the handoff tool map and dream distillation check for secrets before
  redacting (a secret-shaped value is dropped, not kept masked).

### Added

- Conversations `search`, `get` and `handoff` responses add `redaction_policy`
  (a fixed short sentence) and `omitted_fields` (the names of fields this
  response emptied or truncated, never the values). This is a contract
  change, not a silent extra key.
- `memfw conversations reredact`: re-redacts text already at rest in the
  conversation store under the current rules. Dry run by default (read-only,
  counts only: rows and columns that would change, new `[REDACTED:kind]`
  masks, newly withheld turns); `--apply` takes the store's writer lock and the
  worker's run lock without waiting (exit 3 when either is held), writes a
  verified `0600` backup with the SQLite online backup API, rewrites changed
  rows in batches (one `BEGIN IMMEDIATE` transaction each, guarded UPDATEs,
  `skipped_concurrent` counted) with `secure_delete` on, then re-scans the
  rewritten rows (must find nothing) and runs `integrity_check` (plus
  `wal_checkpoint(TRUNCATE)` in WAL mode); `--vacuum` also rewrites free pages;
  `--worker-state` covers the worker's summaries and episodes; `--json` prints
  a machine-readable summary. Exit codes: 0 ok, 2 refused before writing, 3
  locked, 4 verification failed, 5 failed after the backup (counts so far and
  the backup path reported). Keys (`session_id`,
  `offset`, `locator`) are never rewritten, the row digest is recomputed, so a
  later ingest neither duplicates turns nor re-processes sessions. See
  docs/history.md.
- The conversation store has a writer lock (`<store>.lock`): an ingest waits up
  to 60 seconds for it, then fails that agent's ingest for the round (no data
  lost; the next round catches up). While `reredact --apply` runs, one ingest
  cycle can take about 13 minutes to give up: stop the ingest/worker cycle, or
  deploy the locked ingest, before running it.

### Upgrade notes

- Text stored before this release was redacted under the old rules. Every
  output is redacted again on the way out, but the stored rows still hold the
  old values. **The conversation store is the data, not a cache**: do not
  delete it (many raw transcripts no longer exist to ingest again). Instead,
  stop the ingest and worker jobs, run `memfw conversations reredact` (dry
  run), then `memfw conversations reredact --apply --worker-state --vacuum`,
  check the result, and delete the `*.bak-reredact-*` backup once satisfied
  (it still holds the old values).
- The history index (`<vault>/.memfw-history.sqlite`) is separate derived data
  rebuilt from the transcripts on disk: if that file exists, delete
  `<vault>/.memfw-history.sqlite*` and run `memfw history index`; if it does
  not exist there is nothing to do. Derived files already written to the vault
  (distilled memories, candidates, skill drafts) are not rewritten; review
  them with a scan if needed.

## [0.5.0] — 2026-11-20

The fourth numbered release: the contracts and the first packages for the
Stage pipeline and the LLM Wiki (generator and gate), a Tailscale host
inventory ingestor, a Qdrant sync that survives a slow embedder, and one
trust signal, `retrieval_health`, on every search and context reply. Two
changes reach memfw itself: `memfw.ports` (ports 0.4.0, additive) and the
`retrieval_health` key on three MCP replies (additive; results, order and
scores unchanged). Every new package is a separate wheel that memfw never
imports and that is off until an operator installs and runs it. `PORTS_API_VERSION` is 0.4.0 (thirteen ports;
`EntailmentChecker` is new); `memfw-http/2` and `memfw-http/3`, the MCP tools,
the vault format, the event log and the index schemas are unchanged. The
entries after the upgrade notes give the details.

### Summary

- **Ports 0.4.0: LLM Wiki contracts (W1-1).** `Citation.ref` (`mem:`, `kh:`,
  `att:`, `wiki:`), the `memfw-wiki-page/1` and `memfw-wiki-job/1` formats,
  the `EntailmentChecker` port and the `check_wiki_page` /
  `check_entailment_checker` contract checks (#113).
- **Stage pipeline (P1).** `memfw-pipeline` 0.1.0, the Stage contract and
  runner (locking, atomic publish, shrink guard, freshness, status, unit
  templates); only an example stage ships (#111).
- **Wiki page generator (W1-4).** `memfw-adapter-wikigen` 0.1.0, a `Deriver`
  that turns one wiki job into one cited page candidate (#114).
- **Wiki gate (W1-2).** `memfw-wiki-gate` 0.1.0, the deterministic evidence
  checks a generated page passes before anyone sees it (#115).
- **Tailnet host inventory.** `memfw-adapter-tailnet` 0.1.0, an `Ingestor` of
  identity-only `host-fact` candidates (#112).
- **Qdrant slow-embedder fixes.** `memfw-adapter-qdrant` 0.1.3: configurable
  embedding timeout and batch size, incremental sync that resumes, a lock per
  vault and collection (#110).
- **Retrieval health.** `retrieval_health` (`retrieval-health/1`, 29 fixed
  reason codes, `docs/retrieval-health-codes.json`) on `memory_search`,
  `memory_context` v=2 and `conversations_search`; lazy `memfw` /
  `memfw.retrieval` re-exports; clearer MCP tool descriptions; a test guard
  against touching the real memfw state directories (#116).
- **Package versions.** memfw 0.5.0; `memfw-ports` and `memfw-recall` 0.4.0;
  every adapter gets a patch release for its `memfw-ports==0.4.0` pin.

### Upgrade notes (0.4.0 → 0.5.0)

- **No memfw migration.** The vault format (`schema_version: 1`), the event
  log, the FTS5 and notes indexes, `READ_PATH_VERSION` (2), the projections,
  the set of MCP tools and resources and both HTTP contracts are unchanged,
  so nothing needs a rebuild and a 0.4.0 host can keep reading a vault
  written by 0.5.0. The third-party runtime dependencies in `uv.lock` are
  identical to 0.4.0. MCP `serverInfo.version` (`memfw`, `memfw-notes`) reads
  `0.5.0`.
- **MCP output shape: one added key.** `memory_search` (every mode, also the
  `Runtime.search` payload), `memory_context` v=2 and `conversations_search`
  (default and `two_stage`) gain a top-level `retrieval_health` object; with
  no degradation it is the only difference from 0.4.0. `memory_search`
  `two_stage` adds `degraded_sources` when a provider answered degraded.
  `conversations_search` `two_stage` counts `retrieval_health` toward
  `max_bytes`, so near the cap one session or turn window fewer may fit
  (`truncated` / `next_offset` as usual). `memory_context` v1, its
  `unchanged: true` reply, the `memfw://context/<slot>` resources and every
  HTTP answer (`memfw-http/2`, `memfw-http/3` including `POST /context`) are
  byte-identical. Some `tools/list` descriptions are reworded and a few input
  properties gain a `description` (types, defaults and required fields
  unchanged). A strict client that rejects unknown keys must allow
  `retrieval_health` and `degraded_sources`.
- **Imports.** `memfw` and `memfw.retrieval` re-export lazily; `from memfw
  import RelatedIndex` and `from memfw.retrieval import VaultRetriever` still
  work (`VaultRetriever` now lives in `memfw.retrieval.vault`).
- **Ports 0.4.0 is additive, with two visible edges.** A `Citation` built the
  old way constructs, compares and prints as before, but
  `dataclasses.asdict(citation)` now has `ref` and `ref_kind` keys (`None`),
  and `check_view_citations` refuses a citation that names no memory or
  carries a non-`mem:` ref before calling `exists`.
- **Adapter wheels pin `memfw-ports==0.4.0`.** Every adapter, `memfw-recall`
  and the new packages require the 0.4.0 `memfw-ports` wheel; an adapter venv
  with `memfw-ports` 0.3.0 cannot take the new adapter wheels (pip refuses the
  mix) and an old adapter wheel cannot take ports 0.4.0. Upgrade an adapter
  venv as one set (`memfw-ports`, then the adapters), separately from the
  memfw install it serves; memfw itself still ships `memfw.ports` in-tree and
  does not need the `memfw-ports` wheel.
- **New adapter versions.** `memfw-adapter-deepseek` 0.1.2, `-bm25s` 0.1.2,
  `-qdrant` 0.1.3, `-qmd` 0.1.2, `-pageindex` 0.1.2, `-ocr` 0.1.2,
  `-langextract` 0.1.1, `-lightrag` 0.1.1, `-graphrag` 0.1.1. Apart from
  Qdrant, only the version and the `memfw-ports` pin change (the version also
  appears in user agents, MCP `clientInfo` and producer metadata). A Qdrant
  wheel built from `main` between #110 and this release reports `0.1.2` but
  carries the 0.1.3 code; reinstall 0.1.3 so the version tells the two apart.
- **Qdrant 0.1.3 operator changes.** Defaults (30 s timeout, batch 16) and
  the collection fingerprint are unchanged, so no re-embed. `sync` now
  upserts after every batch, exits 1 when it stopped incomplete (it resumes
  on the next run) and 3 when another run holds the per-vault lock; a timer
  or wrapper that treated any non-zero exit as fatal should accept 1.
  `--max-seconds`, `--embedding-timeout` and `--embedding-batch-size`
  (or `MEMFW_EMBEDDING_TIMEOUT` / `MEMFW_EMBEDDING_BATCH_SIZE`) are new; an
  out-of-range value is an error (CLI exit 2) instead of being clamped.
- **New packages are opt-in.** `memfw-pipeline`, `memfw-wiki-gate`,
  `memfw-adapter-tailnet` and `memfw-adapter-wikigen` are separate wheels; installing memfw 0.5.0 installs and enables none of them.

### Known limitations

- Nothing in memfw consumes the wiki contracts yet: there is no wiki store,
  intake stage or MCP surface, and memfw has no `EntailmentChecker`
  implementation. A wikigen page is a candidate only, and the wiki gate is a
  library: no worker or intake stage calls it yet.
- `retrieval_health` is not yet on the HTTP `POST /context` answer or the
  `memfw://context/<slot>` resources; a client that has only the JSON of a
  `two_stage` reply infers whether an embedder is configured.
- `memfw-pipeline` ships only an example stage; the admitted view, metadata
  index, FTS / bm25s / Qdrant indexes and projections are not yet ported to
  it.
- The tailnet adapter reads machine identity only; it decides nothing about
  where data is sent, and its allowlist report needs an operator-written
  allowlist.
- The 0.4.0 recall limitations remain
  ([`docs/ports-and-recall.md`](docs/ports-and-recall.md) §4.1c-bis).

### Changed — release package versions

- memfw 0.5.0 (`pyproject.toml`, `memfw.__version__`, both MCP `serverInfo`
  blocks, `uv.lock`). Adapter patch releases as listed in the upgrade notes;
  `memfw-ports`, `memfw-recall` (0.4.0), `memfw-pipeline`, `memfw-wiki-gate`,
  `memfw-adapter-tailnet` and `memfw-adapter-wikigen` (0.1.0) keep the
  versions they were merged with. README (both languages): release badge and
  status, port and adapter counts, the 0.4.0 → 0.5.0 upgrade notes, the
  pipeline runner, the wiki gate, `retrieval_health`, the tailnet and wikigen
  adapters and the wiki contracts;
  COMPONENTS and the adapter docs: the `memfw-ports` 0.4.0 pins.

### Added

- `retrieval_health` (`retrieval-health/1`, `memfw.retrieval.health`): one top-level
  summary `{schema, mode, confidence, reasons, score_kind, note}` on `memory_search` (every
  mode), `memory_context` v=2 and `conversations_search` (default and `two_stage`), derived
  only from signals the output already carries (`degraded`, `errors`, `recall`,
  `recall_metrics.dropped`, slot `degraded` codes). Results, order and scores are unchanged;
  with no degradation the new key is the only difference. Fixed reason codes are listed in
  [`docs/retrieval-health.md`](docs/retrieval-health.md) (zh-CN alongside); the pure
  functions are reusable by clients. Each code has an `affects_mode` class (`yes`, `no`,
  `fallback`, `empty`); informational codes (`keyword_only`, `adapters_shadow`, `withheld:*`)
  never lower mode or confidence, and the cause code carries the degradation (no embedder:
  `semantic_unavailable`, degraded/medium), as in fleet-memory. An empty answer carries
  exactly one of `all_sources_failed`, `page_empty`, `empty_degraded` (a degraded or
  fallback path: no result is not proof of absence), `withheld_only`, `no_match`. memfw's
  table is the canonical one (fleet-memory's client codes included): `export_codes()` and the
  committed `docs/retrieval-health-codes.json` carry it as data. No port contract changed
  (`PORT_VERSIONS` unchanged).
- `memory_search` `two_stage`: `degraded_sources` (sorted provider names, only when
  non-empty) says which providers answered with a degraded page; `retrieval_health` reads it
  as `source_fallback:<name>`. A reply degraded only by a failed access event stays
  `full`/`high` with `access_not_recorded`.
- `conversations_search` `two_stage`: `retrieval_health` counts toward `max_bytes` (its
  "with sessions" form is reserved before sessions are packed), so near the cap one fewer
  session or turn window may fit than in 0.4.0; `truncated`/`next_offset` say so as usual.
- The `memfw` root and `memfw.retrieval` re-export lazily (`__getattr__`): importing
  `memfw.retrieval.health` loads no other memfw module; `from memfw import RelatedIndex` and
  `from memfw.retrieval import VaultRetriever` work as before (the latter now lives in
  `memfw.retrieval.vault`).
  MCP tool descriptions now say `conversations_get` `start`/`end` are turn indexes (not the
  search `ref`/`offset` position key), when `conversations_search` `query` may be empty, and
  that hybrid/two_stage `score` is a fused rank, not relevance.
- Test-suite guard (`tests/conftest.py`): an audit hook fails any test that opens, connects
  to, lists, links, touches or removes a path under the real `~/.local/share/memfw` or
  `~/.local/share/fleet-memory` (absolute and symlink-resolved forms); isolate `HOME` or
  pass a tmp path instead.
- `memfw-wiki-gate` 0.1.0 (`packages/memfw-wiki-gate`, wheel `memfw_wiki_gate`), LLM Wiki
  W1-2: deterministic checks of a generated `memfw-wiki-page/1` page against its
  `memfw-wiki-job/1` job and, at intake, an admitted-view reader (`SourceResolver`). Per
  claim: citation resolution (no page, `file:`/URL/bare pointer, conversation, generated or
  looped source), lifecycle (G6: non-current sources only in `timeline`, as `superseded`
  claims citing the replacement), the conflict rule, causal label and wording (G5, zh + en
  lexicon; unhedged causal and certainty wording refused), token consistency (numbers,
  times, dates, versions, ids, paths, quotes, names; CJK numerals equal Arabic digits) and,
  the caller's own NLI scores (`nli_scores` by cid, `nli_model`; the generator's
  `checks.nli` and `build.nli_model` are never trusted). Claims with any `Cf` character or a
  Latin/Cyrillic/Greek mixed word are dropped; lexicon matching ignores `Cf`/`Mn`/`Me`
  characters, whitespace and traditional forms; every Unicode digit reads as ASCII; units,
  signs and path/quote boundaries are compared. Per-claim verdicts with fixed reason codes,
  a page verdict (`publish` / `needs_attention` / `retry` / `reject`), counts, privacy = the
  strictest of *all* job sources (the page lists them all; rule shared with the W1-4
  generator; a stricter `previous_page` is refused) and the surviving claims as a `WikiPage`
  that passes `check_wiki_page`; open questions regenerated from the job; reports never hold
  page or source text, and sentence hashes only as a caller-keyed HMAC. The v2 design's
  write-gate attacks R1–R5, the v3 rules and the review rounds' evasions are 114 synthetic
  fixtures with 0 false accepts. Standard library only plus `memfw-ports` 0.4.0; built and smoke-tested in the
  standalone-wheel CI job. It pins `memfw-ports` to the ports API version (new ports-API pin
  table in `docs/ports-and-recall.md`), not to a port contract. See `docs/wiki-gate.md`.

- `memfw-pipeline` 0.1.0 (`packages/memfw-pipeline`, wheel `memfw_pipeline`), the v0.5.0 P1
  Stage contract and runner. A stage implements `freshness`, `inputs_digest`, `build`,
  `verify`, `publish` and optional idempotent `post_publish` steps; the runner gives every
  stage the same single-writer lock beside the target (`.<target>.lock`, `O_NOFOLLOW`, retried
  for `lock_wait_seconds`, then exit 75), `running` / `publishing` status that
  carries the last good counts, build into a directory beside the target, fsync, atomic
  exchange of real directories (`renameat2(RENAME_EXCHANGE)` / `renamex_np(RENAME_SWAP)`, else
  two renames with rollback), a record inside every published artifact
  (`.memfw-pipeline.json`: inputs digest, counts, extra fields) that decides whether a rebuild
  is needed, so a run killed after the swap cannot make a later run skip one, crash-leftover
  cleanup (refuses an ambiguous `.old-*` restore), shrink guard (empty or under half of the
  baseline, the artifact record first: exit 5 unless `--allow-shrink`), freshness (source
  revision, lag, `stale`; revisions that look like an address or host name are refused) and a
  status file with counts, fixed reason codes and stage-declared extra fields (each re-checked
  against its own recorded format) only. `memfw-pipeline
  run|plan|status|unit`; `unit` prints hardened systemd (service + timer) or launchd
  templates for review (with a non-root `user`, `AmbientCapabilities=`; extra sandboxing such
  as `SystemCallFilter=@system-service` with `SystemCallErrorNumber=EPERM`, `RestrictNamespaces`, `ProtectClock`, containerd and
  podman sockets inaccessible; a root unit needs `trust_paths = true`). Path-trust check, on by
  default when run as root. Standard library only at run time plus `memfw-ports` 0.4.0;
  memfw never imports it. Only an example stage
  ships; the real stages are ported in later phases. CI also lints and type-checks the
  package and builds its wheel in the standalone-wheels job. See `docs/pipeline.md`.

- `memfw-adapter-tailnet` 0.1.0 (`packages/adapters/memfw-adapter-tailnet`): an `Ingestor`
  that turns `tailscale status --json` (an exported file, or one bounded run of the CLI with a
  fixed argv and no shell) into staged `host-fact` candidates, one per machine that is new,
  returned, gone, renamed or changed IPs, OS or tags since the previous run; unchanged
  machines produce nothing, and candidates hold identity fields only, so a retry after a
  crash stages duplicates only. Hashed host ids from the Tailscale node ID; the MagicDNS
  suffix is kept only as a hash; user and login data, keys and endpoints are never read;
  shared-in nodes are left out unless `--include-shared`, provider exit nodes (`Location`)
  always. Candidates default to `privacy: local-private`. A names-free `report.json` counts
  `listed_offline`, `listed_missing`, `listed_ambiguous` and `unknown` against an operator
  allowlist the scan only reads and never matches on the self-reported host name. Off by
  default; memfw never imports it. Built and smoke-tested in the standalone-wheel CI job.
  See `docs/adapter-tailnet.md`.

- **Ports 0.4.0: LLM Wiki contracts (W1-1).** Additive only; nothing in memfw uses them
  yet, and every existing output is unchanged.
  - `Citation` gains optional `ref` / `ref_kind` (`memfw.ports.refs`): `mem:<id>[@v<n>]`,
    `kh:<path>[#<heading>]`, `att:<prx-id>:<n>` or `wiki:<page_key>[#<section>]`, plus
    `Citation.from_ref` and `Citation.to_json`. A citation built the old way constructs,
    validates, compares and prints exactly as before; `dataclasses.asdict` now lists the two
    new fields as `None`. A `DerivedView` citing a non-memory ref fails
    `check_view_citations` (fail closed).
  - `memfw.ports.wiki`: the `memfw-wiki-page/1` format (`WikiPage`, `WikiClaim`,
    `WikiSource`, `WikiBuild`, `parse_wiki_page`) and the `memfw-wiki-job/1` work package
    (`WikiJob`, `parse_wiki_job`, `wiki_job_digest`), with standard-library validation and
    JSON Schemas (`WIKI_PAGE_SCHEMA`, `WIKI_JOB_SCHEMA`; structural rules only, the parsers
    are the reference). Every claim is cited, `inference` only, causal grade at most its
    own sources' and never above `hypothesis`; page privacy is the strictest source level
    and only `public`/`shared`. Refs are canonical (one spelling per source), `mem:wiki-…`
    is reserved for wiki page records, JSON input refuses duplicate keys and deep
    nesting, and the job digest covers every source field and the concept's labels.
  - `check_view_citations` refuses a citation that names no memory or carries a non-`mem:`
    ref before asking `exists`.
  - `EntailmentChecker` port (`memfw.ports.entailment`, port version 1).
  - Contract kit: `check_wiki_page` and `check_entailment_checker` in
    `memfw.ports.testing`; the standalone wheel smoke runs both.
  - `PORTS_API_VERSION`, `memfw-ports` and `memfw-recall` move to `0.4.0`; `memfw-recall`
    and every adapter pin `memfw-ports==0.4.0` (their versions and code were unchanged in
    #113; the release gives each a patch version).

- `memfw-adapter-wikigen` 0.1.0 (`packages/adapters/memfw-adapter-wikigen`, W1-4): a
  `Deriver` (kind `wiki_page`) that turns one `memfw-wiki-job/1` package into one
  `memfw-wiki-page/1` page candidate. The fixed `wiki-v1` prompt forces the page sections
  and per-sentence citations to the job's own refs; a sentence with a ref that is not
  exactly a job ref, or that breaks a section, causal, lifecycle or conflict rule, is
  dropped and counted, never repaired. Only failures that can differ between runs are
  retried with the same seed (backend transport errors `unreachable`, `timeout`,
  `http_502`/`503`/`504`, and malformed JSON `empty_reply`/`not_json`); a reply that is
  JSON but not the page shape is refused at once as `bad_output:<code>`. The `open`
  conflict claims, the source list (all job sources, cited or not), privacy (strictest
  over all job sources) and digests are written by the program, and the page must pass
  `parse_wiki_page` and `check_wiki_page(page, job=job)` or nothing is returned. The job's
  generator block must match the worker (model tag and digest, generator version,
  `prompt_version` = `wiki-v1+<sha8>`, a hash of the instruction text and every
  output-affecting setting, raw values in the report's `prompt_settings`); token budget,
  context-window pre-check, per-call timeout and job deadline. Previous-page sentences
  enter the prompt only when every ref they cite is a current job ref, and a previous page
  stricter than the job's sources is left out. Ships an Ollama
  backend (literal loopback only, proxies ignored, redirects refused, digest from
  `/api/tags`) and a model-free stub; a non-local backend (the backend's own `local` claim,
  operator-trusted) needs `cloud: true` and an all-`public` job, and is sent only the
  concept label, open-question ids and conflict refs, and a previous page only if it is
  `public`. Candidate metadata carries `tenant` and `page_key`, not the concept.
  Unavailable when Ollama is unreachable or the model is missing. Optional `precheck` hook
  (used only when importable). Off by default; standard library only; memfw never imports
  it. Built and smoke-tested in the standalone-wheel CI job. See `docs/adapter-wikigen.md`.

### Fixed

- Qdrant adapter: the embedding timeout and batch size were fixed at 30 s and 16, so on a slow
  CPU-only host no incremental `sync` could ever finish a batch. They are now the options
  `embedding_timeout_seconds` / `embedding_batch_size`, the environment
  `MEMFW_EMBEDDING_TIMEOUT` / `MEMFW_EMBEDDING_BATCH_SIZE` and `sync` flags (defaults and
  fingerprint unchanged). Out-of-range values raise `ValueError`, also in the `EnvEmbedder`
  constructor (it used to clamp a batch size below 1).
- Qdrant adapter `sync`: shortest memories first; upserts after every embedding batch (16 points
  by default instead of 64 per upsert); a failed batch is retried one memory at a time; HTTP 400/413/422
  is `embedding_rejected` (that memory is skipped and does not count as the endpoint being
  down); timeouts, connection errors, 5xx and the other 4xx (`embedding_refused`) stop the run
  after three in a row; reports
  `embedded`, `failed_requests`, `failures`, `remaining`, `rejected`, `stopped`, exits 1 when
  incomplete and resumes on the next run; `--max-seconds`; one run per vault and collection
  (a `flock` outside the vault; a second run exits 3).
- Qdrant adapter search: the query embedding waits at most `min(timeout,
  max(budget.timeout_seconds, 30))`: the default stays 30 s, and a long sync timeout cannot pin
  the provider's worker.

### Docs

- README (both languages): "One ongoing conversation per app", a session-start rule
  built on `conversations_list` / `conversations_handoff`, how each app's `memfw-mcp`
  names itself, and two setup pitfalls (unexpanded `${VAR}` in MCP `env`; editable
  source in an OS-protected folder) (#109).

## [0.4.0] — 2026-11-18

The third numbered release: attachments and their text proxies as a third
source beside memories and notes, a typed-edge knowledge graph, `memfw-http/3`
with `/context` and reviewed `/forget` requests, operator-configured recall and
deriver adapters (all off by default), and the recall wiring that joins them:
the meta-index lifecycle for every provider and `kh:` / attachment-segment
resolvers. The T1–T7 knowledge base ↔ memory tests gate the release. New
behaviour is off by default or additive: with no new flag, setting or
`vault.yaml` key, outputs match 0.3.0 except for the fail-closed privacy fixes
(notes frontmatter split, the embedding locality gate, clearance before access
logging) listed in the upgrade notes below. `PORTS_API_VERSION` is 0.3.0
(twelve ports; `ProjectionStore` and `memfw.ports.proxies` are new); the
`memfw-http/2` contract is unchanged. The entries after this summary give the
details, newest first.

### Summary

- **Attachments (MM1a, MM1b).** A content-addressed blob store outside the
  vault, attachment records and `memfw attach add/list/show/verify`; referenced
  originals, `detach`, `relink`, `purge`, `scan` and `reown`; quota, staging and
  location guards (#75, #79, #80, #82, #96).
- **Attachment proxies and search (MM2a, MM2b).** The `memfw.proxy` v1 import
  format with canonical locators, `memfw attach proxy import`, a
  `proxy_segments` index, `ProxyProvider` and the opt-in MCP tools
  `attachment_search` / `attachment_get` behind `mcp.attachments` (#91, #93).
- **Attachments as evidence (MM3).** `att:` evidence is the `observation`
  class in the write gate (it caps fact and causal grades); `memfw eval causal
  --multimodal` (#95). An OCR proxy adapter, `memfw-adapter-ocr` 0.1.1
  (#86, #107).
- **Knowledge graph (K3, K4).** A typed-edge projection, bounded path patterns,
  `memfw graph rebuild/match` and the `ProjectionStore` port (#77). Projections
  outside the vault record the vault they belong to, and the corroboration
  projection moves out of the vault (#90).
- **Recall adapters, off by default.** `runtime.recall.adapters` loads
  operator-configured `RecallProvider`s: bm25s (#88, #99), Qdrant (#94, #100,
  #101), QMD notes (#89) and PageIndex (#85).
- **Deriver adapters, off by default.** GraphRAG (#97), LightRAG (#92) and
  LangExtract (#84) stage derived candidates for review; none writes the vault.
- **Recall wiring.** The meta-index lifecycle (`valid_until`, `superseded_by`,
  `lifecycle`) filters every provider, `kh:` note sections resolve through
  `NotesSegmentResolver` (#98); `runtime.recall.lifecycle_source`,
  `runtime.recall.notes` and attachment segments on the same resolver hook
  (#105).
- **Privacy hardening.** The notes frontmatter split follows YAML block
  scalars and fails closed when ambiguous; embedders, rerankers and query
  rewriters off this machine receive no private text and no queries unless
  allowed; `hybrid`/`vector` apply the clearance before access logging;
  `memory_remember` suggestions are bounded to the caller (#104).
- **HTTP and forgetting (R5, R6).** `memfw-http/3` beside `memfw-http/2`
  (selected per request), `POST /context`, `POST /forget` requests and
  `memfw forget requests/residue` (#78); a replay after deletion respects the
  caller's clearance (#87).
- **Event log forward compatibility.** A 0.4.x reader keeps and skips an
  unknown event kind marked `details.projection: "none"` (#81).
- **Context and evaluation.** The opt-in `current` context slot (U6, #71) and
  the C4 context pack evaluation `memfw eval context` (#76).
- **Conversations.** Two-stage conversation search with tag filters (M3c,
  #72) and a Qwen Code reader, the 15th (#83).
- **Tests and docs.** The T1–T7 knowledge base ↔ memory integration tests
  (#106), a deterministic usage-retention test (#102), README and COMPONENTS
  updates (#103).

### Upgrade notes

- **Embedding, reranker and rewriter locality gate.** An embedder whose
  endpoint is not a loopback literal (`localhost`, `127.0.0.0/8`, `::1`; never
  resolved through DNS) — an off-host `MEMFW_EMBEDDING_URL`, a `notes` /
  `memfw-notes-mcp` `--endpoint`, `memory-related-build` / `notes related-build
  --embedding-url` — now receives only `public`/`shared` memories and notes and
  no query text, and an off-host notes reranker (`--rerank-endpoint`) or query
  rewriter is skipped. Without the opt-in that means **no semantic search over
  non-public/shared text and degraded results**: `hybrid`/`vector` searches
  answer from FTS (`mode_used: fts`, `degraded: true`, `semantic_query_withheld`
  in `errors`, plus `semantic_partial` when the index holds memories without
  vectors), notes searches report `rerank_withheld` / `rewrite_withheld`, the
  `two_stage` hybrid provider reports itself unavailable, and stored vectors of
  private items are dropped on the next index rebuild (the manifest label
  `embedding_gate: public,shared` forces it). To opt in, accepting that private
  text leaves the machine: `MEMFW_EMBEDDING_ALLOW_REMOTE=1` (wins),
  `vault.yaml` `runtime: {embedding: {allow_remote: true}}` (MCP server, Runtime
  and vault commands) or `--allow-remote` on every command that takes an
  endpoint. A loopback endpoint or an in-process embedder is unchanged. See
  [`docs/ports-and-recall.md`](docs/ports-and-recall.md) §4.1d.
- **Attachments are one-way.** memfw 0.3.0 fails closed on a vault with an
  `attach` event (every command that reads the event log), so **upgrade every
  host that reads the vault before the first `memfw attach add`**; there is no
  downgrade to 0.3.0 after it. A vault that only gained `vault_id` stays
  readable by 0.3.0. See [`docs/attachments.md`](docs/attachments.md)
  (Compatibility).
- **Rebuild the edge and corroboration projections.** Both now live outside
  the vault, keyed by the vault's resolved path
  (`~/.local/share/memfw/edges/<key>.sqlite3`,
  `~/.local/share/memfw/corroboration/<key>.sqlite3`, schema 2), and record the
  vault's identity (path, `vault_id`, first event). After upgrading run
  `memfw graph rebuild` and `memfw corroboration rebuild` on every vault that
  uses them. Until then `graph match` refuses the old file ("rebuild it"),
  corroboration shows `{"degraded": "projection_missing"}`, and a file built
  from another vault at the same path is refused ("projection belongs to
  another vault: rebuild"; MCP `projection_other_vault`). An old vault-root
  `corroboration.sqlite3` is reported as `legacy_file`, ignored and never
  deleted; it counts toward the vault's size until you delete it.
- **Notes indexes re-read every note once.** Notes indexes record the
  frontmatter split they were built with (`index_versions`,
  `frontmatter_split` 2). The first `memfw notes index` (or memory hybrid index
  rebuild) after the upgrade re-reads every note before anything is embedded,
  and `shareable_item` trusts no stored note frontmatter until then. Expect one
  slower run.
- **A broken `vault.yaml` fails recall wiring closed.** A `vault.yaml` that
  exists but cannot be read or parsed now raises `recall adapter: bad_config`
  (MCP `isError: true`) for `memory_search mode=two_stage`, strict
  `memory_context` (MCP and HTTP `/context`) and the open-question queue and
  labels, instead of falling back to defaults. A missing `vault.yaml` still
  means defaults; a malformed key gives `bad_lifecycle_source` or `bad_notes`.
- **Event log forward compatibility.** An unknown event kind is accepted only
  with `details.projection: "none"`; an unmarked one is refused as in 0.3.0.
  A later writer that knows a marked kind must still compact it in the foreign
  format ([`docs/attachments.md`](docs/attachments.md)).
- **Stricter evidence and private locations.** A new `att:` pointer that does
  not resolve is refused (0.3.0 stored it as an opaque string). The
  conversation store, worker state and handoff folders now refuse
  `~/Documents`, `~/Desktop` and synced-folder symlink targets.
- **HTTP.** Without a `MemFW-Contract: memfw-http/3` header every
  `memfw-http/2` answer is byte-identical; the read-only service still deploys
  as script + `readonly.py` + `read_path.py` (`READ_PATH_VERSION` 2).

### Known limitations

The T1–T7 tests found gaps that stay open in 0.4.0 (fixes after the freeze,
except bug fixes): `two_stage` has no built-in notes provider and returns no
attachment segments, there is no note → citing-memories lookup and no broken
`kh:` link checker, short queries skip non-lexical adapters, a bare
`Coordinator` treats unlabeled memories as public, and one total deadline
covers recall and resolve. See
[`docs/ports-and-recall.md`](docs/ports-and-recall.md) §4.1c-bis.

### Tests — knowledge base ↔ memory integration (T1–T7)

- `tests/integration/test_kb_memory_t1_t7.py`: the T1–T7 scenarios that gate
  v0.4.0, on synthetic committed fixtures (`tests/fixtures/kb_memory`: a small
  notes tree, memories citing it, an eval question set, recorded OCR output).
  T1 unified recall over memories, `kh:` note sections and attachment proxy
  segments with R@10; T2 `kh:` evidence both ways and broken links; T3
  referenced PDF/PNG → OCR proxy → locator → original + hash; T4 the evidence
  gate with a note and an attachment; T5 `local-private` leaks = 0 over
  notes, HTTP, OKF and MCP plus the off-host embedder/reranker gate; T6 the
  builtin vs QMD notes overlap report (not a gate); T7 QMD or Qdrant down →
  FTS, flagged degraded. No network (loopback fakes only); no code changes (#106).
- Known limitations the tests work around are recorded in
  [`docs/ports-and-recall.md`](docs/ports-and-recall.md) §4.1c-bis: no built-in
  notes recall provider for `two_stage`, no attachment segments in `two_stage`,
  no note → citing-memories API, no broken `kh:` link checker, short queries
  skip non-lexical adapters, a bare `Coordinator` treats unlabeled memories as
  public (the runtime clearance applies the vault default), and one total
  deadline for recall and resolve (an adapter timeout at or above it can drop
  every hit when its service hangs).

### Fixed — OCR proxy adapter keeps proxies with control characters (`memfw-adapter-ocr` 0.1.1)

- `memfw-adapter-ocr`: segment text from an engine (a real `pdftotext` text
  layer, say) that held a form feed, another C0/C1 control, a bidi override or
  a zero-width mark made MM2a's parser refuse the whole proxy
  (`OcrError("proxy_format")`), so the document got no proxy at all. Such
  characters are now replaced with a space (controls, bidi) or dropped
  (U+200B, U+200E, U+200F, U+061C, U+FEFF) per segment, the same set
  `memfw.ports.proxies.clean_text` refuses; clean text is unchanged. Found by
  the T1–T7 real-data run (2 of 8 text-layer PDFs) (#107).

### Added — runtime recall wiring before v0.4.0 (wiring PR, part B)

- `vault.yaml` `runtime.recall.lifecycle_source` (default unset): the lifecycle
  meta-index path (production keeps it outside the vault, at
  `<base>/status/memory-meta-index.json`). Set, it is the meta-index of every
  MCP `two_stage` resolve (FTS, hybrid and adapter providers), of
  `memory_context` `strict` (MCP and HTTP `/context`), of the open-question
  queue and labels (`memfw.recall.builtin.document_meta`) and of `memfw dream`
  when `--lifecycle-source` is not given. The C4 context evaluation reads a
  private copy of an external `lifecycle_source` (symlinks resolved) and
  fingerprints it like a store. A `vault.yaml` that cannot be read fails
  closed (`bad_config`). Unset: byte-identical to before (harness test
  against the base ref, with and without a clearance, HTTP `/context`
  included).
- `runtime.recall.notes` (`root`, `index`, optional `legacy_privacy`, `tenant`;
  default unset): registers `NotesSegmentResolver` as the `kh:` resolver of
  `two_stage`, so QMD notes and PageIndex `kh:` refs come back as note sections
  under `notes`, apart from memory hits; its clearance is the server's, else
  `public,shared`. A malformed key raises `RecallAdapterError`
  (`bad_lifecycle_source`, `bad_notes`).
- MM2b on the #98 hook: `ProxySegmentResolver(index, tenant=...)` returns
  `SegmentResolution(source="attachments", tenant=<bound tenant>)` and leaves
  another tenant's segment unresolved; `default_resolvers(extra=...)` takes
  extra ref kinds (`attachment_segment`); the `att:` docstrings now describe
  the `attachment_segment` ref kind.

### Fixed — kernel privacy and lifecycle before v0.4.0 (wiring PR, part A)

- Notes frontmatter: a `---` line inside a YAML block scalar (`|`/`>`) no
  longer ends the frontmatter, so a later `privacy: local-private` is read as
  frontmatter, not body (it used to make the note public to `notes_search`,
  the `kh:` resolver and the PageIndex/QMD adapters). A column-0 `---` closes
  the block as before (ordinary notes split byte for byte as before); an
  indented first `---` is resolved with YAML, and an ambiguous close fails
  closed: `local-private`, or `unknown` when any reading was already unknown
  or unparsable (PageIndex trees, which hold only the three levels, store
  `local-private`). Quoted/explicit/merge privacy keys, unparsable readings,
  more than 64 candidates or an oversized block all count as ambiguous
  (bounded time). Notes indexes re-read every note once after the upgrade
  (`index_versions`), so frontmatter stored by the old split is never
  trusted. `memfw-adapter-pageindex` and `memfw-adapter-qmd`
  (both 0.1.1) mirror the rule; parity tests. `split_frontmatter` and
  `note_file_inside_root` are now public (old private names kept as aliases).
- Recall lifecycle join: a boolean `lifecycle_override` (the real meta-index's
  flag) is ignored instead of read as an unparsable lifecycle that the strict
  policy dropped; a string one is ranked as before.
- One lifecycle meta-index reader (`memfw.projection.load_lifecycle`) for
  recall and `memfw dream`, cached on (device, inode, mtime, ctime, size) with
  deeply read-only items; a default
  path that is a directory now counts as unreadable for dream too (fail closed).
- `memory_search` `hybrid`/`vector` (and their internal FTS fallback) apply the
  MCP clearance before `memory_access` and autowarm: a withheld hit is neither
  logged nor warmed (as `two_stage`). No clearance: unchanged.
- Embeddings stay local unless allowed: an embedding endpoint that is not a
  loopback address (`MEMFW_EMBEDDING_URL`, the `notes` commands' and
  `memfw-notes-mcp`'s `--endpoint`, `memory-related-build` / `notes
  related-build --embedding-url`) receives only `public`/`shared` memories and
  notes and no query text; a notes reranker (`--rerank-endpoint`) or query
  rewriter off this machine is skipped (`rerank_withheld`/`rewrite_withheld`),
  and a notes clearance now applies before reranking. `hybrid`/`vector`
  searches then answer from FTS (`degraded`, `semantic_query_withheld`, and
  `semantic_partial` when vectors are missing); stored vectors of private
  items are dropped on the next rebuild. Opt in with
  `MEMFW_EMBEDDING_ALLOW_REMOTE=1`, `runtime.embedding.allow_remote: true`
  (vault commands) or `--allow-remote` (every command that takes an
  endpoint). Loopback endpoints are unchanged. **Upgrade note:** a remote
  embedding endpoint without the opt-in means no semantic search.
- `memory_remember` suggestions are bounded to the caller (tenant, allowed
  sources, privacy clearance); only a suggestion that is shown is warmed and
  access-logged (and only with `record_access` on).
- Docs: `docs/attachments.md` states that a later version which knows a marked
  kind must still compact it in the foreign format (`details` + `event_line`).

### Added — GraphRAG deriver adapter (wave 4, off by default)

- New workspace package `packages/adapters/memfw-adapter-graphrag` (0.1.0,
  `memfw_adapter_graphrag:SPEC`, entry point `memfw.adapters`): GraphRAG 3.3.0
  (MIT) as an offline batch `Deriver` (kinds `graph` and `reports`).
  `stage_input` copies only `public`/`shared` documents of a `memfw projection
  export` generation (manifest class, file hash and the vault's current
  privacy all checked) to `<root>/input/<id>.v<version>.<hash>.txt` (the vault
  file's own bytes); `run_index` runs `graphrag index` as a subprocess only
  when called, over a `settings.yaml` the adapter writes itself (explicit
  literal-loopback model endpoints unless `cloud: true`, CSV tables, fixed
  directories; refused if changed or if `.env` exists), with a minimal
  environment and `DO_NOT_TRACK=1`, only for GraphRAG 3.3.0, killing the
  process group on timeout; `derive` reads the CSV output tables back, keeping
  only rows whose every source (community reports: through their entities,
  relationships, covariates and child communities) is a requested, shareable,
  current memory. Caps `inference` / causal `association`; `candidates(view)`
  yields staging candidates (`causal: none`). Tests never run GraphRAG. Docs:
  `docs/adapter-graphrag.md`. memfw never imports it; default output is
  unchanged.

### Added — LightRAG deriver adapter (wave 4, off by default)

- New workspace package `packages/adapters/memfw-adapter-lightrag` (0.1.0,
  `memfw_adapter_lightrag:SPEC`, entry point `memfw.adapters`): a `Deriver`
  (kinds `graph` and `answer`) over an operator-run `lightrag-server` 1.5.7
  (MIT), literal-loopback HTTP only (proxies ignored, redirects refused), API
  key read from the environment variable the settings name. Before any sync or
  query the server's `/health` must show release 1.5.7 and loopback LLM and
  embedding hosts (unless `cloud: true`). `sync()` deletes stale server copies
  and sends only `public`/`shared` memories as `<id>.v<version>.<hash>.md`; a
  graph row is kept, and an answer (`naive` mode only) accepted, only when
  every source is a requested, still-shareable, current memory. Caps `inference` / causal `association`; `candidates(view)`
  yields staging candidates (`causal: none`). Docs: `docs/adapter-lightrag.md`.
  memfw never imports it; default output is unchanged.

### Added — LangExtract deriver adapter (wave 4, off by default)

- New workspace package `packages/adapters/memfw-adapter-langextract` (0.1.0,
  `memfw_adapter_langextract:SPEC`, entry point `memfw.adapters`): a `Deriver`
  (kind `entities`) over LangExtract 1.7.2 (Apache-2.0, operator-installed,
  checked at runtime). Only `public`/`shared` memories are sent; the view is
  canonical JSON of character-grounded entities and relations, capped at
  `inference` / causal `none`; `candidates(view)` turns rows into staging
  candidates. The model is a memfw `ModelBackend` (bundled loopback-only
  Ollama backend; a non-local one needs `cloud: true`) inside a per-run token
  budget. Contract tests replay output recorded under the pinned release; see
  `docs/adapter-langextract.md`. memfw never imports it; default output is
  unchanged.

### Fixed — Qdrant adapter maps a broken HTTP answer to unreachable (memfw-adapter-qdrant 0.1.2)

- `http.client.HTTPException` (for example `IncompleteRead` on a malformed or
  cut-short chunked body, or a bad status line) is now `unreachable` in
  `QdrantClient.call` (so the coordinator reports the provider degraded) and
  `embedding_unreachable` in `EnvEmbedder.embed`, instead of escaping as an
  unexpected error.

### Fixed — deterministic usage-retention cost test

- `test_a_write_at_the_row_cap_does_not_scan_the_table` no longer times the
  write (a 20 ms wall-clock bound failed on a loaded CI runner). It now counts
  work: both retention `DELETE`s traced from the real write must plan as a
  `SEARCH` on `used` (an index or rowid range, never a `SCAN` of the table),
  nothing may be sorted (`TEMP B-TREE`), and the whole write must stay under
  3 SQLite VM steps per capped row (about 200k today; the old `NOT IN`
  delete took about 1.4M).

### Added — Qwen Code reader; reader coverage notes

- New conversation reader `qwen` (alias `qwen-code`) for the Qwen Code CLI:
  `~/.qwen/projects/<project>/chats/<session>.jsonl`, `chats/archive/` and
  `subagents/<parent>/agent-<id>.jsonl` (labelled `subagent`, session id
  `<parent>:agent-<id>`). An archived session keeps one locator: moving it
  between `chats/` and `chats/archive/` never stores it twice, and the active
  copy wins when both exist. Thoughts are
  dropped, function calls become tool calls, tool results become `tool`
  turns, notification and goal-runtime prompts are `system` turns; a
  `script` / `scheduled_task` session source labels the session `automated`.
  Redaction is the store's, as for every reader. `qwen` edit tools
  (`edit`, `write_file`, `notebook_edit`) are known to the handoff pack. Other readers'
  output and `memfw history agents` entries are unchanged.
- `antigravity`: documented that a root with no `brain/<id>/.system_generated/logs`
  (only `tempmediaStorage`, empty `conversations/`, opaque `implicit/*.pb`)
  correctly yields zero sessions; no parser change.
- README: TRAE SOLO is listed as not readable (its agent database is not
  plain SQLite).

### Fixed — bm25s adapter data_dir checks (memfw-adapter-bm25s 0.1.1)

- A `data_dir` that names the vault in another case on a case-insensitive file
  system (`<parent>/VAULT/idx`) is now refused like one under the vault: each
  existing ancestor is compared with the vault by device and inode
  (`os.path.samefile`), besides the resolved names.
- A relative `data_dir` (or the default under `HOME`) is resolved once when the
  provider is built; `index_dir()` is always that absolute path, so a later
  working-directory change neither moves the index nor escapes the vault check.

### Fixed — Qdrant adapter response cap is deterministic (memfw-adapter-qdrant 0.1.1)

- Embedding and Qdrant responses are read through one bounded reader: a
  `Content-Length` above the 8 MiB cap is refused before reading, otherwise
  the body is read in chunks and refused as soon as the running total passes
  the cap. A cap breach is always `embedding_response_too_large` /
  `response_too_large`, never `embedding_unreachable`; a malformed embedding
  body is `embedding_bad_response`. The test fakes read the request body and
  ignore an early client close, which made the size test fail on Linux CI.

### Added — attachment search: proxy_segments, ProxyProvider, MCP tools (MM2b)

- Active proxies are searchable through their own index (`proxy_segments`,
  same tokenizer and two-character fallback as memory search), stored
  outside the vault (`~/.local/share/memfw/proxy_index/<key>.sqlite3`, 0600)
  and rebuildable from a read-only vault, filtered by tenant and privacy
  (strictest of proxy and attachment), without superseded proxies, inactive
  attachments or attachments past their retention. Memory search, HTTP, OKF
  and projections never read it. `drop_proxy_index` / `proxy_index_residue`
  are the hooks `attach purge` uses.
- Built-in recall provider `ProxyProvider` (`ref_kind="attachment_segment"`,
  locator in `extra`, never text) with `ProxySegmentResolver` returning
  `SegmentResolution(source="attachments")`, so segments land in
  `RecallResult.segments`, never as memory hits; not part of memory recall.
- `attach purge` now deletes the attachment's proxy files and drops the
  proxy index (`still_containing` reports leftovers; `recover` finishes an
  interrupted purge). Detached, missing and purged attachments leave
  `attachment_search`, `attachment_get` and originals.
- MCP `attachment_search` and `attachment_get`, listed only with
  `mcp.attachments: true` in `vault.yaml` (default off: `tools/list`
  unchanged). Results are re-checked against the proxy file, the attachment
  record and the MCP clearance. Originals only with
  `mcp.local_originals: true` (default off), after re-hashing the blob; the
  HTTP service never serves attachments.

### Added — attachment proxies: import format, locators, storage (MM2a)

- `memfw attach proxy import ATT-ID FILE` stores a text proxy (OCR,
  transcript, keyframes, extract, caption) of an attachment, from a JSON file
  in the new versioned import format `memfw.proxy` v1 (`memfw.ports.proxies`,
  documented in `docs/attachment-proxies.md`). `coverage` and
  `source_sha256` are required, and `source_sha256` must equal the
  attachment's sha256; `supersedes` replaces an active proxy of the same
  attachment (`proxy_supersede` event; the old file stays, inactive). Also
  `attach proxy list`, `show` and `budget`.
- Locators are stored in canonical units only: PDF points with a bottom-left
  origin, image pixels with a top-left origin, seconds for audio and video.
  Producers may write pixels at a DPI, top-left points, fractions or
  milliseconds (`coordinates`) and memfw converts. Pages, boxes and times
  outside the dimensions the producer declares in `source` are refused and
  nothing is stored (memfw does not read the original; record-level
  dimensions are a later step). PDF boxes are in unrotated page space.
- Proxies live in `attachments/proxies/<prx-id>.md`, default to
  `local-private`, can never be less private than their attachment, and
  have their own budget (`attachments_proxy_max_bytes`, 64 MiB): they are
  excluded from the vault's physical size, so they never make a forgetting
  policy pick a memory. `fsck` checks them; `memfw recover` removes an
  uncommitted one. `proxy_add` / `proxy_supersede` events carry
  `projection: "none"`.
- Ports API (still the unreleased `0.3.0` that K3 started):
  `memfw.ports.proxies` (format, `Locator`, conversions, bounds),
  `memfw.ports.testing.check_proxy_import` for adapters, and the recall ref
  kind `attachment_segment` (`<prx-id>:<n>`, extra key `locator`) for MM2b.
- No output changes for a vault without proxies.

### Added — Qdrant recall adapter

- `packages/adapters/memfw-adapter-qdrant` 0.1.0 (wheel `memfw_adapter_qdrant`):
  a semantic `RecallProvider` over a Qdrant **v1.20.x** service (Apache-2.0),
  REST with the standard library (no `qdrant-client`). Loopback only unless
  `allow_remote: true`; loopback requests never use `HTTP(S)_PROXY`;
  redirects refused; API key from `api_key_env` only. Queries are embedded
  with memfw's own embedder (`MEMFW_EMBEDDING_*`, no new model) and ask for
  `with_payload: ["memory_id", "tenant"]`, `with_vector: false`.
  `memfw-adapter-qdrant sync` writes only `public`/`shared` memories (a
  `clearance` with `local-private` is refused), stores no text and deletes
  points that are no longer sendable. Off by default (`runtime.recall.adapters`);
  `available()` reports `unreachable` and friends so the coordinator degrades
  to FTS (T7). Contract tests replay recorded v1.20.2 exchanges and use a
  loopback fake; no Qdrant in CI (`docs/adapter-qdrant.md`).

### Added — bm25s recall adapter and operator-configured recall adapters

- `vault.yaml` `runtime.recall.adapters` (off by default): a list of
  `{factory: "module:factory", options, weight, timeout_seconds}` entries the
  MCP `memory_search` `mode=two_stage` coordinator runs beside FTS (and
  hybrid). The runtime passes each factory its `options` plus `vault` and
  `embedder`; a bad entry fails `two_stage` closed with a fixed
  `RecallAdapterError` code, an adapter that cannot serve is reported as
  degraded while the others answer. Without the key, nothing is imported and
  every output is unchanged (`docs/ports-and-recall.md` section 4.1b).
- `packages/adapters/memfw-adapter-bm25s` 0.1.0 (wheel `memfw_adapter_bm25s`):
  an in-process `RecallProvider` over memories with bm25s 0.3.16 (MIT) and
  jieba segmentation. Tenant filtering as FTS; only memories whose privacy
  level is in its `clearance` (default `public,shared`) are indexed. The index
  is built on demand outside the vault (`~/.local/share/memfw/adapters/bm25s/`,
  hashed tokens, no corpus), never writes the vault, and can be prebuilt with
  `memfw-adapter-bm25s build`. Contract, swap drill and standalone wheel
  coverage; `eval/retrieval_r0/bm25s_compare.py` reports it against FTS
  (`docs/adapter-bm25s.md`).

### Added — event log forward compatibility for marked non-memory kinds

- **Forward-compat contract for v0.4.x:** a v0.4.x reader accepts an event
  of a kind it does not know only when the event carries
  `details.projection == "none"`, a newer writer's promise that the event
  never changes memory state. Such events are kept byte-for-byte (also
  through `log compact`, whose summary keeps all their details and their
  canonical line), skipped by `replay`, counted by `log verify`
  (`unknown_non_memory_event_count`, `unknown_non_memory_event_kinds`),
  reported by `fsck` (`unknown_non_memory_events`, not an error) and
  refused by `rollback`. An unknown kind without the marker is still
  refused exactly as in 0.3.0. Kinds added after v0.4.0 that never change a
  memory must be written with the marker; the eight MM1a attachment kinds
  are known to every v0.4.x reader and stay unmarked (no on-disk change).
  Without such events every command's output is unchanged. See
  `docs/attachments.md` ("Unknown event kinds").

### Fixed — recall reads the meta-index lifecycle; `kh:` note refs resolve

- The recall vault resolver (`VaultIdResolver`, behind every `two_stage`
  provider) joins documents that carry a `fleet_path` tag to the lifecycle
  meta-index (`<vault>/status/memory-meta-index.json`, or the
  `lifecycle_source` passed to `default_resolvers`). Its `lifecycle`,
  `lifecycle_override`, `superseded_by`, `valid_until`, `valid_to` and
  `privacy` now reach the strict `FilterPolicy`, so a memory the meta-index
  marks retired, superseded or expired (or whose expiry does not parse) is
  dropped, and kept with a label under `include_retired` as documented. A
  failed join or an unreadable meta-index drops tagged documents under the
  strict policy (new reason `unjoined`). `compat_fts`, `mode=fts` and the
  default `two_stage` output are unchanged, as is everything for a vault
  without imported documents or without a meta-index, or whose meta-index
  has no such fields.
- `kh:<path>#<heading>` refs (QMD notes, PageIndex) can resolve to sections
  of the built-in notes index through the new `NotesSegmentResolver`, with
  the `notes_search` privacy rules (fail closed on unknown privacy, missing
  or stale notes, symlinks and path escapes). Sections come back as
  `RecallResult.segments`, apart from memory hits, and as a `notes` list in
  `memory_search mode=two_stage` only when there are any. Not registered by
  default. `SchemePathResolver` is the registration point for an `att:`
  resolver (MM2b); none is implemented here.

### Fixed — `/forget` replay after deletion respects clearance

- `POST /forget` (memfw-http/3) records the target memory's effective
  privacy level (`sensitivity` included) as `target_privacy` in the request
  header. Once the memory is deleted, an exact replay is `duplicate: true`
  only when the caller's clearance admits that level; a lower-clearance
  same-tenant process gets the same 404 `memory not found` as a
  never-recorded missing id, so it no longer learns that a hidden memory
  existed and was forget-requested. A request staged before this fix (no
  `target_privacy`) counts as `unknown` (fail closed). `memfw forget
  requests` rows gain `target_privacy` (`null` for such older requests);
  nothing else in its output changes.

### Fixed — out-of-vault projections know which vault they belong to; corroboration moves out of the vault

- **Vault identity.** The edge projection (K3) and the corroboration
  projection (U4) record the vault's identity in their meta table: its
  resolved path, `vault.yaml`'s `vault_id` when set, and the hash of its first
  event (`memfw.core.local_data.vault_identity`). `memfw graph match`,
  `memfw corroboration show`, MCP `memory_search` with `labels: true` and the
  open-question queue refuse a file built from another vault at the same path
  (before, deleting a vault and running `memfw init` there let the new vault
  read the old vault's edges, concept names included). The message is
  "projection belongs to another vault: rebuild"; MCP shows
  `corroboration: {"degraded": "projection_other_vault"}`, and
  `memfw project obsidian` leaves the counts out with a warning.
- **K4 live check:** a concept node that is neither a concept of the vault
  (file or alias) nor named in `about`/`applies_to` by a memory the caller may
  see is hidden. Only the memories linked to that node in the projection are
  re-read (cost grows with the node's degree, not the vault).
- **Corroboration moves out of the vault**, to
  `~/.local/share/memfw/corroboration/<key>.sqlite3` (0600, directory 0700),
  so it never counts toward the physical-size budget or the transaction
  fingerprint. `corroboration rebuild` prints the full path (before: the
  vault-relative `corroboration.sqlite3`), refuses any path inside the vault
  (before: inside `memories/`), and notes an old vault-root
  `corroboration.sqlite3` (`"legacy_file"` plus one stderr line); the old file
  is ignored and never deleted.
- Edge and corroboration rebuilds read the vault under its lock, so a rebuild
  beside a write no longer fails with "A pending transaction needs explicit
  `memfw recover`".
  On a read-only vault (the lock file cannot be opened) the vault is read
  without the lock, between two transaction fingerprints, retried up to 3
  times, then the rebuild fails with "try again".
- `memfw forget residue` checks the corroboration projection at its new
  place, and a leftover vault-root `corroboration.sqlite3` too (store
  `corroboration_legacy`, listed only when the file exists; remedy: delete it).
- `memfw concepts lint-relations` strips `memory:`/`mem:` from
  `superseded_by`, `evidence` and `experience.evidence`, as the edge builder
  does (before: a prefixed reference was reported dangling, and a prefixed
  cross-tenant one was missed).
- Docs (`docs/ontology.md`): moved, symlinked and `$HOME`-rooted vaults, and
  the `max_expansions` limit with many hidden neighbours.
- **Deploy:** the edge projection changes schema (`1` → `2`) and the
  corroboration projection changes place (and schema). After upgrading, run
  `memfw graph rebuild` and `memfw corroboration rebuild` on every deployed
  vault that uses them: until then `graph match` answers "another schema
  version: rebuild it" and corroboration shows `projection_missing`. Nothing
  is deleted: the edge rebuild replaces its own file in place, and a
  vault-root `corroboration.sqlite3` stays until you delete it by hand (it
  still counts toward the vault's size until you do).

### Added — OCR proxy adapter (MM4, `memfw-adapter-ocr` 0.1.0, off by default)

- New workspace package `packages/adapters/memfw-adapter-ocr`: turns an
  attachment's original (PDF or image) into a proxy import file of text
  segments with multimodal locators (PDF points, bottom-left origin; image
  pixels, top-left origin), `coverage`, `source_sha256`, producer and
  per-segment confidence when the engine gives one.
- Engines sit behind the adapter's own `OcrBackend` interface: `mcp` (an OCR
  server named in the settings, run as a child process over the MCP stdio
  protocol; synchronous OCR tools by default, async jobs only with
  `allow_async_jobs`; private `out_dir`, a hard deadline with a watchdog, the
  whole process group stopped at the end, a page budget), `pdftotext`
  (text-layer PDFs, capped and page-limited) or any `module:factory` (outside
  the local-only guarantee). Engine paths come only from configuration.
- Local only, nothing uploaded; only privacy levels in `clearance` (default
  `public`, `shared`) are handed to an engine; the original's sha256 is checked
  before and after; the engine reads a private copy.
- `memfw-ocr-proxy run | check`, and the `ocr` deriver through the
  `memfw.adapters` entry point (disabled until listed). The output is MM2a's
  `memfw.proxy` v1 import format; constants and validation come from
  `memfw.ports.proxies` (MM2a, #91) when the installed ports have it.
  memfw does not import the package; default output is unchanged.

### Added — attachments as observation evidence (MM3)

- `att:<id>[#locator]` evidence is the new `observation` class. A memory whose evidence
  is only observations (no raw data or link) cannot be `epistemic: fact` and stops at
  `causal: hypothesis`; the cap runs before the gate's early return. Observations are
  not outside-vault evidence, so they never carry `causal: verified` on their own.
- The repository layer (`memfw.storage.evidence`) checks `att:` pointers a write adds
  (attachment committed and readable; locator fits the media type: PDF `page`[+`bbox`],
  image `bbox`, audio `t`, video `t` or `frame`[+`bbox`]) and classifies `file:`/
  `sha256:` (and other raw/link) pointers that name a registered attachment — by hash or
  prefix, blob path, a copy's content, recorded location, embedded id, or a digest in
  any common hex/base64 spelling inside any pointer — as observation,
  after folding case, percent-encoding, NFKC and invisible characters. The gate stays
  pure (`validate_epistemic_write(..., evidence_classes=...)`).
- Legacy rule: a stored `verified`/`fact` memory that the rule would now refuse is not
  refused on writes that keep its level; a write that raises the level reclassifies all
  of its evidence. `memfw fsck` reports `evidence_observation_review` and
  `evidence_attachment_invalid`.
- Backlinks: `attachment_backlinks` (read-only); `memfw attach show` `cited_by` now
  matches every spelling.
- `memfw eval causal --multimodal`: 59 synthetic cases (spurious multimodal causal
  claims, 37 bypass attempts, hygiene, legacy/update cases, controls); 0 spurious
  promotions, 0 fact upgrades, every bypass blocked. Write-time hashing of cited files
  is bounded (size must match an original; 32 files / 64 MiB per write; fail closed).
- **Changed:** a new `att:` pointer that does not resolve is now refused (it was stored
  as an opaque string). Memories without `att:`/`file:`/`sha256:` evidence (or without
  registered attachments) are gated exactly as before.

### Added — QMD recall adapter (R6 PR-2a, off by default)

- New workspace package `packages/adapters/memfw-adapter-qmd` (0.1.0,
  wheel `memfw_adapter_qmd`, stdlib plus pinned PyYAML 6.0.3, nothing else
  of memfw than `memfw-ports`):
  two `RecallProvider`s over a running QMD 2.5.3 (MIT) MCP server, `qmd`
  (memory projections → memory ids through the projection manifest) and
  `qmd-notes` (Knowledge-Hub notes → `kh:<path>#<heading>` refs). They return
  references, scores and a source label only; hits that do not map to a
  visible document are dropped, and `local-private`/`unknown` are never
  returned. Loopback endpoint by default, proxy bypass for loopback, no
  redirects. When QMD is unavailable or times out the coordinator reports it
  degraded and FTS answers. memfw does not import it; with no adapter config
  nothing changes. QMD's MIT notice ships in the wheel
  (`memfw_adapter_qmd/THIRD_PARTY.md`).
- Contract tests replaying fixtures recorded from a live QMD 2.5.3 over a
  throwaway synthetic index (`tests/fixtures/qmd_contract/`, lexical only:
  no embeddings; CI uses a loopback fake, no real QMD), the
  standalone-wheel smoke (`--qmd`) and the T6 consistency report
  `scripts/qmd_notes_consistency.py` (builtin notes index vs the adapter;
  overlap only, not a gate).

### Added — PageIndex recall adapter (`memfw-adapter-pageindex` 0.1.0, off by default)

- New workspace package `packages/adapters/memfw-adapter-pageindex`: a
  `RecallProvider` for long documents that searches PageIndex-style
  (VectifyAI/PageIndex, MIT; tree format of PageIndex 0.7.0, no PageIndex code
  imported or copied). A `ModelBackend` reads each document's table-of-contents
  tree (titles, node ids, page ranges, optional short summaries; never body
  text) and names the sections; `mode: titles` ranks titles without a model.
- Returns path refs `kh:<path>#<heading>` and `att:<id>#page=<n>` (the page
  part of the multimodal locator) with `extra` limited to `kind`, `page`, `why`.
  `kh:` refs follow `parse_kh_ref`, so a registered `NotesSegmentResolver`
  resolves them; with the default resolvers (and for `att:` until MM2b) the
  coordinator drops them as `unresolved`.
- Gates: a non-local backend needs `cloud: true` in the adapter settings;
  `local-private` trees are never sent to a non-local backend; a per-run token
  and call budget; a backend must declare the `pageindex_tree_search` task.
- `memfw-pageindex build-md | import-tree | list`: explicit offline tree
  building (Markdown headings) and import (PageIndex PDF output, `text`
  dropped), stored as `0600` JSON outside the vault. A note's privacy is read
  from its frontmatter with `yaml.safe_load` (`PyYAML==6.0.3`) and
  `memfw.ports.privacy.metadata_level`; anything unreadable is `local-private`.
- Registered through the `memfw.adapters` entry point `pageindex`; disabled
  until listed. memfw does not import it; default output is unchanged.

### Added — two-stage conversation search and tag filters (M3c)

- `memfw conversations search` and MCP `conversations_search` gain tag
  filters over the worker's `conv-v2` tags: `--task-type`, `--outcome`,
  `--project`, `--component`, `--intent-like` (MCP `task_type`, `outcome`,
  `project`, `component`, `intent_like`). A session without tags (its newest
  session summary untagged) never matches one.
- **Changed:** MCP `conversations_search` now honours `archived_only` and
  `with_archive_state` (before, it ignored them and answered as without).
- `--mode two_stage` (MCP `mode`): ranked sessions from the union of the
  keyword search, a semantic match over "summary + tags" (the runtime's
  existing embedder; `degraded: ["no_embedder"]` without one; only a
  loopback embedder or `conversations.cloud: true`, else `semantic_off`;
  8 s budget, no retries, bounded packed cache) and the tag
  filters, fused by reciprocal rank, each list cut to the caller's visible
  apps before ranking or counting. Per session: summary and tags labelled
  `untrusted_model_output: true`, archive state and redacted turn windows
  around hits (`windows`, `window_turns`), all within `max_bytes`.
- `WorkState.session_labels` (read-only). Without the new options the output
  of every command and tool is byte-identical to before.

### Added — `memfw-http/3`, `/forget` and `forget residue` (R5/R6)

- **`memfw-http/3` beside `memfw-http/2`; `POST /forget` and `memfw forget
  residue` (roadmap R5/R6).** The read-only service selects the contract per
  request from the `MemFW-Contract` header; without it (or with
  `memfw-http/2`) every answer is byte-identical to before, `/forget` and
  `/context` included (404). An unknown value is 400 `contract is not
  available`. Every `/health` answer carries `MemFW-Contracts: memfw-http/2,
  memfw-http/3`, and the v3 body adds `contracts`, `modes` and `endpoints`.
  v3 `/search` adds `recorded_at` to each hit and keeps `mode` to the served
  vocabulary (`fts`); v3 `/related` adds `why` and `provenance_type`; v3
  `POST /context` returns the `memory_context` v2 pack (`core` slot) built
  read-only through `memfw.runtime.http` (no cache, no access events, no usage
  signals; needs the `memfw` package and a configured
  `MEMFW_READONLY_CLEARANCE`, else 404 and left out of `/health`
  `endpoints`). v3 `POST /forget` (write
  token only) records one deletion-request candidate under
  `<vault>/_candidates/forget/` and never deletes; the target must be visible
  to the caller (tenant and clearance), hidden and missing targets answer the
  same 404, and `request_id` makes it idempotent within the tenant (replay
  `duplicate: true`, different content 409). The candidate file is
  `forget-<sha256(tenant)[:16]>-<request_id>.md`, so request ids never
  collide across tenants, and while the memory exists the visibility check
  runs before the duplicate/409 check: another tenant or a lower clearance
  replaying a recorded request gets the same 404; a recorded `request_id`
  reused with a missing, another tenant's or a withheld memory id is that
  same 404 too, never 409. At most 1000 requests per tenant
  wait for review; beyond that the tenant's new one is 429 `too_many_requests`. Tenant binding and the MM0 clearance (sensitivity
  key included) apply to every v3 addition. `memfw forget requests` lists the
  requests; `memfw forget residue <id>` checks, read-only, that a forgotten
  memory is gone from the FTS index, the related, corroboration, usage and
  (optionally) entity projections, naming the rebuild for each store that
  still carries it (exit 0 clean, 1 residue, 2 usage error, 3 the memory is
  still live). Hard delete is unchanged. New v3 sample set in
  `tests/fixtures/contract_v3/`; the v2 set is unchanged, and
  `tests/fixtures/contract_v2_raw/` pins the raw v2 bytes (status line,
  headers, body) recorded from the service before v3.

### Added — `current` context slot (U6, off by default)

- `memory_context(v=2, slots=["current"])` and `memfw://context/current`: short-lived
  context (active ticket, meeting, current task) kept apart from `core`. Memories tagged
  `current` that are valid now (`valid_from`/`valid_to`, else a TTL of
  `runtime.context.current_ttl_days`, default 7, from `created_at`, which mechanical
  writes never refresh; a `created_at` more than 5 minutes in the future is not current),
  not superseded, newest first, with `core`'s budget, overflow and visibility (policy, tenant, sources, MM0
  clearance). New `memfw.context.CurrentSlotProvider`. Never cached, so an expired memory is
  never served. Enabled by `vault.yaml` `runtime.context.current: true`; off, `tools/list`,
  `resources/list` and every pack are byte-identical and the slot is unknown. See
  `docs/ports-and-recall.md` §4.3a.

### Added — typed-edge projection and path patterns (K3/K4)

- **K3 typed-edge projection and K4 bounded path patterns.** `memfw graph
  rebuild` builds the edge projection outside the vault, at
  `~/.local/share/memfw/edges/<key>.sqlite3` (keyed like the usage
  projection, via the shared `memfw.core.local_data` rule; 0600, rebuildable,
  never writes the vault, never counted by the physical budget or the
  transaction fingerprint; a vault-root `edges.sqlite3` from a pre-release
  build is ignored and noted, never deleted) from the relation table's fields: `about`, `applies_to`, `broader`,
  `superseded_by` (concept `supersedes` read backwards), `evidence` with
  `observed_in`/`cites`, causal and experience links, `related`, concept
  relations, and the open-question `conflicts`/`resolved_by` (two new rows in
  `relations.yaml`). Each edge carries both ends' tenant and privacy level;
  cross-tenant edges are never built. `memfw graph match --from X --path
  "about>broader*1..2><about"` follows a bounded path (at most 4 hops, capped
  fan-out and results, deterministic order, each edge once per path,
  optional `--acyclic`), filtered by tenant, clearance (default
  `public,shared`) and sources, with every memory re-checked against the live
  vault; a hidden node never shows and a hidden start answers like a missing
  one. New L0 port `ProjectionStore` (`rebuild`/`version`/`query` with a
  keyset `after` cursor so a match pages past hidden edges, contract
  `check_projection_store`, SQLite and in-memory implementations) and
  `memfw.ports.patterns`; `PORTS_API_VERSION` and the `memfw-ports` /
  `memfw-recall` wheels move to 0.3.0;
  `memfw-adapter-deepseek` moves to 0.1.1 (its `memfw-ports` pin is now
  0.3.0). No MCP tool; existing outputs are
  unchanged. K2 follow-ups: relation rows are immutable and hashable, the
  loader refuses `version: true` and non-string node kinds, `import-seed`
  copies only a well-formed `broader`, and `broader_on_merged` is reported.
  See `docs/ontology.md`.

### Added — C4 context pack evaluation

- **C4 context pack evaluation** (`memfw eval context SNAPSHOT`): coverage,
  waste, P50/P95 latency and token cost of the `memory_context` slots
  (`core`, `handoff`, `topics`, and `current` when the snapshot enables it or
  `--current` simulates it) and of the whole pack, swept over per-slot caps and simulated resident-prefix caps
  (default 1000/2000/4000/6000). Runs the real slot providers on a private
  copy of a read-only snapshot (refuses one that needs `memfw recover` or an
  output inside it; fails if the snapshot or a store changes during the run);
  later searches come from `memory_access` events, C5 `memory_used` signals or
  a seeded synthetic query set; the JSON/markdown report holds counts, ratios
  and timings only and is deterministic apart from timings. No default changes.
  `share_feed` takes an optional `source` (default unchanged).
  See docs/evaluation.md, "C4 context pack evaluation".

### Added — attachments: blob store, records, `memfw attach` (MM1a)

- Originals are stored once per sha256 as blobs **outside the vault**
  (`<attachments_blob_root>/<vault_id>/<sha[:2]>/<sha>`, default root
  `~/.local/share/memfw/blobs`; directories 0700, files 0600; a git work
  tree, the vault, synced folders and symlinked roots are refused). The vault
  keeps one small record per registration, `attachments/<att-id>.md`
  (`att-<uuid7>`; never under `memories/`), with `privacy` (default
  `local-private`; a missing field reads `local-private`; tags and
  `sensitivity` only tighten).
- `memfw attach add FILE` (`--embed`, `--privacy`, `--media-type`,
  `--origin`, `--note`, `--captured-at`, `--retention`, `--rights`, `--tag`),
  `attach list [--json]`, `attach show ID` (with `cited_by`: memories whose
  evidence is `att:ID`) and `attach verify [ID]...` (re-hashes records and
  blobs, writes nothing, exit 1 on a missing or changed one). Limits
  `attachments_max_bytes` (25 MiB) and `attachments_max_total_bytes` (2 GiB)
  in `vault.yaml`; audio and video need `--embed`. No exit serves
  attachments yet.
- Event kinds `attach` (written) and `attach_update`, `detach`,
  `attach_purge`, `attach_missing`, `attach_relink`, `proxy_add`,
  `proxy_supersede` (reserved). One event manifest,
  `core.models.MEMORY_EVENT_KINDS` / `NON_MEMORY_EVENT_KINDS`, replaces the
  two skip lists in `replay()` and the segment snapshot; a test makes every
  new kind pick one. `fsck` reports attachment problems
  (`attachment_<status>`) and never registers an `external_delete` for them;
  orphan blobs are reported, never deleted. The first attach adds `vault_id`
  to `vault.yaml` (one `config_change`).
- `vault_id` is a random UUID generated once under the vault lock
  (concurrent first adds agree on one); originals are staged in
  `<blob root>/.staging` and moved into the vault's blob directory under the
  lock. `attachments_blob_root` must be absolute or `~`-prefixed. `~/Documents`,
  `~/Desktop` and the targets of symlinked synced-folder markers are refused
  as blob roots; a refused root writes nothing, not even `vault_id`. Record
  frontmatter is delimited by whole `---` lines and every record is parsed
  back before it is written. `attach list`, `add`, `verify` and `fsck` read
  the event log once per operation. `verify`/`fsck` report stale staging
  files (`blob_stage_stale`, a warning), and `fsck` checks the blob directory
  as soon as `vault.yaml` has a `vault_id`.
- Without attachments every command's output is byte-identical
  (`tests/test_attachments_compat.py`). **memfw 0.3.0 fails closed on a vault
  with an `attach` event** (every command that reads the event log). **No
  downgrade to 0.3.0 after the first `attach add`; upgrade all hosts that read
  the vault before first use.** See [`docs/attachments.md`](docs/attachments.md).

### Fixed — concurrent first attachment adds no longer fail on directory creation

- Two processes adding the first attachment at the same time could both
  find the blob root (or `<root>/.staging`, `<root>/<vault_id>`, a shard
  directory) missing; the one that lost the `mkdir` race failed with
  `FileExistsError` and its add was lost. The loser now re-checks what the
  winner made: a plain directory is used (tightened to 0700 if looser), a
  symlink or a non-directory is still refused (`BlobLocationError`).
  Missing parents are made as before.

### Added — referenced attachments, detach, relink, purge, scan (MM1b)

- **Referenced originals:** `memfw attach add FILE --reference` (or
  `ROOT:PATH`) records `storage: referenced` with `location:
  <root>:<relative path>` and the original's sha256/size, copying nothing.
  Roots are named per host in `vault.yaml` (`attachments_roots: {kh:
  /mnt/notes}`). Audio and video inside a root default to a
  reference; outside every root they need `--embed`. The embed limits do not
  apply to references.
- **Path safety:** POSIX relative locations only (no `..`, `.`, empty
  component, backslash or control character); a filesystem path must lie
  lexically inside a root (never resolved first; `..` refused); opening walks
  from the root with `dir_fd` + `O_NOFOLLOW`, refusing any symlink component
  and anything but a regular file; each component must match the on-disk name
  exactly (case and Unicode normalization), so a location means one file on
  macOS and on Linux. Every refusal writes nothing.
- `memfw attach verify` re-hashes referenced originals: `referenced_missing`
  (with `candidates`: same sha256 under the same root, never relinked
  automatically), `referenced_modified`, `referenced_unsafe`,
  `referenced_unavailable` (root not mounted/configured; a warning).
  `--record-missing` appends `attach_missing`; `memfw attach relink ID PATH`
  accepts only a file with the same sha256 and size (`attach_relink`).
- `memfw attach detach ID` (soft, `detach` event; `list` hides it, `--all`
  shows it).
- `memfw attach purge ID --yes` (hard delete; without `--yes` only the plan:
  citing/mentioning memories for human decision, shared-blob notice, copies
  a purge cannot reach). Removes the record, the blob unless another record
  shares it (the original is then kept and the quota passes to an heir), this
  vault's stale stages, the memory index, and VACUUMs vault SQLite stores
  still holding the record's text. A referenced original is never touched.
  `memfw recover` finishes an interrupted purge or rolls back an interrupted
  relink. `purge --orphans --yes` reclaims unreferenced blobs (blocked while
  a committed record is unreadable).
- **Copies of a vault:** the blob directory carries an owner marker
  (`.owner`); purge, `purge --orphans`, purge recovery and adds refuse a
  directory another vault marked (a copy shares `vault_id`), and verify/fsck
  report `blob_store_foreign_owner`. `memfw attach reown --new-vault-id --yes`
  splits a copy off (new `vault_id`, blobs copied); `memfw attach reown --yes`
  re-owns after a move, and is refused while the vault path recorded in the
  marker still holds a vault with the same `vault_id` (`--force-take-over`
  overrides). The purge plan lists the attachment's MM2a proxies (MM2b
  removes them with the attachment); `scan` counts hard-linked
  files; a blocked `purge --orphans --yes` reports `purged: false`, exit 1.
- `fsck` only `lstat`s referenced originals (`fsck --hash-referenced`
  re-hashes); directory listings are cached per pass. An empty root or one
  whose every original is gone is `referenced_unavailable`, never missing;
  `attach_missing` is re-checked under the lock and a new known kind
  `attach_found` clears it. Roots may not be `/`, home, or contain the vault
  or blob root; originals with several hard links are refused; purge
  recovery scrubs SQLite stores like a purge; `scan` walks through
  `O_NOFOLLOW` directory fds.
- The embedded quota total is now the larger of the log total and the
  stored blob files' sizes, so orphan reuse and detach/re-add cycles cannot
  bypass `attachments_max_total_bytes`; log compaction keeps `heir` and
  `projection`.
- `memfw attach scan ROOT:[DIR]` is a dry-run inventory (counts, sizes, media
  types, likely-private by path, already registered, refused symlinks/names;
  `--hash` adds duplicate sha256 counts) that writes nothing.
- The MM1b event writes (`detach`, `attach_missing`, `attach_relink`,
  `attach_purge`, known since MM1a, and the new known kind `attach_found`) carry `details.projection: "none"`
  (event-log forward-compat marker) and never a location or name.
  See [`docs/attachments.md`](docs/attachments.md).

### Fixed — MM1a review follow-ups (attachment quota, staging, location guard)

- `attach add` no longer parses every attachment record under the vault lock
  to check `attachments_max_total_bytes` (400 attachments made an add ~10x
  slower). New `attach` events carry `details.size` and `details.blob`
  (`new` | `shared`); the total is summed from the log, and a log with an
  older `attach` event falls back to the sizes (`lstat`) of the stored blob
  files. No record is parsed whatever the number of attachments.
- Staging files under the shared `<blob root>/.staging` are named
  `.stage-<tag>-….tmp`, where `<tag>` is the first 16 hex of the sha256 of the
  vault's resolved path (a moved vault gets a new tag, so its older stale
  stages are then only counted, never deleted). `attach verify` / `fsck` report only this vault's
  stale stages by name; other vaults' (and untagged) ones are a count
  (`attachment_blob_stage_foreign`, a warning). `BlobStore.reclaim_stale_stages`
  removes only this vault's.
- A blob root that changed between staging and the vault lock is refused
  before `<new root>/<vault_id>` is created (no empty directory is left).
  The unused `BlobStore.stage` is removed.
- The conversation store, worker state and handoff folders
  (`check_private_location`) now also refuse `~/Documents` and `~/Desktop`
  (macOS iCloud "Desktop & Documents") and a synced-folder marker's symlink
  target, the same rules as the attachment blob root.

## [0.3.0] — 2026-11-17

The second numbered release: a layered core behind swappable ports, recall and
context packs v2, epistemic types and reviewed experience points, uncertainty
as a first-class record, a concept taxonomy, per-memory privacy levels with
opt-in clearance on every exit, and a settled, optionally model-tagged
conversation store. New behaviour is off by default or additive: with no new
flag, setting or `vault.yaml` key, outputs match 0.2.0 except for the
fail-closed and security fixes and two `memfw-http/2` changes (`/related`
without a tenant answers 404 for a tenanted memory; `/stage` with a known
`proposal_id` but changed content answers 409). See the upgrade notes below.
The entries after this summary give the details, newest first.

### Summary

- **Architecture, ports and runtime.** Package layers L0 ports → L5 interface,
  enforced by `tests/test_architecture_layers.py` (shrink-only allowlist, 25
  entries → 1). `memfw.runtime` is the composition root; the MCP server only
  parses, calls the Runtime and serialises (A0–A4). The read-only service's
  read path moved into the library, `memfw.index.readonly` (A1). Eleven ports
  in `memfw.ports.PORT_VERSIONS` (`PORTS_API_VERSION` 0.2.0); ten have swap
  drills with two or more implementations through one contract kit, and
  `ModelBackend` is checked against the extractive and DeepSeek backends.
  Standalone `memfw-ports` / `memfw-recall` wheels (0.2.0) are built in CI
  (A5).
- **Recall and context.** Opt-in `memory_search mode=two_stage` through the
  recall coordinator (`compat_fts` or `strict` policy; providers never write
  the vault). `memory_context v=2` returns a versioned `ContextPack` with
  `core`, `handoff` and `topics` slots, also served as three MCP resources
  (C1, C2), with a per-process cache of ids and versions and `if_version`
  (C3). `memory_used` (C5, off by default) and a session-safe
  `record_access: false` switch so a session never writes the vault (C6).
  The backend-neutral recall projection `memfw projection export` (R6).
- **Epistemic and experience.** Optional `epistemic` type and `causal` grade
  with one write gate (a `verified` causal claim needs an identified,
  evidenced record and a human), reviewed `type: experience-point` memories
  staged through `memfw experience draft` / `from-github` / `invalidate`, and
  the pseudo-causality evaluation `memfw eval causal` (R3, #32; see
  `docs/epistemic-and-experience.md`).
- **Uncertainty.** `type: open-question` memories (U1), `open_question:<id>`
  and `conflicted` recall labels (U2), the corroboration projection and its
  display on recall rows plus `memfw corroboration queue` (U4, U5a), and dream
  turning conflicts into open-question candidates with `dream
  accept-question` / `reject-question` (U3).
- **Knowledge structure.** Concept `broader` parents with derived `narrower`
  (K1) and the versioned relation-type table `ontology/relations.yaml` with
  `memfw concepts relations` / `lint-relations` (K2).
- **Privacy.** A `privacy` field (`public`, `shared`, `local-private`), vault
  defaults `legacy_privacy_default` and `new_privacy_default`, and opt-in
  clearance on the HTTP service, OKF export, the notes MCP server and the
  memfw MCP server (MM0). A top-level `sensitivity:` key is read the same at
  every exit and kept on rewrite (#69). Fail-closed fixes: privacy and
  lifecycle tags in the strict policy, supersede keeps the tenant and scope.
- **Security and integrity.** Requests to a loopback or this-host service
  (local embeddings, the local relevance judge, model helpers) never go
  through an environment proxy, and the judge no longer follows redirects
  (#74). From the #35 audit: tenant-exact `/related` and MCP
  reads, `MEMFW_ALLOWED_SOURCES` on every MCP read, history tools honouring
  opt-out and `can_read`, the service bind guard and `/stage` tenant binding
  (S1–S9); vault integrity fixes (frontmatter ending only at a closing `---`,
  complete `rollback`, `delete` pruning body objects, event-summary hashes);
  service, MCP, index, CLI and OKF fixes.
- **Conversations.** Conversation store schema 2 (turn ownership per locator,
  migrated on first open) and reader fixes; a DeepSeek `conv-v2` tagging
  adapter behind the new `ModelBackend` port, **off unless
  `conversations.cloud: true` and a key are set** (M3a); settled ingest and
  archive state (`--settled-minutes`, M3e).
- **CLI.** Open questions from `memfw add` / `update`, `--json` on `list`,
  `show` and `index search`, grouped `--help` panels, and
  [`docs/cli-mcp-parity.md`](docs/cli-mcp-parity.md).
- **OKF and Obsidian.** `memfw okf import` stages a bundle's concepts as
  candidates (never the vault); `memfw project obsidian` writes a read-only,
  deterministic Obsidian board (O1a).

### Compatibility / upgrade notes

- **Upgrade every host that reads or writes a shared vault together.** memfw
  0.2.0 reads 0.3.0 files without error, but it lists every key it does not
  know in `ignored_keys` and **drops it on rewrite**. The memory fields new in
  0.3.0 are `epistemic`, `causal`, `causal_record`, `limitations`,
  `experience` (R3), `open_question` (U1), `privacy` (MM0) and the top-level
  `sensitivity:` key (#69). So a 0.2.0 rewrite:
  - loses the epistemic type, causal grade and record, limitations and the
    experience-point record;
  - loses the `open_question` block (the memory keeps `type: open-question`;
    `fsck` then reports `open_question_missing_block`, and a person can restore
    the block with `memfw update ID --question … [--conflicts …]`);
  - loses `privacy` and the top-level `sensitivity:` key, which loosens the
    memory to the vault's legacy default.

  Concept files keep `broader` under 0.2.0 (it lints it as
  `unknown_relation`). 0.2.0 accepts and keeps the new `vault.yaml` keys.
- **No downgrade after compaction.** Once 0.3.0 compacts a vault's event log,
  memfw 0.2.0 can no longer read that log. A vault 0.3.0 never compacted stays
  readable by 0.2.0.
- **`memfw-http/2` clients.** `/related` without a `tenant` sees only
  empty-tenant memories: asking about a tenanted memory answers 404 and other
  tenants' neighbours are dropped, so clients must send the tenant they read.
  `/stage` with an existing `proposal_id` but different content answers 409
  `conflict` instead of `duplicate: true`. Clients must handle both.
- **Read-only HTTP service.** Deploy `scripts/memfw_readonly_service.py`,
  `src/memfw/index/readonly.py` and `src/memfw/index/read_path.py` from the
  same revision. `read_path.py` now carries `READ_PATH_VERSION = 2`, and the
  script and `readonly.py` refuse to start with an older sibling. Rebuild the
  service's mirror index (`memfw index rebuild` on the served root) after the
  upgrade; the service never writes.
- **Clearance needs the privacy defaults first.** Setting
  `MEMFW_READONLY_CLEARANCE=public,shared` (or `--clearance` on OKF export,
  the notes server or `MEMFW_MCP_CLEARANCE`) on a vault whose memories have no
  `privacy` field withholds all of them, because a missing field counts as
  `local-private`. Set `legacy_privacy_default` (and, if new memories should
  get a level, `new_privacy_default`) with `memfw privacy legacy-default` /
  `new-default` before enabling a clearance. Unset clearance filters nothing,
  as in 0.2.0.
- **Conversation store schema 2.** The first open by 0.3.0 migrates the store
  in one transaction (turn ownership backfilled, cursors cleared), so the next
  ingest re-reads every session once. The session fingerprint now includes a
  UTC-normalised `updated_at`, so the next conversation worker run may
  re-process sessions once: up to every session, namely those whose
  timestamps were not plain UTC or whose turns or offsets change on the
  re-read. Readers skip a store directory that is a symlink
  resolving outside its root (a warning names it); point the root at the real
  directory.
- **Cloud tagging is off; turn it on after the re-processing.** The DeepSeek
  adapter is a separate wheel; the worker uses it only with `conversations:
  {backend, cloud: true}` in `vault.yaml` and `DEEPSEEK_API_KEY` set.
  Otherwise the worker behaves as in 0.2.0. A session the one-time
  re-processing above picks up counts as *changed*, and `backfill_days` /
  `replan_limit` only hold back *unchanged* sessions, so those caps do not
  limit it. Run the worker on the default extractive backend after upgrading,
  before enabling the cloud backend; its re-planning of the then unchanged history is capped
  (30 days, newest 1000 sessions by default).
- **Expected stricter output.** Fail-closed fixes can hide rows 0.2.0 showed
  or keep records 0.2.0 dropped: `privacy:`, `sensitivity:` and `lifecycle:`
  tags match in any case and the strictest wins under the `strict` policy, an
  unrecognised privacy value is never admitted under a clearance,
  `supersede` writes the replacement in the predecessor's tenant, and a hard
  budget forget never deletes a live supersede chain.
- **Derived stores.** `corroboration.sqlite3` and the Obsidian output are
  projections you can delete and rebuild at any time; the `memory_used` store
  (outside the vault) is disposable. None of them is part of the vault.
- **Packages.** `memfw` 0.3.0 still ships `memfw.ports` itself and does not
  depend on `memfw-ports`. `memfw-ports` and `memfw-recall` are 0.2.0
  (`PORTS_API_VERSION` 0.2.0), `memfw-adapter-deepseek` is 0.1.0. Nothing is
  published to PyPI.

### Fixed — loopback requests never go through an environment proxy (security)

- `memfw.notes.http.open_http` (embeddings for notes, memory hybrid search
  and the notes model helpers) kept urllib's default `ProxyHandler`: with
  `HTTP_PROXY` / `HTTPS_PROXY` set and `no_proxy` not listing the host, a
  request to a local embedding or model service on `localhost` or
  `127.0.0.1` was sent through the proxy, memory and note text included.
  A request to this host now always goes direct: `localhost`, `127.0.0.0/8`,
  `::1`, `::ffff:127.x`, the short and numeric IPv4 forms the socket layer
  reads as 127/8 (`127.1`, `2130706433`, `0x7f.0.0.1`) and the unspecified
  `0.0.0.0` / `::` (all decided on the literal host, never by DNS). Other
  hosts still honour the environment's proxy settings. Helpers:
  `bypasses_proxy` (that rule) and the stricter `is_loopback_host` /
  `is_loopback_url` (canonical loopback only, for "text stays on this
  machine" decisions).
- The local relevance judge (`MEMFW_JUDGE_URL`, `local_judge_transport`)
  used plain `urlopen`: the same proxy leak, and it followed redirects with
  memory text. It now goes through `open_http` (direct for this host, 3xx
  refused). `scripts/day11_runner.py` (Ollama calls) does too.

### Fixed — a top-level `sensitivity:` key is read the same at every exit

- A hand-added top-level `sensitivity:` front matter key was treated as
  private by the O1a projections (the reference reader) but ignored by HTTP
  `/search` / `/related`, OKF export and the memfw MCP server. Now
  `memfw.ports.privacy` and its stdlib copy in `memfw/index/read_path.py`
  read it like the reference reader: no value, `null`, `""` or an empty list
  adds nothing, `private` (any case) is `local-private`, anything else
  (including non-strings and list items other than `private`) is `unknown`;
  strictest wins. Parsed `MemoryDocument`s keep the value
  (`top_level_sensitivity`, not a field: render is unchanged), and dream
  open questions treat such a memory as private. A parity test checks the
  two copies, the parsed-document path and the reference reader on an
  exhaustive matrix. Without a clearance nothing changes. Deploy note:
  `read_path.py` changed, so ship the HTTP service's three files together
  (`docs/READONLY-SERVICE-UPGRADE.md`).
- Write side: a rewrite no longer drops the key. `render` writes the parsed
  value back (files without it keep their bytes), and `update`, `supersede`,
  cold archive/restore and `rollback` carry it. `update(sensitivity=...)`
  sets it (`None` removes it). Like the `privacy` field, only a human or an
  approved proposal may remove or loosen it, and a non-human rollback that
  would drop it is refused. It is no longer listed in `ignored_keys`. A
  reviewed merge now refuses a duplicate that is more private than its
  representative (field, tags or key) only when it copies text (`retain`
  or `merged_body`); a delete-only merge is allowed. Consolidation review
  passes the vault's `legacy_privacy_default` to the judge, which then makes
  the most private member of a pair the representative (deterministic,
  live and local-MLX pairs; ties keep the judge's order). A judge without
  that level keeps its order as before. Agent proposals
  may carry `sensitivity`; approving one applies it, removal included.
- Recall's strict policy (`two_stage`, context v2 `strict`, open-question
  labels) reads the key too. OKF export writes `memfw.privacy:
  local-private` for a memory whose key restricts it, so a round trip stays
  private. The HTTP privacy check refuses front matter with a duplicate key
  (`unknown` under a clearance). The reference reader treats `Null`/`NULL`
  as null like YAML. `read_path.py` gains `READ_PATH_VERSION = 2`;
  `readonly.py` and the HTTP script refuse an older copy at startup.

### Added — CLI tidy-up: open questions, `--json`, grouped help

- `memfw add --type open-question --question TEXT [--conflicts ID ...]
  [--missing TEXT] [--tenant T]` creates an open question from the CLI, and
  `memfw update ID --question/--conflicts/--missing` edits its block
  (`--conflicts` replaces the list; repeatable or comma-separated).
  `memfw update ID --resolved-by ANSWER` resolves it (sets `valid_to`; not
  combinable with other changes). All go through the U1 gates: human actor,
  no epistemic/causal/causal_record/experience, conflicts and answer exist in
  the question's tenant; `--dry-run` runs the same checks. No MCP or HTTP
  write path was added. `memfw update --privacy LEVEL` sets a memory's level.
- `--json` on `list`, `show` and `index search` (the read commands that did
  not print JSON). Without the flag their output is byte-identical to before
  (`tests/harness/cli_tidy_probe.py`, opt-in with `MEMFW_ARCH_BASE_REF`).
- `memfw --help` groups the top-level commands into Daily, Approval, Ops and
  Export panels (`memfw.cli.HELP_PANELS`). Command names and behaviour are
  unchanged.
- `docs/cli-mcp-parity.md`: every capability × CLI / MCP / HTTP, each gap
  marked by design or accidental (filled or open).

### Added — privacy levels and clearance filtering on the exits (MM0)

- `MemoryDocument.privacy`: `public`, `shared` or `local-private` (read
  case-insensitively). Absent in older files: they parse as `None`, render
  without the key and dump without it, so their bytes and snapshot hashes do
  not change. `Repository.add(privacy=...)`, `update(privacy=...)` and
  `memfw add --privacy` store the lowercase value and refuse anything else;
  only a human (or an approved proposal) may loosen or clear it.
- New `memfw.ports.privacy` (stdlib): the level a reader acts on is the
  strictest of the field (missing → the vault's `legacy_privacy_default`,
  `local-private` when unset), `privacy:*` tags and `sensitivity:*` tags;
  unrecognised values are `unknown` and never admitted. A clearance is a set
  of levels; a malformed one narrows to `public`. `memfw/index/read_path.py`
  carries a stdlib copy for the HTTP service (parity test-enforced).
- New `vault.yaml` key `legacy_privacy_default` (validated) and
  `memfw privacy legacy-default [LEVEL]` to show or set it (one
  `config_change` event).
- Opt-in clearance on every exit; **unset means no filtering, exactly as
  before**: HTTP read-only service `--clearance` / `MEMFW_READONLY_CLEARANCE`
  (`/search`, `/related`; a withheld source memory answers 404, note
  neighbours are dropped), `memfw okf export --clearance` (withheld memories
  are left out; the manifest gains `privacy: {clearance, withheld_count}` only
  then; a concept carries `memfw.privacy` only when the memory sets it), the
  notes MCP server `--clearance` / `MEMFW_NOTES_CLEARANCE` (plus
  `--legacy-privacy-default`; search, get, related and traces, read from the
  note file), and the memfw MCP server `MEMFW_MCP_CLEARANCE` (search in every
  mode, get, related, context, status; a withheld memory raises the same
  not-found error as a missing one). HTTP `/search` rows list only `related`
  ids the clearance admits; a memory file whose frontmatter does not parse to
  a mapping (CRLF, YAML error, none at all) is `unknown`. Leak tests:
  `tests/test_mm0_privacy_clearance.py`.
- Writes keep the level: `supersede` inherits `privacy` (a human may
  override it), `rollback` restores an unset field, and without a human
  decision an update may not loosen the effective level (field and
  `privacy:`/`sensitivity:` tags together). The recall strict policy reads the
  field too (strictest of field and tags).
- New `vault.yaml` key `new_privacy_default` and
  `memfw privacy new-default [LEVEL]`: when set, new memories that set no
  level get it; unset, nothing is stamped (as before).
- Privacy travels through staged candidates: `memory_remember` (new optional
  `privacy` argument), HTTP `/stage` (optional `privacy`), `candidate-apply`,
  and `memfw okf import`, which honours `memfw.privacy` (an unrecognised
  value becomes `local-private`). Export → import keeps `local-private`.
- notes MCP under a clearance: abstention is judged on visible notes and
  `notes_status` counts only visible notes.
- Dream open questions (U3): a memory whose `privacy` field is not
  `public`/`shared` counts as private and is never named; when either memory
  sets the field, the candidate carries the stricter level and
  `accept-question` writes it. Conversation-derived dream claims propose
  `privacy: local-private`, and confirmed session captures are written
  `local-private`. A non-human, unapproved write may not clear an explicit
  `privacy` field.
- Under `MEMFW_MCP_CLEARANCE`, recall labels (`labels: true` in every mode and
  `two_stage`) count only open questions the clearance admits: a withheld
  question gives neither `open_question:<id>` nor `conflicted`. The U5
  review queue (`memfw corroboration queue`) reads the field through the
  strict policy, and under a clearance lists only admitted questions and
  conflict ids. Corroboration is computed on rows that passed the clearance.
- The O1a Obsidian projection classifies with the same rule: memories without
  a privacy field follow `legacy_privacy_default` (unset → `local-private`,
  so they are not exported under the default `public,shared` until the vault
  sets it); a `privacy:public` tag alone no longer makes a memory public.
- `docs/READONLY-SERVICE-UPGRADE.md`: deploy the three service files together
  and pair `MEMFW_READONLY_CLEARANCE` with the vault's privacy defaults.

### Fixed — wave 3 wrap-up guards

- New test `tests/test_no_conflict_markers.py`: every git-tracked text file
  (walked tree without git or when git lists nothing) must be free of
  merge-conflict markers (seven `<`, `|` or `>` alone or before a space, or a
  line exactly `=======`; Markdown setext headings, binary files and files
  over 5 MB excepted).
- Usage projection (`SqliteUsageSink.record`): an index on `at_epoch` (added to
  existing files with `CREATE INDEX IF NOT EXISTS`), and the count retention
  deletes below the `max_rows`-th newest rowid instead of a sorted
  `NOT IN (... LIMIT 100000)`; the same rows are kept, and a write at the
  100000-row cap drops from ~30 ms to ~2 ms. An existing usage directory the
  user owns is tightened to 0700, not only a new one. Docstring size note
  corrected (about 7.4 MB at the cap, plus the index).
- Settled history ingest: a forced re-read marker is cleared only after the
  cursor is saved, and a forced pass (re-label, opt-out change) that finds a
  locator busy leaves one, so the owed full re-read is not lost; a file whose
  mtime is in the future and that has no usable timestamps falls back to its
  ctime (not on Windows, where it is the creation time) instead of staying
  unsettled until the clock catches up; an unstatable path (a NUL in it)
  counts as unknown activity instead of failing the session.
- `DreamOptions`: the `allow_config_judge` docstring is back under its field.

### Added — settled ingest and archive state (M3e-a)

- `memfw history ingest --settled-minutes N` skips transcripts whose last
  activity (the later of newest turn timestamp and file mtime; timestamp first
  for sessions in a shared database; future stamps ignored) is within `N`
  minutes, and
  archives the settled sessions: new store table `conversation_archive`
  (`archived_at`, `archived_fingerprint`) and cursor column
  `settled_fingerprint`, both added on open without a cursor reset. A session
  that becomes active again, or gets new turns, is no longer archived until the
  next settled ingest. `memfw conversations worker --settled-minutes N` runs its
  ingest the same way; the archive fingerprint is the worker's job key, so a
  session is processed once per final shape.
- `memfw conversations list/search/get` accept `--with-archive-state`
  (`archived: true/false`) and `--archived-only`. Without the new flags every
  command's output is byte-identical (`tests/harness/settled_probe.py`).

### Added — read-only Obsidian projection (O1a, #64)

- New `memfw project obsidian --out <dir> [--root <vault>] [--clearance
  public,shared] [--tenant <t>]` writes an Obsidian board: `memories/<id>.md`,
  `questions/<id>.md` (open questions), `concepts/<name>.md` (from `about`),
  wikilinks for `about`, supersede (both directions), open-question
  `conflicts`/`resolved_by`, K1 `broader`/`narrower` between concept pages,
  Bases views in `memfw-views/*.base`, and
  `.memfw-obsidian/memfw-projection.json` (sha256 per file). Its marker
  (`generated: memfw-projection`), manifest, temp folder and page folders are
  disjoint from any other generator writing into the same folder. See
  [docs/obsidian-projection.md](docs/obsidian-projection.md).
- `memfw.projections.ObsidianProjector` (new unit `memfw.projections`, layer
  `L1-projection`) implements the L0 `Projector` port and passes
  `check_projector`. Default clearance `public,shared`; `unknown` privacy is
  never exported; hidden memories leave no page, link, backlink, count or
  concept page. One tenant per run (default `""`).
- Deterministic: no run timestamps in any file, stable names and order, so the
  output can be committed to git and diffs show only memory changes; unchanged
  files are not rewritten. A rebuild deletes or overwrites only files listed in
  the previous manifest, reports hand-edited ones, and refuses an unlisted file
  at a generated path. Temp files live in `.memfw-obsidian/tmp-projection/`
  and stale ones are removed at start. The vault is only read; the output may
  not be inside, equal to or contain the vault, be a symlink, or be a
  protected path (`/`, `$HOME`, `~/Documents`, `~/Library/Mobile Documents`,
  any `knowledge-hub` path, `MEMFW_OBSIDIAN_PROTECTED`). A question answered
  by a hidden memory is shown as open.
- Off by default: nothing runs unless the command is invoked; no other
  command's output changes.

### Added — corroboration display and the open-question review order (U5, part 1)

- MCP `memory_search` with `labels: true` adds `corroboration`
  (`{count, apps, sessions, first_seen, last_seen}`) to every row in every mode,
  `two_stage` included, trimmed to the server app's `can_read` (computed in
  `memfw.runtime.corroboration`). It is `{"degraded": CODE}` when it cannot be shown
  (no caller app, invalid share policy, missing or unreadable projection). Without
  `labels` the output is byte-identical.
- `memfw corroboration queue` lists unresolved open questions in review order: questions
  whose `conflicts` include a memory corroborated by at least 2 visible apps come first
  (rule in `memfw.recall.priority`, shipped in the `memfw-recall` wheel). Read-only and
  fail-closed: `--policy strict` (default) filters both the questions and the conflicts
  that add support (no private, rejected or archived memory is listed or counted).
- Deferred: promotion candidates and ranking weights (need evaluation and approval).

### Added — conflicts become open-question candidates (U3)

- `memfw dream run`: every pair curate proposes a `supersede` for (two current
  memories about one concept that disagree) also gets an `open-question`
  candidate (operation `curate`). `changes.new_memory` is a `type:
  open-question` memory naming both ids in `conflicts`, `about` the concept,
  with `missing` saying what evidence would settle it. No winner is picked and
  neither memory changes; the candidate passes the open-question gate before it
  is staged. Never a vault write.
- Dedupe per unordered pair: none while an unresolved open question lists both
  ids, while a resolved one does and neither memory changed since it closed,
  while a recorded rejection matches both memories' versions, or while a staged
  candidate for the pair was not accepted. Same tenant only; a pair with a
  private memory (`sensitivity:*`, a `privacy:` tag other than `none`, or the
  lifecycle meta-index's privacy; fail closed) is skipped. New
  `--lifecycle-source` on `dream run` and `dream accept-question`.
- New `memfw dream accept-question DREAM_ID MEM_A MEM_B [--apply]`: the human
  writes the question through the U1 gate, rebuilt from the two memories (an
  edited or outdated staged candidate is refused; the dry run prints the full
  memory), under the vault lock, with `evidence: [dream:DREAM_ID]`.
- New `memfw dream reject-question DREAM_ID MEM_A MEM_B [--apply]`: removes
  only that candidate and records a rejection under
  `_candidates/dream-rejections/`.
- Default output: `report.open_questions` and the candidate appear only when a
  conflict was found; a dream without conflicts is byte-identical to before
  (harness probe `tests.harness.probes:dream_run`).

### Added — `memory_context` cache and `if_version` (C3)

- `memory_context(v=2)` takes an optional `if_version` (also
  `memfw://context/<slot>?if_version=`): when the freshly built pack has that
  `pack_version` the reply is the pack header with `unchanged: true` and no
  slots; otherwise the full pack with `unchanged: false`. Without it the output
  is byte-identical to before.
- New `memfw.runtime.context_cache.ContextCache` (bounded LRU, per process,
  thread-safe; on by default, `build_runtime(context_cache=False)` disables
  it, an instance can be injected). It caches only the ids and versions of the
  `core` slot's pool per `(tenant, policy, slot, scope)`, valid while a stat
  fingerprint of the memory files, `events.jsonl` and `vault.yaml` is
  unchanged; on a hit the memories are re-read from the vault and filtered
  again, so the pack and `pack_version` equal a fresh build. `handoff` and
  `topics` are not cached. `memfw.context` gains the `CoreCandidates` seam
  (`CoreSlotProvider(candidates=...)`), `is_core_shaped`, `select_core` and
  `if_version_request`.

### Added — DeepSeek tagging adapter and conv-v2 tags (M3a)

- New L0 port `memfw.ports.models`: `ModelBackend`, `ModelReply` (moved from
  `memfw.conversations.backends`, which re-exports them unchanged),
  `BackendUnavailable`, `BackendBudgetExhausted` and the `conv-v2` tag schema
  (summary plus `project`, `task_type`, `components`, `intent`, `outcome`).
  Contract check `memfw.ports.testing.check_model_backend`.
  It ships in the same ports API release as `UsageSink` (`PORTS_API_VERSION`
  stays `0.2.0`); `ModelBackend` is registered in `PORT_VERSIONS`.
- New workspace package `packages/adapters/memfw-adapter-deepseek`
  (`memfw_adapter_deepseek:factory`): a standard-library `conv-v2` backend over
  DeepSeek's chat completions API with JSON mode, retries with backoff on
  429/5xx (an outage stops the run without failing jobs), and a per-run token
  and cost budget (price defaults are placeholders). The key comes only from
  `DEEPSEEK_API_KEY` and is sent only to `https://api.deepseek.com`. Built and
  smoke-tested as a standalone wheel in CI.
- The conversation worker may take its backend from `vault.yaml`
  (`conversations: {backend, cloud, options}`), gated on `cloud: true` and the
  adapter being available; otherwise the run is `degraded` (no fallback). A
  non-local `--backend` (and `memfw handoff --summarize`) also needs
  `conversations.cloud: true`; `--allow-cloud` can only narrow it. A new prompt
  version re-plans only new, changed or last-30-days sessions, and at most the
  newest 1000 already-processed ones (wider only with
  `conversations.backfill_days` / `--backfill-days` or
  `conversations.replan_limit`; held-back sessions are reported), newest first.
  `memfw conversations status` shows the configured backend's state.
  `memory_claims` stays extractive. Worker state gains `summaries.tags`,
  `jobs.prompt_version` and `jobs.session_ts` (additive migration; existing
  rows untouched). With no
  `conversations` backend configured the worker's output is unchanged.
  See `docs/conversations-share.md`.

### Added — concept taxonomy and relation-type table (K1, K2)

- Concept files may carry an optional `broader: [<oid>, ...]` (parents).
  `narrower` is derived, never written (`memfw.ontology.narrower_index`;
  `memfw concepts show` adds `broader`/`narrower` only for a concept that has
  them). New lint kinds `broader_invalid`, `broader_dangling`,
  `broader_merged` and `broader_cycle` fire only on concepts with `broader`;
  `broader` is no longer an `unknown_relation`. `import-seed` copies a seed's
  `broader`. Nothing follows `broader` on the read path (no query expansion).
- New versioned relation-type table `src/memfw/ontology/relations.yaml`
  (version 1, `memfw.ontology.builtin_relation_table`, `memfw concepts
  relations`): only relations that already live in vault fields, each with its
  allowed node kinds, cycles, `epistemic` ceiling and privacy/tenant filtering
  (required; the loader fails closed). New opt-in, read-only
  `memfw concepts lint-relations` reports `relation_unknown_type`,
  `relation_dangling` and `relation_cross_tenant`.
- Search, context, topics, OKF export, and lint on a vault without `broader`
  are unchanged (byte-identical probe against `MEMFW_ARCH_BASE_REF`). memfw
  0.2.0 keeps `broader` but lints it as `unknown_relation`; see
  [docs/ontology.md](docs/ontology.md#compatibility).

### Added — `memory_used` usage signal (C5) and no vault writes mid-session (C6)

- New MCP tool `memory_used(ids, session_ref)`, off by default: listed and callable only
  with `vault.yaml` `runtime: {usage: {enabled: true}}` or `MEMFW_USAGE_SIGNAL=1`. Off,
  `tools/list` is exactly the previous list. It records one row per visible id (id,
  session_ref, calling app, time; no query text) in a disposable store outside the vault,
  `~/.local/share/memfw/usage/<vault key>.sqlite3` (0600; so it never counts toward the
  physical-size budget), pruned on every write to 90 days and 100000 rows. It never writes
  the vault or its event chain. Unknown, other-tenant, disallowed-source and malformed ids
  are dropped; the answer is always `{"ok": true}` (its content does not say which ids were
  kept; timing can differ).
- New port `memfw.ports.UsageSink` / `UsageSignal` (`memfw.ports.usage`) with
  `check_usage_sink` in the contract kit; implementations `memfw.usage.SqliteUsageSink`,
  `NullUsageSink` and `MemoryUsageSink` (`memfw.ports.reference`). Wiring in
  `memfw.runtime` (`Runtime.memory_used`, `build_runtime(usage_signal=, usage_sink=)`).
  `PORTS_API_VERSION` and both wheels move to `0.2.0`. New `memfw.ports.PORT_VERSIONS`
  (every port's contract version) and a package ↔ `PORT_VERSION` compatibility table in
  docs/ports-and-recall.md section 1.1, checked against the package metadata by a test.
- New session-safe switch `runtime: {search: {record_access: false}}` /
  `MEMFW_RECORD_ACCESS=0`: `memory_search` `hybrid`, `vector` and `two_stage` then append
  no `memory_access` event and warm no cold or stub hit. Default unchanged (access
  recorded). A missing vault or unreadable `vault.yaml` fails closed on both switches and
  is not cached. Documented the "no vault writes mid-session" constraint and its one default
  exception (docs/ports-and-recall.md section 4.5);
  `tests/test_session_no_vault_writes.py` proves `memory_context`, every `memory_search`
  mode and `memory_used` leave the vault byte-identical under the session-safe setting.

### Added — standalone `memfw-ports` and `memfw-recall` wheels (A5b)

- New uv workspace members `packages/memfw-ports` and `packages/memfw-recall`
  build wheels importable as `memfw_ports` and `memfw_recall` from memfw's own
  `src/memfw/ports` and `src/memfw/recall` (hatch `force-include`, no copied
  sources; `recall/builtin.py` is not shipped). An adapter author can install
  them and run `memfw_ports.testing` without installing memfw.
- `memfw.recall` now takes its port names through `memfw.recall._ports`: a
  relative import of the sibling `ports` package when recall has a parent
  package (inside memfw: `memfw.ports`, the same objects; no behaviour change),
  `memfw_ports` when it is the top-level `memfw_recall`. Inside a memfw process
  use `memfw.ports`; `memfw_ports` classes are distinct copies.
- New `memfw.ports.PORTS_API_VERSION` (`"0.1.0"`); both wheel versions follow
  it (test-enforced). The members pin `hatchling==1.33.0` and ship memfw's
  `LICENSE` and `NOTICE`. CI pins `actions/*` and `setup-uv` to commit SHAs,
  pins uv, and runs with `permissions: contents: read`.
- `tests/standalone/wheel_smoke.py` runs every reference implementation through
  its contract check and a coordinator search in a venv without memfw; new CI
  job `standalone-wheels` builds both wheels and runs it.
  `tests/test_standalone_ports_wheel.py` checks the wheel file lists and the
  seam, and with `MEMFW_STANDALONE_WHEELS=1` (and `uv`) does the build, clean
  install and smoke itself.
- memfw does not depend on the new distributions; `uv.lock` gains the two
  workspace members only.

### Fixed — `two_stage` access events follow the filter

- `memory_search` `mode=two_stage` with an embedder logged one `memory_access`
  event per hybrid-provider hit before the coordinator's `FilterPolicy` ran, so
  hits the policy later dropped (privacy under `strict`, another tenant) were
  still access-logged and fed strength/tier signals. Recall providers are now
  read-only: `HybridProvider` builds `MemoryHybridRetriever` with the new
  `record_access=False` (also covering its internal FTS fallback and
  `VaultRetriever`'s new `record_access` knob), and `Runtime.recall` appends
  one `memory_access` event (`operation: two_stage_retrieve`) per hit it
  returns, after filtering.
- Warming followed the same pattern: the hybrid loop warmed a cold or stub hit
  (`tier_change`, and for a stub `memory_restore` plus the un-archived body)
  before its tenant, source and visibility checks, and `VaultRetriever` warmed
  every id before any check, so a `two_stage` search could warm or un-archive
  another tenant's or a private memory it never returned. Both retrievers take
  a new `autowarm` knob (default on); `HybridProvider` passes false, and
  `Runtime.recall` warms only the hits it returns (then logs them). The hybrid
  loop now warms only after the checks, and the retriever's legacy FTS fallback
  passes `VaultRetriever` an `admit` check, so it warms and logs only what it
  can return.
- Security change on the direct paths: `mode=hybrid`/`vector` (and the legacy
  FTS fallback) no longer warm a cold or stub memory of another tenant, or one
  the source/visibility checks drop. For the hits they return, events
  (`memory_access`, `tier_change`, `memory_restore`) are identical to before.
- Warming and access logging after the filter are best effort: a failure (for
  example a read-only `events.jsonl`) keeps the hits, sets `degraded` and adds
  the error code `access_not_recorded`; before this, such a log made
  `two_stage` raise.
- `two_stage` now logs access for its returned hits whether or not an
  embedder is configured (before, only the hybrid provider's hits were logged,
  unfiltered). `mode=fts` still logs no access; aligning it is a follow-up.
- A cold or stub hit that `two_stage` warms is marked `stale` on that call (its
  row comes from the pre-warm index row) and fresh from the next call on, as
  direct `mode=hybrid` already marks a warmed hit.
- Swap drills: the hybrid recall provider no longer skips the kit's
  byte-identical vault check; only its disposable index files are excluded, so
  `events.jsonl` and `events.state.json` are covered.

### Internal — MCP gets everything from the Runtime (A3b, A4b)

- `memfw.mcp` now imports only `memfw.ports`, `memfw.runtime` and its own
  modules: all 12 `memfw.mcp` allowlist entries are gone (`ALLOWLIST_SIZE`
  13 → 1; the root `RelatedIndex` re-export, A5, is the one left).
- Settings: `memfw.runtime.resolve_settings` (explicit values, else
  `MEMFW_APP`, `MEMFW_TENANT`, `MEMFW_ENTITY_ENABLED`,
  `MEMFW_ALLOWED_SOURCES`, and the `HttpEmbeddingProvider` from
  `MEMFW_EMBEDDING_*`) and `history_refresh_seconds` replace the parsing in
  `Gateway.__init__`; the values are the same.
- `Runtime.open_repository()` is the vault opener (refuses a missing vault,
  opens per call from the unresolved root, never keeps one); `Gateway._repo`
  and `Runtime.ensure_index` use it.
- `Runtime.search` checks the `memory_search` arguments (blank query,
  `policy`, 512-character `scope`, allowed `source`; same messages, before the
  vault is opened), then runs every mode (fts, hybrid/vector, multihop,
  two_stage, alias expansion, U2 labels) and builds the rows; that code moved
  from `memfw/mcp/tools_search.py` to `memfw/runtime/search.py` (the MCP
  server passes its `_client_message` for error texts). The MCP tool only
  parses the arguments.
- `Gateway.tenant`, `allowed_sources`, `embedder` and `entity_enabled` are
  read-only properties returning the Runtime's values.
- `Runtime.remember`, `related`, `status`, `conversation_share`,
  `history_scoped`, `history_ref_source`, `dream_run` and `staged_dreams`
  (modules `memfw/runtime/{memories,sharing,dreams}.py`) back the other tool
  groups; the capability modules load on first use, so `import memfw.runtime`
  stays light.
- Byte-identical: `mcp_all_tools` (11 variants) and `mcp_memory_search_stable`
  (73 payloads, every mode with and without an embedder, error paths included)
  match `origin/main`; the second is a new opt-in test next to the first
  (`MEMFW_ARCH_BASE_REF`).
- Tests that patch `search_multihop` now patch `memfw.runtime.search`.
  `RawHashCache`, `RAW_HASH_CACHE`, `FRESHNESS_READ_ATTEMPTS` and
  `frontmatter_version` are public in `memfw.runtime.search`; the underscore
  names in `memfw.mcp.tools_search` and `memfw.mcp.server` are deprecated
  aliases.

### Internal — swap drills: every port has two implementations (A5a)

- New `memfw.ports.reference` (stdlib only, imports only `memfw.ports`): `InMemoryRecallProvider`
  (BM25-lite), `JsonlProjector` and `MirrorProjector`, `JsonIngestor` and `MarkdownIngestor`,
  `ConcatDeriver` and `TimelineDeriver`, `KeywordClaimVerifier`, `FileClaimStager`. Not imported
  by `memfw.ports`; `register_reference()` adds the adapter specs on request, each off until
  enabled. No entry points, no change to any default output.
- The reference projectors and derivers apply core's privacy classes, never looser
  (cross-checked against `meta_from_document`): `local-private` only with
  `include_private`, `unknown` (`sensitivity:secret`, `privacy:restricted`, ...) never. Their
  front matter reader fails closed: a flow, indented or block form, or a duplicate key, under
  `tags`/`privacy`/`sensitivity` makes the file unreadable (skipped), as does a list item there
  that is empty, starts with a YAML indicator, contains `": "` or ends with `:`, a tab, a
  line break other than `\n`, or front matter that core would cut differently (it is cut
  exactly as `memfw.core.markdown_parse` does). A 46-variant evasion corpus checks it is
  never looser than core and skips every file core rejects. `MirrorProjector` removes
  stale copies; writes go through a temporary file and never follow a symlink.
- `tests/test_swap_drills.py` runs every implementation of every port (`RecallProvider`,
  `Projector`, `Ingestor`, `Deriver`, `Clock`, `IdGen`, `ClaimVerifier`, `ClaimStager`) through
  the same `memfw.ports.testing` check, and runs the coordinator with the reference recall
  provider in place of FTS (filter policy, fusion, labels and tenant isolation hold).
- `memfw.ports.staging` exposes `check_ingest_args` and `create_exclusive`, which
  `stage_candidates` now uses (same behaviour).
- The ports isolation test walks `memfw/ports` recursively and covers the new package.

### Added — context slots and MCP resources (C2)

- `memory_context(v=2, slots=[...])`: slots `core` (as before), `handoff` and `topics`,
  returned in the requested order. Default `["core"]`: the v1 and v2 outputs are
  byte-identical to before. An unknown or repeated slot, an empty or non-list `slots`, or
  `slots` with `v=1` is an error.
- `handoff`: the latest shared sessions the calling app may read (`conversation_share`
  applies, through `ConversationShare.list_sessions`/`handoff`): one item per session with
  its id, the redacted goal (at most 280 characters), the turn count and the latest turn
  refs. No app, the operator name, sharing off or `can_read: false` give an empty slot;
  hidden apps never appear. `topics`: active concepts with the number of memories the
  policy keeps that are `about`/`applies_to` them (merged concepts count for their
  target); labels and counts only, no body text.
- Slots are built in parallel, each with its own deadline (`core` 10 s, `handoff` and
  `topics` 3 s). A slot that raises, times out, is still running from an earlier call or
  returns another slot is returned empty with `degraded` (`error`, `timeout`, `busy`,
  `invalid`, `unavailable`; vault errors: `pending_recovery`, `integrity`, `not_found`,
  `vault_error`); the others are not affected. `degraded` is in `as_dict()` and
  `pack_version` only when set. Degrades are logged with the exception class only. The
  default request (`["core"]`) runs inline and keeps C1's errors byte for byte (a pending
  transaction is still the tool error, not a degraded slot).
- MCP resources `memfw://context/<slot>` (`resources/list`, `resources/read`): the JSON
  body is that slot's v=2 pack, `pack_version` included, for the same caller (app, tenant,
  sources). `?policy=compat_fts|strict` selects the policy (any other query fails closed);
  without it `topics` uses `strict`, `core` and `handoff` `compat_fts`. `initialize` now advertises `resources`. `tools/list`
  changes only by the optional `slots` property of `memory_context`; the all-tools probe
  comparison applies exactly these two changes to the base output and must then match.
- Ports: `ContextSlotProvider` (name, `build(SlotRequest) -> ContextSlot`), `SlotRequest`,
  `ContextItem` (non-memory entries) and `check_context_slot_provider` in
  `memfw.ports.testing`. `memfw.context` composes the slots and imports only core and
  ports; the Runtime adapts the conversation share and the concept catalogue
  (`memfw.runtime.context_sources`). No new allowlist entry.
- Swap drills: `ContextSlotProvider` joins the port matrix (`core`, `topics` with a fixed
  catalogue, `handoff` with a fixed session feed, all through `check_context_slot_provider`).

### Internal — MCP server split by tool group (A4a)

- `memfw/mcp/server.py` (about 1900 lines) is split into `base`, `schema`,
  `protocol` and one `tools_*` module per tool group (search, memory, context,
  history, conversations, dream). `Gateway` in `server.py` composes them; its
  methods and attributes are unchanged. A pure move: every MCP tool's output,
  `tools/list` included, is byte-identical to before (timing fields masked;
  new harness probe `mcp_all_tools`: every MCP method and all 15 tools).
- Allowlist: the `memfw.mcp` entries name the group modules that now hold each
  import; keys and site totals are unchanged. The merge-base check now counts debt per
  edge per unit: an edge's sites may move between modules of its source unit
  if its total does not grow; a new key, a larger total or an importing module
  outside the source unit still fails.
- Module-level names stay importable from `memfw.mcp.server`; tests that
  monkeypatch `DREAM_*` or `search_multihop` now patch `memfw.mcp.tools_dream`
  and `memfw.mcp.tools_search`, where the code reads them.

### Added — corroboration projection (U4)

- `memfw corroboration rebuild` writes a rebuildable `corroboration.sqlite3` at the vault
  root: per memory, the independent (app, session) pairs that mention it, from its own
  `conv:` evidence, staged conversation-worker claims (default tenant only, matched on a
  unique key of at least 4 tokens and 20 characters) and accepted experience points. Ids,
  names, counts and times only; the file is `0600`; rebuilds are byte-identical; the
  vault is only read.
- Independence rules: one count per app and session; carriers that cite the memory id,
  dream candidates naming it, mentions after a session-scoped injection event, generated
  provenance, and apps hidden or opted out under `conversation_share` do not count.
- `memfw corroboration show ID --as-app APP` (and `memfw.corroboration.corroboration_for`)
  trim the answer to the apps `APP` may read; hidden apps never appear. Default off:
  nothing else reads the projection and no existing output changes. Not on MCP yet.
  See `docs/epistemic-and-experience.md`.

### Added — recall shows "unknown" (U2)

- MCP `memory_search` marks hits that an unresolved open question is about:
  `open_question:<id>` when a visible open question shares an `about` concept
  with the hit, and `conflicted` when one lists the hit in its `conflicts`.
  Only questions with no `resolved_by`, no `valid_to`, not superseded and kept
  by the call's filter policy count, so a question in another tenant or one the
  policy drops (for example a private one under `policy=strict`) never appears
  in a label.
- `mode=two_stage` appends them to `recall_labels`. The other modes take a new
  `labels` argument (default `false`); with `labels: true` every row has
  `recall_labels`. Default output of every mode is unchanged, and `two_stage`
  is unchanged when no visible open question exists.
- The `memory_search` description tells agents that a hit of type
  `open-question`, or one labelled `open_question:*` or `conflicted`, means the
  answer is unknown: say so rather than guess.
- A question with `valid_to` set is never shown, even for an `as_of` before
  that instant (conservative). `scope` changes no label: as in `mode=fts` it
  only selects scoped alias labels, and labels match `about` concept ids. The
  labels are judged at the same instant as the coordinator's filter.
- Cost: candidate questions come from the search index (`memory_access`, type
  `open-question`, the caller's tenant), and only those files are read and
  judged from the vault document; a scan of `memories/` is the fallback when
  the index cannot be read. A page with no rows reads nothing.
- Deferred: attaching an anchor's open questions to the `memory_context` pack
  (iteration C, default off) is not part of this change.
- `memfw.recall.open_question_labels` / `OpenQuestionIndex` (pure),
  `memfw.recall.builtin.open_question_index` (the per-call vault builder) and
  `Runtime.open_question_labels`.

### Fixed — budget enforcement keeps live supersede chains

- Budget/policy enforcement with `forget_action: hard` never deletes a live
  supersede chain. A record is a chain member when its `superseded_by` names a
  memory that still exists, or when such a record names it; for
  `a-old -> z-new` both are kept. A chain whose successor has been cooled to a
  cold stub is still live and still protected. Before, `fifo`, `lru`, `decay` and
  `salience` could delete `a-old` (losing it for `as_of` queries and
  `.history` reconstruction), or delete the head `z-new` and leave `a-old` as
  an orphan. Chain members are retained with the decision reason
  `protected_history` and still count toward usage, so the policy moves on to
  other records. This applies in body and total budget modes and to
  `memfw forget run --action hard`.
- Plain expiry is not protected: a record with `valid_to` set (past or
  future) and no live successor stays an ordinary eviction candidate.
- When only chain members (and anchors) are left in scope and the budget is
  still over, the result is unmet with the new reason code `history_floor`, a
  `budget_unsatisfiable` event, and the new `blocking_history_ids` field
  (filled only for `history_floor`). In body mode, a run blocked by anchors
  still reports `anchor_floor`, even when chain members also block; in total
  mode, `history_floor` is reported once every remaining in-scope non-anchor
  record is a chain member. Dry runs report the same floor from the plan.
  Other reasons are chosen exactly as before (in total mode with
  `budget_scope: hot`, only the `history_floor` check looks at in-scope
  records).
  `proposal_stats` gains `history_retained` and `history_floor_unmet`.
- Still allowed: an explicit `memfw delete` / `Repository.delete`, an
  approved merge and an approved forget proposal can remove a chain member.
  Soft forgetting is unchanged (the cold archive keeps the original bytes).
  Plans for vaults without live chains are byte-identical to before.
  `Policy.plan` takes a new keyword `protected_history_ids` (default empty);
  `memfw.policies.live_chain_ids` computes it.

### Internal — library-to-CLI edges and `okf -> capture` removed (A2b)

CLI output is unchanged: `memfw okf import` (dry run, `--apply`, re-import,
rollback when a publish fails, a refused bundle, a missing vault),
`memfw capture simulate` (seeded and unseeded), `memfw capture confirm`
(list, dry run, keep/discard apply, bad choice, missing vault, pending
transaction) and `memfw review` plus the review sub-app (`list`, `decide`,
`apply`, `batch`) give the same output and vault bytes as the previous commit
(checked side by side with injected `--now`/`--id-seed`). The last four A2
allowlist entries are gone (17 -> 13), so A2 is done:

- `capture -> cli`, `curation.review_cli -> cli`: the vault opener moved from
  `memfw.cli._repo` into `memfw.core.repository.open_vault` (same checks and
  messages). It takes `clock`, `id_factory` and the exception type as
  parameters and reads no process-wide state; the CLI passes
  `typer.BadParameter` and the `--now` / `--id-seed` overrides.
  `memfw capture confirm` and `memfw review` use it directly;
  `memfw.cli._repo` stays as an alias.
- `capture.cli -> cli`: the `--now` / `--id-seed` overrides moved from the
  `memfw.cli._NOW` / `_ID_SEED` globals into `memfw.core.invocation`
  (`set_invocation`, `injected_now`, `injected_id_seed`, `id_factory`; stdlib
  only; `clock()` wraps `--now`). The overrides are CLI-only: the root
  callback records them there and CLI commands pass them explicitly; library
  code takes a clock and id factory instead. `memfw.cli._id_factory` stays as
  an alias. The `memfw.cli._NOW` / `_ID_SEED` globals are removed.
- `okf -> capture`: the candidate staging writer moved from
  `memfw.capture.staging` to `memfw.storage.candidate_staging`, and the
  candidate file reader (`read_candidate`, `candidate_is_expired`,
  `staged_candidate_paths`, ...) from `memfw.capture.review` to
  `memfw.storage.candidate_files`. The OKF importer imports them from storage.
  `memfw.capture.staging` and `memfw.capture.review` re-export the same
  objects; `list_staged_candidates` (and its logger name) stays in
  `memfw.capture.review`. The importer does not use
  `memfw.ports.staging.stage_candidates`: that contract writes JSON under
  `_candidates/<ingestor>/`, while OKF candidates are Markdown under
  `_candidates/remember/` that `memfw candidate-apply` reads.
- Unchanged, noted here: `memfw okf export` and `memfw okf import` ignore
  `--now`; the bundle's generated stamp and a staged candidate's `created_at`
  use the wall clock, as before.

### Internal — composition root, recall slice (A3a)

- New `memfw.runtime` (layer L4): `build_runtime(...) -> Runtime`, one Runtime per Gateway.
  `Runtime.recall` now owns the `memory_search mode=two_stage` wiring the MCP server built
  inline (built-in providers, resolvers, `compat_fts`/`strict` filter policy, the
  `InflightRegistry` (one per Runtime), the coordinator call); the server gets recall only
  from `Gateway.runtime`. `Runtime.recall` accepts exactly `compat_fts` or `strict` and
  raises `ValueError` on any other policy (the MCP checks and messages are unchanged). `Runtime.root`
  is the configured (unresolved) path; `recall` and `ensure_index` take the caller's open
  `Repository`, so a symlinked or relative vault root is followed per call by every mode, as
  before. `Runtime.ensure_index()` without a repository refuses a missing vault (never creates
  one). The two_stage timeouts are `Runtime` parameters
  (defaults 3 s per provider, 4 s total). The index staleness check moved to
  `memfw.runtime.ensure_search_index` / `Runtime.ensure_index`, still run before the
  coordinator's deadline. Callers sharing one Runtime share its in-flight slots per provider
  name, so a hung provider shows as `busy` across tools. The test seam
  `_two_stage_providers` moved from `Gateway` to `Runtime`. `memory_search` output is
  byte-identical for every mode except timing fields.
- Architecture guard: `memfw.runtime` is mapped to `L4-runtime`, `memfw.mcp` may import
  `memfw.ports` and `memfw.runtime`, and the allowlist drops `memfw.mcp -> memfw.recall` and
  `memfw.mcp -> memfw.recall.builtin` (25 to 23 entries). Remaining A3 work is listed in
  `docs/architecture.md`.

### Fixed — recall privacy tags fail closed (security)

- `memfw.recall.builtin.meta_from_document` recognised only the exact, lower-case `sensitivity:private` tag, so under `policy=strict` (`memory_search mode=two_stage`) a memory tagged `Sensitivity:Private`, `sensitivity:local-private` or `sensitivity:secret` was kept. It now classes `sensitivity:*` tags exactly like the projection (`tag_privacy_class`): any case, only `sensitivity:private` is `local-private`, any other value is `unknown`, and both are dropped without clearance. `privacy:` and `lifecycle:` tag prefixes are matched in any case too, and with several such tags the strictest wins instead of the first (privacy: unknown > local-private > none; lifecycle: retired > superseded > other non-active > active), so tag order or case can never widen access. Before, `privacy:none` followed by `privacy:local-private` was kept under `strict`. `MemoryMeta` gains an optional `sensitivity_class`; callers that set only `sensitivity_private` behave as before. `policy=compat_fts` does not check privacy, so its output is unchanged.


### Fixed — body lookup parses only hash matches (performance)

- `_current_body_by_hash` and the archive lookup compared the body hash only after YAML-parsing each file, so every write parsed up to the whole vault and the cost depended on the filesystem's directory order (a perf guard passed on macOS and failed on Linux CI with 109 parses). They now hash first and parse only a matching file; the result is the same first file in glob order that both matches and parses. A non-matching file with invalid UTF-8 no longer raises; a matching one is skipped like any file that fails to parse. A delete in a 200-memory vault now parses 6 files in any directory order (was 6–204).

### Internal — cycles broken in the kernel and between capabilities (A2a)

CLI output is unchanged: `memfw stats`, `memfw cold-archive` / `cold-restore`,
capture stage crash recovery (`Repository.recover_pending`), `memfw handoff`
(JSON and Markdown, with and without `--summarize`), `memfw conversations
worker` (report and staged dream candidates) and `memfw dream skills
--from-queue` give the same bytes as the previous commit (checked side by
side; wall-clock stamps and run ids aside). Six allowlist entries are gone
(23 -> 17):

- `storage -> curation`, `stats -> curation`: the cold-stub body read
  (`_with_archived_body`) moved from `memfw.curation.engine` into
  `memfw.storage.with_archived_body` (next to the cold archive writer);
  `curation.engine._with_archived_body` stays as an alias.
- `storage -> capture`: the capture candidate WAL (`CaptureCandidate`, the
  record reader, pack decompression and the pending-append recovery) moved into
  `memfw.storage.capture_stage`, so `recover_pending` no longer imports the
  capture package. `memfw.capture` re-exports them under the old names.
- `handoff -> conversations`: the transcript read interface and its text
  guards (`ConversationSource`, `SessionInfo`, `Turn`, `safe_text`, the
  timestamp keys, `goal_text`, the private-location guard) moved from
  `memfw.conversations.store` into `memfw.history.transcripts`, next to the
  store it reads; `memfw.conversations.store` re-exports them unchanged. The
  handoff summarizer gets its backend loader injected: `memfw handoff` passes
  `memfw.conversations.backends.load_backend`; calling
  `memfw.handoff.build_pack(..., summarize_spec=...)` from Python now needs
  `loader=` (it raises `SummarizeError` without one).
- `conversations -> dream`: new stdlib-only ports `memfw.ports.claims`
  (`ClaimVerifier`, `ClaimStager`, `StagedClaim`, `ClaimEvidence`) with
  contract checks `memfw.ports.testing.check_claim_verifier` /
  `check_claim_stager`. The worker verifies and stages claims through them;
  `memfw.dream.claims` (`DreamClaimVerifier`, `DreamClaimStager`) implements
  them and `memfw conversations worker` injects them. `ConversationWorker` /
  `open_worker` with a vault now refuse to start without a stager and a
  verifier (or judge).
- `dream -> conversations`: `memfw.dream.skills.queue` reads the worker's
  episode queue through an `EpisodeFeed` protocol;
  `memfw.conversations.feed.WorkerEpisodeFeed` implements it and
  `memfw dream skills --from-queue` injects it. `run_skills(...,
  options=SkillOptions(from_queue=True))` from Python needs `episode_feed=`.

### Added — architecture guards (A0)

- `tests/test_architecture_layers.py`: every `memfw` module is placed in a layer
  (`tests/architecture/layers.py`); upward imports (including through root
  re-exports and memfw module names held in strings), unlisted same-layer
  imports, library references to `scripts/`, unreadable loader calls and new
  cycles fail the build. A new top-level module that is not in the map fails too.
- `tests/architecture/allowlist.py`: the 25 violations present today with their
  exact import sites, each naming the step (A1–A5) that removes it. The list can
  only shrink: new sites, stale entries or sites, and growth against the
  merge-base (new keys, per-module sites, totals) fail. CI checks out full
  history (`fetch-depth: 0`) so that comparison runs.
- `memfw.ports`: `Clock` and `IdGen` protocols with `SystemClock` (wall clock,
  never returns an earlier time), `FixedClock`,
  `UuidIdGen` and `SeededIdGen`; `memfw.ports.testing.check_clock` and
  `check_id_gen`. Core does not use them yet (A3).
- `tests/harness/byte_identical.py`: run a probe on a git ref and on the working
  tree (or another ref) and diff the output; self-tested with MCP `memory_search`.
- `docs/architecture.md`.

### Added — `ContextPack` contract and `memory_context` v2 (C1)

- `memfw.ports.context` (stdlib only): `ContextEntry`, `ContextSlot` and `ContextPack`,
  frozen and validated like the other port types. `pack_version` is a sha256 over the
  policy name and each entry's id, version, content hash and carried length (never body
  text, titles or queries); `pack_version_payload` returns the exact bytes. The contract
  kit gains `check_context_pack`.
- New capability package `memfw.context` (L3, in the A0 layer map) builds the `core`
  slot; it imports only core and ports, and the visibility filter is injected.
  `memfw.runtime` composes it (`Runtime.context_keep`, `context_v1`, `context_pack`;
  strict uses the recall `FilterPolicy`, fail closed on an unknown policy). MCP
  `memory_context` only parses, asks the Runtime and serialises; no allowlist entry.
- MCP `memory_context` takes optional `v` (1 default, or 2) and `policy` (`compat_fts`
  default, or `strict`; v=2 only). Without them the payload is byte-identical to before
  (checked against the previous release on fixture vaults). `v=2` returns a `ContextPack`
  with one `core` slot, each entry's `version` and `content_hash`, and `overflow` /
  `truncated_ids` naming the memories that did not fit. `strict` filters through the recall
  `FilterPolicy`: no `local-private` or unrecognised-privacy memories, no retired,
  superseded, expired or archived ones. See `docs/ports-and-recall.md` §4.2.
- v2 builds each entry from a single read of its file (body, version and hash agree) and
  reports `skipped` for memories it cannot represent (e.g. a hand-placed file whose id is
  outside the memory id pattern) instead of failing.
- New errors for v1 callers: `policy` other than `compat_fts`, or `v` not the integer 1 or 2,
  used to be ignored and now fail.

### Fixed — tenant isolation on supersede (security)

- `supersede` (API and CLI) writes the replacement in the predecessor's
  tenant. Before, it was always written in the default tenant `""`: visible to
  untenanted callers and invisible to its owner. The replacement now also keeps
  `layer`, `tier`, `type`, `related`, `about`, `applies_to`, `anchor` and
  `manually_marked`; `status` resets to `unconfirmed` and access statistics,
  `summary`, validity and archive fields start fresh (the full table is in the
  `Repository.supersede` docstring). `group_key` is deliberately not inherited:
  budget consolidation would group the replacement with its superseded
  predecessor, keep the predecessor and plan the current replacement for
  forgetting. A new `overrides` argument sets inherited fields (and
  `group_key`), never `tenant`.
- Because `tier` is inherited, superseding a cold-archived stub gives a
  replacement with `tier: cold` that is not a stub (it carries the new body).
  Soft forget, which cools hot memories, therefore no longer picks it.
- A reviewed merge refuses duplicates from a tenant other than the
  representative's, since it copies their bodies into the representative.
- Vaults may already hold replacements written in tenant `""`. `fsck` reports
  each one as `supersede_scope_mismatch` (the replacement's tenant differs from
  its predecessor's) and does not rewrite it. Any later replacement of such a
  memory inherited the wrong tenant too, so the message lists every downstream
  id of the chain: fix them all, for example by setting `tenant` with
  `Repository.update`. A deliberate tenant move with `update` on a replacement
  is reported the same way; there is no acknowledgement for it yet.

### Fixed — vault integrity

- Frontmatter ends only at a closing `---` line, so a tag, title or summary
  ending in `---` no longer truncates the frontmatter on read (and an update no
  longer persists the damage). 0.1.x files still parse → render byte-identical.
- `rollback` restores every document field of the target version except `id`,
  `created_at`, `recorded_at`, `version` and `updated_at` (previously `type`,
  `tenant`, `related`, validity, `superseded_by`, `status`, `evidence`,
  `epistemic`, `causal`, `causal_record`, `limitations` and `experience` were
  dropped). A human rollback counts as a human decision at the epistemic gate.
- `delete` prunes `.history/bodies/` objects, so forgotten text no longer stays
  on disk.
- A body object shared with another memory stays recoverable after that memory
  is cold-archived; archived-body lookup also searches other archive members
  by hash.
- `superseded_by` must name an existing memory other than itself and must not
  form a cycle; `delete` clears back-references to the deleted memory; `fsck`
  reports `dangling_superseded_by` and `cyclic_superseded_by`.
- A missing `events.jsonl` while committed state still expects events raises
  `IntegrityError` on read and append instead of reading as empty /
  `FileNotFoundError`.
- `events()` enforces `catalog_hash` from `events.state.json`; the append
  cursor no longer reseeds over a mismatched catalog. New archived summary rows
  carry the original `event_hash` and a full-event digest and are re-verified
  on read; older rows without the digest still load but must match
  `catalog_hash`.
- Archived event summaries keep `storage`, `after_config_hash`,
  `before_config_hash` and `target_snapshot_hash_mode`, which recovery and
  proposal staleness checks read.
- Rollback onto a version whose `superseded_by` names a since-deleted memory
  fails with an error that says so and suggests clearing `superseded_by`.
- The cleanup `delete` runs after its DELETE event commits (body-object
  pruning, clearing `superseded_by` back-references) contains failures per
  step and per reference; `fsck` re-runs it and reports
  `deleted_superseded_by_cleared`.

### Compatibility

- **No downgrade after compaction.** `summary_hash` on archived event
  summaries now also covers `original_event_digest` and `lossless`. Once this
  version compacts a vault's event log, memfw ≤ 0.2.0 can no longer read that
  log. Vaults that were never compacted by this version stay readable by 0.2.0.
- **`open_question` is new frontmatter.** memfw 0.2.0 reads an open-question
  file without error, keeps `type: open-question`, and lists `open_question` in
  `ignored_keys`; a write by 0.2.0 drops the block, after which `fsck`
  reports `open_question_missing_block` and a person can restore the block
  with `memfw update ID --question … [--conflicts …]`. Files without the block
  keep their bytes.

### Breaking for memfw-http/2 clients

- `/related` without a `tenant` now only sees empty-tenant memories: asking
  about a tenanted memory returns 404, and neighbours from other tenants are
  dropped. Clients must send the tenant they read (S1).
- `/stage` with an existing `proposal_id` but different content (title, tags,
  related, tenant or source) returns 409 `conflict` instead of
  `duplicate: true`; an identical resubmission is still a duplicate (S8).
- Conductor's federation client already handles both: a 404 from `/related`
  is an empty neighbour set and a 409 from `/stage` is a conflict.

### Security

- Readonly service `/related` compares tenants exactly, the empty tenant
  included, and always scopes edge neighbours by tenant, so an untenanted
  request no longer learns other tenants' ids, titles or existence (S1).
- MCP `memory_get`, `memory_related` and `memory_context` enforce the bound
  tenant and `MEMFW_ALLOWED_SOURCES`; FTS search filters sources in SQL
  before the page limit; `memory_status` counts only visible memories (S2).
- MCP history tools (`history_list`, `history_search`, `history_read`) honour
  `conversation_optout`, `readable: false` and the caller's `can_read`;
  `history_list` stats count only the sources the caller may see (S9).
- Concept errors name a vault-relative path; the service and MCP send clients
  a fixed message and log details to stderr (S4).
- The service bind guard resolves the host with `AI_PASSIVE` and refuses any
  unspecified address (`""`, `0`, `0.0`, `000.0.0.0`, `::`) (S5).
- `/stage` applies the bound `MEMFW_TENANT` (default bound tenant, foreign
  tenant → 403) (S6), and a resubmitted `proposal_id` with different
  title/tags/related/tenant/source is a 409 conflict instead of a silent
  duplicate (S8).
- Incremental transcript refresh resumes from the parser state saved before a
  partial trailing line, so redaction context (a password after
  `Enter password:`), line numbers and windows match a full rebuild (I1).

### Fixed — budget consolidation scope

- `consolidate_then_forget` groups memories only within one tenant: a memory
  is no longer consolidated away or forgotten because another tenant holds the
  same body or `group_key`.
- Historical records (`valid_to` or `superseded_by` set) join no consolidation
  group. Before, a supersede that kept the body grouped old and new versions,
  the old one won as representative, and the plan listed the current version
  as forgotten. `run_forget` never applies consolidation `forgotten_ids`
  directly, so the harm was a misleading plan plus a pending merge review
  proposal with `disposition: delete` against the current version, which an
  approval would have applied. Budget-triggered merge review now skips any
  pair that names a historical record; the judge still sees every document,
  so existing review proposal ids do not change. The other policies (`fifo`,
  `lru`, `decay`, `salience`) rank each record on its own and keep their
  behaviour, including cooling or deleting historical records under budget
  pressure.
- Agent merge proposals (`find_near_duplicates`, mock, live and local MLX)
  stay within one tenant; a provider pair that spans tenants is dropped (review
  refuses cross-tenant merges) and counted in the judge's
  `dropped_cross_tenant_pairs`, with a debug log line that carries no memory
  text.
- Plans for single-tenant vaults without historical duplicates or a shared
  `group_key` with a historical record are unchanged.

### Fixed — service, MCP and index

- A stale memory index is reported as `degraded: true` with
  `errors: ["index_stale"]` instead of a silent empty or unfiltered result (S3).
- MCP `memory_search` rejects a non-boolean `include_history` such as
  `"false"` (S7).
- Queries made only of terms under three characters (`AI ML`, `数据 迁移`)
  match on trigram indexes (memory index, service, notes, history) through an
  `instr` clause merged after FTS hits; lowercase English stopwords such as
  `is` and `of` are skipped there so they add no noise (I3).
- The MCP index reindexes when memory files are added with an older mtime or
  deleted outside memfw; multihop drops hits whose file is gone (I4).
- Multihop, hybrid and `MemoryIndex.search`/`search_many`/`ranked_search`
  treat `superseded_by` without `valid_to` as history (I5).
- Notes: deleting a note without vector tables no longer raises (I2); a
  changed embedder or dimension rebuilds vectors (I6); `path_prefix`/`since`
  filters apply before the candidate cap (I7); the build-time FTS tokenizer is
  recorded and used at query time (I8); tags with spaces survive (new
  `tags_json` column) and a reranked result is no longer marked degraded (I10).
- Code retrieval matches the ignore list against repo-relative paths,
  updates embeddings by row, and resolves recent files against the repo
  root (I9).

### Fixed — CLI, OKF export and candidates

- `okf export --force` refuses an output that is the vault, contains it or
  sits inside it, comparing by file identity (`st_dev`/`st_ino`) so symlinks
  and a case-insensitive file system cannot disguise the vault; the same check
  covers the `.tmp` scratch and backup paths. It replaces only a directory whose
  `manifest.json` was written by memfw-okf-export. Back-to-back exports in the
  same second get unique backup names, a failed export leaves no `.tmp`,
  `okf export .` works, and the refusal names `--force`; the CLI reports these
  as usage errors instead of tracebacks. The reported bundle path keeps the
  spelling you gave.
- `conversations schedule --print` fills plist placeholders in one pass, so a
  value containing a placeholder name is not expanded again; `--bin` defaults
  to the absolute path of the running `memfw` (failing clearly when none is
  found); the command reminds you to create the log directory, which launchd
  does not do.
- Candidates: a blank `proposal_id` is refused as `missing_proposal_id` (with
  the `/stage` advice) and a non-string one (YAML `false`) as
  `invalid_proposal_id`, instead of being applied; an unknown related id is a
  clean error.
- `memfw candidates` skips tampered, unreadable or unparseable candidate
  files and any path that resolves outside the vault (a symlinked file or a
  symlinked `_candidates/remember` directory), and lists them under `skipped`,
  instead of failing the whole listing; `candidates-expire` never writes
  through such a directory.
- `approve-proposal --dry-run` runs the same check as the approval
  (`Repository.check_proposal_approval`): the proposal exists, is undecided,
  matches the payload hash, is not stale and its changes would apply, instead
  of always reporting `payload_valid`. `record-proposal` refuses an invalid
  `layer`/`tier` or changes that do not make a valid memory, so a human
  decision is never written for a proposal that cannot apply, and its
  `--dry-run` runs exactly the real run's checks (`Repository.check_proposal`).
- `supersede`, `layer-set`, `cold-archive --apply` with no cold memories,
  `record-proposal` / `approve-proposal` with non-object or unsupported
  payloads, and `concepts import-seed` with a missing or malformed file exit
  with a usage error instead of a traceback.
- `record-proposal` refuses a proposal for an unknown memory before appending
  an event, and `rollback --dry-run` fails on an unknown event like the real
  run.
- `memfw eval causal` works from an installed wheel: its fixtures ship as
  package data under `memfw/eval_data/causal_eval/`.

### Conversation store and readers (fixes)

- Ingest no longer rolls back a session holding a lone UTF-16 surrogate:
  every text field is scrubbed to U+FFFD before it is written, so the session
  stores and the labels re-label pass completes.
- The same session under two roots (a Worker home mirroring it) is no longer
  lost when one copy shrinks: the new `conversation_turn_locators` table
  records which locators hold each turn, and a turn is dropped only when no
  locator holds it. Schema 2; an existing store is migrated on open (ownership
  backfilled, cursors cleared, so every session is re-read once).
- The schema 1 -> 2 migration runs in one `BEGIN IMMEDIATE` transaction and is
  decided by `schema_version`, so a crash mid-migration rolls back and the next
  open retries. Every open also reconciles ownership rows with turns (stores
  touched by older code): missing rows are backfilled, orphans removed.
- Upgrade note: the conversation worker re-processes every session once after
  upgrading (the session fingerprint includes `updated_at`, now UTC-normalised).
- Upgrade note: readers now skip a store whose data directory is a symlink that
  resolves outside the store root (previously followed); a warning is logged
  naming the path. Point the root at the real directory to read it.
- Goal extraction also strips `<ide_opened_file>`, `<ide_selection>` and
  `<user-prompt-submit-hook>` blocks; sort keys accept nanosecond and
  seconds-less `Z` timestamps.
- A session that re-reads empty although rows exist (emptied file, rewrite)
  is retried at most 3 times for the same fingerprint, then kept as stored
  (`sessions_stale`) instead of staying busy forever. A session file over the
  reader's size limit raises `SessionTooLarge` and keeps its rows
  (`sessions_too_large`).
- Timestamps with a UTC offset are stored as UTC `...Z`; the adapter's
  `since` filter and ordering compare in UTC, including rows stored before.
- Readers survive one malformed field: unhashable `type` values (DeepSeek,
  Kimi, Grok, StepFun), out-of-range numeric timestamps, a bad `file://` URI
  (Antigravity), non-list Gemini `toolCalls`/`$patch` values. JSONL reading
  strips a UTF-8 BOM and is linear in the line count. Symlinked store
  directories that resolve outside the root (Cursor IDE, GLM, OpenCode) are
  skipped. Antigravity offsets no longer collide (parser version 2).
- Non-UTF-8 session file names hash via `os.fsencode`.
- Handoff and share packs: recent turns come from the session's tail, the goal
  is the first user turn with content after harness-injected blocks are
  stripped, and a redacted cwd skips git with a note in `system.notes`.
- The conversation worker no longer treats a session without timestamps as
  idle on first sight; it waits `idle_minutes` after it last saw it change.

### Added

- `type: open-question` memories with an `open_question` block (`question`,
  `conflicts`, `missing`, `resolved_by`): what is unknown and which memories
  conflict on it. The shared write gate refuses `epistemic`, a causal grade,
  `causal_record` and `experience` on them, and refuses `conflicts` that are
  missing, in another tenant, or the question itself. Creating one, changing
  `type` to or from it, and resolving or reopening it need a human or an
  approved proposal. `Repository.resolve_open_question` sets `resolved_by` and
  `valid_to` in place and keeps the file. `fsck` reports `open_question_*`
  findings. `Repository.add` accepts `about` and `open_question`; agent
  `update` proposals accept `open_question` (and `valid_to` only with it). OKF
  export carries the type and block in the `memfw:` envelope. See
  `docs/epistemic-and-experience.md`.
- `memfw okf import <bundle> --root <vault> [--dry-run/--apply] [--json]`: an
  OKF Ingestor that path-checks and validates the bundle, then stages each
  concept as a candidate under `_candidates/remember/` (never the vault) with a
  deterministic `proposal_id` and `source: okf:<bundle-name>`. Re-import is
  idempotent; concepts already in the vault are reported as duplicates.
  The bundle is read once through `O_NOFOLLOW` directory descriptors;
  symlinks leaving it, non-regular files, non-UTF-8 Markdown, concepts over
  64 KiB and YAML anchors/aliases refuse the whole bundle. Staging is
  all-or-nothing. See `docs/okf.md`.

### Changed

- The candidate staging writer moved from `memfw.mcp.server` to
  `memfw.capture.staging` so `memory_remember` and `okf import` share it; the
  candidate file `memory_remember` writes is unchanged.

### Recall projection

R6 PR-1: the backend-neutral recall projection, documented in
`docs/qmd-projection.md`. memfw contains no QMD code; it couples to a recall
backend only through exported files and the `resolve` interface.

- `memfw projection export` writes one Markdown file per projectable memory,
  `manifest.json`, `delta.json` and `export-failures.jsonl` into a new
  `tree-<UTC stamp>-<sha8>` generation (staging directory + rename, files
  `0600`). With an unchanged content head, policy and lifecycle-source status
  it returns `no_change_fast_path` and writes nothing. The caller owns the
  `current` symlink and any delta queue.
- Projection policy file (v1 default; v2 adds `epistemic`/`causal`), validated
  strictly: unknown keys are rejected, and `tenant_map`, `join_key` and
  `label_line_version` accept only `identity`, `fleet_path` and `1`.
- `memfw resolve --ids-stdin` maps backend hits (ids, `memories/<id>.md` paths
  with any prefix, `<id>\t<title>` lines; at most 50 per call) to the
  authoritative memfw metadata and the vault body (`memfw-resolve-v1`).
- One shared `join_meta()` (`fleet_path` tag ↔ lifecycle-source `path`, with
  the `f`+12-hex id check), stricter-wins privacy classification, and the
  fail-closed `filter_resolved()` filter matrix for the two-stage consumer
  that comes next (PR-2a).
- `memfw index search --query-stdin` reads the query from stdin, so it stays
  out of argv and sudo logs.
- Fail-closed hardening: `sensitivity:*` tags other than `sensitivity:private`
  classify as `unknown`; resolve staleness uses parsed `updated_at` (an
  unparseable file → `stale`); unjoined resolve entries carry only id and join
  outcome; resolve stdin capped (1 MiB, 4 KiB lines); export cleans up its
  staging directory on failure and creates new `--out` parents `0700`.
- Opt-in `projection export --skip-privacy unknown,local-private` (policy
  `skip_privacy`); by default every privacy class is projected, which is safe
  only while the backend is reachable solely through memfw.
- `memfw.core.markdown_parse.parse_memory_markdown()`: the storage-free parser
  the projection module depends on (the storage mixin now delegates to it).
- No change to existing command output: `index search` default and
  `--dry-run` output are unchanged, and every new command is read-only on the
  vault.

### Compat framework: ports and recall coordinator

- New `memfw.ports`: the four port protocols (`RecallProvider`, `Projector`,
  `Ingestor`, `Deriver`), their frozen value types, reference staging under
  `_candidates/`, an adapter registry (`memfw.adapters` entry points plus
  `register()`; discovery imports nothing, an adapter is imported only once
  enabled in config, and a missing dependency or failing import reports it
  unavailable instead of raising), atomic content-addressed staging,
  and a contract-test kit, `memfw.ports.testing`. The package imports only
  the standard library, so it can ship as a standalone distribution.
- New `memfw.recall`: a coordinator that runs route → parallel recall
  (bounded workers for `available()`, `search()` and resolvers under one
  deadline, a per-provider in-flight limit so a hung adapter holds one
  thread, and a failing provider is marked degraded) →
  resolve → fail-closed policy filter (tenant, privacy clearance defaulting
  to `none`, `unknown` always dropped, validity, supersession, lifecycle,
  status, sources) → weighted
  RRF → labels → metrics. Metrics never contain the query.
  `memfw.recall.builtin` holds the vault resolver and the FTS, hybrid and
  multihop providers. It wraps the existing code without changing it.
- MCP `memory_search` gains the opt-in `mode=two_stage`: FTS (plus hybrid when
  an embedder is configured) through the coordinator, with a `policy` of
  `compat_fts` (default) or `strict` (adds privacy, status, lifecycle, archive
  and strict validity checks). Without an embedder, `compat_fts` returns the
  same rows as `mode=fts` (ids, order, freshness fields; the score is the fused
  one). Rows add `providers` and `recall_labels`; the payload adds `recall` and
  `recall_metrics` (no query or body text). Query and `as_of` rules and errors
  match `mode=fts`; 3 s per provider, 4 s in total; one in-flight registry per
  gateway, so a hung provider holds one thread. No ontology alias expansion in
  this mode yet. Not wired into HTTP or the CLI. See
  `docs/ports-and-recall.md` §4.1.
- **Behaviour change:** `memory_search` with `policy` other than `compat_fts`
  and a mode other than `two_stage` is now an error, as is a non-string
  `policy`. Without `policy` (or with `null` or `""`, both read as the
  default), every other mode and the default are byte-identical to before.
- `Coordinator(..., inflight=InflightRegistry())` shares in-flight counts
  between coordinators; `FtsProvider` and `HybridProvider` take an optional
  `observe(page_items, payloads)` hook for in-process callers.

### Changed — readonly read path moves into the library (A1)

Search results are unchanged: HTTP `/search` and `/related`, MCP
`memory_search` in every mode and the recall `FtsProvider` return the same
JSON as the previous commit (checked side by side, timing fields aside).
What changes is where the code lives, how the HTTP script finds it, and the
names `shared_readonly()` exposes.

- The read side of `scripts/memfw_readonly_service.py` (query and `as_of`
  rules, `ServiceError`, the FTS `search_vault` path, document helpers) is now
  the public module `memfw.index.readonly`; `read_path.py` moved to
  `memfw.index.read_path`. Library code no longer loads the script by file
  path. MCP `mode=two_stage` calls the public `check_query_text` and
  `normalise_as_of` instead of the script's private helpers.
- `scripts/memfw_readonly_service.py` keeps the HTTP layer, `/related`,
  `/stage` and the CLI, and re-exports every name it exported before. It loads
  the read path by file, first match wins: `readonly.py` beside the script,
  then the checkout's `src/memfw/index/readonly.py`, then the installed
  `memfw` package. Loading imports neither `memfw.index` nor jieba (`memfw` is
  still imported lazily for a unicode61 index or alias expansion). The service
  logs the chosen file at startup.
- **Deploy:** a standalone service directory needs three files from one
  revision: the script, `readonly.py` and `read_path.py` (see
  `docs/READONLY-SERVICE-UPGRADE.md`). With only the script and no installed
  `memfw` it exits with an `ImportError` naming the missing files instead of
  `No module named 'memfw'`.
- **Behaviour change:** `memfw.memory_hybrid.shared_readonly()` remains but
  returns `memfw.index.readonly`, a module whose helpers have public names
  (`bad_request`, `internal_error`, `unsupported_query`, `normalise_as_of`,
  `read_metadata`, `iso_string`, `optional_text`, `recorded_at_text`,
  `document_payload`, `has_table`, `fts_query_terms`, `quoted_or`,
  `fts_query`). The old private names (`_bad_request`, `_metadata`,
  `_optional`, `_recorded_at`, `_iso_string`, ...) stay as deprecated aliases
  for one release and will then be removed.
- The wheel no longer force-includes `memfw/read_path.py` (it is
  `memfw/index/read_path.py` now); it still ships
  `memfw/memfw_readonly_service.py`.
- `tests/test_no_scripts_import.py` fails if anything under `src/memfw`
  imports `scripts`, names a `scripts/` path or the service module, edits
  `sys.path` (aliases included), or calls `exec`, `site.addsitedir`,
  `SourceFileLoader` or `runpy.run_path`.

### Added — epistemic type, causal grade, experience points (R3, #32)

- Memories may carry `epistemic` (`experience`, `fact`, `judgment`,
  `inference`), `causal` (`none`, `association`, `hypothesis`, `verified`),
  `causal_record`, `limitations` and `experience`. Defaults stay off the file,
  so older memories parse and render byte-identically. `memfw add` / `update`
  take `--epistemic`, `--causal` and `--causal-record`.
- One write gate (`memfw.core.epistemic`) for add, update, proposals, the
  human approval that applies one, and dream candidate staging: `causal:
  verified` needs a non-empty estimand and identification with no untested
  assumptions, evidence outside the vault (chat or model narrative caps a
  claim at `hypothesis`), robustness or limitations, and a human writer or a
  recorded human decision. Agent and dream writes stop at `hypothesis`.
- MCP `memory_search`, `memory_get` and `memory_context` rows carry
  `epistemic` and `causal`; `memory_get` returns the whole causal record. OKF
  export carries the fields inside the `memfw:` envelope.
- Reviewed experience points: `type: experience-point` with the reviewed
  record (task, conditions, actions, evidence, review, counterexamples,
  `invalidated_when`). `memfw experience draft --from FILE [--apply]` stages a
  candidate under `_candidates/experience/` (never the vault), `memfw
  experience from-github --repo OWNER/NAME --pr N` drafts one from a merged
  pull request through `gh` (read-only), and `memfw experience invalidate ID
  --reason …` stages a pending-revision proposal. Schema:
  `docs/experience-points.md`.
- Pseudo-causality evaluation: `memfw eval causal [--json]` runs synthetic
  confounded, narrative-only and fully identified materials through the real
  write path and reports spurious promotions, false accepts and false
  rejects. See `docs/epistemic-and-experience.md` and `docs/evaluation.md`.

## [0.2.0] — 2026-11-15

The first release since the standalone core: notes, concepts, the transcript
index, the conversation store, handoff packs, dream, OKF export and the
upgrade fixes found by running this branch against a copy of a real vault.

### Storage and vault format

- `recorded_at` on memory entries, plus TTL-aware freshness; the stamp is
  written only when set, so files that predate it keep their bytes (#28).
- Verification state on entries: `status` (`unconfirmed` by default) and
  `evidence`, again written only when they differ from the default (#27).
- Unknown frontmatter keys from a newer writer are tolerated instead of
  rejecting the memory, and `list_warnings` names them; a rewrite by the
  current version drops them (#27).
- Default values of `type`, `tenant`, `related`, `valid_from`, `valid_to` and
  `superseded_by` no longer reach the file, so parse → render of a legacy
  memory is byte-identical. A file written on or after 2026-11-06 that already
  spelled them out keeps them: `parse` records which the source had and
  `render` writes them back, so a write does not change that file's content
  hash either (#33).

### Index, search and retrieval

- Per-term matching instead of one quoted phrase, for FTS5 and the
  `unicode61` fallback (#20).
- R0 evaluation harness, one shared read path, the MCP multi-hop pilot, and
  short-text expansion measured on the baseline with hybrid FTS restored (#18).
- Alias-expanded search: a concept alias reaches the memories that mention
  it, inside the same read-path gates (#24, #25).
- Retrieval traces keep full candidate hashes (#5); opt-in query-coverage
  abstention (#9); retrieval feedback and shadow tooling (#4).
- A stale index is detected and rebuilt before a search instead of failing
  with `no such table`; `--dry-run` reports `would_rebuild`. Detection reads
  the schema generation (`PRAGMA user_version`), so a later column change is
  rebuilt too (#33).
- `supersede` hands over at a single instant: the old record's `valid_to` is
  the replacement's `created_at`, so an `as_of` query never reports both
  generations as current (#33).

### Concepts and ontology

- Concepts, aliases and alias-expanded search (O1+O3) (#24).
- Scoped aliases resolve only inside their scope; alias and memory-reference
  projections are cached; unicode61 query terms are shared between the
  library and the HTTP service (#25).
- The Traditional-to-Simplified map used by alias matching comes from OpenCC
  (Apache-2.0, see `NOTICE`).

### Notes

- Section-level Markdown notes retrieval (#1).
- Notes MCP server with checkpointed indexing (#2), covered by tests and
  documented (#3).
- Notes index, code retrieval and the relatedness projection are documented
  in `docs/COMPONENTS.md`.

### History and the conversation store

- Read-only transcript layer: `memfw history list|read|search`, with a
  secret scan, safe opens and hardening against hostile nesting and huge
  files (#26).
- Conversation store with 14 app readers, per-session lineage and forks
  (#28), desktop-agent readers for M2a-2 (#29), and reader fixes for
  automated/subagent labels, model/project fill, cursor timestamps and
  forks (#31).
- Sharing rules and the worker are documented in
  `docs/conversations-share.md`.

### Handoff

- `memfw.handoff/v1` packs: build a redacted work record for the next agent,
  with size and privacy rules, exposed as a CLI command and an MCP tool
  (#30).

### Dream

- `memfw dream run`: verify-first, proposal-only consolidation, with a
  configurable judge that `vault.yaml` cannot override (#27); write-free dry
  runs and openat-style staging (#27).
- Curate and distill, including merge/supersede decisions that respect
  subjects and negation, and MCP exposure (#30); skill candidates and their
  quality filtering (#30).
- Synthetic dream evaluation cases (#21) and the evaluation data behind
  `docs/dream.md` (#22).

### OKF

- OKF v0.2 export and validation, documented in `docs/okf.md`.

### MCP and the read-only HTTP service

- The `memfw-http/2` contract v2: tenant and temporal filters in SQL before
  ranking, history/superseded inclusion, related edges, and staging that
  never touches the vault.
- `valid_until` / `superseded` accepted as input aliases (#16).
- Tenant-scoped related results, safe outbound HTTP, symlink-safe notes and a
  rerank allow-list from the memory test findings (#15).
- The read token is bound to its tenant; the judge and the stage ledger stay
  off the read path (#18).

### CLI and budget

- `memfw --version` prints the installed version, so a release smoke test can
  check what is on `PATH` without importing the package.
- `memfw budget configure|show`, `stats`, `forget run --dry-run` and
  `log verify` work on a copied vault end to end (verified in `0.2.0`).
- `index rebuild --dry-run` reports the count it would index.
- The budget keeps its `10MB` profile semantics: body-only accounting, with
  physical usage reported separately.

### Compatibility and upgrade

- Running `0.2.0` against a vault written by the deployed older release:
  parse → render was byte-identical for **every** file after #33 (before it,
  every file gained six default lines on rewrite), in both directions — files
  written after 2026-11-06 keep the default lines they already carry.
- A read-only sync script's full command surface (`import`, `index rebuild`,
  `budget configure --apply`, `budget show`, `stats`, `forget run --dry-run`
  for decay and consolidate, `log verify`) runs on a copied vault with
  `0.2.0`; `budget configure --apply` produces the same `vault.yaml` bytes.
- A full import of the whole vault succeeded with zero failures, and a second
  incremental run skipped every file (no rewrite churn).
- **After upgrading, run `memfw index rebuild` once** (or let the first search
  do it): the index is a disposable projection and is not migrated in place.

### Evaluation and documentation

- Evaluation evidence for the external-judge work: cross-LLM judging,
  MiniMax as external judge with the StepFun blocker, judge consensus and
  StepFun diagnostics (`docs/evaluation.md`, #10–#13).
- Golden-query annotation tooling: voice-assisted annotation, Typeless voice
  aliases, batch packets and import (#6–#8).
- README rewritten for newcomers (#23) and split into
  `docs/COMPONENTS.md`; per-term search and dream evaluation data (#22);
  retrieval read path and multi-hop pilot (#19); hardening summary (#17); the
  Conductor v1 federation note (#14).
- Personal paths and maintainer host names removed from the public docs
  (#23, and `6656381`).

## [0.1.1] — 2026-11-04

Fixes after the first standalone core: the portable reproducibility test now
passes in CI, and filesystem-allocation metrics are excluded from the
experiment output. Tagged as `0.1.1`; `pyproject.toml` and `__version__`
still said `0.1.0`, so this was never published as a numbered package.

## [0.1.0] — 2026-11-04

First standalone `memfw` core: the Markdown vault and hash-linked event log,
retention, the disposable FTS5 index, the CLI and the local MCP server, with
the repository extracted from the earlier Conductor tree.

## [Unreleased]

These documentation updates leave runtime defaults and the vault format unchanged.

### Fixed

- **`privacy:*` tags in `memfw resolve`** (`src/memfw/projection.py`): `resolve` now counts vault
  `privacy:*` tags (catalog-v1 §4). Before, a `privacy: public` record tagged
  `privacy:local-private` was reported as `privacy_class: none`, and `filter_resolved` released its
  body unless `MEMFW_CATALOG_ADMIT_QMD=1`. `filter_resolved` also reads the payload's own tags, so
  a payload from an older `resolve` is not released either. The projection export is unchanged.
- **Notes index `end_line`** (`src/memfw/notes/index.py`): `sections.end_line` is now the line of
  the chunk's last non-whitespace character (heading line and leading blank lines counted, every
  chunk no longer restarting at `start_line`), and a preamble is anchored on its first body line
  instead of `0`. An unchanged file whose ordered section hashes still match is updated in place
  on the next `memfw notes index`; nothing else about the index changes. Trailing blank lines
  before the next heading are not in the range.
- **Notes index section hash version** (`src/memfw/notes/index.py`): `index_versions` now
  records the section hash formula next to the frontmatter split (`section_hash` →
  `SECTION_HASH_VERSION`, `"1"`). Nothing else notices a change to the `_chunks` hash: an
  unchanged note keeps its `content_hash`, takes the early return, and keeps the hashes and line
  ranges the old formula wrote, so a section span reads `None` or the wrong lines for good. The
  first complete `memfw notes index` after upgrading re-reads every note once through the
  existing reparse path: notes whose stored hashes already match the current formula are updated
  in place (same section ids, vectors kept), the others are re-indexed in full (new note and
  section ids, re-embedded when an embedder is configured). The key is written only when a
  complete run finishes, so a partial or interrupted run leaves the notes it did not reach to be
  rebuilt next time. **Changing how `_chunks` computes a section `hash` requires bumping
  `SECTION_HASH_VERSION`**; without the bump an existing index keeps the old rows.

### Added

- **Sibling-bounded note spans** (`src/memfw/runtime/section_map.py`, `evidence.py`):
  `node_span(..., next_sibling_line=)` gives `[line_num, next_sibling_line - 1]`, and
  `locate_note_span` bounds spans by an explicit sibling line or, failing that, the next indexed
  section start or EOF. Limits: the index has no heading levels (`level` is always `0`), so the
  automatic bound is the next indexed start, not the true sibling; an explicit bound is not
  checked against a real heading anchor. See `docs/ports-and-recall.md`.
- **PageIndex `mode: walk`** (`packages/adapters/memfw-adapter-pageindex`): level-by-level tree
  search (`walk_beam`, `walk_max_depth`, `walk_scorer`, `memfw-pageindex walk`), and Markdown
  candidates carry a line locator. Opt-in with the adapter.

- [`docs/ROADMAP.md`](docs/ROADMAP.md): the single live roadmap — phases, the
  changes deferred from 0.8.3 and later, non-goals and the decisions still
  open.

### Changed

- `README.md` and `README.zh-CN.md`: the release table lists every release
  through `v0.8.7` (`0.6.0` and `0.7.0` are tagged and released; `0.8.4` and
  `0.8.5` are untagged and shipped inside `v0.8.6`), the reader tables list
  all 16 registered readers (`typeless` was missing), and the stale
  "0.6.0 candidate" and "not yet released" passages now point at this file
  and at `docs/ROADMAP.md`.
- `CHANGELOG.md`: `0.8.4` and `0.8.5` record that they carry no tag and
  shipped with `v0.8.6`; the `0.6.0` and `0.7.0` headings carry their tag
  dates instead of 未发布.
