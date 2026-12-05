# Expected breakdowns for `conv_truncation` (round-2 file)

`test_conv_truncation_r2.py` is written to run against two refs with the same
markers (`xfail(strict=False)` per the dispatch card).  Any run whose counts
differ from these tables is a regression or a new baseline fact and must be
investigated, not papered over.

## baseline `f834ba61` — `9 passed, 8 xfailed, 5 xpassed` (22 nodes, exit 0)

- xfailed (8): `upper-bound`, `out-of-range[393217]`, `truncated-null-length`,
  `stop-null-bad-response-form`, `non-finite[in-nan|in+inf|out-nan|out+inf]`.
- xpassed (5): `out-of-range[0|4000.5|str-4000]`, `non-finite[in-inf|out-inf]`
  (the baseline already rejects these; strict=False lets them xpass).

## delivered tip `2c03a554` — `9 passed, 1 xfailed, 12 xpassed` (22 nodes, exit 0)

- The only xfailed node must be
  `test_stop_reply_with_null_content_keeps_the_bad_response_form`
  (delivered tip records `DeepSeekError`, pending QUESTION Q43-1 in
  `inbox/reports/deepseek-rev43-20261204.md`).
- Every other xfail-marked node must xpass: `upper-bound`,
  `out-of-range[393217|0|4000.5|str-4000]`, `truncated-null-length`,
  `non-finite[in-nan|in+inf|in-inf|out-nan|out+inf|out-inf]`.

## Verification command

```
MEMFW_VENV=$PWD/.venv tests/acceptance/conv_truncation/run_at_ref.sh <ref> -rxX --tb=line
```

(also run with `MEMFW_VENV=$PWD/.venv311`; both interpreters must agree.)
