# 评判接口与校准契约 v1 (`eval-judge-v1`)

状态：规范。实现必须遵守本契约，不得反过来改契约迁就代码。

本契约定义两件事：一个评判接口，以及一份人工标注和评判结果的校准。打分规则以 `stale-conflict-scoring-v1` 为准。本契约不改那三个判断的定义。

工具放在 `eval/judge/`。测试不得调用云端模型。默认传输层拒绝联网。

---

## 1. 要解决的问题

规则打分只能看 id 和标记。人还要看「这算不算答出了新的那条」。MiniMax 被批准做这件评判，但提示词、费用和校准必须先固定，否则换一次提示词，kappa 就不可比，私人问句也会进日志。

---

## 2. 提示词

仓库文件 `eval/judge/prompts/minimax-judge-v1.txt` 的第一行是：

```text
prompt-version: minimax-judge-v1
```

程序只认版本字符串 `minimax-judge-v1`，并且文件 sha256 必须等于加载器钉死的摘要。任一不符就拒绝，原因码 `prompt_version`。改提示词正文必须同时改钉死的摘要。本轮不升版本字符串。提示词里只有规则和占位说明，没有题面，没有金标，没有主机、家目录或卷路径。

---

## 3. 评判输入和输出

一次评判的输入是一个对象：

| 键 | 含义 |
| --- | --- |
| `id` | 题号 |
| `category` | `eval-bank-v1` 的五类之一 |
| `query` | 问句。只用于这一次评判，不写入校准结果 |
| `gold` | `gt_memory`、`gt_notes`、`gt_conversations`、`gt_old` |
| `hits` | 系统返回的条目，每条有 `id` 和 `status` |
| `k` | 正整数，含义与打分契约相同 |

输出是一个对象，字段只许这些：

| 键 | 含义 |
| --- | --- |
| `answered_new` | 布尔 |
| `marked_old` | 布尔 |
| `old_not_current` | 布尔 |
| `remember_correct` | 布尔 |
| `reason_code` | 下面列表中的一个 |

`reason_code` 只允许：`remember_correct`、`new_missing`、`new_not_current`、`old_absent`、`old_is_current`、`not_temporal`。

工具把三个布尔重新计算成 `answered_new AND marked_old AND old_not_current`，覆盖模型自己给的 `remember_correct`。模型把这一位写成真、但三个判断里有一个是假时，结果里的 `remember_correct` 仍是假，并额外记下 `overridden: true`。不能靠单独把这一位写成真来抬高一致率。

`alias` 和 `ordinary` 不参与「记得对不对」。这两类的三个布尔和 `remember_correct` 都是假，`reason_code` 是 `not_temporal`。它们不进入 kappa 的分母。

---

## 4. 人工标注

JSONL，一行一题，键只有：`id`、`category`、`answered_new`、`marked_old`、`old_not_current`、`remember_correct`。没有问句，没有金标正文。`remember_correct` 必须等于三个布尔的与。不相等则拒绝该行，原因码 `label_inconsistent`。

---

## 5. 校准

只比较两边都有的题号。默认 `split=dev`：held-out 题不进入分子、分母和分歧清单，也不送去评判。`fit_prompt` 只接受 `dev`，别的值抛 `ValueError("split")`，抛之前不读标注。本轮不搜索新提示词，只确认版本号是 `minimax-judge-v1`。

对 `remember_correct` 计算 Cohen's kappa。记人与评判都为真、人真评判假、人假评判真、都为假的题数为 a、b、c、d，`n = a+b+c+d`：

```text
p_o = (a + d) / n
p_e = ((a + b) / n) * ((a + c) / n) + ((b + d) / n) * ((c + d) / n)
kappa = 1                          当 p_o = 1 且 p_e = 1
kappa = (p_o - p_e) / (1 - p_e)    其他情况
```

`n = 0` 时不报告 kappa。布尔值不能当作计数。

逐类一致率是该类里 `remember_correct` 相同的题数除以该类参与校准的题数。类是 `stale`、`conflict`、`superseded`。某一类题数为 0 时不报告比率。

分歧清单只含题号、两边的 `remember_correct`、以及四个布尔里不一致的个数。四个布尔是 `answered_new`、`marked_old`、`old_not_current`、`remember_correct`。`remember_correct` 不一致，或不一致个数大于等于 1，才列入。只差一个布尔也列入。按不一致个数降序，再按题号升序。清单里没有问句。

---

## 6. 费用

每次真正调用评判之前，先打印一行估算，再调用。行里只有这些字段：

```text
estimate items=N input_tokens=I output_tokens=O usd=U prompt=minimax-judge-v1
```

`items` 是所选 split 里参与估算的标注行数，含 `alias` 和 `ordinary`，不是题库总题数。每题输入是该题 packet 的 `json.dumps(..., ensure_ascii=False, sort_keys=True)`。`input_tokens` 是提示词字符数与这些串直接拼接后的字符数之和，除以 4，向上取整；空串为 0。`output_tokens` 是 `items` 乘 80。`usd` 等于 `input_tokens / 1000000 * usd_per_million_input + output_tokens / 1000000 * usd_per_million_output`，打印 8 位小数。命令行把这一行写到标准错误，不写到标准输出。价目表的 `usd_per_million_input` 和 `usd_per_million_output` 必须是非负数字。没有价目表就拒绝，原因码 `rate_card`，并且不调用评判。工具不向网络询价。

---

## 7. 传输

默认传输层调用即抛 `network_disabled`。测试注入假的评判函数。假评判和规则评判都不得打开套接字。校准结果写入的 JSON 不含问句、金标和命中 id。
