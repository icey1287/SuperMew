"""将本次调用的请求上下文传给图节点，不把运行时对象写入可持久化状态。"""

from contextlib import contextmanager
from contextvars import ContextVar

from backend.core.errors import AppError, ErrorCode
from backend.runs.request_context import RunRequestContext


_current: ContextVar[RunRequestContext | None] = ContextVar("rag_request", default=None)


@contextmanager
def bind_rag_runtime_context(context: RunRequestContext):
    token = _current.set(context)
    try:
        yield
    finally:
        _current.reset(token)


def get_rag_runtime_context() -> RunRequestContext:
    context = _current.get()
    if context is None:
        raise RuntimeError("RAG requires a bound RunRequestContext")
    return context


def assert_checkpoint_tenant(
    state: dict,
    context: RunRequestContext,
) -> str:
    checkpoint_tenant = state.get("tenant_id")
    if not isinstance(checkpoint_tenant, str) or not checkpoint_tenant.strip():
        raise AppError(
            ErrorCode.RUN_STATE_CONFLICT,
            "HITL checkpoint 缺少 tenant 上下文",
            status_code=409,
        )
    checkpoint_tenant = checkpoint_tenant.strip()
    try:
        context_tenant = context.require_tenant_id()
    except ValueError as exc:
        raise AppError(
            ErrorCode.RUN_STATE_CONFLICT,
            "HITL 恢复缺少 tenant 上下文",
            status_code=409,
        ) from exc
    if checkpoint_tenant != context_tenant:
        raise AppError(
            ErrorCode.RUN_STATE_CONFLICT,
            "HITL checkpoint tenant 不匹配",
            status_code=409,
        )
    return checkpoint_tenant
