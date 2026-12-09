# CJK short-term scoring in memory search

`memory_search` and `memory_explore` (native and Fleet compatibility, in
`hybrid` mode without an embedder, which answers from FTS) rank memories with
the notes index `.memory-hybrid.sqlite`. When SQLite supports it, that index
uses the FTS5 trigram tokenizer. A trigram index cannot match a term shorter
than three characters, so the two-character Chinese words jieba cuts from a
query (`备份`, `迁移`) were matched by substring and appended after the BM25
hits, unscored, in section order. A mixed query was then ranked only by its
longer terms.

## The setting

```yaml
# vault.yaml
search:
  fts:
    cjk_short_scoring: "bm25"   # or "off" (the default)
```

- `MEMFW_SEARCH_CJK_SHORT_SCORING` (`off` or `bm25`) overrides `vault.yaml`.
- Values must be the quoted strings `"off"` or `"bm25"`. Anything else
  (another string, a boolean such as an unquoted `off`, a number, a mapping)
  is a configuration error: `memory_search` returns
  `search.fts.cjk_short_scoring must be 'off' or 'bm25'` and no results, and
  an invalid environment value stops the MCP server at startup.
- Default `off`: output is byte-for-byte the same as before.
- No rebuild or migration. The setting only reads the existing index.
- `search.fts.cjk_short_scoring_max_sections` (environment
  `MEMFW_SEARCH_CJK_SHORT_SCORING_MAX_SECTIONS`): an integer from 1 to
  50000, default 10000. The cap counts only the sections this call can see
  (the filters and the same admission as the scores, below): when they
  number more than the cap, the query keeps the original order and `errors`
  carries `cjk_short_scoring_skipped:size`. Memories the caller cannot see
  never decide whether the joint scoring runs. The joint scoring reads every
  candidate section, so its cost grows with the visible vault; the cap
  bounds it. Any other value (a boolean, a string, a float, 0, more than
  50000) is a configuration error, like an invalid `cjk_short_scoring`.
- `search` is a reserved top-level `vault.yaml` key. A bad value of either
  setting is a configuration error in every `memory_search` mode. A
  top-level `search` (or `search.fts`) that is not a mapping is refused only
  where the setting applies (`memory_search` in `hybrid`/`vector` mode, the
  retriever path), with the error `vault.yaml search and search.fts must be
  mappings (...)`; `mode: fts`, `multihop` and `two_stage` ignore it, as
  0.8.1 did. The environment variables, when set, take precedence and the
  file is not consulted for that setting.

## What `bm25` changes

Only queries whose short terms contain a CJK character, on a trigram index,
and not written as one double-quoted phrase. Every other query (English,
ASCII, only Chinese words of three or more characters, quoted phrases, any
query on a unicode61 index) takes the original path and returns the same
bytes.

For those queries the candidates stay the same (long-term FTS matches plus
short-term substring matches); long and short terms are ranked by one BM25
score (k1 1.2, b 0.75):

- a section's text is its heading, content and the memory title;
- `tf` counts non-overlapping occurrences, ignoring ASCII case, per field;
- candidates, `N`, the average length and `df` use only the sections of
  memories this call can return: the current filters, and the memory's
  tenant, source, history/`as_of` visibility, change-event scope and the
  caller's privacy admission (a clearance, native or Fleet). A memory the
  caller cannot see never changes the scores or order of the ones it can.
  Fleet compatibility already scopes the whole search this way; for any
  other caller (native MCP, with or without `MEMFW_MCP_CLEARANCE`) the
  joint scoring alone is scoped, so queries that do not take the joint path
  are unchanged;
- ties go to the lower section id.

## Cost of the admission

Deciding which memories a call can return reads every memory file. The
native path keeps that work off the query in two steps:

- the memory files are read through the parse cache
  (`runtime.memory_parse_cache`, on by default; see
  [local-ops-config.md](local-ops-config.md)), so an unchanged file is not
  parsed again;
- the resulting set of admitted memory ids (ids only, no text) is kept per
  **vault generation** and **admission parameters** (tenant, sources,
  `as_of`/history, change-event scope, clearance and the legacy privacy
  default). The generation is the name and file signature (device, inode,
  mode, size, mtime, ctime) of every `memories/*.md` file plus the catalog
  the visibility rule may read (`MEMFW_CATALOG_ADMIT_HYBRID`,
  `MEMFW_CATALOG_DB` and its `-wal` file; the cache reads the value the
  same way the admission does, so it signs the file the admission opens).
  Only an absolute path to the catalog file itself is guaranteed for
  `MEMFW_CATALOG_DB`. Other forms (`~`, a relative path, a symlink) may
  degrade: the joint scoring then falls back to the original order with a
  reason code, or the index build refuses the catalog as in 0.8.1. They never
  serve a stale result and never admit a hidden memory. With the
  catalog switched on, a catalog that cannot be signed is never cached. Any
  memory file written, added, removed or replaced, or any catalog change,
  makes the next query compute
  the set again. A query therefore costs one `stat` per memory file plus the
  scoring (about 6 ms of `stat` for 2,000 files); the first query after a
  change pays the full admission once. Files changed in the last two
  seconds are never cached; a pending transaction admits nothing. At most 32
  sets are kept per process (one per vault and parameter set), least
  recently used first out. A caller-supplied admission without a key (a
  direct `MemoryHybridRetriever(admit=...)` without `admit_key`) is computed
  on every query.

If the scoring fails in SQLite, the original order is returned and `errors`
carries `cjk_short_scoring_failed`. This is a failure, not a skip:
`retrieval_health` counts it as `source_error:unknown` in 0.8.2 (known
issue; it gets its own reason with the `qdrant-recall-v1` revision in
0.8.3).

If the caller's admission cannot be evaluated (it raises), the joint scoring
is not attempted: the original order is returned and `errors` carries
`cjk_short_scoring_skipped:admission`. A single memory that cannot be read
is not an admission failure: like an unreadable file elsewhere, it is left
out of the candidates and statistics, with no code. The two skips,
`cjk_short_scoring_skipped:size` and `cjk_short_scoring_skipped:admission`,
are by design and return a correct (the original) order: `retrieval_health`
derives no reason from these two (never `source_error`), so they never lower
the mode or confidence; count them from `errors`.
A failure in the note-keywords shadow query is logged for the shadow only
and never marks the primary query.

Known issues (0.8.2): the latency gate covers 4,000 sections; at the
default cap of 10,000 sections the joint scoring was measured only (about
+177 ms p95 on native MCP). In a process that serves only `memory_search`
the parse cache keeps its default 4,096 entries, so with more memories than
that the first query after a memory change re-parses every memory for the
admission. If a symlinked catalog is retargeted away and back while one
admission is being computed, the result computed against the other file
can be cached under the first file's signature; after switching a catalog
symlink, restart the serving processes.

Known, not changed here: with `off`, or for a query that does not take the
joint path, native MCP with a clearance still ranks long terms with FTS5
`bm25()`, whose statistics cover the whole index, and reports `score` as the
rank before the clearance removes rows. Fleet compatibility does not have
this issue for CJK queries.

Not affected: `memfw search --mode fts`, `memory_search` with `mode: fts`
(the read-only `search_vault` path), local notes tools, and Fleet `recall`.
