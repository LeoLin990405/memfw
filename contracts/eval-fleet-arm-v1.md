# fleet 对照臂契约 v1 (`eval-fleet-arm-v1`)

状态：规范。实现必须遵守本契约，不得反过来改契约迁就某一次分数。

本契约在 `eval-baseline-v1` 上加一路只读的 fleet CLI，并和 memfw 召回内核做配对。打分公式仍是 `eval-tool-v1` 和 `stale-conflict-scoring-v1`。不写 `--backend` 时仍是词面后端。`--backend kernel` 的行为不变。

---

## 1. 要解决的问题

替换计划的影子对比需要同一批题上的两边：fleet 的 `recall` 或 `search`，以及 memfw 的新内核。本契约只定义评测工具怎么取这两边、怎么对齐 id、怎么报是否达到「结果」第 3 条。它不安装影子钩子，不打开线上服务，也不改 `src/memfw`。

---

## 2. 两路

`python -m eval.tool run --backend fleet` 使用 `eval.tool.fleet.FleetPair`。

- 带 `fleet` 的路只调用 CLI。`fleet` 只能是 `recall` 或 `search`。这条路的 memory、bm25s、qdrant 都必须是 false，也不能开 multihop。
- 另一路没有 `fleet`，走 `eval-baseline-v1` 的内核。一次运行必须正好是这两条路，否则拒绝。
- `recall` 的参数是问句和 `--limit 20`。`search` 的参数是问句和 `--max-tokens 2000`。不传会改库的子命令。
- 进程参数由重复的 `--fleet-arg` 给出，原样放在子命令前面。值如果以 `-` 开头，要写成 `--fleet-arg=-m` 这种等号形式，否则会被当成工具自己的选项。不写 `--fleet-arg` 就拒绝，避免默认落到某个已安装的客户端。
- 参数基名是 `memfw-fleet` 时，必须同时给 `--fleet-live`，否则拒绝并且不启动子进程。公开演示不使用这个开关。
- 演示用的替身是 `python -m eval.tool.fake_fleet`。它读环境变量 `EVAL_FLEET_BANK`（工具会把它设成 `--bank`），用词面重叠模拟排序，不打开套接字。真实客户端忽略这个变量，仍用它自己的配置。因此替身和真实客户端不能靠这个变量互换数据源。

工具把 CLI 的标准输出当成一个 JSON 对象。`results` 里的一行按下述顺序对上题库文档 id：`eval_id`、`id`、`key` 里第一个冒号之后的部分、`path`。对上的行保留 CLI 的顺序，并标上题库里的现状。对不上的行不进命中，这一题记一次 `fleet_unmapped`。

空的合法结果不是降级。下面这些才记降级，其他通道照常打分：

- 进程起不来、超时、退出后没有 JSON、`ok` 为 false、没有 `results` 数组：`fleet_unavailable`
- 顶层 `degraded` 里的源名字：`fleet_<名字>`
- `retrieval_health.mode` 为 `degraded` 或 `fallback` 时，抄它的原因码并加上 `fleet_` 前缀；没有可抄的码就记 `fleet_degraded`

原因码只接受固定形状的短字符串。问句、标题、路径和片段不进入 summary。

---

## 3. 配对和门槛

`summary.schema` 是 `eval-fleet-arm-v1`。除了原有的 hit@10、分来源、记得对不对、p50/p90、降级和精确 McNemar，还写：

- `exclusive.kernel_only`：内核总 hit@10 为 1 且 fleet 为 0 的题数。summary 里只写这个非负整数，不写题号。
- `exclusive.fleet_only`：fleet 总 hit@10 为 1 且内核为 0 的题数。summary 里只写这个非负整数，不写题号。
- `gate.criterion` 固定为 `result-3`
- `gate.hit_at_10`：内核的总 hit@10 不低于 fleet 为 `pass`，否则 `fail`。相等算不低于
- `gate.latency`：比较的是两边 `timing_ms.retrieve` 的 p50。不给 `--latency-ratio` 时为 `target_unset`。给了比值 R（0 以上、1 以下或等于 1）时，内核 p50 小于 fleet p50，并且小于或等于 fleet p50 乘以 R，才是 `pass`
- `gate.met`：命中和延迟都是 `pass` 才为 true。延迟目标未登记时 `met` 为 false

这个比值必须在看见本次分数之前由调用方给定。演示不传它。历史题集上的命中计数不是本次运行的输入，工具不读取那批题。

`--out` 仍写 `manifest.json`、`summary.json`、`items.jsonl`。后一份不进版本库。题号名单不进入 summary、manifest 或标准输出。名单只能从 items.jsonl 还原：同一题号上，内核那一路 hit_at_10 为 1 且 fleet 那一路为 0 的题号（排序后）即 kernel_only，反过来即 fleet_only。私人题库的 items.jsonl 不公开、不提交。manifest 的适配器多一行 `fleet-cli`，`projection_version` 只含可执行文件的基名，不含目录。`embed_fingerprint` 为 `none`。

默认 split 仍是 dev。`fit_arm_weights` 仍拒绝非 dev。换 `--bank` 就换题库，命令的其余部分不变。
