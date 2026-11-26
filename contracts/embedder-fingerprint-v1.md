# Contract: embedder-fingerprint-v1

Status: v1.0, 2026-11-23. Depends on the existing catalog contract's
`embedder_fingerprint` and `check_embedder` helpers.

## 1. One opt-in fingerprint per projection

The canonical fingerprint is
`sha256(model|version|dimension|query_instr|doc_instr)` using UTF-8 and full
lowercase hex. The existing contract package is the only implementation.
Legacy fingerprint properties and formulas are not redefined.

New behavior is independently gated and default off:

- `MEMFW_CATALOG_EMBEDDER_NOTES=1`
- `MEMFW_CATALOG_EMBEDDER_HYBRID=1`
- `MEMFW_CATALOG_EMBEDDER_RELATED=1`
- `MEMFW_CATALOG_EMBEDDER_QDRANT=1`

With every switch off, old metadata, query filters, rebuild behavior and output
are unchanged. Enabling a switch does not implicitly rebuild an old index or
collection. Explicit rebuild/sync writes the canonical 64-hex value.

`MEMFW_EMBEDDING_VERSION`, `MEMFW_EMBEDDING_QUERY_INSTRUCTION` and
`MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION` supply the new fields only when the
corresponding switch is enabled. Version defaults to the empty string and is
not inferred from server/chunker/document versions. Instructions must affect
both the fingerprint and the actual embedded input; empty instructions preserve
legacy input bytes.

Values are used as given (Leo 2026-11-25, MX18-6): version and instruction
values enter the fingerprint exactly as supplied. They are not stripped or
otherwise normalized, so a whitespace-only value is hashed as that whitespace
and differs from the empty string.

Rollback is `unset <switch>` and using the previous index/collection again.
New indexes and collections are never substituted for old ones implicitly.

## 2. Query-time mismatch is closed

Each vector-enabled query compares the query embedder's canonical fingerprint
with the fingerprint used to build the vector projection before embedding the
query. Missing, legacy, malformed or different projection fingerprints fail
closed with `embedder_mismatch` and zero results. The same applies when only a
model version or one instruction differs.

A mismatch never falls back to lexical search, related/entity supplementation,
reranking, automatic rebuild, access/tier warming or a misleading empty-success
response. Outer read APIs propagate the stable reason code where their existing
error channel permits it. Pure FTS and non-semantic related paths are unchanged.

Explicit rebuild is the only way to adopt a new fingerprint in notes/hybrid.
Related semantic edges retain their existing evidence model field; a mismatch
preserves every edge and does not delete data. Readonly HTTP related paths apply
the same check as in-process reads.

## 3. One Qdrant collection per fingerprint, all kinds together

The opt-in Qdrant collection is named `memfw-<full 64-hex fingerprint>`; a
configured collection must match the query embedder before query embedding or
sync. All admitted kinds live in that one collection and are distinguished only
by payload `kind` and filters: `memory`, `note`, `concept`. It is forbidden to
create `kind × fingerprint` collections or to mix multiple fingerprints in one
collection.

New points carry `kind`, canonical `ref`, `tenant`, `vault`, `embedder` and
`sha`. Memory also keeps its existing memory_id response mapping. Note chunks
use canonical `note:path#heading#part` refs plus `parent_ref=kh:path` and
`segment_ref=kh:path#heading`; concepts use their OID. Legacy memory points and
queries remain unchanged when the switch is off.

Every new-kind query filter, if a caller explicitly adds one later, includes
`vault + embedder + tenant + kind`; responses revalidate all fields and ref
syntax. This revision delivers note/concept synchronization only, not a new
recall resolver or default query lane.

## 4. Note and concept synchronization

Note sync requires an explicit notes root and uses safe contained-file reading,
the existing chunk identity rules and fail-closed privacy. Unknown/private
notes are never embedded. Each chunk has a deterministic id and content hash;
changed chunks are re-embedded and missing/withdrawn chunks are deleted before
any embedding. A `kh:` tombstone removes every chunk of that note.

Concept sync includes only active, unmerged concepts with deterministic names
and definition text. Candidate, retired, merged, private/unknown or conflicting
metadata is refused. Concept tombstones remove the OID. Memory, note and concept
sync share retry/delete ordering but retain independent reporting and cannot
delete another kind's points.

New-kind registration requires its own authority/accounting before being
enabled; this revision does not reuse the memory-only registration head or
claim recall readiness.

## 5. One-time re-embedding runbook

`docs/` contains an offline operation manual for a future approved M5/M4 run:
freeze inputs, build new collections/indexes, run isolated old/new evaluations,
review, cut over and retain old collections/indexes/configuration for one
release cycle. It must distinguish write operations from read-only checks and
must not infer production model names, endpoints, paths or quality thresholds.
No online re-embedding, cutover or deletion is performed by this task.

## 6. Verification

Synthetic tests prove canonical values, default-off identity, mismatch before
query embedding with zero results and no rebuild/fallback, one collection per
fingerprint with kind filters, note chunk and concept lifecycle/tombstone sync,
idempotency and failure recovery. No real vault, notes, conversation database,
embedder or Qdrant service is contacted. Existing acceptance files are not
edited.
