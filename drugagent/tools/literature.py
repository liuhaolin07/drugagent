"""Async local knowledge base and PubMed E-utilities retrieval (zero module singletons)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
import xml.etree.ElementTree as ET

import httpx

from drugagent.tools.cache import load_json, save_json
from drugagent.tools.retriever import EmbedFn, HybridRetriever


def doc_from_corpus(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": doc["id"],
        "title": doc["title"],
        "text": doc["text"],
        "tags": doc.get("tags", []),
        "source": "本地知识库",
    }


def doc_from_paper(paper: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"PMID:{paper['pmid']}",
        "title": paper["title"],
        "text": paper.get("abstract", ""),
        "tags": [],
        "source": f"PubMed·{paper.get('journal', '')}·{paper.get('year', '')}",
    }


def parse_pubmed_xml(content: bytes) -> list[dict[str, str]]:
    root = ET.fromstring(content)
    papers: list[dict[str, str]] = []
    for article in root.findall(".//PubmedArticle"):
        def get_text(path: str) -> str:
            el = article.find(path)
            return "".join(el.itertext()).strip() if el is not None else ""

        pmid = get_text(".//PMID")
        title = " ".join(get_text(".//ArticleTitle").split())
        journal = (
            article.findtext(".//Journal/ISOAbbreviation")
            or article.findtext(".//Journal/Title")
            or ""
        )
        year = (
            article.findtext(".//PubDate/Year")
            or (article.findtext(".//PubDate/MedlineDate") or "")[:4]
        )
        abstract = " ".join(
            " ".join(node.itertext()) for node in article.findall(".//Abstract/AbstractText")
        )
        papers.append(
            {
                "pmid": pmid,
                "title": title,
                "journal": journal,
                "year": year,
                "abstract": " ".join(abstract.split()),
            }
        )
    return papers


class KnowledgeBase:
    """Encapsulated local RAG corpus + async PubMed client with atomic paper cache."""

    def __init__(
        self,
        *,
        corpus_path: Path,
        paper_cache_path: Path,
        embed_cache_path: Path | None = None,
        embed_fn: EmbedFn | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 30.0,
    ):
        self.corpus_path = corpus_path
        self.paper_cache_path = paper_cache_path
        self._embed_cache_path = embed_cache_path
        self._embed_fn = embed_fn
        self._external_http = http_client is not None
        self._http = http_client
        self._timeout = timeout
        self._retriever: HybridRetriever | None = None
        self._lock = asyncio.Lock()

    async def _get_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self._timeout, follow_redirects=True)
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and not self._external_http:
            await self._http.aclose()
            self._http = None

    async def _ensure_retriever(self) -> HybridRetriever:
        if self._retriever is not None:
            return self._retriever
        async with self._lock:
            if self._retriever is None:
                retriever = HybridRetriever(
                    embed_fn=self._embed_fn,
                    cache_path=self._embed_cache_path,
                )
                corpus = load_json(self.corpus_path, [])
                cached_papers = load_json(self.paper_cache_path, [])
                docs = [doc_from_corpus(d) for d in corpus if isinstance(d, dict)]
                docs += [doc_from_paper(p) for p in cached_papers if isinstance(p, dict)]
                retriever.add(docs)
                self._retriever = retriever
            return self._retriever

    async def search_local(
        self,
        query: str,
        top: int = 4,
        *,
        use_embeddings: bool = True,
    ) -> dict[str, Any]:
        """Search built-in knowledge corpus + cached PubMed papers."""
        retriever = await self._ensure_retriever()
        hits, mode = await retriever.search(query, top=top, use_embeddings=use_embeddings)
        return {
            "mode": mode,
            "results": [
                {
                    "id": hit.get("id"),
                    "title": hit.get("title", ""),
                    "source": hit.get("source", ""),
                    "text": (hit.get("text") or "")[:500],
                }
                for hit in hits
            ],
        }

    async def search_pubmed(self, query: str, retmax: int = 4) -> dict[str, Any]:
        """Query PubMed E-utilities asynchronously and persist newly retrieved abstracts."""
        client = await self._get_http()
        search_resp = await client.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
            params={
                "db": "pubmed",
                "term": query,
                "retmax": retmax,
                "retmode": "json",
                "sort": "relevance",
            },
            timeout=self._timeout,
        )
        search_resp.raise_for_status()
        ids = search_resp.json().get("esearchresult", {}).get("idlist", [])
        if not ids:
            return {"note": "PubMed 无结果，请调整检索词", "results": [], "cached_new": 0}

        # Polite NCBI rate-limit pause without blocking the event loop
        await asyncio.sleep(0.35)

        fetch_resp = await client.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
            params={"db": "pubmed", "id": ",".join(ids), "retmode": "xml"},
            timeout=max(self._timeout, 40.0),
        )
        fetch_resp.raise_for_status()
        papers = parse_pubmed_xml(fetch_resp.content)

        async with self._lock:
            existing = load_json(self.paper_cache_path, [])
            if not isinstance(existing, list):
                existing = []
            have = {p.get("pmid") for p in existing if isinstance(p, dict)}
            new_papers = [p for p in papers if p.get("pmid") and p["pmid"] not in have]
            if new_papers:
                existing.extend(new_papers)
                await asyncio.to_thread(save_json, self.paper_cache_path, existing)
                if self._retriever is not None:
                    self._retriever.add([doc_from_paper(p) for p in new_papers])

        return {
            "results": [
                {
                    "pmid": p["pmid"],
                    "title": p["title"],
                    "journal": p.get("journal", ""),
                    "year": p.get("year", ""),
                    "abstract": (p.get("abstract") or "")[:600],
                }
                for p in papers
            ],
            "cached_new": len(new_papers),
        }
