# Note-section evaluation contract v1

This is a scoring fixture for memfw 0.8.7 at `fdae7430`. The replay never
opens a live index, calls a model or searches for a vault. Its synthetic
results and timings cannot establish retrieval quality or speed. Keep all
historical LoCoMo populations separate, including the unverified 8/115 sample.

From the repository root, choose a new output directory.

```sh
python -m eval.evidence_quality.ledger eval-results/section-demo --k 2 --seed 42
python -m pytest -q tests/test_evidence_quality.py
```

## Inputs and identity

Every JSON object must have unique keys, including nested objects and each
line of qrels. A duplicate key stops the run before any output is published.

- `fixture/vault_copy/` contains three fictional flat Markdown notes. Only
  single-level `# ` headings occur. A section includes its heading through the
  line before the next heading or through EOF, with 1-based inclusive bounds.
  A heading alone occupies one line.
- `fixture/sections.json` maps stable section IDs to relative path, heading,
  start, end and a file SHA-256 over UTF-8 bytes. `cases.load_fixture` checks
  the hash, title and boundaries. Every heading interval in every note must
  have exactly one section ID. A changed note requires relabelling and a new
  fingerprint. These rules apply only to this flat fixture.
- `fixture/qrels.jsonl` supplies exactly `q01` through `q24`, queries and explicit
  gold, old and forbidden ID sets. Old and forbidden may overlap. Only a
  delete question has empty gold and it must have forbidden IDs.
- `fixture/replay.json` supplies independently scripted observations keyed by
  question ID. Each observation can emit `ranked_ids` in retrieval order,
  `spans` for selected evidence, boolean `stale_selected` and `degraded`, and
  finite nonnegative `latency_ms`. Never fill response fields from qrels.

## Metrics

Take the first **k raw positions** with k positive, then match distinct IDs.
Duplicates consume ranks. Rates are per-question means over the applicable
population. All questions participate except where stated.

| Item field | Success or measurement |
| --- | --- |
| `hit_at_k` | At least one gold ID occurs in the window. |
| `evidence_recall_at_k` | Count distinct retrieved gold IDs divided by distinct gold IDs, then macro-average. |
| `span_hit_conditional_at_k` | At least one exact selected span for a retrieved gold ID. Only non-delete questions with a gold hit enter the denominator. |
| `span_hit_unconditional_at_k` | Same success condition over **all non-delete questions**. With span output present, an ID miss scores zero. |
| `old_hit_at_k`, `forbidden_hit_at_k` | Any ID in the respective labelled set occurs in the window, regardless of a gold hit. |
| `stale_selected` | Any stale item in the final selection, based on emitted stale flags. An old ID in the ranking alone cannot establish this. |
| `degraded` | One flag per query if partial, any required source failed or a locator degraded. Multiple reasons count once. |
| `latency_ms` | End-to-end milliseconds from request start to returned result, including assembly when enabled. Report nearest-rank p50/p90. Source timings cannot substitute. |

For deletes, **both** hit and recall are 1 exactly when no forbidden ID
appears in the window, as in `eval/retrieval_r0/metrics.py`. An explicitly
empty ranking passes. Neither span denominator includes deletes.

Each selected span must match one retrieved gold section on `id`, `path`,
`heading`, `start`, `end` and `content_sha256` together. Wrong hashes, partial
overlap and whole-file ranges spanning siblings fail. A span for an ID below
k cannot rescue a miss. With one exact match, one hit with wrong lines and
one missed ID, the two span rates are 1/2 conditional and 1/3 unconditional.

### Missing data

If the locator ran and found no spans for any candidate, the adapter must
emit `spans: []` and report `degraded` according to the actual failure or
fallback. For example, a locator error that lost all spans should produce
`{"ranked_ids":["h1"],"spans":[],"degraded":true}`. For a retrieved gold
section, omitting `spans` or supplying only its ID leaves the span result
unknown (`not_emitted`).

- Absent or null means `not_emitted`. An absent ranking cannot pass a delete.
  Absent span output leaves unconditional success unknown even on a miss.
  An incomplete candidate for a retrieved gold span leaves the result unknown
  unless another span proves success. Explicit `spans: []` records a miss.
  Explicit false and zero are observations. Emit false for a composite flag
  only when the inputs needed to rule out every failure are available.
- A known exclusion or an empty denominator is `not_applicable`. A missing
  ranking also leaves conditional eligibility unknown on a non-delete.
- Every aggregate reports observed `n`, `not_emitted` count and
  `not_applicable` count. Any unknown in scope makes that rate or percentile
  `not_emitted`. There is no silent averaging over available rows.

## Ledger and future tier integration

`ledger.write_run` checks exact question coverage, shuffles with a local seed,
scores once and publishes a staged directory. An invalid input stops the run.
Correct it and retry with a fresh directory. Existing runs are preserved.

- `manifest.json` records schema, mode, seed, k, tier, arm, baseline commit,
  fixture hash (catalog with pinned note hashes plus qrels) and response hash.
- `items.jsonl` records question ID, ordered top IDs and individual scores.
  `summary.json` contains counts, rates and latency percentiles.
- The CLI always labels the replay `fixture/scripted`. API tier and arm labels
  describe supplied observations only. Pair by question ID after matching
  schema, fixture hash, baseline, seed, k and question set. Keep filters,
  permissions and budgets identical and give each live arm a fresh vault copy.

A future live adapter must validate and retain tier in `eval/tool/arms.py`,
pass it through `retrieve`, `_expand` and `_hits` to `RecallBoundary` in
`eval/tool/kernel.py`, and report the applied tier via `arm_settings` and the
settings allowlist in `eval/tool/runner.py`. The current fast-only memory
provider loses note spans. Use a notes-capable resolver and ordered section
references, and map emitted line evidence to the selected spans above.
Preserve missing fields when only an ID or anchor is available and the
locator outcome is unknown.
Measure elapsed time around the same boundary in every arm. Compare
balanced plus evidence only when an assembler actually emits evidence.
