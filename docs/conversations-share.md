# Sharing conversations across agent apps

`memfw conversations` exposes the unified, redacted conversation store
(`~/.local/share/memfw/conversations.sqlite`, written by the store's own
ingest) to every agent app on this machine, read-only, and runs an
asynchronous worker that summarises sessions.

## Read surface

| MCP tool | CLI | What it returns |
|---|---|---|
| `conversations_search(query, app?, agent?, since?, limit, offset, mode?, task_type?, outcome?, project?, component?, intent_like?, archived_only?, ...)` | `memfw conversations search QUERY` | redacted snippets with refs `app:session@offset`; `mode=two_stage`: ranked sessions (see [Two-stage conversation search](#two-stage-conversation-search)) |
| `conversations_list(app?, since?, limit, offset)` | `memfw conversations list` | sessions, newest first (CLI JSON also includes `as_app`) |
| `conversations_get(session_id, app?, start, end, max_bytes)` | `memfw conversations get SESSION` | a range of turns (`start`/`end` are turn indexes); follow `next_start`. CLI `--around OFFSET --radius R` centers on a store offset (the number after `@` in a ref, and `session_card.suggested_start`), then returns that turn plus R neighbors in order. The reply names `center_offset` and the 0-based `center_index`. An unknown offset exits 2. MCP has no `--around`. |
| `conversations_handoff(session_id, app?, for_agent?, max_bytes)` | `memfw conversations handoff SESSION --for APP` | continuation pack: goal, decisions, open questions, files touched, recent turns, worker summary (labelled) |

Every output is redacted again on the way out (a turn that still looks like it
holds a secret is withheld), size-capped (search ≤ 50 results, reads ≤ 64 KiB)
and labelled as data, not instructions. There are no write tools.

## Visibility (`vault.yaml`)

```yaml
conversation_share:
  enabled: true                      # off by default
  apps:
    cursor: {readable: false}        # never returned to anyone, never processed
    grok: {can_read: false}          # may not read
    kimi: {can_read: [claude, codex]}
    stepfun: {process: false}        # the worker skips it
conversation_optout:
  agents: [some-app]                 # excluded everywhere; worker data purged
conversation_store:
  path: ~/.local/share/memfw/conversations.sqlite   # optional
  synced_dirs: [~/SomeSyncedFolder]                 # extra folders to refuse
conversation_worker:
  idle_minutes: 30
  max_sessions: 20
  max_tokens: 200000
  max_seconds: 120
  max_scan: 2000       # sessions looked at per run
```

The calling app names itself (`memfw-mcp --app NAME` or `MEMFW_APP`;
`operator` is reserved for the CLI). This is a visibility setting between
cooperating local apps, not authentication. A "hidden" session answers exactly
like a missing one, and search never returns a turn that would be withheld.

## Worker

`memfw conversations worker --root VAULT` runs once: lock, ingest (every
registered reader over its home and Worker-home roots, with the store's own
`conversation_optout`), scan idle sessions, then `chunk_summary` → `session_summary` → `memory_claims` →
`episode` jobs within the budgets. Re-running repeats no finished work; a
crashed run resumes; a job that errors waits for the next run (at most 3
tries), and a job too large for the token budget fails instead of blocking.
A failed job is retried only when its session changes.
When an app is opted out or hidden, its summaries, jobs and episodes are
deleted; candidates it already staged stay in the vault and are listed in the
run report (`candidates_to_review`). State lives in
`~/.local/share/memfw/conversations-work.sqlite` (0600, refused inside a git
work tree, the vault or a synced folder). The synced folders are iCloud Drive
(`~/Library/Mobile Documents`), `~/Library/CloudStorage`, Dropbox, Google
Drive, OneDrive, Nextcloud, Syncthing, and `~/Documents` and `~/Desktop`
(macOS iCloud "Desktop & Documents"), each also at its target when the folder
is a symlink, plus `conversation_store.synced_dirs`.

- Backend: `extractive` (no model) by default. `--backend module:factory`
  picks another; a backend that is not `local` needs `conversations.cloud:
  true` in `vault.yaml` and `--allow-cloud` (the flag can only narrow the
  vault's switch, never widen it). Without `--backend`, `vault.yaml` may name one under `conversations`
  (`backend`, `cloud`, `options`); see [DeepSeek tagging adapter](#deepseek-tagging-adapter).
  A configured backend that cannot be used is refused: the run is `degraded`
  and processes nothing; it never falls back to `extractive`.
- Memory candidates: model-proposed claims are verified against the session
  first (the dream `classify` check, or `--judge module:function`), must not
  copy 40+ characters of the transcript, and are staged under
  `_candidates/dream/conv-*/` for human review. Each staged file and its
  `report.json` carry `recorded_at`, the server-clock write time (R4
  transaction time); `created_at` is the worker's clock. The 30-day TTL of
  `memfw candidates-expire` covers `_candidates/remember/` only; dream
  candidates carry the stamp as data and do not expire.
- Fair scan: sessions are listed newest first (`updated_at` descending, then
  app and session id), so each run looks at a head window (a quarter of
  `max_scan`, at most 200 sessions) and then resumes from a keyset cursor
  saved in the state file: the last session the previous run visited. The
  walk continues at the first session strictly after it in that order. An
  updated session rises into the head window and nothing after the cursor
  moves, so the cursor walk neither skips nor repeats sessions; past the
  oldest session it wraps to the newest. A backlog larger than `max_scan` is
  therefore covered over several runs instead of starving the oldest
  sessions. The head window may queue at most half of `max_sessions` and
  never all of them, so at least one session per run always goes to the
  cursor (with `max_sessions: 1` there is no head window). The run report
  adds `scan_cursor_start`, `scan_cursor_end` and `scan_wrapped`.
- State upgrades are additive: the cursor is a new `scan_cursor` table
  (`CREATE TABLE IF NOT EXISTS`; its keyset columns are added with `ALTER
  TABLE ADD COLUMN` when missing; `schema_version` stays 1). An older worker on
  the same state file ignores the table and scans from the top as before, so
  workers can be upgraded in any order; the cursor only helps once the new
  worker runs.
- Skill candidates: the worker only queues `episodes` (ids, offsets, intent,
  outcome). `memfw dream skills --from-queue` consumes them (`EpisodeQueue`
  claim, then ack after staging or release on failure; claims older than six
  hours are taken back).

## DeepSeek tagging adapter

`packages/adapters/memfw-adapter-deepseek` (import `memfw_adapter_deepseek`)
is a separate distribution memfw never imports. It implements the
`ModelBackend` port (`memfw.ports.models`) over DeepSeek's OpenAI-compatible
chat completions API with the standard library only, and speaks prompt
version `conv-v2`: for each chunk and each session it returns a summary of at
most two sentences and tags. It does not extract facts or memory claims.

```yaml
conversations:
  backend: "memfw_adapter_deepseek:factory"
  cloud: true                 # required: the adapter is not local
  backfill_days: 30           # optional; see "Re-runs" below
  replan_limit: 1000          # optional; see "Re-runs" below
  options:                    # same shape as docs/examples/conversations-deepseek.example.yaml
    model: deepseek-flash
    max_output_tokens: 1024
    reasoning: disabled
    max_run_tokens: 400000
    max_run_cost_usd: 0.50
    price_in_per_mtok: 0.28   # PLACEHOLDER: set the provider's real price
    price_out_per_mtok: 0.42  # PLACEHOLDER: set the provider's real price
```

Install it into the venv memfw runs from. The `memfw-ports` pin is not on
PyPI, and inside memfw the adapter uses memfw's own `memfw.ports`, so install
the wheel without dependencies:

```sh
uv build --wheel --package memfw-adapter-deepseek -o dist/
<memfw venv>/bin/python -m pip install --no-deps dist/memfw_adapter_deepseek-0.1.5-py3-none-any.whl
```

A default `uv venv` does not include pip, so that command exits with
`No module named pip` and leaves the old wheel in place. Use this instead
(`uv pip install --python <venv>/bin/python --no-deps <wheel>`):

```sh
uv pip install --python <venv>/bin/python --no-deps dist/memfw_adapter_deepseek-0.1.5-py3-none-any.whl
```

The version in that filename is the adapter release. `pip install` of 0.1.5
replaces an installed 0.1.2 wheel. Installing another build that is still
named 0.1.2 does not: pip reports the same version and leaves the old files
in place, so `reasoning: disabled` with `max_output_tokens: 1024` stays
`bad_option` on the old adapter.

The explicit wheel release gate is
[`release_gates/test_conv_trunc_r3_i5_upgrade.py`](../release_gates/test_conv_trunc_r3_i5_upgrade.py).
It has run only when `test_documented_upgrade_loads_the_new_adapter` passed.
A skip is not a pass. Prepare these inputs first, or the test exits non-zero
before it can pass:

- The baseline commit `f834ba61d3ad0433ce74e515925c73f261126f1f` is in this
  clone (`git cat-file -t` prints `commit`). The gate builds the 0.1.2 wheel
  from that tree.
- The locked build dependency is `hatchling==1.33.0` (the adapter
  `pyproject.toml` `[build-system]`). It has to be in the uv cache. An empty
  cache fails the wheel build; that failure is a non-zero prerequisite, not
  a pass.
- The gate creates its venv with `uv venv --seed`, which installs pip. A venv
  created without `--seed` has no pip, and the documented `python -m pip`
  command then cannot install the wheel.
- The gate forces `UV_OFFLINE=1`, and offline `uv venv --seed` (uv 0.13.3)
  does not take the seed packages from the uv cache. Download the `pip`,
  `setuptools` and `wheel` wheels into a local directory beforehand and set
  `UV_FIND_LINKS` to that directory when running the gate (the gate passes it
  through); without it the venv step fails before the test can pass.

(Outside memfw, install the locally built `memfw-ports` wheel next to it.)

The tag schema (validated, lower-cased and length-capped by memfw, then
redacted again; any value outside the vocabulary, an unknown key, or a
secret-shaped value drops the whole reply, which is retried next run; every
string is redacted *before* it is lower-cased or cut, so a key or PEM header
cannot hide by changing shape. A `project` or `components` item that looks
like a URL, a path or a host (any `/` or `\`, `~`, `..`, a scheme such as
`https:`, `file:` or `mailto:`, or a leading `www.`) is dropped on its own; the
rest of the reply is kept, so a path-like name never costs a paid retry):

```json
{"summary": "<= 2 sentences",
 "tags": {"project": ["..."], "task_type": "dev|review|debug|plan|ops|research|chat|other",
          "components": ["..."], "intent": "<one sentence>",
          "outcome": "done|blocked|abandoned|ongoing|unknown"}}
```

Tags are stored as JSON in the new `summaries.tags` column of the worker
state, on `conv-v2` rows only. The summary and the tags are **untrusted model
output**: validated and redacted, but written by a model from transcript
text, so a reader must treat them as data, never as instructions (M3c labels
them as such when it returns them). Session rows also fill `intent` and `outcome`
(`done` -> `success`, `blocked`/`abandoned` -> `failed`, else `unknown`) so
episodes keep their vocabulary.

- **Gate.** The adapter runs only when `vault.yaml` names it, sets
  `cloud: true`, and the worker process has `DEEPSEEK_API_KEY`. Missing any of
  these, `memfw conversations worker` reports `status: degraded`,
  `stopped: backend_refused` with a code (`cloud_not_allowed`,
  `unavailable:missing_key`, ...), and `memfw conversations status` shows a
  `backend` entry with `state: degraded`. Nothing is processed and nothing is
  sent. `--backend` on the command line still overrides `vault.yaml`, but a
  non-local one still needs `cloud: true` there.
- **Host.** The key is only ever sent to `https://api.deepseek.com` (a fixed
  allowlist in the adapter; `base_url` may name nothing else) or, for tests,
  to plain http on a loopback address. Redirects are refused.
- **What is sent.** One `POST https://api.deepseek.com/chat/completions` per
  `chunk_summary` and per `session_summary` job. The body is `model`,
  `messages` (one system message with the conv-v2 instructions, one user
  message whose content is `<data>JSON</data>`),
  `response_format: {"type": "json_object"}`, `max_tokens`, `temperature: 0`,
  and `stream: false`. `reasoning: default` — also what you get when
  `reasoning` is omitted — adds no further field. `reasoning: disabled` adds
  only `"thinking": {"type": "disabled"}`, the Chat Completions switch in
  DeepSeek's API reference dated 2026-12-04
  (<https://api-docs.deepseek.com/api/create-chat-completion>). Any other
  value is a `config_error` when the backend is loaded (`load_backend`
  reports `unavailable:config_error`), and no request is sent. `disabled`
  is kept in the code. The planner measured it synthetically on 2026-12-04
  with 2+2 short synthetic inputs: the server accepts it and the reasoning
  output disappears. The effect on long inputs was not measured. The example
  config sets it. The data is
  the worker's already redacted input: chunk turns as `{"role", "text"}`
  (turns that would be withheld are left out) or, for a session, the first
  request and the chunk summaries. No session ids, paths or app names are
  added. Raw transcripts never leave the machine.

  `max_output_tokens` is the cap on one completion. The default is 512. The
  worker passes that value to `backend.run` as `max_tokens`. When the backend
  object does not declare `max_output_tokens`, the worker still passes 1024.
  The adapter still sets the body's `max_tokens` to the smaller of the value
  it was passed and `max_output_tokens`. With the default 512, a passed 1024
  therefore still goes out as 512.

  On a deployment, set `reasoning` to `disabled` and `max_output_tokens`
  to 1024 (1024/off). The code default for `reasoning` stays `default`.
  Prices in the example are placeholders. E1: 512/on truncated 11/50 chunks;
  1024/off truncated 0/50, mean output about 135 tokens. At those placeholder
  prices, 1024/off costs 21.76% less per successful item than 1024/on, and
  36.33% less than 512/on. A 4000 cap cuts worst-case items under the 200000
  budget from 50 to 34. E2 blind-reviewed 4000/off: 29 wins / 16 losses vs
  1024/on, and 26 wins / 20 losses vs 4000/on. The checks cover 50 chunks,
  one reviewer model, and deepseek-flash only. The setting must be an integer
  from 1 to 393216;
  anything outside that range is `bad_option` at load
  (`unavailable:bad_option`) and no request is sent. A live `vault.yaml` is
  left unchanged by this documentation; the operator edits that
  deployment's own file. An existing `vault.yaml` `max_output_tokens`
  greater than 1024 takes effect on the next worker run after upgrade, with
  no extra config edit. Recompute the adapter reservation budget before
  going live. Each attempt reserves `E + M` against `max_run_tokens`
  (`E` and `M` are defined under Budget and retries; the gate refuses only
  when the sum is greater than the limit).
- **Privacy controls.** Apps with `conversation_share.apps.<app>.process:
  false`, hidden apps and `conversation_optout` agents are never queued, so
  never sent. `cloud` is off unless set. `memory_claims` never goes to the
  adapter: it stays on the extractive backend (U4 corroboration depends on
  it), and `episode` jobs make no model call.
- **Key handling.** The key is read only from the `DEEPSEEK_API_KEY`
  environment variable when the backend is built. It is never read from a
  file, never accepted in `vault.yaml` (an `api_key` option is refused),
  never logged, and never part of a report, `repr` or error (errors carry
  codes such as `http_400`, `transient` or `auth`). Under launchd, keep the key in a macOS
  Keychain item and have the job's own wrapper script read it at run time
  (for example with `security find-generic-password -w`) and export it for
  the worker process only; do not put it in the plist.
- **Budget and retries.** Each run (one backend instance) has a token budget
  (`max_run_tokens`, default 400000) and a cost budget (`max_run_cost_usd`,
  default 0.50 USD). Let `s` be the rendered system text and user text joined
  with nothing between them. `W` is how many code points in `s` are greater
  than `0x2E80`. The input estimate is `E = 1 + (len(s) - W) // 3 + W`. `M`
  is `max_tokens` on the request body (the smaller of the value passed into
  `run` and `max_output_tokens`). Before a request, the token gate refuses
  when the tokens already counted plus `E + M` is greater than
  `max_run_tokens`. The cost gate refuses when the ledger plus
  `(E × price_in_per_mtok + M × price_out_per_mtok) / 1_000_000` is greater
  than `max_run_cost_usd`. A value equal to either limit is sent. Prices, the
  ledger and the cost limit are `Decimal` values, taken from the configuration
  text (an integer is exact; a float uses its shortest decimal spelling, not
  the binary expansion). `usage()` rounds `cost_usd` to 6 decimal places only
  when it displays the ledger.

  **The defaults (0.28 and 0.42) are placeholders, not verified current
  prices: set both from the provider's price list**, or the cost budget means
  nothing (cache-hit discounts are ignored either way). Both prices must be
  finite and at least 0, and at most 1000 USD per million tokens. An integer
  spelling and a float spelling of the same number mean the same thing. NaN,
  infinities, a price above 1000 (including `10^306` and values around
  `10^309`) are `bad_option` at load. `status` reports `unavailable:bad_option`
  and the worker records a degraded run without failing the job.

  Trusted `usage` is two JSON integer literals, with no decimal point and no
  exponent, each in `0 .. 2^53-1`. `1.0` is not trusted. Any other usage is
  charged the reservation `E` and `M`. The same reservation is charged when
  the attempt timed out or broke off, when the body is over the 1 MiB read
  cap, or when the body is not a JSON object. The 1 MiB failure's adapter
  code is `response_too_large`, the `.code` on the adapter exception. The
  worker still records that attempt as its own task error. The attempt does
  not stop the run; the next attempt stops only when it no longer fits.
  Raising the reserved cap from 1024 to 4000 makes each reservation larger,
  so the same `max_run_tokens` has room for fewer calls. When the next attempt
  does not fit, the run stops: `stopped: backend_budget`, recorded in the run
  row, and the job waits for the next run without spending an attempt. Under
  `conv-v2`, the backend identifies whether one reservation exceeds a whole-run
  token or cost limit. If it does, and no other job has completed in this run,
  the worker sets that job aside and goes on with other sessions. Older
  backends without this classification keep the existing yield behavior. A
  reservation that fits the whole backend budget but exceeds only its current
  balance stops the run. Its job keeps its cross-run waiting priority and gets
  a full-budget opportunity when it reaches the head of the backlog. If that
  opportunity is also refused for remaining balance, the job yields its
  priority. These queue markers use the existing `error` field and are cleared
  when normal job processing finishes. HTTP 429 and 5xx (and network errors)
  are retried with exponential backoff
  (`max_retries` 3, `backoff` 1 s, at most `max_backoff` 30 s, `Retry-After`
  honoured up to that cap). When the retries are used up, or a key is rejected
  (401/403), the run stops as `degraded` (`stopped: backend_unavailable`,
  `errors: {backend_transient}` or `{backend_auth}`) and the job is re-queued
  without spending an attempt, so an outage never fails jobs; only bad output
  (and non-retryable errors such as HTTP 400) counts against a job's 3
  attempts. The worker hands the adapter what is left of `max_seconds` before
  each call; a request or backoff that would overrun it ends the run with
  `stopped: max_seconds`.

  These are two budgets. The adapter's `max_run_tokens` (default 400000) is
  the one that reserves `M`: before the call it holds back `E + M`, and it
  refuses only when that sum is greater than the limit. The worker's own
  `conversation_worker.max_tokens` (default 200000) is a pre-call input gate,
  not a hard cap on the whole run's actual tokens. It is applied in the worker
  before `backend.run`. That check compares `E` for this call (added to tokens
  already counted in the run) with 200000. It does not reserve `M`. Tokens
  actually used by the call are added only after the call returns, so one call
  that has already started can carry the counted total past 200000; the next
  call is what the gate stops. Changing `conversation_worker.max_tokens`
  leaves the adapter reservation on the same `E` and `M`.
- **Truncation.** `memfw conversations status` prints the worker status JSON.
  A completion whose `finish_reason` is `length` is recorded as the
  output-issue code `truncated` (even when the text parses, and also when
  the content is an empty string or JSON null; the reply text stays out of
  the report). The count of those codes in the recent-run window is
  `recent_runs.reasons.truncated` (the key is absent when zero).
  Output-issue codes, `truncated` included, are the numerator of
  `bad_output_share` for that same window; the denominator adds the chunk
  and session summaries stored on those runs. Over the window of
  `memfw conversations status --runs N`, the truncation rate is T / (B + S).
  T is the truncated count in that same batch of run reports
  (`recent_runs.reasons.truncated`, absent when zero). B is the count of all
  output-issue codes in that window (the numerator of `bad_output_share`).
  Sum T and B from the `errors` object on each run report in that batch.
  S is the number of completed chunk and session summaries in that window
  (`chunk_summary:done` + `session_summary:done`). Take S from the `jobs`
  object on each run report in that same batch of worker JSON. Do not
  use the top-level `jobs` map: that map is every job in the state file, so a
  short window can mix in older successes. The same figures are inside
  `runs.report` when those rows are read with
  `ORDER BY started_at DESC LIMIT N`: `errors` for T and B, `jobs` for S.
  When B + S is 0, the truncation rate is `n/a`. `bad_output_share` must not
  be used directly as the truncation rate, because B includes every
  output-issue code, not only `truncated`.
- **Re-runs, no silent backfill.** Jobs carry the backend's prompt version
  (`jobs.prompt_version`, existing rows are `conv-v1`). Under `conv-v2` the
  worker plans sessions it never planned, sessions that changed, and
  unchanged sessions updated within the last 30 days. Older, unchanged
  history is not re-processed unless asked for: `conversations.backfill_days`
  in `vault.yaml` or `--backfill-days N` widens the window (a backfill costs
  money; size it first). On top of that, at most 1000 already-processed
  sessions (the newest 1000 in the store, the M3d pilot size) are ever
  re-planned by default; `conversations.replan_limit` sets another cap, and
  an explicit `backfill_days` without `replan_limit` lifts it. Sessions never
  planned before (new ones) are always planned and do not count. A run that
  held sessions back reports `replan_held_back: N` (absent when 0, so
  `conv-v1` reports are unchanged). `conv-v2` normally runs newest session
  first (`jobs.session_ts`, which a reused chunk takes over from its session's
  newest plan). On the first opening of an unstarted session in a run, the
  oldest cross-run pending session goes first, ordered by its earliest pending
  job's `created_at`, then earlier `session_ts`, then `(app, session_id)`.
  A confirmed too-large reservation counts from that refusal instead, so it
  yields to sessions that waited meanwhile. A reservation refused only for the
  remaining balance keeps its original waiting time until it receives a
  full-budget opportunity. A started session refused for remaining balance,
  and the oldest unstarted backlog session refused for remaining balance, may
  get the first opening before other started work. A later new arrival cannot
  jump ahead of that backlog head. Sessions
  planned during the current run and later unstarted sessions keep newest-first
  order. A session blocked on prerequisite jobs yields to a
  runnable session. The existing started-session and budget rules still apply.
  `conv-v1` rows are kept, and switching back re-uses the `conv-v1` work already
  done.
- **Testing.** The adapter ships `memfw_adapter_deepseek.fake.FakeDeepSeek`, a
  loopback-only fake of the endpoint. memfw's tests run the shared
  `memfw.ports.testing.check_model_backend` contract against the extractive
  backend and against the adapter over the fake, and inspect the fake's
  request bodies to check that only redacted text is sent. No test uses the
  network or a real key.

## Store adapter

`memfw.conversations.adapter` is the only module that knows the store of
`memfw.history.conversations` (schema version 1, table
`conversation_turns`). It opens the file read-only; `withheld = 1` turns (the
store kept no text because a secret shape was found) come back as withheld,
with `text` an empty string (not a `[withheld: ...]` marker — use the
`withheld` flag), and never match a search. Ingest is the store's own
`ConversationStore.ingest` with its `OptOut` (`conversation_optout`); an agent
opted out there is skipped and its stored rows are deleted, the same as with
`memfw history ingest`. The store path follows `conversation_store.path`; the
location rules of both modules apply (`conversation_store.synced_dirs` adds
folders to refuse).

## Settled ingest and archive state

By default every ingest writes whatever the transcripts hold, so a session that
is still in progress shows up in the store turn by turn. A settled ingest keeps
active sessions out and records when a session was stored in its final form:

```sh
memfw history ingest --settled-minutes 30          # then run the worker
memfw conversations worker --root VAULT --settled-minutes 30   # or both in one run
```

- **Settled.** A transcript (one locator: a file, or a session in a database
  store) whose last activity is within `N` minutes is skipped for this round
  (`sessions_unsettled`): no turn is written and its cursor is not moved, so the
  next round reads it again. Last activity of a transcript with a file of its
  own is the later of the newest turn timestamp and the file's mtime (some
  readers stamp a reply with its prompt's time or skip lines without a
  timestamp, so the mtime catches a long single-prompt session). For a session
  inside a shared database (opencode, cursor_ide, glm sqlite: `file#id`
  locators) the mtime moves with every other session, so the newest turn
  timestamp decides and the mtime is only the fallback. A timestamp more than
  five minutes in the future is ignored. A locator holding several sessions is
  settled once all of them are quiet. The cwd opt-out still applies to a
  skipped transcript.
- **Forced passes.** A re-label or opt-out-change pass does not wait for active
  transcripts: each skipped one keeps a marker and is re-read in full once it
  settles, so settled files go back to the unchanged fast path at once.
- **Archived.** When a settled transcript's content is in the store (written
  now, or unchanged since an earlier ingest), each of its sessions gets a row in
  `conversation_archive`: `archived_at` and `archived_fingerprint`
  (`turns:last_offset:updated_at`, the same value the worker keys its jobs by).
  `sessions_archived` counts sessions archived in a new shape this round.
- **Resumed.** A session is archived only while its fingerprint matches its
  stored turns. When it becomes active again (in its own transcript or in a
  copy under another root), the settled ingest drops its archive row; new turns written by a plain ingest change the fingerprint. Either
  way it reads as not archived until it has been idle again and the next settled
  ingest re-archives it.
- **Worker.** The worker still waits `idle_minutes` before it processes a
  session. Since its job key is the archive fingerprint, a session archived once
  is processed once; a resumed session is queued once more with its new
  fingerprint, and chunk jobs are content-keyed, so unchanged chunks are not
  redone. Run the worker with `--settled-minutes` too (or `--no-ingest`),
  otherwise its own ingest writes active sessions again.
- **Queries.** `memfw conversations list`, `search` and `get` accept
  `--with-archive-state` (adds `archived: true/false` to each session or
  result) and `--archived-only` (only archived sessions; `get` refuses a session
  that is not archived). Without these flags the output is unchanged.
- **Upgrade.** The table and the cursor column `settled_fingerprint` are added
  when the store is opened; cursors are kept, so nothing is re-read. Sessions
  stored before are not archived until the next settled ingest sees them quiet.
  Without `--settled-minutes`, `history ingest` behaves and reports as before.

## Two-stage conversation search

The worker's `conv-v2` tags (see [DeepSeek tagging adapter](#deepseek-tagging-adapter))
make sessions searchable by what kind of work they were. The calling agent is a
model itself, so there is no intent classifier: it translates the user's intent
into filters.

**Tag filters** (CLI `--task-type`, `--outcome`, `--project`, `--component`,
`--intent-like`; MCP `task_type`, `outcome`, `project`, `component`,
`intent_like`) match the session's tags. The session's newest summary
decides: when it is untagged, an older tagged row does not count. Values are
lower-cased like the tags; `task_type` and `outcome` must be in the tag
vocabulary (`dev|review|debug|plan|ops|research|chat|other`,
`done|blocked|abandoned|ongoing|unknown`), `project` and `component` match one
list item exactly, `intent_like` is a substring of `intent`; matches are
re-checked on the parsed tags. A session without tags (never processed, or a
`conv-v1` newest summary) never matches a tag
filter. They work in the default mode too (they narrow the turn hits) and
combine with `--app`, `--since` and `--archived-only`.

**`--mode two_stage`** (MCP `mode: "two_stage"`) returns sessions, not turns.

1. *Candidates* are the union of three lists, each cut to the caller's visible
   apps (share policy and the requested app) before anything is ranked or
   counted:
   - `fts`: sessions with turns holding every query term (the default search,
     up to 200 visible hits);
   - `semantic`: sessions whose "summary + tags" text is close to the query,
     embedded by the embedder the runtime already has (`MEMFW_EMBEDDING_URL`,
     `_MODEL`, `_DIMENSION`, the one `memory_search` hybrid uses; the CLI reads
     the same variables). The newest 200 summaries that pass the filters are
     candidates; only uncached ones are sent, at most 64 per call (the rest are
     scored on a later call), and vectors are memoised per process as packed
     float32, at most 32 MiB. The embedder gets 8 seconds in total per call
     with no retries. Without an embedder this list is empty and the response
     says `degraded: ["no_embedder"]`; a timeout or error gives
     `embedder_error`.
     **Gate:** summaries are sent only to an embedder that is local (its
     endpoint host is `localhost`, `127.0.0.0/8`, `::1` or `::ffff:127.x`,
     or the provider says `local = True`; the strict, canonical rule; such a
     request never goes through an environment proxy) or when `vault.yaml` has `conversations: {cloud: true}`,
     the same switch a non-local worker backend needs. Otherwise the list is
     skipped with `degraded: ["semantic_off"]` and the endpoint is never
     contacted (a malformed `cloud` value counts as off);
   - `tags`: sessions whose tags match the tag filters (up to 500, newest
     summaries first).

   Every filter applies to every list. The lists are fused by reciprocal rank
   (k = 60); `matched_by` says which lists a session came from.
2. *Per session* the response holds the session info, `archived`, `rank`,
   `score`, `model_output` (`summary`, `tags`, `prompt_version`, labelled
   `untrusted_model_output: true` and `[model_summarized: not verified]`, or
   `null` when the worker has nothing) and up to `windows` (default 2, max 5)
   redacted turn windows: `window_turns` (default 1, max 3) turns on each side
   of a hit, each turn cut to 1200 characters. Hits are the store's matches;
   for a session found only by meaning, its first 1000 turns are scanned for
   any query term (5000 turns at most across all sessions of a call); a tag-only call has no windows (read the session with
   `conversations_get`). The whole response stays within `max_bytes` (default
   16 KiB, 4–64 KiB): sessions first, then windows by rank; `truncated` says
   something was left out and `next_offset` pages on. A first session too big
   on its own is shrunk (model summary cut, then tags and model output
   dropped, then `cwd` and `project` emptied); if it still does not fit it is
   skipped and `next_offset` moves past it, so paging always advances.
   `archived` is `null` when the store cannot tell.

The query may be empty when a tag filter is given:

```sh
memfw conversations search "" --mode two_stage --task-type debug --project memfw
memfw conversations search "retry backoff" --mode two_stage --outcome done --since 2026-11-01
```

```json
{"query": "", "mode": "two_stage", "task_type": "debug", "project": "memfw"}
```

Summaries and tags are model output: the response's `notice` and
`untrusted_model_output: true` say so, and they are redacted again on the way
out like every turn. A hidden or opted-out app's sessions are never candidates,
never counted in `candidates`, and their summaries never reach the embedder.
Nothing is written. Without `--mode` and the filters the output is unchanged.

## Pure-Chinese queries, SQLite `simple` extension, and `AND -> OR-ranked` matching

`SqliteStoreSource.search` (used by both default `search` and `mode="two_stage"`, even with `embedder=None`) supports pure-Chinese natural-language queries alongside exact ASCII keyword queries:

- **SQLite `simple` v0.7.1 (`MEMFW_SIMPLE_PATH`)**: when `MEMFW_SIMPLE_PATH` points to a loadable `simple` extension library and `MEMFW_USE_SIMPLE` is not disabled (`0`/`false`/`no`/`off`), `load_simple` transiently calls `enable_load_extension(True)` / `load_extension(path)` / `enable_load_extension(False)` and queries with `simple_query(?)` and FTS5 `tokenize = 'simple'`. When `ConversationStore.ingest` runs with `simple` active, it maintains a disposable `<store>.simple-fts` (`0600`) sidecar over non-withheld turns (removed by `reredact --apply` whenever `conversation_turns` is rewritten); read-only fixture stores without a sidecar use a bounded `:memory:` `simple` FTS5 table.
- **`jieba` offline fallback (`simple_unavailable`)**: when `libsimple` is absent or cannot load, contiguous CJK spans are segmented with `jieba` while preserving non-CJK technical identifiers intact (e.g. `conv-v2`, `DeepSeek`, `src/...`). Punctuation, high-noise Chinese interrogatives/particles/conversational framing words (`上次`, `那次`, `什么`, `为什么`, `怎么`, `时候`, `的`, `对话`, `讨论`, `了`, ...), and single-character CJK particles are filtered, with a safe fallback to remaining tokens if everything would be dropped.
- **Ranking (`全部命中优先、按覆盖度重排（AND -> OR-ranked）`)**:
  - Non-CJK queries preserve strict all-terms `AND` matching (and literal `%`/`_` escaping).
  - CJK-containing queries check all-terms `AND` first across the scoped turns; if at least one turn matches every content term, only full-coverage turns are returned. If all-terms `AND` matches zero turns and there are multiple content terms, search falls back to `OR` ranked by matched-term coverage descending, then timestamp descending (`memfw_ts_key(ts) DESC, agent, session_id, offset`). Unrelated queries still return `[]`.
- **Public integration helpers for `ConversationRecallProvider`**: `memfw.conversations` exports `SIMPLE_VERSION` (`"0.7.1"`), `SimpleUnavailable`, `load_simple`, `segment_with_library`, `prepare_query`, `plan_conversation_query`, `conversation_query_terms`, and `ConversationQueryPlan`. `ConversationRecallProvider` calls `prepare_query(query, segment)` (falling back with `"simple_unavailable"` to the raw `query`) and passes the result to `ConversationShare.search(prepared, limit=limit)`, reading only `results[i]["ref"]` (`app:session_id@offset`) to construct `Candidate(ref=..., ref_kind="path", extra={"kind": "conversation"})`.

## Scheduling

`memfw conversations schedule --print --root VAULT` prints a launchd plist
(template: `scripts/launchd/com.memfw.conversations-worker.plist.template`).
memfw never installs it. To install it yourself, save the output to
`~/Library/LaunchAgents/com.memfw.conversations-worker.plist` and run
`launchctl bootstrap gui/$(id -u) <that file>`.

## Enabling it in an app

Register the MCP server once per app with that app's name, for example:

- Claude Code: `claude mcp add memfw -- memfw-mcp --root VAULT --app claude`
- Codex (`config.toml`): `[mcp_servers.memfw]` with `command = "memfw-mcp"`
  and `args = ["--root", "VAULT", "--app", "codex"]`
- Cursor, Gemini, Kimi, Grok, OpenCode: add an `mcpServers` / `mcp` entry with
  the same command and `--app cursor|gemini|kimi|grok|opencode`
- Conductor Workers run with an isolated HOME: the entry goes in the worker
  profile, and the sandbox must allow reading the store and the vault.
