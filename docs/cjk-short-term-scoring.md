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
- `N`, the average length and `df` use only the sections the current
  filters and the caller's admission keep, so a memory the caller cannot see
  never changes the scores of the ones it can;
- ties go to the lower section id.

If the scoring fails in SQLite, the original order is returned and `errors`
carries `cjk_short_scoring_failed`.

Not affected: `memfw search --mode fts`, `memory_search` with `mode: fts`
(the read-only `search_vault` path), local notes tools, and Fleet `recall`.
