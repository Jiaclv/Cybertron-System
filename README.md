# 赛博坦 · 需求智能工作台

本地优先的招标需求智能 MVP。当前版本真实实现文档接入、确定性需求候选、原文证据、人工评审、混合检索、CSV 导出和可插拔 Embedding；不把未接入的 LLM、OCR 或 Polarion 能力伪装成成功。

## 启动

环境：Windows、Node.js 20+、Python 3.12+。

```bash
python -m venv --system-site-packages .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
npm --prefix app install
npm run build
npm run dev
```

打开 `http://localhost:7100/`。`npm run dev -- --host 127.0.0.1 --port 7100` 会同时启动 Vite 与本地 FastAPI；关闭启动进程即可停止两者。

生产构建由 `npm run build` 生成到 `app/dist/`。也可单独运行：

```bash
.venv\Scripts\python.exe -m uvicorn server.main:app --host 127.0.0.1 --port 8765
```

此时访问 `http://127.0.0.1:8765/`，API 与已构建前端由同一本地服务提供。

## 接入您的 Embedding API

1. 将 `.env.example` 复制为项目根目录的 `.env`。
2. 按实际服务填写：

```dotenv
CYBERTRON_EMBEDDING_PROVIDER=openai_compatible
CYBERTRON_EMBEDDING_BASE_URL=https://your-endpoint.example/v1
CYBERTRON_EMBEDDING_MODEL=your-embedding-model
CYBERTRON_EMBEDDING_API_KEY=your-secret
CYBERTRON_EMBEDDING_DIM=1024
CYBERTRON_EMBEDDING_TIMEOUT=30
```

3. 重启后进入“模块与接入”，先点“测试当前 Embedding”，再按需点“重建当前模型索引”。

请求会发送到 `${CYBERTRON_EMBEDDING_BASE_URL}/embeddings`，请求体兼容 OpenAI 的 `model / input / encoding_format` 形式。`DIM` 必须等于 API 实际返回维度。密钥只由本地后端读取，不进入前端代码或 API 响应；`.env` 已加入 `.gitignore`。

默认 `local` 是确定性的哈希向量适配器，只用于离线链路联调，不是语义模型，不能用来宣称生产检索效果。切换模型后，现有需求原文、评审状态和来源证据不变；系统先获取全部新向量，再在一个数据库事务中替换索引。

## 模块结构

```text
app/src/components/       中文工作台、评审抽屉、文档查看器、检索与模块页面
server/main.py           HTTP API 与本地静态前端服务
server/db.py             SQLite schema、事务与 Canonical Requirement 查询
server/services/         文档解析、候选抽取、入库、混合检索、索引重建
server/embeddings/       EmbeddingProvider、本地实现、OpenAI-compatible 实现
server/data/             本地数据库与原始文件（运行后生成）
tests/                   API、评审约束、检索、重建和适配器契约测试
scripts/dev.mjs          前后端统一开发入口与 CLI host/port 转发
scripts/verify-ui.mjs    真实浏览器端到端验收（使用本机 Chrome）
```

## 已实现与边界

- 文档：TXT、Markdown、CSV、JSON、文本型 PDF、DOCX；单文件 12 MB；按 SHA-256 防止重复入库。
- 抽取：可重放规则候选，保留页、段落与原文；不是大模型语义抽取。
- 检索：SQLite FTS5 BM25、当前模型向量余弦、RRF（k=60）；展示两路排名，排序分不是正确率。
- 评审：符合性、工作流、负责人、意见、修订版本与审计事件；“待判断”不能直接批准。
- 安全：服务默认绑定本机；当前是单用户 MVP，企业 SSO、多角色 ACL、提示注入防护与网络出口策略尚未实现。
- 待接入：扫描件 OCR、LLM 抽取、正式模型质量评测、企业权限、Polarion REST 写回与冲突对账。

## 验证

```bash
.venv\Scripts\python.exe -m pytest -q
npm --prefix app run lint
npm --prefix app run build
node scripts/verify-ui.mjs
node scripts/smoke-dev.mjs
```

浏览器脚本使用 `C:\Program Files\Google\Chrome\Application\chrome.exe`，并在 `verification/` 使用独立临时数据库；不会改写正式工作区。验收后应关闭脚本启动的服务并清理 `verification/`。
