# CLI / MCP / HTTP parity

Which capability is reachable from which surface: the `memfw` CLI (Typer
app in `src/memfw/cli.py` and the sub-apps it mounts), the memfw MCP server
(`TOOLS`, `MEMORY_USED_TOOL` and `RESOURCES` in `src/memfw/mcp/schema.py`; the
optional tools and feature groups in the `tools_*.py` modules beside it, such
as `WIKI_TOOLS` and `ATTACHMENT_TOOLS`; the Fleet-compatibility additions in
`src/memfw/mcp/fleet_schema.py`, listed only with `--fleet-compat`), the notes
MCP server (`memfw notes serve`, `src/memfw/notes/mcp.py`) and the read-only
HTTP service (`scripts/memfw_readonly_service.py`: `GET /health`,
`POST /search`, `POST /related`, `POST /stage`, and under `memfw-http/3` also
`POST /context` and `POST /forget`).

Measured from code, not from older docs. The roles differ on purpose:

* **CLI** is the human operator's surface. It is the only one that writes the
  authoritative vault directly, and the only place for human decisions
  (approvals, candidate apply, open-question create/resolve, privacy
  settings) and operations (fsck, recover, index, budget, tiers, cold
  archive, workers).
* **MCP** is the agent surface: read tools plus proposal-only writes
  (`memory_remember` stages a candidate, `dream_run` stages candidates; with
  `--fleet-compat`, `memory_propose` and `okf_propose` stage proposals too). It
  never applies a human-only decision. The one write that is not a proposal is
  `working_update`, listed only when the working graph is on: it changes the
  local, disposable session graph stored outside the vault.
* **HTTP** is a narrow, read-only service for other machines: search,
  related, a health probe and candidate staging; `memfw-http/3` adds a context
  read and the staging of deletion requests. Nothing is deleted and the vault
  is never written.

A gap is marked **by design** when the missing surface must not have the
capability (human-only decisions stay off MCP/HTTP; agent-only response shapes
stay off the CLI), and **accidental** when nothing argues against it. An
accidental gap is either **filled** in this change or **open** (listed at the
end with why it was not filled here).

## Memories

| Capability | CLI | MCP | HTTP | Gap |
|---|---|---|---|---|
| Create a memory | `add` | — (`memory_remember` stages a candidate) | — (`/stage` stages a candidate) | by design: direct writes are human |
| Read one memory | `show` (Markdown; `--json` new) | `memory_get` | — | HTTP: by design (search/related only) |
| List memories | `list` (TSV; `--json` new) | — | — | MCP: by design (agents search, they don't enumerate) |
| Update fields | `update` | — | — | by design |
| Delete (hard, tombstone) | `delete` | — | — | by design |
| Rollback to a prior version | `rollback` | — | — | by design |
| Supersede | `supersede` | — | — | by design |
| Move layer | `layer-set`, `layer set` | — | — | by design |
| Vault status / counts | `stats`, `status`, `tiers status`, `log verify` | `memory_status` | `/health` (liveness only) | none: same data, different shape |
| Related memories | `memory-related` (derived edge DB; under `MEMFW_MCP_CLEARANCE` and `privacy.related_clearance`, judged against `--root` by the `memory_related` rule, same `tenant=` projection read, titles/paths from live vault when `privacy.related_from_vault` is on) | `memory_related` (titles/paths from live vault, read-only DB, `related_unavailable` on unreadable/malformed DB, `config_error` on non-bool `privacy.related_from_vault`) | `/related` | boundaries only: CLI `--limit 0` prints `[]`, while MCP reads `limit` 0 (or absent) as the default 10, a negative `limit` as 1 and caps it at 50; MCP stops at `limit` visible or 50 checked neighbours, the CLI batches until `limit` visible neighbours are found, so the id sets match for `limit >= 1` when the visible neighbours fall inside the 50-row MCP window |
| Stage a candidate | — | `memory_remember` | `/stage` | CLI: by design (a human uses `add`) |

On cleared paths (CLI `memory-related` with `MEMFW_MCP_CLEARANCE` set and `privacy.related_clearance` enabled, native MCP `memory_related`, and Fleet MCP `memory_related`), `privacy.related_from_vault` (default `true`; YAML boolean only, non-boolean raises `config_error`; `false` restores v0.8.2 derived-DB titles and read-write `RelatedIndex.related`) reads the edge DB with SQLite `mode=ro` without `ALTER TABLE`, populates `title` (`doc.title`) and `path` (`memories/<id>.md`) from the live vault, orders `evidence` and `methods` deterministically (outgoing then incoming, binary ascending by `method`), and maps unreadable, locked, missing-table, non-finite (`NaN`/`±Infinity`), or malformed rows to `related_unavailable` (CLI exit 2 single-line stderr, MCP tool error text `related_unavailable`; under `MEMFW_CATALOG_EMBEDDER_RELATED=1`, semantic fingerprint mismatch across any of the subject's semantic rows remains `related_unavailable` on CLI and `embedder_mismatch` on MCP). Uncleared CLI paths (`MEMFW_MCP_CLEARANCE` unset/blank or `privacy.related_clearance: false`) do not read `privacy.related_from_vault` and stay byte-identical to v0.8.1.

## Open questions (U1)

| Capability | CLI | MCP | HTTP | Gap |
|---|---|---|---|---|
| Create `type: open-question` | `add --type open-question --question … [--conflicts …] [--missing …] [--tenant …]` | — | — | **filled** (was accidental); MCP/HTTP: by design (human only) |
| Edit question / conflicts / missing | `update ID --question/--conflicts/--missing` | — | — | **filled**; MCP/HTTP: by design |
| Resolve with an answer | `update ID --resolved-by ANSWER` | — | — | **filled**; MCP/HTTP: by design |
| Accept / reject a dream-staged question | `dream accept-question`, `dream reject-question` | — | — | by design (human decision) |
| Review queue (corroborated first) | `corroboration queue` | — | — | MCP: by design (review is a human task) |
| Open-question labels on recall hits | — | `memory_search labels=true` (always in `two_stage`) | — | CLI: accidental, open (see search modes) |

The CLI paths run the same U1 gates as `Repository.add/update`: the actor is
`human`; an open question carries no `epistemic`, `causal` (other than
`none`), `causal_record` or `experience`; every `conflicts` id exists in the
question's tenant and is not the question itself; `--resolved-by` needs a
current answer in the same tenant that is not another open question, and sets
`valid_to`. `--dry-run` runs the same checks (the reference checks need an
existing vault) and writes nothing.

## Search and context

| Capability | CLI | MCP | HTTP | Gap |
|---|---|---|---|---|
| FTS search | `search` (text, or JSON with `--json`; its default `--mode`), `index search` (TSV + metrics; `--json` new; may autowarm) | `memory_search mode=fts` | `/search` | none |
| Hybrid / vector / multihop search | `search --mode hybrid`, `--mode vector`, `--mode multihop` | `memory_search mode=hybrid/vector/multihop` | — (rejected as unavailable) | none (was: CLI accidental, open) |
| Two-stage recall with policy | `recall --policy …`; `search --mode two_stage` | `memory_search mode=two_stage policy=…`; `recall` (Fleet compatibility only: memory, notes and conversations, no `policy`) | — | none for two-stage; the multi-source `recall` has no CLI command |
| Corroboration on hits | `corroboration show ID` | `memory_search labels=true` | — | none for one id |
| Context v1 | — | `memory_context` | — | CLI: accidental, open |
| Context v2 pack (slots, `if_version`) | — | `memory_context v=2`, resources `memfw://context/{core,handoff,topics}` | — | CLI: accidental, open |
| Usage signal | — | `memory_used` (listed only when enabled) | — | by design: a per-session agent signal |
| Batch lifecycle lookup of recall hits | `resolve --ids-stdin` | — | — | by design: feeds external recall projections |

## Concepts and relations

| Capability | CLI | MCP | HTTP | Gap |
|---|---|---|---|---|
| List / show concepts | `concepts list`, `concepts show` | — (counts via `memory_context` slot `topics`) | — | MCP: accidental, open |
| Relation table, relation lint | `concepts relations`, `concepts lint-relations` | — | — | by design (operator lint) |
| Propose / merge / import seed | `concepts propose`, `concepts merge`, `concepts import-seed` | — | — | by design (human) |

## Approvals, candidates, dream, experience

| Capability | CLI | MCP | HTTP | Gap |
|---|---|---|---|---|
| Record an agent proposal | `record-proposal` | — | — | MCP: accidental, open (needs agent signing on MCP) |
| Approve a proposal | `approve-proposal`, `review` | — | — | by design (human only) |
| List / apply / expire staged candidates | `candidates`, `candidates-review`, `candidate-apply`, `candidates-expire` | `candidates_stats` (Fleet compatibility only: counts and backlog age, never a body) | — | MCP apply: by design (human only) |
| Capture confirm / simulate | `capture confirm`, `capture simulate` | — | — | by design |
| Consolidation packet | `consolidate` | — | — | by design |
| Run a dream | `dream run` | `dream_run` (deterministic rules only) | — | none (judges are CLI-only by design) |
| Skill candidates | `dream skills` | — | — | by design (operator) |
| List staged dreams | — | `dream_list` | — | CLI: accidental, open |
| Experience drafts / invalidate | `experience draft`, `experience from-github`, `experience invalidate` | — | — | by design (human review) |

## Privacy

| Capability | CLI | MCP | HTTP | Gap |
|---|---|---|---|---|
| Set a memory's level | `add --privacy`, `update --privacy` (new) | `memory_remember privacy=` (staged) | `/stage privacy` (staged) | CLI `update`: **filled** (was accidental); MCP/HTTP direct change: by design |
| Show / set `legacy_privacy_default` | `privacy legacy-default [LEVEL]` | — | — | by design (operator setting) |
| Show / set `new_privacy_default` | `privacy new-default [LEVEL]` | — | — | by design |
| Clearance on exits | `okf export --clearance`, `project obsidian --clearance`, `notes serve --clearance` | `MEMFW_MCP_CLEARANCE` (server-wide) | `--clearance` / `MEMFW_READONLY_CLEARANCE` | none |

## Attachments (MM1a)

| Capability | CLI | MCP | HTTP | Gap |
|---|---|---|---|---|
| Register an original | `attach add FILE [--embed] [--privacy …]` | — | — | by design for now: a human write; agents get proxy search in MM2b |
| List / show records | `attach list [--json]`, `attach show ID` | `attachment_search`, `attachment_get` (listed only with `mcp.attachments: true`) | — | HTTP never returns originals (design H5) |
| Verify records and blobs | `attach verify [ID]…`, `fsck` | — | — | by design (operations) |

## Conversations and history

| Capability | CLI | MCP | HTTP | Gap |
|---|---|---|---|---|
| List sessions | `conversations list` | `conversations_list` | — | none |
| Search turns | `conversations search` | `conversations_search` | — | none |
| Read a range | `conversations get` (`--around` is a store offset) | `conversations_get` (turn indexes only; no `--around`) | — | `--around` is CLI-only |
| Continuation pack | `conversations handoff`, `handoff` | `conversations_handoff` | — | none |
| Worker run / status / schedule | `conversations worker`, `conversations status`, `conversations schedule` | — | — | by design (ops) |
| Re-redact the stored text | `conversations reredact` | — | — | by design (ops, writes the store) |
| Session summary rebuild / status / drop | `conversations sessions rebuild/status/drop` | — | — | by design (ops, writes the store) |
| Ingest transcripts | `history ingest` | — | — | by design (ops) |
| Transcript index: index / list / search / read | `history index/list/search/read` | `history_list/search/read` | — | MCP index build: by design |
| Registered readers | `history agents` | — | — | by design |

## Projections, export, notes, code

| Capability | CLI | MCP | HTTP | Gap |
|---|---|---|---|---|
| Obsidian board | `project obsidian` | — | — | by design (writes outside the vault, operator) |
| Recall projection export | `projection export` | — | — | by design |
| OKF export / validate / lint / normalize / import | `okf export`, `okf validate`, `okf lint`, `okf normalize`, `okf import` | `okf_status`, `okf_propose` (Fleet compatibility only; `okf_propose` stages a deployment proposal for human review) | — | apply: by design (human only) |
| Notes index build / eval / manifests | `notes index`, `notes eval`, `notes shadow`, `notes manifest-*`, `notes related-*build` | — | — | by design (ops) |
| Notes search / get / related / status | `notes search`, `notes related`, `notes status` | notes MCP `notes_search`, `notes_get`, `notes_related`, `notes_status` | — | CLI `notes_get`: covered by reading the file |
| Retrieval feedback / trace | `notes feedback-export` | notes MCP `retrieval_feedback`, `retrieval_trace` | — | none (different direction: agents record, operator exports) |
| Code index / search / map | `code index/search/map` | — | — | MCP: accidental, open |

## Operations

| Capability | CLI | MCP | HTTP | Gap |
|---|---|---|---|---|
| fsck, recover | `fsck`, `recover` | — | — | by design |
| FTS index rebuild | `index rebuild` | — (the Runtime checks the index) | — | by design |
| Event log replay / verify / compact | `log replay`, `log verify`, `log compact` | `memory_status` (log head) | — | by design |
| Budget show / configure | `budget show`, `budget configure` | — | — | by design |
| Forget, tiers, cold archive / restore | `forget run`, `tiers run/status`, `tiers plan` (read-only JSON), `cold-archive`, `cold-restore` | — | — | by design |
| Evaluations | `eval causal` | — | — | by design |
| Memory graph health diagnostics | `graph health --json` | — | — | by design (read-only operator diagnostics) |

## Wiki (entries extracted from memories)

| Capability | CLI | MCP | HTTP | Gap |
|---|---|---|---|---|
| Stage, verify and approve entries | `wiki stage`, `wiki check`, `wiki approve` | — | — | by design (human decision) |
| List, search and read approved pages | `wiki list` (ids, status, privacy and failures; never the text) | `wiki_list`, `wiki_search`, `wiki_get` (listed only with `mcp.wiki: true`) | — | none |
| Rebuild the derived index | `wiki reindex` | — | — | by design (ops) |

The CLI `wiki` app has exactly these five commands. There is no per-page
`review` or `apply` command for pages written by a model; that path is planned
(roadmap P3-4) and not built.

## Present in code, not yet classified here

These exist but have no row above; whether each gap is by design or accidental
has not been assessed:

* Knowledge cards: CLI `card-search`, `card-read`; MCP `card_read` (listed only
  with `MEMFW_KNOWLEDGE_CARDS=1`).
* Note citations: CLI `graph cited-by`; MCP `memory_cited_by` (listed only with
  `MEMFW_KNOWLEDGE_LINKS=1`).
* Session working graph: CLI `working update`, `working read`; MCP
  `working_read`, `working_update` (listed only when the working graph is on).
* Fleet-compatibility reads not named in the tables above: `memory_explore`,
  `notes_explore`.
* Operator commands without a row: `catalog`, `hook`, `lint`.

## Machine output (`--json`)

Most read commands print JSON by default. Two already printed text by
default and had a `--json` flag before this change: `eval causal` (a summary;
`--json` prints the full report) and `okf import` (a per-concept table;
`--json` prints the result). The three below printed text and had no flag;
they now take `--json` (their default output is unchanged byte for byte):

| Command | Default | `--json` |
|---|---|---|
| `list` | `id<TAB>tier<TAB>layer<TAB>title[<TAB>stub]` lines; warnings on stderr | `{"memories": [{id, tier, layer, title, stub}], "warnings": [...]}` (warnings also on stderr) |
| `show ID` | the memory file's Markdown bytes | the parsed memory (`MemoryDocument` as JSON) |
| `index search QUERY` | `id<TAB>title` lines, then one metrics JSON line | `{"results": [{id, title}], "warnings": [...], "metrics": {...}}` |

`search` and `recall` also print text by default and take `--json` (the whole
search payload as one JSON object).

Already JSON (no flag needed): `stats`, `fsck`, `recover`, `log *`, `budget *`,
`tiers status`, `candidates`, `candidates-expire`, `memory-related`, `review`,
`corroboration *`, `concepts list/show/relations/lint-relations`,
`conversations list/search/get/status/worker`, `history *`, `dream *`,
`experience *`, `capture *`, `notes search/status/related`, `code *`,
`okf *`, `projection export`, `project obsidian`, `resolve`, `graph health`,
`privacy legacy-default/new-default`, and every `--dry-run`.
(`okf *` here means `okf export` and `okf validate`; `okf import` is text by
default, see above.) `projection export`, `resolve`, and `graph health` print
JSON by default and accept `--json` (`graph health` emits
`memfw-graph-health/1` on exit 0, or `{"status": "unavailable", "reason": ...}`
on exit 4 when both projections are unavailable). `conversations
handoff` and `handoff` choose with `--format`. `conversations schedule`
prints a launchd plist (a generated file, not data).
Write commands that confirm with a line (`init`, `add`, `update`, `delete`,
`rollback`, `index rebuild`) are not read commands and keep their output.

## Help panels

`memfw --help` groups the top-level commands into four panels
(`memfw.cli.HELP_PANELS`; a test fails when a new top-level command has none):

* **Daily**: init, add, list, show, search, recall, update, delete, rollback,
  supersede, layer-set, layer, stats, concepts, graph, memory-related, handoff,
  notes, attach, code, card-search, card-read.
* **Approval**: record-proposal, approve-proposal, review, candidates,
  candidate-apply, candidates-expire, candidates-review, capture, consolidate,
  dream, experience, corroboration, wiki.
* **Ops**: status, fsck, lint, recover, index, catalog, hook, log, budget,
  forget, tiers, tier, cold-archive, cold-restore, memory-related-build,
  history, conversations, working, privacy, eval.
* **Export**: okf, projection, project, resolve.

Command names, options and behaviour did not change.

## Open accidental gaps

Not filled here because each needs more than a thin wrapper:

* **CLI context** (`memory_context` v1/v2): still open. The reason first
  recorded here, that the CLI lacked the Runtime's app identity, no longer
  holds on its own: `search` and `recall` already resolve a caller app
  (`_cli_runtime`), so what blocks a `context` command has to be decided
  again. **CLI search modes** (hybrid, vector, multihop) were listed here and
  are filled by `search`, as is two-stage recall by `recall` (see search
  modes).
* **CLI `dream list`**: small (`Runtime.staged_dreams`), but it needs a tenant
  option convention shared with `dream run`; next CLI pass.
* **MCP concepts list/show** and **MCP code search**: new agent read tools
  change `tools/list`, which other clients pin; they belong in their own
  change with a schema review.
* **MCP `record-proposal`**: agent proposals over MCP need the agent
  signature flow on that transport.
