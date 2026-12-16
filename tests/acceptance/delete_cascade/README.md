# delete_cascade — acceptance suite for `fix-delete-derived-cascade`

Black-box acceptance tests for the derived-store cascade that runs after a
delete, and for the extended check scope of `memfw forget residue`.

## What this suite is

- Author: the independent acceptance author for this change (the developer is
  Claude).  Nothing here imports `src/`, `packages/` or the developer unit
  tests (an adapter without an installed console script is *run* from its
  source tree as a child process; see "Running").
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
| `closed_state_key_capture.py` | the closed-state **vault key** capture, importable and runnable |
| `closed-state-key-golden.json` | that capture produced on the BASELINE commit |
| `other_key_support.py` | fixtures for the stores written under another vault key |
| `_embedding_stub.py` | a deterministic loopback embedding endpoint, run as its own process |
| `test_*.py` | the cases |

## Running

```bash
# in a tree that has a venv with memfw installed
python -m pytest tests/acceptance/delete_cascade -q

# against another commit, the way the shared runner does it
MEMFW_BIN=/path/to/venv/bin/memfw python -m pytest tests/acceptance/delete_cascade -q
```

A missing binary is a hard failure, never a skip, because a skipped suite
would report green while measuring nothing.

CI (`pip install -e '.[dev]'` plus the catalog packages) does not install
`packages/adapters/*`, so `memfw-adapter-bm25s` and `memfw-adapter-tailnet`
are not in its venv.  When an adapter console script is absent, the suite runs
the same `main()` that script calls from `packages/adapters/<name>/src`, in the
venv's python with that directory first on `PYTHONPATH` (the adapter then
imports the memfw under test for its ports; bm25s, numpy, jieba and PyYAML
come from memfw's dependencies and its `dev` extra).  An installed console script
always wins; a fallback launch is never silent (see "Adapter launch path" at the end).

The only skips are the scenarios whose precondition is a case-insensitive
volume (the vault-key case, the four other-key cases and the two closed-state
key captures, which spell `MemVault` as `MEMVAULT`).  Each probes its own
temporary directory and skips with the reason on a case-sensitive volume such
as Linux CI.  `MEMFW_DELETE_CASCADE_STRICT=1` turns those skips into failures and
refuses the source fallback (use it for the local acceptance run on a case-insensitive
APFS volume with the adapters installed; pytest reads it, the CLIs never get it).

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

| vault key 使用规范化后的真实路径（仅开关开启） | 升级前用其他写法写下的投影被确认或报 other_key | `test_other_key.py::test_projections_written_under_another_spelling_are_confirmed_or_reported_as_other_key` | new |
| vault key 使用规范化后的真实路径（仅开关开启） | 升级前用其他写法写下的投影被确认或报 other_key | `test_other_key.py::test_other_key_stores_that_do_not_list_the_memory_are_not_reported` | guard |
| vault key 使用规范化后的真实路径（仅开关开启） | 其他 key 下读不出时报 other_key + unverified | `test_other_key.py::test_an_unreadable_other_key_usage_projection_is_reported_as_unverified` | new |
| vault key 使用规范化后的真实路径（仅开关开启） | 其他 key 下读不出时报 other_key + unverified | `test_other_key.py::test_an_unreadable_other_key_bm25s_directory_is_reported_as_unverified` | new |
| vault key 使用规范化后的真实路径（仅开关开启） | 其他 key 下读不出时报 other_key + unverified | `test_other_key.py::test_an_unparseable_other_key_registry_is_reported_as_unverified_for_related_and_catalog` | new |
| vault key 使用规范化后的真实路径（仅开关开启） | 其他 key 登记的库不存在时不报，备份同样扫描（变体 A 的混合形式：一个库在、一个不在） | `test_other_key_registry.py::test_an_other_key_registry_entry_whose_file_is_gone_is_not_reported_as_unverified` | new |
| vault key 使用规范化后的真实路径（仅开关开启） | 其他 key 登记的库不存在时不报，备份同样扫描（变体 B） | `test_other_key_registry.py::test_an_other_key_registry_backup_is_scanned_like_the_registry` | new |
| vault key 使用规范化后的真实路径（仅开关开启） | 其他 key 登记的库不存在时不报，备份同样扫描（变体 A） | `test_other_key_registry.py::test_an_other_key_registry_whose_files_are_all_gone_is_not_reported` | new |
| vault key 使用规范化后的真实路径（仅开关开启） | 其他 key 登记的库不存在时不报，备份同样扫描（变体 C） | `test_other_key_registry.py::test_an_unparseable_other_key_registry_backup_is_reported_as_unverified` | new |
| vault key 使用规范化后的真实路径（仅开关开启） | 其他 key 下的 .tmp-* 目录报 other_key，给出先确认再删除的步骤 | `test_other_key_tmp_dirs.py::test_an_other_key_tmp_directory_is_reported_with_the_confirm_then_delete_steps` | new |
| 派生库路径登记 | 损坏的登记文件改名备份，不被覆盖 | `test_corrupt_backup.py::test_a_corrupt_registry_is_renamed_to_a_backup_and_a_new_registry_is_started` | new |
| 派生库路径登记 | 损坏的登记文件改名备份，不被覆盖 | `test_corrupt_backup.py::test_residue_reports_the_registry_backups_as_unverified_and_still_checks_the_new_registry` | new |
| 派生库路径登记 | 损坏的登记文件改名备份，不被覆盖 | `test_corrupt_backup.py::test_a_repaired_backup_is_treated_as_a_registry_and_a_deleted_backup_is_not_read` | new |
| 派生库路径登记 | 损坏的登记文件改名备份，不被覆盖 | `test_corrupt_backup.py::test_two_corrupt_registries_leave_two_backups_and_neither_overwrites_the_other` | new |
| 读取统一与原因码（开关开启） | 默认位置是符号链接时不跟随、不清理 | `test_default_symlink.py::test_a_default_catalog_that_is_a_symlink_to_an_unregistered_copy_is_not_followed` | new |
| 派生库路径登记 | 默认路径的符号链接不遮蔽登记的真实文件 | `test_default_symlink.py::test_a_default_symlink_that_points_at_a_registered_file_is_handled_once_as_registered` | new |
| 读取统一与原因码（开关开启） | 显式参数与内容读不出时报 unreadable 加原因码 | `test_unreadable_reason.py::test_explicit_parameters_and_unreadable_content_are_reported_as_unreadable_with_a_reason` | new |
| 读取统一与原因码（开关开启） | 登记库所在目录不可访问时 delete 与 residue 都不报干净 | `test_residue_summary.py::test_residue_prints_exactly_one_summary_line_naming_every_store_it_could_not_read` | new |
| 读取统一与原因码（开关开启） | 登记库所在目录不可访问时 delete 与 residue 都不报干净 | `test_residue_summary.py::test_both_registered_store_directories_that_cannot_be_listed_are_summarised_in_one_line` | new |
| residue 检查范围 | 没有读取失败时 stderr 为空 | `test_residue_summary.py::test_residue_stderr_is_empty_when_nothing_could_not_be_read` | guard |
| 读取统一与原因码（开关开启） | 投影目录不可遍历时 stdout 仍是 JSON | `test_residue_summary.py::test_an_unlistable_projection_directory_still_prints_json_and_fails_closed` | new |
| 删除级联清理派生存储 | Markdown 解析器的已审结状态先于顶层状态 | `test_markdown_status_precedence.py::test_a_markdown_candidate_the_parser_calls_applied_is_not_rewritten_and_not_pending` | guard |
| 删除级联清理派生存储 | Markdown 候选的 applied、expires_at、expired 判定 | `test_markdown_status_judgement.py::test_applied_expires_at_and_expired_markdown_candidates_are_decided_as_the_spec_says` | guard |
| 删除级联清理派生存储 | lifecycle: expired、expired 优先于 status、判状态不校验哈希 | `test_markdown_status_judgement.py::test_lifecycle_expired_and_expired_over_status_are_settled_and_the_hash_is_not_checked` | guard |
| vault key 使用规范化后的真实路径（仅开关开启） | 开关关闭时 key 与基线相同 | `test_closed_state_key.py::test_the_closed_state_key_capture_is_stable_within_one_ref` | golden |
| vault key 使用规范化后的真实路径（仅开关开启） | 开关关闭时 key 与基线相同 | `test_closed_state_key.py::test_the_closed_state_key_matches_the_baseline_golden` | golden |
| vault key 使用规范化后的真实路径（仅开关开启） | 规范写法的 key 与基线相同 | `test_closed_state_key.py::test_the_key_of_a_canonically_spelled_vault_is_the_baseline_key` | guard |
| 读取统一与原因码（开关开启） | 登记文件读不出或解析失败时不报干净（变体 A：登记文件自身权限被拒） | `test_registry_file_unreadable.py::test_an_unreadable_registry_file_is_reported_as_unverified_for_both_stores` | new |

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

Two rows of the r5 round were the same kind of exception, by design: the two
first `test_other_key_registry.py` cases are red on r5 as well as on the
baseline, because they pin the two findings the r5 review ruled must be fixed
in r6 (I-1 and M-3).  They are green on r6 tip `d41a831`.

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

## The r5 round (the r3 REJECT's Q2, and the r5 review)

The r3 acceptance came back REJECT with two answered questions: the suite is
re-run unchanged on r5, and eight new behaviours get cases.  These cases answer
Q2, plus the two findings of the r5 review.

- **Stores under another vault key** (`test_other_key.py`) build this vault and
  then leave the corroboration, usage and bm25s projections under the key of a
  different spelling of the same path: the directory on disk is `MemVault` and
  the commands are given `MEMVAULT`, with the switch off while they are written,
  so every command uses the pre-upgrade rule.  The switch is turned back on
  afterwards.  The two registry cases use a byte copy of this vault as the other
  vault, so the other key's registry is written by the public build command
  itself.  The item shapes are pinned verbatim from the spec (`detail: "vault
  key <key>"` and the two remedies).  On a case-sensitive filesystem the two
  spellings are two directories and the scenario has no meaning; those four
  cases then skip with that reason, exactly as the r3 vault-key case does.  On
  this machine (APFS, case-insensitive) they all run.
- **Registries of another key** (`test_other_key_registry.py`) pin the spec r6
  scenario 「其他 key 登记的库不存在时不报，备份同样扫描」, written for the r5
  review's I-1 and M-3.  Variant A (both registered files gone: delete stderr
  empty, no `other_key` related item), a mixed form of A (one file gone, one
  still listing the memory: exactly one `other_key` item, no `unverified`),
  variant B (a repaired `.corrupt-*` backup of another key is scanned) and
  variant C (a backup holding `{not json` is `other_key` + `unverified` +
  `parse_error` with `detail: "vault key <key>, registry backup <name>"`).
  Measured on r5 tip `d86ba6d`: the gone entry was reported as `other_key` +
  `unverified` + `os_error`, and a repaired backup of another key was not
  scanned.  The B case removes the new registry on purpose: keeping it makes
  the other-key scan report the store of the second build already, which would
  hide an unscanned backup.  The other key is made by a byte copy of this vault,
  so these cases do not need a case-insensitive filesystem.
- **A `.tmp-*` directory under another key** (`test_other_key_tmp_dirs.py`)
  pins the spec r6 scenario: the directory survives, residue reports one
  `other_key` item with `detail: "vault key <key>, bm25s temporary directory
  .tmp-<name>"`, and its remedy holds the three steps in order (make sure no
  build is running, delete that directory, run forget residue again) and not
  `make it readable`.
- **Corrupt registry backups** (`test_corrupt_backup.py`) pin the observable
  half of the spec sentence: the backup exists and keeps the corrupt bytes, the
  new registry holds only the paths of the second build, residue reports the
  backup as `unverified` / `parse_error` with `detail: "registry backup
  <names>"` and the dedicated remedy, a repaired backup is treated as a
  registry, and a deleted backup is no longer read.  The `-<n>` suffix for two
  backups that share one timestamp is not pinned: the timestamp is a wall-clock
  microsecond value, and `--now`, `SOURCE_DATE_EPOCH` and the file mtime were
  all measured to leave it alone, so no black-box case can force the collision.
  The report raises that as a QUESTION instead of faking an assertion.
- **Default-position symlinks** (`test_default_symlink.py`) pin both halves of
  the rule: a default catalog that is a symlink to an unregistered copy is not
  followed (`unverified` / `os_error`, the copy keeps the target rows), and a
  symlink that points at a file this vault also registered is handled once, as
  `origin: registered`.  The spec marks the second half as developer unit test
  territory; it holds on r5 and is pinned here as a black-box case anyway.  Both
  halves are red on the baseline: there the second half reported the default
  position as an item of its own (`origin: default`, measured) instead of
  handling the registered file once.
- **Explicit parameters and unreadable content** (`test_unreadable_reason.py`)
  pin the three inputs of the spec scenario in one case: `--catalog-db` on
  random bytes (`unreadable` / `parse_error`), `--handoff-dir` on a listable
  directory holding a mode-0000 subdirectory (`unreadable` /
  `permission_denied`), and a bm25s `docs.json` that is not JSON (`unreadable`
  / `parse_error`).  Spec r6 replaced the earlier `--worker-state` variant (a
  path under a mode-0000 parent): an explicit path parameter that cannot be
  read is stopped by Click's `readable=True` check with exit 2 before the
  reason-code mapping, which the spec lists as a known limitation.  For the
  same reason the suite has no case that passes a mode-0000 registered store
  file through `--related-db`; the spec r6 scenario says so explicitly.
- **The residue summary line** (`test_residue_summary.py`) pins exactly one
  stderr line of the documented shape, with no path and no traceback, and that
  stderr stays empty when nothing could not be read.  The first case uses a
  registered related directory that cannot be listed plus an explicit
  `--catalog-db` on random bytes, so that one line has to carry two different
  reason codes, and asserts the JSON side of both items as well as the
  registered catalog that stays clean.  The second case uses the GIVEN of the
  scenario itself (both registered directories mode 0000, before the delete) and
  pins the JSON items and the summary line together, so that the whole THEN of
  that scenario is pinned by one case.  The fourth case makes the usage
  projection directory mode 0000: stdout stays JSON and the exit code is 1, not
  Click's usage error 2.  The other-key scan reads the same directory and
  therefore reports an `other_key` item of its own; that case pins the item
  the scenario names (the one without an origin), requires at least one
  other-key item -- a directory that cannot be listed SHALL NOT be skipped --
  and requires of every such item that it carries no `detail`, which is what
  the spec's remedy text says for a directory that could not be listed.
- **Markdown status precedence** (`test_markdown_status_precedence.py`) pins
  that a Markdown candidate the parser already calls settled (`applied: true`
  in the frontmatter) is neither rewritten nor counted as pending, even when a
  top-level `status: staged` says otherwise.  It is a guard, not a new
  behaviour: measured on r2 `12dcf8e` (py3.14 and py3.11) the parser already
  decided `applied` there, so the explicit top-level status never won.  The
  spec files this scenario under developer unit tests (r3 audit M-7); it is
  pinned black-box anyway so that a later change cannot start rewriting a
  candidate the parser calls settled.
- **How a Markdown status is decided** (`test_markdown_status_judgement.py`)
  pins the sentence spec r6 added for ruling Q3 and the r6 review's M-3, with
  the two guard scenarios as written: (a) `applied: true` is `applied`, (b) an
  `expires_at` alone (in the past) is still pending and gets marked, (c)
  `expired: true` is not listed; then (d) a top-level `lifecycle: expired`, (e)
  `expired: true` next to `status: staged` and (f) `expired: true` with a stale
  `content_hash` are all `expired`: bytes unchanged, not pending, and delete
  prints no hint naming `candidates`.  Each candidate is staged through the
  public MCP `memory_remember`; a staged candidate already carries a top-level
  `lifecycle: active`, so (d) changes that value rather than adding a line.
- **A registry file whose own permission is denied**
  (`test_registry_file_unreadable.py`) is variant A of the spec scenario
  登记文件读不出或解析失败时不报干净; the r3 round pinned B, C and D.  It was
  added after a black-box reproduction measured r5 to behave as the requirement
  says.  It is red on the baseline for another reason than the first draft
  claimed: the registry file can be built and made unreadable on r2 as well,
  but delete prints no stderr line there at all (measured: 0 lines), so the case
  fails at its first assertion.  The case also asserts that each unverified
  item carries a remedy and that the remedy names no host path.
- **The closed-state vault key** (`test_closed_state_key.py` with
  `closed_state_key_capture.py`) is the golden comparison for "with the switch
  off the key is the baseline key"; see the next section.  The same file also
  pins the guard scenario 规范写法的 key 与基线相同: with a canonically spelled
  vault path the three stores are named by sha256 of the real path, which is the
  key the baseline rule computes for that path.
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

## How the closed-state key golden is built

`closed_state_key_capture.py` runs the closed-state scenario with the vault
directory really named `MemVault` and every command given the spelling
`MEMVAULT`, and records what a baseline run has to reproduce:

- `key_rules`: which spelling of the vault path reproduces the observed key
  (`sha256` of the spelled path, of its absolute form, of its realpath, and the
  same three for the real vault directory).  Measured on the baseline: the
  spelled-path realpath rule is the one that holds and the real-vault rules do
  not, so the difference between the two keys is exactly the case of the last
  path component, which is what the change is about;
- `one_key_names_every_store`: the bm25s key directory, the corroboration
  projection and the usage projection are all named by that one key;
- `corroboration_meta`: whether the projection recorded a vault path, and
  whether it is the spelled one;
- `key_shape`: 24 lowercase hex characters;
- `bm25s_build`: the exit code and the parts of the build's JSON that do not
  move (`documents`, `skipped`, and whether `index_dir` is named by the key);
- `steps`: the normalised stdout, stderr and exit code of the five other steps;
- `derived_dir_exists`: no derived-store registry directory in the closed state.

The key VALUE is not recorded: it is a digest of the vault path, and every
sandbox lives under its own temporary root, so two runs of one commit print two
different keys (measured).  Two more things are left out, both measured on the
baseline:

- the bm25s build step's stdout and stderr.  Its stdout carries a `fingerprint`
  that moves with the key; its stderr carries third-party noise that differs
  between interpreters (jieba `SyntaxWarning` lines on 3.14 and not on 3.11, a
  wall-clock "Loading model cost" line, and a host temp cache path on both);
- the literal key directory and file names, for the reason above.

The capture resolves the sandbox root before it creates the vault.  pytest's
`tmp_path` is already resolved and `tempfile`'s is not, and the baseline key
rule resolves symlinks, so an unresolved root made the record depend on who
created the sandbox (measured: the same commit recorded
`equals_sha256_of_spelled` false standalone and true under pytest) and left a
`/private<ROOT>` fragment in the masked paths.

To regenerate the golden:

```bash
cd tests/acceptance/delete_cascade
python closed_state_key_capture.py > closed-state-key-golden.json
```

Run that on the BASELINE commit.  Measured on r2: two runs on py3.14 and one on
py3.11 produce byte-identical files, and the delivery commit r5 produces the
same bytes on both interpreters.

Because the golden records the rule rather than the value, the literal names
were also compared directly: a probe runs the same capture on both commits
under one fixed absolute sandbox path
(`/private/tmp/mm-accept-dc-fixed-key/sandbox`) and prints the bm25s key
directory name and both projection file names.  Measured: r2 and r5 print the
same three names byte for byte.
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
- Every case runs with an isolated `HOME`.  The acceptance card requires it,
  and the r5 review recorded the reason as M-2: with a real `HOME` that already
  holds memfw data, the other-key scan reports `unverified` for stores that
  belong to the developer, which is an environment artefact and not a defect of
  the delivery.
- An explicitly given path that exists but is mode 0000 is refused by Click
  (`readable=True`) with exit code 2 before the command runs.  The control
  clause of the spec scenario 登记库文件本身读不出 therefore cannot be reached
  on r5: `--related-db <that file>` never gets as far as an `origin: flag`
  item.  The planner recorded this as a known issue (r5 review M-4, present
  since r2); the suite does not pin it and the report raises it as a QUESTION.

## Adapter launch path (0.8.3, release audit r3 m-2)

Until 0.8.3 the source fallback described under "Running" was silent: a local
venv that had lost an adapter console script still ran green, measuring the
checkout's adapter source instead of the installed script, and nothing in the
output said so.  `command_for` in `delete_cascade_support.py` now reports which
path each adapter launch took:

| adapter console script in the bin directory | `MEMFW_DELETE_CASCADE_STRICT` | what happens |
|---|---|---|
| present | any | the installed console script runs; nothing extra is reported |
| absent, source tree in this checkout | not `1` | the source fallback runs and raises an `AdapterSourceFallbackWarning` that names the adapter, the bin directory searched, the interpreter and module used and the source directory put first on `PYTHONPATH`; pytest lists it under "warnings summary" (a capture script run by hand prints it on stderr) |
| absent, source tree in this checkout | `1` | hard failure, an `AssertionError` naming the missing console script and the bin directory searched; the fallback is not used |
| absent, no source tree | any | hard failure as before (`找不到 …`) |

- The bin directory is the parent of `MEMFW_BIN` when it is set (the shared
  runner sets `MEMFW_BIN=<venv>/bin/memfw`), otherwise the directory of the
  interpreter running pytest.  `memfw` and `memfw-mcp` have no fallback and are
  unaffected.
- `memfw-adapter-bm25s` is checked once per session by the autouse
  `cli_binaries` fixture, so under STRICT=1 its absence errors every case at
  setup with the message above; `memfw-adapter-tailnet` is checked by the
  cases that stage JSON candidates.
- A run with no `AdapterSourceFallbackWarning` launched every adapter from its
  installed console script; STRICT=1 guarantees it.  CI-style installs (no
  adapter packages) keep passing without STRICT, with the warning in the summary.
- The warning is a pytest warning, so the usual switches apply: `-W error`
  would turn it into a failure, `-p no:warnings` sends it to the captured stderr.
