# 开发与 API 参考（v0.6）

[返回仓库首页](../README.md) · [部署说明](deployment.md)

以下命令均从仓库根目录执行。

## 本地开发环境

需要 Python 3.12+，无需外部数据库、GPU 或前端构建工具。

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python check_env.py
python web.py
```

默认监听 `127.0.0.1:8077`。安装后也可直接使用控制台命令 `drugagent` 与 `drugagent-web`；根目录 `web.py`、`run.py`、`check_env.py` 作为兼容入口保留。

## 环境变量

环境变量优先级高于项目根目录 `.env`（可通过 `DRUGAGENT_ENV_FILE` 指定其他路径）：

| 变量 | 默认值 / 用途 |
| --- | --- |
| `GLM_API_KEY` | 智谱 GLM 对话与 `embedding-3` |
| `DEEPSEEK_API_KEY` | DeepSeek 对话回退 |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL` | OpenAI 或兼容网关（默认 `gpt-4o-mini`） |
| `DRUGAGENT_LLM_BASE_URL` / `DRUGAGENT_LLM_MODEL` / `DRUGAGENT_LLM_API_KEY` | 任意 OpenAI 兼容主端点（支持 Ollama / vLLM 等无密钥本地服务） |
| `DRUGAGENT_PROVIDERS_JSON` | 自定义多提供方 JSON 数组回退链 |
| `DRUGAGENT_EMBEDDING_BASE_URL` / `DRUGAGENT_EMBEDDING_MODEL` / `DRUGAGENT_EMBEDDING_API_KEY` | 自定义向量端点（未配置时优先 GLM `embedding-3`，不可用自动回退 BM25） |
| `DRUGAGENT_HOST` / `DRUGAGENT_PORT` | `127.0.0.1` / `8077` |
| `DRUGAGENT_REPORTS_DIR` | `reports`（相对路径基于项目根目录） |
| `DRUGAGENT_CACHE_DIR` | `data`（缓存 `paper_cache.json`、`embed_cache.json`、`smiles_cache.json`） |
| `DRUGAGENT_HISTORY_DB` | 默认 `<reports_dir>/history.db`（SQLite WAL 持久化运行历史） |
| `DRUGAGENT_PUBCHEM_CONCURRENCY` | `4`（PubChem 并发限流上限） |

## 统一包架构

```text
drugagent/
├── config.py             # Pydantic Settings 与多提供方配置（零全局副作用）
├── schemas.py            # 请求/响应、分子性质、运行记录等 Pydantic v2 模型
├── errors.py             # 稳定错误码异常体系
├── container.py          # AppContainer 显式依赖注入与优雅关闭
├── llm/
│   └── client.py         # AsyncLLMClient：原生 Tool Calling、流式输出、多端点回退
├── tools/
│   ├── cache.py          # 原子 JSON 读写
│   ├── chemistry.py      # 并发 PubChem + 缓存 + RDKit（Lipinski/Veber/QED）+ 预设集
│   ├── generation.py     # 15 种 SMARTS 规则枚举 + Tanimoto/Lipinski/QED 优化
│   ├── retriever.py      # HybridRetriever（语义向量 + BM25 回退）
│   └── literature.py     # 异步 KnowledgeBase + PubMed E-utilities
├── agents/
│   ├── base.py           # AsyncAgent（原生 Function Calling + JSON 协议降级 + 流式回调）
│   ├── prompts.py        # 集中式角色提示词
│   └── workflow.py       # 四阶段异步编排（并行检索、并发分析、线程池优化、流式评审）
├── storage/
│   ├── reports.py        # ReportStore（原子 Markdown 归档与路径穿越防护）
│   └── history.py        # RunHistoryStore（SQLite WAL 持久化历史与搜索/回放）
├── images.py             # MoleculeImageRenderer（有界 LRU 异步 PNG 渲染）
├── service.py            # AnalysisService（统一生命周期 + 离线分子速算）
├── api.py                # FastAPI 应用工厂（lifespan 资源管理 + REST + SSE）
├── cli.py                # Rich 异步命令行入口
├── web.py                # 包内 Web 启动入口
└── healthcheck.py        # 容器健康检查
```

## HTTP / SSE API

| 方法与路径 | 用途 |
| --- | --- |
| `GET /api/health` | 服务状态、模型配置、能力清单与历史计数（不含凭证） |
| `GET /api/candidates` | 默认 EGFR 候选集与内置预设列表 |
| `GET /api/search?query=EGFR&top=4` | 本地知识库检索（返回命中及 `mode: semantic\|bm25`） |
| `GET /api/molimg?smiles=CCO` | RDKit 二维结构图 PNG（亦兼容 `name=gefitinib`） |
| `POST /api/molecules/inspect` | 离线 RDKit 分子性质计算与可选规则类似物预览 |
| `GET /api/demo` | 免密钥互动演示（实时 RDKit 性质与类似物计算 + 本地知识库） |
| `GET /api/run?topic=EGFR` | 兼容版 SSE 分析流（支持 `top_k` / `min_sim` / `parent_name` 查询参数） |
| `POST /api/runs` | 完整版 SSE 分析流（JSON 请求体，支持自定义 `candidates` 与 SMILES） |
| `GET /api/runs?limit=50&q=` | 查询持久化运行历史摘要列表 |
| `GET /api/runs/{run_id}` | 读取完整结构化运行详情（供工作台交互回放） |
| `DELETE /api/runs/{run_id}` | 删除单条持久化历史记录 |
| `GET /api/reports` | 列出已归档 Markdown 报告 |
| `GET /api/reports/{name}` | 下载指定 Markdown 报告 |

SSE 事件类型：`start` → `progress` → `tool_call`（工具调用提示）→ `delta`（流式增量文本）→ `stage`（完整结构化阶段载荷）→ `done` / `error`。

## 测试与验证

```bash
pytest -v
```

浏览器端到端回归（`tests/browser_smoke.cjs`）验证桌面/移动端响应式无溢出、离线分子速算、本地知识检索、自定义候选流式 SSE、交互表格排序与并排对比、XSS 清洗、失败恢复及历史回放。
