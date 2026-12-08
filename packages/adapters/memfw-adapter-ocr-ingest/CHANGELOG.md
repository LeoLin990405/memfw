# Changelog — memfw-adapter-ocr-ingest

本包（以及它依赖的 `memfw-mcp-stdio`）属于 change `add-ocr-note-ingest`，目标版本 memfw 0.8.2，尚未发布。

## [0.1.0] — 未发布

### Fixed（r2 修复轮，审计 claude-082-audit-ocr）

- I-1：approve 在笔记、附带文件有任何改动之前写发布标记 `.publish-<id>.json`（未完成），并把旧笔记、旧附带文件备份在候选根。顺序是：标记 → 备份 → `local-private` 过渡附带文件 → 笔记 → 最终附带文件 → 账本（提交点）→ 移走候选 → 删备份 → 删标记。进程在任何一步被杀，catalog 都不会把笔记按比新旧版本更松的 privacy 列出。下一次 approve 已提交的只收尾；未提交的先对发布前状态做 Q-A10 检查，恢复成发布前的字节，再完整重新发布；对不上的字节仍以 `publish_conflict` 停下、不写任何东西。
- I-2：候选有未完成的发布时，reject 以 `error: publish_in_progress`（退出码 1）拒绝，不写任何东西。
- M-1：候选 id 必须等于 frontmatter `source_sha256` 的前 16 位，否则 `invalid_candidate`；凡是替换已有笔记，结果都带 `replaces`；中断恢复也先做 Q-A10 检查。
- M-2：README 第 1 步去掉 `--no-deps`，在干净的 py3.11 venv 里能装上并运行。
- M-5：`--job-timeout`、`--poll-seconds` 超过 `threading.TIMEOUT_MAX` 报 `invalid_config`（退出码 2）；超出 64 位的 JSON-RPC 错误码不写进错误行；超过 64 位数字的 JSON 整数解码为 null，不再让整条回包被当成噪声丢掉。
- M-6：`pdf_info` 缺 `words_per_page` 报 `bad_tool_result`，不再回退到 `recommendation`。
- M-7：`--server-command` 之后的参数原样交给服务，包括字面的 `--`。

### Known issues（本轮没修，待规划方裁定或后续处理）

- 新原因词 `publish_in_progress` 和已有的 `source_changed`、`invalid_ledger`、`file_not_found`、`unreadable_file`、`invalid_config`、`internal_error` 还不在 spec 的原因词列表里（审计 M-10）。I-1 的恢复流程、发布标记与备份的格式、候选根的信任边界也还没写进 spec。
- 信任边界（审计 M-1 的残留）：候选根里的候选、账本、发布标记和备份都可以被 agent 改写。approve 只核对它们是否自洽，防不住能任意改写候选根的 agent；这样的 agent 本来也能直接写 notes 根。
- I-1 的一个边界情况：一条路径以前被批准过，之后笔记被人删掉，又有新的发布落到同一路径并在提交点前中断。这时恢复按「人改过」处理，以 `target_modified` 停下；人删掉这份半发布的笔记后，再跑 approve 即可。
- 一个发布在提交点前中断后，如果人想改成拒绝，只能先跑 approve 完成发布，再手动处理；reject 只拒绝，不回滚。
- 中断恢复要求重试时 `--dest` 和原来一致，否则报 `publish_conflict`。
- 审计 M-3：非轮询的 RPC（pdf_info、pdf_text、ocr_image、ocr_submit）超时上限沿用 `max(30, job_timeout)`，默认 7200 秒；超时报 `job_timeout tool=<工具>`。initialize 超时报 `job_timeout` 但不带工具名。同步的 `ocr_pdf`、`ocr_image` 可能确实要跑很久，缩短时限需要规划方给数。
- 审计 M-4：服务的 setsid 子孙进程如果继承了 stdout，add 会一直挂住。只读看过真实服务的源码，它不 setsid。
- 审计 M-8：add 会把已有候选根的权限 fchmod 成 0700，spec 只规定了新建时用 0700。
- 审计 M-9：只要有一个 candidate.json 坏了，整个 list 就以 `invalid_candidate` 失败。
- 审计 M-11：slug 按码点截到 80 个字符，没有字节上限。80 个 4 字节字符会得到 323 字节的文件名，在 255 字节上限的文件系统上会失败（没在 Linux 上实测）。
- 审计 M-12：一是替换前重读签名和 `os.replace` 之间还有微秒级的竞争窗口；二是 `os.link` 报 ENOTSUP 或 ENOSYS 时，会退回到会覆盖的 `os.replace`。
- 审计 M-13：OCR 正文先写在 `$TMPDIR/memfw-ocr-work-*`（0700）。正常结束会删，被 SIGKILL 时会残留。
- 审计 M-14：验收套件夹具里的 `os.killpg` 在 macOS 上对僵尸进程会返回 EPERM，高负载下偶发失败。这要由验收作者改套件，并重算 MANIFEST。
