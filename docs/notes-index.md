# Notes index

`memfw.notes` is a disposable, section-level retrieval index for a Markdown
notes tree. It is separate from the memory vault and never writes the notes.

## Layout

- `documents` / `sections` / `links` metadata;
- `sections_fts` FTS5 lexical index (trigram when available, jieba +
  unicode61 fallback otherwise);
- `vec_sections` (sqlite-vec) or `section_vectors` (BLOB fallback) optional
  vector index;
- `meta` records the embedding dimension/model marker.

## Indexing

- SHA-256 per file; unchanged files are skipped;
- frontmatter parsed as metadata, headings become sections, long sections are
  split with overlap;
- wikilinks extracted for later graph expansion;
- each section row records absolute, 1-based file lines (frontmatter counted):
  `start_line` is the heading line (the first body line for text before the first
  heading, which older indexes stored as `0`) and is the same for every chunk of
  that section; `end_line` is the line of the chunk's last non-whitespace
  character, so it includes the heading line and any leading blank body lines.
  Trailing blank lines before the next heading are not in the range, and a heading
  with no body text has no row. `sections.level` is always `0`: the index keeps no
  heading depth, and a `#` line inside a fenced code block is never a heading: a
  fence opens on up to three spaces of indent followed by three or more backticks
  or tildes (a backtick fence's info string may not hold a backtick), closes only
  on the same character, at least as long as the opener and with nothing but
  whitespace after it, and an unclosed fence runs to the end of the note;
- a file whose content hash is unchanged keeps its rows; if the ordered section
  hashes still match the stored ones, only `start_line`/`end_line` are updated in
  place (no text, FTS or vector change), so an index written before the end-line
  fix is repaired by the next `memfw notes index` run. If the hash sequence differs,
  nothing is updated and the old ranges stay (they may be short) until the file
  changes;
- `index(..., commit_every=N)` commits checkpoints, so an interrupted run can
  resume from the last committed batch;
- writes happen only to the derived SQLite database, never to the source tree.

### Using line ranges as evidence (`memfw.runtime`)

`runtime.section_map.NotesIndexSectionMap` reads these rows read-only and answers only
while the caller's file hash equals the indexed `notes.content_hash` (otherwise `None`,
which callers report as a degraded locator, not an error). Because the index has no
heading levels, a span derived from it ends at the *next indexed section start*, not at
the tree's real next sibling; for exact extents pass the sibling line from the document
tree. See [Evidence spans for notes](ports-and-recall.md#evidence-spans-for-notes-node_span).

## Search

- FTS and vector candidates are merged with RRF;
- FTS-only mode is automatic when no embedder is configured or when the
  embedding endpoint fails;
- filters: path prefix, tags, course;
- results expose path, title, heading, content, score, source and tags.

## Embedding providers

`HttpEmbeddingProvider` speaks the OpenAI `/v1/embeddings` shape and batches
requests. Deployments can use a local llama.cpp server, an OpenAI-compatible
proxy, or a cloud endpoint. Vectors are only stored if the embedding dimension
matches the index dimension.

## MCP

`memfw notes serve` exposes stdio MCP tools:

- `notes_search`
- `notes_get`
- `notes_status`

The server is read-only and local-only.


## Retrieval policy

`NotesRetriever` wraps `NotesIndex` with `RetrievalConfig`:

- `mode`: `fts`, `vector` or `hybrid`;
- `candidates`, `final_k`, `rrf_k`;
- optional `RerankerProvider`, `LanguageModelProvider`, `SparseRetriever`;
- optional query rewrite; the original query is always retained;
- reports actual mode, degradation, rewrites and errors.

See [retrieval architecture](retrieval-architecture.md) for the staged plan
and Stage A evaluation.


## Evaluation and feedback commands

```bash
memfw notes eval --db notes.sqlite --queries golden.yml --mode hybrid
memfw notes feedback-export --db feedback.sqlite --out pairs.jsonl
memfw notes manifest-write --db notes.sqlite --out index-manifest.json
memfw notes manifest-verify --db notes.sqlite --manifest index-manifest.json
memfw notes shadow --baseline-db old.sqlite --candidate-db new.sqlite \
  --queries golden.yml --mode hybrid
```

- `eval` reports Recall/MRR/nDCG, answerable/unanswerable counts and latency.
- `feedback-export` only uses explicit feedback; uncited results remain unknown.
- manifest write/verify prevents mixing model/chunker generations.
- shadow compares two indexes read-only; it never switches production.


## Voice-assisted golden annotation

```bash
memfw notes annotate --db notes.sqlite --out golden-human.yml --annotator leo
```

- Records one query at a time; each entry is saved immediately.
- Fields: query, kind, expected paths, evidence/notes.
- Path prompt: empty finishes; `?keyword` searches note paths; number selects.
- `no_answer` requires an explanation and no expected path.
- Resume an existing file by running the same command again.
- Voice: use the operating system's dictation into the terminal (macOS fn-fn);
  memfw receives only text and never records or uploads audio.
- The resulting YAML is accepted by `memfw notes eval`.


### Typeless / voice input

`memfw notes annotate` is plain terminal input, so Typeless can dictate each
prompt directly. Voice-friendly shortcuts:

- query: say `结束` or `完成` to finish;
- kind: `无答案` / `无法回答` -> `no_answer`; `中文` -> `chinese`;
- paths: say `搜索 Korsgaard` to list candidates, then `选择 2` to pick;
- paths: `完成` to end the path list;
- Typeless never needs to dictate a full long path.


## Batch manual annotation

Generate a batch packet:

```bash
memfw notes annotate-batch   --queries queries.jsonl   --db notes.sqlite   --out annotation-batch.csv   --markdown annotation-batch.md   --meta annotation-batch.json   --candidates 8   --mode hybrid   --endpoint http://127.0.0.1:8001/v1/embeddings   --model qwen3-embedding --dimension 1024
```

- CSV: one row per query/candidate; fill `relevant=1` for directly answering notes;
- `answerable=0` marks a query the vault cannot answer;
- `extra_paths` accepts additional paths separated by `;`;
- Markdown is a human-readable review sheet;
- No labels are inferred; blank cells stay unlabeled.

Import after manual review:

```bash
memfw notes annotate-import   --csv annotation-batch.csv   --db notes.sqlite   --out golden-human.yml   --annotator leo
```

- Unknown paths, duplicate queries and invalid no-answer entries are rejected;
- The result is immediately usable by `memfw notes eval`.


## Opt-in abstention

`--min-query-coverage` enables a conservative abstention policy based on the
fraction of query terms present in the top hit. It is **off by default**; the
threshold was calibrated on a dev split and is experimental.

```bash
memfw notes search "火星殖民地水循环政策"   --db notes.sqlite --min-query-coverage 0.25
```

When the top result falls below the threshold, the response has
`abstained=true`, `abstain_reason`, and no result hits.
