"""Explicit dependency injection container (replaces hidden module-level singletons)."""
from __future__ import annotations

from dataclasses import dataclass

import httpx

from drugagent.agents.workflow import DiscoveryWorkflow
from drugagent.config import Settings
from drugagent.images import MoleculeImageRenderer
from drugagent.llm.client import AsyncLLMClient
from drugagent.service import AnalysisService
from drugagent.storage.history import RunHistoryStore
from drugagent.storage.reports import ReportStore
from drugagent.tools.chemistry import ChemistryToolkit
from drugagent.tools.literature import KnowledgeBase


@dataclass
class AppContainer:
    """Owns all wired application components and cleanly releases resources on shutdown."""

    settings: Settings
    http_client: httpx.AsyncClient
    llm: AsyncLLMClient
    knowledge: KnowledgeBase
    chemistry: ChemistryToolkit
    images: MoleculeImageRenderer
    reports: ReportStore
    history: RunHistoryStore
    workflow: DiscoveryWorkflow
    service: AnalysisService

    @classmethod
    def build(
        cls,
        settings: Settings | None = None,
        *,
        llm: AsyncLLMClient | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> AppContainer:
        cfg = settings or Settings.from_env()
        http = http_client or httpx.AsyncClient(timeout=cfg.http_timeout, follow_redirects=True)
        llm_client = llm or AsyncLLMClient(cfg.providers, embedding=cfg.embedding)
        knowledge = KnowledgeBase(
            corpus_path=cfg.corpus_path,
            paper_cache_path=cfg.paper_cache_path,
            embed_cache_path=cfg.embed_cache_path,
            embed_fn=llm_client.embed,
            http_client=http,
            timeout=cfg.http_timeout,
        )
        chemistry = ChemistryToolkit(
            candidates_csv=cfg.candidates_csv_path,
            smiles_cache_path=cfg.smiles_cache_path,
            http_client=http,
            concurrency=cfg.pubchem_concurrency,
            timeout=cfg.http_timeout,
        )
        images = MoleculeImageRenderer(smiles_lookup=chemistry.fetch_smiles_from_pubchem)
        reports = ReportStore(cfg.reports_dir)
        history = RunHistoryStore(cfg.resolved_history_db)
        workflow = DiscoveryWorkflow(llm=llm_client, knowledge=knowledge, chemistry=chemistry)
        service = AnalysisService(
            reports=reports,
            history=history,
            llm=llm_client,
            chemistry=chemistry,
            workflow=workflow,
        )
        return cls(
            settings=cfg,
            http_client=http,
            llm=llm_client,
            knowledge=knowledge,
            chemistry=chemistry,
            images=images,
            reports=reports,
            history=history,
            workflow=workflow,
            service=service,
        )

    async def aclose(self) -> None:
        await self.llm.aclose()
        await self.http_client.aclose()
