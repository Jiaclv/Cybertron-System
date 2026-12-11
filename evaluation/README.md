# 抽取 A/B 对照评测

目的：用同一份金标回答"LLM 是否比规则抽得更全、更准、更稳定"，而不是凭印象。规则通道（rules）、LLM 通道（llm）、混合通道（hybrid）在同一文档上各跑一遍，比较下表指标。

## 金标集要求

- 10–20 份真实文件，覆盖：中文与英文、文本型 PDF 与扫描件（OCR 接入后）、参数表 / GTR 表格、含增补或澄清的文件。
- 双人独立标注，分歧由第三人仲裁；`reviewed_by` 为空的金标不能用于结论。
- 一条金标 = 一条可独立评审的原子义务。引文 `quote` 必须逐字复制原文，不要改写。

## 金标文件格式

每份文档一个 JSON，放在 `evaluation/gold/`：

```json
{
  "document": "../examples/xxx.pdf",
  "document_sha256": "由 --scaffold 生成",
  "annotator": "张三", "reviewed_by": "李四", "date": "2026-12-10",
  "requirements": [
    {"quote": "短路阻抗：12 %（允许偏差 ± 5 %）", "mandatory": true, "category": "性能参数", "discipline": "电磁与损耗", "notes": ""}
  ]
}
```

- `mandatory`：业务上是否构成强制要求（表格里的最低要求也算），不是看有没有"应"字。
- `category` / `discipline`：从 `server/taxonomy.py` 的标签集里选；用于后续分类准确率统计。
- `notes`：可选，标注争议或上下文说明。

`evaluation/gold/example_主变技术规范书.json` 只是格式示例，不是金标。

## 流程

```bash
# 1. 生成标注骨架：列出全部文本块，标注员删掉非需求条目、补齐字段
.venv\Scripts\python.exe scripts\eval_extraction.py --scaffold --gold evaluation\gold\xxx.json --document path\to\xxx.pdf

# 2. 双人标注 + 仲裁后运行对照；--repeat 3 用于观察 LLM 运行间稳定性
.venv\Scripts\python.exe scripts\eval_extraction.py --gold evaluation\gold\xxx.json --modes rules,llm,hybrid --repeat 3
```

评测在临时数据库中进行，不写入正式工作区；结果写到 `evaluation/results/`（已加入 .gitignore）。

## 指标

| 指标 | 含义 |
|---|---|
| 预测 / TP | 该模式生成的候选数；覆盖了金标的数量 |
| 精确率 | 覆盖到金标的预测占全部预测的比例。金标外多抽的条目需要人工仲裁：是标注遗漏还是误抽 |
| 召回 | 被覆盖的金标比例（找到即计入，不要求原子化） |
| 强制 | `mandatory: true` 的金标的召回，**首要指标** |
| 表格 | 引文落在表格块里的金标召回 |
| 隐含 | 原文没有"应/必须/shall"等强制表达的金标召回 |
| 合并 | 一个预测覆盖了两条以上金标（没有原子化） |
| 拆分 | 多条预测切碎了同一条金标 |
| 拒收 | LLM 输出被校验门拒绝的条数，按原因分类（见结果 JSON 的 `rejected_by_reason`） |
| 稳定性 | 多次运行之间"漏抽集合"的 Jaccard 相似度（结果 JSON 的 `stability_missed_jaccard`） |
| 成本 | 每次运行的 prompt / completion token 与耗时（结果 JSON） |

匹配规则：预测与金标互相包含（过短碎片除外）或字符相似度 ≥ 0.85 视为覆盖；空白、全半角、冒号逗号等排版标点差异不影响匹配。

## 结论门槛（建议，需你和 Kenny 确认后写死）

- llm 模式的强制召回不低于 rules 模式，且 ≥ 0.95；每条漏抽能在结果 JSON 里追溯到块。
- 门 A 拒收的引文一律不进入评审界面，因此"引文逐字"是硬保证；关注的是拒收率是否高到影响召回。
- 3 次运行的漏抽集合 Jaccard ≥ 0.9；否则调小 `CYBERTRON_LLM_UNIT_CHARS` 或换更稳定的模型。
- 达到门槛后，规则通道从"在线安全网"降为"离线回归基线"（把 `CYBERTRON_EXTRACT_MODE` 设为 `llm`）。
