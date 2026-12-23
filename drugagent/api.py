"""Async FastAPI application factory, REST endpoints, and SSE streaming adapters."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
import logging
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from drugagent import __version__
from drugagent.config import Settings
from drugagent.container import AppContainer
from drugagent.errors import InputValidationError
from drugagent.schemas import AnalysisRequest, MoleculeInspectRequest

logger = logging.getLogger(__name__)

_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#163c35"/>'
    '<text x="17" y="45" font-family="Georgia,serif" font-size="36" fill="#d9efd0">D</text>'
    '<circle cx="48" cy="44" r="5" fill="#9ccf7e"/>'
    "</svg>"
)


def _format_sse(event: dict[str, Any]) -> str:
    return "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"


def create_app(
    settings: Settings | None = None,
    container: AppContainer | None = None,
) -> FastAPI:
    owns_container = container is None
    app_container = container or AppContainer.build(settings)
    cfg = app_container.settings

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            if owns_container:
                await app_container.aclose()

    app = FastAPI(title="DrugAgent", version=__version__, lifespan=lifespan)
    app.state.container = app_container
    app.state.analysis = app_container.service
    app.state.reports = app_container.reports
    app.state.history = app_container.history

    app.mount("/static", StaticFiles(directory=cfg.web_dir), name="static")

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(cfg.web_dir / "index.html", media_type="text/html")

    @app.get("/marked.min.js", include_in_schema=False)
    async def marked_js():
        return FileResponse(cfg.web_dir / "marked.min.js", media_type="application/javascript")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        return Response(_FAVICON_SVG, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/api/health")
    async def health():
        return {
            "status": "ok",
            "version": __version__,
            "analysis_configured": app_container.llm.available(),
            "default_provider": app_container.llm.primary_model_label(),
            "providers": app_container.llm.provider_status(),
            "capabilities": {
                "local_search": True,
                "molecule_drawing": True,
                "molecule_inspection": True,
                "custom_candidates": True,
                "streaming": True,
                "run_history": True,
            },
            "history_count": app_container.history.count(),
            "note": "配置状态不代表远程服务连通性。",
        }

    @app.get("/api/candidates")
    async def candidates():
        return {
            "candidates": app_container.chemistry.load_default_candidates(),
            "scope": "内置 EGFR 演示候选集（支持切换预设或自定义输入名称 / SMILES）",
            "presets": app_container.chemistry.list_presets(),
        }

    @app.get("/api/search")
    async def local_search(
        query: str = Query(min_length=1, max_length=200),
        top: int = Query(default=4, ge=1, le=20),
    ):
        cleaned = query.strip()
        if not cleaned:
            raise HTTPException(422, "检索词不能为空")
        return await app_container.knowledge.search_local(cleaned, top=top)

    @app.get("/api/molimg")
    async def molimg(
        name: str | None = Query(default=None, max_length=200),
        smiles: str | None = Query(default=None, max_length=4000),
    ):
        cleaned_name = name.strip() if name else None
        cleaned_smiles = smiles.strip() if smiles else None
        if not cleaned_name and not cleaned_smiles:
            return Response(
                json.dumps({"error": "需要 name 或 smiles 参数"}, ensure_ascii=False),
                status_code=400,
                media_type="application/json",
            )
        try:
            png = await app_container.images.render(
                name=None if cleaned_smiles else cleaned_name.lower(),
                smiles=cleaned_smiles,
            )
            return Response(
                png,
                media_type="image/png",
                headers={"Cache-Control": "private, max-age=3600"},
            )
        except ValueError:
            raise HTTPException(404, "SMILES 解析失败") from None
        except Exception:
            logger.warning("Molecule image source unavailable")
            raise HTTPException(502, "分子数据获取失败，请检查 PubChem 访问或直接提供 SMILES。") from None

    @app.post("/api/molecules/inspect")
    async def inspect_molecule(payload: MoleculeInspectRequest):
        try:
            return await app_container.service.inspect_molecule(payload)
        except InputValidationError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/api/demo")
    async def demo_walkthrough():
        """Keyless interactive demo computed live with RDKit + local knowledge base."""
        return await app_container.service.build_demo_run()

    async def _stream_run(run_request: AnalysisRequest, http_request: Request) -> AsyncIterator[str]:
        async for event in app_container.service.stream_events(run_request):
            if await http_request.is_disconnected():
                break
            yield _format_sse(event)

    @app.get("/api/run")
    async def run_get(
        http_request: Request,
        topic: str = Query(default="EGFR 抑制剂", min_length=1, max_length=200),
        top_k: int = Query(default=6, ge=1, le=20),
        min_sim: float = Query(default=0.4, ge=0.0, le=1.0),
        parent_name: str | None = Query(default=None, max_length=120),
    ):
        if not topic.strip():
            raise HTTPException(422, "研究主题不能为空")
        run_request = AnalysisRequest(
            topic=topic.strip(),
            top_k=top_k,
            min_sim=min_sim,
            parent_name=parent_name,
        )
        return StreamingResponse(
            _stream_run(run_request, http_request),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/runs")
    async def run_post(payload: AnalysisRequest, http_request: Request):
        return StreamingResponse(
            _stream_run(payload, http_request),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/runs")
    async def list_runs(
        limit: int = Query(default=50, ge=1, le=200),
        q: str | None = Query(default=None, max_length=200),
    ):
        runs = app_container.history.list_runs(limit=limit, query=q)
        return {"runs": [item.model_dump() for item in runs]}

    @app.get("/api/runs/{run_id}")
    async def get_run(run_id: str):
        detail = app_container.history.get_run(run_id)
        if detail is None:
            raise HTTPException(404, "未找到对应的分析记录")
        return detail.model_dump()

    @app.delete("/api/runs/{run_id}")
    async def delete_run(run_id: str):
        deleted = app_container.history.delete_run(run_id)
        if not deleted:
            raise HTTPException(404, "未找到对应的分析记录")
        return {"deleted": True, "run_id": run_id}

    @app.get("/api/reports")
    async def list_reports():
        return {"reports": app_container.reports.list()}

    @app.get("/api/reports/{name}")
    async def download_report(name: str):
        try:
            path = app_container.reports.resolve(name)
        except FileNotFoundError:
            raise HTTPException(404, "报告不存在") from None
        return FileResponse(
            path,
            media_type="text/markdown; charset=utf-8",
            filename=path.name,
        )

    return app
