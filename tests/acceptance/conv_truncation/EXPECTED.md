# Expected breakdowns for `conv_truncation`

The suite has ten files.  The round-10 file `test_conv_truncation_r10.py` is
described first, then round 9, 8, 7, 6, 5 and 4.

**Since test round 10 (r10 `c163c2df`) no node carries an xfail marker.**
The 86 round-10 nodes red on r9 `48d2cb64` carried
`xfail(strict=True, raises=AssertionError)` while the suite was frozen on r9
(suite commit `0f8b8586`, set `R9_RED`); the 104 round-9 nodes red on r8
`82d2cd43` carried the same marker while frozen on r8 (suite commit
`33a76ecf`, set `R8_RED`).  Both sets are removed now, as round 8 removed
every earlier marker (planner rulings 「依据复审 #7」 验收口径 (4)).
The historical tables below still name the nodes that were marked and the
baselines on which they failed; run them today without `--runxfail`.  Any
run whose counts differ from these tables is a regression or a new baseline
fact and must be investigated, not papered over.

## round 10 — `test_conv_truncation_r10.py` (91 nodes)

Rulings 「依据复审 #9 … 2026-12-09」 and 「r10 交付（ec04ca80）后的裁定」; triggers
and outward behaviour of audit #9.  Author: Claude acceptance (the r10
developer is Claude too: same-source acceptance).  The MCP golden comes from
v0.8.1 `c2dfd5b3` (`golden_r10_v081.py`, written by `capture_golden_r10.py`;
captured twice, identical).

| Group | Nodes | r9 `48d2cb64` | r10 `c163c2df` |
| --- | ---: | --- | --- |
| I16 `test_money_in_an_anchored_and_referenced_container_is_bad_option[{options,conversations}-{alias,merge}-{key}-{kind}]`, kinds `octal-017`, `underscore-1_000`, `quoted`, `float`, `int` | 60 | 60 red (requests sent) | 60 green |
| I16 control `test_anchor_in_place_that_nothing_references_is_sent_control[options\|conversations]` | 2 | green | green |
| M23 `test_non_specific_tag_on_money_is_bad_option[{key}-{plain,quoted}]` | 6 | 6 red (sent) | 6 green |
| M24 `test_bad_float_text_on_another_key_is_written_back[{root-key,nested-list}-{privacy,budget,vault-id}]` | 6 | 6 red (`bad_option: sentinel_value` / CLI failure) | 6 green |
| I17 `test_4mb_worst_case_is_refused_before_parsing` | 1 | red (read: no size cap) | green |
| I17 `test_unfolded_bytes_over_the_cap_are_bad_option[1mib-worst\|9mib-unfolded]` | 2 | 2 red (read) | 2 green |
| I17 control `test_unfolded_bytes_under_the_cap_read_control` (6 MiB unfolded) | 1 | green | green |
| I17 `test_budget_dry_run_on_a_worst_case_is_bounded[4mb-worst\|1mib-worst\|9mib-unfolded]` | 3 | 3 red (4 MB / 1 MiB killed by the watchdog past 1 GiB RSS; 9 MiB printed 9.5 MB) | 3 green |
| I17 `test_budget_dry_run_output_over_8_mib_is_refused` | 1 | red (10.9 MB printed) | green |
| I17 control `test_budget_dry_run_under_the_cap_prints_the_config_control` | 1 | green | green |
| MCP `test_mcp_refused_vault_yaml_answers_the_v081_config_error_envelope[node-cap\|byte-cap-1mib-worst\|byte-cap-9mib-unfolded\|nesting-100-with-alias\|over-1mib-4mb-worst]` | 5 | 5 red (r9 predates the 0.8.1 snapshot read: `memory_search` answers normally) | 5 green |
| MCP control `test_mcp_unparseable_vault_yaml_matches_the_same_envelope_control` | 1 | red (same reason: r9 is not rebased on 0.8.1) | green |
| M25 `test_replacement_between_reads_does_not_let_merged_017_through_as_15` | 1 | red (`'15'`, two `Path.read_text` accesses) | green (one access) |
| M25 control `test_no_replacement_merged_017_is_refused_control` | 1 | green | green |

Red on r9: **86** (`R9_RED`), every failure an `AssertionError`.

- Frozen suite `0f8b8586` (markers on), r9 `48d2cb64`: round-10 file
  `5 passed, 86 xfailed` (3.14 and 3.11, twice each).
- Same frozen suite on r10 `c163c2df`: round-10 file `86 failed, 5 passed`
  (every failure `[XPASS(strict)]`).
- Final suite (no markers), whole directory (537 nodes) on r10 `c163c2df`:
  see the r10 acceptance report for the counts (3.14 and 3.11, twice each).

### How the round-10 file observes

- Worst cases run in a child under a watchdog: `ps` RSS poll (kill past
  1 GiB), 30 s wall clock, `RLIMIT_FSIZE` 64 MiB on stdout; peak RSS from
  `wait4`.  The limits are deliberately generous (audit #9 measured 12 GB
  RSS / 4 GB output on r9); the measured numbers are in the report.
- The M25 race is built black box by interposing on `os.open`, `open`,
  `Path.read_text/read_bytes/open` for `vault.yaml`: the first top-level
  access runs as is; before any later one the file is replaced by a version
  without money keys.  Nothing of the product is patched.

### What the round-10 file deliberately does not cover

- The exact byte-cap boundary (8 MiB): asserted with a margin (6 MiB reads,
  9 MiB refused) because the rulings do not say whether the anchored
  original counts.
- Non-MCP stderr content of `budget configure --dry-run` (a traceback,
  documented as a known issue).
- A real concurrent editor for M25 (timing-dependent); the interposed swap
  is the deterministic stand-in.

## round 9 — `test_conv_truncation_r9.py` (182 nodes)

Rulings 「依据复审 #8（Claude B，FAIL 82d2cd43）与验收 r8（Claude A，PASS 套件
33fe32fa）—— 2026-12-08」: I14, I15, 上限口径 (M20), 口径 (explicit tags).
Golden values for the closed state and I15 come from v0.8.1 `c2dfd5b3`
(`golden_r9_v081.py`, written by `capture_golden_r9.py`; captured twice,
identical).  The existing default-request-body golden
(`golden_default_bodies.py`, captured on `f834ba61`) also passes unchanged
on `c2dfd5b3`.

| Group | Nodes | r8 `82d2cd43` | r9 `48d2cb64` |
| --- | ---: | --- | --- |
| I14 `test_money_in_a_brought_in_mapping_is_bad_option[{route}-{key}-{kind}]`, 9 routes × 3 money keys × 5 kinds | 108 | 72 red: routes `options-alias`, `conversations-alias`, `conversations-merge`, `conversations-tagged-merge`, `root-merge`, `root-tagged-merge` × kinds `int`, `quoted-str`, `hex-0x10`, `octal-017` (requests sent).  36 green: routes `options-merge`, `options-tagged-merge`, `options-merge-list` (the key itself is in the merge source: r8's I13) and kind `float` on every route (refused by the service since I11) | 108 green |
| I14 controls `test_merge_that_supplies_no_money_does_not_taint_direct_money_control[direct\|options-merge-supplies-only-non-money\|conversations-merge-supplies-only-backend\|root-merge-supplies-only-non-conversation-keys]` | 4 | green | green |
| Tags `test_explicit_tag_on_money_is_bad_option[{float,int,str,verbatim-float}-{key}]` | 12 | 12 red (sent) | 12 green |
| Tag control `test_explicit_tag_on_a_non_money_option_is_sent_control` | 1 | green | green |
| I15 `test_read_config_keeps_brought_in_money_like_v081[merge-defaults\|shared-anchor\|options-alias\|root-merge]` | 4 | 2 red (`merge-defaults`, `shared-anchor`: `bad-float`); `options-alias`, `root-merge` green (r8 missed those routes, I14) | 4 green |
| I15 `test_write_back_keeps_original_prices_like_v081[{input}-{privacy,budget,vault-id}]` | 12 | 9 red (`merge-defaults`, `shared-anchor`: `bad-float` written; `root-merge`: written bytes equal, but the re-read options are `bad-float` -- v0.8.1's dump aliases the shared `conversations` mapping); `options-alias-*` green | 12 green |
| I15 `test_configure_refuses_to_write_the_sentinel`, `test_sentinel_already_on_disk_is_not_written_back[privacy\|budget\|vault-id]` | 4 | 4 red (written / exit 0) | 4 green |
| Cap `test_validator_a_293_byte_4x10_sample_reads`, `test_auditor_b_1000_entry_merge_sample_reads`, `test_large_plain_config_reads_with_or_without_one_alias[one-alias]` | 3 | 3 red (`IntegrityError: bad_option`) | 3 green |
| Cap `test_large_plain_config_reads_with_or_without_one_alias[no-alias]` | 1 | green (regression guard) | green |
| Cap message `test_alias_expansion_over_the_cap_names_the_reason` | 1 | red (message only `bad_option`) | green |
| Depth `test_nesting_over_64_in_a_file_with_aliases_is_too_deep` | 1 | red (read) | green |
| Depth controls `test_nesting_below_the_cap_or_without_alias_reads_control[alias-chain-40\|nested-40-with-alias\|plain-100]` | 3 | green | green |
| Closed state `test_init_vault_yaml_and_read_config_are_v081_bytes` | 1 | green | green |

Red on r8: **104** (`R8_RED`), every failure an `AssertionError`
(preconditions raise `PreconditionError`).

- Frozen suite `33a76ecf` (markers on), r8 `82d2cd43`: round-9 file
  `78 passed, 104 xfailed`; whole directory `342 passed, 104 xfailed`
  (3.14 and 3.11).
- Same frozen suite on r9 `48d2cb64`: round-9 file `104 failed, 78 passed`
  (every failure `[XPASS(strict)]`).
- Final suite (no markers), whole directory (446 nodes): r8 `82d2cd43`
  `104 failed, 342 passed`; r9 `48d2cb64` `446 passed` (3.14 and 3.11, twice
  each).

### What the round-9 file deliberately does not cover

- The numeric node cap 10,000 named by the rulings: it cannot hold together
  with "A's 293-byte 4×10 and B's 1000-entry merge samples must read" (both
  expand far more than 10,000 nodes), so only the two samples, "no-alias
  configs of any size read", the cap message and the 7-level refusal are
  asserted.  `48d2cb64` uses 1,000,000 (developer report §2).
- Which depth the 64-level cap measures for structures built by a chain of
  anchors (each a list holding an alias of the previous one): on `48d2cb64`
  a chain of 100–1000 anchors (expanded depth 101–1001) reads; only nesting
  written around an alias in a file with aliases is asserted.
- A money value carrying an anchor that nothing references (rulings 4 can be
  read either way).
- CHANGELOG wording.

## round 8 — `test_conv_truncation_r8.py` (65 nodes) and the round-7 edits

Rulings 「依据复审 #7（Claude，2026-12-08，FAIL fe4e3b1f）与验收 r7」: I13,
M18, M19, 验收口径 (2)–(4).

| Group | Nodes | r7 `fe4e3b1f` | r8 `82d2cd43` |
| --- | --- | --- | --- |
| I13 grid `test_money_brought_in_by_merge_or_alias_is_bad_option_for_every_type[{merge,alias,shared-anchor}-{key}-{int,float,quoted-str,tagged-float}]` | 36 | 18 red (all `int` and `quoted-str`: 2 requests sent); 18 green (`float`, `tagged-float`: already refused by I11) | 36 green |
| I13 YAML 1.1 ints `test_yaml11_integer_brought_in_is_bad_option[{octal-017,hex-0x10,sexagesimal-1:30}-{merge,alias,shared-anchor}]` | 9 | 9 red (sent as 15 / 16 / 90) | 9 green |
| I13 direct controls `test_money_written_directly_is_sent_control` (9), `test_direct_octal_looking_price_is_its_decimal_text_control` (2), `test_direct_non_decimal_integer_is_bad_option_control` (2) | 13 | green | green |
| 验收口径 (3) `test_limit_equal_to_an_over_precision_reservation_is_refused` | 1 | green (ceiling since r7; documenting case) | green |
| M18 `test_alias_fanout_is_capped_bad_option_under_a_second[audit7-470-bytes-7-levels\|9-levels]` | 2 | 2 red (child still running after 30 s) | 2 green |
| M18 control `test_small_alias_reuse_still_reads_control` | 1 | green | green |
| M19 `test_deep_nesting_without_anchor_says_too_deeply_nested[seq-3000\|map-3000\|seq-3000-in-options]` | 3 | 3 red (message `...recursive YAML anchor`) | 3 green |
| r7 file: `test_money_merged_in_as_text_or_int_is_bad_option[in-quoted-string-merged\|out-int-merged\|limit-quoted-string-merged]` | 3 | 3 red (sent) | 3 green |
| r7 file: M16 `test_recursive_anchor_is_a_controlled_error[*]` (now mandatory) and `alias-limit-1e-22-below` (now only `bad_option`) | 5 | green | green |

Whole directory (264 nodes, no marker, no `--runxfail` needed):

- r7 `fe4e3b1f`, 3.14: `35 failed, 229 passed` (the 35 red nodes above).
- r8 `82d2cd43`, 3.14 and 3.11, twice each: `264 passed`.

### What the round-8 file deliberately does not cover

- A direct `!!float 0.28` on a money key (not brought in): ruling 验收口径
  (1) can be read either way; `82d2cd43` (and `fe4e3b1f`) read it as the
  text `0.28`.
- The exact alias-expansion cap: only "the 470-byte / 9-level samples are
  refused in < 1 s" and "a 2-level fan-out (1000 leaves) plus a 3-fold reuse still reads" are asserted.
- CHANGELOG wording.

## baseline `3104152c` — round-7 file `test_conv_truncation_r7.py` (historical, markers removed in round 8)

`12 passed, 26 xfailed` (38 nodes, exit 0).  With `--runxfail`: `26 failed,
12 passed`, every failure an `AssertionError` (preconditions raise
`PreconditionError`).

Strict xfail on the baseline (26):

- I11 (7): `test_money_merged_in_as_a_float_is_bad_option[A-in-over-1000-merged|D-limit-1e-22-below-merged|in-0.28-merged|out-0.42-merged|limit-10.5-merged|out-over-1000-nested-merge|limit-merge-list-via-anchor]`
  (the merged float is accepted: A and the in-range ones send 2 requests, D
  and the merge-list limit send 1).
- I12 (7): `test_tiny_positive_price_under_a_zero_cost_limit_sends_nothing[in-1e-1001000-plain|in-1e-1001000-quoted|in-1e-1002000-plain|in-1e-1002000-quoted|in-1e-1001000-yaml-str|out-1e-1002000-plain]`
  (the reservation underflows to 0, both requests sent under a zero limit);
  `test_reservation_beyond_the_precision_rounds_up_at_the_gate[price-1e-1001-above-1]`
  (1002-digit price rounded half-even to the limit, first request sent).
- M15 (4): `test_empty_vault_yaml_is_an_integrity_error[empty|comment-only|blank-and-comments]`
  (`AttributeError: 'NoneType' object has no attribute 'tag'`);
  `test_empty_vault_yaml_cli_status_reports_cleanly` (traceback on stderr).
- M16 (4): `test_recursive_anchor_is_a_controlled_error[sequence-elsewhere|mapping-elsewhere|in-options|on-a-money-key]`
  (`RecursionError`).
- M17 (4): `test_key_sharing_an_anchor_with_a_money_key_keeps_its_type[anchor-on-money-alias-elsewhere|anchor-elsewhere-alias-on-money|sibling-in-options|int-anchor-on-money-alias-elsewhere]`
  (the shared scalar turns `str`).

Passing on the baseline (12, never marked): the I11 controls
`test_money_merged_in_as_text_or_int_is_accepted_control[in-quoted-string-merged|out-int-merged|limit-quoted-string-merged]`,
`test_money_brought_in_by_an_alias_never_sends[alias-in-over-1000|explicit-float-tag-over-1000|alias-limit-1e-22-below]`
(written so both readings of 「锚点带入」 agree: refused as a float or kept as
out-of-range / over-limit text), the I12 controls
`test_tiny_positive_price_under_a_positive_limit_is_sent_control` and
`test_reservation_beyond_the_precision_rounds_up_at_the_gate[exact-1-with-1001-zeros-control|int-1-control]`,
`test_empty_document_marker_is_an_integrity_error_control`, and the M17
merge cases `[merge-source-shared-elsewhere|merged-non-money-key]`.

## delivered tip `fe4e3b1f` — round-7 file and whole directory

- Round-7 file with `--runxfail`: `38 passed`.  Without: `12 passed, 26
  failed` -- all 26 `XPASS(strict)` (the markers are to be removed).
- Whole directory with `--runxfail`: `199 passed`.  Without: `152 passed, 47
  failed`, the 47 being `XPASS(strict)` = 21 round-6 + 26 round-7 markers.
- Whole directory on `3104152c`: with `--runxfail` `26 failed, 173 passed`;
  without, `152 passed, 26 xfailed, 21 failed` (the 21 round-6 XPASS(strict)).

### What the round-7 file deliberately does not cover

- A direct alias of an in-range float into a money key (e.g. `x: &p 0.28`,
  `price_in_per_mtok: *p`): the ruling's 「锚点带入」 may mean "refuse as a
  float" or the alias may keep the anchored scalar's text; only cases where
  both readings give zero requests are asserted.
- An explicit `!!float` tag on an in-range value directly in options (same
  ambiguity).
- The direction of display rounding in `usage()` under `ROUND_CEILING`, and
  equality beyond 1000 significant digits (a limit spelled exactly equal to a
  reservation that needs more than the context precision is refused under
  ceiling rounding -- a ruling consequence, not tested).
- The CHANGELOG wording for octal / `0x` / sexagesimal spellings.

## baseline `c6205456` — round-6 file `test_conv_truncation_r6.py`

`26 passed, 21 xfailed` (47 nodes, exit 0), the same on 3.14 and 3.11.  With
`--runxfail`: `21 failed, 26 passed`, every failure an `AssertionError` (test
preconditions raise `PreconditionError`, not `AssertionError`, so a broken
premise can never pass as an expected failure).

Strict xfail on the baseline (21):

- I9, plain YAML spelling only (11):
  `test_yaml_price_out_of_range_by_its_digits_is_bad_option[{in,out}-over-1000-by-1e-14-plain|in-negative-1e-400-plain|out-negative-400-places-plain]`
  (4: the float reads `1000.0` / `-0.0`, the backend is ready);
  `test_yaml_positive_price_under_a_zero_cost_limit_is_refused_before_sending[exponent-plain|400-places-plain]`
  (2: price reads `0.0`, both requests sent under a zero limit);
  `test_yaml_cost_limit_and_price_are_compared_at_their_full_precision[limit-1e-22-below-plain|price-1e-20-above-plain|int-price-limit-1e-22-below-plain]`
  (3: the float rounds to the equal pair, the first request is sent);
  `test_yaml_negative_cost_limit_never_sends[exponent-plain|400-places-plain]`
  (2: the limit reads `-0.0`, both requests sent).
- I10 (7): `test_settlement_under_a_caller_inexact_trap_updates_tokens_and_cost_together[factory|vault]`
  (the settlement raises `Inexact` after the HTTP 200: `errors={'Inexact': 1}`,
  the job not done — the audit's half-update);
  `test_cost_arithmetic_ignores_a_low_caller_precision[prec6-default-traps]`
  (ledger `12.3457` instead of `12.345679`) and `[prec6-inexact-rounded-traps]`
  (`Inexact` at the gate); `test_cost_gate_ignores_a_low_caller_precision`
  (the 13-digit reservation rounds to 6 digits and is let through);
  `test_usage_display_under_a_low_caller_precision[prec6-default-traps|prec6-inexact-rounded-traps]`
  (`usage()` raises `InvalidOperation`).
- `-0` (3): `test_minus_zero_literal_is_trusted_as_zero[prompt-minus-0|completion-minus-0|both-minus-0]`
  (charged the reservation: `tokens_in 296`, `tokens_out 1029`).

Passing on the baseline (26, never marked): every `-quoted` I9 node (11), the
zero-limit / zero-price controls (6), the equal / integer-spelling cost nodes
(`equal`, `int-price-equal`, `21-place-price-equal`, plain and quoted — 6),
`test_cost_gate_equal_under_a_low_caller_precision_control`,
`test_settlement_without_a_hostile_context_control` and the `-0` control
`plain-0-control`.

### How the round-6 file observes

- I9 writes `vault.yaml` as raw text (the literal plain or single-quoted) and
  lets `open_worker(vault, backend=None)` build the adapter from the file on
  disk.  A precondition reads the file back with `yaml.safe_load` and checks
  that every plain discriminating literal is a lossy `float` there (and the
  quoted one the exact text).  With `price_in_per_mtok: 0` the first
  reservation is `1024 * out / 1e6` exactly, so no input estimate is needed.
- I10 sets the caller's decimal context in the test thread *and* in
  `decimal.DefaultContext` (for any thread the worker starts), runs the
  worker with an adapter built by the public `factory`, and reads the
  documented `usage()` (`tokens_in`, `tokens_out`, `cost_usd` to 6 places)
  after restoring the context.  The settlement case is chosen so the
  reservation is exact in 28 digits and the settlement is not (checked);
  the low-precision case so a 6-digit ledger differs at 6 places
  (`12.3457` vs `12.345679`, checked).
- `-0` reads the ledger the same way: the exact reported counts summed, not
  `E + M`.

### Mutation check (2026-12-07, Claude acceptance r6)

A private reference patch on `c6205456` (scratch worktree, never committed,
not the delivery) — YAML floats keep their lexical text, money arithmetic in
an own `Context(prec=2000)`, atomic settlement, display in the own context,
`-0` trusted — passes all 47 nodes with `--runxfail`.  Switching each part
back one at a time fails exactly:

| mutation | nodes failing |
| --- | --- |
| YAML float path (`Decimal(str(float))`) | the 11 I9 `-plain` xfail nodes |
| money arithmetic in the caller's context | settlement ×2, arithmetic ×2, gate ×1 |
| settlement non-atomic, cost in caller's context | settlement ×2, arithmetic ×2 |
| display in the caller's context | display ×2 |
| `-0` untrusted | the 3 `-0` nodes |
| gate `>=` instead of `>` (equal refused) | the 13 equal / zero-limit controls |

### What the round-6 file deliberately does not cover

- An exception injected *inside* a settlement (other than the caller's
  decimal traps): black box there is no seam to inject one; atomicity is
  observed only through the trap case.
- The CLI process (`memfw conversations worker`): the worker is opened in
  process from the vault file, the same YAML path.
- Spellings that PyYAML does not read as floats (`1e-400` without a dot is a
  string; a quoted value is a string): their behaviour is the quoted
  reference column.

## baseline `69ab1ef0` — round-5 file `test_conv_truncation_r5.py`

`28 failed, 23 passed` (51 nodes, exit 1), the same on 3.14 and 3.11; every
failure is an `AssertionError`.  While the change was undelivered the 28
nodes carried `xfail(strict=True, raises=AssertionError, reason="fixed by
conv-trunc r5")` (baseline `23 passed, 28 xfailed`, exit 0); on the delivery
tip all 28 were `[XPASS(strict)]` (`28 failed, 23 passed`) and the markers
were removed, so the committed file runs plain.

Failing on the baseline:

- I8, all 17 nodes of `test_parsing_a_reply_never_calls_the_host_digit_limit_setter[*]`
  (4), `test_untrusted_literals_are_charged_the_reservation_without_touching_the_host[*]`
  (8), `test_undecodable_body_is_charged_the_reservation_without_touching_the_host[*]`
  (2) and `test_counts_in_range_are_trusted_and_charged_as_reported[*]` (3):
  the baseline calls `sys.set_int_max_str_digits(0)` and then restores the
  host value (`[(0,), (640,)]`) on every reply it decodes.  Its ledger and
  storage behaviour on these inputs already matches (the behaviour asserts
  run first and pass; only the host check fails).
- M13 `test_cost_equal_to_the_limit_is_sent_in_exact_decimal[equal|equal-every-float-order]`:
  the float gate refuses the third request when the cost equals the limit.
- M14 `test_out_of_range_price_is_bad_option_at_load[float-over-1000|int-1001|int-10e306|float-1e306 × in|out]`
  (8): those prices load (requests sent), and `10**306` pushes an
  `OverflowError` into the job.
- M12 `test_release_gate_exits_non_zero_without_uv`: the gate skips
  (`1 skipped`, exit 0) when `uv` is missing.

Passing on the baseline (23, never marked): the spy positive control, the M13
neighbours `[one-unit-below|one-unit-above]`, M14 `int-10e309`, negative
(`-1`, `-0.01`) and non-finite (`nan`, `inf`, `-inf`) prices on both fields
(already `bad_option` at `69ab1ef0`), and the eight 0/1000 boundary nodes.

## delivered tip `c6205456` — round-5 file

`51 passed` (exit 0) on 3.14 and 3.11.

### How the round-5 file observes

- I8 setter spy: the host limit is set to 640 (legal minimum);
  `sys.set_int_max_str_digits` is replaced by a recorder *and* a profile
  hook (`threading.setprofile_all_threads` on 3.12+, `sys.setprofile` +
  `threading.setprofile` on 3.11) records any `c_call` to the real digit-limit
  setter or the real `sys.setrecursionlimit`, so an alias bound at import time
  is caught too (positive control: `test_setter_spy_records_direct_and_aliased_calls`).
  After each pass: no call, limit still 640, recursion limit unchanged.
- Literal trust uses the round-4 probes (`p1 + p2 - S` bracket for one
  session, `2*p1 ± WIGGLE` for undecodable bodies).  Untrusted forms: >16
  digits on either side (17, 700 > host limit, 4301), `-1`, `7777.0`,
  `7.777e3`, full-width digits in a string.  Trusted: `0/0` (charged 0, sent
  under the budget an untrusted reply stops at), a 16-digit count and
  `2**53-1` (charged as reported; the stop is `backend_budget` or the worker's
  own `max_tokens` input gate, which counts the reported tokens; the summary
  row stores the count).
- M13: two sessions of one short user turn each, padded until the token-gate
  probe gives a chunk `E` of exactly 266 (M11: refuse only when greater, so
  the threshold is `2*S + E + M`).  Wire order observed: chunk A, session
  summary A, chunk B.  Usage 17/19 twice, then the reservation of chunk B:
  decimal sum `0.00053004`.  A second equal case (usage 2/31, `0.00053172`)
  is above the limit in five common float evaluation orders (self-checked).
- M14: three passes per value; `unavailable:bad_option`, no request, the job
  never spends an attempt nor becomes `failed`.
- M12: `python -m pytest release_gates/test_conv_trunc_r3_i5_upgrade.py` in a
  child with `PATH=/usr/bin:/bin` (no `uv`), empty HOME; the control collects
  the gate (1 node); the run must exit non-zero, not report a pass, and name
  `uv`.  The gate file itself is not read.

### What the round-5 file deliberately does not cover

- Non-ASCII digits cannot reach a parse callback through standard JSON
  decoding (JSON numbers are ASCII only): as a bare token the body is
  undecodable (decode-failure path), inside a string it is a string.  Both are
  asserted; a parse callback seeing non-ASCII digits is not observable.
- The trusted-count stop may come from the worker's own `max_tokens` gate
  rather than the adapter ledger; the spec names no place that separates them.
- The M12 positive half (the gate really passes with prepared inputs) is not
  run: it needs the uv cache and a build, which this offline suite avoids.
- The M11 runbook text and `usage()` display rounding are not asserted.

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
`10 passed, 12 xpassed`, round-1 `8 passed` with `--runxfail`.  On the
round-5 delivery tip `c6205456` (markers removed): round-4 `21 passed`,
round-3 `12 passed`, round-2 `22 passed`, round-1 `8 passed`, all plain, on
3.14 and 3.11.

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

Plain since round 5: `7 failed, 15 passed` (22 nodes, exit 1) -- the 7
formerly xfailed nodes fail, the 5 formerly xpassed ones pass.  Historical
breakdown with the `xfail(strict=False)` markers:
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

Plain since round 5: `22 passed` (also on `c6205456`).  Historical, with
markers: `10 passed, 0 xfailed, 12 xpassed` (22 nodes, exit 0)

- No xfailed and no failed node may remain.
- Every xfail-marked node must xpass: `upper-bound`,
  `out-of-range[393217|0|4000.5|str-4000]`, `truncated-null-length`,
  `non-finite[in-nan|in+inf|in-inf|out-nan|out+inf|out-inf]`.

## delivered tip `6e841d2c` — round-1 file `test_conv_truncation.py`

Plain since round 5: `8 passed` (8 nodes, exit 0; also on `c6205456`).  On
`f834ba61` the plain file is `4 failed, 4 passed` (the 4 formerly
strict-xfail nodes fail).  Historically the `xfail(strict=True)` nodes were
run with `--runxfail` on the delivery tip (the rev38–rev44 convention).

## Verification commands

```
MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r7.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 3104152c -rxX --tb=line   # 12 passed, 26 xfailed

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r7.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 3104152c -rxX --tb=line --runxfail   # 26 failed, 12 passed, exit 1

MEMFW_VENV=$PWD/.venv tests/acceptance/conv_truncation/run_at_ref.sh fe4e3b1f -rxX --tb=line --runxfail   # 199 passed (whole directory)

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r6.py \
  tests/acceptance/conv_truncation/run_at_ref.sh c6205456 -rxX --tb=line   # 26 passed, 21 xfailed

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r6.py \
  tests/acceptance/conv_truncation/run_at_ref.sh c6205456 -rxX --tb=line --runxfail   # 21 failed, 26 passed, exit 1

MEMFW_VENV=$PWD/.venv tests/acceptance/conv_truncation/run_at_ref.sh c6205456 -rxX --tb=line   # 140 passed, 21 xfailed (whole directory)

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r5.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 69ab1ef0 -rxX --tb=line   # 28 failed, 23 passed, exit 1

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r5.py \
  tests/acceptance/conv_truncation/run_at_ref.sh c6205456 -rxX --tb=line   # 51 passed

MEMFW_VENV=$PWD/.venv tests/acceptance/conv_truncation/run_at_ref.sh c6205456 -rxX --tb=line   # 114 passed (whole directory before round 6)

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r4.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 6e841d2c -rxX --tb=line   # 8 failed, 13 passed, exit 1

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r4.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 69ab1ef0 -rxX --tb=line   # 21 passed

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r3.py \
  tests/acceptance/conv_truncation/run_at_ref.sh fe5ac70a -rxX --tb=line   # 9 failed, 3 passed, exit 1

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r3.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 6e841d2c -rxX --tb=line   # 12 passed, exit 0

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r2.py \
  tests/acceptance/conv_truncation/run_at_ref.sh f834ba61 -rxX --tb=line   # 7 failed, 15 passed (plain since r5)

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation_r2.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 6e841d2c -rxX --tb=line   # 22 passed (plain since r5)

MEMFW_VENV=$PWD/.venv MEMFW_SUITE_TARGET=tests/acceptance/conv_truncation/test_conv_truncation.py \
  tests/acceptance/conv_truncation/run_at_ref.sh 6e841d2c -rxX --tb=line   # 8 passed (plain since r5)
```

(also run with `MEMFW_VENV=$PWD/.venv311`; both interpreters must agree.)
