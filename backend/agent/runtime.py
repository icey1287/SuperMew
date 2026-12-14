from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage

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
    def invoke(
        self,
        payload: dict[str, list[BaseMessage]],
        *,
        config: dict[str, int],
        context: AgentRuntimeContext,
    ) -> object: ...

    async def ainvoke(
        self,
        payload: dict[str, list[BaseMessage]],
        *,
        config: dict[str, int],
        context: AgentRuntimeContext,
    ) -> object: ...

    def astream(
        self,
        payload: dict[str, list[BaseMessage]],
        *,
        stream_mode: list[str],
        config: dict[str, int],
        context: AgentRuntimeContext,
    ) -> AsyncIterator[tuple[str, dict | tuple]]: ...


def _is_hitl_trace(trace: Mapping[str, object] | None) -> bool:
    if not trace:
        return False
    return trace.get("retrieval_status") in {
        "needs_clarification",
        "needs_scope_selection",
    } or trace.get("route") in {"clarify", "scope_select"}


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
    hitl_resume_state: dict[str, object] | None
    runtime_trace: tuple[dict[str, object], ...]
    checkpoint_pause: dict[str, object] | None = None


@dataclass(frozen=True)
class AgentRuntimeEvent:
    type: Literal["content", "completed"]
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

    def _prepare(self, request: AgentRuntimeInput) -> AgentRuntimeInput:
        try:
            user_text = self.context.prepare_user_text(request.user_text)
        except SkillRegistryError as exc:
            raise AppError(
                ErrorCode.POLICY_DENIED,
                "该 Skill 不可用或当前 Run 已激活其他 Skill。",
                status_code=403,
                category="skill",
                stage="activation",
            ) from exc
        return AgentRuntimeInput(history=request.history, user_text=user_text)

    async def _aprepare(self, request: AgentRuntimeInput) -> AgentRuntimeInput:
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
        pause = self.context.request_context.take_checkpoint_pause()
        messages = state.get("messages") if isinstance(state, Mapping) else None
        last = messages[-1] if messages else None
        content = str(last.text) if isinstance(last, AIMessage) else ""
        if pause is None:
            if not content.strip():
                raise ProviderError.from_code(
                    ProviderCode.MODEL_UNAVAILABLE,
                    provider="agent-runtime",
                    operation=ProviderOperation.MODEL,
                )
            self.context.record_trace("agent.completed")
        stored = self.context.request_context.take_rag_trace() or {}
        return AgentRuntimeResult(
            content=content,
            rag_trace=stored.get("rag_trace"),
            hitl_resume_state=stored.get("hitl_resume_state"),
            runtime_trace=tuple(self.context.trace_events),
            checkpoint_pause=pause,
        )

    def invoke(self, request: AgentRuntimeInput) -> AgentRuntimeResult:
        try:
            request = self._prepare(request)
            self.context.check_deadline()
            result = self.agent.invoke(
                {"messages": request.messages},
                config=self._config(),
                context=self.context,
            )
            self.context.check_deadline()
        except TimeoutError as exc:
            raise self._timeout_error(exc) from exc
        return self._finish(result)

    async def ainvoke(self, request: AgentRuntimeInput) -> AgentRuntimeResult:
        try:
            request = await self._aprepare(request)
            self.context.check_deadline()
            async with asyncio.timeout(self.context.remaining_seconds()):
                result = await self.agent.ainvoke(
                    {"messages": request.messages},
                    config=self._config(),
                    context=self.context,
                )
        except TimeoutError as exc:
            raise self._timeout_error(exc) from exc
        return self._finish(result)

    async def astream(
        self,
        request: AgentRuntimeInput,
    ) -> AsyncIterator[AgentRuntimeEvent]:
        final_state: object | None = None
        terminal_buffering = False
        try:
            request = await self._aprepare(request)
            terminal_buffering = self._requires_terminal_buffering()
            self.context.check_deadline()
            async with asyncio.timeout(self.context.remaining_seconds()):
                async for item in self.agent.astream(
                    {"messages": request.messages},
                    stream_mode=["messages", "values"],
                    config=self._config(),
                    context=self.context,
                ):
                    mode, payload = item
                    if mode == "values":
                        final_state = payload
                        continue
                    message, _metadata = payload
                    if not isinstance(message, AIMessageChunk):
                        continue
                    if message.tool_call_chunks:
                        continue
                    content = str(message.text)
                    if not content:
                        continue
                    stored = self.context.request_context.peek_rag_trace() or {}
                    if _is_hitl_trace(stored.get("rag_trace")):
                        continue
                    terminal_buffering = (
                        terminal_buffering or self._requires_terminal_buffering()
                    )
                    if not terminal_buffering:
                        yield AgentRuntimeEvent(type="content", content=content)
        except TimeoutError as exc:
            raise self._timeout_error(exc) from exc

        result = self._finish(final_state)
        if terminal_buffering and result.content and result.checkpoint_pause is None:
            yield AgentRuntimeEvent(type="content", content=result.content)
        yield AgentRuntimeEvent(type="completed", result=result)
