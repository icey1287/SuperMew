from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Literal, Protocol

from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage
from langgraph.types import StreamPart

from backend.agent.context import AgentRuntimeContext
from backend.core.errors import AppError, ErrorCode
from backend.providers import (
    ProviderCallContext,
    ProviderCode,
    ProviderError,
    ProviderOperation,
    classify_provider_exception,
)
from backend.skills import SkillRegistryError


class CompiledAgent(Protocol):
    def astream(
        self,
        payload: dict[str, list[BaseMessage]],
        *,
        stream_mode: list[str],
        version: Literal["v2"],
        subgraphs: bool,
        config: dict[str, int],
        context: AgentRuntimeContext,
    ) -> AsyncGenerator[StreamPart]: ...


@dataclass(frozen=True)
class AgentRuntimeInput:
    history: list[BaseMessage]
    user_text: str

    @property
    def messages(self) -> list[BaseMessage]:
        return [*self.history, HumanMessage(content=self.user_text)]


@dataclass(frozen=True)
class AgentRuntimeResult:
    content: str
    rag_trace: dict[str, object] | None
    runtime_trace: tuple[dict[str, object], ...]
    pending_clarification: dict[str, object] | None = None


@dataclass(frozen=True)
class AgentRuntimeEvent:
    type: Literal["content", "custom", "completed"]
    data: dict = field(default_factory=dict)
    content: str = ""
    result: AgentRuntimeResult | None = None


class AgentRuntime:
    """Small interface over the compiled Agent graph and its middleware context."""

    def __init__(self, *, agent: CompiledAgent, context: AgentRuntimeContext) -> None:
        self.agent = agent
        self.context = context

    def _config(self) -> dict[str, int]:
        return {"recursion_limit": self.context.budget.recursion_limit}

    def _requires_terminal_buffering(self) -> bool:
        active = (
            self.context.skill_session.active
            if self.context.skill_session is not None
            else None
        )
        return bool(
            (active is not None and active.name == "web-research")
            or self.context.request_context.web_research_requires_source_rendering()
        )

    async def _prepare(self, request: AgentRuntimeInput) -> AgentRuntimeInput:
        if self.context.skill_session is None:
            return request
        try:
            user_text = await asyncio.to_thread(
                self.context.prepare_user_text,
                request.user_text,
            )
        except SkillRegistryError as exc:
            raise AppError(
                ErrorCode.POLICY_DENIED,
                "该 Skill 不可用或当前 Run 已激活其他 Skill。",
                status_code=403,
                category="skill",
                stage="activation",
            ) from exc
        return AgentRuntimeInput(history=request.history, user_text=user_text)

    def _timeout_error(self, exc: TimeoutError) -> ProviderError:
        request_deadline, cancellation = self.context.request_context.provider_runtime()
        deadlines = [
            value
            for value in (self.context.deadline_at, request_deadline)
            if value is not None
        ]
        deadline = min(deadlines) if deadlines else None
        provider_context = ProviderCallContext(
            provider="agent-runtime",
            operation=ProviderOperation.MODEL,
            deadline=deadline,
            cancellation=cancellation,
        )
        if deadline is not None and time.monotonic() >= deadline:
            return ProviderError.deadline_exceeded(provider_context)
        return classify_provider_exception(exc, context=provider_context)

    def _finish(self, state: object) -> AgentRuntimeResult:
        pause = self.context.request_context.take_pending_clarification()
        messages = state.get("messages") if isinstance(state, Mapping) else None
        last = messages[-1] if messages else None
        content = str(last.text) if isinstance(last, AIMessage) else ""
        if pause is not None:
            content = ""
        else:
            if not content.strip():
                raise ProviderError.from_code(
                    ProviderCode.MODEL_UNAVAILABLE,
                    provider="agent-runtime",
                    operation=ProviderOperation.MODEL,
                )
            self.context.record_trace("agent.completed")
        return AgentRuntimeResult(
            content=content,
            rag_trace=self.context.request_context.take_rag_trace(),
            runtime_trace=tuple(self.context.trace_events),
            pending_clarification=pause,
        )

    async def astream(
        self,
        request: AgentRuntimeInput,
    ) -> AsyncGenerator[AgentRuntimeEvent]:
        final_state: object | None = None
        terminal_buffering = False
        try:
            request = await self._prepare(request)
            terminal_buffering = self._requires_terminal_buffering()
            self.context.check_deadline()
            stream = self.agent.astream(
                {"messages": request.messages},
                stream_mode=["messages", "values", "custom"],
                version="v2",
                subgraphs=True,
                config=self._config(),
                context=self.context,
            )
            async with (
                asyncio.timeout(self.context.remaining_seconds()),
                aclosing(stream),
            ):
                async for item in stream:
                    if item["type"] == "custom":
                        data = item["data"]
                        if isinstance(data, dict) and (
                            data.get("type") in {"rag_step", "rag_warning"}
                            or (not item["ns"] and data.get("type") == "trace")
                        ):
                            yield AgentRuntimeEvent(type="custom", data=data)
                        continue
                    # 子图只提供进度。规划、评分、改写的消息和状态不能出现在回答中。
                    if item["ns"]:
                        continue
                    if item["type"] == "values":
                        final_state = item["data"]
                        continue
                    if item["type"] != "messages":
                        continue
                    message, metadata = item["data"]
                    if metadata.get("langgraph_node") != "model" or not isinstance(
                        message, AIMessageChunk
                    ):
                        continue
                    if message.tool_call_chunks:
                        continue
                    content = str(message.text)
                    if not content:
                        continue
                    if self.context.request_context.has_pending_clarification():
                        continue
                    terminal_buffering = (
                        terminal_buffering or self._requires_terminal_buffering()
                    )
                    if not terminal_buffering:
                        yield AgentRuntimeEvent(type="content", content=content)
        except TimeoutError as exc:
            raise self._timeout_error(exc) from exc
        finally:
            self.context.stream_writer = None

        result = self._finish(final_state)
        if (
            terminal_buffering
            and result.content
            and result.pending_clarification is None
        ):
            yield AgentRuntimeEvent(type="content", content=result.content)
        yield AgentRuntimeEvent(type="completed", result=result)
