# Contract: placement-v1

Status: v1.0, 2026-11-24. Depends on `catalog-store-v1` and
`memory-knowledge-links-v1`.

## 1. Derived, report-only field

`placement` is a read-time classification over current catalog objects and
links. It is not the existing `layer` enum, is never persisted into Markdown,
ObjectRecord, catalog schema, authority heads or canonical exports, and never
changes provider order, fusion, score, rank, filtering, access or warming.

The feature is default off. `MEMFW_CATALOG_PLACEMENT=1` enables direct
`memfw catalog status` and `memfw_catalog.retrieval_health()` summaries. With
the switch off, every existing dict, JSON document, database file and search
response is unchanged. Runtime search health payloads are explicitly excluded:
enabling placement must not alter any Runtime or MCP search response bytes.

## 2. Inputs and thresholds

Only `origin='authored'` links are eligible. Derived and candidate links cannot
change placement. Self-links are ignored. No wall-clock or weight decision is
made. The population is current `objects.kind='memory'` records without an
active tombstone; event objects and withdrawn refs are excluded.

The temporary evaluation defaults are:

- `MEMFW_CATALOG_PLACEMENT_EXPLAINS_DEGREE=3`
- `MEMFW_CATALOG_PLACEMENT_EXPLAINS_TARGETS=3`

Both must be positive decimal integers. Invalid values fail with a fixed
configuration error. Reports include the actual thresholds. These values are
not calibrated quality claims: a later frozen labeled evaluation must sweep
thresholds and approve any change through a new contract version.

## 3. Classification

Precedence is fixed:

1. `catalog`: at least one `cites`, `promoted_from` or `answered_by` link from
   the memory to `dst_kind='note'`. `answered_by` to a card does not qualify.
2. `metacognitive`: not catalog, with authored `explains` outdegree to
   memory/note targets at least the configured degree and at least the
   configured number of distinct canonical destination refs. Both conditions
   must hold, including equality. Section refs remain distinct destinations.
3. `ordinary`: no outgoing authored links of any relation.
4. `unclassified`: every remaining memory, including low-degree explains,
   about-only and other nonqualifying links. This avoids calling linked objects
   "ordinary" when the design defines ordinary as having no edges.

The summary contains `schema='catalog-placement/1'`, `origin='authored'`,
thresholds, total and counts for all four classes. The sum of the four classes
equals total. There is no `placement` table, projection row or change to the
existing admitted/skipped accounting.

## 4. Reporting surfaces and rollback

`catalog_status()` adds one top-level `placement` summary only when enabled.
`retrieval_health()` adds the summary only to the existing `shadow` row; other
projection rows are unchanged. Missing catalog state returns the same outer
shape as the corresponding legacy report, with an empty placement summary when
that report exists. Read operations never create or mutate the catalog.

Rollback is `unset MEMFW_CATALOG_PLACEMENT` and removing any threshold
overrides. Existing indexes, collections, catalog rows and search results stay
in place. No recall, sorting or quality evaluation is enabled by this contract.

## 5. Verification

Synthetic tests cover each relation, precedence, both threshold boundaries,
duplicate destinations, self-links, candidate/derived exclusion, tombstones,
low-degree unclassified objects, partition accounting, configuration errors,
missing databases and default-off identity. Runtime and MCP off/on comparisons
must cover complete serialized responses, including results, order, scores,
providers, errors and existing health payloads. Database bytes and canonical
export hashes are identical before and after enabled reads. Existing tests and
acceptance files are not edited.
