---
name: pali-ref-review
description: "Atomic skill: review Pali-Chinese translations in a WikiPali channel against ONE independent reference translation channel (e.g. a Burmese or Thai Tipiṭaka). Marks sentences whose meaning matches the reference as high-score, and for the rest decides against the Pali whether the translation is at fault, grading each problem as error / warning / suggestion. Outputs per-sentence JSONL with sentence coordinates; does NOT modify translations."
---

# pali-ref-review

用**一个参考译本**审译文的原子能力。给 worker 三样东西——巴利原文、被审译文、参考译文——
做两件事：

1. 找出与参考译文**意思相同**的句子 → 高分。
2. 意思**不同**的句子 → 对照巴利判断差异出在谁身上；是被审译文的问题就写成 issue 并定级。

**不改译文。** 产物是逐句的结论与 issue，带句子坐标；要不要挂成 WikiPali 的批注
（`discuss-add --type issue` / `--type assessment`）由调用方决定。

## 与 pali-review 的区别

| | pali-review | pali-ref-review |
|---|---|---|
| 对照标准 | 义注（释义）+ nissaya（词法） | 一个独立的参考译本 |
| 参考的地位 | 标准 | **只用来发现差异**，裁决看巴利 |
| 产物 | 审稿意见 md | 逐句 JSONL（结论 + issue + 分数） |

## 三条前提

- **参考译文不能逐句对应，对应关系交给 worker 判断。** 参考多是别处导入的旧译本：几句并成一条
  （坐标跨句）、语序调整、重复段省略。执行层**不替它配对**——按坐标配一定会配错或丢内容。
  材料按段给全三样（巴利、被审译文、参考），各带各的坐标，worker 在段落层面理解参考，
  再把结论落回被审译文的句子坐标。
- **差异 ≠ 错误。** 参考可能意译、依注释增补、省略，也可能译错。裁决标准是巴利原文。
- **一次只用一个参考。** 多个参考译本各跑一遍，结果分开存。

## 依赖

需要 **wikipali 插件**（`wikipali` CLI）。找不到命令时用 `${CLAUDE_PLUGIN_ROOT}/bin/wikipali`
并提醒用户重启会话。

## 调用方式

```
/pali-ref-review <book>:<para>[-<para>] --ref <参考 channel uid> [--channel <被审 uid>] [--method <name>]
```

## 分派流程

1. 解析坐标、被审 channel、参考 channel
2. 加载 method（项目 `methods/<method>/ref-review.md` 优先于 `methods/default/ref-review.md`，整文件覆盖）
   与 `references/grading.md`
3. 取资源：`wikipali get <book>:<para> … --json --channel <巴利> --channel <被审> --channel <参考>`
4. 拼材料：按段分三块——巴利（`[起-止]`）、被审译文（`[book-para-起-止]`）、参考译文（各条带自己的
   `[起-止]`，原样列出，不与巴利配对、不丢弃坐标对不上的条目）
5. 按 chunk 提交（见下），收回 JSONL
6. 校验：坐标一句不漏；`quote` 能在该句译文里逐字找到；`err` 必须带 issues
7. 落盘；不写 channel

## Chunk 与重复

- **一个 chunk ≈ 6000 巴利字符**，在段界切；单段超限才在句界切。
  实测（15 段经文、2456 句、三个参考译本）：12000 字符时 error 检出率从约 65% 掉到约 40%；
  3000 字符没有明显更好，调用次数多一倍。
- **一遍出齐**：结论与 issue 同一次调用给出。实测「先分流、再裁决」的两遍式检出率只有一半，花费更高。
- **同一 chunk 跑两次、取并集**：单次运行只能找到全部问题的一半左右（两次运行找到的并不相同），
  并集把 error 检出率提高约 10–15 个百分点，准确率不降。要省钱可以只跑一次。

## 输出

每句一行：

```json
{"id":"93-6-47-63","v":"err","diff":"…","issues":[{"sev":"error","cat":"词义误译","title":"…","quote":"…","pali":"…","reason":"…","fix":"…"}]}
```

| `v` | 含义 | 分数 |
|---|---|---|
| `same` | 与参考意思相同 | 95 |
| `ref` | 有差异，对照巴利被审译文是对的 | 90 |
| `alt` | 有差异，巴利两解皆通 | 75 |
| `err` | 被审译文有问题 | 按最重的一条：suggestion 70 / warning 65 / error 50 / 严重失真、教理违背 30；每多一条再减 5，但只有 suggestion、warning 的最低 60，有 error 的最低 10 |
| `noref` | 参考里找不到对应内容，且对照巴利没看出问题 | 不打分 |

分数由执行层按上表算，不让模型自己给——同一批句子的分数才可比。

## 挂成批注时的映射

- issue：`--severity <sev> --title '[<cat>] <title>' --quote-exact '<quote>'`，正文四项
  `原文`（`pali`）/ `译文`（`quote`）/ `理由`（`reason`）/ `建议修改为`（`fix`）
- 打分：`--type assessment --score <分数> --method <方法名>`，同一批用同一个方法名

写入规矩以 wikipali 插件的 `write` skill 为准。

## 详细规范

`methods/default/ref-review.md`（提示词正文）、`references/grading.md`（定级标准；多译是 warning）
