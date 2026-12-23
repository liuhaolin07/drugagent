# DrugAgent · AI 药物发现助手

**不懂化学也能看懂：把“查医学论文 → 给候选药做体检 → 自动微调改良 → 写通俗报告”做成一步到位的透明工作台。**

研发一款新药通常需要十年以上，早期最耗时的工作之一就是从成百上千个候选分子里挑出“真正像好药、能做成口服药片”的种子选手。**DrugAgent** 模拟了一个由 4 位 AI 专家和专业化学计算引擎组成的小团队，帮你自动完成这 4 步，并把每一个冷冰冰的化学数字翻译成直观结论。

![DrugAgent 工作台预览](docs/images/workspace-desktop.png)

## 15 秒看懂它在做什么

| 步骤 | 用大白话说 | 背后真实做的事 |
| --- | --- | --- |
| **01 查资料** | 先搞清这种病怎么回事、现有药有什么局限 | 并发检索医学论文库 PubMed 与内置科普知识库，保留真实论文编号（PMID） |
| **02 测药性** | 给每个候选药做“成药体检”，看谁更适合口服 | 用开源化学计算引擎 RDKit 精确计算分子量、油水性、像药评分与口服规则 |
| **03 改结构** | 挑最好的药当底稿，微调配方试试能不能更高分 | 自动尝试 15 种常见化学小改动，筛出评分提升且保留核心骨架的新方案 |
| **04 写报告** | 先给“一句话结论”，再附权威数据表与出处 | 汇总所有发现生成可下载报告，自动存入本地历史，支持并排对比与一键回放 |

> **零门槛先体验（不用配任何密钥）**：启动网页后直接点击 **「免密钥看演示 ✦」**，即可观看由 RDKit 实时算出的完整 4 步示例；也可以在 **「单分子体检器」** 里点一下 **阿司匹林、布洛芬、咖啡因**，立刻看到它们的化学结构图与通俗体检报告。

## 30 秒看懂页面上的核心指标

| 你看到的词 | 通俗含义 | 怎么看算好？ |
| --- | --- | --- |
| **像药评分（QED）** | 衡量一个分子“像不像历史上成功上市的口服药” | 换算为 **0–100 分**（原值 0–1），一般 **50 分以上为良好，70 分以上为优秀** |
| **口服体检（Lipinski）** | 判断能不能顺利做成普通口服药片的 4 条国际经验门槛 | 显示 **「适合口服」** 表示分子量 ≤ 500、油水性 ≤ 5、氢键不过多 |
| **吸收评估（Veber）** | 看分子够不够紧凑、容不容易穿过肠壁被吸收 | 显示 **「易吸收」** 表示极性面积（TPSA）≤ 140 且结构不过于松散 |
| **分子量（MW）与油水性（logP）** | 相当于分子的“体重”和“偏油还是偏水” | 体重一般 ≤ 500；logP 在 0–5 之间更容易溶于体液并穿膜 |
| **结构相似度** | 改良后的新分子和原药还保留多少共同结构 | 百分比越高越接近原药（例如 **80%**），越有可能保留原有药效 |
| **分子结构编码（SMILES）** | 给电脑读的化学结构“文字密码”（如阿司匹林是 `CC(=O)Oc1ccccc1C(=O)O`） | 软件靠它画二维结构图并计算各项指标，普通用户直接点常见药物按钮即可 |

---

## 快速启动

### 方式一：Docker 一键启动（最省心，无需配 Python）

只需安装 Docker Desktop（Windows / macOS）或 Docker Engine（Linux）：

```bash
git clone https://github.com/liuhaolin07/drugagent.git
cd drugagent
docker compose up -d --build --wait --wait-timeout 120
```

打开浏览器访问 `http://localhost:8077` 即可体验（Windows 也可直接双击 `start.bat`，Linux / macOS 运行 `sh scripts/start.sh`）。

### 方式二：Python 本地运行

需要 Python 3.12+：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python check_env.py
python web.py          # 或运行 drugagent-web
```

### 开启实时 AI 分析（可选）

将 `.env.example` 复制为 `.env`，填入**任意一种** OpenAI 兼容模型即可对任意疾病主题与自定义药物做实时分析：

- **智谱 GLM / DeepSeek**：填 `GLM_API_KEY`（默认 `glm-4-flash`）或 `DEEPSEEK_API_KEY`（`deepseek-chat`）。
- **OpenAI 或兼容网关**：填 `OPENAI_API_KEY`（可选 `OPENAI_BASE_URL`、`OPENAI_MODEL`）。
- **本地免费模型（Ollama / vLLM 等）**：填 `DRUGAGENT_LLM_BASE_URL=http://127.0.0.1:11434/v1` 和 `DRUGAGENT_LLM_MODEL`。

---

## 面向开发者与科研用户

- **命令行入口**：支持默认演示、自定义药名/SMILES 与查看历史记录：
  ```bash
  python run.py "EGFR 抑制剂"
  drugagent "常用口服药对比" --smiles "aspirin=CC(=O)Oc1ccccc1C(=O)O" --smiles "ibuprofen=CC(C)Cc1ccc(C(C)C(=O)O)cc1"
  drugagent --history
  ```
- **技术架构**：统一包结构 `drugagent/`（FastAPI + AsyncOpenAI 原生 Tool Calling + `httpx` 并发检索 + Pydantic v2 + RDKit + SQLite WAL 持久化历史 + 零构建前端），详见 [开发与 API 参考](docs/development.md) 与 [部署说明](docs/deployment.md)。
- **回归测试**：运行 `pytest -v` 验证配置、多提供方回退、原生 Tool Calling、流式输出、RDKit、SQLite 与 HTTP/SSE 接口。

项目使用 [MIT License](LICENSE)。所有计算性质与规则式微调结构均未经实验或临床验证，仅供学习与研究参考，不构成医疗建议。
