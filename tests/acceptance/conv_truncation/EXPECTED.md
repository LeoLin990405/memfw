# Expected breakdowns for `conv_truncation` (round-2 file)

`test_conv_truncation_r2.py` is written to run against two refs with the same
markers (`xfail(strict=False)` per the dispatch card).  Any run whose counts
differ from these tables is a regression or a new baseline fact and must be
investigated, not papered over.

## baseline `f834ba61` — `10 passed, 7 xfailed, 5 xpassed` (22 nodes, exit 0)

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

## delivered tip `2c03a554` — `10 passed, 0 xfailed, 12 xpassed` (22 nodes, exit 0)

- No xfailed and no failed node may remain.
- Every xfail-marked node must xpass: `upper-bound`,
  `out-of-range[393217|0|4000.5|str-4000]`, `truncated-null-length`,
  `non-finite[in-nan|in+inf|in-inf|out-nan|out+inf|out-inf]`.

## Verification command

```
MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r2.py \
  tests/acceptance/conv_truncation/run_at_ref.sh <ref> -rxX --tb=line
```

(also run with `MEMFW_VENV=$PWD/.venv311`; both interpreters must agree.
The tables describe the round-2 file only, hence `MEMFW_SUITE_TARGET`.)
