# Contract: catalog-v1

Status: v1.0, 2026-11-23. Package: `memfw-catalog-contract` 0.1.0.
Python: >=3.11. Runtime dependencies: none.

## 1. Scope and opt-in

This package defines metadata-only catalogue values, canonical object references,
embedding and authority fingerprints, and the single `admit(obj, profile)` rule.
It performs no I/O and stores no object body. Installing or discovering the
package does not change an existing search or projection. Each caller opts in by
importing and calling it; the legacy call paths remain byte-identical when they
do not. No existing projection is migrated by this contract revision.

The distribution registers `catalog-v1` in the `memfw.contracts` entry-point
group. The entry point resolves to `memfw_catalog_contract:CONTRACT`.

## 2. ObjectRef

`ObjectRef` is a canonical string with a derived `kind`. `parse_object_ref`
returns `ObjectRef | None`; `normalize_object_ref` returns `str | None`.
Malformed, overlong, lossy and ambiguous untrusted input returns `None` from
those two functions. The `ObjectRef` constructor raises `ValueError` instead.
Normalization is idempotent and never authorizes reading the target.

| kind | canonical spelling | accepted legacy input |
| --- | --- | --- |
| memory | `mem:<id>` or `mem:<id>@v<n>` | `memory:<id>`; a bare id only with memory/edge context |
| note | `kh:<path>#<heading>` | `note:<path>` and `note:<path>#<heading>` become `kh:` |
| note_chunk | `note:<path>#<heading>#<part>` | part is a positive decimal integer without leading zeroes |
| concept | an existing non-empty oid such as `concept:fruit` | none |
| card | `card:<id>` | none |
| event | `mem:<id>`; catalogue kind is `event` | no `event:` spelling |
| conversation | `conv:<app>:<session>@<offset>`; legacy `#turn<n>` or no position is preserved | missing `conv:` only with conversation context |
| history | `hist:<source>:<fid>@<offset>` | missing `hist:` only with history context |
| wiki | existing `wiki:` grammar | existing canonical aliases |
| attachment | original `att:<att-uuid7>` | none |
| attachment_segment | existing proxy-segment `att:<prx-uuid7>:<n>` grammar | none |

`kh:` path cleaning, percent encoding, `mem:` id/version rules, `wiki:` sections,
original attachment UUID7 and `att:` proxy-segment rules are the existing
`memfw.ports.refs` rules. A
`wiki-` id is not a memory ObjectRef. Memory and card ids are case-sensitive.
Conversation app names normalize to lowercase; session case is preserved.
Offsets and parts are bounded decimal integers. A final `#<positive integer>`
in `note:` is the chunk part; structured callers must use `note_chunk` context
when that is their intent.

A bare `<source>:<id>@<offset>` is ambiguous in `auto` context because legacy
conversation and history references have the same shape. Callers must supply
`conversation` or `history` context. Bare memory ids likewise require memory or
edge context. `object_ref_from_edge(id, "memory")` adds `mem:`;
`object_ref_to_edge` removes it only for an unversioned memory. It never drops
a version, part, offset, turn or locator.

## 3. Metadata records

All record classes are immutable, slotted dataclasses. References are converted
to `ObjectRef` on construction. No record has a body/text/content field.

- `ObjectRecord`: canonical `ref`, `kind`, optional `content_hash`, and the
  metadata needed by the three admission profiles: tenant, source, privacy,
  sensitivity, status, lifecycle, validity, tier/stub/layer, join state, tags,
  type, epistemic and causal fields.
- `Link`: `relation, src, dst, src_kind, dst_kind, origin, weight, evidence,
  valid_from, valid_to, epistemic_max`. Origin is `authored`, `derived` or
  `candidate`; only authored links are authoritative. Relation registry
  validation belongs to the catalogue implementation.
- `ProjectionRecord`: `name, kind_set, generation, built_at, authority_head,
  embedder_fingerprint, counts, status`. `counts` has `admitted` and nested
  `skipped{reason:n}`; status is `ok`, `stale` or `failed`.
- `Tombstone`: `ref, reason, time`, with no body. An active tombstone makes
  `admit` return `tombstone` before any other profile rule.

`kind` must agree with the ref prefix; `mem:` permits only the explicit
`memory`/`event` distinction. `content_hash`, `authority_head` and
`embedder_fingerprint` are exactly 64 lowercase SHA-256 hex characters, so a
body or oversized value cannot be smuggled into a metadata hash field.
Canonical ObjectRef input and encoded output are both limited to 512 characters.

`ProjectionRecord.validate(projected_objects)` enforces
`admitted + sum(skipped.values()) == projected_objects`, raising
`ValueError("projection_accounting_mismatch")` on mismatch. A builder must keep
the previous projection on mismatch or any failed build; this pure contract
package does not perform the build or replacement.

## 4. Privacy vocabulary

The canonical classes are `public`, `shared`, `local-private`, `unknown`.
Unknown always fails closed when privacy is checked.

| legacy input | canonical class |
| --- | --- |
| absent, empty, `none`, `null`, `public` | `public` |
| `fleet`, `shared` | `shared` |
| `local-private` | `local-private` |
| `private` in a `sensitivity:` tag only (Leo 2026-11-26, keeps legacy data recallable locally; never off-host) | `local-private` |
| anything else, including a whitespace-only value | `unknown` |

"Empty" means the zero-length string. A whitespace-only value is not empty and
maps to `unknown` (Leo 2026-11-25, 070-N46). This does not change C1 (§6.4):
absent, null or empty `ObjectRecord` privacy is still `public`.

Fields and tags (Leo 2026-11-25, 070-N45): the privacy field, the
sensitivity field and every `privacy:<class>` or `sensitivity:<class>` tag all
take part in classification, and the strictest resulting class wins. A tag is
recognised after trimming surrounding whitespace, with the prefix compared
case-insensitively; its `<class>` maps through the table above, so
`sensitivity:public` is `public` and `privacy:local-private` is
`local-private`. Other prefixes such as `x-sensitivity:` do not qualify.

Tag class matching (Leo 2026-11-26): the `<class>` after the colon is compared
literally against the table: it is not case-folded and not trimmed, so
`privacy:PUBLIC`, `privacy:Shared` and `privacy: public` (a space after the
colon) are `unknown`. This literal rule applies to tags only. The privacy and
sensitivity fields keep their legacy normalisation (surrounding whitespace
trimmed, case-insensitive), so a field value `"PUBLIC"` or `" Public "` is
still `public`; a whitespace-only field value is `unknown` per the rule above
(correction 2026-11-26: an earlier wording wrongly said the field layer was
literal too). A tag with an empty class (`privacy:` or `sensitivity:`) is
`unknown`, not `public`: the empty-is-public row applies only to the privacy
field, never to a tag.

Note sidecars are outside this table (Leo 2026-11-25, 070-N46): a
human-confirmed `note-meta` sidecar must state its privacy, and null, empty or
whitespace-only privacy there fails the build (`catalog-store-v1` §5). The
"empty → `public`" row is legacy-memory compatibility only.

`public` and `shared` have equal strictness, below `local-private` and
`unknown`. When both appear on one record (for example a `public` field and a
`privacy:shared` tag), the result is `shared` (Leo 2026-11-26): a caller whose
clearance is only `{public}` does not receive it. Legacy clearance `none` expands to `{public, shared}` so its old
behaviour is unchanged. Legacy labels are not emitted: public/shared produce
no privacy label and local-private produces `privacy:local-private`.

## 5. Change events and kind

`is_change_event(obj)` is true iff a raw, NFC-normalized tag starts with the
case-sensitive `fleet_path:feedback-change-event-` prefix. A title, type field,
mid-string prefix, leading whitespace or path field does not qualify. A custom
prefix may be supplied explicitly by the caller. This is the
`searchable-memory-v1` rule; older `projection.is_change_event` also accepted
`type: change-event`, a documented difference to align when branches merge.

Kind admission is the first non-tombstone rule. A profile declares `kind_set`
(default `memory`). A marker-tagged memory is treated as `event`. An excluded
change event returns `change_event`; any other kind outside `kind_set` returns
`kind`. Event handling is not inferred from a title and never bypasses the
later privacy, lifecycle or validity rules when events are enabled.

## 6. Admission profiles

`admit(obj, profile)` accepts an `ObjectRecord` (or its mapping equivalent) and
an `AdmissionProfile`, a profile mapping, or one of `compat`, `strict`,
`projection`. It returns exactly `Verdict(reason, labels, weight)`; `reason is
None` means admitted. Invalid metadata fails closed rather than raising a
content-dependent exception.

A profile mapping may set `name`/`profile`, `kind_set`, `tenant`, `tenants`,
`clearance`/`privacy_clearance`, `allowed_sources`, `source`, `as_of`, `now`,
`include_history`, `include_retired`, `excluded_statuses`, `drop_archived`,
`check_privacy`, `check_status`, `temporal_mode`, `disputed_weight`,
`status_weights`, `include_change_events`, `change_event_prefix`, `join_status`,
`exclude_stubbed`, `exclude_tiers`, `exclude_lifecycle`, `skip_privacy`, `off_host`,
and `stage`. Unknown keys are rejected. String sequences must be real sequences,
not strings; booleans must be booleans; names/stages must be known; `now` and
`as_of` must be timezone-aware. Invalid configuration raises `ValueError` rather
than silently disabling a filter. `off_host` is valid only for projection.

### 6.1 compat

The string `compat` has the same defaults as `FilterPolicy.compat_fts`: privacy
and status checks off, archived dropping off, index temporal mode, disputed
weight 1.0. After kind and tombstone, its order is:

1. missing metadata, then tenant;
2. optional privacy (off by default);
3. exact source, then allowed sources;
4. status validation/exclusion when enabled;
5. disputed label/weight and configured status weights;
6. index temporal rule: history, superseded, any non-empty valid_to without
   as_of, future start, unparsable/expired end;
7. optional archived rule;
8. anchor label.

This is `recall.policy.evaluate` with `compat_fts`, including lenient start
parsing and ignoring `valid_until` in index mode.

### 6.2 strict

The string `strict` uses strict lifecycle mode, public/shared legacy clearance,
status checking, archived dropping, disputed weight 0.5. Its order is the same
as compat through source/status/weights, then:

1. failed lifecycle join (`unjoined`);
2. parse all strict temporal fields, failing `expiry_unparsable` on any error;
3. retired, superseded, other lifecycle, with include_retired/history labels;
4. history bypass, as-of window, future start, earliest expiry;
5. archived, then anchor.

The complete ordering is `recall.policy.evaluate` with a strict `FilterPolicy`.

### 6.3 projection build (`stage="build"`, the default)

This is the QMD export `_skip_reason` chain and emits no labels, weight 1.0:

1. stub (when excluded), then excluded tier (`cold` reason for tier cold);
2. join status;
3. excluded lifecycle, returning that lifecycle as the reason;
4. skipped privacy class.

Default build settings exclude stub, cold and retired and include no change
events. Every remote projection must set `off_host=True`. In both build and
resolve stages, off-host admission permits only `public` and `shared`;
`local-private` and `unknown` are rejected regardless of `skip_privacy` or
`clearance`. Callers cannot override this safeguard.

### 6.4 projection resolve (`stage="resolve"`)

This is `projection.filter_decision` and preserves its reason codes and labels:

Legacy-value mapping (Leo 2026-11-25, C1): the legacy `privacy_class=None`
means "class not available" (parse or join failure), not "author wrote no
privacy". It maps to `unknown` and therefore still yields `filtered_privacy`.
An `ObjectRecord` whose privacy is absent, null or empty follows §4 and is
`public` in the resolve stage too. Differential tests against
`filter_decision` feed a legacy `None` as `privacy="unknown"`.

1. join -> `filtered_unjoined`;
2. stub/cold -> `filtered_archived`;
3. privacy -> `filtered_privacy`;
4. tenant -> `filtered_tenant`;
5. unknown lifecycle -> `filtered_lifecycle_unknown`;
6. unparsable valid_to/valid_until -> `filtered_expiry_unparsable`;
7. retired -> `filtered_retired`;
8. superseded -> `filtered_superseded`;
9. expiry (strictly older than now) -> `filtered_expired`;
10. disputed, anchor/consolidated, epistemic and causal labels, weight 1.0.

include_retired keeps retired/superseded/expired objects with their existing
labels. The rank adjustment remains the caller's existing logic, not a weight.

## 7. Fingerprints and accounting

`authority_content_head(files, meta_items_sha256)` is exactly the QMD algorithm:
SHA-256 over `memfw-authority-content-v1\n`, then `<id>\t<sha256(bytes)>\n` for
files sorted by id, then `meta\t<items-hash-or-unavailable>\n`.

`embedder_fingerprint(model, version, dimension, query_instr, doc_instr)` is
`sha256(model|version|dimension|query_instr|doc_instr)` using UTF-8 and lowercase
hex. Inputs are used as given and never stripped, so whitespace takes part in
the fingerprint (Leo 2026-11-25, MX18-6).

`check_embedder(query, collection)` fails closed (Leo 2026-11-25, MX18-6): it
returns `embedder_mismatch` when either side is missing (`None`), empty,
whitespace-only or not a string, or when the fingerprints differ; otherwise
`None`. Values are compared as given, never stripped. It is called only on
paths whose `embedder-fingerprint-v1` §1 switch is on; with every switch off,
no call is made and legacy behaviour stays byte-identical.

Catalogue rows contain metadata and hashes only. Tombstones contain no body.
Local-private objects must not enter an off-host projection. Every projection
build must satisfy the accounting invariant before atomically replacing the
previous generation.

## 8. Contract tests

`tests/test_catalog_refs_kimi.py` and `tests/test_catalog_contract_kimi.py` use
only synthetic values. They cover normalization, ambiguity and hostile input,
legacy privacy, change-event near misses, all three profiles, exact comparisons
with the existing functions, accounting, tombstones, fingerprints and the fact
that legacy functions remain unchanged when the package is not called. The
installed package also exposes a stdlib `contract_suite` smoke runner for
alternative implementations.
