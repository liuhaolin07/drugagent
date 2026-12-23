"""Hybrid semantic (embedding) + BM25 retriever with injected embedder and zero globals."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
import hashlib
import math
from pathlib import Path
import re
from typing import Any

from drugagent.tools.cache import load_json, save_json

EmbedFn = Callable[[list[str]], Awaitable[list[list[float]] | None]]


def tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", (text or "").lower())


def _sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return dot / (na * nb + 1e-9)


class HybridRetriever:
    """Semantic cosine retriever with persistent hash cache and automatic BM25 fallback."""

    def __init__(
        self,
        *,
        embed_fn: EmbedFn | None = None,
        cache_path: Path | None = None,
    ):
        self._embed_fn = embed_fn
        self._cache_path = cache_path
        self._lock = asyncio.Lock()
        self.docs: list[dict[str, Any]] = []
        cached = load_json(cache_path, {}) if cache_path else {}
        self._embeddings: dict[str, list[float]] = cached if isinstance(cached, dict) else {}

    def add(self, docs: Sequence[dict[str, Any]]) -> None:
        self.docs.extend(docs)

    @staticmethod
    def _doc_text(doc: dict[str, Any]) -> str:
        return f"{doc.get('title', '')}。{(doc.get('text') or '')[:1200]}"

    async def _embed_texts(self, texts: list[str]) -> list[list[float]] | None:
        if self._embed_fn is None:
            return None
        keys = [_sha1(t) for t in texts]
        missing_pairs = [(t, k) for t, k in zip(texts, keys) if k not in self._embeddings]
        if missing_pairs:
            # Deduplicate missing texts before calling remote API
            unique_missing: dict[str, str] = {}
            for text, key in missing_pairs:
                unique_missing.setdefault(key, text)
            ordered_keys = list(unique_missing.keys())
            ordered_texts = [unique_missing[k] for k in ordered_keys]
            vectors = await self._embed_fn(ordered_texts)
            if not vectors or len(vectors) != len(ordered_texts):
                return None
            for key, vector in zip(ordered_keys, vectors):
                self._embeddings[key] = vector
            if self._cache_path is not None:
                try:
                    await asyncio.to_thread(save_json, self._cache_path, dict(self._embeddings))
                except Exception:
                    pass
        return [self._embeddings[k] for k in keys]

    def _bm25_scores(self, query: str) -> list[tuple[float, int]]:
        docs = self.docs
        total_docs = len(docs)
        tokens_list = [tokenize(self._doc_text(doc)) for doc in docs]
        avgdl = sum(len(toks) for toks in tokens_list) / max(1, total_docs)
        doc_freq: dict[str, int] = {}
        for toks in tokens_list:
            for token in set(toks):
                doc_freq[token] = doc_freq.get(token, 0) + 1
        query_tokens = tokenize(query)
        k1, b = 1.5, 0.75
        scores: list[tuple[float, int]] = []
        for idx, toks in enumerate(tokens_list):
            tf: dict[str, int] = {}
            for token in toks:
                tf[token] = tf.get(token, 0) + 1
            score = 0.0
            for token in query_tokens:
                if token not in tf:
                    continue
                df = doc_freq.get(token, 0)
                idf = math.log(1 + (total_docs - df + 0.5) / (df + 0.5))
                score += idf * tf[token] * (k1 + 1) / (tf[token] + k1 * (1 - b + b * len(toks) / avgdl))
            scores.append((score, idx))
        return scores

    async def search(
        self,
        query: str,
        top: int = 4,
        *,
        use_embeddings: bool = True,
    ) -> tuple[list[dict[str, Any]], str]:
        """Return `(top_docs, mode)` where mode is `'semantic'` or `'bm25'`."""
        async with self._lock:
            if not self.docs:
                return [], "bm25"
            mode = "bm25"
            scores: list[tuple[float, int]] | None = None
            if use_embeddings and self._embed_fn is not None:
                query_vecs = await self._embed_texts([query])
                if query_vecs is not None:
                    doc_vecs = await self._embed_texts([self._doc_text(doc) for doc in self.docs])
                    if doc_vecs is not None:
                        scores = [(_cosine(query_vecs[0], vec), idx) for idx, vec in enumerate(doc_vecs)]
                        mode = "semantic"
            if scores is None:
                scores = self._bm25_scores(query)
                mode = "bm25"
            scores.sort(key=lambda pair: -pair[0])
            return [self.docs[idx] for _, idx in scores[:top]], mode
