"""AsyncAgent supporting native OpenAI Tool Calling, streaming deltas, and JSON protocol fallback."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import inspect
import json
import logging
from typing import Any

from drugagent.errors import ProviderError
from drugagent.llm.client import AsyncLLMClient, ToolCallRequest, parse_json_object

logger = logging.getLogger(__name__)

DeltaCallback = Callable[[str], Awaitable[None]]
ToolCallCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


@dataclass(slots=True)
class ToolSpec:
    """Typed tool descriptor convertible to OpenAI function-calling schema."""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Any]

    def to_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    async def invoke(self, args: dict[str, Any]) -> Any:
        result = self.handler(**args)
        if inspect.isawaitable(result):
            return await result
        return result


@dataclass(slots=True)
class AgentResult:
    agent: str
    text: str
    tool_log: list[dict[str, Any]] = field(default_factory=list)
    provider: str = ""
    model: str = ""


def _unwrap_legacy_final(text: str) -> str:
    """If a model or mock replies with legacy `{"action":"final","text":"..."}`, unwrap it cleanly."""
    parsed = parse_json_object(text)
    if parsed and parsed.get("action") == "final":
        inner = parsed.get("text")
        return inner.strip() if isinstance(inner, str) else ""
    return text.strip()


class AsyncAgent:
    """Specialist agent supporting native OpenAI tools, concurrent tool calls, and live streaming."""

    def __init__(
        self,
        name: str,
        system: str,
        llm: AsyncLLMClient,
        *,
        tools: list[ToolSpec] | None = None,
        max_steps: int = 4,
        temperature: float = 0.3,
    ):
        self.name = name
        self.system = system
        self.llm = llm
        self.tools = {spec.name: spec for spec in (tools or [])}
        self.max_steps = max(1, max_steps)
        self.temperature = temperature

    async def _execute_tool(
        self,
        call: ToolCallRequest,
        on_tool_call: ToolCallCallback | None,
    ) -> tuple[dict[str, Any], str]:
        if call.name not in self.tools:
            available = ", ".join(self.tools)
            return (
                {"tool": call.name, "args": call.arguments, "result": None, "ok": False},
                f"未知工具 {call.name}，可用工具：{available}",
            )
        if on_tool_call is not None:
            await on_tool_call(call.name, call.arguments)
        spec = self.tools[call.name]
        try:
            result = await spec.invoke(call.arguments)
            serialized = json.dumps(result, ensure_ascii=False)[:4500]
            return (
                {"tool": call.name, "args": call.arguments, "result": result, "ok": True},
                serialized,
            )
        except Exception as exc:
            logger.warning("Agent %s tool %s failed: %s", self.name, call.name, type(exc).__name__)
            return (
                {"tool": call.name, "args": call.arguments, "result": None, "ok": False},
                f"[工具执行失败] {type(exc).__name__}: {str(exc)[:180]}",
            )

    async def run(
        self,
        task: str,
        context: str = "",
        *,
        on_delta: DeltaCallback | None = None,
        on_tool_call: ToolCallCallback | None = None,
    ) -> AgentResult:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.system},
            {"role": "user", "content": f"任务：{task}\n\n背景信息：\n{context}"},
        ]

        # Fast streaming path for tool-free specialist agents (molecules, optimization, synthesis).
        if not self.tools:
            chunks: list[str] = []
            async for piece in self.llm.stream_text(messages, temperature=self.temperature):
                chunks.append(piece)
                # Suppress raw JSON delta noise only if stream starts with legacy JSON wrapper.
                if on_delta is not None and not (len(chunks) == 1 and piece.lstrip().startswith('{"action"')):
                    await on_delta(piece)
            raw_text = "".join(chunks).strip()
            parsed = parse_json_object(raw_text)
            if parsed and "action" in parsed:
                if parsed.get("action") != "final":
                    raise ProviderError(f"{self.name}返回了无法识别的操作，请重试。")
                final_text = _unwrap_legacy_final(raw_text)
                if final_text and on_delta is not None and raw_text.lstrip().startswith('{"action"'):
                    await on_delta(final_text)
            else:
                final_text = raw_text
            if not final_text:
                raise ProviderError(f"{self.name}未返回有效结论，请重试。")
            return AgentResult(agent=self.name, text=final_text)

        # Tool-enabled loop: prefers native OpenAI tool calling, with automatic legacy JSON fallback.
        openai_tools = [spec.to_openai_tool() for spec in self.tools.values()]
        tool_log: list[dict[str, Any]] = []

        for _ in range(self.max_steps):
            response = await self.llm.complete(
                messages,
                tools=openai_tools,
                temperature=self.temperature,
            )

            if response.tool_calls:
                messages.append(
                    {
                        "role": "assistant",
                        "content": response.content or None,
                        "tool_calls": [
                            {
                                "id": call.id,
                                "type": "function",
                                "function": {
                                    "name": call.name,
                                    "arguments": call.raw_arguments
                                    or json.dumps(call.arguments, ensure_ascii=False),
                                },
                            }
                            for call in response.tool_calls
                        ],
                    }
                )
                results = await asyncio.gather(
                    *(self._execute_tool(call, on_tool_call) for call in response.tool_calls)
                )
                for call, (log_entry, payload_text) in zip(response.tool_calls, results):
                    tool_log.append(log_entry)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "content": payload_text,
                        }
                    )
                continue

            # Check for legacy JSON tool protocol fallback if provider/model returned JSON instructions.
            parsed = parse_json_object(response.content)
            if parsed and "action" in parsed:
                action = parsed.get("action")
                if action == "tool":
                    call_name = str(parsed.get("name") or "")
                    call_args = parsed.get("args") if isinstance(parsed.get("args"), dict) else {}
                    log_entry, payload_text = await self._execute_tool(
                        ToolCallRequest(id="legacy", name=call_name, arguments=call_args),
                        on_tool_call,
                    )
                    tool_log.append(log_entry)
                    messages.append({"role": "assistant", "content": response.content})
                    messages.append(
                        {
                            "role": "user",
                            "content": f"[工具 {call_name} 结果]\n{payload_text}",
                        }
                    )
                    continue
                if action == "final":
                    final_text = _unwrap_legacy_final(response.content)
                    if not final_text:
                        raise ProviderError(f"{self.name}未返回有效结论，请重试。")
                    if on_delta is not None:
                        await on_delta(final_text)
                    return AgentResult(
                        agent=self.name,
                        text=final_text,
                        tool_log=tool_log,
                        provider=response.provider,
                        model=response.model,
                    )
                raise ProviderError(f"{self.name}返回了无法识别的操作，请重试。")

            final_text = response.content.strip()
            if not final_text:
                raise ProviderError(f"{self.name}未返回有效结论，请重试。")
            if on_delta is not None:
                await on_delta(final_text)
            return AgentResult(
                agent=self.name,
                text=final_text,
                tool_log=tool_log,
                provider=response.provider,
                model=response.model,
            )

        raise ProviderError(f"{self.name}已达到最大工具调用步数，尚未得出结论，请重试。")
