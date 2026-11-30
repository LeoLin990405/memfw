# rev37 one-time embedder re-embedding runbook

## Status

**Proposed operational procedure; not an approval and not an execution record.**
This runbook implements the future approved M5/M4 operation required by
[`embedder-fingerprint-v1`](../contracts/embedder-fingerprint-v1.md). It does not
perform re-embedding, cutover, rollback, or deletion by itself.

All values shown as shell variables must come from the Leo-approved rev37 change
record. This document intentionally supplies **no production endpoint, model
name, model artifact path, golden-set path, source path, or acceptance
threshold**. Do not fill missing values from a running server, an old example,
or a default CLI value.

The operation has two independent approval gates:

1. **Build approval:** permission to create candidate derived data and a new
   Qdrant collection, and to send the approved source/query scope to the frozen
   embedder endpoints.
2. **Cutover approval:** permission to change production configuration only
   after candidate completeness and isolated old/new evaluations have been
   reviewed.

A rollback to the preserved old generation is always the preferred abort path.
No cleanup is part of either gate.

## Non-goals and hard prohibitions

- Do not change authoritative Markdown memories, notes, concepts, or source
  event logs. Only derived projections and explicitly approved runtime
  configuration are in scope.
- Do not select a model, infer a model version, invent an artifact digest,
  create a golden set during the run, or choose acceptance thresholds after
  seeing candidate results.
- Do not use `memfw notes shadow` as the old/new **model** comparison. Its CLI
  constructs both indexes with one `--endpoint`, `--model`, and `--dimension`;
  it is a same-embedder index-generation comparison only.
- Do not evaluate both arms in one long-lived process. Old and new embedders,
  environments, indexes, and Qdrant collections require separate processes.
- Do not overwrite, rename over, re-vectorize, or delete the old Qdrant
  collection. Never point the new embedder at `OLD_COLLECTION`.
- Do not reuse the old notes DB, old hybrid DB, or old hybrid manifest as the
  candidate destination. Do not mix files from different generations.
- Do not create one collection per kind. The rev37 collection is one
  `memfw-<full64>` collection containing admitted `memory`, `note`, and
  `concept` points distinguished by payload `kind` and filters. Do not mix
  multiple fingerprints in that collection.
- Do not claim a new recall resolver, a default query lane, or recall readiness
  from a successful sync. Those are outside this revision.
- Do not rebuild related semantic edges in this operation. Preserve the prior
  `MEMFW_CATALOG_EMBEDDER_RELATED` state.
- **Retain the old collection and all old rollback artifacts for one complete
  version cycle after successful cutover. Never delete them automatically.**

## Existing CLI facts and write classes

The command facts below come from the current
[notes index guide](notes-index.md), the rev37 Qdrant
[CLI](../packages/adapters/memfw-adapter-qdrant/src/memfw_adapter_qdrant/cli.py),
and its
[synchronization implementation](../packages/adapters/memfw-adapter-qdrant/src/memfw_adapter_qdrant/sync.py).
The [Qdrant adapter guide](adapter-qdrant.md) supplies the common legacy
availability, privacy, batching, and retry behavior.

### Command truth

- `memfw-adapter-qdrant sync` synchronizes `memory` points,
  `memfw-adapter-qdrant sync-notes` synchronizes `note` chunks, and
  `memfw-adapter-qdrant sync-concepts` synchronizes `concept` points. Each
  command creates a missing target collection and payload indexes, embeds and
  upserts admitted inputs, and performs kind-scoped stale-point deletion. The
  three commands must target one `memfw-<full64>` collection; their separate
  reports do not authorize separate collections.
- All three sync commands accept `--vault`, `--url`, `--collection`,
  `--clearance`, `--api-key-env`, `--allow-remote`, `--embedding-timeout`,
  `--embedding-batch-size`, and `--max-seconds`. `sync-notes` additionally
  requires `--notes-root`; `sync-concepts` reads `<vault>/concepts` and takes no
  concept-root option. `sync-notes` and `sync-concepts` refuse to run when
  `MEMFW_CATALOG_EMBEDDER_QDRANT` is off.
- Batches can commit before a later failure. Require exit 0 and a complete
  report from every kind; a partial report is not a successful build. The sync
  lock is scoped to Qdrant URL, collection, and vault, so run the three commands
  sequentially rather than concurrently.
- `memfw-adapter-qdrant status ...` checks the vault, embedder presence,
  Qdrant server version, and collection existence. Its Qdrant requests are
  read-only; it does not prove vector completeness or quality.
- `memfw notes index --root ... --db ... --endpoint ... --model ...
  --dimension ...` writes a derived SQLite notes index and never writes the
  source notes tree. It can checkpoint an interrupted build. A remote embedder
  receives only the scope admitted by the approved privacy configuration.
- `memfw notes status --db ...` and `memfw notes manifest-verify --db ...
  --manifest ...` are local read-only checks.
- `memfw notes manifest-write --db ... --out ...` writes a manifest for the
  specified derived DB.
- `memfw notes eval --queries ... --db ... --endpoint ... --model ...
  --dimension ...` reads one existing index but sends evaluation queries to the
  selected embedder. Redirecting its JSON output writes a local report.
- `memfw notes shadow` is read-only for the two indexes and never switches
  production, but it shares one embedder configuration between them. It is
  forbidden for this runbook's cross-model gate.
- `memfw index rebuild` rebuilds the memory FTS5 index. It is **not** a hybrid
  vector rebuild command and is not a substitute for the candidate hybrid
  procedure below.

### Required classification before every invocation

| Operation | Class | Actual effect / restriction |
|---|---|---|
| Fingerprint helper, artifact hash, path-inequality checks | Local read-only | Computes or compares values; no service call. |
| `memfw notes status` | Local read-only | Reads the specified derived DB. |
| `memfw notes manifest-verify` | Local read-only | Reads the specified DB and manifest as a pair. |
| `memfw-adapter-qdrant status` | Remote read-only | Reads Qdrant server/collection state; not an offline check. |
| `memfw notes eval` | Store-read-only; online inference | Does not rebuild the index, but calls the selected embedder. Output redirection writes a report. |
| `memfw notes search` without `--feedback-db` | Store-read-only; online inference | May call the embedder. Do not attach a feedback/trace DB in the dual run. |
| `memfw notes index` | Derived-data write; online inference | Writes only the explicitly targeted notes DB and sends admitted text to the embedder. |
| `memfw notes manifest-write` | Derived-data write | Writes the explicitly targeted manifest. |
| Isolated `MemoryHybridRetriever.rebuild()` | Derived-data write; online inference | Writes the explicitly targeted hybrid DB and manifest. A configured catalog DB may also receive registration; never use the live catalog for a shadow build. |
| `memfw-adapter-qdrant sync`, `sync-notes`, and `sync-concepts` | **Online write; online inference** | Each creates the target collection if absent, writes indexes/points, and deletes stale points only for its own kind **in that target collection**. During build, every command must target the same `NEW_COLLECTION`; `sync-notes` also requires `--notes-root`. |
| Backup/copy of config, DBs, manifests, and reports | Local derived-data write | Creates rollback evidence; never modify the preserved original. Use a SQLite-consistent backup, including required sidecars. |
| Runtime config deployment, active DB/manifest installation, service restart | **Production cutover/rollback write** | Requires the corresponding Leo gate or an abort/rollback decision. |
| Collection deletion | Destructive online write | Not authorized by this runbook; no automatic or scheduled deletion is permitted. |

Read-only does **not** mean offline. Evaluation and search can disclose query
text to the configured endpoint, and indexing can disclose admitted source
text. Confirm endpoint locality and privacy scope before either activity.

## Leo approval gate

### Gate A — authorize candidate writes

Leo must sign a change record containing all of the following before any
candidate index build or Qdrant `sync`:

- old and new model, explicit version, dimension, exact query instruction, and
  exact document instruction;
- old and new model artifact SHA-256 values and the approved verification
  method;
- old and new endpoint references, locality/privacy decision, and credential
  reference (never the credential itself);
- frozen source snapshot or authority head, chunker/generation settings, and
  admission scope;
- frozen golden-set identifier and content hash, evaluation settings, and
  predeclared acceptance thresholds;
- `OLD_COLLECTION`, computed `NEW_COLLECTION`, all old/new DB and manifest
  paths, and proof that every candidate destination is distinct;
- M5/M4 host allocation, capacity plan, batch/timeout settings, and the
  dual-run window;
- backup locations, retention start/end definition, rollback owner, and
  validation queries.

No numeric threshold or resource size is prescribed here; the signed record is
the only source of those values.

### Gate B — authorize cutover

Leo must review and approve, against the predeclared record:

- complete candidate sync/index reports and matching authority heads;
- canonical full 64-hex fingerprints and matching DB/manifest pairs;
- old and new evaluation reports produced by separate processes with their
  respective embedders;
- per-query regressions, privacy/admission results, failure behavior, and
  observed resource/latency results;
- negative checks proving `embedder_mismatch` fails closed before query
  embedding, with zero results and no lexical/rerank/related fallback or
  automatic rebuild;
- a rehearsed rollback and confirmation that every old artifact remains
  readable and retained.

A failed or incomplete Gate B leaves production on the old generation. A
partial candidate is evidence for diagnosis, not a deployable candidate.

## Frozen identity and resource allocation

### Embedder and artifact freeze

For each arm, record the exact UTF-8 values of:

| Field | rev37 requirement |
|---|---|
| `MODEL` | Frozen model identifier; never inferred from an endpoint response. |
| `VERSION` | Explicit version. Record an empty value as intentionally empty; never infer it from server, chunker, or document versions. |
| `DIMENSION` | Exact vector dimension used by both document and query paths. |
| `QUERY_INSTRUCTION` | Exact bytes represented as UTF-8, including whitespace. Empty preserves legacy input bytes. |
| `DOCUMENT_INSTRUCTION` | Same rules as the query instruction. Non-empty instructions must affect actual embedded input, not only metadata. |
| `ARTIFACT_SHA256` | Full SHA-256 of the approved model artifact, verified by the approved method. This is separately frozen even though it is not a field in the canonical fingerprint. |

The canonical fingerprint is computed only with the deployed contract package:

`sha256(model|version|dimension|query_instr|doc_instr)`, encoded as UTF-8 and
rendered as full lowercase hexadecimal. Do not use the legacy 16-hex adapter or
notes marker as the rev37 identity.

The following local, read-only template uses the contract helper. It assumes
`NEW_MODEL`, `NEW_VERSION`, `NEW_DIMENSION`, `NEW_QUERY_INSTRUCTION`, and
`NEW_DOCUMENT_INSTRUCTION` are already exported from the approved record:

```sh
NEW_FINGERPRINT="$(
python - <<'PY'
import os
from memfw_catalog_contract import embedder_fingerprint

print(embedder_fingerprint(
    os.environ["NEW_MODEL"],
    os.environ["NEW_VERSION"],
    int(os.environ["NEW_DIMENSION"]),
    os.environ["NEW_QUERY_INSTRUCTION"],
    os.environ["NEW_DOCUMENT_INSTRUCTION"],
))
PY
)"
NEW_COLLECTION="memfw-${NEW_FINGERPRINT}"
export NEW_FINGERPRINT NEW_COLLECTION

python - <<'PY'
import os
import re

fingerprint = os.environ["NEW_FINGERPRINT"]
assert re.fullmatch(r"[0-9a-f]{64}", fingerprint), "canonical full64 required"
assert os.environ["NEW_COLLECTION"] == "memfw-" + fingerprint
assert os.environ["NEW_COLLECTION"] != os.environ["OLD_COLLECTION"]
for name in ("OLD_ARTIFACT_SHA256", "NEW_ARTIFACT_SHA256"):
    assert re.fullmatch(r"[0-9a-f]{64}", os.environ[name]), name
PY
```

Repeat the helper with `OLD_` inputs for the change record, but do not require a
legacy old projection to contain that newly computed canonical value. Old and
new artifact SHAs may be identical for an instructions/version-only migration.
If an observed artifact SHA differs from the approved value for that arm, stop
even when the five fingerprint fields are unchanged.

### M5/M4 execution resources

- Reserve the approved M5 or M4 host for the complete build and evaluation
  window. Record the exact chip, physical memory, OS/runtime versions, free
  disk, model-serving allocation, and other tenants in the run evidence.
- Capacity must cover the old generation, new generation, SQLite sidecars,
  Qdrant data, consistent backups, evaluation reports, and temporary build
  space. Derive sizes and duration from a non-production rehearsal; this
  runbook supplies no estimates.
- Run old and new embedder evaluations in fresh, separate processes. Run them
  sequentially unless the approved capacity plan explicitly allows parallel
  execution. Do not share mutable environment, active DB paths, feedback
  stores, registration DBs, or model caches whose contents can change identity.
- Batch size and timeout are operational settings, not fingerprint fields.
  Freeze their approved values and record failures. A timeout, rejected input,
  rate limit, or resource-pressure retry must not silently change the model,
  instructions, dimension, source snapshot, or acceptance rule.

## Procedure

### 1. Preserve and verify the old generation

1. Quiesce projection writers for the backup operation. Record the current
   source/authority head and the active old configuration.
2. Make consistent, readable backups of the active config, old notes DB and
   manifest, old hybrid DB and manifest, and any rollback registration state.
   Preserve SQLite sidecars as required by the backup method. These are local
   derived-data writes. If either old manifest is absent, stop and obtain an
   explicit legacy-rollback amendment; never synthesize a hybrid manifest with
   the generic notes `manifest-write` command.
3. Leave `OLD_COLLECTION` untouched and production on the old embedder. Record
   its configured name; do not assume a legacy or fingerprint-based naming
   scheme.
4. Assert that all candidate paths differ from all active and preserved old
   paths, and that `NEW_COLLECTION != OLD_COLLECTION`. Initial candidate DB
   paths must not exist. A later resume may use the same candidate only after
   its fingerprint and source head have been revalidated.

### 2. Build the new generation first

No production config changes occur in this step.

#### 2.1 Create and populate the new Qdrant collection

First run the remote read-only preflight in a fresh new-arm process. The
expected result before creation is `no_collection`; any existing collection,
`embedder_mismatch`, dimension mismatch, or unexpected success is a stop.

```sh
(
  export MEMFW_EMBEDDING_URL="$NEW_ENDPOINT"
  export MEMFW_EMBEDDING_MODEL="$NEW_MODEL"
  export MEMFW_EMBEDDING_DIMENSION="$NEW_DIMENSION"
  export MEMFW_EMBEDDING_VERSION="$NEW_VERSION"
  export MEMFW_EMBEDDING_QUERY_INSTRUCTION="$NEW_QUERY_INSTRUCTION"
  export MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION="$NEW_DOCUMENT_INSTRUCTION"
  export MEMFW_CATALOG_EMBEDDER_QDRANT=1
  memfw-adapter-qdrant status \
    --vault "$VAULT" --url "$QDRANT_URL" --collection "$NEW_COLLECTION"
)
```

After Gate A, run all three candidate sync commands sequentially. The first
command creates `memfw-<full64>` when missing; the next two populate the same
collection. Every command is an **online write**, and the `&&` chain stops at
the first incomplete or failed command:

```sh
(
  export MEMFW_EMBEDDING_URL="$NEW_ENDPOINT"
  export MEMFW_EMBEDDING_MODEL="$NEW_MODEL"
  export MEMFW_EMBEDDING_DIMENSION="$NEW_DIMENSION"
  export MEMFW_EMBEDDING_VERSION="$NEW_VERSION"
  export MEMFW_EMBEDDING_QUERY_INSTRUCTION="$NEW_QUERY_INSTRUCTION"
  export MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION="$NEW_DOCUMENT_INSTRUCTION"
  export MEMFW_CATALOG_EMBEDDER_QDRANT=1
  memfw-adapter-qdrant sync \
    --vault "$VAULT" --url "$QDRANT_URL" --collection "$NEW_COLLECTION" \
    --embedding-batch-size "$APPROVED_QDRANT_BATCH_SIZE" \
    --embedding-timeout "$APPROVED_QDRANT_TIMEOUT" \
    --max-seconds "$APPROVED_QDRANT_MAX_SECONDS" && \
  memfw-adapter-qdrant sync-notes \
    --vault "$VAULT" --notes-root "$NOTES_ROOT" \
    --url "$QDRANT_URL" --collection "$NEW_COLLECTION" \
    --embedding-batch-size "$APPROVED_QDRANT_BATCH_SIZE" \
    --embedding-timeout "$APPROVED_QDRANT_TIMEOUT" \
    --max-seconds "$APPROVED_QDRANT_MAX_SECONDS" && \
  memfw-adapter-qdrant sync-concepts \
    --vault "$VAULT" --url "$QDRANT_URL" --collection "$NEW_COLLECTION" \
    --embedding-batch-size "$APPROVED_QDRANT_BATCH_SIZE" \
    --embedding-timeout "$APPROVED_QDRANT_TIMEOUT" \
    --max-seconds "$APPROVED_QDRANT_MAX_SECONDS"
)
```

Use the approved clearance, remote-access, API-key-environment, and vault-id
configuration without placing secrets in the command or run evidence. Each
`--max-seconds` value is that command's budget, not a total three-command
budget. Do not run the commands concurrently: they use the same URL,
collection, and vault sync lock.

Require exit 0, `remaining=0`, the approved per-kind admission counts, and no
unexpected rejection/failure code from **all three reports**. If any command is
incomplete, diagnose and resume the incomplete kind only against the same
`NEW_COLLECTION`, then revalidate every kind. Never substitute a different
collection for notes or concepts.

The three commands preserve one mixed-kind collection with kind-scoped
scroll/delete accounting:

- `sync` writes admitted `memory` points;
- `sync-notes --notes-root "$NOTES_ROOT"` reads contained, non-symlink UTF-8
  Markdown with fail-closed privacy and writes admitted `note` chunks;
  unknown/private notes are never embedded;
- `sync-concepts` reads `<vault>/concepts` and writes only admitted active,
  unmerged `concept` points with valid, non-conflicting metadata;
- every point uses the same canonical new fingerprint and carries `kind`,
  canonical `ref`, `tenant`, `vault`, `embedder`, and `sha`; note chunks also
  carry their parent/segment refs and memory points retain `memory_id`;
- tombstone and stale-point deletion for one kind cannot delete another kind's
  points.

`sync-notes` does not register a recall lane or authority head, and none of
these reports alone establishes recall readiness. Keep the separate rev37
new-kind authority/accounting evidence required before enablement. Verify
collection status plus read-only per-kind payload/count checks afterward;
status alone is not completeness evidence.

#### 2.2 Build the candidate notes DB and manifest

Run in a fresh new-arm process. This is a derived-data write plus embedder
inference, targeted only at `NEW_NOTES_DB`:

```sh
(
  export MEMFW_EMBEDDING_VERSION="$NEW_VERSION"
  export MEMFW_EMBEDDING_QUERY_INSTRUCTION="$NEW_QUERY_INSTRUCTION"
  export MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION="$NEW_DOCUMENT_INSTRUCTION"
  export MEMFW_CATALOG_EMBEDDER_NOTES=1
  memfw notes index \
    --root "$NOTES_ROOT" --db "$NEW_NOTES_DB" \
    --endpoint "$NEW_ENDPOINT" --model "$NEW_MODEL" \
    --dimension "$NEW_DIMENSION" \
    --batch-size "$APPROVED_NOTES_BATCH_SIZE" \
    --commit-every "$APPROVED_NOTES_COMMIT_EVERY"
)
```

Do not use `--max-files` for the final full candidate. Preserve the approved
remote/privacy option exactly; never widen admission to finish a build.

Write and then verify the candidate manifest. The first command writes derived
metadata; the next two are read-only:

```sh
memfw notes manifest-write --db "$NEW_NOTES_DB" --out "$NEW_NOTES_MANIFEST"
memfw notes status --db "$NEW_NOTES_DB"
memfw notes manifest-verify \
  --db "$NEW_NOTES_DB" --manifest "$NEW_NOTES_MANIFEST"
```

The manifest fingerprint must equal `NEW_FINGERPRINT`, and counts/dimension
must match the approved build evidence.

#### 2.3 Build the candidate hybrid DB and manifest

Use the rev37-approved isolated `MemoryHybridRetriever.rebuild()` entry point
with an explicitly constructed new embedder and all of these boundaries:

- `index_path=NEW_HYBRID_DB` and `manifest_path=NEW_HYBRID_MANIFEST`;
- `MEMFW_CATALOG_EMBEDDER_HYBRID=1` and the frozen new version/instructions;
- no live `MEMFW_CATALOG_DB`: use the rev37 shadow-registration mechanism or an
  isolated catalog copy so the live `hybrid` projection row is not replaced;
- no production read service, access recording, autowarm, or feedback store;
- the same frozen source/authority head and admission scope as the other
  candidate projections.

The rebuild writes the candidate hybrid DB and its paired manifest. Do not run
`memfw index rebuild` for this purpose. Verify the pair read-only:

```sh
memfw notes status --db "$NEW_HYBRID_DB"
memfw notes manifest-verify \
  --db "$NEW_HYBRID_DB" --manifest "$NEW_HYBRID_MANIFEST"
```

Again, the manifest fingerprint must equal `NEW_FINGERPRINT`. If any candidate
component has a different fingerprint, source head, chunker, or admission
scope, stop and rebuild the inconsistent component; do not average or waive
the mismatch.

### 3. Dual-run old and new without changing production

Production continues to read the old collection/config/DBs. The dual run is a
read-only evaluation of both generations, not a dual write and not a gradual
cutover. Use the same frozen golden cases, source snapshot, retrieval settings,
and predeclared rules for both arms.

#### 3.1 Notes: separate evaluation processes

For a legacy old arm whose frozen instruction inputs are empty and whose prior
fingerprint switches were off, the old process template is:

```sh
(
  unset MEMFW_CATALOG_EMBEDDER_NOTES
  memfw notes eval \
    --queries "$FROZEN_GOLDEN" --db "$OLD_NOTES_DB" \
    --endpoint "$OLD_ENDPOINT" --model "$OLD_MODEL" \
    --dimension "$OLD_DIMENSION" --mode "$APPROVED_EVAL_MODE" \
    --candidates "$APPROVED_EVAL_CANDIDATES" --limit "$APPROVED_EVAL_LIMIT"
) > "$OLD_NOTES_EVAL_REPORT"
```

Use the exact frozen old switch state if it differs. If the old arm has
non-empty instructions, do **not** silently drop them: run the approved old
production-equivalent isolated evaluation harness instead of this CLI
template.

The new process is separate and uses the new embedder and DB:

```sh
(
  export MEMFW_EMBEDDING_VERSION="$NEW_VERSION"
  export MEMFW_EMBEDDING_QUERY_INSTRUCTION="$NEW_QUERY_INSTRUCTION"
  export MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION="$NEW_DOCUMENT_INSTRUCTION"
  export MEMFW_CATALOG_EMBEDDER_NOTES=1
  memfw notes eval \
    --queries "$FROZEN_GOLDEN" --db "$NEW_NOTES_DB" \
    --endpoint "$NEW_ENDPOINT" --model "$NEW_MODEL" \
    --dimension "$NEW_DIMENSION" --mode "$APPROVED_EVAL_MODE" \
    --candidates "$APPROVED_EVAL_CANDIDATES" --limit "$APPROVED_EVAL_LIMIT"
) > "$NEW_NOTES_EVAL_REPORT"
```

Both commands leave their indexes unchanged but perform online inference and
write local JSON reports. Compare the two reports and per-query outcomes
outside either embedder process. Do not feed both DBs to `notes shadow`.

#### 3.2 Qdrant and hybrid: isolated read-only harnesses

Use the approved rev37 read-only evaluation harnesses in separate old/new
processes:

- old arm: frozen old embedder, `OLD_COLLECTION`, old hybrid DB/manifest, and
  prior switch state;
- new arm: frozen new embedder, `NEW_COLLECTION`, new hybrid DB/manifest, and
  canonical switches on;
- identical frozen cases and budgets, with access recording, autowarm,
  feedback/trace writes, registration writes, automatic rebuild, and automatic
  deletion disabled;
- no service configuration changes and no new default production query lane.

For each arm, verify that the embedder identity used for the query matches the
projection identity before comparing quality. Treat `embedder_mismatch`, an
unapproved FTS/degraded answer, a withheld query, or an automatic rebuild as a
harness failure, not a zero-quality model result.

Run explicit negative checks against the new projections with a non-matching
query embedder. The required result is `embedder_mismatch` and zero results
before query embedding, with no lexical, related/entity, rerank, warming, or
rebuild fallback. Preserve these results for Gate B.

### 4. Refresh to the cutover head and review

1. If authoritative sources advanced during the build, obtain the approved new
   authority head and incrementally refresh every candidate projection with
   the new embedder. Sequentially rerun `sync`,
   `sync-notes --notes-root "$NOTES_ROOT"`, and `sync-concepts` with the same
   approved parameters and the same `NEW_COLLECTION`; these Qdrant refreshes
   are online writes. Candidate notes/hybrid refreshes remain derived-data
   writes.
2. Re-run manifest/count/completeness checks and the affected evaluations. If
   the source head cannot be made consistent across candidates, stop.
3. Present both old/new reports, build evidence, privacy results, resource
   results, negative checks, and the rollback rehearsal to Leo.
4. Do not change production until Gate B is explicitly approved.

### 5. Cut over as one generation

Use a quiesced or read-only maintenance window so requests cannot observe a
mixture of old and new projections.

1. Reconfirm the approved source head, candidate completeness, backups, and
   `NEW_COLLECTION != OLD_COLLECTION`.
2. Deploy the frozen new embedder settings: endpoint, model, version,
   dimension, exact instructions, and verified artifact identity.
3. Point the Qdrant adapter configuration to `NEW_COLLECTION`; for the existing
   config surface this is the relevant
   `runtime.recall.adapters[].options.collection` value.
4. Point notes runtime configuration at `NEW_NOTES_DB` and its verified
   manifest pairing; for the existing config surface this is
   `runtime.recall.notes.index`. Preserve the approved root/privacy settings.
5. Install or select `NEW_HYBRID_DB` and `NEW_HYBRID_MANIFEST` as one matched
   generation using the rev37-approved active-path mechanism. Quiesce
   readers/writers, preserve the old pair first, and handle SQLite sidecars
   consistently. Use a single generation-pointer activation if the deployment
   supports one; otherwise complete both controlled replacements before any
   reader resumes, without treating two independent renames as inherently
   atomic. Never install only one member of the pair.
6. Enable `MEMFW_CATALOG_EMBEDDER_QDRANT`,
   `MEMFW_CATALOG_EMBEDDER_NOTES`, and `MEMFW_CATALOG_EMBEDDER_HYBRID` for the
   new generation. Leave `MEMFW_CATALOG_EMBEDDER_RELATED` at its prior state.
7. Restart the affected service in a fresh new-arm process. Perform read-only
   smoke checks for collection identity, DB/manifest identity, result health,
   and expected mismatch behavior. Do not run a rebuild as a smoke check.

Config deployment, active-file installation, and restart are production
writes. Record the cutover time and retention-cycle start immediately.

### 6. Retain for one complete version cycle

For one complete version cycle after successful cutover, retain all of the
following in readable form:

- `OLD_COLLECTION` and its old embedder identity;
- old runtime configuration and artifact/version/instruction record;
- old notes DB and old notes manifest;
- old hybrid DB and old hybrid manifest;
- old/new evaluation reports, source/authority heads, backups, and cutover
  evidence.

Also retain the new collection and candidate artifacts needed for diagnosis
during the rollback window. Do not schedule deletion at cutover. Any eventual
cleanup requires a separate change and explicit Leo approval after the full
cycle; it is not part of rev37.

## Full rollback

Rollback does not delete or overwrite either generation with the other. Keep a
pristine preserved copy of the old files even if a restored active copy later
needs an incremental old-model refresh.

| Layer | Rollback action | Required verification | Write class |
|---|---|---|---|
| Qdrant collection | Point configuration back to the preserved `OLD_COLLECTION`. Never rename `NEW_COLLECTION` over it and never populate the old collection with new-model vectors. | Remote read-only status plus old-embedder/projection identity and read-only query checks. | Config is a production write; status/query are read-only with inference as applicable. |
| Runtime config | Restore the frozen old endpoint, model, version, dimension, instructions, artifact identity, Qdrant collection, notes path, hybrid paths, and all prior switch states. For a legacy old generation, unset the new notes/hybrid/Qdrant switches rather than leaving canonical checks against legacy metadata. | Compare deployed config with the preserved old record in a fresh old-arm process. | Production rollback write. |
| Notes DB | Point to the preserved old notes DB/manifest pair, or restore that pair to the approved active paths under quiescence. Handle SQLite sidecars consistently. | `memfw notes status` on the old DB and `memfw notes manifest-verify --db "$OLD_NOTES_DB" --manifest "$OLD_NOTES_MANIFEST"`; then old-arm read-only queries. | Restore is a production/local derived-data write; checks are read-only. |
| Hybrid DB and manifest | Restore/select the preserved old hybrid DB **and** old hybrid manifest together. Never reuse the new manifest or copy only one file. | `memfw notes status` on the old hybrid DB, `memfw notes manifest-verify --db "$OLD_HYBRID_DB" --manifest "$OLD_HYBRID_MANIFEST"`, and old-arm read-only hybrid queries. | Restore is a production/local derived-data write; checks are read-only. |

Execute rollback as follows:

1. Quiesce new writers/readers and record the failing evidence and current
   authority head. Do not delete the new collection or candidate DBs.
2. Restore all four layers in the table as one old generation; do not run a
   mixed old/new service.
3. If sources advanced after the old projections were frozen, first preserve
   the rollback evidence. Then, using the old embedder in a fresh old-arm
   process, either:
   - incrementally sync the restored old Qdrant collection to the approved
     current head (an **online write** using only the old model), and update a
     restored active old notes/hybrid copy (derived-data writes); or
   - build fresh rollback-candidate DBs with the old model, verify their old
     manifests, and install each DB/manifest pair under quiescence.
4. Never use the new embedder to “catch up” an old projection. Never rebuild
   new vectors into `OLD_COLLECTION` or an old DB path.
5. Restart in a fresh old-arm process. Run read-only smoke and mismatch checks,
   confirm expected non-degraded semantic operation, and record the restored
   authority head.
6. Preserve both generations for investigation. No automatic deletion follows
   a rollback.

If rollback is needed before cutover, leave the old production configuration
untouched, stop candidate work, and preserve the partial candidate for
diagnosis. No collection or DB deletion is authorized.

## References

- [`contracts/embedder-fingerprint-v1.md`](../contracts/embedder-fingerprint-v1.md)
- [`docs/adapter-qdrant.md`](adapter-qdrant.md)
- [`docs/notes-index.md`](notes-index.md)
- [`docs/cli-mcp-parity.md`](cli-mcp-parity.md)
- [`src/memfw/cli.py`](../src/memfw/cli.py)
- [`src/memfw/memory_hybrid.py`](../src/memfw/memory_hybrid.py)
- [`packages/adapters/memfw-adapter-qdrant/src/memfw_adapter_qdrant/cli.py`](../packages/adapters/memfw-adapter-qdrant/src/memfw_adapter_qdrant/cli.py)
- [`packages/adapters/memfw-adapter-qdrant/src/memfw_adapter_qdrant/sync.py`](../packages/adapters/memfw-adapter-qdrant/src/memfw_adapter_qdrant/sync.py)
- [`packages/adapters/memfw-adapter-qdrant/src/memfw_adapter_qdrant/sources.py`](../packages/adapters/memfw-adapter-qdrant/src/memfw_adapter_qdrant/sources.py)
