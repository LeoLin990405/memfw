# Expected breakdowns for `conv_truncation`

The suite has four files.  The round-4 file `test_conv_truncation_r4.py`
is described first (see its section below).  `test_conv_truncation_r2.py` runs against two refs
with the same `xfail(strict=False)` markers (per its dispatch card); the
round-3 file runs plain (its strict-xfail markers were removed once the
delivery made them strict-XPASS, per the round-3 dispatch card); the round-1
file keeps its `xfail(strict=True)` markers and is run with `--runxfail` on
the delivery tip.  Any run whose counts differ from these tables is a
regression or a new baseline fact and must be investigated, not papered over.

## baseline `6e841d2c` — round-4 file `test_conv_truncation_r4.py`

`8 failed, 13 passed` (21 nodes, exit 1).  While the change was
undelivered the 8 failing nodes carried
`xfail(strict=True, raises=AssertionError, reason="fixed by conv-trunc r4")`
(baseline `13 passed, 8 xfailed`, exit 0); on the delivery tip all 8 became
`[XPASS(strict)]` and the markers were removed, so the committed file runs
plain.  Each baseline failure is an assertion (no setup error; the estimate
probes are module-scoped fixtures, so a broken probe is an ERROR):

- `test_trusted_usage_with_unusable_body_is_charged_on_the_cost_gate[stop-null|empty-choices]`
  and `..._on_the_token_gate[stop-null|empty-choices]`: the baseline does not
  charge trusted usage on an unusable body, so the second request goes out
  under the "low" budget (I7).
- `test_untrusted_token_counts_are_charged_the_reservation[one-point-zero|exponent]`:
  `1.0` / `7.777e3` are accepted as counts (stored `tokens_in` 1 / 7777, or the
  second request goes out under the low budget).
- `...[over-2-53]`: `2**53` is accepted and stored as `tokens_in`.
- `...[4301-digits]`: the body fails to decode, `DeepSeekError`, no summary.

The 13 passing nodes already hold on the baseline and carry no marker:
`length-null` on both gates (a `length` finish is already charged its
usage), the usable-body positive control (cost and token), both read
boundaries plus the `response_too_large` reason, the reservation formula
with a non-zero input rate, and the untrusted forms `array`, `bool`,
`fraction`, `inf`, `one-side`.

### How the round-4 file observes the ledgers

The ledgers are not public; the file reads them through the documented
pre-attempt budget check: "is the next request sent under budget B".  The
unpublished input estimate `E` comes from module-scoped bisection probes
over `max_run_tokens` (`p1 = E1 + M + c`, `p2 = S + E2 + M + c`, `c` the
unknown strictness of the comparison; every bracket holds for `c` in {0, 1}).
With `price_in_per_mtok: 0` the cost brackets need no `E` and are exact to
0.1%.  Two-session runs use "alpha"/"bravo" sessions of equal length; the
second chunk's estimate is taken as the first's ±100 tokens and the runs
check the two requests are the two different chunks.

### What the round-4 file deliberately does not cover

- `response_too_large` is read from the adapter's own `run` error (the worker
  records only the `DeepSeekError` form per Q43-1); the spec names no public
  place for it.
- What the summary record stores for untrusted usage is not specified; the
  file only asserts its token columns hold no untrusted number and stay in
  `0..2**53-1`.
- Python 3.11's nesting-depth `RecursionError` (audit M7), a non-JSON 200
  body, NaN / negative counts (round 3 has them) and the I5 release-gate move
  (M10) are not in this file.
- The budget comparison is assumed to be the same on both ledgers and the
  input estimate to be deterministic for identical text.

## delivered tip `69ab1ef0` — round-4 file `test_conv_truncation_r4.py`

`21 passed` (21 nodes, exit 0).  No xfail, no skip, no error.  On the same
tip the older files keep their counts: round-3 `12 passed`, round-2
`10 passed, 12 xpassed`, round-1 `8 passed` with `--runxfail`.

## baseline `fe5ac70a` — round-3 file `test_conv_truncation_r3.py`

`9 failed, 3 passed` (12 nodes, exit 1).  Every failure is an assertion
(`AssertionError` or `pytest.fail`), not a fixture or setup error:

- `test_adapter_wheel_upgrade_from_the_previous_release`: the baseline builds
  a wheel still named 0.1.2; the release doc's own command (plain
  `pip install --no-deps dist/<wheel>`) leaves the old 0.1.2 files in place
  (the documented pip behaviour), so the probe still reads `refused` /
  `bad_option` after the upgrade.
- `test_unreadable_usage_is_charged_the_reservation[absent|string|negative|nan]`:
  absent/negative are charged well under the reservation (second request sent
  within a `(2-δ)`-reservation budget), string/NaN are recorded as
  `DeepSeekError` with no summary.
- `test_unreadable_usage_charge_does_not_exceed_the_reservation[string|nan]`:
  `DeepSeekError` recorded, no summary.
- `test_huge_integer_rate_is_bad_option_and_sends_nothing[in|out]`: baseline
  lets an `OverflowError` (`int too large to convert to float`) escape the
  worker pass instead of reporting `unavailable:bad_option`.

The 3 passing nodes do not depend on the round-3 change and carry no marker:
`test_readable_usage_lets_the_second_request_go` (positive control: a normal
`usage` block lets the second request go under the same budget) and
`test_unreadable_usage_charge_does_not_exceed_the_reservation[absent|negative]`
(upper side of the charge bracket: the baseline undercharges, which also lets
the second request go).

Development-time run with `xfail(strict=True, reason="fixed by conv-trunc r3")`
on the 9 round-3 nodes: baseline `3 passed, 9 xfailed` (exit 0), delivery
`9 failed` as `[XPASS(strict)]` + `3 passed`; the markers were then removed.

## delivered tip `6e841d2c` — round-3 file `test_conv_truncation_r3.py`

`12 passed` (12 nodes, exit 0).  No xfail, no skip, no error.

### What the round-3 file deliberately does not cover

- I5 builds both wheels with an in-process stdlib builder from `git archive`
  output instead of the doc's `uv build --wheel` step (the run is offline and
  must not resolve a build backend).  The install step is the doc's own argv
  with only `<memfw venv>/bin/python` and `dist/` filled in.  The
  `memfw-ports` wheel is built from the ref under test for both installs.
- I6 runs with `price_in_per_mtok: 0`, so only the output side of the
  reservation (body `max_tokens` × output rate) is bracketed; the input
  estimate is not specified and is not checked.  The charge is bracketed to
  within δ = 0.1% of the reservation from both sides instead of the
  scenario's literal "budget exactly one reservation" (float rounding).
- I6 variants: absent, string, negative, NaN.  `usage` as a list, fractional
  or boolean counts, `inf`, and the "body too large to read `usage`" case are
  not tested (the last one has no usable content, which the scenario
  requires).  The `nan` variant is sent as Python's `json.dumps` writes it (a
  bare `NaN` token, outside strict JSON); the delivery treats the body as
  usable and the count as non-finite.
- I6 asserts the cost ledger (via the two budget brackets), the written
  summary and the request count only; token counts and `status` are not
  specified for this case and are not asserted.
- I5's reasoning check follows the round-1 rule (exactly one added field
  that reads as a reasoning switch): the spec does not name the D0 field.

## baseline `f834ba61` — round-2 file `test_conv_truncation_r2.py`

`10 passed, 7 xfailed, 5 xpassed` (22 nodes, exit 0)

- xfailed (7): `upper-bound`, `out-of-range[393217]`, `truncated-null-length`,
  `non-finite[in-nan|in+inf|out-nan|out+inf]`.
- xpassed (5): `out-of-range[0|4000.5|str-4000]`, `non-finite[in-inf|out-inf]`
  (the baseline already rejects these; strict=False lets them xpass).
- The stop-with-null code-name half
  (`test_stop_reply_with_null_content_keeps_the_deepseek_error_form`) is plain
  and must pass on both refs: it asserts the `DeepSeekError` family form.  The
  raw job row and report errors record `DeepSeekError` on both refs (verified
  against the raw DB; rev43's "baseline lower-cased" note was a misread of a
  lower-cased failure surface); the assertions stay case-insensitive per
  planner ruling Q43-1 appended to spec.md.

## delivered tip `6e841d2c` — round-2 file `test_conv_truncation_r2.py`

`10 passed, 0 xfailed, 12 xpassed` (22 nodes, exit 0)

- No xfailed and no failed node may remain.
- Every xfail-marked node must xpass: `upper-bound`,
  `out-of-range[393217|0|4000.5|str-4000]`, `truncated-null-length`,
  `non-finite[in-nan|in+inf|in-inf|out-nan|out+inf|out-inf]`.

## delivered tip `6e841d2c` — round-1 file `test_conv_truncation.py`

`8 passed` with `--runxfail` (8 nodes, exit 0).  Its
`xfail(strict=True)` nodes are the delivered round-1 behaviour and are run
with `--runxfail` on the delivery tip (the rev38–rev44 convention).

## Verification commands

```
MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r4.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 6e841d2c -rxX --tb=line   # 8 failed, 13 passed, exit 1

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r4.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 69ab1ef0 -rxX --tb=line   # 21 passed

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r3.py \
  tests/acceptance/conv_truncation/run_at_ref.sh fe5ac70a -rxX --tb=line   # 9 failed, 3 passed, exit 1

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r3.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 6e841d2c -rxX --tb=line   # 12 passed, exit 0

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r2.py \
  tests/acceptance/conv_truncation/run_at_ref.sh f834ba61 -rxX --tb=line   # 10 passed, 7 xfailed, 5 xpassed

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r2.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 6e841d2c -rxX --tb=line   # 10 passed, 12 xpassed

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 6e841d2c --runxfail -rxX --tb=line   # 8 passed
```

(also run with `MEMFW_VENV=$PWD/.venv311`; both interpreters must agree.)
