# add-native-hooks 设计

实际基线 `f30ab40c64db663fe5bb44bb0204da61d597309e`，含 `extend-memory-context` 的 phase 接口。该分支交付 ADR-engine-03 的生命周期钩子命令和配置示例。三份声明的本机实装仍待 L0 核对。

## 调用与存储

```text
agent hook -> memfw hook -> 校验参数与解析会话标识
                              |-> start/closing -> 只读 Runtime -> 整段纯文本
                              |-> ingest -> 状态目录的请求文件
                              `-> 失败 -> 固定原因词、可选提示、尽力记录
维护者 -> memfw hook capabilities/print-config -> 可选适配器 -> 声明与示例
```

- CLI 用与 Fleet MCP 相同的 app 校验函数。clearance 固定从 `public,shared` 收窄，且始终传 `policy="strict"`。会话引用按原始字符串和 `SESSION_REF_RULE` 校验。可选 stdin 读取有独立时间上限和长度上限。stdin 最多用掉剩余操作预算的一半，超时或非法输入按缺失处理。
- `session-start`、`closing` 读一份本机 `vault.yaml` 快照，经内部 `Runtime.memory_context(v=2, phase=…, record_metering=False)` 组装。MCP 和其他现有 Runtime 调用保留默认 `True`，保留原有组装入口与参数。配置快照和隐私字段是否存在经 Runtime 的已有准入入口传给 catalog 契约。
- 钩子构造只读 Repository。文件经目录描述符和 `O_NOFOLLOW` 打开，只读取没有其他硬链接的常规文件。钩子不用可写的 vault 打开流程、MCP 设置解析、召回外部服务、索引重建或缓存写入。外部 lifecycle 索引按不可读处理。收尾可读取已提交的 SQLite usage 证据。usage 文件经无链接的描述符路径读取，最多保留 64 MiB 的 SQLite 内存快照。使用内存连接避免建 WAL/SHM。存在活动侧文件、文件过大或读取时发生变更时省略证据。已 checkpoint 的 WAL 格式只在内存副本中转换格式字节。读取历史信号与写入本次调用的计量独立。
- 开场用 phase 的默认槽。渲染转义正文的注释分隔符，过滤控制字符，用 UTF-8 字节计量，同时预留结束与截断标记。预算不足时删掉尾部整项。收尾只读 writeback 的公开字段。
- 写入只涉及状态目录。degraded JSONL 的逻辑追加和裁剪在共享文件锁内完成。入队在同一锁内核对容量和现有请求，通过同目录临时文件和原子替换提交。队列最多 200 个请求，重复请求使用相同文件名，只刷新时间。JSONL 保留最近 1000 行。队列与状态目录的写者为三个运行时钩子命令，消费者留给 `wire-hook-ingest-queue`。
- 主包提供 `memfw hook`。`capabilities`、`print-config` 才延迟加载 `memfw-adapter-agent-native`。适配器未安装时，这两个工具命令返回 2 / `adapter_missing`。运行时不依赖该发行包。仅 `capabilities --extra-declarations-dir` 可加载临时测试声明，该目录无法进入配置生成路径。

## 超时与恢复

线程超时无法终止卡住的工作，解释器也可能等线程退出。子进程可以终止，但增加启动开销，且 ingest 的契约禁止启动子进程。本机 CLI 选择在 Python 主线程用 POSIX 单调时限和 `ITIMER_REAL`。加载 Python 依赖使用外部墙钟允许的启动时间，参数处理、读取、组装和渲染共享规定的超时预算。超时异常会越过常规业务异常处理并释放持有的资源。先完成口径校验、读库、渲染，再输出整段，不把组装中的内容写入 stdout。元数据记录和输出各有短时限，以便超时回报仍可发出。系统 I/O 及 OS 调度仍受平台限制。

运行时原因码为封闭集合。stderr 与日志只记录原因码和允许的元数据，运行时命令返回 0。状态目录不可用时跳过元数据记录，原始原因照常输出。并发锁短时间无法获得时，入队报告 `internal`，可由下一次显式调用重试。原子替换保护进程级的一致性，未承诺断电持久性。若输出接收端停止读取，已经写入的数据无法撤回。钩子仍尽力发出纯原因码、记录 degraded 并退出 0。使用者可从 agent 配置中删除 hook 并恢复原有流程。

## 宪章 §2

| 原则 | 本变更做法 |
| --- | --- |
| 1. 默认逐字节不变 | 唯一默认输出变化是顶层 help 多一个 hook 条目。Runtime 与 MCP 保持原有默认参数。D9 比较基线与交付版本的 CLI help、MCP 清单和三个阶段调用样例。 |
| 2. 单一写入口 | 只读 Repository 供组装，不开写锁、不恢复 WAL、不计量。入队只写请求元数据，入库仍由已有流程和后续消费者决定。 |
| 3. 分层 | CLI、状态、组装分别声明层级。架构豁免表保持原样。组装从已有 Runtime 和 ports 取契约，适配器无 Runtime 依赖。 |
| 4. 小包和契约 | 运行时 CLI 随主包，三份能力声明和模板随可选适配器。提交按职责归组，交付分支包含两者。 |
| 5. 成熟依赖 | 文件操作与计时用标准库。能力表复用 PyYAML，适配器固定依赖版本。 |
| 6. 安全关闭 | 校验身份、路径和 clearance，默认不传 private 内容。固定原因词避免输出异常、路径及正文。队列和日志拒绝不安全目的地。 |
| 7. 嵌入版本一致 | 钩子不调用嵌入或外部召回。不改原有指纹判断。 |
| 8. 评测诚实 | 开发自测验证确定性契约。三规模延迟、任务质量和 L4 会话指标由评测与试点另行采集。 |
| 9. 唯一权威来源 | Markdown 与现有隐私判定是上下文来源。usage、终端文本和 degraded 是派生数据。能力声明以随包 YAML 为准。 |
| 10. 单一写者 | Repository 的 vault 写路径未纳入 hook。钩子只写状态目录，使用私有文件、目录描述符及固定锁串行化替换和容量检查。 |
| 11. 作者与审查分开 | D9 使用全新上下文由非作者审查。集成和合并仍按宪章以经审查与 gate 的 SHA 为准。 |

## 保守解释

- 三份能力声明按规格标为 L3、`verified: false`。默认配置只建议开场。Gemini CLI 的 JSON stdout 封装和实际版本接法待 L0 和后续 change。
- 明确提供的空白 `--root` 按 `bad_args`。没有命令行值和环境值时，两个组装命令按 `no_vault`。入队允许无 root，仅据显式 root 或 `MEMFW_ROOT` 排除 vault 路径。
- stdin 恰好到达 64 KiB 时用一字节探测超长，送入 JSON 解码的仍不超过 64 KiB。无法在预算内确认完整文档时视为会话缺失。
- 拒绝把 `.agents`、`.claude`、`.codex`、`.gemini` 目录及其后代当作状态目录或 vault。显式 `privacy: null` 是未知隐私，旧 vault 的默认 clearance 规则不能使其可见。
- 运行时和维护工具退出码按 spec 区分。状态目录不安全、锁竞争或记录不可写时，原因词输出不因记录失败而重复。
