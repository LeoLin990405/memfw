# delete_cascade — acceptance suite for `fix-delete-derived-cascade`

Black-box acceptance tests for the derived-store cascade that runs after a
delete, and for the extended check scope of `memfw forget residue`.

## What this suite is

- Author: the independent acceptance author for this change (the developer is
  Claude).  Nothing here reads `src/`, `packages/` or the developer unit tests.
- Every observation comes from a real `memfw`, `memfw-mcp` or
  `memfw-adapter-bm25s` process started as a subprocess, from the JSON those
  commands print, and from the files they write.
- All data is synthetic: a temporary `HOME`, a temporary vault, fictional
  titles and bodies, ids of the shape `m-target0000001`.  No real names,
  hostnames or user paths.  No external network; the only socket is a loopback
  embedding stub this suite starts itself.
- `MEMFW_CACHE_DIR` is deliberately *removed* from the environment rather than
  pointed at a temporary path: memfw refuses a cache directory that traverses a
  symlink, and `/tmp` is a symlink on macOS.  Every other `MEMFW_*` variable
  except `MEMFW_BIN` is dropped too.

## Files

| file | what it holds |
|---|---|
| `conftest.py` | the sandbox / vault / built-vault fixtures and the binary check |
| `delete_cascade_support.py` | `Sandbox`, the CLI and stdio-MCP helpers, hashing, residue helpers, golden normalisation |
| `closed_state_capture.py` | the closed-state capture, importable and runnable |
| `closed-state-golden.json` | the capture produced on the BASELINE commit |
| `_embedding_stub.py` | a deterministic loopback embedding endpoint, run as its own process |
| `test_*.py` | the cases |

## Running

```bash
# in a tree that has a venv with memfw installed
python -m pytest tests/acceptance/delete_cascade -q

# against another commit, the way the shared runner does it
MEMFW_BIN=/path/to/venv/bin/memfw python -m pytest tests/acceptance/delete_cascade -q
```

The suite never skips: a missing binary is a hard failure, because a skipped
suite would report green while measuring nothing.

## Requirement -> scenario -> case

| Requirement | Scenario | Case | Class |
|---|---|---|---|
| 删除级联清理派生存储 | 默认路径的三个派生投影删后无残留 | `test_default_path_cascade.py::test_the_three_default_projections_have_no_residue_after_delete` | new |
| 删除级联清理派生存储 | 默认路径的三个派生投影删后无残留 | `test_default_path_cascade.py::test_the_bm25s_build_that_listed_the_target_is_removed_whole` | new |
| 删除级联清理派生存储 | 默认路径的三个派生投影删后无残留 | `test_corroboration_usage.py::test_the_two_cache_root_projections_have_no_residue_after_delete` | new |
| 删除级联清理派生存储 | 非默认路径经登记后同样清理 | `test_registered_paths.py::test_registered_non_default_paths_are_cleaned_after_delete` | new |
| 删除级联清理派生存储 | 删除前的检出正对照 | `test_default_path_cascade.py::test_residue_detects_every_store_before_any_delete` | guard |
| 删除级联清理派生存储 | 删除前的检出正对照 | `test_corroboration_usage.py::test_the_two_cache_root_projections_are_detected_before_any_delete` | guard |
| 删除级联清理派生存储 | 语义向量随条目一起删除 | `test_vectors.py::test_the_vector_of_the_deleted_item_is_removed_with_it` | new |
| 删除级联清理派生存储 | 语义向量随条目一起删除 | `test_vectors.py::test_the_whole_related_file_goes_when_sqlite_vec_cannot_be_loaded` | new |
| 删除级联清理派生存储 | 引用被删记忆的候选被标出 | `test_candidates_marking.py::test_a_candidate_referencing_the_deleted_memory_is_marked` | new |
| 删除级联清理派生存储 | 引用被删记忆的候选被标出 | `test_candidates_marking.py::test_applying_the_marked_candidate_is_still_refused` | guard |
| 删除级联清理派生存储 | forget hard 与批准的删除提案同样级联 | `test_other_entrypoints.py::test_forget_run_hard_cascades_like_delete` | new |
| 删除级联清理派生存储 | forget hard 与批准的删除提案同样级联 | `test_other_entrypoints.py::test_an_approved_deletion_proposal_cascades_like_delete` | new |
| 删除级联清理派生存储 | 一步失败不影响删除 | `test_failure_isolation.py::test_a_failing_catalog_step_does_not_block_the_delete` | new |
| 派生库路径登记 | 登记后删除能找到 vault 外的库 | `test_registered_paths.py::test_the_build_commands_register_the_paths_they_actually_wrote` | new |
| 关闭开关回到基线 | 关闭态逐字节一致 | `test_switch_off.py::test_the_closed_state_capture_is_stable_within_one_ref` | golden |
| 关闭开关回到基线 | 关闭态逐字节一致 | `test_switch_off.py::test_the_closed_state_matches_the_baseline_golden` | golden |
| residue 检查范围 | 删除后候选残留被检出 | `test_residue_scope.py::test_a_pending_candidate_is_reported_as_residue_after_the_switch_is_turned_on` | new |
| residue 检查范围 | 不带参数也查默认 catalog 与 bm25s | `test_residue_scope.py::test_the_default_catalog_and_bm25s_are_checked_without_arguments` | new |
| residue 检查范围 | handoff 与 OKF 导出残留被检出 | `test_residue_scope.py::test_handoff_and_okf_export_residue_is_detected_and_can_be_remedied` | new |
| residue 检查范围 | 会话摘要只报保留 | `test_worker_state.py::test_a_session_summary_naming_the_memory_is_only_retained` | new |
| residue 检查范围 | 会话摘要只报保留 | `test_worker_state.py::test_the_worker_state_token_matching_is_whole_token_only` | new |
| residue 检查范围 | 会话摘要只报保留 | `test_worker_state.py::test_an_unreadable_worker_state_fails_closed` | new |
| residue 检查范围 | residue 不写任何文件 | `test_residue_scope.py::test_residue_writes_no_files` | guard |
| residue 检查范围 | residue 不写任何文件 | `test_residue_scope.py::test_residue_with_the_new_parameters_writes_no_files` | new |
| residue 检查范围 | 关闭态 residue 与基线一致 | `test_residue_scope.py::test_the_new_parameters_are_refused_when_the_switch_is_off` | new |

| 删除级联清理派生存储（审计 I-1） | bm25s 构建目录不可列 | `test_unreadable_bm25s.py::test_an_unlistable_bm25s_build_directory_fails_closed` | new |
| 删除级联清理派生存储（审计 I-1） | 可读空构建目录对照 | `test_unreadable_bm25s.py::test_a_readable_empty_bm25s_build_directory_is_not_unreadable` | guard |
| residue 检查范围（审计 I-2） | 公开 ingestor 暂存的 staged JSON 候选 | `test_json_candidates.py::test_a_staged_json_candidate_from_a_public_ingestor_is_not_left_pending` | new |
| residue 检查范围（审计 I-2） | 标记不了的 staged JSON 候选 | `test_json_candidates.py::test_a_staged_json_candidate_that_cannot_be_marked_is_reported_as_residue` | new |
| residue 检查范围（审计 I-2） | 未知状态仍算待审 | `test_json_candidates.py::test_an_unknown_json_candidate_status_is_still_pending` | new |
| residue 检查范围（审计 I-2） | 已审结状态对照 | `test_json_candidates.py::test_a_settled_json_candidate_is_not_reported_as_residue` | guard |
| 删除级联清理派生存储（裁定 I-2） | JSON 顶层状态与 metadata 状态冲突 | `test_json_candidates.py::test_the_top_level_status_of_a_json_candidate_wins_over_metadata_status` | new |
| 删除级联清理派生存储（审计 I-3） | 词法重建后向量错位 | `test_vector_ownership.py::test_a_vector_built_for_the_target_does_not_survive_a_lexical_rebuild` | new |
| residue 检查范围（审计 I-3） | 向量表被 residue 计入 | `test_vector_ownership.py::test_a_vector_of_a_memory_whose_file_is_gone_is_reported_as_residue` | new |
| 删除级联清理派生存储（审计 I-4） | catalog meta 行随删除消失 | `test_catalog_meta.py::test_the_catalog_meta_row_of_the_deleted_memory_is_gone` | new |
| residue 检查范围（审计 I-4） | 留下的 meta 行被报为残留 | `test_catalog_meta.py::test_a_catalog_meta_row_left_behind_is_reported_as_residue` | new |
| 删除级联清理派生存储（审计 I-5） | 循环别名 YAML 候选 | `test_malformed_candidates.py::test_a_cyclic_alias_candidate_cannot_hang_the_delete` | new |
| residue 检查范围（审计 I-5） | 超深 JSON 候选 | `test_malformed_candidates.py::test_an_ultra_deep_json_candidate_does_not_crash_residue` | new |
| residue 检查范围（审计 I-5） | 两个畸形候选都计数 | `test_malformed_candidates.py::test_two_malformed_candidates_are_both_counted_as_unreadable` | new |

| 登记的派生库读不到时失败关闭（裁定 I-1） | 登记库所在目录不可访问 | `test_unverified_registered.py::test_an_unreachable_registered_store_directory_is_reported_as_unverified` | new |
| 登记的派生库读不到时失败关闭（裁定 I-1） | 登记库文件本身不可读 | `test_unverified_registered.py::test_an_unreadable_registered_store_file_is_reported_as_unverified` | new |
| 登记的派生库读不到时失败关闭（裁定补充 4） | 登记文件是符号链接 | `test_unverified_registered.py::test_a_symlinked_registry_file_is_reported_as_unverified` | new |
| 登记的派生库读不到时失败关闭（裁定补充 4） | 登记文件解析失败 | `test_unverified_registered.py::test_an_unparseable_registry_file_is_reported_as_unverified` | new |
| 删除级联清理派生存储（裁定 I-2） | JSON 冲突候选可被标记 | `test_candidate_status_precedence.py::test_a_conflicting_json_candidate_that_can_be_marked_is_marked` | new |
| 删除级联清理派生存储（裁定 I-2） | JSON 冲突候选标记不了 | `test_candidate_status_precedence.py::test_a_conflicting_json_candidate_that_cannot_be_marked_is_reported_as_residue` | new |
| 删除级联清理派生存储（裁定 I-2） | Markdown 冲突候选可被标记 | `test_candidate_status_precedence.py::test_a_conflicting_markdown_candidate_is_marked` | new |
| 删除级联清理派生存储（裁定 I-2） | Markdown 冲突候选标记不了 | `test_candidate_status_precedence.py::test_a_conflicting_markdown_candidate_that_cannot_be_marked_is_reported_as_residue` | new |
| 删除级联清理派生存储 | 只有 metadata.status 时仍按白名单 | `test_candidate_status_precedence.py::test_a_json_candidate_with_only_a_metadata_status_follows_the_whitelist` | guard |
| 删除级联清理派生存储 | 只有 metadata.status 时仍按白名单 | `test_candidate_status_precedence.py::test_a_markdown_candidate_with_only_a_metadata_status_follows_the_whitelist` | guard |
| 删除级联清理派生存储（裁定补充 5） | target_deleted 不含该 id | `test_target_deleted_marking.py::test_a_candidate_marked_for_another_memory_is_not_counted_as_marked` | new |
| 删除级联清理派生存储（裁定补充 5） | target_deleted 含该 id（对照） | `test_target_deleted_marking.py::test_a_candidate_marked_for_this_memory_is_counted_as_marked` | guard |
| vault key 使用规范化后的真实路径（裁定 M-3） | 不同大小写写法的 vault | `test_vault_key_case.py::test_a_bm25s_build_written_under_a_differently_cased_vault_path_is_removed` | new |
| residue 检查范围（裁定 M-2） | .tmp-* 目录列出目标 | `test_bm25s_tmp_dirs.py::test_a_leftover_tmp_directory_that_lists_the_target_is_reported` | new |
| residue 检查范围（裁定 M-2） | .tmp-* 目录没有 docs.json | `test_bm25s_tmp_dirs.py::test_a_leftover_tmp_directory_without_a_manifest_is_reported_unreadable` | new |
| residue 检查范围（裁定 M-2） | .tmp-* 目录只列出对照 | `test_bm25s_tmp_dirs.py::test_a_leftover_tmp_directory_that_lists_only_the_control_is_not_residue` | new |

Class meanings: **new** = the behaviour this change adds, so the case is
expected to be red on the baseline and green on the delivery commit (no xfail
is used); **guard** = already true on the baseline, must stay true; **golden** =
the closed-state rollback comparison, green on both.

One row of the r3 round is the exception: `test_unverified_registered.py::
test_an_unreadable_registered_store_file_is_reported_as_unverified` is red on
the baseline **and** on r3 tip `fba419b8` (measured 2026-12-08).  Both report
`error: unreadable` with no `reason` for a registered store file whose
permission is denied, where the requirement asks for `unverified` /
`permission_denied`.  It stays in the suite as the acceptance case for that
requirement.

## The audit round (I-1 to I-5)

These cases came from the audit of the first delivery round
(`planner-rulings-fix-delete-derived-cascade-audit-20261207.md`).  They
exercise only public behaviour, and each one names the audit finding it pins.

- **I-1** chmods the per-vault bm25s directory to 0300, so the builds inside it
  cannot be listed.  The control replaces the builds with one readable empty
  build directory: "cannot be listed" has to stay distinguishable from "there
  is nothing in it".
- **I-2** gets a real JSON candidate from the public tailnet ingestor
  (`memfw-adapter-tailnet scan`), which writes the product status `staged`.
  The ingestor is asked for a host whose name is the memory token, so the
  staged candidate genuinely names the target in its string fields without the
  suite writing the document itself.  The status variants rewrite one staged
  document, which leaves `content_sha256` stale; that is the "cannot be
  marked" case the spec names, and it is what lets a `staged` candidate reach
  residue as pending.
- **I-3** builds with semantic vectors from the suite's own loopback embedding
  stub, adds a memory whose id sorts before both existing ids, then rebuilds
  without embeddings.  The lexical rebuild re-inserts `related_items` while
  `related_vectors` keeps the old rowids, so the target's item rowid moves away
  from the rowid its vector was written under.  The case asserts the
  precondition explicitly: if a future build order stops moving that rowid, the
  case fails loudly instead of quietly measuring the wrong thing.
- **I-4** reads the catalog counters `meta` and `legacy_ids` from residue, and
  corroborates with a read-only count of `input:mem:<id>` rows.
- **I-5** writes two malformed files into `_candidates/`, which the ruling
  treats as an untrusted directory: a Markdown candidate whose frontmatter
  aliases itself, and a JSON candidate nested 200,000 levels deep.  Both the
  delete and the residue call run under a 60 second bound, and a command that
  does not come back is reported as a failed assertion, never as a hang.

## The r3 round (ruling 2026-12-08)

These cases come from the rulings of 2026-12-08 for this change: I-1 with
supplements 2 and 4 (unverified with a fixed reason code), I-2 with supplement
3 (the top-level status decides, a conflict is pending), supplement 5 (only a
`target_deleted` list that names the id counts as marked), M-3 with supplement
1 (the vault key uses the spelling on disk) and M-2 (`.tmp-*` directories are
reported, never cleaned).

- **Registered stores that cannot be read** build related and catalog outside
  the vault, each in its own directory, and then make either the directory or
  the file itself mode 0000.  Residue has to answer `unverified` with
  `permission_denied`, and delete has to print exactly one stderr line without
  a traceback and without a host path.  After the permission is restored the
  rows the delete could not clean are still there (for the file variant: where
  the file is still on disk).  Measured on r3 tip
  `fba419b8`: the directory variant passes; the file-itself variant still
  answers `error: unreadable` with no `reason`, so that one case is red on r2
  and r3 alike.
- **The registry file itself** is replaced by a symlink (`os_error`), by text
  that is not JSON, or by a JSON array (`parse_error`); the default positions
  must still be cleaned.
- **Status precedence** covers both formats.  A conflicting candidate that the
  cascade may rewrite has to be marked; one it must not rewrite (stale hash)
  has to be reported as pending, never as clean.  Both directions of the
  conflict are pinned for both formats, including a top-level `approved`
  against a metadata `pending`, which is the direction that tells the rule
  apart from "read the top-level status and stop".  The rule for a candidate
  that only has `metadata.status` is unchanged and stays a guard.
- **Marking** counts a candidate as marked only when its `target_deleted` list
  names the memory; the case deletes with the switch off and turns it back on,
  so residue alone decides.
- **The vault key** case builds bm25s with the vault path spelled in lower
  case, deletes with the real spelling and checks residue with the upper case
  spelling.  It skips, with a reason, on a case-sensitive filesystem.
- **Leftover `.tmp-*` directories** are created next to a real build and must
  survive delete and residue byte for byte; residue has to report them.  A
  directory that lists only the control memory is not residue, but while it
  exists the key directory must not be reported as a missing build.

## How the closed-state golden is built

`closed_state_capture.py` runs the scenario with `delete.cascade_derived:
false` and returns the five steps (exit code, stdout, stderr), whether the
related, catalog and bm25s stores kept their digest across the delete, whether
the candidate files kept their bytes, and whether a derived-store registry
directory exists.  To regenerate the golden:

```bash
cd tests/acceptance/delete_cascade
python closed_state_capture.py > closed-state-golden.json
```

Run that on the BASELINE commit, then let the suite compare every other
commit against it.

### What the capture masks, and why

Everything masked was measured to be volatile on the baseline against itself,
so masking it cannot hide a regression:

- the sandbox paths, in both the written and the macOS-resolved spelling;
- `elapsed_seconds` from `catalog build`, a wall-clock measurement;
- `authority_head` from `catalog build`: it digests the vault state, and the
  vault state includes the candidate staged through the MCP server, which has
  no clock injection.  Two runs of the same commit print two values (measured);
  two runs without a candidate print the same value (also measured);
- the candidate `path`, `candidate_id`, `proposal_id`, `created_at`,
  `recorded_at` and `content_hash`, for the same reason.

`test_the_closed_state_capture_is_stable_within_one_ref` builds two
independent sandboxes and asserts the two captures are identical, which is what
proves the masking is complete.

## Notes for the reader

- `memory_remember` adds lexical `related` suggestions of its own, so a
  candidate can end up referencing a memory the caller never named.  The
  unrelated candidate in the candidate tests therefore uses vocabulary with no
  term in common with the two memories, and the tests assert that precondition
  explicitly.
- `memfw memory-related-build --related-db` defaults to a path relative to the
  working directory, not to `--root`.  The suite always passes an explicit
  path under the vault.
- The requirement sentence of 删除级联清理派生存储 names six stores that
  `forget residue` must report clean, while the scenario under it names three.
  `test_corroboration_usage.py` pins the other two row-level projections
  (corroboration, usage) at their default cache-root paths, and pins their
  detection as the positive control.  corroboration is created by its public
  `memfw corroboration rebuild`, which reports zero mentions for a synthetic
  vault, so the cases seed rows into the file it created; usage has no public
  builder, so the file is created with the table the residue check counts.
- The failure-isolation case corrupts the catalog database with bytes that are
  not a SQLite database.  Truncating it to zero bytes still parses as an empty
  database, replacing it with a directory makes both the cascade and residue
  skip it silently, and `chmod 000` aborts the delete before it starts.
