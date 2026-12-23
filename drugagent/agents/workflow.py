"""Four-stage async discovery workflow with concurrent I/O and live event streaming."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
import json
import logging
from typing import Any

from drugagent.agents.base import AsyncAgent, ToolSpec
from drugagent.agents.prompts import (
    LITERATURE_AGENT_SYSTEM,
    MOLECULE_AGENT_SYSTEM,
    OPTIMIZATION_AGENT_SYSTEM,
    QUERY_TRANSLATOR_SYSTEM,
    SYNTHESIS_AGENT_SYSTEM,
)
from drugagent.errors import DataSourceError
from drugagent.llm.client import AsyncLLMClient, parse_json_object
from drugagent.schemas import AnalysisRequest, CandidateInput
from drugagent.tools.chemistry import ChemistryToolkit, render_molecule_table
from drugagent.tools.generation import analyze_generation, pick_parent
from drugagent.tools.literature import KnowledgeBase

logger = logging.getLogger(__name__)


def render_references(papers: Sequence[dict[str, Any]] | None, local: Sequence[dict[str, Any]] | None) -> str:
    """Deterministically generate verified PubMed + local knowledge references."""
    lines = ["## 参考文献（代码生成 · 真实来源）", ""]
    count = 0
    for paper in papers or []:
        if not isinstance(paper, dict) or paper.get("error"):
            continue
        count += 1
        lines.append(
            f"{count}. [PMID:{paper.get('pmid', '')}] {paper.get('title', '')} "
            f"— *{paper.get('journal', '')} {paper.get('year', '')}*"
        )
    if count == 0:
        lines.append("（本次未获取到 PubMed 论文）")
    lines.append("")
    lines.append("**本地知识条目**：")
    local_count = 0
    for item in local or []:
        if isinstance(item, dict) and not item.get("error"):
            local_count += 1
            lines.append(f"- {item.get('title', '')}（{item.get('source', '本地知识库')}）")
    if local_count == 0:
        lines.append("- （暂无匹配本地知识条目）")
    return "\n".join(lines)


class DiscoveryWorkflow:
    """Orchestrates Literature -> Molecules -> Optimization -> Synthesis asynchronously."""

    def __init__(
        self,
        *,
        llm: AsyncLLMClient,
        knowledge: KnowledgeBase,
        chemistry: ChemistryToolkit,
    ):
        self.llm = llm
        self.knowledge = knowledge
        self.chemistry = chemistry

        self.lit_agent = AsyncAgent(
            "文献检索员",
            LITERATURE_AGENT_SYSTEM,
            llm,
            tools=[
                ToolSpec(
                    name="search_local",
                    description="检索本地药物发现知识库（内置语料与已缓存论文摘要）。",
                    parameters={
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "中文或英文检索关键词"},
                            "top": {"type": "integer", "description": "返回条目数", "default": 4},
                        },
                        "required": ["query"],
                    },
                    handler=self._tool_search_local,
                ),
                ToolSpec(
                    name="search_pubmed",
                    description="在线检索 PubMed 真实论文摘要并缓存至本地知识库。",
                    parameters={
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "英文 PubMed 检索式"},
                            "retmax": {"type": "integer", "description": "返回论文数", "default": 4},
                        },
                        "required": ["query"],
                    },
                    handler=self.knowledge.search_pubmed,
                ),
            ],
            max_steps=4,
        )
        self.mol_agent = AsyncAgent("分子分析员", MOLECULE_AGENT_SYSTEM, llm, max_steps=2)
        self.opt_agent = AsyncAgent("分子优化员", OPTIMIZATION_AGENT_SYSTEM, llm, max_steps=2)
        self.synth_agent = AsyncAgent("综合评审员", SYNTHESIS_AGENT_SYSTEM, llm, max_steps=2)

    async def _tool_search_local(self, query: str, top: int = 4) -> list[dict[str, Any]]:
        payload = await self.knowledge.search_local(query, top=max(1, min(int(top), 10)))
        return payload["results"]

    async def _translate_pubmed_query(self, topic: str) -> str:
        try:
            raw = await self.llm.chat(
                [
                    {"role": "system", "content": QUERY_TRANSLATOR_SYSTEM},
                    {"role": "user", "content": topic},
                ],
                temperature=0.1,
                response_format={"type": "json_object"},
            )
            parsed = parse_json_object(raw) or {}
            query = parsed.get("query")
            if isinstance(query, str) and query.strip():
                return query.strip()
        except Exception:
            logger.debug("PubMed query translation failed; falling back to raw topic", exc_info=True)
        return topic

    async def stream_stages(
        self,
        request: AnalysisRequest,
        candidates: Sequence[CandidateInput | dict[str, Any]],
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield fine-grained workflow events (`progress`, `tool_call`, `delta`, `stage`)."""
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

        async def emit(event: dict[str, Any]) -> None:
            await queue.put(event)

        async def producer() -> None:
            try:
                await self._run_pipeline(request, candidates, emit)
            except BaseException as exc:
                await queue.put({"type": "_internal_error", "error": exc})
            finally:
                await queue.put(None)

        task = asyncio.create_task(producer())
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                if item.get("type") == "_internal_error":
                    raise item["error"]
                yield item
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    async def _run_pipeline(
        self,
        request: AnalysisRequest,
        candidates: Sequence[CandidateInput | dict[str, Any]],
        emit,
    ) -> None:
        topic = request.topic

        # ── Stage 1: Literature (concurrent local RAG + PubMed + native tool agent) ──
        await emit({"type": "progress", "stage": "literature", "status": "running"})
        pubmed_query = await self._translate_pubmed_query(topic)

        async def _safe_local():
            return await self.knowledge.search_local(topic, top=4)

        async def _safe_pubmed():
            return await self.knowledge.search_pubmed(pubmed_query, retmax=4)

        local_res, pubmed_res = await asyncio.gather(
            _safe_local(), _safe_pubmed(), return_exceptions=True
        )

        lit_warnings: list[str] = []
        retrieval_mode = "bm25"
        if isinstance(local_res, Exception):
            local_docs: list[dict[str, Any]] = []
            lit_warnings.append("本地知识检索暂不可用。")
        else:
            local_docs = local_res.get("results", [])
            retrieval_mode = local_res.get("mode", "bm25")

        if isinstance(pubmed_res, Exception):
            papers: list[dict[str, Any]] = []
            lit_warnings.append("PubMed 暂不可用，本阶段仅使用已取得的知识来源。")
        else:
            papers = pubmed_res.get("results", [])

        lit_context = json.dumps(
            {"检索词": pubmed_query, "本地知识库": local_docs, "PubMed 论文": papers},
            ensure_ascii=False,
        )[:5500]

        async def lit_delta(chunk: str) -> None:
            await emit({"type": "delta", "stage": "literature", "delta": chunk})

        async def lit_tool(name: str, args: dict[str, Any]) -> None:
            await emit({"type": "tool_call", "stage": "literature", "tool": name, "args": args})

        lit_result = await self.lit_agent.run(
            f"围绕「{topic}」汇总 3-6 条最相关要点，每条注明来源（本地条目写标题 / 论文写 PMID）。",
            context=lit_context,
            on_delta=lit_delta,
            on_tool_call=lit_tool,
        )

        # Merge any supplemental papers fetched dynamically by native tool calls
        seen_pmids = {p.get("pmid") for p in papers if isinstance(p, dict)}
        for entry in lit_result.tool_log:
            if entry.get("tool") == "search_pubmed" and isinstance(entry.get("result"), dict):
                for extra in entry["result"].get("results", []):
                    if isinstance(extra, dict) and extra.get("pmid") not in seen_pmids:
                        papers.append(extra)
                        seen_pmids.add(extra.get("pmid"))

        lit_payload = {
            "text": lit_result.text,
            "papers": papers,
            "local": local_docs,
            "warnings": lit_warnings,
            "search_query": pubmed_query,
            "retrieval_mode": retrieval_mode,
            "tool_calls": [
                {"tool": item["tool"], "args": item["args"], "ok": item.get("ok", True)}
                for item in lit_result.tool_log
            ],
        }
        await emit({"type": "stage", "stage": "literature", "status": "done", "payload": lit_payload})

        # ── Stage 2: Molecules (concurrent PubChem lookup + RDKit + streaming analysis) ──
        await emit({"type": "progress", "stage": "molecules", "status": "running"})
        raw_molecules = await self.chemistry.analyze_candidates(candidates)
        valid_molecules = [row for row in raw_molecules if not row.get("error")]
        if not valid_molecules:
            raise DataSourceError("候选分子数据全部获取失败，请检查 PubChem 访问或 SMILES 格式后重试。")

        failed_names = [row.get("name", "?") for row in raw_molecules if row.get("error")]
        mol_warnings = (
            [f"部分分子未能解析或获取：{', '.join(failed_names)}"] if failed_names else []
        )
        mol_table_md = render_molecule_table(raw_molecules)

        async def mol_delta(chunk: str) -> None:
            await emit({"type": "delta", "stage": "molecules", "delta": chunk})

        mol_result = await self.mol_agent.run(
            "解读以下已计算的候选分子性质数据，给出中文初筛结论与核心对比。不要重复输出表格。",
            context=json.dumps(raw_molecules, ensure_ascii=False)[:6000],
            on_delta=mol_delta,
        )
        mol_payload = {
            "text": mol_result.text,
            "table_md": mol_table_md,
            "molecules": raw_molecules,
            "warnings": mol_warnings,
        }
        await emit({"type": "stage", "stage": "molecules", "status": "done", "payload": mol_payload})

        # ── Stage 3: Optimization (offloaded RDKit enumeration + streaming interpretation) ──
        await emit({"type": "progress", "stage": "optimization", "status": "running"})
        parent = pick_parent(raw_molecules, preferred_name=request.parent_name)
        gen: dict[str, Any] = {"ok": False, "error": "未找到可用的母体分子"}
        if parent:
            try:
                gen = await asyncio.to_thread(
                    analyze_generation,
                    parent["name"],
                    parent["smiles"],
                    top_k=request.top_k,
                    min_sim=request.min_sim,
                )
            except Exception as exc:
                gen = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:150]}"}

        gen_summary = {
            "母体": (parent or {}).get("name"),
            "母体性质": (gen.get("parent") or {}).get("props"),
            "统计": gen.get("stats"),
            "Top类似物": [
                {
                    key: row.get(key)
                    for key in ("id", "transform", "QED", "dqed", "logP", "dlogP", "similarity")
                }
                for row in gen.get("top", [])
            ],
        }

        async def opt_delta(chunk: str) -> None:
            await emit({"type": "delta", "stage": "optimization", "delta": chunk})

        if gen.get("ok"):
            opt_result = await self.opt_agent.run(
                f"解读对母体「{parent['name']}」的规则式类似物生成与优化结果。",
                context=json.dumps(gen_summary, ensure_ascii=False)[:4500],
                on_delta=opt_delta,
            )
            opt_text = opt_result.text
        else:
            opt_text = f"（本次未完成生成与优化：{gen.get('error', '未知原因')}）"
            await opt_delta(opt_text)

        opt_payload = {
            "text": opt_text,
            "table_md": gen.get("table_md", ""),
            "analogs": gen.get("analogs", []),
            "parent": (parent or {}).get("name"),
            "parent_props": (gen.get("parent") or {}).get("props"),
            "stats": gen.get("stats"),
        }
        await emit({"type": "stage", "stage": "optimization", "status": "done", "payload": opt_payload})

        # ── Stage 4: Synthesis Report (streaming review + deterministic tables & refs) ──
        await emit({"type": "progress", "stage": "report", "status": "running"})
        candidate_notes = [
            item.to_record() if isinstance(item, CandidateInput) else dict(item)
            for item in candidates
        ]
        synth_context = json.dumps(
            {
                "研究主题": topic,
                "文献要点": lit_result.text,
                "分子性质原始数据": raw_molecules,
                "分子生成与优化": gen_summary,
                "候选说明": candidate_notes,
            },
            ensure_ascii=False,
        )[:7500]

        async def rep_delta(chunk: str) -> None:
            await emit({"type": "delta", "stage": "report", "delta": chunk})

        rep_result = await self.synth_agent.run(
            "输出候选分子综合分析评审意见。仅解读给定数据，不输出表格或参考文献。",
            context=synth_context,
            on_delta=rep_delta,
        )
        refs_md = render_references(papers, local_docs)
        full_report_text = (
            rep_result.text
            + "\n\n### 候选分子性质表\n\n"
            + mol_table_md
            + "\n\n### 分子生成与优化\n\n"
            + (gen.get("table_md") or "（本次未生成类似物）")
        )
        rep_payload = {
            "text": full_report_text,
            "summary_text": rep_result.text,
            "refs": refs_md,
        }
        await emit({"type": "stage", "stage": "report", "status": "done", "payload": rep_payload})
