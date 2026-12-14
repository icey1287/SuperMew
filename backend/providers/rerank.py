from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import httpx
from pydantic import BaseModel, Field, FiniteFloat, ValidationError

from backend.providers.core import (
    ProviderCallContext,
    ProviderCode,
    ProviderError,
    ProviderExecutor,
    ProviderOperation,
    ProviderPolicy,
    provider_executor,
)


CancellationProbe = Callable[[], bool]
AsyncClientFactory = Callable[..., httpx.AsyncClient]


class RerankItem(BaseModel, strict=True, frozen=True):
    """索引对应实际提交的候选，允许服务返回额外元数据。"""

    index: int = Field(ge=0)
    score: FiniteFloat = Field(alias="relevance_score")


class _RerankResponse(BaseModel):
    results: tuple[RerankItem, ...] = Field(min_length=1)

    @classmethod
    def parse(
        cls,
        response: httpx.Response,
        *,
        document_count: int,
        top_n: int,
        context: ProviderCallContext,
    ) -> tuple[RerankItem, ...]:
        try:
            items = cls.model_validate_json(response.content, strict=True).results
        except ValidationError:
            raise ProviderError(
                ProviderCode.RERANK_INVALID_RESPONSE, context=context
            ) from None

        indices = {item.index for item in items}
        if (
            len(items) > top_n
            or len(indices) != len(items)
            or max(indices) >= document_count
        ):
            raise ProviderError(ProviderCode.RERANK_INVALID_RESPONSE, context=context)
        return items


@dataclass(frozen=True, slots=True)
class RerankResult:
    """A provider-independent rerank result."""

    items: tuple[RerankItem, ...]
    attempts: int


@runtime_checkable
class RerankerProvider(Protocol):
    """Async Interface implemented by concrete reranking Adapters."""

    @property
    def enabled(self) -> bool: ...

    @property
    def model(self) -> str: ...

    @property
    def timeout_seconds(self) -> float: ...

    async def rerank(
        self,
        *,
        query: str,
        documents: Sequence[str],
        top_n: int,
        deadline: float | None = None,
        cancellation: CancellationProbe | None = None,
    ) -> RerankResult: ...

    async def aclose(self) -> None: ...


class DisabledRerankerAdapter:
    """Explicit Adapter for installations without a configured reranker."""

    enabled = False
    model = ""
    timeout_seconds = 0.0

    async def rerank(
        self,
        *,
        query: str,
        documents: Sequence[str],
        top_n: int,
        deadline: float | None = None,
        cancellation: CancellationProbe | None = None,
    ) -> RerankResult:
        del query, documents, top_n, deadline
        if cancellation is not None and cancellation():
            raise asyncio.CancelledError("rerank call cancelled")
        return RerankResult(items=(), attempts=0)

    async def aclose(self) -> None:
        return None


class HttpxRerankerAdapter:
    """Pooled async HTTP Adapter with one retry layer and a small circuit breaker."""

    enabled = True

    def __init__(
        self,
        *,
        endpoint: str,
        model: str,
        api_key: str,
        timeout_seconds: float = 5.0,
        max_concurrency: int = 4,
        max_connections: int = 20,
        max_keepalive_connections: int = 10,
        circuit_failure_threshold: int = 5,
        circuit_reset_seconds: float = 30.0,
        policy: ProviderPolicy | None = None,
        executor: ProviderExecutor = provider_executor,
        client_factory: AsyncClientFactory = httpx.AsyncClient,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        endpoint = str(endpoint or "").strip()
        model = str(model or "").strip()
        api_key = str(api_key or "").strip()
        if not endpoint:
            raise ValueError("rerank endpoint is required")
        if not model:
            raise ValueError("rerank model is required")
        if not api_key:
            raise ValueError("rerank api key is required")
        self._validate_positive_finite("timeout_seconds", timeout_seconds)
        self._validate_positive_int("max_concurrency", max_concurrency)
        self._validate_positive_int("max_connections", max_connections)
        if (
            isinstance(max_keepalive_connections, bool)
            or not isinstance(max_keepalive_connections, int)
            or max_keepalive_connections < 0
        ):
            raise ValueError("max_keepalive_connections must be a non-negative int")
        if max_keepalive_connections > max_connections:
            raise ValueError("max_keepalive_connections cannot exceed max_connections")
        self._validate_positive_int(
            "circuit_failure_threshold", circuit_failure_threshold
        )
        self._validate_positive_finite("circuit_reset_seconds", circuit_reset_seconds)
        if not callable(client_factory):
            raise TypeError("client_factory must be callable")
        try:
            self._owner_loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            raise RuntimeError(
                "HttpxRerankerAdapter must be created on its owner event loop"
            ) from exc

        self.endpoint = endpoint
        self.model = model
        self._api_key = api_key
        self.timeout_seconds = float(timeout_seconds)
        self._executor = executor
        self._policy = policy or ProviderPolicy(max_attempts=2)
        self._clock = clock
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._circuit_failure_threshold = circuit_failure_threshold
        self._circuit_reset_seconds = float(circuit_reset_seconds)
        self._circuit_failures = 0
        self._circuit_open_until: float | None = None
        self._half_open_in_flight = False
        self._circuit_generation = 0
        self._close_task: asyncio.Task[None] | None = None

        limits = httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
        )
        transport = httpx.AsyncHTTPTransport(retries=0, limits=limits)
        self._client = client_factory(
            transport=transport,
            limits=limits,
            timeout=None,
            follow_redirects=False,
        )
        if not isinstance(self._client, httpx.AsyncClient):
            raise TypeError("client_factory must return httpx.AsyncClient")

    async def rerank(
        self,
        *,
        query: str,
        documents: Sequence[str],
        top_n: int,
        deadline: float | None = None,
        cancellation: CancellationProbe | None = None,
    ) -> RerankResult:
        self._assert_owner_loop()
        if not isinstance(query, str):
            raise TypeError("query must be a string")
        if isinstance(documents, (str, bytes)) or not isinstance(documents, Sequence):
            raise TypeError("documents must be a sequence of strings")
        if any(not isinstance(document, str) for document in documents):
            raise TypeError("documents must contain only strings")
        if isinstance(top_n, bool) or not isinstance(top_n, int) or top_n <= 0:
            raise ValueError("top_n must be a positive int")
        if cancellation is not None and cancellation():
            raise asyncio.CancelledError("rerank call cancelled")
        if not documents:
            return RerankResult(items=(), attempts=0)

        stage_deadline = self._stage_deadline(deadline)
        context = ProviderCallContext(
            provider=self.model,
            operation=ProviderOperation.RERANK,
            deadline=stage_deadline,
            cancellation=cancellation,
        )
        if self._clock() >= stage_deadline:
            raise ProviderError.deadline_exceeded(context)
        if self._close_task is not None:
            raise ProviderError(
                ProviderCode.RERANK_UNAVAILABLE,
                context=context,
            )

        generation = self._before_circuit_call(context)
        attempts = 0
        bounded_top_n = min(top_n, len(documents))

        async def attempt() -> tuple[RerankItem, ...]:
            nonlocal attempts
            attempts += 1
            async with self._semaphore:
                remaining = stage_deadline - self._clock()
                if remaining <= 0:
                    raise ProviderError.deadline_exceeded(context)
                response = await self._client.post(
                    self.endpoint,
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": self.model,
                        "query": query,
                        "documents": list(documents),
                        "top_n": bounded_top_n,
                        "return_documents": False,
                    },
                    timeout=httpx.Timeout(remaining),
                )
                response.raise_for_status()
                return _RerankResponse.parse(
                    response,
                    document_count=len(documents),
                    top_n=bounded_top_n,
                    context=context,
                )

        try:
            items = await self._executor.acall(
                attempt,
                context=context,
                policy=self._policy,
            )
        except ProviderError as exc:
            self._finish_circuit_call(generation, exc)
            raise
        except BaseException:
            # 半开探测被取消时保留已到期的冷却时间，允许下一次请求接替。
            if generation == self._circuit_generation:
                self._half_open_in_flight = False
            raise

        self._finish_circuit_call(generation)
        return RerankResult(items=items, attempts=attempts)

    async def aclose(self) -> None:
        self._assert_owner_loop()
        if self._close_task is None:
            self._close_task = asyncio.create_task(
                self._client.aclose(), name="rerank-adapter-close"
            )
        try:
            await asyncio.shield(self._close_task)
        except asyncio.CancelledError:
            await asyncio.shield(self._close_task)
            raise

    def _stage_deadline(self, deadline: float | None) -> float:
        configured = self._clock() + self.timeout_seconds
        if deadline is None:
            return configured
        resolved = float(deadline)
        if not math.isfinite(resolved):
            raise ValueError("deadline must be a finite monotonic timestamp")
        return min(resolved, configured)

    def _assert_owner_loop(self) -> None:
        if asyncio.get_running_loop() is not self._owner_loop:
            raise RuntimeError("rerank adapter used from a non-owner event loop")

    # 同一事件循环内，每次熔断状态更新都不含 await，分支之间不会交错写入。
    def _before_circuit_call(self, context: ProviderCallContext) -> int:
        if self._circuit_open_until is not None:
            if self._half_open_in_flight or self._clock() < self._circuit_open_until:
                raise ProviderError(ProviderCode.RERANK_CIRCUIT_OPEN, context=context)
            self._half_open_in_flight = True
        return self._circuit_generation

    def _finish_circuit_call(
        self, generation: int, error: ProviderError | None = None
    ) -> None:
        # 熔断前已在途的请求即使晚到，也不能关闭新一轮熔断。
        if generation != self._circuit_generation:
            return
        self._half_open_in_flight = False
        if error is None or not error.retryable:
            self._circuit_failures = 0
            self._circuit_open_until = None
            return

        self._circuit_failures += 1
        if self._circuit_failures >= self._circuit_failure_threshold:
            self._circuit_open_until = self._clock() + self._circuit_reset_seconds
            self._circuit_generation += 1

    @staticmethod
    def _validate_positive_int(name: str, value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{name} must be a positive int")

    @staticmethod
    def _validate_positive_finite(name: str, value: float) -> None:
        if not math.isfinite(float(value)) or float(value) <= 0:
            raise ValueError(f"{name} must be positive and finite")


__all__ = [
    "DisabledRerankerAdapter",
    "HttpxRerankerAdapter",
    "RerankItem",
    "RerankResult",
    "RerankerProvider",
]
