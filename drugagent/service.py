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
