# related_staleness — acceptance suite for fix-related-projection-staleness

Independent, black-box acceptance tests for the OpenSpec change
`fix-related-projection-staleness` (card `agy-g6f`, memfw 0.8.3-a, the G6
follow-up): on the judged path of `memory-related` the neighbour `title` and
`path` come from the vault, the derived database is read read-only, evidence is
ordered deterministically, the three entries map failures to one
`related_unavailable`, non-finite numbers fail closed, the neighbour read is
bounded, and the new switch `privacy.related_from_vault` rolls all of it back.

Written from the draft `proposal.md`, `specs/privacy/spec.md` and `tasks.md`
(9 Requirements, 24 Scenarios) and the card's acceptance sections, with the
card's QUESTION 1–4 taken as ruled on 2026-12-15 (the recommended answers).
No product implementation was read.  The suite drives only:

* the `memfw` CLI (`init`, `add`, `update`, `memory-related-build`,
  `memory-related`);
* the `memfw-mcp` stdio server, native and `--fleet-compat`, via `tools/call`;
* `vault.yaml` and environment variables;
* the derived database file: hashed and listed everywhere, rewritten only in
  the derived-database-exception fixtures (`_tamper.py`).

## Running it

    MEMFW_VENV=<venv> tests/acceptance/run_at_ref.sh related_staleness <ref> -p no:xdist -rfE

with `<venv>` a Python 3.14 or 3.11 virtualenv that has the memfw dependencies
(including `sqlite-vec` for the semantic fixture).  The suite needs the git
repository around it: the reference releases `v0.8.1` and `v0.8.2` are unpacked
from it (see below).  `MEMFW_GIT_DIR` overrides the repository,
`MEMFW_BIN`/`MEMFW_MCP_BIN` the console scripts under test.

Run it with a clean environment: HOME/XDG/TMPDIR pointing at a scratch
directory, every `MEMFW_*` and `*_PROXY` variable unset.  Each subprocess gets
its own HOME under pytest's temporary directory anyway.  One full run takes
four to six minutes.

## How the suite works

**Three entries.**  "CLI" is `memfw memory-related` with
`MEMFW_MCP_CLEARANCE=public,shared` run inside the vault; "native" and "fleet"
are `memory_related` over `memfw-mcp --root <vault>` without/with
`--fleet-compat` under the same clearance.  Every MCP session checks
`tools/list` first (the Fleet-only tool `memory_explore` must be listed exactly
when `--fleet-compat` is given).

**Scenes.**  A fixture is built once per session (vault through the public
CLI, derived database through `memory-related-build`) and frozen; every use
restores the frozen bytes at the same absolute path first (`Scene.reset`).  So
a reference run and a run under test read identical bytes, and what one writes
(an `ALTER TABLE`, a side file) never reaches the other.

**Reference releases are recorded live.**  "The same command on v0.8.1 /
v0.8.2" is answered by running that release: `git archive` of the tag's commit
(pinned: `v0.8.1` = `c2dfd5b3`, `v0.8.2` = `4438e615`; a moved tag fails the
fixture), console scripts generated from that release's own
`[project.scripts]`, the same interpreter, environment and fixture bytes.  A
sanity check makes sure the reference imports memfw from the unpacked tree,
never from the tree under test.  This is how the card's T2 goldens are taken:
recorded in the session from the tagged commits instead of checked-in files,
because the fixture bytes carry timestamps (the derived `hash` column), the
database sha256 after a run has to be compared against the reference's own
sha256 after the same run, and the 2,000-neighbour scenario needs a live
v0.8.2 for its timing anyway.

**Comparison.**  CLI: exit code, stdout bytes, stderr bytes.  MCP: the raw
`tools/call` response line with the request id masked.  Where the spec asks for
"运行后的 sha256 与 v0.8.2 相同", the database sha256 and its side files after
the run are compared too.  Rendered tracebacks are normalised as G6 audit M-9
describes, extended to every frame (see spec gaps): install prefix → `<ROOT>`,
`file.py:NNN in` and the source-gutter numbers → `<N>`, box padding before the
right border dropped.  Subprocesses run with `COLUMNS=400` so no traceback line
wraps whatever the install path length, and without any variable that makes
typer/rich render for a terminal (`_support.RENDERING_VARS`, taken from what
typer 0.27.3/0.29.3 and rich 15.0.0 actually read; `GITHUB_ACTIONS` is one of
them: on the 0.8.3 release PR's CI it styled the R8 tracebacks with ANSI codes,
and the normalisation no longer lined the two installs up).  The byte
comparison stays on the raw bytes; substring checks on stderr (`Traceback`,
paths, `config_error`, `related_unavailable`) strip ANSI escape sequences
first, so a style code inside a word cannot hide it from the check.

**Derived-database exceptions** (`_tamper.py`, QUESTION 4 ruled): BLOB title,
out-of-order evidence rows, evidence `[1,2]`, evidence `{"weight": NaN}`, score
`9e999`, `DROP TABLE related_edges`, the semantic evidence `model`, and the old
schema (dropping `tenant`/`scope`).  Column dependencies: `related_items.id,
title, tenant, scope`; `related_edges.src_id, dst_id, method, score,
evidence` (other key columns are copied verbatim when an edge row is cloned).
The locked database is a second process holding `BEGIN EXCLUSIVE`.

**Semantic fixture** (ruling Q1): `memory-related-build --embedding-url`
against a loopback OpenAI-shaped `/v1/embeddings` stand-in (`_embedder.py`,
127.0.0.1 only, fixed vectors chosen by marker words) with
`MEMFW_CATALOG_EMBEDDER_RELATED=1`; reads use `MEMFW_EMBEDDING_MODEL/DIMENSION`
of the build so the fingerprints match, then one edge's `model` is replaced.

**Synthetic data only.**  Titles 合成标题甲/乙/丙, the renamed title 合成标题丁
(QUESTION 3 ruled: 「合成标题乙二」 contains the old title, so the spec's
"输出中不出现「合成标题乙」" could never hold), the other vault's 他库私有标题.

## Scenario → test

| Requirement | Scenario | Test (parametrised over cli/native/fleet where the scenario names the three entries) |
|---|---|---|
| 判定路径的标题与路径取自 vault | 改标题未重建 | `test_r1_s1_renamed_title_without_rebuild` |
| | 跨 vault 派生库不带出对方标题 | `test_r1_s2_cross_vault_database_hides_other_title` |
| | 派生行 title 列为 BLOB 仍失败关闭 | `test_r1_s3_blob_title_still_fails_closed` |
| 判定路径只读读取派生库 | 读旧 schema 派生库不改文件 | `test_r2_s1_old_schema_database_is_not_written` |
| | 只读权限的旧 schema 派生库 | `test_r2_s2_read_only_old_schema_database` |
| | 派生库不是 SQLite | `test_r2_s3_not_sqlite_fails_closed_and_is_kept` |
| evidence 确定性排序 | 乱序写入的 evidence | `test_r3_s1_out_of_order_evidence_is_sorted` |
| | evidence 不是 JSON 对象 | `test_r3_s2_evidence_not_an_object_fails_closed` |
| 三个入口统一错误映射 | 派生库被锁 | `test_r4_s1_locked_database` |
| | 派生库缺 related_edges 表 | `test_r4_s2_missing_edges_table` |
| | 健康派生库三个入口结论一致 | `test_r4_s3_healthy_database_three_entries_agree` |
| | (clause) 派生库不存在与 v0.8.2 相同 | `test_r4_extra_missing_database_same_as_v082` |
| 非有限数值按畸形行处理 | evidence 含 NaN | `test_r5_s1_nan_in_evidence` |
| | score 为 Infinity | `test_r5_s2_infinite_score` |
| | 有限数值照常输出 | `test_r5_s3_finite_values_print_strict_json` (+ `test_r5_extra_mcp_success_is_strict_json`) |
| 判定路径邻居读取有上限 | 2,000 个邻居 (`load_sensitive`) | `test_r6_s1_two_thousand_neighbours` |
| | 高分邻居被扣时继续往下读 | `test_r6_s2_withheld_best_neighbours_are_skipped` |
| | 被扣主体与不存在 id 同形 | `test_r6_s3_withheld_subject_and_unknown_id_look_alike` |
| 回滚开关 privacy.related_from_vault | 关闭与 v0.8.2 一致 | `test_r7_s1_switch_off_equals_v082` (stale / stale+old schema / stale+out-of-order) |
| | 开关值不是布尔 | `test_r7_s2_non_boolean_switch_is_config_error` (`"false"`, `0`) |
| | 未判定路径不读开关 | `test_r7_s3_undecided_path_does_not_read_switch` |
| | (clause) true/缺键/{}/非映射按开 | `test_r7_extra_switch_on_spellings` |
| | (card) 关闭态：新鲜/损坏/被锁库 | `test_r7_closed_state_samples_equal_v082` |
| 未判定路径与 0.8.1 逐字节一致 | 没设 clearance 的正常输出不变 | `test_r8_s1_plain_output_unchanged` |
| | 没设 clearance 时派生库损坏仍按 0.8.1 失败 | `test_r8_s2_damaged_database_fails_as_on_v081` |
| | (card) 未设/空串/空白/related_clearance:false × 6 个派生库 | `test_r8_closed_state_samples_equal_v081` |
| 新鲜派生库下默认态不变 | 新鲜派生库金样 | `test_r9_s1_fresh_database_golden` (4 subjects × limit 1/10/50) |
| | 差异只限于过期标题 | `test_r9_s2_stale_title_is_the_only_difference` |
| ruling Q1 | 语义指纹不符仍整次失败 | `test_ruling_q1_fingerprint_mismatch_beyond_limit_fails_whole_query` (m-far visible / m-priv withheld) + control `test_ruling_q1_semantic_rows_match_control` |
| ruling Q2 | MCP 50 行窗口不变 | `test_ruling_q2_mcp_fifty_row_window_unchanged` |

## Expected outcome on the baseline v0.8.2

115 tests.  On `v0.8.2` 42 fail by assertion (new behaviour) and 73 pass
(regression guards and closed-state comparisons); the same 42 on 3.14 and
3.11.  Red on v0.8.2: r1 s1 (×3), r1 s2, r1 s3 native/fleet, r2 s1 (×3), r2 s2,
r2 s3 native/fleet, r3 s1 (×3), r3 s2 native/fleet, r4 s1 native/fleet, r4 s2
native/fleet, r5 s1 (×3), r5 s2 (×3), r6 s1, r7 s2 (×6), r7 on-spellings (×5),
r9 s2 (×3).  The CLI half of r1 s3, r2 s3, r3 s2, r4 s1 and r4 s2 is already
green on v0.8.2 (G6 mapped the CLI to `related_unavailable`; only the MCP text
changes, proposal E3).

## Spec gaps found while writing the suite

1. **No release writes the old schema.**  `memory-related-build` of v0.2.0
   through v0.8.2 always creates `tenant`/`scope`; the old schema is made by
   dropping the two columns (a derived-database exception the spec does not
   name for 读旧 schema / 只读权限的旧 schema).
2. **M-9 normalisation is too narrow.**  Between v0.8.1 and v0.8.2 the
   `related.py` frame of the damaged-database traceback moved (661 → 670) and
   the gutter width follows the file length, so normalising only `cli.py`
   frames makes 没设 clearance 时派生库损坏 red on v0.8.2 itself.  The suite
   normalises every frame's line numbers and nothing else.
3. **"分数各不相同" cannot be built.**  Lexical scores come in steps of 0.05
   (observed: one shared word = 0.05), so 2,000 neighbours share 19 score
   tiers; the order inside a tier is the spec's `(source, id)` tie-break.
4. **The 2,000-neighbour timing depends on the fixture and the host.**  With
   bare neighbour files v0.8.2 needs ≈1.0 s against ≈0.6 s (process start
   ≈0.55 s dominates both), ratio ≈0.6.  Neighbours carry 80 tags each so a
   vault read costs what a used memory costs; then v0.8.2 needs ≈1.7–3.3 s
   against ≈0.6–1.0 s on the same host.  The spec should fix the neighbour size or compare the
   increment over a same-run control.
5. **Fleet in 开关值不是布尔 / Q2.**  The scenario/ruling names CLI + native;
   Fleet is on the judged path, so it is checked too.
