# delete_cascade_followups — acceptance suite for `fix-delete-cascade-followups`

Black-box acceptance tests for card `agy-g3f` (memfw 0.8.3-a): the delete
cascade now also cleans the typed-edge projection, `memfw forget residue`
checks it as store `edges`, and the candidate scan skips non-memory candidate
directories (`_trash` at any depth, OCR roots that hold `ledger.jsonl`;
release audit M-9).

## What this suite is

- Author: the independent acceptance author (T) for this change.  The
  developer is agy.  Written from the draft `proposal.md`, the two spec deltas
  (`specs/memory-delete/spec.md`, `specs/forget-residue/spec.md`), `tasks.md`,
  the card's 验收场景 / 测试要求 / T 验收 / 待决问题 sections and the public
  docs (`docs/ontology.md` "K3", `memfw --help`).  Nothing here reads or
  imports `src/`, `packages/`, the developer tests or `design.md`.
- Every observation comes from a real `memfw` process started as a
  subprocess: its stdout, stderr and exit code, the files it writes, and a
  read-only look at the typed-edge projection (the SQLite file is *copied*
  and only the copy is opened, so reading never changes the projection).
- All data is synthetic: the ids of the spec (`m-del`, `m-keep`, `m-ev`,
  `m-new`, `m-other`, concept `c-alpha`), fictional bodies, a temporary vault
  and a temporary `HOME` per test.  No network, no real vault, no real data.
- Isolation: each test gets its own `HOME` and `XDG_*` directories under its
  temporary directory (the projection lives at
  `~/.local/share/memfw/edges/<key>.sqlite3`, docs/ontology.md K3);
  `MEMFW_CACHE_DIR` and every other `MEMFW_*` variable except `MEMFW_BIN` are
  removed from the child environment, as in the G3 suite (memfw refuses a
  cache directory that traverses a symlink).  The sandbox root is the resolved
  temporary path, so no path a command sees goes through a symlink.

## Rulings this suite follows

The planner confirmed the card's questions with their recommended answers
(2026-12-15).  The ones that set expected values here:

| question | ruling | where it shows |
|---|---|---|
| Q1 | `m-keep` refers to `m-del` with `related: [m-del]` (a memory-kind incoming edge) and keeps `about: [m-del]` (a concept node "m-del", not an endpoint, must survive) | the world every test builds; `test_md_r1_s1`, `test_fr_r1_s1`, `test_fr_r1_s3` |
| Q2 | memory-kind incoming rows of a deleted memory count as residue too | `test_fr_r1_q2_*`, `test_fr_r1_s3` |
| Q3 | "any depth" includes the top-level `<vault>/_candidates/_trash/` | `test_md_r2_s2[q3_top_level_trash]` |
| Q4 | the frozen catalog case gets `edges` as one `present: false` check | `tests/acceptance/catalog/test_admit_everywhere.py::test_forget_residue_covers_the_new_projections` (not in this directory) |
| Q5 | 「其他步骤失败时 warning 不多出 edges」 uses a related projection *registered outside the vault* whose directory is 0000 | both `test_md_r4_s2_*` |
| Q6 | the remedy for residual edges is `memfw graph rebuild` | `test_fr_r1_s1`, `test_fr_r1_q2_*` |

The identity-mismatch reason is asserted as `parse_error`, the value the spec
names; the spec's alternative ("or the value design §8 confirms") was not
consulted, because `design.md` is not an input of this suite.

## Kill injection

「清边前被杀，recover 补做」 asks for a delete that dies after the DELETE commit
and before the `edges` step, "the way the G3 acceptance suite already does
it".  No G3 acceptance suite (in this repository, r5 `a6deaa86`, r6
`ce214e6`) has such an injection: G3's own recover scenario is a developer
unit test with a hook inside memfw.  This suite therefore injects the kill
from outside, without importing or patching memfw:

- the delete runs as `python -c <launcher> <memfw console script> --now … delete m-del -r <vault> --apply`;
- the launcher installs a PEP 578 audit hook and runs the console script
  unchanged with `runpy`;
- the hook watches the standard-library `sqlite3.connect` audit event and
  sends `SIGKILL` to its own process the first time a database under
  `<HOME>/.local/share/memfw/edges/` is opened *after* `memories/m-del.md` is
  gone, writing the database name to a marker file first.

So the process dies exactly when the cascade first touches the projection
after the commit.  On v0.8.2 nothing opens the projection, the hook never
fires, and the case fails on "the delete was not interrupted".

## Golden

The v0.8.2 side of the byte-for-byte scenarios is `cascade_followups_golden.py`
(the runner copies only `*.py` files, so the golden is a Python module).  It
was produced by running `cascade_followups_capture.py` on `v0.8.2`
(`4438e615`) with py3.14 and with py3.11; the two captures were
byte-identical.  To regenerate, run that module on the baseline with
`MEMFW_BIN` and `PYTHONPATH` pointing at it and paste the JSON into the
golden module.  Only the sandbox root is masked (`<ROOT>`); every vault write
uses a fixed `--now` and `--id-seed`.

## Running

```bash
# against any commit (the shared runner copies this directory's *.py files)
MEMFW_VENV=<venv> tests/acceptance/run_at_ref.sh delete_cascade_followups <ref> -p no:xdist -rfE

# in a tree whose venv has memfw installed
MEMFW_BIN=<venv>/bin/memfw python -m pytest tests/acceptance/delete_cascade_followups -q
```

A missing `memfw` is a hard failure, never a skip.  Several cases set modes to
0000; they do not mean anything when run as root.

## Requirement -> scenario -> case

Class: **new** = describes new behaviour, red on v0.8.2 and green on the
delivery; **guard** = behaviour v0.8.2 already has, green on both;
**golden** = compared with the v0.8.2 golden, green on both.

| spec | Requirement | Scenario | Case | Class |
|---|---|---|---|---|
| memory-delete | 删除级联清理 typed-edge 投影 | 删除后不留以被删记忆为端点的边 | `test_edges_cascade.py::test_md_r1_s1_delete_leaves_no_edge_with_the_deleted_memory_as_endpoint` | new |
| memory-delete | 删除级联清理 typed-edge 投影 | 投影读不了时失败关闭 | `test_edges_cascade.py::test_md_r1_s2_an_unreadable_projection_fails_closed[file_0000/dir_0000/symlink/not_sqlite/identity]` | new ×5 |
| memory-delete | 删除级联清理 typed-edge 投影 | 清边前被杀，recover 补做 | `test_edges_cascade.py::test_md_r1_s3_recover_finishes_the_edges_step_after_a_kill` | new |
| memory-delete | 候选扫描跳过非记忆候选目录 | vault 内 OCR 候选根不被标记 | `test_candidate_skip.py::test_md_r2_s1_an_ocr_candidate_root_inside_the_vault_is_not_marked` | new |
| memory-delete | 候选扫描跳过非记忆候选目录 | 任意深度的 _trash 被跳过 | `test_candidate_skip.py::test_md_r2_s2_a_trash_directory_at_any_depth_is_skipped[spec_batch_trash/q3_top_level_trash/deeper_trash]` | new ×3 |
| memory-delete | 候选扫描跳过非记忆候选目录 | ledger.jsonl 是符号链接或目录也算 OCR 根 | `test_candidate_skip.py::test_md_r2_s3_a_ledger_that_is_a_symlink_or_a_directory_still_marks_an_ocr_root[dangling_symlink/empty_directory]` | new ×2 |
| memory-delete | 候选扫描跳过非记忆候选目录 | 列不出的候选子目录仍失败关闭 | `test_candidate_skip.py::test_md_r2_s4_an_unlistable_candidate_subdirectory_still_fails_closed` | guard |
| memory-delete | 关闭开关回到 v0.8.2 | 关闭态逐字节一致 | `test_switch_and_defaults.py::test_md_r3_s1_the_closed_state_is_v082_byte_for_byte[false/no/off/False]` | golden ×4 |
| memory-delete | 关闭开关回到 v0.8.2 | 非布尔取值仍按开 | `test_switch_and_defaults.py::test_md_r3_s2_a_non_boolean_switch_value_counts_as_on` | new |
| memory-delete | 默认态其余输出不变 | 没有 typed-edge 投影、没有 OCR 根时与 v0.8.2 一致 | `test_switch_and_defaults.py::test_md_r4_s1_without_projection_or_ocr_root_delete_and_recover_match_v082` | golden |
| memory-delete | 默认态其余输出不变 | 其他步骤失败时 warning 不多出 edges (Q5) | `test_switch_and_defaults.py::test_md_r4_s2_another_failing_step_adds_no_edges_to_the_warning` | golden |
| memory-delete | 默认态其余输出不变 | 其他步骤失败时 warning 不多出 edges (Q5) | `test_switch_and_defaults.py::test_md_r4_s2_another_failing_step_still_cleans_the_edges` | new |
| forget-residue | residue 检查 typed-edge 投影 | 删除后的边残留被报告 | `test_residue_edges.py::test_fr_r1_s1_edges_left_behind_by_a_closed_delete_are_reported` | new |
| forget-residue | residue 检查 typed-edge 投影 | 删除后的边残留被报告 (Q2 variant, incoming only) | `test_residue_edges.py::test_fr_r1_q2_a_memory_kind_incoming_edge_alone_is_residue` | new |
| forget-residue | residue 检查 typed-edge 投影 | 级联删除后 edges 干净 | `test_residue_edges.py::test_fr_r1_s2_after_a_cascading_delete_the_edges_are_clean` | new |
| forget-residue | residue 检查 typed-edge 投影 | 只剩终点边时不算残留 | `test_residue_edges.py::test_fr_r1_s3_only_incoming_rows_after_a_rebuild` | new |
| forget-residue | residue 检查 typed-edge 投影 | 投影读不了 | `test_residue_edges.py::test_fr_r1_s4_an_unreadable_projection_is_unverified` | new |
| forget-residue | residue 检查 typed-edge 投影 | 投影身份不符 | `test_residue_edges.py::test_fr_r1_s5_a_projection_of_another_vault_is_unverified` | new |
| forget-residue | residue 检查 typed-edge 投影 | 从未建过投影 | `test_residue_edges.py::test_fr_r1_s6_a_projection_never_built_keeps_one_placeholder` | new |
| forget-residue | candidates 检查与级联使用同一跳过规则 | vault 内 OCR 候选根不计入残留 | `test_residue_candidates_and_defaults.py::test_fr_r2_s1_an_ocr_candidate_root_inside_the_vault_is_not_residue` | new |
| forget-residue | candidates 检查与级联使用同一跳过规则 | 列不出的候选子目录计为 unreadable | `test_residue_candidates_and_defaults.py::test_fr_r2_s2_an_unlistable_candidate_subdirectory_is_unreadable` | guard |
| forget-residue | residue 默认态其余输出不变 | 去掉 edges 项后与 v0.8.2 一致 | `test_residue_candidates_and_defaults.py::test_fr_r3_s1_without_the_edges_check_the_report_is_v082` | golden |
| forget-residue | residue 默认态其余输出不变 | 其他 store 读不了时汇总行与 v0.8.2 一致 | `test_residue_candidates_and_defaults.py::test_fr_r3_s2_another_unreadable_store_gives_the_v082_summary` | golden |
| forget-residue | residue 默认态其余输出不变 | 关闭态逐字节一致 | `test_residue_candidates_and_defaults.py::test_fr_r3_s3_the_closed_report_is_v082_byte_for_byte[related_unreadable/with_projection]` | golden ×2 |

7 Requirements, 22 Scenarios, 35 cases: 23 new, 2 guard, 10 golden.

## Not covered here

- The other delete entry points the card's 测试要求 lists for the closed
  state (`forget run --action hard --apply`, approved proposals): the spec's
  scenarios use `memfw delete`, and so does this suite.
- The closed-state residue is compared with the spelling `false` only; the
  four spellings are compared for `delete` and `recover`.
