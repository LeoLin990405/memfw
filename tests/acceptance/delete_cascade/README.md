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

Class meanings: **new** = the behaviour this change adds, so the case is
expected to be red on the baseline and green on the delivery commit (no xfail
is used); **guard** = already true on the baseline, must stay true; **golden** =
the closed-state rollback comparison, green on both.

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
