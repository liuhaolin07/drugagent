# DrugAgent · 多智能体药物发现工作台

**从文献依据到分子优化，把每一步探索变成可追踪、可对比、可回放的研究结果。**

DrugAgent v0.6 完成统一架构重构：将文献检索、并发分子分析、规则式类似物优化与综合评审整合进标准 Python 包 `drugagent`，支持原生 OpenAI Tool Calling、实时流式输出、任意 OpenAI 兼容模型、自定义候选分子/SMILES 输入、交互式并排对比与 SQLite 持久化历史回放。

**Python 3.12 · FastAPI · AsyncOpenAI · httpx · Pydantic v2 · RDKit · SQLite · Docker Compose**

[快速开始](#快速开始) · [架构升级](#v06-核心重构) · [开发与 API](docs/development.md) · [部署说明](docs/deployment.md)

![DrugAgent 工作台预览](docs/images/workspace-desktop.png)

## 核心能力

| 模块 | 能力与结果 |
| --- | --- |
| 文献检索 | 本地 RAG（语义向量 + BM25 自动回退）与 PubMed 异步并发检索，支持智能体通过原生 Tool Calling 按需补检 |
| 分子分析 | 支持内置 EGFR 集、预设对照集及自定义 `名称 / SMILES`；并发查询 PubChem + 缓存，RDKit 计算 MW、logP、TPSA、HBD、HBA、可旋转键、QED、Lipinski 与 Veber |
| 分子优化 | 15 种药物化学规则式修饰枚举类似物，支持自定义 `Top K`、最低 Tanimoto 相似度与指定母体，按 QED 排序并计算 ΔQED / ΔlogP |
| 综合评审 | 流式输出结构化评审意见，代码确定性附加性质表、优化表与真实来源参考文献 |
| 交互工作台 | 实时流式进度、表格排序/筛选、最多 4 分子并排对比、二维结构弹窗与 SMILES 一键复制、离线 SMILES 速算器 |
| 持久化与交付 | SQLite 结构化运行历史（支持搜索、一键回放与删除）+ 原子 Markdown 报告归档 + 轻量 Docker 单容器部署 |

## v0.6 核心重构

- **统一工程包结构**：收敛所有模块至 `drugagent/`（`config`、`schemas`、`errors`、`container`、`llm`、`tools`、`agents`、`storage`、`service`、`api`、`cli`），新增 `pyproject.toml` 并彻底消除模块级全局单例，保留 `web.py` / `run.py` / `check_env.py` 兼容入口。
- **异步执行与原生工具调用**：全面迁移至 `AsyncOpenAI` + `httpx.AsyncClient`；工具型智能体采用原生 Function Calling（不支持时自动降级兼容 JSON 协议），解读与评审阶段实时流式推送 `delta`；PubMed 与本地检索并发、多分子 PubChem 限流并发、RDKit 计算卸载至工作线程。
- **任意 OpenAI 兼容模型**：除 GLM 与 DeepSeek 预设外，原生支持 `OPENAI_API_KEY` / `OPENAI_BASE_URL`、`DRUGAGENT_LLM_BASE_URL`（如 Ollama、vLLM、OpenRouter）及 `DRUGAGENT_PROVIDERS_JSON` 自定义回退链。
- **交互式研究工作台**：支持自定义候选分子与 SMILES 输入、前端表格筛选排序、候选与类似物跨阶段并排对比、离线 SMILES 速算与历史分析交互回放。

## 快速开始

### 方式一：Docker Compose（推荐）

需要 Docker Desktop 或 Docker Engine + Compose v2.20+，无需手工安装 Python 或 RDKit：

```bash
git clone https://github.com/liuhaolin07/drugagent.git
cd drugagent
cp .env.example .env   # 可选：填写任意 OpenAI 兼容模型密钥；无密钥也可体验离线工具
docker compose up -d --build --wait --wait-timeout 120
```

默认访问 `http://localhost:8077`。Windows 可双击 `start.bat`，Linux / macOS 可运行 `sh scripts/start.sh`。

### 方式二：Python 本地运行

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python check_env.py
python web.py          # 或 drugagent-web
```

命令行运行（与 Web 共用同一套异步引擎与持久化存储）：

```bash
# 默认 EGFR 演示分析
python run.py "EGFR 抑制剂"

# 自定义候选分子与 SMILES（不依赖内置演示集）
drugagent "激酶抑制剂成药性对比" --preset kinase_offline --top-k 8 --min-sim 0.45
drugagent "自定义小分子优化" --smiles "aspirin=CC(=O)Oc1ccccc1C(=O)O" --smiles "ibuprofen=CC(C)Cc1ccc(C(C)C(=O)O)cc1"

# 查看历史分析记录
drugagent --history
```

## 模型配置

将 `.env.example` 复制为 `.env` 或通过环境变量注入（环境变量优先级高于 `.env`）：

- **GLM / DeepSeek**：配置 `GLM_API_KEY`（默认 `glm-4-flash` + `embedding-3`）或 `DEEPSEEK_API_KEY`（`deepseek-chat`）。
- **OpenAI / 兼容网关**：配置 `OPENAI_API_KEY`，可选 `OPENAI_BASE_URL`、`OPENAI_MODEL`。
- **本地模型（Ollama / vLLM 等）**：配置 `DRUGAGENT_LLM_BASE_URL=http://127.0.0.1:11434/v1` 与 `DRUGAGENT_LLM_MODEL`。
- **无密钥模式**：离线分子性质速算与类似物枚举、二维结构绘图、本地 BM25 知识检索与历史回放均可直接使用。

## 工作流程

```mermaid
flowchart LR
    Q["研究主题 + 候选分子 / SMILES"] --> L["01 文献检索<br/>本地 RAG ∥ PubMed + 原生 Tool Calling"]
    L --> M["02 分子分析<br/>并发 PubChem + RDKit 性质计算"]
    M --> O["03 分子优化<br/>15 种 SMARTS 枚举 + QED / 相似度筛选"]
    O --> R["04 综合评审<br/>流式报告 + 权威数据表 + SQLite 归档"]
```

## 测试与验证

```bash
pytest -v
```

测试覆盖类型化配置、多提供方与自定义端点回退、原生 Tool Calling 与流式输出、并发 PubChem/PubMed、RDKit 性质与规则优化、SQLite 历史库与原子报告安全校验、FastAPI HTTP/SSE/POST 接口及 CLI。

项目采用 [MIT License](LICENSE)。计算性质与规则式类似物未经实验验证，仅供学习与研究，不构成医疗建议。
