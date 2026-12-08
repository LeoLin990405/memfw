# design: add-tiered-decay-policy

基线：0.8.1 第 14 步 `fe5e8882e68de0fc15c7b72174242d51a433fb0e`（r3 rebase，2026-12-07；第 1、2 轮写在 v0.8.0 `9f8ecc9397ae4bfaffed42f408a195ccf5f75eff` 上，下面 §0 的探针事实是对 v0.8.0 做的，0.8.1 上变了的地方写在「r3 rebase」）。规格以 proposal「已拍板」和 `memory-tiers` spec 为准。本文件补全规划方草稿，冲突写在「偏离」。

## 0. 已核实的事实（2026-12-03，对基线源码和一次合成 vault 探针）

- `open_vault()` 只构造 `Repository` 并检查 `events.jsonl` / `vault.yaml` 是否存在，以及 `.pending.json` 是否存在。它不建目录、不写事件、不恢复。`.pending.json` 存在时抛 `VaultOpenError`（CLI 把 `error` 设成 `typer.BadParameter`），文案是 `Vault has a pending transaction; run memfw recover first`。探针：写一个 `.pending.json` 后再 `open_vault`，类型是 `VaultOpenError`，没有恢复。
- `Repository.list()` 读 `memories/*.md`，再 `replay()` → `events()`。`events()` 读 `events.jsonl`、已有的 `events.state.json` 和分段目录，做校验；正常路径不调用 `_atomic_write`、不调用 `recover_log_compaction`。分段校验缓存只在内存。
- `FileLock` 只在 `__init__` 里建对象。`list()` / `events()` / `read_config()` 不进 `_locked()`，因此不创建 `.memfw.lock`。探针：`open_vault` + `list()` + `events()` 前后，vault 文件清单、大小、mtime 相同。
- 这三条路径都不打开 `index.sqlite3`。`tiers plan` 不需要 SQLite，所以不调用 `open_sqlite_readonly`（没有库可开）。
- `read_config()` → `_validate_config_mapping()` 只读 `vault.yaml`。`history_keep: -1` 时 `memfw tiers run --dry-run` 的真实进程：退出码 1，stdout 空，stderr 是 Typer 的 rich traceback，最后一行 `IntegrityError: history_keep must be a non-negative integer`，输出里没有 `-1`。CLI 的 `tier_run` 没有捕获 `IntegrityError`。
- 同一条命令在合法 vault 上 `--dry-run`：退出码 0，不改 vault，临时 `HOME` 下没有新文件。stdout 里 `idle_days` 是 JSON 数字 `30.0`。
- 分层（`tests/architecture/layers.py`）：`memfw.policies` 在 `L2-kernel-model`，`memfw.tiers` 在 `L2-kernel-parts`，vault 在 `L2-vault`，`memfw.curation` 在 `L3-capability`。低层不能导入高层。因此 policies 不能 import `memfw.tiers`。vault 和 curation、cli 可以 import tiers。允许名单不能增加。

假设（实现时遵守，不是探针直接证明的）：关闭态只要不进入新分支、衰减公式的输入和格式化不变，命令输出就和基线逐字节一致。全量金样由测试者 T2 录；开发自测覆盖「无键」和 `enabled: false` 的 `tiers run --dry-run` stdout。

## 1. 要解决什么问题

衰减和降冷全局只有一套参数，只有 anchor 例外。不改的话，偏好和决策类记忆 30 天不用就被降冷，临时问题又淘汰得不够快。开关默认关，不配置时行为和 v0.8.0 逐字节一致。

## 2. 方案和为什么不选别的

选定：顶层可选键 `tier_decay`，纯函数模块 `memfw.tiers.table` 负责解析和查表。降冷和衰减只在 `enabled: true` 时换参数，公式不变。

不选：

| 方案 | 为什么不选 |
|---|---|
| 每条记忆自带参数 | 改 frontmatter |
| 放进新的 `policies:` 段 | 现有预算键是顶层平铺 |
| 查 `remember_kind` | 已拍板 Q1：本 change 不加 |
| 未知字段静默忽略 | 已拍板 Q2：拼错会静默回落全局 |
| policies 直接 import `TierTable` | 分层向上，架构测试会失败 |
| `tiers plan` 走 `open_vault` 之后的恢复或加锁 | 探针证明会写或会恢复；spec 禁止 |

查表顺序（非 anchor）：`by_type[type]` 精确、区分大小写 → `by_epistemic[epistemic]` → 全局。缺的字段用调用方的全局值，不在解析时填死，这样 CLI `--idle-days` 仍然只改全局档。

## 3. 数据怎么走，状态在哪

配置只活在 `vault.yaml` 的 `tier_decay`（或 `--table` 指向的 YAML 文件）。不写进记忆，不写进事件。

1. `Repository._validate_config_mapping` 在现有校验之后：键不存在就什么都不做；键存在就 `parse_tier_table`。失败抛 `IntegrityError`，消息只有字段路径和约束，不含配置值。`enabled: false` 也校验。
2. `memfw tiers run`：`read_config` 已经校验过。`enabled is True` 才 `BudgetAwareTierPolicy(..., use_table=True)`。否则构造方式和现在一样（`use_table=False`），`plan()` 里闲置和 strength 判断用原来的 `self.idle_days` / `self.strength_threshold`。stdout 形状不变。
3. `enforce_budget` / `plan_forget` / `run_forget`：只有策略是 `decay` 且表 `enabled is True` 时，才给 `make_policy(..., decay_lookup=...)`。否则调用仍是 `make_policy(policy)`。`DecayPolicy.score` / `_rank` 在 lookup 为 `None` 时走原函数体。
4. `memfw tiers plan --json`：只读。`--table` 优先，`enabled` 忽略（仍校验类型），`table_source=file`。否则 vault 里有 `tier_decay` 就用它，同样忽略 `enabled`，`table_source=vault`。都没有则 `table_source=none`，只算全局。用两次 `BudgetAwareTierPolicy.plan()`（带表 / 不带表），limits 与 `tiers run` 相同，所以 `would_cool` 和同参数的 `cooled_ids` 是同一套判定（含既有的 `hot_budget_pressure`）。然后只打印计数和 id。

`TierParams` 四个字段都可空，空表示「用调用方全局」。全局常量：闲置 30 天、strength 0.25、半衰期 30 天、分数阈值 0.20。`tiers run --idle-days` 替换的是策略对象上的 `idle_days`，不是表里已经写了的 `idle_days`。

`choose_tier()` 没有记忆对象，继续只用构造时的全局参数。公开签名不改。

`PolicyCandidate` 增加 `memory_type: str | None = None` 和 `epistemic: str | None = None`，由 `from_document()` 从文档字段拷贝。不进 `metadata`，不写回文件。已有构造调用靠默认值兼容。

### 公开对象（实现必须按这个签名）

```text
TierParams(half_life_days, idle_days, score_threshold, strength_threshold)  # 全是 float | None
TierTable(enabled: bool, by_type, by_epistemic)
parse_tier_table(raw, *, prefix="tier_decay") -> TierTable   # 失败 IntegrityError
TierTable.resolve(doc) -> tuple[bucket, TierParams]
    bucket 是 "type:<值>" | "epistemic:<值>" | "global"
    不处理 anchor；调用方先豁免

BudgetAwareTierPolicy(idle_days=30, strength_threshold=0.25, *, table=None, use_table=False)
make_policy(name, *, decay_lookup=None)
decay_lookup(candidate) -> tuple[float | None, float | None]   # (half_life, score_threshold)
```

`use_table=False` 或 `decay_lookup=None` 时不得读取表。

### 错误文案（不含配置值）

- `tier_decay must be a mapping`
- `tier_decay.enabled must be a boolean`
- `tier_decay.by_type must be a mapping`（`by_epistemic` 同形）
- `tier_decay.by_type key must be a non-empty string`（空串、纯空白、非字符串；不回显键）
- `tier_decay.by_type.<key> must be a mapping`
- `tier_decay.by_epistemic.<key> is not a tier_decay field`（四个枚举以外）
- `tier_decay.<path> is not a tier_decay field`（任何未定义字段，含 `half_life_day`、`default`）
- `tier_decay.by_type.<key>.half_life_days must be a positive finite number`
- `...idle_days must be a non-negative finite number`（`score_threshold` 同句）
- `...strength_threshold must be a finite number between 0 and 1`

布尔、字符串、null、NaN、无穷都走对应的「必须是某类数」那一句，不写传入值。整数（非布尔）当作有限数接受。键按排序后的顺序报第一处。

### `tiers plan` JSON

键：`schema`=`memfw-tier-plan/1`，`now`（aware ISO），`table_source`=`file|vault|none`，`would_cool`，`would_keep`，`baseline_would_cool`，`newly_cooled`，`newly_kept`，`by_bucket`，`exempt_anchor`。

前六个集合和 `exempt_anchor` 的形状是 `{"count": int, "ids": [升序]}`。`would_keep` 是 hot 非 stub 里既不降冷也不是 anchor 的 id。`newly_cooled` = 按表会降冷且按全局不会。`newly_kept` 相反。`by_bucket` 只含实际出现的非 anchor 档，每项 `{"bucket", "count", "would_cool"}` 三个整数语义的字段（`would_cool` 是该档里会降冷的条数），按 `bucket` 升序。anchor 不进 `by_bucket`。

成功时 stdout 是 `json.dumps(..., ensure_ascii=False, indent=2, sort_keys=True)` 加换行，stderr 不新增内容。失败时不打印半截 JSON。非法表让 `IntegrityError` 照 `tiers run` 一样冒出去（退出码 1，前缀 `IntegrityError:`）。`--table` 打不开或不是合法 YAML：`IntegrityError("tier_decay table is missing or unreadable")` 或 `IntegrityError("tier_decay table is not valid YAML")`，消息里不放路径、不放解析器原文。

人口：与 `tiers run` 相同，只看 hot、非 stub。cold 和 stub 不进任何计数。

## 4. 失败时怎么停

- 表非法：任何 `read_config()` 失败，和 `history_keep: -1` 同一条未捕获 `IntegrityError` 路径。删掉 `tier_decay` 即恢复。
- 表配错导致多降冷：`tiers run` 默认 dry-run；`tiers plan` 先看 `newly_cooled`。降冷仍走原来的 `update` + `cold_archive`，命中升温或手动迁回。
- `.pending.json`：`open_vault` 拒绝，不恢复。
- 只读命令中途不允许创建文件。自测对 vault 和临时 HOME 做文件清单比对。

## 5. 宪章 §2

| # | 原则 | 是否涉及 | 怎么满足 |
|---|---|---|---|
| 1 | 默认逐字节不变 | 涉及 | 无键或 `enabled` 不是 `true` 时，`tiers run` 和 decay 走原函数体。自测比对 stdout。T2 做全量金样 |
| 2 | 单一写入口 | 不新增 | `--apply` 仍是 `repository.update` + `cold_archive`。`plan` 不写 |
| 3 | 分层 | 涉及 | 新代码在 `memfw.tiers.table`。policies 只收 callable，不 import tiers。不改允许名单 |
| 4 | 小包 | 涉及 | 只动 memfw 核心这一个包 |
| 5 | 成熟开源 | 不涉及 | 不加依赖 |
| 6 | 安全关闭 | 涉及 | 非法表拒绝打开配置，不回落。错误不含配置值。沿用现有 `IntegrityError` 退出路径（含 rich traceback，这是 `history_keep` 的现状） |
| 7 | 嵌入指纹 | 不涉及 | |
| 8 | 评测诚实 | 不涉及 | 指标在 eval.md，本轮不跑 E 段 |
| 9 | 真相 | 涉及 | 表只在配置。不改 L0 Markdown，不改事件格式 |
| 10 | 写入所有者 | 不涉及 | 不新增写者，不加锁 |
| 11 | 作者不审自己 | 遵守 | 本轮只交分支。不合并 |

## 6. 测试

开发自测（不写 `tests/acceptance/add-tiered-decay-policy/`）：

- 表的每条拒绝路径一条单测。
- 配置键缺失不改变 `_validate_config_mapping` 的通过结果；坏表即使 `enabled: false` 也拒绝。
- `use_table=False` 时 `BudgetAwareTierPolicy.plan` 与改前同一夹具的 cooled id 相同；`use_table=True` 覆盖 spec 的 type / epistemic / 全局 / anchor / `--idle-days`。
- `decay_lookup=None` 时分数与原 `DecayPolicy` 相同；打开后 preference 半衰期 180、无 type 半衰期 30，60 天、strength 0.5、访问次数 0 时分数分别是 `0.5 * 2**(-60/180)` 和 `0.125`。
- `tiers plan`：计数、id 排序、非法表 stdout 为空、运行前后 vault 与临时 HOME 的文件清单和字节哈希不变，stdout/stderr 不含标题和正文标记。

定向：pytest 上述文件，Python 3.14 和 3.11。最后 py3.14 全量一次。已知计时抖动不当作回归：`test_b2_gitleaks_differential.py`、`test_m1_security_hardening.py` 的线性计时、`test_fix060_stepg_import_env.py`。

还没验证：测试者的验收套件、E 段合成 vault、真实 vault 计数。那些写「没跑」。

## 偏离

- policies 不 import `TierTable`。`make_policy(..., decay_lookup=)` 接收 `(half_life, score_threshold)` 的可选数对。这是分层约束，不是另一套查表规则。
- `choose_tier()` 不查表。它没有 type / epistemic。
- `hot_budget_pressure` 的排序和触发条件不读表。spec 只替换闲置天数、strength 阈值、半衰期和衰减分数阈值。压力降冷仍是第三条既有规则。
- `PolicyCandidate` 增加两个可选字段，否则衰减排序看不到 `type`。不写入 vault。
- `tiers plan` 在「vault 里有表但 enabled 为 false」时仍然按表预演（spec：不论 enabled）。`tiers run` 和 decay 这时走关闭态。
- 不调用 `open_sqlite_readonly`：这条命令不开 SQLite。
- 错误路径不新包一层 `BadParameter`。包一层会使退出码变成 2，和 `history_keep: -1` 的退出码 1 不一致。

## 五问

1. 问题：全局一套降冷/衰减参数会误伤长期记忆，也会放过短期问题。不改则 30 天一刀切。
2. 方案：可选顶层表，默认关，只换参数。不改数据结构，不把 policies 接到 tiers 上。
3. 步骤：校验在 `read_config`；执行在 `tiers run` 和 `forget_policy: decay` 的 `make_policy`；预演是新的只读命令。状态只在 YAML。
4. 失败：坏表让读配置失败；配错先 dry-run / plan。`.pending.json` 拒绝而不是恢复。
5. 测试：单测加关闭态 stdout 比对，加上最后一次全量。验收套件和评测没跑。

## 7. 第 2 轮（rev75，规划方裁决）

本轮只记录规划方对 I-1～I-4 与裁决 1～5 的约束。下列错误句是绑定文案。

### I-1

参数行在排序前拒绝非字符串键。消息是 `tier_decay.by_type.<key> key must be a string`（`by_epistemic` 同形：`tier_decay.by_epistemic.<key> key must be a string`）。不回显键。顶层和桶键的旧检查不变。

### I-2 / 裁决 3

先做整数范围判断，再 `math.isfinite`。超出 float 范围的整数（正或负，例如 `10**309`）走该字段原有的那一句（`positive finite` / `non-negative finite` / `between 0 and 1`），不保留大整数，不抛 `OverflowError`，不回显数字。float 范围内的整数（例如 `10**308`）仍按有限数接受。

### I-3

只改 `tiers plan` 这个命令边界。其它命令的 `_repo` / `read_config` 文案保持 v0.8.0。

- 不是 vault 的 `--root`：退出码仍是 2，stdout 空，stderr 不带该绝对路径。文案改为不带路径的 `Not a memfw vault; run memfw init first`（stderr 里反引号包住命令名）。pending 的原句没有路径，保持不动。
- `vault.yaml` 解析失败：退出码仍是 1，未捕获 `IntegrityError`，最后一行前缀 `IntegrityError:`，消息是 `Invalid vault configuration`，不拼接解析器原文，`from None`，不回显配置值。字段级 `IntegrityError`（例如 `idle_days` 非法）仍是退出码 1，带字段路径，不包成 `BadParameter`。
- 不要为了脱敏把字段错误的退出码改成 2。

### I-4 / 裁决 5

baseline、当前表、`by_bucket` 来自同一次读取的同一份 docs 和 access events。采集用事件日志的 size 与 `mtime_ns`（以及 pending 是否存在）做前后指纹；不一致就有限次重读；仍不一致就抛不带路径的 `IntegrityError`，消息是 `tier plan snapshot changed while reading`。预演零写入，不加锁。

### 裁决 1

评测「全局档不受影响」只在无 `hot_budget_pressure` 时要求与基线完全相同。有压力时降冷顺序允许变化，另记「压力下差异」（id 差集），只记录，不设门槛。`hot_budget_pressure` 仍不读表。

### 裁决 2

关闭态金样只比较已有命令在相同输入配置下的 stdout、stderr、退出码和 vault 字节。`memfw tiers --help` 多出 `plan` 一行是允许差异。用户新写进 `vault.yaml` 的 `tier_decay` 字节不在金样比较范围内。无键和 `enabled: false` 的已有执行路径仍要逐字节一致。

### 裁决 4

重复 YAML 键沿用 PyYAML `safe_load` 的后者覆盖，不单独拒绝。这与普通配置相同。`tier_decay.by_type.demo` 里两个 `idle_days` 时 `read_config` 只看到后一个。

（r3 补记，0.8.1 基线事实）0.8.1 起 `vault.yaml` 由有界快照读取器 `UniqueSafeLoader` 读取，任何层级的重复键都让 `read_config` 抛 `VaultYamlReadError: config_error`（退出码 1，不回显内容）；这是基线行为，本 change 没有改。所以 vault 里的 `tier_decay` 重复键现在是失败而不是后者覆盖。`tiers plan --table <文件>` 读表文件仍用 `yaml.safe_load`，重复键后者覆盖。两者不一致。规划方 2026-12-07 裁定：表文件也拒绝重复键，与 `vault.yaml` 同一校验，裁决 4 的「后者覆盖」作废（见下文 r3 第二步）。

## r3 rebase（2026-12-07，Claude 接手）

- 范围：把第 2 轮 `1b31642e` 的 13 个提交原样 rebase 到 `fe5e8882`，不改产品行为。冲突两处，都是文档/行号：`CHANGELOG.md`（`[Unreleased]` 段放到 `## [0.8.1] — 2026-12-03` 之上），`tests/docs_leak_allowlist.json`（CHANGELOG 允许行 528 → 534，`sha256_prefix` 不变）。`src/memfw/cli.py` 自动合并（0.8.1 新增 `_RootCLI` / `TYPE_CHECKING` 导入），range-diff 只有上下文变化。
- 0.8.1 基线变化带来的一处开发测试调整：`vault.yaml` 语法错误在 0.8.1 上是固定的 `VaultYamlReadError: config_error`（`IntegrityError` 子类），不再是 `IntegrityError: Invalid vault configuration…`。基线上的 `tiers run --dry-run` 同样如此（探针：退出码 1，stdout 空，不含标记串）。`tests/test_tier_decay_r2_plan_errors.py` 两条断言改成末行等于这一行，标记串和路径检查不变。字段级错误（`tier_decay.by_type.preference.idle_days`）仍是 `IntegrityError: <字段路径>`，未变。
- 关闭态金样（T2）在 `fe5e8882` 上重录：合成 vault 9 条记忆，`--now 2026-06-01T00:00:00Z`、`--id-seed claude-r3-seed`、`max_count 5`、`forget_policy: decay`；配置 4 种关闭态（无键、样例表 `enabled: false`、只有 `enabled: false`、`tier_decay: {}`）加 1 种对照（样例表 `enabled: true`）；命令 9 步：`tiers --help`、`tiers run --dry-run`、`tiers run --dry-run --idle-days 10`、`forget run --policy decay --dry-run`、`budget show`、`tiers run --apply`、`forget run --policy decay --apply`、`auto_enforce_on_write: true` 后 `add`（走 `enforce_budget`）、再 `tiers run --dry-run`。每步记 stdout、stderr、退出码和 vault 内每个文件的 sha256。
- 结果：基线在两个不同工作目录各录一次，JSON 逐字节相同（sha256 `03b5a486…6528172`）。r3 tip 在 py3.14 和 py3.11 上：4 种关闭态 × 8 个已有执行步骤全部与基线同输入逐字节一致；3 种 `tier_decay` 关闭态与基线「无键」也逐字节一致（`vault.yaml` 本身除外，输入不同）。唯一差异是 `tiers --help` 多一行 `plan`（裁决 2 允许）。对照组 `enabled: true` 在降冷和衰减步骤上有差异，说明比较能看出变化。录制脚本和数据随 r3 报告交给规划方（不进仓库，验收套件的金样仍由测试者在新基线上重录）。
- r3 第二步（规划方 2026-12-07 补充裁定）：`tiers plan --table <文件>` 读表文件改用 `vault.yaml` 的同一校验，不另写解析。`memfw.ports.vault_yaml_io.read_document` 里的「UTF-8 解码 + `unique_loader(..., allow_merge_overrides=True)` + 任何异常都记为 `config_unreadable`」抽成 `load_config_bytes()`，`read_document` 改为调用它，行为不变。`memfw.core.vault_yaml.load_vault_yaml_bytes()` 在它前面加同一个 1 MiB 上限，出错时抛同一个 `VaultYamlReadError`。CLI `_table_file` 最多读 `MAX_VAULT_YAML_BYTES + 1` 字节后交给它，文档形状仍由 `parse_tier_table` 校验。结果：表文件的语法错误、重复键（任何层级）、非 UTF-8 或超过 1 MiB，末行都是 `VaultYamlReadError: config_error`，退出码 1，stdout 为空，不回显标记串和路径。文件不存在或读不了时，仍报 `IntegrityError: tier_decay table is missing or unreadable`。关闭态不读表文件，金样不受影响（重录比对见报告）。

