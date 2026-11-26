# Contract: memory-knowledge-links-v1

Status: v1.0, 2026-11-23. Depends on `catalog-v1`, `catalog-store-v1`,
`admit-everywhere-v1` and the existing memory write gate.

## 1. Additive relations and compatibility

The ontology relation registry advances from version 1 to version 2. Version 2
adds, without renaming or removing existing relations:

- `about`: memory/note → concept; note metadata remains in the vault sidecar,
  never written back to the external note.
- `promoted_from`: memory → note.
- `answered_by`: memory → note/card.
- `explains`: memory → memory/note.

`resolved_by` keeps its existing meaning and inverse. Catalog validation and K3
use the same registry. Candidate `explains` remains non-authoritative until
review. Existing Markdown, events, projections and query output are unchanged
unless a new relation or an opt-in feature is used.

## 2. Opt-in surfaces and rollback

New retrieval and write-back behavior is default off:

- `MEMFW_KNOWLEDGE_LINKS=1`: expose cited-by annotations in recall and the
  `memory_cited_by` MCP tool. The explicit repository/CLI read-only API may be
  called directly without changing recall output.
- `MEMFW_KNOWLEDGE_CARDS=1`: enable the independent card result lane and card
  read-only MCP tool. Results have `kind: "card"`; they are not memory hits,
  do not trigger memory access/tier warming and do not change memory RRF.
- `MEMFW_DREAM_KNOWLEDGE_WRITEBACK` is reserved for a future trusted
  attestation producer. It is currently a no-op and cannot enable staging;
  every write-back request fails closed with `knowledge_usage_unavailable`.
- The catalog ontology provider is registered only by explicit
  `runtime.recall.adapters` configuration using
`memfw_catalog.ontology_provider:factory` and requires `MEMFW_CATALOG_DB`.
  No adapter configuration means no import, query or output change.

Rollback is `unset <switch>` and rerunning the query/task. Remove the explicit
adapter entry to disable ontology recall. Registry v2 remains readable by the
old v1 data; rollback code must not delete existing relations or candidates.

## 3. Cited-by and broken-note lint

`memory_cited_by(kh_ref)` is a thin read-only wrapper over the existing K4
`<cites` graph match, its SQLite projection and live-vault visibility checks.
Python entry point (Leo 2026-11-25, 070-N51):
`memfw.runtime.graph.memory_cited_by(repository, kh_ref, *, tenant="",
clearance=None, allowed_sources=(), limit=DEFAULT_LIMIT, store=None) -> dict`;
the MCP tool method `memory_cited_by(kh_ref, limit=20)` delegates to it.
It canonicalizes the note ref, returns deterministic memory ids plus the
existing truncation signal, and never rebuilds an index or writes an event.
A document-only `kh:path` lookup is exact and does not implicitly aggregate
section refs; this limitation must be explicit to callers.

`memfw lint` is read-only and reuses existing edge collection. It reports
malformed or missing note targets with stable reason codes and the source
memory/ref. It does not run fsck, register external edits, quarantine files or
write events. Missing note-root configuration is reported explicitly rather
than guessed.

## 4. Cards and source refs

Card `source_refs` accepts existing memory ids, canonical `kh:` refs and
concept OIDs. To preserve the repository's layer boundaries, low-level card
persistence validates memory refs and canonical syntax only; it does not claim
that kh/concept targets are visible or complete. Runtime read, search and
integrity checks share one resolver: note refs use the existing note resolver
and concept refs use the existing ontology loader/merge resolution. Non-memory
refs are not counted as memory deletion dependencies or repointed as memories.

Card recall is an independent lexical lane over card id and statement. Every
source must be visible to the caller, tenants must agree, and the strictest
privacy wins; unknown or conflicting metadata drops the card. Results contain
`kind: "card"`, `card_id`, `statement` and canonical `source_refs`, with stable
ordering and a bounded limit. CLI and MCP read-only card endpoints use the same
resolver and never mutate cards or sources.

## 5. Dream knowledge write-back

The current code has no trustworthy L0 record binding one answer turn to the
notes actually used. `memory_used` contains memory ids, not question/conclusion
and kh usage. Therefore the public self-report write-back path is disabled and
returns `knowledge_usage_unavailable` without reading or writing the vault.
`DreamOptions` does not accept note refs, and an environment variable cannot
enable publication. This is an explicit functional limitation, not a claim that
write-back is operational.

A future producer must bind actor, tenant, session, turn, recall and exact note
versions in a trusted execution-bound attestation; canonical refs or caller
assertions alone are insufficient. Only then may dream stage memory candidates
with canonical kh evidence and `answered_by` candidate links, always under
`_candidates/` with `authority: false` and no automatic authoritative write.
The reserved quota is 20 new unique links per tenant per UTC day, with
`relation + canonical src + canonical dst + origin` deduplication and atomic
counting/publication under the repository lock. Dry runs and rejected inputs
write nothing.

## 6. Catalog ontology recall

Catalog objects persist the concept name/alias/merge metadata needed for the
existing ontology resolver. A small read-only catalog query layer resolves
query names through the existing normalisation, scoped alias disambiguation and
`merged_into` rules, then selects only `about` links whose source kind is
`memory` or `note`. It never follows `broader` or `narrower`.

The provider is lexical, returns memory-id and kh-path candidates, and lets the
existing vault/note resolvers and policy perform final tenant, privacy, source,
status, temporal and tombstone checks. Memory and note lanes retain their
separate fusion and output shapes. Candidate-only links are excluded; stale or
unavailable catalog state degrades only this provider. No SQL is added to the
Coordinator and no second graph index is introduced.

## 7. Safety and verification

All tests use synthetic vaults, notes, cards, catalogs and usage records.
Tests prove baseline failure, default-off identity, real reverse results and
permissions, broken-link diagnostics, mixed card refs, independent card
results, write-back refusal with zero candidate writes, memory+note ontology
recall, and no broader expansion. Existing acceptance
files are not edited. No real vault, conversation database or online service
is read or modified.
