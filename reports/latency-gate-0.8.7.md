# P0-1 延迟门禁报告：v0.8.7（`5eeb0d6b`）对照 `2daf910b`

- 基线：主仓 `main` @ `586ec58a`。
- 本地测量：2026-12-20，16:37Z–17:32Z（`summary.txt` 的时间戳）。
- CI：3 次 `workflow_dispatch`，2026-12-21 06:41Z 创建，比本地测量晚约 13 小时。另有 2026-12-20 14:06Z 的一次 `main` push 运行。
- 路径中的 `$SCRATCH` 指本机 macOS 的 /private 目录下的 tmp 目录；报告不写其全路径（仓库的泄漏扫描会拒绝）。
- 〔事实〕是已核实的数字；〔推断〕是由事实得出的判断。数字取自 `summary.txt`、`report-tables.md`、同目录 `summary-table.txt`、80 份原始 JSON（`verdict`、`attempts`、`invalidated` 字段）或 `gh` 输出，没有估算；跨行的范围（最小/最大）由程序逐行读取原文得出。取不到的写「缺」。

## 结论

本地 1/80 份记录超线；CI 4 次运行（3 次 `workflow_dispatch`、1 次 `main` push）中 2 次失败，共 3 处超线（dispatch 1 处、push 2 处）。合计 4 处超线，同在 `5eeb0d6b`，分属 4 个臂各一次。〔推断〕倾向抖动而非回归，置信有限：依据是各臂成对差中位数范围窄、离 150 ms 很远，且两个 ref 的 Δp95 分布重合。

- 本报告不就本数据下「通过」或「回归」的定论。
- 〔事实〕超线时的 load1：本地 5.9→7.9；CI dispatch 失败那次 1.29→1.26，push 运行两处 1.46→1.34 和 1.11→1.05。本地 run-03 至 run-10 各轮结束时 load1 为 5.75–9.80，run-01 两个 ref 均为 2.54，run-02 整轮结束值缺（`summary.txt`）。结束时 load1 最高的是 `5eeb0d6b` run-06（9.80），该轮四臂均未超线（Δp95 53.7、-112.8、18.5、-102.2 ms，`report-tables.md` 第 10 行）。CI 的 load1 取自日志，与本地不可直接比较。
- 〔推断〕因此本报告不把超线归因于高负载时段：本地超线轮的 load1（5.9→7.9）落在 run-03 至 run-10 的每轮表负载范围（4.2–9.8，`report-tables.md`）之内，CI 三处 load1 为 1.05–1.46。
- 〔推断〕「抖动而非回归」依据：两个 ref 的 Δp95 分布重合；成对差中位数在各臂内范围窄，离 150 ms 很远。

## 1. 范围

- Ref：`5eeb0d6b`（v0.8.7）与 `2daf910b`（其父提交）。
- 套件：`tests/acceptance/fix-cjk-short-term-scoring/test_latency_gate.py`。
- 臂：4 个 4k 臂（remote-default/native、remote-default/fleet、all-levels/native、all-levels/fleet）。
- 门槛：bm25 相对 off 的 p95 增量 Δp95 ≤ 150 ms。
- 每 ref 每臂 n=10，共 80 份记录（数据集 A，主证据）。

## 2. 方法

- 数据集 A 位置：`$SCRATCH/memfw-p0-088-scratch/latency/`（`summary.txt`、`report-tables.md`、80 份 JSON）。
- 每轮调用（出自 `loop_ref2.sh`）：

  ```
  MEMFW_LATENCY_GATE_RECORD=<ref>/run-NN.json bash tests/acceptance/run_at_ref.sh fix-cjk-short-term-scoring <ref> -k test_the_4k_section_latency_gate -rP --durations=0
  ```

- 〔事实〕run-01 跑整文件（含 10k 只记录节），两个 ref 均 `rc=0`，用时 1638.94 s 与 1639.58 s（`summary.txt` 前两行）。
- 〔事实〕run-02 的 4 个 4k 臂记录已在 16:38–16:45Z 写完；两个初始循环随后在 10k 节中被手动停掉，所以 run-02 没有整轮退出码（`summary.txt` 第 3 行）。
- 〔事实〕run-03 至 run-10 只选 4k 臂，每轮 586.72–722.56 s（`summary.txt`）。
- 〔事实〕两个 ref 的循环并排跑，同时受主机负载漂移影响。各轮结束时 load1 为 5.75–9.80（`summary.txt` 中 run-03 至 run-10 各行）。run-01 结束时为 2.54。
- 数据集 B（`$SCRATCH/lat087.3v10O9`，负载 13–35）和 C（`$SCRATCH/memfw-latgate-p3`，每 ref 仅 2 轮）受负载污染或样本不足，只作脚注，不入表（见脚注）。

## 3. 本地结果（数据集 A）

### 3.1 各臂 Δp95（ms），n=10

取自 `report-tables.md`「Per arm over the ten runs」表。

| 臂 | ref | 最小 | 中位数 | 最大 | 超 150 ms | 成对差中位数：最小 – 最大 |
|---|---|---|---|---|---|---|
| remote-default / native | `5eeb0d6b` | 25.3 | 38.5 | 104.4 | 0 | 38.6 – 56.0 |
| remote-default / native | `2daf910b` | 24.7 | 56.8 | 109.2 | 0 | 35.1 – 54.7 |
| remote-default / fleet | `5eeb0d6b` | -112.8 | 17.0 | **158.9** | **1** | -12.2 – 20.4 |
| remote-default / fleet | `2daf910b` | -137.1 | 8.4 | 85.5 | 0 | -25.0 – 14.8 |
| all-levels / native | `5eeb0d6b` | -9.2 | 18.8 | 43.7 | 0 | 13.2 – 29.0 |
| all-levels / native | `2daf910b` | -10.5 | 37.6 | 107.1 | 0 | 16.8 – 27.2 |
| all-levels / fleet | `5eeb0d6b` | -112.2 | -10.7 | 52.2 | 0 | -15.6 – 13.1 |
| all-levels / fleet | `2daf910b` | -173.9 | -6.7 | 116.9 | 0 | -15.5 – 14.5 |

「成对差中位数」列在 `report-tables.md` 里只有每轮的值和跨轮最小/最大，没有跨轮中位数。该项：缺。逐轮值见 `report-tables.md` 第一张表括号内。

### 3.2 超线

- 〔事实〕超线 1/80：`5eeb0d6b` run-05，remote-default/fleet，Δp95 = 158.9 ms，成对中位数 20.4 ms，load1 5.9→7.9。`summary.txt`：`5eeb0d6b run-05 rc=1`，`1 failed, 3 passed`。
- 〔事实〕`2daf910b` 的 40 份无超线；其最大值为 116.9 ms（all-levels/fleet）。`5eeb0d6b` 的最大值为 158.9 ms。
- 〔事实〕80 份记录的未判定数为 0：80 份 JSON 的 `verdict` 为 79 份「通过」、1 份「不通过」（`5eeb0d6b` run-05 remote-default/fleet）；每份 `attempts` 长度为 1，`invalidated` 均为 false。同目录 `summary-table.txt` 的 40 行（每行两个 ref）共 79 个「通过」、1 个「不通过」，与 JSON 逐条一致（本次已逐行核对）。

## 4. 同日 CI（`gh` 复核）

三次 `workflow_dispatch` 的 `headSha` 都是 `5eeb0d6b`。首版报告已使用 `gh run view` 核实终态，第二轮交叉复核另行核对了 GitHub Actions API。本次修订未重跑 `gh`。

| run id | 事件 | 终态 | 作业 |
|---|---|---|---|
| 50744927275 | workflow_dispatch | success | 11 个作业全绿 |
| 50744937126 | workflow_dispatch | **failure** | 11 个作业中 9 成功；`pytest 2` 与 `checks` 红 |
| 50744947146 | workflow_dispatch | success | 11 个作业全绿 |

失败的 50744937126：

- 位置：`tests/acceptance/fix-cjk-short-term-scoring/test_latency_gate.py:314`，all-levels/native 臂。
- 数值：Δp95 = 156.1 ms（日志 `assert 156.07937800001537 <= 150.0`）；off p95 1315.5，bm25 p95 1471.5；成对中位数 55.2；load1 1.29→1.26。
- 所在分片：`pytest 2`，`1 failed, 2110 passed`。
- 〔事实〕`checks` 汇总：23557 条测试，23398 通过，1 失败（据前序只读核查，本次未复核）。

另一次 push 运行 50635165852（2026-12-20 14:06Z，`5eeb0d6b`，终态 failure，`pytest 2` 与 `checks` 红）：

- remote-default/native：Δp95 = 178.9 ms，load1 1.46→1.34。
- all-levels/fleet：Δp95 = 196.5 ms，load1 1.11→1.05。
- 这两个数值与 load1 已由第二轮交叉复核对照 GitHub 作业日志独立核实；本次修订未再自行回读日志。

缺项：

- 两次成功 dispatch 的各臂 Δp95：缺（日志没有打印）。
- `2daf910b` 的 CI 数据：缺。
- CI 绝对值与本地不可比：CI all-levels/native 的 off p95 为 1315.5 ms，本地数量级不同，具体本地值本报告未转抄。

超线所在的臂：本地 remote-default/fleet；push 运行 remote-default/native 与 all-levels/fleet；dispatch all-levels/native。四次超线分属 4 个臂中的 4 个（每臂各一次），且都在 `5eeb0d6b`。

## 5. 推断

- 〔推断〕两个 ref 的 Δp95 分布重合，成对差中位数范围相近：remote-default/native 约 35–56 ms，其余三臂约 -25 到 +29 ms，离 150 ms 远。超线更像单个设置尾部样本造成的抖动，而不是系统性回归。
- 〔推断〕`load1<15` 的作废规则挡不住这类抖动。CI 超线时 load1 只有 1.05–1.46，一分钟平均抓不到秒级尾事件。

## 6. 置信为什么有限

- `2daf910b` 没有 CI 数据，无法在 CI 上做对照。
- 〔推断〕本地仅观察到 0/40 与 1/40 的差异，现有样本不足以支持两个 ref 超线概率不同的结论。
- 超线集中在 `5eeb0d6b`（本地 1 对 0，CI 全部为 `5eeb0d6b`），但 `2daf910b` 在 CI 上没测，〔推断〕这个差异不能解释为 ref 之间的差别。
- 〔推断〕本地并行施压可能使负载偏高；本地与 CI 的失效机理是否相同，现有数据无法判断。

## 7. 缺口清单

1. **10k 只记录项样本偏少。** 数据集 A 里只有 run-01 一份 10k 记录（每 ref native 与 fleet 各一），跨轮方差：缺。数据集 B/C 的方差说明和数值未核实，不引用。
2. **`cross` 交叉验证执行记录：缺。** 计划中的 `transition.py` 交叉验证未找到执行记录，是否执行过未核实。
3. **busy-isolation 修复未提交。** `tests/test_fleet_memory_busy_isolation.py` 为 3 个用例加 `@pytest.mark.load_sensitive` 的 3 行改动，仍停留在 `$SCRATCH/memfw-p0-088-wt`（分支 `feat/p0-0.8.8`），未提交，也不在本分支。ROADMAP 的 P0-1 条目要求处理该文件，因此这一项在本分支仍是开放的。
4. CI 对 `load_sensitive` marker 是否有特殊处理：未核实。
5. 前序草稿 `report-skeleton.md` 中的稳定性/回归结论与 `COLD_REBUILD_DEADLINE` 修复说明均未采用；后者在检查时已找不到对应改动。

## 8. 对 openspec `design.md` 的更正记录

- 带有两处错误表述的原文出自 `openspec/changes/fix-latency-gate-statistic/design.md`。它不在 `main` @ `586ec58a`：`git ls-tree -r 586ec58a | grep fix-latency-gate` 无匹配，`git grep -n -e '没有一份超过' -e '最大值反而更高' 586ec58a -- openspec` 无匹配。
- 该文件仅以未跟踪文件形式存在于 `$SCRATCH/memfw-p0-088-wt`（分支 `feat/p0-0.8.8`），另有已修正版本在 `feat/p0-integration`（`8f9a04d4`）。
- 两处与原始 JSON 矛盾的说法及其更正：
  1. 「80 份记录没有一份超过 150 ms」→ 有 1 份：`5eeb0d6b` run-05 remote-default/fleet，158.9 ms，load1 5.9→7.9。
  2. 「`2daf910b` 的最大值反而更高」→ `5eeb0d6b` 的最大值 158.9 ms 高于 `2daf910b` 的 116.9 ms。
- 该文件已在 2026-12-21 02:14 被改写，现存版本第 27 行内嵌更正注，两处错误表述仅以引文形式保留；`8f9a04d4` 版本不含这两处表述。原文写于测量结束（11:32）之前，这一点由父目录时间戳与更正注支持，文件自身 mtime 已是改写后的时间；原文具体写入时间的独立证据：缺。
- 本分支没有该文件可改，故没有改动任何 `design.md`；上述更正由本节记录。

## 脚注：数据集 B/C

- B（`$SCRATCH/lat087.3v10O9`）：负载 13–35，有未判定样本，不作证据。
- C（`$SCRATCH/memfw-latgate-p3`）：负载干净，但每 ref 只有 2 轮。
- 其中的耗时、10k 数值本报告都未复核，未转抄。
