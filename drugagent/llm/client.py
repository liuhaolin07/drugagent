"""Async OpenAI-compatible client with native tool calling, streaming, and provider fallback."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
import json
import logging
from typing import Any

from openai import AsyncOpenAI, BadRequestError, UnprocessableEntityError

from drugagent.config import EmbeddingConfig, ProviderConfig
from drugagent.errors import MissingProviderError, ProviderError

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ToolCallRequest:
    """Normalized tool call returned by an LLM provider."""

    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = ""


@dataclass(slots=True)
class LLMResponse:
    """Normalized completion result supporting text and native tool calls."""

    content: str = ""
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    provider: str = ""
    model: str = ""
    used_native_tools: bool = False


def parse_json_object(text: str | None) -> dict[str, Any] | None:
    """Extract a JSON object from model text, tolerating code fences and prose."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(stripped[start : end + 1])
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_tool_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        recovered = parse_json_object(raw)
        return recovered if isinstance(recovered, dict) else {}


class AsyncLLMClient:
    """Provider-agnostic OpenAI-compatible async client with fallback, tools, and streaming."""

    def __init__(
        self,
        providers: Sequence[ProviderConfig],
        embedding: EmbeddingConfig | None = None,
        client_factory: Callable[..., Any] = AsyncOpenAI,
    ):
        self.providers = list(providers)
        self.embedding = embedding
        self._client_factory = client_factory
        self._clients: list[tuple[ProviderConfig, Any]] | None = None
        self._embedding_client: tuple[EmbeddingConfig, Any] | None = None
        self._lock = asyncio.Lock()

    def available(self) -> bool:
        return any(p.configured for p in self.providers)

    def provider_status(self) -> list[dict[str, object]]:
        """Public provider metadata (never includes secrets or remote errors)."""
        return [p.public_metadata() for p in self.providers]

    def primary_model_label(self) -> str | None:
        for provider in self.providers:
            if provider.configured:
                return f"{provider.name}/{provider.model}"
        return None

    async def _ensure_clients(self) -> list[tuple[ProviderConfig, Any]]:
        if self._clients is not None:
            return self._clients
        async with self._lock:
            if self._clients is None:
                initialized = [
                    (
                        provider,
                        self._client_factory(
                            api_key=provider.api_key.get_secret_value(),
                            base_url=provider.base_url,
                            timeout=provider.timeout,
                            max_retries=1,
                        ),
                    )
                    for provider in self.providers
                    if provider.configured
                ]
                if not initialized:
                    raise MissingProviderError()
                self._clients = initialized
            return self._clients

    async def _ensure_embedding_client(self) -> tuple[EmbeddingConfig, Any] | None:
        if self.embedding is None or not self.embedding.configured:
            return None
        if self._embedding_client is not None:
            return self._embedding_client
        async with self._lock:
            if self._embedding_client is None and self.embedding and self.embedding.configured:
                client = self._client_factory(
                    api_key=self.embedding.api_key.get_secret_value(),
                    base_url=self.embedding.base_url,
                    timeout=self.embedding.timeout,
                    max_retries=1,
                )
                self._embedding_client = (self.embedding, client)
            return self._embedding_client

    async def aclose(self) -> None:
        """Close underlying async HTTP clients cleanly."""
        clients = list(self._clients or [])
        if self._embedding_client is not None:
            clients.append(self._embedding_client)
        self._clients = None
        self._embedding_client = None
        for _, client in clients:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                result = close_fn()
                if asyncio.iscoroutine(result):
                    await result

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        temperature: float = 0.3,
    ) -> LLMResponse:
        """Invoke chat completion across providers with graceful tool/format fallback."""
        for provider, client in await self._ensure_clients():
            use_tools = bool(tools) and provider.supports_tools
            kwargs: dict[str, Any] = {
                "model": provider.model,
                "messages": messages,
                "temperature": temperature,
            }
            if use_tools:
                kwargs["tools"] = tools
                kwargs["tool_choice"] = "auto"
            if response_format and not use_tools:
                kwargs["response_format"] = response_format

            try:
                response = await client.chat.completions.create(**kwargs)
            except (BadRequestError, UnprocessableEntityError):
                # Some OpenAI-compatible gateways reject tools or response_format; retry plain chat.
                if "tools" in kwargs or "response_format" in kwargs:
                    logger.info(
                        "Provider %s rejected optional tool/format params; retrying plain completion",
                        provider.name,
                    )
                    kwargs.pop("tools", None)
                    kwargs.pop("tool_choice", None)
                    kwargs.pop("response_format", None)
                    use_tools = False
                    try:
                        response = await client.chat.completions.create(**kwargs)
                    except Exception:
                        logger.warning("Provider %s fallback completion failed", provider.name)
                        continue
                else:
                    logger.warning("Provider %s bad request; trying next provider", provider.name)
                    continue
            except Exception:
                logger.warning("Provider %s chat failed; trying fallback", provider.name)
                continue

            choice = response.choices[0] if getattr(response, "choices", None) else None
            message = getattr(choice, "message", None)
            if message is None:
                logger.warning("Provider %s returned empty choices; trying fallback", provider.name)
                continue

            content = (getattr(message, "content", None) or "").strip()
            raw_tool_calls = getattr(message, "tool_calls", None) or []
            parsed_calls: list[ToolCallRequest] = []
            for idx, call in enumerate(raw_tool_calls):
                fn = getattr(call, "function", None)
                name = getattr(fn, "name", None) if fn is not None else None
                raw_args = getattr(fn, "arguments", "") if fn is not None else ""
                if name:
                    parsed_calls.append(
                        ToolCallRequest(
                            id=str(getattr(call, "id", None) or f"call_{idx}"),
                            name=str(name),
                            arguments=_parse_tool_arguments(raw_args),
                            raw_arguments=raw_args if isinstance(raw_args, str) else json.dumps(raw_args),
                        )
                    )

            if not content and not parsed_calls:
                logger.warning("Provider %s returned blank message; trying fallback", provider.name)
                continue

            return LLMResponse(
                content=content,
                tool_calls=parsed_calls,
                provider=provider.name,
                model=provider.model,
                used_native_tools=use_tools,
            )

        raise ProviderError("模型服务调用失败，请检查凭证、网络访问和模型配额后重试。")

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.3,
        response_format: dict[str, Any] | None = None,
    ) -> str:
        """Convenience text-only completion returning stripped content."""
        result = await self.complete(
            messages,
            temperature=temperature,
            response_format=response_format,
        )
        if not result.content:
            raise ProviderError("模型返回为空，请重试。")
        return result.content

    async def stream_text(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.3,
    ) -> AsyncIterator[str]:
        """Stream text tokens from the first working provider, falling back smoothly."""
        for provider, client in await self._ensure_clients():
            emitted = False
            if provider.supports_streaming:
                try:
                    stream = await client.chat.completions.create(
                        model=provider.model,
                        messages=messages,
                        temperature=temperature,
                        stream=True,
                    )
                    async for chunk in stream:
                        choices = getattr(chunk, "choices", None) or []
                        if not choices:
                            continue
                        delta = getattr(choices[0], "delta", None)
                        piece = getattr(delta, "content", None)
                        if piece:
                            emitted = True
                            yield piece
                    if emitted:
                        return
                except Exception:
                    if emitted:
                        raise ProviderError("模型流式输出中断，请重试。") from None
                    logger.warning(
                        "Provider %s streaming failed before first token; trying fallback",
                        provider.name,
                    )

            # Fallback to non-streaming completion on this provider if streaming is disabled or failed cleanly.
            try:
                response = await client.chat.completions.create(
                    model=provider.model,
                    messages=messages,
                    temperature=temperature,
                )
                choice = response.choices[0] if getattr(response, "choices", None) else None
                content = (getattr(getattr(choice, "message", None), "content", None) or "").strip()
                if content:
                    yield content
                    return
            except Exception:
                logger.warning("Provider %s non-stream fallback failed; trying next provider", provider.name)

        raise ProviderError("模型服务调用失败，请检查凭证、网络访问和模型配额后重试。")

    async def embed(self, texts: list[str]) -> list[list[float]] | None:
        """Compute embeddings via configured embedding provider; returns None on fallback to BM25."""
        if not texts:
            return []
        pair = await self._ensure_embedding_client()
        if pair is None:
            return None
        config, client = pair
        try:
            response = await client.embeddings.create(model=config.model, input=texts)
            ordered = sorted(response.data, key=lambda item: item.index)
            vectors = [list(item.embedding) for item in ordered]
            return vectors if len(vectors) == len(texts) else None
        except Exception:
            logger.info("Embedding unavailable (%s/%s); falling back to BM25", config.name, config.model)
            return None
