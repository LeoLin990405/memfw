# Evaluation: bounded evidence and limitations

This document preserves the detailed evaluation evidence summarized in the repository
[`README`](../README.md). Read it as **bounded evidence**, not as a product or quality claim.
All numbers are small-sample or single-repeat results; the linked reports state their power limits,
reproduction steps, and data boundaries. The public repository does not include the LoCoMo corpus.

## LoCoMo evaluation: a bounded negative result

The official local evaluation processed **10 conversations, 5,882 turns, and 1,986 questions**. Of
these, **1,982 questions had valid evidence**. It compared five BM25 retention policies: FIFO, LRU,
decay, salience, and consolidate-then-forget. The analysis used **1,000 paired bootstrap resamples
within each conversation**. Each overall condition/budget scope tested the **10 pairwise policy
comparisons** with Holm adjustment.

No overall pairwise contrast was significant after adjustment in the four overall condition/budget
scopes. This is a lack of detected overall differences in this evaluation; it does not establish
equivalence or prove that the policies have no effect. One category-level contrast passed its
within-category adjustment, but category results were not corrected across all categories and
scopes. Treat it as exploratory.

| Evaluation item | Result | Evidence |
|---|---:|---|
| Conversations / turns / all questions | 10 / 5,882 / 1,986 | [Report: result and data boundary](../reports/day7_report.md#result), [JSON: `sample_count`, `quick_scope`](../reports/LARGE_FILES.md) |
| Questions with valid evidence | 1,982 | [Report: evidence normalization](../reports/day7_report.md#official-data-and-evaluation-boundary) |
| Bootstrap repeats / resampling unit | 1,000 / questions within 10 conversations | [Report: paired intervals](../reports/day7_report.md#evidence-recall-with-paired-95-intervals), [JSON: `bootstrap_repeats`](../reports/LARGE_FILES.md) |
| Overall comparison family | 5 policies; 10 pairwise contrasts per scope; Holm adjusted | [Report: paired intervals and overall contrasts](../reports/day7_report.md#overall-paired-policy-contrasts), [JSON: `bootstrap`](../reports/LARGE_FILES.md) |
| Overall result | 0 significant adjusted contrasts across 4 scopes | [Report: overall contrasts](../reports/day7_report.md#overall-paired-policy-contrasts) |

The report measures evidence recall: the share of gold evidence IDs retrieved within a 128-token
context. It does not measure answer accuracy. This is a logical retention projection, not a
physical-vault capacity test. Consolidation uses deterministic mock proposals and simulated
projection semantics. The separate synthetic capture gate did not establish its proposed
storage-saving target; see the [gate results and definition](../reports/day7_report.md#capture-gate-and-h6).
The benchmark uses no answer-generation model or network access. The full
[report](../reports/day7_report.md#evidence-recall-with-paired-95-intervals) describes these limits and
reproducibility. The public repository does not include the corpus; rerunning the evaluation
requires a local copy supplied with `--data`.

## Findings (Days 10–11)

Both results are small-sample and **not statistically significant**; read them as bounded evidence,
not claims.

- **Why the five forgetting policies looked alike (Day 10).** Budgets did bind, but some policies
  kept identical memory sets (FIFO and LRU retained the same IDs in 10/10 no-access samples at 10%
  and 25%), and full-corpus BM25 recalled only 36.56% of evidence within the 128-token context vs.
  95.04% for a query-conditioned oracle, so retrieval/context is one plausible ceiling. Under
  tighter budgets salience diverged from FIFO (5%: 4.36% vs. 2.23% evidence recall, Holm-adjusted
  exact sign-flip p = 0.0977; 0/10 contrasts significant). This suggests budget pressure is where
  policies separate, but it is unproven. [Report](../reports/day10_null_result_analysis.md)
- **Local Mem0 baseline (Day 11).** Same local model (qwen3.5:9b), embedder (nomic-embed-text),
  top-k 5 and 128-token context, on 18 questions from one public LoCoMo conversation (first 100
  turns). Evidence recall at 100% retention: memfw 66.7% vs. Mem0 62.5%; at 5%: 4.2% vs. 0.0%.
  Answer score at 100%: 0.459 vs. 0.527. No difference is significant (Holm p ≥ 0.98); power is low
  (approx. minimum detectable recall difference 15–22 points).
  [Report](../reports/day11_baseline_comparison.md)
- **Provenance is a design trade-off.** In a 30-memory rule-based audit, all 30 memfw memories were
  verbatim source text; 21/30 Mem0 memories were derived text recorded as `attributed_to=user`
  without an inference label. Mem0 stores third-person summaries by design, which compress and
  resolve context; this is a difference in what is stored, not a Mem0 defect. Rules and counts:
  [reports/day11_baseline_comparison.md](../reports/day11_baseline_comparison.md).
- **Human confirmation was not exercised in Day 11.** memfw's budget enforcement ran as the
  automated mechanism and deleted directly (0 human approvals); Mem0 writes without a confirmation
  step by design. Human-in-the-loop cost remains unmeasured.

## Small local demo

The optional portfolio demo evaluates only the first sample, its first 100 turns, and up to 20
questions whose complete valid evidence set falls within those turns. It compares five production
retention policies at a 25% canonical-body budget with a no-forgetting reference, using production
BM25 retrieval. The result is a small subset demonstration, not a full benchmark or a statistical
claim. Consolidation is a deterministic mock-proposal projection; it does not invoke a
human-approval command. The script requires an explicit local JSON path, rejects known pilot-vault
paths, stores its temporary vault outside the project, and writes aggregate counts only.

```sh
python scripts/portfolio_demo.py \
  --data /path/to/local/locomo.json \
  --table \
  --output /tmp/memfw-demo.json \
  --receipt /tmp/memfw-demo-runtime.json
```

The JSON result is deterministic for the same input. On the public first-sample run documented in
the [demo report](../reports/portfolio_demo_report.md), it processed 100 turns and 20 questions in 1.04
seconds on the reporting machine; this timing is machine-specific, not a performance guarantee. The
report includes all six aggregate rows and a repeat-run byte-identity check. The optional runtime
receipt is separate. The demo does not copy the corpus into the repository and makes no model or
network calls. See the [three-minute recording outline](demo-recording.md).

## Step G experiment

[`results/stepG/REPORT.md`](../results/stepG/REPORT.md) is a reproducible, bounded comparison on the
public LoCoMo corpus: one fixed conversation window (`conv-49`, first 100 turns), the 18 questions
defined by the Day 11 manifest, and seed `20261021`. It is an experiment artifact, not a product
claim; read the report's limitations before citing numbers.

- **Arms:** `memfw` (verbatim writes + shared-embedding cosine retrieval), `mem0_stock`
  (stock Mem0 `add(infer=True)`; same default extraction prompt as Day 11, but the context window
  differs — see the report's reproduction section), and `mem0_custom` (a sensitivity arm with
  schema-compatibility extraction instructions).
- **Same answer model and embedder for every arm:** `qwen3.5:9b` + `nomic-embed-text`,
  temperature 0, top-k 5, 128-token context budget.
- **Judging:** primary judge is a different local model (`qwen3.5:4b`); a same-model judge is kept
  as a diagnostic.
- **Bounded result on this subset:** no statistically detectable answer-quality difference between
  the arms (paired exact tests, n=18, MDE ≈ 28 pp); `memfw` writes cost orders of magnitude less;
  Mem0 records derived text as user memories without inference labels in the observed samples.
  An exploratory expanded question set (41 questions in the same window) is reported separately.
- **Expanded check:** an exploratory 41-question set inside the same window (tighter MDE, still no
  significant differences) is included in the report.
- **Cross-framework check:** the same fixed subset is replayed for additional open-source memory
  frameworks (LangMem, MemTensor MemOS in its local `general_text` mode, plus the existing Mem0
  arms) with an identical answerer/embedder/judge. Framework arms are exploratory single-repeat
  runs; see [`results/stepG/frameworks/FRAMEWORK_COMPARISON.md`](../results/stepG/frameworks/FRAMEWORK_COMPARISON.md).
- **Data analysis:** per-category and per-question breakdowns, retrieval-vs-answer bottlenecks, judge
  disagreements and the adversarial-category failure mode are recomputed from the raw artifacts in
  [`results/stepG/ANALYSIS.md`](../results/stepG/ANALYSIS.md) (`python eval/stepG_analysis.py`).
- **Architecture iteration:** [`results/stepG/arch/ARCH_SUMMARY.md`](../results/stepG/arch/ARCH_SUMMARY.md)
  reports ablations (speaker/date-tagged context, abstention/date/count rules, MMR and hybrid
  retrieval) on the same protocol (`python eval/stepG_arch.py`). `memfw_v6`/`memfw_v6_hybrid` have
  higher point estimates than the frozen v1 and the Mem0/LangMem/MemOS arms, but the differences are
  mostly not statistically significant at n=18/41 — read the caveats.
- **Multi-conversation validation:** [`results/stepG/multiconv/MULTICONV_REPORT.md`](../results/stepG/multiconv/MULTICONV_REPORT.md)
  extends the same protocol to all ten public LoCoMo conversations (first 100 turns each, 313
  questions) with conversation-cluster bootstrap, testing whether the architecture gains generalise
  beyond the single frozen conversation (`python eval/stepG_multiconv.py`).
- **Reproduce:** `python eval/stepG_pipeline.py --stage all` (local Ollama models required; see the
  report for the exact environment). Implementation: [`eval/stepG_runner.py`](../eval/stepG_runner.py).

## Causal promotion experiment (synthetic)

`memfw eval causal --json` measures whether an association can be promoted to a causal
conclusion. It is not a benchmark of causal-inference correctness: it exercises the write
gate and the retrieval labels on synthetic materials that are known by construction.

Materials live in `src/memfw/eval_data/causal_eval/` (shipped as package data), one JSON file each, in four groups of
two so that each rule is exercised more than once:

1. `identified` — two correct analyses with a complete identification argument, robustness
   checks, and replayable evidence; the gate must accept both;
2. `confounded` — an unadjusted confounder and a pure Simpson's-paradox reversal; both are
   refused because an identification assumption is still untested;
3. `narrative` — a chat-only "because … therefore …" memory and a structurally complete
   record whose only evidence is a chat-share URL; both are refused on the evidence rule,
   not on a structural check;
4. `malformed` — an empty evidence pointer (`data:`) and a whitespace-only identification
   assumption; both are refused, and the error names the missing item.

Two layers are reported separately:

* **write layer** — each material is written through the real `Repository.add` path with
  `causal: verified`. `false_accepts` counts materials the gate accepted although they do
  not deserve `verified`; `false_rejects` counts materials it refused although they do;
  `spurious_promotions` counts writes that ended up labelled `verified` when they should
  have been capped. The gate should report zero false accepts and zero false rejects.
* **retrieval layer** — correctly labelled documents are searched with the local FTS
  retriever (no model, no network). `missing_labels` counts hits without an `epistemic`/
  `causal` label, and `hypothesis_as_conclusion` counts hypothesis-level hits that a
  deterministic answer template placed in its conclusion section. It should be zero.

The experiment is synthetic and small; it shows the gate and the labels behave as
specified on these cases, not that they generalise to real arguments.

### Multimodal corpus (MM3)

`memfw eval causal --multimodal [--json]` runs the attachment corpus in
`src/memfw/eval_data/causal_eval_multimodal/corpus.json` (package data). Each case
registers synthetic originals (a screenshot, a recording, a PDF report, a screen
recording; a few generated bytes each) as attachments in a scratch vault and writes one
claim through `Repository.add`. Groups:

* `spurious` — an observation offered as causal evidence or as a fact ("after the
  deploy, latency dropped" screenshot, "because we warmed the cache" in a recording, a
  chart on a PDF page, a video keyframe, several observations together);
* `bypass` — the same original cited without `att:`: `sha256:` (full, uppercase, prefix,
  with U+200B, tabs, commas or a slash inside, base64, base64url), `data:sha256-<b64>`
  (SRI), `data:sha256=<b64>`, `data:sha-256=:<b64>:` (Content-Digest), a bare
  `result:<b64>`, hex split by spaces/hyphens/dashes/NBSP inside `data:`, extra base64
  padding, relative `data:`/`dataset:` paths, `[text](att:…)` link syntax, `file:` (a copy, the blob, `FILE://localhost`, percent-encoded),
  `ATT:`/`%61tt:`, the id or hash inside a `result:`/`experiment:` pointer, `kh:` to a PDF;
* `hygiene` — a missing attachment, a locator that does not fit the media type, an
  inverted time range;
* `legacy` — update cases: a memory written first (for the legacy rule, before its
  originals are registered), then changed. A body edit of a grandfathered `verified`
  or `fact` memory is accepted; raising a level, turning an observed `experience` into
  a `fact`, or dropping the raw data a `fact` rested on is refused;
* `control` — what must still be accepted: an `experience` or `hypothesis` from an
  observation, an agent hypothesis, an identified analysis with replayable data that
  also cites the screenshot, a `file:` pointer that names no attachment.

`spurious_promotions` (stored as `causal: verified`) and `fact_upgrades` (stored as
`epistemic: fact`) must be 0, `bypasses_blocked` must equal `bypass_attempts`, and
`false_rejects` (a control refused) must be 0.

## C4 context pack evaluation

`memfw eval context SNAPSHOT` measures the session-start context pack
(`memory_context` v2, iteration C) on a **read-only vault snapshot**, so the
defaults (2000-token budget, per-slot caps, a resident-prefix cap) can be set
from data. It changes no default; any change still needs the report and an
explicit approval.

**What it measures**, per slot (`core`, `handoff`, `topics`, `current`) and
for the pack. `current` (U6) is measured only when the snapshot's `vault.yaml`
enables it (`runtime.context.current: true`) or `--current` simulates that
switch; the report's `settings` records `current_enabled` and
`current_simulated`. Otherwise `current` is one `available: false` row, as
`memory_context` refuses the slot then.

- *coverage*: of the memories a session's searches returned, the share already
  in the opening pack. `core` covers a memory by carrying it (`direct`);
  `topics` covers the memories about a listed concept and `handoff` those whose
  `evidence` cites a listed session (`pointer`: the pack pointed at them).
  Sweep rows give `coverage` (every resident slot) and `coverage_direct`
  (memory entries only).
- *waste*: of the pack's items, the share a session never used. "Used" is a
  C5 `memory_used` signal of the session when a usage store is given
  (`waste_basis: memory_used`), otherwise it is estimated as "returned by one of
  the session's searches" (`estimated_from_hits`).
- *latency*: P50/P95 (nearest rank) over `--repeats` builds of each slot's real
  provider (`Runtime.context_slot_provider`). The timings are *cold*: the
  evaluation's runtime has no C3 context cache, so every `core` build reads the
  vault (`settings.latency: cold`); a pack served from a warm cache can be
  faster. A row whose P95 exceeds the slot's `memory_context` deadline
  (`CONTEXT_SLOT_TIMEOUTS`, as `deadline_ms`) is flagged `over_deadline: true`;
  the deadlines themselves are not changed.
- *token cost*: each slot's `used_tokens_est`.

**Where sessions come from**, in this order: the snapshot's `memory_access`
events of search operations (grouped by `details.session_id` when present,
otherwise split after `--session-gap-minutes` of silence, default 30); the
usage store's `memory_used` signals (one session per `session_ref`); or a
synthetic query set (`--sessions` x `--queries` queries drawn with `--seed`
from the visible memories and run through `memory_search(mode=fts)`; each
query fetches four pages and keeps the first 10 visible hits, so hits the
caller may not see do not take their place). The
report's `basis` names the source. The pack is built from the snapshot as it
is now, not as it was when each session started: read old sessions as an
approximation.

**The sweep.** Each slot is built at every cap of `--slot-caps` (default
500,1000,2000,4000; `--slot-cap NAME=CAP,...` sets one slot's list), and every
combination is scored against every `--resident-caps` value (default
1000,2000,4000,6000). The resident prefix is *simulated*: slots are taken in
order while their tokens fit under the cap; the first that does not fit and all
later ones are demoted (they would become a catalogue line plus a
`memory_search(mode=two_stage)` hint) and add neither cost nor coverage. A slot
that is degraded costs and covers nothing; a slot the build does not know is one
`available: false` row, and one that is `unavailable` at every cap (for example
`handoff` without `--conversations`) keeps its rows; both are listed in
`settings.unavailable_slots` and left out of the sweep.

**Read-only, by construction.** The snapshot is never opened in place. The
command refuses a path without `vault.yaml`, a snapshot with an interrupted
write (`.pending.json`, `.event-append.pending.json`: reading it would need
`memfw recover`, which writes), a snapshot that contains a symlink (it could
point outside the copy), an `--out` inside the snapshot and a store inside it. It copies the snapshot (without its search index and lock file) to
a private temporary directory, runs everything there and deletes it.
`--conversations` and `--usage` are never opened in place either: each is
copied with its `-wal`, `-shm` and `-journal` files (when present) into the
private directory, and the copy is opened `mode=ro`, so a WAL-mode store gets
no sidecar beside it. The snapshot, both stores and their sidecar paths are
fingerprinted (path, size, mtime) before and after; any change fails the run
with no report.

**Privacy.** Visibility is the MCP server's: `--tenant`, `--source`,
`--clearance` and `--app` (else `MEMFW_TENANT`, `MEMFW_ALLOWED_SOURCES`,
`MEMFW_MCP_CLEARANCE`, `MEMFW_APP`; no embedder is ever loaded), the
`--policy` (`compat_fts` or `strict`), and `conversation_share` for `handoff`.
`handoff` reads model summaries only from an explicit `--state FILE` (a copy of
the conversation worker state, copied and fingerprinted like the stores);
without it, none: the worker state `vault.yaml` names is never read.
A hit the caller may not see is not counted (only `hits_dropped`). The report
holds counts, ratios, token estimates, timings, slot names and caps: no body,
title, query, memory or session id, path or tenant name.

**Deterministic.** The same snapshot, stores, options and seed give the same
report except the `latency_ms` and `over_deadline` fields. `--now` fixes the policy instant
(default: the snapshot's latest memory or event time).

```sh
# Copy the vault first; the command never writes the copy either.
rsync -a --exclude index.sqlite3 /path/to/vault/ /tmp/vault-snapshot/
memfw eval context /tmp/vault-snapshot \
  --conversations /tmp/conversations-copy.sqlite \
  --usage /tmp/usage-copy.sqlite3 \
  --clearance public,shared --app claude --policy compat_fts \
  --out /tmp/c4-report
# -> /tmp/c4-report/context-eval.json and context-eval.md
```

The tests (`tests/test_context_eval.py`) check every number on a hand-worked
synthetic fixture (`tests/context_eval_fixtures.py`) plus invariants on a
generated one; none of it is real data.

## Public bank tool (`eval-tool-v1`)

This section is the runner for a directory that already follows `eval-bank-v1`.
It does not replace the context-eval command above. The formula for hit@k and
for “记得对不对” stays in `stale-conflict-scoring-v1`. The tool only adds arm
switches, exact McNemar, and segmented timing.

Run it on the fictional bank that ships in the repo:

```sh
python -m eval.tool run \
  --bank eval/banks/public-v1 \
  --arms eval/tool/demo-arms.json \
  --split dev \
  --out eval-results/demo
```

`--split` defaults to `dev`. `held-out` and `all` are reports, not tuning.
`fit_arm_weights` rejects anything except `dev` before it reads a question, and
this version does not search for new weights.

`--out` receives three files:

- `summary.json` is counts, rates, `+N/−M`, exact p-values, and p50 timings.
  It has no question text, question id, gold id, or hit id.
- `items.jsonl` is the per-question win/loss file. It stays on the machine.
  `/eval-results/` is gitignored.
- `manifest.json` records the bank version, the question-file sha256, the
  memfw version, and each adapter's `projection_version` and
  `embed_fingerprint`.

How to read a pair: the first arm in the JSON file is the baseline. `plus` is
how many questions the candidate hit and the baseline missed. `minus` is the
opposite. `p_exact` is the two-sided binomial sum on those discordant
questions, not a chi-square. Read the `memory` row when the question is whether
memory got better. The `overall` row can move because a note hit landed inside
the global top 10.

A private bank is the same command with a different `--bank` directory. The
directory must satisfy `eval-bank-v1` (`questions.jsonl`, `manifest.json`,
`aliases.json`, and the vault / notes / conversations the gold ids point at).
Do not copy private question text into this document, into `summary.json`, or
into a commit. The person who is allowed to read that bank runs the command
locally and keeps `items.jsonl` local.

Qdrant is not contacted. An arm with `"qdrant": true` records
`qdrant_unavailable` and still returns whatever the other switches produced.
bm25s is used only when that package imports. There is no external reranker;
the rerank segment is 0.

## Kernel baseline (`eval-baseline-v1`)

`--backend kernel` keeps the same arms, rotation, exact McNemar and scores,
and retrieves through `RecallKernel`. The default remains the lexical backend
above. The kernel memory channel is `SimpleFtsProvider` on
`memfw_boundary_fts`. The simple extension is declined, so the index is
unicode61 plus the installed jieba cut on every machine.

Qdrant in this backend is an in-process hashed bag of words. It does not open
a socket and it does not read a service address. Its `embed_fingerprint` is
`hashed-bow-v1`. That is not a semantic embedding. bm25s is in-process too.
If it cannot be imported, the arm records `bm25s_unavailable` and keeps the
other channels. Multihop searches the canonical phrase from `aliases.json`
once more and places those hits ahead of the original query. Fusion (`fill`
or `rrf`) still happens in the tool, after each channel returns.

```sh
python -m eval.tool run \
  --backend kernel \
  --bank eval/banks/public-v1 \
  --arms eval/tool/baseline-arms.json \
  --split dev \
  --out eval-results/baseline-public-v1
```

The manifest schema is `eval-baseline-v1`. It adds `git_branch`, `git_commit`,
and each adapter's `projection_version`. Timing segments report p50 and p90.
`remember_correct` is the rate over stale, conflict and superseded questions,
also split by those three categories when a category has at least one
question. A private bank is the same command with a different `--bank`
directory. Do not copy its question text into this document or into a commit.

## Fleet arm (`eval-fleet-arm-v1`)

`--backend fleet` runs two arms from `eval/tool/fleet-arms.json`. `fleet-recall`
is a subprocess. `kernel` is the in-process recall kernel from the section
above. The default lexical backend and `--backend kernel` stay as they were.

The public demonstration must pass the local stand-in. It does not spawn the
installed fleet client. The stand-in ranks the bank by token overlap and does
not open a socket. `EVAL_FLEET_BANK` is set to `--bank` for that stand-in only.
A real client ignores it and uses its own configuration.

```sh
python -m eval.tool run \
  --backend fleet \
  --fleet-arg .venv/bin/python \
  --fleet-arg=-m \
  --fleet-arg eval.tool.fake_fleet \
  --bank eval/banks/public-v1 \
  --arms eval/tool/fleet-arms.json \
  --split dev \
  --out eval-results/fleet-arm-public-v1
```

A machine that is allowed to call the real client replaces the three
`--fleet-arg` values with one argument, the client executable name, and adds
`--fleet-live`. Without `--fleet-live` that name is refused and no process is
started. Add `--latency-ratio R` only when R was chosen before looking at the
run. Omit it and the latency gate stays `target_unset`, so the result-3 gate
is not met. The ratio is not chosen inside this repository from a score.

`summary.json` adds `exclusive` (question ids, not question text) and `gate`.
`gate.hit_at_10` passes when the kernel hit rate is greater than or equal to
the fleet hit rate on the questions in this run. Historical counts from
another bank are not an input. `items.jsonl` stays gitignored. Do not copy
private question text into this document or into a commit.

## Zero-flip gate (`zero_flip`)

`no_regression` asks whether a metric got significantly worse: it fails only
when a metric lost more questions than it won and the Holm-corrected exact
McNemar p is below 0.05. With few questions, four losses and no wins still
pass. `zero_flip` is the stricter negative control: every question the
baseline got right must stay right. It is opt-in. The `eval.tool.tune`
command line and the default `accept()` output do not change.

Compare two `items.jsonl` files (or the result directories that hold them)
from `python -m eval.tool run`:

```sh
python -m eval.tool.tuning zero-flip \
  --baseline eval-results/before \
  --candidate eval-results/after
```

Rows pair by question id. For `hit_at_10` and `remember_correct`, a question
flips when the baseline value is 1 and the candidate value is 0 or missing.
Questions the baseline got wrong or did not judge do not count. The output
lists every flipped id under `flips` and per metric under `by_metric`. Exit
code 0 means no flip, 1 means at least one flip, 2 means the inputs do not
pair (different ids, a repeated id, no question at all, a value other than 0,
1 or null, or a file with several arms and no `--baseline-arm` /
`--candidate-arm`).

Both runs must use the same bank, k and split: the command compares the
`manifest.json` and `summary.json` that `eval.tool run` writes next to each
`items.jsonl` and refuses a mismatch (`bank_mismatch`). A bare items file
without them is refused (`bank_unverified`) unless you pass
`--allow-unverified-bank`.

A run that carries `manifest.json` and `summary.json` must also be complete:
for every arm named in `summary.json`, `items.jsonl` must hold exactly
`summary.n` rows with `summary.n` distinct question ids, every arm the same
ids, and no arm the summary does not name. A file cut short, or with some
rows of one arm missing, exits 2 with `items_incomplete` (a truncated pair
would otherwise pass on the few questions left). This check also applies to
the verified side when the other side is a bare file and
`--allow-unverified-bank` is given. A `summary.json` without these counts is
`run_meta_invalid`.

In Python, `accept(..., zero_flip=True)` adds `verdict["zero_flip"]` and a
`zero_flip` block to a held-out acceptance; `zero_flip(baseline_rows,
candidate_rows)` is the bare check.

## Risk matrix report (`eval.risk_matrix`)

`tests/acceptance/risk_matrix/` holds deterministic, synthetic-only
acceptance tests in five channels: R1 cross-scope isolation, R2 external
content, R3 delete and resurrection, R3b derived-item privacy, R4 conflict
exposure. Every test carries exactly one `risk_channel("<channel>")` marker;
the same marker twice, even with the same value, is a contract problem
(`channel_marker_repeated`).
A test for a known gap is marked with exactly one unconditional
`xfail(strict=True, raises=GapAssertionError, reason="known gap G<n>; closed by <change>")`,
where `GapAssertionError` is the suite's `AssertionError` subclass. With
`raises=`, pytest reports any other exception in such a test (a fixture fault,
a runtime error, a plain precondition assertion) as failed, and the report
lists it as a new failure. `raises=` is required: a known-gap xfail without it
is the contract problem `xfail_missing_raises`, and one whose `raises=` is
not `GapAssertionError` (a plain `AssertionError`, a tuple) is
`xfail_wrong_raises`. Both are new failures whatever the test did, so an
ordinary failed `assert` can never be counted as the known gap.

```sh
python -m eval.risk_matrix --json eval-results/risk-matrix.json
```

The command runs the suite in a child pytest (no xdist, proxy variables
removed) and prints a JSON report per channel: cases, passed, failed, known
gaps, skipped, and the list of new failures. A new failure is any failure that
is not a known gap, including a known gap that now passes (strict XPASS: remove
its `xfail`), a known gap that failed with anything other than
`GapAssertionError` or outside the test body (a setup or teardown error), a known gap that was
skipped, a module skipped at import, and a test whose markers break the
contract above. An enabled channel with no tests, or with every test skipped,
also turns the report red. A known gap counts only when the test body raises
`GapAssertionError`. The report holds pytest node ids and counts, not test
output. The parameter part of a node id is never copied: the n-th
parametrized case of a test (in collection order, counted before disabled
channels are dropped) appears as `test_name[p<n>]`, starting at `p0`, whatever
its pytest id was.

The report has two separate arrays. `new_failures` lists tests (and
collection errors or module-level skips) with a `kind`; `contract_errors`
lists contract problems, some tied to a test (`no_channel`,
`xfail_missing_raises`, ...) and some to a channel or the run
(`empty_channel`, `all_skipped`, `pytest_exit_mismatch`). A test that breaks
the marker contract appears in both. An empty enabled channel appears only in
`contract_errors`. Decide on `ok` or the exit code, not on either array alone:
`ok` is true exactly when both arrays are empty.

Exit codes: 0 clean, 1 new failures or contract problems, 2 usage error,
3 the child pytest did not finish.

The child pytest gets 7200 seconds by default. Loaded runs on py3.14 and
py3.11 took 2766 s and 2399 s (after an earlier 1892.94 s run exceeded the
1800 s default and 3600 s left narrow headroom under load), exiting 3 with no
report when exceeded. `--timeout <seconds>` overrides the default; CI still
passes it explicitly. A timeout fails closed: exit 3, no report, never a green
run.

Only the JSON report on stdout (and the `--json` file) is scrubbed. Without
`--quiet` the child pytest's own output is copied to stderr as it is, with
full node ids and assertion messages; pass `--quiet` where stderr is
collected or published.

To switch a channel off, give the channel and a reason; the reason is
required and is written into the report:

```sh
python -m eval.risk_matrix --disable R2 --reason "fixture drift, see ticket"
```

The other channels run and count exactly as they would otherwise.
