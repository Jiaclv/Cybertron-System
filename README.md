# 赛博坦 · 需求智能工作台

本地优先的招标需求智能工作台。原则：**LLM 负责理解，确定性系统负责治理**——解析器给出块与坐标，LLM 只能引用块并逐字引用原文，校验门拦截编造证据，评审与审计不交给模型。

## 这一版实现的内容

- **DocumentModel 解析**：TXT / Markdown / DOCX / PDF 解析成带稳定 `block_id`、页码、坐标、表格结构的块序列。PDF 从字符级重建行，识别双栏版式（栏间沟探测，先左栏后右栏）、标题层级、页眉页脚和带线表格；DOCX 保持段落与表格顺序，合并单元格不重复；UTF-16 文本自动识别；扫描页只标记"需要 OCR"，不生成文本。
- **LLM 需求抽取**：按单元调用模型，要求对每个块给出判定（需求 / 非需求 / 不确定）并输出原子需求；未配置模型时只走规则通道并在界面明确显示"未配置"。
- **校验门 A（证据）**：`block_id` 必须在本单元内；引文必须逐字出现在所引块（容忍空白、全半角、冒号逗号等排版差异）；需求文本里的数字必须在原文；强制表达必须出现在引文中。
- **校验门 B（标签）**：分类 / 专业 / 风险必须属于标签集，风险理由必填。未通过的建议只记录原因，不进入评审界面。
- **规则通道 v2**：中英双语触发词，按块取句，长片段拆句而不是丢弃。它是无 LLM 时的候选来源，也是有 LLM 时的召回安全网——规则命中而 LLM 未覆盖的片段以"需复核"进入人工队列。
- **抽取运行记录**：每次抽取记录模式、模型、提示词版本、覆盖率、通过 / 拒收及原因、安全网补入、token 与警告。重新抽取只新增候选，不改动已有人工评审。
- **A/B 评测**：金标集格式、标注骨架生成和对照脚本，见 `evaluation/README.md`。
- **界面**：评审抽屉显示来源块、抽取来源、模型与提示词版本、校验状态、风险理由，可用 ←/→ 或按钮逐条评审；"在原文中定位"会在文档查看器里翻到对应页并高亮来源块（可显示块编号）；需求矩阵支持来源筛选、仅看需复核和分页；文档详情显示运行统计并可重新抽取；模块页显示 LLM 状态与真实连通测试。
- **复核闭环**：规则安全网补入或 LLM 建议被拒收的候选会带"需复核"标记；任何一次人工保存（或抽屉里的"已复核，清除标记"）都会清除标记，并把原因留在审计里。

## 启动

环境：Windows、Python 3.12+；Node.js 20+（仅前端构建 / 开发需要）。

```bash
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
npm --prefix app install
npm run build
npm run dev
```

打开 `http://localhost:7100/`。`npm run dev` 同时启动 Vite 与本地 FastAPI（127.0.0.1:8765）。

只运行后端（前端已构建到 `app/dist/`，由同一服务提供）：

```bash
.venv\Scripts\python.exe -m uvicorn server.main:app --host 127.0.0.1 --port 8765
```

## 接入 LLM

1. 将 `.env.example` 复制为 `.env`，填写 `CYBERTRON_LLM_BASE_URL`、`CYBERTRON_LLM_MODEL`、`CYBERTRON_LLM_API_KEY`（本地部署模型可留空）。
2. 重启后进入"模块与接入"，点击"测试当前 LLM"做一次真实调用。
3. 上传文档默认使用 hybrid 模式；已有文档可在文档详情里"重新抽取"。

接口兼容 OpenAI `/chat/completions`（`response_format: json_object`，不支持的模型可设 `CYBERTRON_LLM_JSON_MODE=none`）。格式错误会给模型一次修正机会；超时、限流、5xx 退避重试；输出截断、空内容、鉴权失败直接报错。密钥只由本地后端读取。单次运行的调用次数有上限（`CYBERTRON_LLM_MAX_UNITS`，默认 500），超出部分不调用模型并给出警告。

> 招标文件会作为待分析数据发送给所配置的模型服务。使用外部 API 前请确认客户保密要求。

Embedding 配置方式不变，见 `.env.example`；本地哈希向量只用于链路联调，不是语义模型。

## 抽取模式

| 模式 | 行为 |
|---|---|
| `hybrid`（默认） | LLM 建议为主；规则命中而 LLM 未覆盖的片段标为"需复核"进入队列 |
| `llm` | 只保留通过校验的 LLM 建议，规则命中未覆盖只统计（A/B 对照用） |
| `rules` | 只用规则通道 |

通过 `CYBERTRON_EXTRACT_MODE` 设默认值；重新抽取时可单独选择。LLM 未配置时 `hybrid` / `llm` 自动退回 `rules` 并给出警告。

## 目录结构

```text
server/main.py                 HTTP API 与本地静态前端服务
server/db.py                   SQLite schema、增量迁移、查询
server/taxonomy.py             变压器域标签集（草稿）与规则词典，LLM 与规则共用
server/llm/                    LLMProvider 边界、OpenAI 兼容适配器、配置工厂
server/embeddings/             EmbeddingProvider、本地实现、OpenAI-compatible 实现
server/services/document_model.py   解析器：DocumentModel、块 ID、页码、坐标、表格
server/services/extraction.py       规则通道 v2
server/services/llm_extraction.py    分单元、提示词、校验门 A/B
server/services/extraction_runs.py   抽取运行编排、安全网、落库与统计
app/src/                        React 工作台
tests/                          pytest（含解析器、校验门对抗用例、编排、适配器契约）
tests/fake_llm_server.py        本地假模型服务，仅用于联调界面和 HTTP 链路
scripts/eval_extraction.py      A/B 对照评测
evaluation/                     金标集说明、示例、结果输出
```

## 验证

```bash
.venv\Scripts\python.exe -m pytest -q          # 后端：解析器、规则、校验门对抗用例、编排、适配器契约、API
npm --prefix app run test                      # 前端：筛选 / 分页 / 运行统计 / 审计格式化的纯逻辑
npm --prefix app run lint
npm --prefix app run build
.venv\Scripts\python.exe scripts\eval_extraction.py --gold evaluation\gold\example_主变技术规范书.json --modes rules
node scripts/verify-ui.mjs      # 真实 Chrome 走完整流程（使用本机 Chrome，每次全新数据库，截图写入 verification/）
node scripts/smoke-dev.mjs      # 验证 npm run dev 入口能同时拉起前后端
```

联调 LLM 链路而不接真实模型：`tests\fake_llm_server.py` 会在本机 8899 端口返回结构化结果，并故意漏抽一句、篡改一个数字，用来观察安全网和校验门。

## 已实现与边界

- 已实现：文档解析、LLM 抽取与校验、规则安全网、运行记录、重新抽取、人工评审与审计、混合检索、CSV 导出、A/B 评测工具。
- 标签集 `server/taxonomy.py` 是变压器出口业务的草稿（`transformer-draft-1`），需工厂确认后升级版本号。
- 尚未实现：扫描件 OCR；证据模型与符合性建议（校验门 C，当前符合性仍由人工判断）；真实语义 Embedding 及其评测；操作人与角色；需求的合并 / 拆分编辑；文档增补版本与差异；Polarion 同步。
- 大文件的 LLM 抽取目前在请求内同步执行，可能持续数分钟；后台任务队列是下一步。
- 安全：当前是本地单用户 MVP。文档内容按不可信数据处理（内容与指令隔离、结构化输出、校验门），但提示注入专项测试、企业 SSO、多角色 ACL 与网络出口策略尚未实现。
