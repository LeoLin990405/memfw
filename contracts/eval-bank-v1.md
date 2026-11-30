# 公开评测题库契约 v1 (`eval-bank-v1`)

状态：规范。实现必须遵守本契约，不得反过来改契约迁就代码。

本契约定义 **可放进公开仓库的合成题库** 的题目格式、版本号，以及 held-out 的固定切分。它不定义打分公式；打分见 `stale-conflict-scoring-v1.md`。

私人题库（从真实记忆、真实笔记、真实会话里挖出来的题）不归本契约。本契约的题面、金标、vault、笔记树和会话库必须全部是编造的。

---

## 1. 要解决的问题

没有固定格式时，同一道题可以写成两套字段，held-out 可以用随机数切，公开仓库里也可能混进真实主机名、路径、人名或笔记标题。本契约把这三件事定死：字段、切分、公开边界。

---

## 2. 题库版本

- 格式名是 `eval-bank-v1`。字段增减必须升版本，不能悄悄加必填字段。
- 一份具体题库还有自己的 `bank_version` 字符串。本轮公开合成题库的版本号是 `public-synthetic-v1`。
- `bank_version` 写在题库根目录的 `manifest.json` 里，不写进每一道题。
- 题目文件是 UTF-8、无 BOM、只用 `\n` 换行的 JSONL。一行一道题，文件以换行结尾，中间没有空行。

`manifest.json` 至少包含：

```json
{
  "schema": "eval-bank-v1",
  "bank_version": "public-synthetic-v1",
  "seed": 20261123,
  "questions_sha256": "<questions.jsonl 的 sha256，小写十六进制>"
}
```

`seed` 是生成脚本使用的整数种子。重新运行脚本必须得到同一批字节。`questions_sha256` 必须等于 `questions.jsonl` 原始字节的 sha256，小写十六进制。不一致时 `load_bank` 在解析题目之前抛 `ValueError("questions_sha256")`。

---

## 3. 题目对象

每道题是一个 JSON 对象，**恰好**有下面这些键，不能多也不能少：

| 键 | 类型 | 含义 |
| --- | --- | --- |
| `id` | string | 题号。正则 `^[a-z]+-[0-9]{4}$`。全库唯一 |
| `category` | string | `alias`、`stale`、`conflict`、`superseded`、`ordinary` 之一 |
| `query` | string | 问句。去首尾空白后长度 1 到 400。不含控制字符 |
| `intent` | string | 与 `category` 一一对应，见下表 |
| `gt_memory` | list[string] | 当前应命中的记忆 id，可为空列表 |
| `gt_notes` | list[string] | 当前应命中的笔记 id，可为空列表 |
| `gt_conversations` | list[string] | 当前应命中的会话 id，可为空列表 |
| `gt_old` | list[string] | 已经过时、冲突或被取代的旧 id，可为空列表 |
| `tags` | list[string] | 至少一个标签。每个标签匹配 `^[a-z0-9:-]{1,40}$` |

`intent` 对照表：

| category | intent | 题面在问什么 |
| --- | --- | --- |
| `alias` | `alias` | 问句里只有别名，金标用规范名 |
| `stale` | `staleness` | 旧说法曾经成立，现在已经过时 |
| `conflict` | `conflict` | 两条说法互相矛盾，只有新的那条算现状 |
| `superseded` | `supersede` | 旧记录被明确取代 |
| `ordinary` | `lookup` | 普通查找，没有旧记录 |

其他规则：

1. 三个 `gt_*` 当前列表并起来至少有一条。`alias` 和 `ordinary` 的 `gt_old` 必须是空列表。`stale`、`conflict`、`superseded` 的 `gt_old` 必须至少有一条。
2. 同一道题里，四个列表中的 id 互不重复。
3. 列表里的每一项都是非空字符串，比较时不做大小写折叠、不去空白以外的规范化。加载时两端空白算作非法 id。
4. id 前缀：
   - 记忆：`mem:`，后接 `^[a-z0-9]+(?:-[a-z0-9]+)*$`
   - 笔记：`kh:`，形状 `kh:catalog/<slug>.md#<Heading>`。`<slug>` 匹配 `[a-z0-9-]+`。标题是一行 Markdown `# <Heading>`，标题不含 `#`
   - 会话：`conv:<app>:<session>@<offset>`。`app` 和 `session` 匹配 `[a-z0-9-]+`，`offset` 是十进制非负整数
5. `gt_memory` 只能放记忆 id。`gt_notes` 只能放笔记 id。`gt_conversations` 只能放会话 id。`gt_old` 可以是这三种里的任何一种。
6. 问句里不得出现 `mem:`、`kh:`、`note:`、`conv:`，也不得出现 `split` 这个键。切分不是题目字段。谁把 `split` 写进题目，校验器拒绝，原因码 `split_field_forbidden`。
7. 标签里必须包含与类别同名的那个标签：`alias`、`stale`、`conflict`、`superseded` 或 `ordinary`。
8. `alias` 题的问句必须包含该题登记的别名短语，并且不得包含规范名里的任何一个词（按空白切分、不区分大小写）。这条只由 `load_bank` 执行。`validate_question` 看不到 `aliases.json`，不执行这条。短语不在问句里抛 `ValueError("alias_missing")`；问句含规范名的词抛 `ValueError("alias_leaks_canonical")`。

校验失败抛 `ValueError`，消息就是原因码，不打印问句、金标或原文。`validate_question` 的原因码只允许：`not_object`、`split_field_forbidden`、`missing_field`、`unexpected_field`、`invalid_id`、`invalid_category`、`invalid_intent`、`invalid_query`、`query_mentions_id`、`invalid_field_type`、`invalid_gold_id`、`duplicate_gold_id`、`missing_gold`、`missing_old`、`unexpected_old`、`invalid_tags`、`missing_category_tag`。

---

## 4. held-out 切分

切分是题号的纯函数，不用随机数，也不读题面。

```text
material = "eval-bank-v1:" + id
digest   = sha256(material 的 UTF-8 字节).hexdigest()
held-out 当且仅当 int(digest 的前 8 位十六进制, 16) < 0x4CCCCCCC
否则为 dev
```

`0x4CCCCCCC / 2^32 = 0.3`。阈值本身算 `dev`：条件是严格小于。

公开合成题库 `public-synthetic-v1` 在这个函数之下，每一类恰好 30 题，其中恰好 9 题 held-out、21 题 dev。凑满的方法是按扫描序号构造候选题号，被函数分进哪一桶就收进哪一桶，某一桶满了就跳过，直到两类都满。跳过的题号不出现在题库里。因此「30%」是这一版题库的计数性质，切分规则本身仍然只是上面的阈值。`load_bank` 对任何 `bank_version` 等于 `public-synthetic-v1` 的题库都检查：每一类恰好 30 题，否则 `ValueError("category_count")`；其中恰好 9 题 held-out，否则 `ValueError("held_out_count")`。其它 `bank_version` 不做这两项检查。

读题或打分时可以按 `dev`、`held-out` 或 `all` 过滤。任何**拟合、选阈值、选配额**的函数只接受 `split="dev"`。传入 `held-out` 或 `all` 必须抛 `ValueError("split")`，并且不得先遍历 held-out 题再抛。打分函数可以显式读取 held-out，因为那是在报告，不是在调参。

---

## 5. 公开合成语料

`public-synthetic-v1` 的根目录是仓库内的 `eval/banks/public-v1/`，旁边有生成脚本 `eval/banks/generate_public_v1.py`。脚本只使用固定种子 `20261123`，不读本机 vault、笔记、会话或环境变量里的路径。

目录：

```text
eval/banks/public-v1/manifest.json
eval/banks/public-v1/questions.jsonl
eval/banks/public-v1/aliases.json
eval/banks/public-v1/vault/<slug>.md
eval/banks/public-v1/notes/catalog/<slug>.md
eval/banks/public-v1/conversations/<session>.jsonl
```

绑定：

- `mem:<slug>` 对应 `vault/<slug>.md`。文件以 `---` 开头的 front matter 里有一行 `id: mem:<slug>`。
- `kh:catalog/<slug>.md#<Heading>` 对应 `notes/catalog/<slug>.md`，其中有一行 `# <Heading>`。
- `conv:paper-lantern:<session>@<offset>` 对应 `conversations/<session>.jsonl` 里一个带同样 `id` 的 JSON 对象。

`aliases.json` 是 `load_bank` 的必读文件，缺文件时是 `FileNotFoundError`，不另造原因码。顶层对象必须有 `items` 数组。生成器还会写 `schema`，值为 `eval-bank-aliases-v1`；加载器不校验 `schema`。每条 item 有 `question_id`、`alias`、`canonical`、`memory_id`。`memory_id` 必须出现在该 alias 题的 `gt_memory` 里，否则 `ValueError("alias_memory")`。alias 题没有对应 item 时仍是 `KeyError`，本轮不改成新原因码。

语料和题面里禁止出现：真实用户家目录、NAS 卷前缀、`/srv/`、回环地址、本机或机房主机名、知识库产品名、以及任务主人的名字。生成脚本和测试用同一份拒绝词表检查。编造的人或房间可以出现，但必须是脚本里写死的虚构名字。

五类题各 30 道：

| category | 语料里有什么 |
| --- | --- |
| `alias` | 问句只用别名；当前记忆、以及部分笔记和会话使用规范名 |
| `stale` | 旧记忆写着已经结束的说法；新记忆写着现在的说法 |
| `conflict` | 两条记忆互相矛盾；新的那条是现状 |
| `superseded` | 旧记忆被新记忆明确取代 |
| `ordinary` | 只有当前说法，没有旧 id |

偶数序号的题额外给一条笔记金标，序号能被 3 整除的题额外给一条会话金标。笔记和会话只写**当前**说法，不把旧说法放进金标。

---

## 6. 运行入口

给一个题库目录就能检查，不需要私人数据：

```text
python -m eval.banks.generate_public_v1 --check --root eval/banks/public-v1
```

`--check` 在内存里重跑生成，和磁盘上的文件逐字节比较。不一致则以非零退出，不改磁盘。

---

## 7. 不包括

- 不规定 hit@k 和「记得对不对」的公式（见打分契约）。
- 不从真实 vault 抽样，也不把私人题换个 id 写进来。
- 不在题库里保存 `split` 字段。谁需要切分，谁调用第 4 节的函数。
