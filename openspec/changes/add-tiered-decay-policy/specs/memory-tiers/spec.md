# spec delta: memory-tiers（add-tiered-decay-policy）

只用编造数据。所有 id、标题、正文都由测试自己造（例如 `mem-pref-a`、标题 "Synthetic preference A"）。

术语：
- 「降冷判定」：`memfw tiers run` 的计划（`cooled_ids`），以及新命令 `memfw tiers plan` 的 `would_cool`。
- 「衰减排序」：`forget_policy: decay` 时，`memfw` 预算执行（`enforce_budget`）里的淘汰顺序和每条的 `decay_score`。
- 「全局参数」：闲置天数 = `--idle-days`（默认 30）；strength 阈值 0.25；半衰期 30 天；衰减分数阈值 0.20。
- 测试时钟：`memfw --now <ISO-8601>` 全局选项（v0.8.0 已有）。

## ADDED Requirements

### Requirement: 分档表的配置入口
`vault.yaml` SHALL 接受可选的顶层键 `tier_decay`，形状：
- `enabled`：布尔，缺省 `false`；
- `by_type`：映射，键是 `type` 字符串（按原样精确匹配，区分大小写），值是一个参数项；
- `by_epistemic`：映射，键只能是 `experience`、`fact`、`judgment`、`inference`，值是一个参数项。

`by_type`、`by_epistemic` 均可缺省（等同空映射，该维直接回落到下一级）；写成 `null` 或非映射值属于非法配置（规划方裁定 Q2）。

参数项的字段都可选，缺的字段取全局参数：
- `half_life_days`：有限正数；
- `idle_days`：有限非负数；
- `score_threshold`：有限非负数；
- `strength_threshold`：0 到 1 之间（含两端）。

没有 `tier_decay`，或 `enabled` 不是 `true` 时，系统 SHALL 完全按全局参数工作，所有命令的 stdout、stderr、退出码、vault 文件和 `events.jsonl` 与开发基线提交逐字节一致。

#### Scenario: 不配置时金样一致
- GIVEN 一个合成 vault（含 anchor、`type: preference`、`type: open-question`、`epistemic: fact`、无 type 的记忆各若干，访问时间各不相同），`vault.yaml` 里没有 `tier_decay`
- WHEN 用固定 `--now` 依次运行 `memfw tiers run --dry-run`、`memfw tiers run --apply`，以及配置 `forget_policy: decay` 和一个会超出的 `max_count` 后的预算执行
- THEN 每条命令的 stdout、退出码，以及运行后的 `memories/`、`events.jsonl`，与在开发基线提交上录制的金样逐字节一致

#### Scenario: enabled 为 false 时等同不配置
- GIVEN 同一个 vault，`tier_decay` 写了完整的样例表但 `enabled: false`
- WHEN 运行上一场景的同一组命令
- THEN 结果与上一场景的金样逐字节一致

### Requirement: 查表顺序
`enabled: true` 时，对每条非 anchor 记忆，系统 SHALL 按下面的顺序取参数，取到第一个命中的参数项就停：
1. `layer` 是 `anchor`，或 `anchor` 字段非空：豁免，不降冷、不参与衰减排序（与现状一致）；
2. `by_type[<该记忆的 type>]`；
3. `by_epistemic[<该记忆的 epistemic>]`；
4. 全局参数。

命中的参数项里没写的字段 SHALL 取全局参数。表只改变「用哪组参数」，判定公式本身不变：闲置天数 ≥ `idle_days` 或 strength ≤ `strength_threshold` 时降冷；衰减分数沿用现有公式，只把半衰期和阈值换成命中项的值。

`memfw tiers run --idle-days N` 只改全局参数里的闲置天数；命中表项且写了 `idle_days` 的记忆按表项。

#### Scenario: type 命中
- GIVEN `enabled: true`，`by_type.preference: {idle_days: 150}`；记忆 P（`type: preference`）闲置 100 天，记忆 N（无 type）闲置 100 天
- WHEN 运行 `memfw --now <固定时间> tiers run --dry-run`
- THEN `cooled_ids` 含 N、不含 P

#### Scenario: type 优先于 epistemic
- GIVEN `by_type.preference: {idle_days: 150}`、`by_epistemic.fact: {idle_days: 10}`；记忆 Q 同时有 `type: preference` 和 `epistemic: fact`，闲置 40 天
- WHEN 运行 `tiers run --dry-run`
- THEN Q 不在 `cooled_ids` 里（按 type 取 150 天）

#### Scenario: epistemic 回落
- GIVEN `by_type` 里没有 `custom-x`，`by_epistemic.judgment: {idle_days: 10}`；记忆 J（`type: custom-x`、`epistemic: judgment`）闲置 20 天
- WHEN 运行 `tiers run --dry-run`
- THEN J 在 `cooled_ids` 里

#### Scenario: 全局回落
- GIVEN 样例表；记忆 F（`epistemic: fact`，无 type）闲置 29 天，记忆 G（`type: unknown-y`）闲置 31 天
- WHEN 运行 `tiers run --dry-run`
- THEN F 不在、G 在 `cooled_ids` 里（都按全局 30 天）

#### Scenario: 快速档
- GIVEN 样例表；记忆 O（`type: open-question`，带合法的 `open_question` 块）闲置 20 天
- WHEN 运行 `tiers run --dry-run`
- THEN O 在 `cooled_ids` 里；不配置表时同一 vault 上 O 不在

#### Scenario: anchor 豁免
- GIVEN 样例表外加 `by_type.anchor-test: {idle_days: 0, strength_threshold: 1}`；记忆 A 是 `layer: anchor` 且 `type: anchor-test`，闲置 400 天
- WHEN 运行 `tiers run --dry-run`、`tiers run --apply`，以及 `forget_policy: decay` 超预算的预算执行
- THEN A 始终不在 `cooled_ids`、不被淘汰，tier 仍是 hot

#### Scenario: 半衰期改变衰减排序
- GIVEN `forget_policy: decay`、`max_count` 比记忆数少 1；样例表；记忆 P（`type: preference`）和 N（无 type）strength 都是 0.5、都 60 天没访问、访问次数都是 0，其余记忆都很新
- WHEN 用 dry-run 方式运行预算执行
- THEN N 排在 P 前面被选中淘汰；N 的 `decay_score` 等于 0.125（半衰期 30），P 的等于 `0.5 × 2^(-60/180)`（保留 6 位有效数字比较）

#### Scenario: --idle-days 只改全局
- GIVEN 样例表；记忆 P（`type: preference`）闲置 100 天，N（无 type）闲置 50 天
- WHEN 运行 `tiers run --dry-run --idle-days 60`
- THEN N、P 都不在 `cooled_ids`

### Requirement: 非法配置的报错
`tier_decay` 里出现下列情况时，读取 `vault.yaml` 的命令 SHALL 按现有非法配置的同一种方式失败（与 `history_keep: -1` 的失败方式相同：同一个退出码；stderr 末行（终端折行还原后）同为 `IntegrityError: <字段路径> …`；stdout 为空。规划方裁定 Q3），错误信息 SHALL 指出出错字段的路径（例如 `tier_decay.by_type.preference.idle_days`），SHALL NOT 回显配置值：
- `tier_decay` 不是映射；`enabled` 不是布尔；`by_type` / `by_epistemic` 不是映射；
- 参数项不是映射；
- 数值字段是布尔、字符串、null、NaN、无穷，或超出上面的范围（负数、`half_life_days: 0`、`strength_threshold: 1.5`）；
- `by_epistemic` 出现四个枚举以外的键；
- 任何层级出现未定义的字段（例如 `half_life_day`、`tier_decay.default`）；
- `by_type` 的键是空串或纯空白。

#### Scenario: 负数
- GIVEN `tier_decay: {enabled: true, by_type: {preference: {idle_days: -1}}}`
- WHEN 运行 `memfw tiers run --dry-run`
- THEN 退出码与同一命令在 `history_keep: -1` 时相同，stderr 含 `tier_decay.by_type.preference.idle_days`，不含 `-1`

#### Scenario: 非数字
- GIVEN `half_life_days` 分别为 `"30"`、`true`、`null`、`.nan`、`.inf`
- WHEN 运行 `memfw tiers run --dry-run`
- THEN 每种都按上一场景的方式失败

#### Scenario: 未知字段
- GIVEN 分别写 `by_type.preference.half_life_day: 30`、`tier_decay.default: {}`、`by_epistemic.opinion: {}`
- WHEN 运行 `memfw tiers run --dry-run`
- THEN 每种都失败，stderr 指出出错字段的路径

#### Scenario: enabled 为 false 也校验
- GIVEN `enabled: false`，但 `by_type.preference.idle_days: -1`
- WHEN 运行 `memfw tiers run --dry-run`
- THEN 同样失败（关着也不接受坏表，避免打开时才暴露）

### Requirement: 只读的分档预演命令
系统 SHALL 提供 `memfw tiers plan --json [--table <文件>] [--idle-days N] [--root <vault>]`：
- 表的来源：给了 `--table` 时读该文件（YAML，内容与 `tier_decay` 段同形，`enabled` 字段忽略），按与 vault 配置相同的规则校验；没给时读 vault 的 `tier_decay`（不论 `enabled`）；两者都没有时只算全局参数。
- 输出一个 JSON 对象，键至少有：`schema`（`"memfw-tier-plan/1"`）、`now`、`table_source`（`"file"`、`"vault"`、`"none"`）、`would_cool`、`would_keep`、`baseline_would_cool`、`newly_cooled`、`newly_kept`、`by_bucket`、`exempt_anchor`。
  - `would_cool` / `would_keep` / `baseline_would_cool` / `newly_cooled` / `newly_kept`：`{"count": <整数>, "ids": [<id 升序>]}`；baseline 指只用全局参数时的结果；`newly_cooled` = 按表会降冷、按全局不会；`newly_kept` 反之。
  - `by_bucket`：列表，每项 `{"bucket": "type:<值>" | "epistemic:<值>" | "global", "count", "would_cool"}`，按 bucket 字符串升序。
    - 只列至少有一条成员的 bucket，没有命中任何记忆的表项不出现；
    - anchor 不进任何 bucket，只计入 `exempt_anchor`；
    - 「升序」指码点升序（`epistemic:` < `global` < `type:`），因此 `Σ by_bucket.count = would_cool.count + would_keep.count`（规划方裁定 Q6）。
  - `exempt_anchor`：`{"count", "ids"}`。
- 只统计 hot、非 stub 的记忆（与 `tiers run` 的对象相同）。
- 命令 SHALL NOT 写 vault 里的任何文件（含 `events.jsonl`、`events.state.json`、`.memfw.lock`、索引），SHALL NOT 在 vault 内外新建任何文件，SHALL NOT 输出正文、标题、路径。
- 表非法时按上一条需求失败，退出码非零，stdout 不输出半截 JSON。

#### Scenario: 计数和 id
- GIVEN 上面「type 命中」「快速档」两个场景的合并 vault，`--table` 指向样例表
- WHEN 运行 `memfw --now <固定时间> tiers plan --json --table <样例>`
- THEN `newly_kept.ids` 含 P，`newly_cooled.ids` 含 O；`would_cool.count + would_keep.count + exempt_anchor.count` 等于 hot 非 stub 记忆总数

#### Scenario: 只读
- GIVEN 一个合成 vault，记下 vault 目录下每个文件的字节哈希、mode 和 mtime，以及 vault 目录本身和测试 HOME 下的文件清单
- WHEN 运行 `memfw tiers plan --json`（分别带和不带 `--table`）
- THEN 运行前后这些记录完全相同，没有新文件，也没有被删掉的文件

#### Scenario: 不泄漏正文和标题
- GIVEN 记忆的标题和正文里各埋一个合成标记串
- WHEN 运行 `memfw tiers plan --json`
- THEN stdout 和 stderr 都不含这两个标记串，也不含 vault 的绝对路径

#### Scenario: 非法表文件
- GIVEN `--table` 指向一个 `idle_days: -1` 的文件
- WHEN 运行 `memfw tiers plan --json --table <它>`
- THEN 退出码非零，stderr 指出字段路径，stdout 为空

## 规划方补充（2026-12-07，tiered r3 rebase 到 0.8.1）
- `tiers plan --table <文件>` 读取表文件时 SHALL 与 `vault.yaml` 用同一校验：YAML 语法错误或重复键一律按非法配置失败（与 0.8.1 读取 `vault.yaml` 一致：stderr 末行 `VaultYamlReadError: config_error` 或 `IntegrityError: <字段路径> …`，退出码同 `history_keep: -1`），不再「后者覆盖」。裁决 4 的「后者覆盖」前提随 0.8.1 作废。
