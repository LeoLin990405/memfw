# Trigram recall for CJK queries

The read-only search used by the CLI, HTTP service and MCP segments CJK runs
with the same query-term builder as the unicode61 library search. It retains
the existing trigram rules for non-CJK runs. Existing trigram indexes work
without a rebuild.

## Regression scenarios

- A query for `现在负责备份迁移的是哪台机器？` retrieves records containing
  `备份` and `迁移` without handing the full clause to SQLite as a single term.
- Non-CJK queries retain their IDs, order and scores on the same index.
- If the shared segmenter cannot load, any CJK query, including one- and
  two-character queries, continues through fallback matching and reports
  `degraded: true` with a query-terms error.

## Short-word relevance

Short terms that cannot match a trigram contribute to the substring score.
Rank substring-only hits by descending relevance, breaking ties by ascending ID.
Return a numeric `raw_score` for those hits with the same lower-is-better sign
convention as SQLite BM25. When a query also has FTS terms, FTS matches come
first in SQLite BM25 order.

Both branches score against the index projections of live objects admitted for
the caller and search scope. For substring scores, this applies to corpus size,
average document length, and each term's document frequency. Adding an object
that the caller cannot read leaves the caller's scores and order unchanged.
Fleet applies caller visibility, lifecycle, time and status limits before
ranking. The same limits apply to the main search, the lexical supplement,
hybrid and multihop candidates, and two-stage sources, including the progress
event round and the Unicode61 fallback. Local Fleet notes apply live
clearance before calculating the score or cutting the candidate page.

Search reuses parsed Markdown while the caller's admission snapshot, the
index generation and the file revision match. It calculates corpus statistics
after applying the current admission checks. For cold starts with the verified
stock Jieba dictionary, it supplies the original word frequencies needed by
the query to the standard Jieba tokenizer. Custom dictionaries and other
versions use the normal Jieba loading path.

For a two-term query, if A matches both terms and B matches one, A's relevance
must be at least B's when the additional term's inverse document frequency
(IDF) is at least that of the shared term. For example, when `备份` is at least as
rare as `迁移`, a record matching `备份迁移` must score at least as high as one
matching only `迁移`. A frequently occurring additional term can contribute
less than repeated hits on a rare term.
