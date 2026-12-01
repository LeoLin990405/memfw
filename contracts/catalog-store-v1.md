# Contract: catalog-store-v1

Status: v1.0, 2026-11-23. Package: `memfw-catalog` 0.1.0.
Python: >=3.11. Depends on `memfw-catalog-contract` (`catalog-v1`).

## 1. Scope and shadow-mode boundary

`memfw-catalog` builds one metadata-only SQLite catalogue, `catalog.sqlite3`, per
vault from rebuildable L0 authority. Markdown, JSONL events, external notes and
the L0 sidecars defined below remain authoritative. The catalogue is disposable
and is never a second authority.

The initial release is a read-only shadow implementation:

- every L0 reader is read-only and no command writes, moves or deletes an L0
  file;
- existing K3 stores and their code paths remain unchanged;
- `build`, `status` and `export` do not update, trigger, replace or register any
  existing search, recall, vector, QMD or other projection;
- installing or importing the package does not opt a vault into catalogue use;
  only an explicit CLI invocation or library call does so;
- no automatic candidate approval, memory write-back, placement calculation or
  concept hierarchy expansion is performed.

The catalogue stores metadata, references, hashes and rebuildable link evidence
only. It must not store a note, memory, concept, card, event, attachment,
conversation or transcript body, including a body hidden in a JSON metadata
column. Runtime logs and errors must not echo source bodies.

## 2. Canonical references and source snapshot

All object and link endpoints use `catalog-v1` canonical `ObjectRef` spelling.
Malformed, ambiguous or kind-inconsistent references are build errors; the
builder must not invent a lossy normalization. `mem:` rows may distinguish only
`memory` and `event`. Relation names are validated against the vault's existing
`relations.yaml` registry without modifying that registry.

A build reads one immutable logical L0 snapshot. Implementations should hold a
read snapshot or revalidate source identities and hashes before commit; if an
input changes during the build, the build fails rather than mixing generations.
Absolute host paths, file mtimes, inode numbers and SQLite rowids are not
authority inputs.

### 2.1 Content hashes and incremental work

`objects.content_hash` is the lowercase SHA-256 of the exact authoritative
content bytes for that object. For a note it is the hash of the note Markdown
file, not of its sidecar. Sidecar bytes are separately hashed as build inputs:
a changed `note-meta` sidecar marks its note dirty and rebuilds that note's
metadata and links even when the note `content_hash` is unchanged.

An incremental build compares content and relevant sidecar/input hashes with
the previous catalogue. An unchanged object may retain its row; a changed object
is reparsed and its object, legacy-id and authored-link rows are replaced in the
same build transaction. Filesystem timestamps may be used only to select hash
candidates, never as proof that content is unchanged. Derived and candidate
links are recalculated when any of their declared inputs changes.

When L0 records a deletion, forget, retirement or equivalent removal, the
builder removes or deactivates the current object as appropriate and writes a
`tombstones` row containing only `ref`, `reason` and `time`. No content hash or
body is added to the tombstone. A tombstone time comes from the L0 event when
available; otherwise it uses the previous object's recorded source timestamp.
The value is operational observation metadata and is excluded from canonical
export. Deletion processing is part of the same transaction as the rest of the
build.

`conversation` is explicitly non-rebuildable. Conversation objects, summaries,
episodes, staged claims and transcript-derived links are not admitted to the
rebuildable snapshot, canonical export, authority head or projection accounting.
They require their existing backup path and are not synthesised by this package.

## 3. SQLite logical schema

The implementation may add strictly internal indexes and build bookkeeping, but
the following five application tables and their meanings are required. Internal
bookkeeping must not contain bodies and is excluded from export.

### 3.1 `objects`

Primary key: `ref`.

Columns represent the immutable `catalog-v1` `ObjectRecord`: canonical `ref`,
`kind`, `content_hash`, and admission metadata including tenant, source,
privacy, sensitivity, status, lifecycle, validity interval, tier/stub/layer,
join state, tags, type, epistemic and causal fields. Structured metadata uses a
deterministic JSON encoding and a fixed schema; arbitrary source frontmatter or
a `body`, `text`, `content`, `markdown`, `transcript` or excerpt field is not
accepted.

`content_hash` is exactly 64 lowercase hexadecimal characters for every
rebuildable content object. Privacy uses the `catalog-v1` canonical vocabulary.
Missing note tenant/privacy metadata follows vault defaults; if a required
default is absent or invalid, admission fails closed. The builder never infers
privacy from note prose.

### 3.2 `links`

Each row represents `catalog-v1` `Link`:

`(relation, src, dst, src_kind, dst_kind, origin, weight, evidence,
valid_from, valid_to, epistemic_max)`.

`origin` is exactly `authored`, `derived` or `candidate`. Only `authored` links
are authoritative. A deterministic key over the complete link identity prevents
duplicate rows; array/object evidence is encoded deterministically. Evidence is
structured provenance metadata, not a copy of an object body. Every endpoint is
canonical and every relation passes registry validation.

Existing K3 inputs are imported without altering their original stores:

| Existing K3 input | catalogue `origin` |
| --- | --- |
| `edges` | `authored` |
| `related_edges` | `derived` |
| `entities` | `derived` |

Existing relation and evidence meanings are preserved; importing does not
promote a derived entity or similarity relationship to an authored assertion.
Candidate sidecar rows are loaded separately as `candidate`.

### 3.3 `legacy_ids`

Each row maps one namespaced `legacy_id` to exactly one canonical `ref`.
Mappings must be derivable from L0, such as a `fleet_path:` tag. Concept names
and scoped aliases are not inserted into this table.

The mapping is one-to-one: `legacy_id` is unique and, within the same legacy
namespace, `ref` is unique. A legacy id pointing to two canonical refs, two
legacy ids in the same namespace claiming the same canonical ref, or a mapping
disagreeing with the previous/L0 mapping is a conflict. The builder rejects the
whole build; it never chooses the first row, last row or an automatic merge.

The machine-readable failure has exactly this structure:

```json
{
  "code": "legacy_id_conflict",
  "conflicts": [
    {"legacy_id": "synthetic/example", "refs": ["mem:existing", "mem:incoming"]}
  ]
}
```

`refs` contains every canonical ref claimed for that legacy id, sorted and
deduplicated. The conflict array is sorted by `legacy_id`. No other fields are
added. In particular, errors contain no source text, body excerpt, frontmatter
dump, evidence payload or hash-input bytes. The build exits nonzero and leaves
the previous catalogue unchanged.

### 3.4 `projections`

One row per projection name stores the `catalog-v1` `ProjectionRecord` fields:

`name, kind_set, generation, built_at, authority_head,
embedder_fingerprint, counts{admitted, skipped{reason:n}}, status`.

`status` is `ok`, `stale` or `failed`. Shadow builds do not create or update
rows for existing projections. A future explicitly opted-in projection adapter
may write its own registration, but must use the same snapshot and accounting
rules below.

For each projection, the participating-object denominator is the number of
active rebuildable catalogue objects in that snapshot whose `kind` belongs to
that projection's `kind_set`, before admission filtering. Every participating
object contributes exactly once to `admitted` or one `skipped` reason. Therefore:

```text
admitted + sum(skipped.values()) == participating_object_count
```

The implementation must call `ProjectionRecord.validate` with this denominator.
A mismatch raises/fails with `projection_accounting_mismatch`, aborts the build
and preserves the previous catalogue and projection generation. Conversations
never enter the denominator, numerator or skipped counts. An empty projection
has denominator zero and cannot hide a mismatch by omitting `skipped` reasons.

### 3.5 `tombstones`

Rows contain `ref`, `reason` and `time`, with an index on `ref`; multiple
historical events for one ref are permitted if the implementation retains L0
history. Active tombstones are supplied to `catalog-v1` `admit`, which rejects
them before all other profile rules. Tombstones contain no body and no legacy
id payload.

## 4. Authority head

`projections.authority_head` and the catalogue-level head reported by `status`
and `export` are computed by calling
`memfw-catalog-contract.authority_content_head` directly. The implementation
must not copy, reimplement, prefix, salt or otherwise modify that algorithm.

The `files` argument covers the same rebuildable L0 file snapshot used by the
build, with stable vault-relative ids and SHA-256 of exact bytes. It includes
applicable Markdown/event sources, note files, `note-meta` sidecars and
`_candidates/links` inputs. `meta_items_sha256` is the same metadata-items input
used by the existing QMD call path, including the contract's unavailable value
when metadata items are unavailable. Conversation stores are excluded.

All catalogue rows registered for one build generation record the identical
head value. A changed sidecar or candidate file therefore changes the head even
when no note body changes. Any hash mismatch discovered before replacement fails
the build.

## 5. L0 note metadata sidecars

Human-confirmed note metadata resides at:

```text
note-meta/<sha256(path)>.md
```

`path` is the NFC-normalized POSIX path of the note relative to the notes root
(Leo 2026-11-25, 070-N03), without a leading `./`, URI prefix, heading or chunk
locator. It is the same value as the path in the note's `kh:` ref (a note
exported as `kh:alpha.md` has `path: alpha.md`). The notes root is the
`notes_root` argument of the builder (CLI `memfw catalog build --notes-root
PATH`); when not given it is `<vault>/notes`. The `note-meta/` directory itself
stays under the vault. External notes have no vault-relative path, so the vault
is not the base. The filename digest is
lowercase SHA-256 of the UTF-8 bytes of exactly that path. The file contains a
YAML frontmatter block with this fixed shape:

```yaml
---
path: relative/note.md
tenant: "<canonical tenant>"
privacy: local-private
about:
  - concept:example
---
```

- `path` is required and must equal the path used for the filename digest and
  identify the associated note; mismatch, duplicate ownership or an unknown
  path is a build error.
- `tenant` is required in a confirmed sidecar and uses the vault's canonical
  tenant value (Leo 2026-11-25, 070-N47). The canonical value is the vault's
  default tenant, the empty string `""`; this release reads no vault
  configuration key for it, so a single-tenant vault writes `tenant: ""`.
  `default` is not an alias of `""` and is a tenant mismatch.
- `privacy` is required and uses the `catalog-v1` canonical class or accepted
  legacy spelling; invalid/unknown values fail closed. Absent, null, empty or
  whitespace-only privacy is a missing required field and fails the build; the
  `catalog-v1` §4 "empty → `public`" mapping does not apply to a confirmed
  sidecar (Leo 2026-11-25, 070-N46).
- `about` is a list, empty when absent only if the vault profile permits that
  default. Each item is a canonical concept oid. Each item produces an
  `authored` `about` link from the note object to the concept; it is not written
  into `legacy_ids`.

The reader parses frontmatter only. Everything after the closing frontmatter
delimiter is sidecar body and is ignored, never interpreted as metadata, copied
to the catalogue or included in diagnostics. Hashing the sidecar file for
freshness/authority does not authorize reading its body into an object record.
The sidecar is L0 and read-only to this package; the builder never edits the
note or its sidecar.

## 6. L0 candidate-link sidecars

Candidate files are newline-delimited JSON at:

```text
_candidates/links/*.jsonl
```

Each non-empty line is one JSON object with this fixed logical shape:

```json
{"relation":"explains","src":"mem:a","dst":"kh:relative/note.md#Heading","origin":"candidate","weight":0.5,"evidence":{"producer":"example"},"valid_from":null,"valid_to":null,"epistemic_max":null}
```

Required fields are `relation`, `src`, `dst`, `origin`, `weight` and `evidence`.
`origin` must be the literal string `candidate`; a sidecar cannot inject an
`authored` or `derived` row. `weight` is a finite JSON number. `evidence` is a
JSON object containing provenance metadata and no body/excerpt field.
A sidecar `evidence` that is an array, string, number, boolean or null fails
the build (Leo 2026-11-25, C4); array evidence stays allowed only for the K3
imports covered by §3.2.
`valid_from`, `valid_to` and `epistemic_max` are optional and otherwise null;
`src_kind` and `dst_kind` are derived from canonical refs, not trusted as
sidecar overrides. Unknown fields are rejected rather than silently persisted.

Malformed JSON, a non-object line, a duplicate conflicting candidate, an invalid
endpoint or an unknown relation fails the build. Candidate files and their
ordering are read-only inputs; loading them never approves a candidate or writes
to an object field. Export sorting makes filesystem enumeration order
irrelevant.

## 7. Build transaction and atomic replacement

Every build constructs a complete temporary SQLite database in the destination
directory (therefore on the same filesystem). It never mutates the live database
in place. A single database transaction covers schema/version validation and all
`objects`, `links`, `legacy_ids`, `projections` and `tombstones` changes for the
generation. Internal incremental reads from the old database are complete
before the replacement commit point.

The build sequence is:

1. acquire the vault's single-builder lock;
2. read and hash the L0 snapshot and construct/validate the temporary database;
3. run reference, relation, one-to-one legacy-id, no-body and projection
   accounting checks;
4. commit and close the temporary database successfully, with no unfinalized
   SQLite statements and no required `-wal`/`-shm` sidecar;
5. atomically install it with `os.replace(temp_path, catalog_path)`.

Atomic replacement is the commit point and the final fallible build operation;
after it succeeds the command reports the new generation. Any error before that
point rolls back the temporary transaction and removes only temporary files.
The previous `catalog.sqlite3` is neither opened for write nor replaced, so it
remains available and unchanged. This includes I/O, parse, registry, legacy-id,
accounting, hash and validation failures. A crashed or cancelled build likewise
cannot expose a partial new catalogue.

The builder must not replace the live database by copying individual tables or
by swapping WAL files separately. Readers open the database read-only. A second
builder cannot race the lock and overwrite a generation based on another input
snapshot.

Single-writer lock (Leo 2026-11-27, QUESTION-3 / Kimi Q2): every writer of the
catalog database — `CatalogBuilder.build` and `record_projection` alike — takes
an exclusive `flock` on `<db>.lock` (the database path plus `.lock`) before it
reads state it will write back, and holds it until its write (for build, the
atomic replacement) is durable. A writer that cannot get the lock within 30
seconds fails with reason code `catalog_lock_timeout` and writes nothing; the
wait can be changed with the environment variable `MEMFW_CATALOG_LOCK_TIMEOUT`
(seconds, positive integer). A lock file left behind by a dead process must not
block later writers (flock is released when the holder exits).

## 8. Canonical export and rebuild identity

`export` emits a UTF-8 canonical JSON document with exactly this top-level
shape and array ordering:

```json
{
  "format": "memfw-catalog-export-v1",
  "authority_head": "<64 lowercase hex>",
  "objects": [],
  "links": [],
  "legacy_ids": [],
  "projections": [],
  "tombstones": []
}
```

Serialization is equivalent to:

```python
json.dumps(document, sort_keys=True, ensure_ascii=False,
           separators=(",", ":"), allow_nan=False) + "\n"
```

The digest is SHA-256 of those exact UTF-8 bytes, including the final newline.
No timestamps, random identifiers or platform-dependent paths are inserted.

The fixed member rules are:

- `objects`: all `ObjectRecord` metadata fields in their fixed contract shape,
  sorted by `ref`; no internal dirty state or observation timestamps;
- `links`: complete `Link` values, sorted lexicographically by
  `(relation, src, dst, origin, canonical_evidence_json, valid_from, valid_to)`;
- `legacy_ids`: objects with only `legacy_id` and `ref`, sorted by
  `(legacy_id, ref)`;
- `projections`: objects with only `name`, `kind_set`, `authority_head`,
  `embedder_fingerprint` and canonical `counts`, sorted by `name`;
- `tombstones`: objects with only `ref` and `reason`, sorted by `(ref, reason)`.

Export excludes `built_at`, projection `generation` and runtime `status`,
tombstone observation `time`, database paths, SQLite rowids, lock/build timing,
file sizes, mtimes/inodes, temporary names, software host details and all other
volatile fields. Structurally absent optional values use the fixed contract's
null/empty defaults rather than being omitted at random. Candidate file order,
table insertion order and incremental reuse do not affect output.

For the same rebuildable L0 snapshot and contract version, deleting
`catalog.sqlite3` and rebuilding from scratch must produce byte-identical
canonical JSON and therefore the same SHA-256 as the previous full export. The
comparison is over canonical JSON, never SQLite file bytes. Conversations are
outside this invariant. Performance measurements and synthetic scale results
are implementation report data, not values fixed by this contract.

## 9. CLI

The package exposes these `PANEL_OPS` commands:

```text
memfw catalog build  [--vault PATH] [--database PATH]
memfw catalog status [--vault PATH] [--database PATH]
memfw catalog export [--vault PATH] [--database PATH]
```

The default database is the vault's `catalog.sqlite3`. `build` performs the
transactional shadow build above. `status` opens an existing catalogue
read-only and reports schema/contract version, authority head, deterministic
object/link/tombstone counts and projection freshness metadata; it does not
build or repair anything. `export` writes only canonical JSON to stdout (or an
explicitly requested output destination) and its diagnostic digest does not
alter the database.

All three commands are shadow-only by default and have no implicit projection
side effects. Build conflicts and accounting failures exit nonzero, emit the
fixed machine-readable error where specified, and leave the old database in
place. Normal CLI output and logs contain metadata and hashes only, never L0
body text.

Empty values (Leo 2026-11-25, 070-N50): where a catalog command accepts
`--tenant`, `--tenant ''` selects the default tenant (`""`). The
`MEMFW_CATALOG_ADMIT_QMD` switch is parsed as `admit-everywhere-v1` §1 states:
only `1` turns it on.

## 10. Required acceptance properties

Implementation tests use synthetic vaults only and must demonstrate at least:

1. schema and records contain no body fields or body payloads;
2. unchanged content is incrementally reusable, changed content and sidecars
   are rehashed, and deletion produces a body-free tombstone;
3. the stored authority head exactly equals the contract function's result;
4. full delete-and-rebuild canonical exports have identical SHA-256;
5. malformed input, legacy-id conflict and accounting mismatch preserve the old
   database and its generation;
6. the fixed legacy conflict list is deterministic and body-free;
7. sidecar frontmatter and candidate JSONL are read-only, validated and mapped
   to the required origins;
8. K3 `edges`, `related_edges` and `entities` import as `authored`, `derived`
   and `derived` respectively without changing their legacy stores;
9. conversations are excluded from rebuild and accounting invariants; and
10. default CLI operations cause no existing projection writes or behaviour
    changes.
