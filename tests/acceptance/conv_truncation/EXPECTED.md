# Expected breakdowns for `conv_truncation`

The suite has three files.  `test_conv_truncation_r2.py` runs against two refs
with the same `xfail(strict=False)` markers (per its dispatch card); the
round-3 file runs plain (its strict-xfail markers were removed once the
delivery made them strict-XPASS, per the round-3 dispatch card); the round-1
file keeps its `xfail(strict=True)` markers and is run with `--runxfail` on
the delivery tip.  Any run whose counts differ from these tables is a
regression or a new baseline fact and must be investigated, not papered over.

## baseline `fe5ac70a` — round-3 file `test_conv_truncation_r3.py`

`7 failed` (7 nodes, exit 1).  Every node fails by assertion, not by error:

- `test_adapter_wheel_upgrade_from_the_previous_release`: the baseline builds
  a wheel still named 0.1.2, plain `pip install --no-deps` leaves the old
  0.1.2 files in place (the documented pip behaviour), so the recommended
  config stays `bad_option` and the version never rises.
- `test_unreadable_usage_is_charged_the_reservation[absent|string|negative|nan]`:
  absent/negative are charged ~0.3x the reservation (report tokens 644/598,
  second request sent), string/NaN are recorded as `DeepSeekError` with no
  summary.
- `test_huge_integer_rate_is_bad_option_and_sends_nothing[in|out]`: baseline
  raises an uncaught `OverflowError` (`int too large to convert to float`)
  instead of `unavailable:bad_option`.

(The development-time run of the same file with
`xfail(strict=True, reason="fixed by conv-trunc r3")` markers was
`7 xfailed`, exit 0.)

## delivered tip `6e841d2c` — round-3 file `test_conv_truncation_r3.py`

`7 passed` (7 nodes, exit 0).  No xfail, no skip, no error.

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
MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r3.py \
  tests/acceptance/conv_truncation/run_at_ref.sh fe5ac70a -rxX --tb=line   # 7 failed, exit 1

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r3.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 6e841d2c -rxX --tb=line   # 7 passed, exit 0

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r2.py \
  tests/acceptance/conv_truncation/run_at_ref.sh f834ba61 -rxX --tb=line   # 10 passed, 7 xfailed, 5 xpassed

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r2.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 6e841d2c -rxX --tb=line   # 10 passed, 12 xpassed

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 6e841d2c --runxfail -rxX --tb=line   # 8 passed
```

(also run with `MEMFW_VENV=$PWD/.venv311`; both interpreters must agree.)
