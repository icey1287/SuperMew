from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ModelRequest,
    ToolCallLimitMiddleware,
    ToolCallRequest,
    hook_config,
)
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.messages.utils import count_tokens_approximately

from backend.agent.context import AgentRuntimeContext, RuntimeBudget
from backend.core.errors import AppError, ErrorCode, public_error_from_exception
from backend.guardrails import (
    GuardrailDecision,
    GuardrailReasonCode,
    ToolArgsSummary,
    ToolGuardrailRequest,
    ToolGuardrailResult,
)
from backend.providers import (
    ProviderCallContext,
    ProviderExecutor,
    ProviderOperation,
    ProviderPolicy,
    provider_executor,
)
from backend.tools.contracts import ToolResultV1, new_tool_failure
from backend.web_research.citations import WebSourceLedgerError


DEFAULT_MIDDLEWARE_ORDER = (
    "RequestContextMiddleware",
    "RuntimeTracingMiddleware",
    "DynamicContextMiddleware",
    "ContextBudgetMiddleware",
    "ToolPolicyMiddleware",
    "AuditedToolCallLimitMiddleware",
    "AuditedToolCallLimitMiddleware[search_knowledge_base]",
    "RunModelCallLimitMiddleware",
    "LoopDetectionMiddleware",
    "TerminalResponseMiddleware",
)

_DYNAMIC_CONTEXT_MARKER = "supermew_dynamic_context"
_ACTIVE_SKILL_MARKER = "supermew_active_skill"
_WEB_TOOL_NAMES = frozenset({"web_fetch", "web_search"})
_WEB_CONTEXT_BUDGET_ERROR = "WEB_TOOL_RESULT_CONTEXT_BUDGET_EXCEEDED"
_FINAL_RESPONSE_INSTRUCTION = (
    "The execution budget is reserved for your final answer. "
    "Do not call any more tools. Answer now using only the results already available. "
    "Disclose tool failures and uncertainty; if evidence is insufficient, "
    "say so instead of inventing facts."
)


def _runtime_context(runtime) -> AgentRuntimeContext:
    context = getattr(runtime, "context", None)
    if not isinstance(context, AgentRuntimeContext):
        raise RuntimeError("AgentRuntimeContext is required")
    return context


def _requires_final_response(request: ModelRequest) -> bool:
    context = _runtime_context(request.runtime)
    state = request.state or {}
    return (
        state.get("run_model_call_count", 0) >= context.budget.max_model_calls - 1
        or state.get("run_tool_call_count", {}).get("__all__", 0)
        >= context.budget.max_tool_calls
    )


def _final_response_request(request: ModelRequest) -> ModelRequest:
    return request.override(
        tools=[],
        tool_choice=None,
        model_settings={**request.model_settings, "tool_choice": "none"},
    )


def _message_text(message: BaseMessage) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            item if isinstance(item, str) else str(item.get("text", ""))
            for item in content
            if isinstance(item, (str, dict))
        )
    return str(content or "")


def _typed_tool_result(response) -> ToolResultV1 | None:
    content = getattr(response, "content", None)
    if not isinstance(content, str) or not content.startswith("{"):
        return None
    try:
        result = ToolResultV1.model_validate_json(content)
    except ValueError:
        return None
    return result


def _typed_result_size(result: ToolResultV1 | None) -> int:
    if result is None:
        return 0
    value = result.observability_metadata.get("result_size")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _typed_audit_metadata(result: ToolResultV1 | None) -> dict[str, Any]:
    if result is None:
        return {}
    metadata = {
        key: value
        for key, value in result.observability_metadata.items()
        if key not in {"tool_name", "tool_version", "result_size"}
    }
    try:
        encoded = json.dumps(
            metadata,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        return {}
    return metadata if len(encoded) <= 16_384 else {}


def _typed_artifact_descriptors(result: ToolResultV1 | None) -> list[dict[str, Any]]:
    if result is None:
        return []
    public_fields = (
        "artifact_id",
        "name",
        "media_type",
        "uri",
        "size_bytes",
        "sha256",
    )
    descriptors: list[dict[str, Any]] = []
    for artifact in result.artifacts:
        descriptor = {
            field: value
            for field in public_fields
            if (value := getattr(artifact, field)) is not None
        }
        safe_name = artifact.name.replace("\\", "/").rsplit("/", 1)[-1]
        descriptor["name"] = safe_name or artifact.artifact_id
        if artifact.uri not in {
            None,
            f"artifact://{artifact.artifact_id}",
            f"/api/artifacts/{artifact.artifact_id}",
        }:
            descriptor.pop("uri", None)
        descriptors.append(descriptor)
    return descriptors


def _tool_audit_key(tool_call: dict) -> str:
    payload = json.dumps(
        {
            "id": str(tool_call.get("id") or ""),
            "name": str(tool_call.get("name") or ""),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _guardrail_trace_fields(
    result: ToolGuardrailResult | None,
) -> dict[str, Any]:
    if result is None:
        return {}
    return {
        "guardrail_audit": {
            "decision": result.decision.value,
            "reason_code": result.reason_code.value,
            "policy_version": result.policy_version,
            "policy_hash": result.policy_hash,
            "safe_metadata": dict(result.safe_metadata),
        }
    }


def estimate_request_tokens(
    messages: Sequence[BaseMessage],
    *,
    system_message: SystemMessage | None = None,
    tools: list | None = None,
) -> int:
    all_messages = [system_message, *messages] if system_message else list(messages)
    # One character per token is intentionally conservative for mixed CJK/Latin text.
    return count_tokens_approximately(
        all_messages,
        chars_per_token=1.0,
        extra_tokens_per_message=6.0,
        tools=tools,
    )


@dataclass(frozen=True)
class ContextPackingResult:
    messages: list[BaseMessage]
    removed_count: int
    truncated_count: int
    estimated_tokens: int


class _ContextPackingError(RuntimeError):
    def __init__(self, *, atomic_web_tool_result: bool) -> None:
        super().__init__("Agent context cannot fit within the configured token budget")
        self.atomic_web_tool_result = atomic_web_tool_result


def _conversation_turns(messages: Sequence[BaseMessage]) -> list[list[BaseMessage]]:
    turns: list[list[BaseMessage]] = []
    current: list[BaseMessage] = []
    for message in messages:
        if isinstance(message, HumanMessage) and current:
            turns.append(current)
            current = [message]
        else:
            current.append(message)
    if current:
        turns.append(current)
    return turns


def _assert_tool_protocol(messages: Sequence[BaseMessage]) -> None:
    visible_tool_calls: set[str] = set()
    for message in messages:
        if isinstance(message, AIMessage):
            visible_tool_calls.update(
                str(item.get("id"))
                for item in (message.tool_calls or [])
                if item.get("id")
            )
        elif (
            isinstance(message, ToolMessage)
            and message.tool_call_id not in visible_tool_calls
        ):
            raise RuntimeError("Context packing produced an orphan ToolMessage")


def _truncate_message(message: BaseMessage, target_chars: int) -> BaseMessage:
    text = _message_text(message)
    if len(text) <= target_chars:
        return message
    marker = "\n…[truncated by context budget]"
    prefix_size = max(target_chars - len(marker), 1)
    return message.model_copy(update={"content": text[:prefix_size] + marker})


def _is_atomic_dynamic_context(message: BaseMessage) -> bool:
    return bool(
        isinstance(message, SystemMessage)
        and message.additional_kwargs.get(_DYNAMIC_CONTEXT_MARKER)
    )


def _web_tool_result_has_sources(message: ToolMessage) -> bool:
    result = _typed_tool_result(message)
    if result is None or not result.success or not isinstance(result.data, dict):
        return False
    sources = result.data.get("sources")
    return isinstance(sources, list) and bool(sources)


def _ordered_atomic_web_tool_results(
    messages: Sequence[BaseMessage],
) -> list[tuple[str, bool]]:
    web_call_ids = {
        str(tool_call.get("id"))
        for message in messages
        if isinstance(message, AIMessage)
        for tool_call in (message.tool_calls or [])
        if tool_call.get("id") and str(tool_call.get("name") or "") in _WEB_TOOL_NAMES
    }
    return [
        (message.tool_call_id, _web_tool_result_has_sources(message))
        for message in messages
        if isinstance(message, ToolMessage)
        and (
            message.tool_call_id in web_call_ids
            or str(getattr(message, "name", "") or "") in _WEB_TOOL_NAMES
        )
        and _typed_tool_result(message) is not None
    ]


def _ordered_atomic_web_tool_result_ids(
    messages: Sequence[BaseMessage],
) -> list[str]:
    return [
        tool_call_id
        for tool_call_id, _has_evidence in _ordered_atomic_web_tool_results(messages)
    ]


def _atomic_web_tool_result_ids(
    messages: Sequence[BaseMessage],
) -> frozenset[str]:
    return frozenset(_ordered_atomic_web_tool_result_ids(messages))


def _remove_tool_call_bundle(
    messages: Sequence[BaseMessage],
    tool_call_id: str,
) -> list[BaseMessage]:
    retained: list[BaseMessage] = []
    for message in messages:
        if isinstance(message, ToolMessage) and message.tool_call_id == tool_call_id:
            continue
        if isinstance(message, AIMessage):
            calls = list(message.tool_calls or [])
            if any(str(call.get("id")) == tool_call_id for call in calls):
                remaining_calls = [
                    call for call in calls if str(call.get("id")) != tool_call_id
                ]
                if remaining_calls or _message_text(message).strip():
                    retained.append(
                        message.model_copy(update={"tool_calls": remaining_calls})
                    )
                continue
        retained.append(message)
    return retained


def _evict_older_web_tool_bundles(
    messages: list[BaseMessage],
    *,
    token_budget: int,
    system_message: SystemMessage | None,
    tools: list | None,
) -> tuple[list[BaseMessage], int]:
    retained = list(messages)
    estimated = estimate_request_tokens(
        retained,
        system_message=system_message,
        tools=tools,
    )
    web_results = _ordered_atomic_web_tool_results(retained)
    if not web_results:
        return retained, estimated
    protected_id = next(
        (
            tool_call_id
            for tool_call_id, has_evidence in reversed(web_results)
            if has_evidence
        ),
        web_results[-1][0],
    )
    eviction_order = [
        tool_call_id
        for tool_call_id, has_evidence in web_results
        if tool_call_id != protected_id and not has_evidence
    ] + [
        tool_call_id
        for tool_call_id, has_evidence in web_results
        if tool_call_id != protected_id and has_evidence
    ]
    for tool_call_id in eviction_order:
        if estimated <= token_budget:
            break
        retained = _remove_tool_call_bundle(retained, tool_call_id)
        estimated = estimate_request_tokens(
            retained,
            system_message=system_message,
            tools=tools,
        )
    return retained, estimated


def _compact_to_budget(
    messages: list[BaseMessage],
    *,
    token_budget: int,
    system_message: SystemMessage | None,
    tools: list | None,
) -> tuple[list[BaseMessage], int, int]:
    compacted = list(messages)
    atomic_web_tool_result_ids = _atomic_web_tool_result_ids(compacted)
    truncated_indexes: set[int] = set()
    estimated = estimate_request_tokens(
        compacted,
        system_message=system_message,
        tools=tools,
    )
    while estimated > token_budget:
        candidates = sorted(
            (
                index
                for index in range(len(compacted))
                if not _is_atomic_dynamic_context(compacted[index])
                and not (
                    isinstance(compacted[index], ToolMessage)
                    and compacted[index].tool_call_id in atomic_web_tool_result_ids
                )
            ),
            key=lambda index: (
                0 if isinstance(compacted[index], ToolMessage) else 1,
                0 if isinstance(compacted[index], AIMessage) else 1,
                -len(_message_text(compacted[index])),
            ),
        )
        changed = False
        for index in candidates:
            message = compacted[index]
            text = _message_text(message)
            minimum = 96 if isinstance(message, HumanMessage) else 32
            if len(text) <= minimum:
                continue
            over = estimated - token_budget
            target = max(minimum, len(text) - max(over, len(text) // 3))
            compacted[index] = _truncate_message(message, target)
            truncated_indexes.add(index)
            changed = True
            estimated = estimate_request_tokens(
                compacted,
                system_message=system_message,
                tools=tools,
            )
            if estimated <= token_budget:
                break
        if not changed:
            break
    return compacted, len(truncated_indexes), estimated


def trim_messages_to_budget(
    messages: Sequence[BaseMessage],
    token_budget: int,
    *,
    system_message: SystemMessage | None = None,
    tools: list | None = None,
) -> ContextPackingResult:
    if not messages:
        estimated = estimate_request_tokens(
            [], system_message=system_message, tools=tools
        )
        return ContextPackingResult([], 0, 0, estimated)
    system_messages = [item for item in messages if isinstance(item, SystemMessage)]
    conversation = [item for item in messages if not isinstance(item, SystemMessage)]
    turns = _conversation_turns(conversation)
    retained_turns = [turns[-1]] if turns else []
    retained = [*system_messages, *(retained_turns[0] if retained_turns else [])]

    for turn in reversed(turns[:-1]):
        candidate = [
            *system_messages,
            *turn,
            *[item for group in retained_turns for item in group],
        ]
        if (
            estimate_request_tokens(
                candidate,
                system_message=system_message,
                tools=tools,
            )
            <= token_budget
        ):
            retained_turns.insert(0, turn)
            retained = candidate

    retained, truncated_count, estimated = _compact_to_budget(
        retained,
        token_budget=token_budget,
        system_message=system_message,
        tools=tools,
    )
    if estimated > token_budget:
        retained, estimated = _evict_older_web_tool_bundles(
            retained,
            token_budget=token_budget,
            system_message=system_message,
            tools=tools,
        )
    if estimated > token_budget:
        raise _ContextPackingError(
            atomic_web_tool_result=bool(_atomic_web_tool_result_ids(retained)),
        )
    _assert_tool_protocol(retained)
    return ContextPackingResult(
        messages=retained,
        removed_count=max(0, len(messages) - len(retained)),
        truncated_count=truncated_count,
        estimated_tokens=estimated,
    )


class RequestContextMiddleware(AgentMiddleware):
    def before_agent(self, state, runtime):
        context = _runtime_context(runtime)
        if context.user_id != context.request_context.user_id:
            raise RuntimeError("Agent user_id does not match request context")
        if context.thread_id != context.request_context.thread_id:
            raise RuntimeError("Agent thread_id does not match request context")
        context.check_deadline()
        context.record_trace("agent.started")
        return None

    async def abefore_agent(self, state, runtime):
        return self.before_agent(state, runtime)

    @staticmethod
    def _first_search(request: ModelRequest) -> AIMessage | None:
        context = _runtime_context(request.runtime)
        if (
            not context.direct_knowledge_search
            or context.persistent_note
            or len(request.messages) != 1
            or not isinstance(request.messages[0], HumanMessage)
            or not context.is_tool_allowed("search_knowledge_base")
            or _requires_final_response(request)
        ):
            return None
        question = _message_text(request.messages[0]).strip()
        # 原问题和工具参数各保留一份，至少留一半输入预算给指令与检索结果。
        if not question or len(question) * 4 > context.budget.input_token_budget:
            return None
        # 返回标准工具调用，让 LangChain 继续执行原有的次数限制、授权、审计和 HITL。
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "search_knowledge_base",
                    "id": f"call_{uuid4().hex}",
                    "args": {"query": question},
                }
            ],
        )

    def wrap_model_call(self, request, handler):
        return self._first_search(request) or handler(request)

    async def awrap_model_call(self, request, handler):
        return self._first_search(request) or await handler(request)


class RuntimeTracingMiddleware(AgentMiddleware):
    def __init__(
        self,
        *,
        executor: ProviderExecutor = provider_executor,
        model_policy: ProviderPolicy = ProviderPolicy(max_attempts=1),
    ) -> None:
        # Answer calls can publish deltas before an upstream failure surfaces.
        # Retrying the whole call would duplicate already-visible content. Structured
        # planner/grader/rewrite calls own their separate, non-streaming retry policy.
        self.executor = executor
        self.model_policy = model_policy

    @staticmethod
    def _model_context(request, context: AgentRuntimeContext) -> ProviderCallContext:
        request_deadline, cancellation = context.request_context.provider_runtime()
        deadlines = [
            value
            for value in (context.deadline_at, request_deadline)
            if value is not None
        ]
        model = request.model
        provider = (
            getattr(model, "model_name", None)
            or getattr(model, "model", None)
            or type(model).__name__
            or "answer-model"
        )
        return ProviderCallContext(
            provider=str(provider),
            operation=ProviderOperation.MODEL,
            deadline=min(deadlines) if deadlines else None,
            cancellation=cancellation,
        )

    @staticmethod
    def _record_model_failure(
        context: AgentRuntimeContext,
        exc: Exception,
        *,
        started: float,
        attempts: int,
    ) -> None:
        code = getattr(getattr(exc, "code", None), "value", None)
        context.record_trace(
            "model.failed",
            duration_ms=int((time.monotonic() - started) * 1000),
            error_code=code or "MODEL_UNAVAILABLE",
            retryable=bool(getattr(exc, "retryable", False)),
            attempts=max(attempts, getattr(exc, "attempts", 1)),
        )

    def wrap_model_call(self, request, handler):
        context = _runtime_context(request.runtime)
        context.check_deadline()
        started = time.monotonic()
        attempts = 0

        def _invoke():
            nonlocal attempts
            attempts += 1
            return handler(request)

        try:
            response = self.executor.call(
                _invoke,
                context=self._model_context(request, context),
                policy=self.model_policy,
            )
        except Exception as exc:
            self._record_model_failure(
                context,
                exc,
                started=started,
                attempts=attempts,
            )
            raise
        context.record_trace(
            "model.completed",
            duration_ms=int((time.monotonic() - started) * 1000),
            attempts=attempts,
        )
        return response

    async def awrap_model_call(self, request, handler):
        context = _runtime_context(request.runtime)
        context.check_deadline()
        started = time.monotonic()
        attempts = 0

        async def _invoke():
            nonlocal attempts
            attempts += 1
            return await handler(request)

        try:
            response = await self.executor.acall(
                _invoke,
                context=self._model_context(request, context),
                policy=self.model_policy,
            )
        except Exception as exc:
            self._record_model_failure(
                context,
                exc,
                started=started,
                attempts=attempts,
            )
            raise
        context.record_trace(
            "model.completed",
            duration_ms=int((time.monotonic() - started) * 1000),
            attempts=attempts,
        )
        return response

    def wrap_tool_call(self, request, handler):
        context = _runtime_context(request.runtime)
        context.check_deadline()
        started = time.monotonic()
        tool_name = str(request.tool_call.get("name") or "unknown")
        tool_call_id = str(request.tool_call.get("id") or "")
        tool_audit_key = _tool_audit_key(dict(request.tool_call))
        context.record_trace(
            "tool.started",
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            tool_audit_key=tool_audit_key,
        )
        try:
            response = handler(request)
        except Exception as exc:
            public = public_error_from_exception(exc)
            context.record_trace(
                "tool.failed",
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                tool_audit_key=tool_audit_key,
                duration_ms=int((time.monotonic() - started) * 1000),
                error_code=str(public.code),
                retryable=public.retryable,
                fallback_applied=False,
                **_guardrail_trace_fields(context.guardrail_result(tool_audit_key)),
            )
            raise
        guardrail_fields = _guardrail_trace_fields(
            context.guardrail_result(tool_audit_key)
        )
        typed_result = _typed_tool_result(response)
        if typed_result is not None and not typed_result.success:
            if typed_result.error_code in {
                "TOOL_POLICY_DENIED",
                "TOOL_GUARDRAIL_DENIED",
                "TOOL_APPROVAL_REQUIRED",
            }:
                return response
            context.record_trace(
                "tool.failed",
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                tool_audit_key=tool_audit_key,
                duration_ms=typed_result.duration_ms,
                error_code=typed_result.error_code,
                retryable=typed_result.retryable,
                fallback_applied=False,
                result_size=_typed_result_size(typed_result),
                artifacts=_typed_artifact_descriptors(typed_result),
                audit_metadata=_typed_audit_metadata(typed_result),
                **guardrail_fields,
            )
            return response
        context.record_trace(
            "tool.completed",
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            tool_audit_key=tool_audit_key,
            duration_ms=int((time.monotonic() - started) * 1000),
            result_size=_typed_result_size(typed_result),
            artifacts=_typed_artifact_descriptors(typed_result),
            audit_metadata=_typed_audit_metadata(typed_result),
            **guardrail_fields,
        )
        return response

    async def awrap_tool_call(self, request, handler):
        context = _runtime_context(request.runtime)
        context.check_deadline()
        started = time.monotonic()
        tool_name = str(request.tool_call.get("name") or "unknown")
        tool_call_id = str(request.tool_call.get("id") or "")
        tool_audit_key = _tool_audit_key(dict(request.tool_call))
        context.record_trace(
            "tool.started",
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            tool_audit_key=tool_audit_key,
        )
        try:
            response = await handler(request)
        except Exception as exc:
            public = public_error_from_exception(exc)
            context.record_trace(
                "tool.failed",
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                tool_audit_key=tool_audit_key,
                duration_ms=int((time.monotonic() - started) * 1000),
                error_code=str(public.code),
                retryable=public.retryable,
                fallback_applied=False,
                **_guardrail_trace_fields(context.guardrail_result(tool_audit_key)),
            )
            raise
        guardrail_fields = _guardrail_trace_fields(
            context.guardrail_result(tool_audit_key)
        )
        typed_result = _typed_tool_result(response)
        if typed_result is not None and not typed_result.success:
            if typed_result.error_code in {
                "TOOL_POLICY_DENIED",
                "TOOL_GUARDRAIL_DENIED",
                "TOOL_APPROVAL_REQUIRED",
            }:
                return response
            context.record_trace(
                "tool.failed",
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                tool_audit_key=tool_audit_key,
                duration_ms=typed_result.duration_ms,
                error_code=typed_result.error_code,
                retryable=typed_result.retryable,
                fallback_applied=False,
                result_size=_typed_result_size(typed_result),
                artifacts=_typed_artifact_descriptors(typed_result),
                audit_metadata=_typed_audit_metadata(typed_result),
                **guardrail_fields,
            )
            return response
        context.record_trace(
            "tool.completed",
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            tool_audit_key=tool_audit_key,
            duration_ms=int((time.monotonic() - started) * 1000),
            result_size=_typed_result_size(typed_result),
            artifacts=_typed_artifact_descriptors(typed_result),
            audit_metadata=_typed_audit_metadata(typed_result),
            **guardrail_fields,
        )
        return response


class DynamicContextMiddleware(AgentMiddleware):
    @staticmethod
    def _override(request: ModelRequest) -> ModelRequest:
        context = _runtime_context(request.runtime)
        final_response = _requires_final_response(request)
        if final_response:
            request = _final_response_request(request)
        visible_tools = (
            None
            if request.tools is None
            else [
                tool
                for tool in request.tools
                if context.is_tool_allowed(_tool_name(tool))
            ]
        )
        active_skill = context.has_active_skill()

        def project(
            *,
            memory_char_limit: int | None,
            include_skill_catalog: bool,
        ) -> tuple[SystemMessage, int]:
            content = context.dynamic_context_message(
                memory_char_limit=memory_char_limit,
                include_skill_catalog=include_skill_catalog,
            )
            if final_response:
                content += "\n\n" + _FINAL_RESPONSE_INSTRUCTION
            message = SystemMessage(
                content=content,
                additional_kwargs={
                    _DYNAMIC_CONTEXT_MARKER: True,
                    _ACTIVE_SKILL_MARKER: active_skill,
                },
            )
            estimated = estimate_request_tokens(
                [message, *request.messages],
                system_message=request.system_message,
                tools=visible_tools,
            )
            return message, estimated

        note_length = len(context.persistent_note.strip())
        dynamic_message, estimated = project(
            memory_char_limit=None,
            include_skill_catalog=True,
        )
        memory_truncated = False
        catalog_omitted = False
        if estimated > context.budget.input_token_budget:
            without_memory, without_memory_estimated = project(
                memory_char_limit=0,
                include_skill_catalog=True,
            )
            memory_truncated = note_length > 0
            if without_memory_estimated <= context.budget.input_token_budget:
                low = 0
                high = note_length
                while low < high:
                    candidate = (low + high + 1) // 2
                    candidate_message, candidate_estimated = project(
                        memory_char_limit=candidate,
                        include_skill_catalog=True,
                    )
                    if candidate_estimated <= context.budget.input_token_budget:
                        low = candidate
                        dynamic_message = candidate_message
                        estimated = candidate_estimated
                    else:
                        high = candidate - 1
                if low == 0:
                    dynamic_message = without_memory
                    estimated = without_memory_estimated
                memory_truncated = low < note_length
            else:
                dynamic_message, estimated = project(
                    memory_char_limit=0,
                    include_skill_catalog=False,
                )
                catalog_omitted = True
        if memory_truncated or catalog_omitted:
            context.record_trace(
                "context.dynamic_trimmed",
                memory_truncated=memory_truncated,
                catalog_omitted=catalog_omitted,
                active_skill_preserved=active_skill,
                estimated_tokens=estimated,
            )
        return request.override(messages=[dynamic_message, *request.messages])

    def wrap_model_call(self, request, handler):
        return handler(self._override(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._override(request))


class ContextBudgetMiddleware(AgentMiddleware):
    @staticmethod
    def _override(request: ModelRequest) -> ModelRequest:
        context = _runtime_context(request.runtime)
        visible_tools = (
            None
            if request.tools is None
            else [
                tool
                for tool in request.tools
                if context.is_tool_allowed(_tool_name(tool))
            ]
        )
        try:
            packed = trim_messages_to_budget(
                request.messages,
                context.budget.input_token_budget,
                system_message=request.system_message,
                tools=visible_tools,
            )
        except RuntimeError as exc:
            if isinstance(exc, _ContextPackingError) and exc.atomic_web_tool_result:
                context.record_trace(
                    "web.context_rejected",
                    error_code=_WEB_CONTEXT_BUDGET_ERROR,
                )
                raise AppError(
                    ErrorCode.WEB_TOOL_RESULT_CONTEXT_BUDGET_EXCEEDED,
                    "Web Research 证据结果无法完整放入当前上下文预算。",
                    status_code=422,
                    category="web_research",
                    stage="context_budget",
                ) from exc
            active_skill_required = any(
                bool(message.additional_kwargs.get(_ACTIVE_SKILL_MARKER))
                for message in request.messages
                if _is_atomic_dynamic_context(message)
            )
            if active_skill_required:
                context.record_trace(
                    "skill.context_rejected",
                    error_code="ACTIVE_SKILL_CONTEXT_BUDGET_EXCEEDED",
                )
                raise AppError(
                    ErrorCode.POLICY_DENIED,
                    "Active Skill 指令无法完整放入当前上下文预算。",
                    status_code=403,
                    category="skill",
                    stage="context_budget",
                ) from exc
            raise
        changed = packed.removed_count + packed.truncated_count
        if changed:
            context.trimmed_message_count += changed
            context.record_trace(
                "context.trimmed",
                removed_count=packed.removed_count,
                truncated_count=packed.truncated_count,
                estimated_tokens=packed.estimated_tokens,
            )
        return request.override(messages=packed.messages)

    def wrap_model_call(self, request, handler):
        return handler(self._override(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._override(request))


def _tool_name(tool: Any) -> str:
    if isinstance(tool, dict):
        function = tool.get("function")
        if isinstance(function, dict):
            return str(function.get("name") or "")
        return str(tool.get("name") or "")
    return str(getattr(tool, "name", "") or "")


class AuditedToolCallLimitMiddleware(ToolCallLimitMiddleware):
    """LangChain 计算额度。两个限制都命中时，每个调用只回复和审计一次。"""

    def after_model(self, state, runtime):
        update = super().after_model(state, runtime)
        if not update or not update.get("messages"):
            return update

        # after_model 依次执行，前一个限次中间件可能已答复同一批调用。
        answered = set()
        for message in reversed(state["messages"]):
            if not isinstance(message, ToolMessage):
                break
            answered.add(message.tool_call_id)
        context = _runtime_context(runtime)
        blocked = []
        for message in update["messages"]:
            if message.tool_call_id in answered:
                continue
            blocked.append(message)
            context.record_trace(
                "tool.denied",
                tool_name=message.name,
                tool_call_id=message.tool_call_id,
                tool_audit_key=_tool_audit_key(
                    {"id": message.tool_call_id, "name": message.name}
                ),
                error_code="TOOL_CALL_LIMIT_REACHED",
                guardrail_audit={
                    "decision": "DENY",
                    "reason_code": "TOOL_CALL_LIMIT_REACHED",
                },
            )
        return {**update, "messages": blocked}


class ToolPolicyMiddleware(AgentMiddleware):
    @staticmethod
    def _override(request: ModelRequest) -> ModelRequest:
        context = _runtime_context(request.runtime)
        if _requires_final_response(request):
            return _final_response_request(request)
        if request.tools is None:
            return request
        tools = [
            tool for tool in request.tools if context.is_tool_allowed(_tool_name(tool))
        ]
        return request.override(tools=tools)

    def wrap_model_call(self, request, handler):
        return handler(self._override(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._override(request))

    @staticmethod
    def _deny(request: ToolCallRequest) -> ToolMessage | None:
        context = _runtime_context(request.runtime)
        state = request.state or {}
        model_calls = state.get("run_model_call_count", 0)
        if model_calls >= context.budget.max_model_calls:
            raise ModelCallLimitExceededError(
                thread_count=state.get("thread_model_call_count", 0),
                run_count=model_calls,
                thread_limit=None,
                run_limit=context.budget.max_model_calls,
            )
        tool_name = str(request.tool_call.get("name") or "")
        tool_call = dict(request.tool_call)
        tool_call_id = str(tool_call.get("id") or "unknown")
        tool_audit_key = _tool_audit_key(tool_call)
        if context.is_tool_allowed(tool_name):
            descriptor = context.tool_descriptor(tool_name)
            arguments = tool_call.get("args")
            active_skill = context.active_skill_name()
            guardrail_request = ToolGuardrailRequest(
                user_id=context.user_id,
                roles=context.roles,
                tenant_id=context.tenant_id,
                thread_id=context.thread_id,
                run_id=context.run_id,
                tool_name=tool_name,
                tool_group=getattr(descriptor, "group", None),
                tool_args_summary=ToolArgsSummary.from_mapping(arguments),
                active_skill=active_skill,
                active_skill_registered=active_skill is not None,
                active_skill_scope_allows=(
                    context.active_skill_allows_tool(tool_name)
                    if active_skill is not None
                    else False
                ),
                channel=context.channel,
                network_policy=getattr(descriptor, "network_policy", None),
                resource_scope=getattr(descriptor, "resource_scope", None),
                descriptor_requires_approval=getattr(
                    descriptor,
                    "requires_approval",
                    None,
                ),
                approval_granted=context.is_tool_approved(tool_name),
            )
            result = (
                context.guardrail.evaluate(guardrail_request)
                if context.guardrail is not None
                else None
            )
            if result is not None:
                context.record_guardrail_result(tool_audit_key, result)
            if result is not None and result.decision is GuardrailDecision.ALLOW:
                return None
            decision = result.decision if result is not None else GuardrailDecision.DENY
            error_code = (
                "TOOL_APPROVAL_REQUIRED"
                if decision is GuardrailDecision.REQUIRE_APPROVAL
                else "TOOL_GUARDRAIL_DENIED"
            )
            context.record_trace(
                "tool.denied",
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                tool_audit_key=tool_audit_key,
                error_code=error_code,
                **_guardrail_trace_fields(result),
            )
            return ToolMessage(
                content=new_tool_failure(
                    error_code=error_code,
                    retryable=False,
                    data={
                        "message": (
                            "该工具需要当前 Run 的人工批准。"
                            if decision is GuardrailDecision.REQUIRE_APPROVAL
                            else "当前工具调用未通过安全策略。"
                        ),
                    },
                    observability_metadata={"tool_name": tool_name},
                ).model_dump_json(),
                tool_call_id=tool_call_id,
                status="error",
            )
        context.record_trace(
            "tool.denied",
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            tool_audit_key=tool_audit_key,
            error_code="TOOL_POLICY_DENIED",
            **_guardrail_trace_fields(
                ToolGuardrailResult(
                    decision=GuardrailDecision.DENY,
                    reason_code=GuardrailReasonCode.REGISTRY_POLICY_DENIED,
                    policy_version=(
                        context.guardrail.policy.version
                        if context.guardrail is not None
                        else "unavailable"
                    ),
                    policy_hash=(
                        context.guardrail.policy.policy_hash
                        if context.guardrail is not None
                        else "0" * 64
                    ),
                    safe_metadata={
                        "active_skill": context.active_skill_name() or "inactive",
                        "active_skill_registered": context.active_skill_name()
                        is not None,
                        "active_skill_scope_allows": False,
                        "approval_granted": context.is_tool_approved(tool_name),
                        "channel": context.channel,
                        "context_complete": False,
                        "descriptor_requires_approval": None,
                        "network_policy": "unknown",
                        "resource_scope": "unknown",
                        "role_count": len(context.roles),
                        "tool_group": "unknown",
                        "tool_name": tool_name or "unknown",
                    },
                )
            ),
        )
        return ToolMessage(
            content=new_tool_failure(
                error_code="TOOL_POLICY_DENIED",
                retryable=False,
                data={"message": "当前 Run 无权执行该工具。"},
                observability_metadata={"tool_name": tool_name},
            ).model_dump_json(),
            tool_call_id=tool_call_id,
            status="error",
        )

    def wrap_tool_call(self, request, handler):
        denied = self._deny(request)
        return denied if denied is not None else handler(request)

    async def awrap_tool_call(self, request, handler):
        denied = self._deny(request)
        return denied if denied is not None else await handler(request)


def _tool_fingerprint(tool_call: dict) -> str:
    payload = json.dumps(
        {
            "name": tool_call.get("name"),
            "args": tool_call.get("args") or {},
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class LoopDetectionMiddleware(AgentMiddleware):
    @staticmethod
    def _check(request: ToolCallRequest) -> ToolMessage | None:
        context = _runtime_context(request.runtime)
        context.check_deadline()
        count, alternating = context.register_tool_fingerprint(
            _tool_fingerprint(dict(request.tool_call))
        )
        if count <= context.budget.max_repeated_tool_calls and not alternating:
            return None
        tool_name = str(request.tool_call.get("name") or "unknown")
        context.record_trace(
            "tool.loop_blocked",
            tool_name=tool_name,
            tool_call_id=str(request.tool_call.get("id") or ""),
            tool_audit_key=_tool_audit_key(dict(request.tool_call)),
            repeat_count=count,
            alternating=alternating,
        )
        return ToolMessage(
            content=new_tool_failure(
                error_code="TOOL_LOOP_BLOCKED",
                retryable=False,
                data={
                    "message": (
                        "相同工具与参数已重复调用，请基于现有结果总结并结束本轮。"
                    )
                },
                observability_metadata={
                    "tool_name": tool_name,
                    "repeat_count": count,
                    "alternating": alternating,
                },
            ).model_dump_json(),
            tool_call_id=str(request.tool_call.get("id") or "unknown"),
            status="error",
        )

    def wrap_tool_call(self, request, handler):
        blocked = self._check(request)
        return blocked if blocked is not None else handler(request)

    async def awrap_tool_call(self, request, handler):
        blocked = self._check(request)
        return blocked if blocked is not None else await handler(request)


class TerminalResponseMiddleware(AgentMiddleware):
    @staticmethod
    def _finish(state, runtime):
        context = _runtime_context(runtime)
        messages = state.get("messages")
        if not messages or not isinstance(messages[-1], AIMessage):
            return None
        content = messages[-1].text
        if context.request_context.web_research_requires_source_rendering():
            try:
                rendered = context.request_context.render_web_source_citations(content)
            except WebSourceLedgerError as exc:
                context.record_trace(
                    "web.source_citation_rejected",
                    error_code=exc.code.value,
                    source_count=context.request_context.web_source_count(),
                )
                return {
                    "messages": [
                        AIMessage(
                            content=(
                                "网页来源引用无法解析，本次回答未发布。"
                                "请重试或缩小检索范围。"
                            )
                        )
                    ]
                }
            context.record_trace(
                "web.source_citation_rendered",
                source_count=context.request_context.web_source_count(),
            )
            if rendered != content:
                return {"messages": [AIMessage(content=rendered)]}
        return None

    def after_agent(self, state, runtime):
        return self._finish(state, runtime)

    async def aafter_agent(self, state, runtime):
        return self._finish(state, runtime)


class RunModelCallLimitMiddleware(ModelCallLimitMiddleware):
    """已有持久化暂停时，在下一轮模型调用之前结束图。"""

    @hook_config(can_jump_to=["end"])
    def before_model(self, state, runtime):
        if _runtime_context(runtime).request_context.has_checkpoint_pause():
            return {"jump_to": "end"}
        return super().before_model(state, runtime)


def build_default_middleware(budget: RuntimeBudget) -> tuple[AgentMiddleware, ...]:
    middleware: tuple[AgentMiddleware, ...] = (
        RequestContextMiddleware(),
        RuntimeTracingMiddleware(),
        DynamicContextMiddleware(),
        ContextBudgetMiddleware(),
        ToolPolicyMiddleware(),
        AuditedToolCallLimitMiddleware(
            run_limit=budget.max_tool_calls,
            exit_behavior="continue",
        ),
        AuditedToolCallLimitMiddleware(
            tool_name="search_knowledge_base",
            run_limit=1,
            exit_behavior="continue",
        ),
        RunModelCallLimitMiddleware(
            run_limit=budget.max_model_calls,
            exit_behavior="error",
        ),
        LoopDetectionMiddleware(),
        TerminalResponseMiddleware(),
    )
    names = tuple(item.name for item in middleware)
    if names != DEFAULT_MIDDLEWARE_ORDER:
        raise RuntimeError(f"Unexpected middleware order: {names}")
    return middleware
