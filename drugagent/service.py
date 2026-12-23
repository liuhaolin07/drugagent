"""Async analysis service lifecycle independent of HTTP/SSE transport and CLI rendering."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timezone
import logging
from time import monotonic
from typing import Any
from uuid import uuid4

from drugagent.agents.workflow import DiscoveryWorkflow
from drugagent.errors import (
    DataSourceError,
    DrugAgentError,
    InputValidationError,
    MissingProviderError,
)
from drugagent.llm.client import AsyncLLMClient
from drugagent.schemas import AnalysisRequest, CandidateInput, MoleculeInspectRequest, RunDetail
from drugagent.storage.history import RunHistoryStore
from drugagent.storage.reports import STAGES, ReportStore
from drugagent.tools.chemistry import ChemistryToolkit, compute_mol_props
from drugagent.tools.generation import analyze_generation

logger = logging.getLogger(__name__)

PUBLIC_STAGE_KEYS = (
    "text",
    "table_md",
    "refs",
    "analogs",
    "molecules",
    "parent",
    "parent_props",
    "stats",
    "warnings",
    "search_query",
    "retrieval_mode",
    "tool_calls",
    "papers",
    "local",
)


class AnalysisService:
    """Unified async service shared by Web API (SSE/REST) and CLI."""

    def __init__(
        self,
        *,
        reports: ReportStore,
        history: RunHistoryStore,
        llm: AsyncLLMClient,
        chemistry: ChemistryToolkit,
        workflow: DiscoveryWorkflow,
    ):
        self.reports = reports
        self.history = history
        self.llm = llm
        self.chemistry = chemistry
        self.workflow = workflow

    async def stream_events(self, request: AnalysisRequest | str) -> AsyncIterator[dict[str, Any]]:
        """Execute a full 4-stage discovery run, yielding structured lifecycle events."""
        started = monotonic()
        run_id = uuid4().hex
        created_at = datetime.now(timezone.utc).isoformat()
        stage_order = [key for key, _ in STAGES]

        try:
            req = AnalysisRequest(topic=request) if isinstance(request, str) else request
            topic = req.topic.strip()
            if not topic or len(topic) > 200:
                raise InputValidationError("研究主题不能为空，且不能超过 200 个字符。")

            if not self.llm.available():
                raise MissingProviderError()

            candidates: list[CandidateInput | dict[str, Any]]
            if req.candidates:
                candidates = list(req.candidates)
                candidate_scope = "自定义候选分子"
            else:
                candidates = self.chemistry.load_default_candidates()
                candidate_scope = "内置 EGFR 演示候选集"

            if not candidates:
                raise InputValidationError("候选分子列表为空，请检查候选数据。")

            candidate_names = [
                c.name if isinstance(c, CandidateInput) else str(c["name"]) for c in candidates
            ]
            yield {
                "type": "start",
                "run_id": run_id,
                "topic": topic,
                "candidates": candidate_names,
                "scope": candidate_scope,
                "options": {
                    "top_k": req.top_k,
                    "min_sim": req.min_sim,
                    "parent_name": req.parent_name,
                },
            }

            collected: dict[str, dict[str, Any]] = {}
            expected_idx = 0

            async for event in self.workflow.stream_stages(req, candidates):
                event_type = event.get("type")
                if event_type in ("progress", "delta", "tool_call"):
                    yield event
                elif event_type == "stage":
                    stage_name = event.get("stage")
                    if expected_idx >= len(stage_order) or stage_name != stage_order[expected_idx]:
                        raise RuntimeError("Invalid analysis stage sequence")
                    expected_idx += 1
                    raw_payload = event.get("payload") or {}
                    public = {
                        key: raw_payload[key]
                        for key in PUBLIC_STAGE_KEYS
                        if key in raw_payload
                    }
                    collected[stage_name] = public
                    yield {"type": "stage", "stage": stage_name, "status": "done", **public}

            if list(collected.keys()) != stage_order:
                raise RuntimeError("Analysis did not complete all required stages")

            elapsed = round(monotonic() - started, 1)
            report_name = await asyncio.to_thread(self.reports.save, topic, collected)

            detail = RunDetail(
                run_id=run_id,
                topic=topic,
                status="completed",
                candidate_count=len(candidate_names),
                candidate_names=candidate_names,
                parent_name=collected.get("optimization", {}).get("parent"),
                elapsed=elapsed,
                report_path=report_name,
                provider_model=self.llm.primary_model_label(),
                created_at=created_at,
                options={
                    "top_k": req.top_k,
                    "min_sim": req.min_sim,
                    "parent_name": req.parent_name,
                    "scope": candidate_scope,
                },
                stages=collected,
            )
            await asyncio.to_thread(self.history.save_run, detail)

            yield {
                "type": "done",
                "run_id": run_id,
                "elapsed": elapsed,
                "report_path": report_name,
                "report_url": f"/api/reports/{report_name}",
            }
        except asyncio.CancelledError:
            logger.info("Analysis run %s cancelled by client", run_id)
            raise
        except DrugAgentError as error:
            yield {"type": "error", "code": error.code, "message": str(error)}
        except ValueError as error:
            yield {"type": "error", "code": "invalid_input", "message": str(error)}
        except Exception:
            logger.exception("Analysis failed (run %s)", run_id)
            yield {
                "type": "error",
                "code": "analysis_failed",
                "message": "分析未能完成，请重试；详细原因已记录在服务日志中。",
            }

    async def inspect_molecule(self, request: MoleculeInspectRequest) -> dict[str, Any]:
        """Offline RDKit property inspection and optional rule-based analog preview."""
        props = await asyncio.to_thread(compute_mol_props, request.smiles)
        if props is None:
            raise InputValidationError("SMILES 无法解析，请检查分子结构字符串。")
        props["name"] = request.name
        result: dict[str, Any] = {"molecule": props}
        if request.include_analogs:
            gen = await asyncio.to_thread(
                analyze_generation,
                request.name,
                props["smiles"],
                top_k=request.top_k,
                min_sim=request.min_sim,
            )
            result["optimization"] = {
                "ok": gen.get("ok", False),
                "stats": gen.get("stats"),
                "analogs": gen.get("analogs", []),
                "table_md": gen.get("table_md", ""),
            }
        return result

    async def build_demo_run(self) -> dict[str, Any]:
        """Build an offline guided walkthrough using real RDKit calculations and local RAG."""
        demo_candidates = [
            {
                "name": "gefitinib",
                "class": "一代 EGFR 靶向药（吉非替尼）",
                "smiles": "COc1cc2ncnc(Nc3ccc(F)c(Cl)c3)c2cc1OCCCN1CCOCC1",
                "note": "经典口服肺癌靶向药",
            },
            {
                "name": "erlotinib",
                "class": "一代 EGFR 靶向药（厄洛替尼）",
                "smiles": "COCCOc1cc2ncnc(Nc3cccc(C#C)c3)c2cc1OCCOC",
                "note": "同代代表口服药物",
            },
            {
                "name": "osimertinib",
                "class": "三代 EGFR 靶向药（奥希替尼）",
                "smiles": "COc1cc(N(C)CCN(C)C)c(NC(=O)C=C)cc1Nc1nccc(-c2cn(C)c3ccccc23)n1",
                "note": "用于克服 T790M 耐药突变",
            },
            {
                "name": "lapatinib",
                "class": "双靶点抑制剂（拉帕替尼）",
                "smiles": "CS(=O)(=O)CCNCc1ccc(-c2ccc3ncnc(Nc4ccc(OCc5cccc(F)c5)c(Cl)c4)c3c2)o1",
                "note": "分子量较大，常作对比对照",
            },
        ]

        local_search = await self.workflow.knowledge.search_local("EGFR 抑制剂 耐药", top=4, use_embeddings=False)
        local_docs = local_search.get("results", [])

        raw_molecules = await self.chemistry.analyze_candidates(demo_candidates)
        from drugagent.tools.chemistry import render_molecule_table
        from drugagent.tools.generation import pick_parent

        mol_table_md = render_molecule_table(raw_molecules)
        parent = pick_parent(raw_molecules)
        assert parent is not None
        gen = await asyncio.to_thread(
            analyze_generation,
            parent["name"],
            parent["smiles"],
            top_k=6,
            min_sim=0.4,
        )

        best_analog = (gen.get("analogs") or [None])[0]
        passing_count = sum(1 for row in raw_molecules if row.get("lipinski_pass"))
        best_analog_line = (
            f"其中排名第一的改良方案 **{best_analog['id']}（{best_analog['label']}）**"
            f"把类药性评分从 {parent['QED']} 提升到了 **{best_analog['QED']}（ΔQED {best_analog['dqed']:+.3f}）**，"
            f"同时保留了 **{int(round(best_analog['sim'] * 100))}%** 的原结构特征。"
            if best_analog
            else "当前参数下未筛出评分更高的类似物。"
        )

        lit_text = (
            "**一句话看懂**：EGFR 是肺癌细胞表面常见的“生长开关”，当它发生突变时会促使肿瘤失控增殖；"
            "EGFR 抑制剂就像精准卡住这个开关的“小钥匙”，目前已经发展到能克服常见耐药突变的第三代药物。\n\n"
            "**核心资料要点（来自内置本地知识库）**：\n"
            "- **靶点意义**：EGFR 是非小细胞肺癌（NSCLC）最核心的靶向治疗靶点之一（来源：EGFR 靶点与非小细胞肺癌）。\n"
            "- **代际演进**：一代药物（如吉非替尼、厄洛替尼）疗效明确但易出现 T790M 耐药突变，三代药物（如奥希替尼）专门覆盖该耐药位点（来源：EGFR 抑制剂的代际与耐药）。\n"
            "- **早期筛选逻辑**：在新药研发早期，先用 Lipinski 口服规则和 QED 综合评分快速筛掉“难吸收、不像药”的候选分子，可大幅降低实验成本（来源：Lipinski 五规则、QED 类药性定量估计）。"
        )

        mol_text = (
            f"**一句话结论**：本次评估的 {len(raw_molecules)} 个经典药物中，共有 **{passing_count} 个通过口服基础体检（Lipinski）**，"
            f"综合“像药程度（QED）”最高的是 **{parent['name']}（{parent['QED']}）**；"
            "而拉帕替尼（lapatinib）分子量超过 500 且偏亲油，属于典型“超出常规口服阈值、需要制剂优化”的对照案例。\n\n"
            "**为什么这样判断**：\n"
            "- **分子量（MW）与油水性（logP）**：口服药片通常希望分子量 ≤ 500、油水均衡（logP ≤ 5），否则更难穿过肠道进入血液。\n"
            "- **综合评分（QED）**：满分 1.0，数值越高代表分子的理化性质越接近历史上已经成功上市的口服药物。"
        )

        stats = gen["stats"]
        opt_text = (
            f"**通俗结论**：把表现最佳的 **{parent['name']}** 当作“底稿”，程序自动尝试了 15 种药物化学常见的小改动（就像给配方替换一个小零件），"
            f"共生成 **{stats['generated']} 个新分子**，其中 **{stats['filtered']} 个通过基础口服体检**，**{stats['improved']} 个综合评分高于原药**。\n\n"
            f"**亮点与提醒**：{best_analog_line} 需要强调的是，这些改动仅基于计算机理化规则推演，真实药效与安全性仍需后续分子对接和细胞实验验证。"
        )

        report_summary = (
            "**一句话总览**\n"
            f"本次示例以「EGFR 肺癌靶向药」为例，展示了 AI 辅助早期药物筛选的完整 4 步："
            f"先查证靶点与耐药背景，再用 RDKit 给 {len(raw_molecules)} 个候选药物做“成药体检”，"
            f"最后以 **{parent['name']}** 为起点自动探索出 {stats['improved']} 个评分更高的改良候选结构。\n\n"
            "**候选排序与通俗点评**\n"
            + "\n".join(
                f"- **{row['name']}**：综合类药性 QED `{row['QED']}`，分子量 `{row['MW']}`，"
                f"口服基础体检 **{'通过' if row.get('lipinski_pass') else '未通过'}**"
                for row in sorted(raw_molecules, key=lambda r: -(r.get("QED") or 0))
            )
            + "\n\n**下一步建议**\n"
            "1. 对评分提升最明显的类似物（如 A1、A2）进行蛋白结合对接（Docking），验证改动是否仍能紧密结合 EGFR 靶点；\n"
            "2. 配置任意 OpenAI 兼容模型密钥后，即可输入你自己的疾病主题与候选分子，启动实时在线文献检索与 AI 深度评审。"
        )

        refs_md = (
            "## 参考来源（示例模式 · 本地知识库）\n\n"
            + "\n".join(
                f"- {doc.get('title', '')}（{doc.get('source', '本地知识库')}）"
                for doc in local_docs
            )
        )

        return {
            "is_demo": True,
            "run_id": "demo-walkthrough",
            "topic": "EGFR 抑制剂（免密钥互动示例）",
            "elapsed": 0.4,
            "candidate_count": len(raw_molecules),
            "provider_model": "离线演示 · RDKit 实时计算",
            "stages": {
                "literature": {
                    "text": lit_text,
                    "local": local_docs,
                    "papers": [],
                    "warnings": ["当前为免密钥互动演示：本阶段展示内置知识库与示例综述；配置模型后将实时检索 PubMed 论文并由 AI 总结。"],
                    "search_query": "EGFR inhibitors T790M",
                    "retrieval_mode": "bm25",
                },
                "molecules": {
                    "text": mol_text,
                    "table_md": mol_table_md,
                    "molecules": raw_molecules,
                    "warnings": [],
                },
                "optimization": {
                    "text": opt_text,
                    "table_md": gen.get("table_md", ""),
                    "analogs": gen.get("analogs", []),
                    "parent": parent["name"],
                    "parent_props": (gen.get("parent") or {}).get("props"),
                    "stats": stats,
                },
                "report": {
                    "text": report_summary,
                    "refs": refs_md,
                },
            },
        }
