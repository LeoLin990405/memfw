# Contract: admit-everywhere-v1

Status: v1.0, 2026-11-23. Depends on `catalog-v1` and `catalog-store-v1`.

## 1. Opt-in migration and rollback

Every projection has an independent switch, default off. With no switch, the
existing path and its byte-level output are unchanged.

| Projection | Switch |
| --- | --- |
| FTS5 readonly index | `MEMFW_CATALOG_ADMIT_FTS=1` |
| Hybrid memory retrieval | `MEMFW_CATALOG_ADMIT_HYBRID=1` |
| bm25s | `MEMFW_CATALOG_ADMIT_BM25S=1` |
| Qdrant | `MEMFW_CATALOG_ADMIT_QDRANT=1` |
| QMD | `MEMFW_CATALOG_ADMIT_QMD=1` |
| Obsidian | `MEMFW_CATALOG_ADMIT_OBSIDIAN=1` |
| Recall coordinator | `MEMFW_CATALOG_ADMIT_RECALL=1` |

Rollback is `unset <switch>` (or set it to `0`) and rerun the same build/query;
the old function remains in place.

QMD switch values (Leo 2026-11-25, 070-N50): `MEMFW_CATALOG_ADMIT_QMD` is on
only when it is exactly `1`. Unset, `0`, the empty string and whitespace-only
values are off; any other value raises `ValueError`. Off keeps the legacy
path, so an empty value never relaxes the §5 QMD privacy default. A CLI
`--tenant ''` means the default tenant (`""`). Do not remove old filtering functions during
this contract version. Each projection migration is a separate commit.

New calls use only `memfw_catalog_contract.admit` and `ObjectRecord` /
`AdmissionProfile`. Mapping code may translate fields but may not classify
privacy, lifecycle, validity, archive state or change events itself.

## 2. Profiles and compatibility

- FTS and hybrid use compat semantics; strict recall uses strict semantics.
- bm25s and Qdrant use projection build with `off_host=True`, so only
  public/shared can leave the machine. Their existing off-host acceptance takes
  precedence over the legacy local-clearance behavior: `local-private` is not
  projected even when the caller includes it in clearance; `unknown` is always
  rejected.
- QMD uses projection build for export and projection resolve for resolved hits.
- Obsidian uses projection build with `off_host=False`.
- `unknown` is rejected regardless of clearance. `local-private` emits
  `privacy:local-private` when admitted. Empty join/lifecycle has fixed reason
  codes, never an empty string.
- Before enabling, each projection has a differential test showing the old and
  new paths return identical reasons, labels, weights and skip distributions,
  except the documented new privacy label.
- Documented differences (Leo 2026-11-26, 070-N45): because tags now take part
  in classification (catalog-v1 §4), a `sensitivity:public` or `privacy:<class>`
  tag can give a different class than the legacy path, which read only
  `sensitivity:` and treated `sensitivity:public` as unknown. These rows are
  expected differences and the differential test lists them explicitly instead
  of requiring identity.

## 3. Projection registration

Every completed projection build records `name, kind_set, generation, built_at,
authority_head, embedder_fingerprint, counts{admitted, skipped{reason:n}},
status`. `admitted + sum(skipped.values())` equals the participating object
count. Failed or mismatched builds keep the previous projection. Before the
replacement, `authority_head` must also match the current catalogue snapshot.
The catalogue stores `memory_meta_items_sha256`; registration and health readers
derive projection heads from current `objects.content_hash` through the same
contract algorithm (`authority_content_head_from_hashes`). Health readers use
these rows instead of inventing a second freshness rule: `fresh` requires both
`status=ok` and a matching current snapshot head.

## 4. Tombstones and residue

Deletion, forget, retirement and transition to local-private write only
`ref, reason, time`; no body is retained. `admit` rejects a tombstoned ref before
all profile rules. Residue checks cover the catalogue, bm25s, Qdrant and QMD.
`delete`, `external_delete` and `forget` events produce `deleted`; `supersede`
produces `retired`. New `update` and `external_edit` events carry
`after_hash` and a scalar `admission_snapshot=1` with `privacy`, `lifecycle`,
`superseded_by` and `valid_to`. The builder replays each event's own snapshot
through `admit()`, independently preserving privacy, lifecycle and expiry
reasons; it never reinterprets history from the current file. Structurally
invalid snapshots and legacy update events without one are no-ops, never
restores. `create` and `memory_restore` remain explicit restores. A restore
clears only tombstones no newer than its event time; older create/update events
cannot erase a newer withdrawal. Remaining historical rows use deterministic
newest-active semantics, including multiple reasons at the same timestamp.
File absence alone does not fabricate a tombstone: without a replayable event,
a deleted catalog cannot reconstruct that history. This is a known limitation
of the legacy L0 deletion format, not a query-time bypass.
When a projection's own admission switch and `MEMFW_CATALOG_DB` are both set, it
loads active tombstones read-only and passes them into every primary and related
admission, including runtime provider search. A read or validation failure fails
closed. With either setting absent, that projection keeps its legacy path and
does not load the database. Admission fingerprints include the tombstone snapshot
and switch state, so memory and disk caches cannot bypass a newly withdrawn ref.
Rebuilds never pass tombstoned bodies to an embedder and count them as skipped,
not admitted.

Qdrant's tombstone sync deletes matching points before embedding or upserting,
so a failed later request cannot resurrect withdrawn data. Other stores keep
their legacy cleanup path until independently migrated and compared.

## 5. QMD privacy default

Only when `MEMFW_CATALOG_ADMIT_QMD=1`, the default `skip_privacy` is
`local-private,unknown`. The old default (`()`) is unchanged when off. Enabling
this can reduce exported documents: local-private and unknown objects are not
exported, and each is counted under its fixed skip reason.

## 6. Architecture guard

A static test scans privacy/lifecycle judgment definitions outside the contract
package and test directories. It must show no new independent classifier after
migration. Existing legacy functions are temporary compatibility shims and are
called only when their switch is off or by differential tests.

Baseline (Leo 2026-11-26, 070 architecture-scan HOLD): "existing legacy
functions" means exactly the judgment definitions the scan finds in a clean
checkout (tracked files only, no virtualenvs or build output) of
`fix070r3/catalog` @ `5ba8117aeb291e4af4f0b6a8391b04b3960ac4ea`.
They are frozen in `admit-everywhere-v1-baseline.txt` next to this contract,
one `<repo-relative path>::<qualified name>` per line, sorted. The guard fails
on any definition not in that file. Removing a baseline entry is always
allowed; adding one needs a contract change. Renaming or moving a baseline
function counts as a new definition. Baseline entries are retired during the
post-0.8.0 decoupling / enterprise-architecture work, not in 0.7.0.

Baseline amendment 1 (Leo 2026-11-26, 0.7.0 merge HOLD): the 0.7.0
integration merge brought three definitions from the write line and K1 that
postdate `5ba8117a`. They are added to the baseline file and retired with the
others: `src/memfw/index/read_path.py::is_change_event`,
`src/memfw/meta/write_gate.py::WriteGate.evaluate`,
`src/memfw/ports/searchable.py::is_change_event`. Any further addition still
needs a contract change.

Tests use synthetic data only and prove default-off identity, enabled
compatibility, tombstone rejection, residue deletion and projection accounting.
