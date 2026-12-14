from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from backend.providers.core import ProviderError
from backend.providers.loop_bridge import ProviderLoopBridge
from backend.providers.rerank import RerankerProvider


CancellationProbe = Callable[[], bool]
RerankStageOutput = tuple[list[dict[str, Any]], dict[str, Any]]


class RerankStage:
    """合并完成后限制重排载荷、还原完整原文并按分数筛选。"""

    def __init__(
        self,
        provider: RerankerProvider,
        *,
        loop_bridge: ProviderLoopBridge | None = None,
        candidate_limit: int = 30,
        max_document_characters: int = 8000,
        max_total_characters: int = 60000,
        min_score: float = 0.0,
    ) -> None:
        self._validate_positive_int("candidate_limit", candidate_limit)
        self._validate_positive_int("max_document_characters", max_document_characters)
        self._validate_positive_int("max_total_characters", max_total_characters)
        if not math.isfinite(float(min_score)):
            raise ValueError("min_score must be finite")
        self._provider = provider
        self._loop_bridge = loop_bridge
        self._candidate_limit = candidate_limit
        self._max_document_characters = max_document_characters
        self._max_total_characters = max_total_characters
        self._min_score = float(min_score)

    def run(
        self,
        query: str,
        documents: Sequence[Mapping[str, Any]],
        top_k: int,
        *,
        deadline: float | None = None,
        cancellation: CancellationProbe | None = None,
    ) -> RerankStageOutput:
        """Synchronous Seam for graph nodes."""

        if self._loop_bridge is None:
            raise RuntimeError("sync rerank requires an injected ProviderLoopBridge")
        return self._loop_bridge.call_sync(
            lambda: self.run_async(
                query,
                documents,
                top_k,
                deadline=deadline,
                cancellation=cancellation,
            ),
            cancellation=cancellation,
        )

    async def run_async(
        self,
        query: str,
        documents: Sequence[Mapping[str, Any]],
        top_k: int,
        *,
        deadline: float | None = None,
        cancellation: CancellationProbe | None = None,
    ) -> RerankStageOutput:
        if cancellation is not None and cancellation():
            raise asyncio.CancelledError("rerank stage cancelled")
        if not isinstance(query, str):
            raise TypeError("query must be a string")
        self._validate_positive_int("top_k", top_k)
        ranked_documents = self._with_recall_rank(documents)
        meta = self._base_meta(candidate_count=len(ranked_documents))

        if not ranked_documents or not self._provider.enabled:
            meta["rerank_skip_reason"] = (
                "disabled" if ranked_documents else "no_candidates"
            )
            return self._recall(ranked_documents, top_k, meta)

        payload, bounds = self._bounded_candidates(ranked_documents)
        meta.update(bounds)
        try:
            result = await self._provider.rerank(
                query=query,
                documents=payload,
                top_n=min(top_k, len(payload)),
                deadline=deadline,
                cancellation=cancellation,
            )
        except ProviderError as exc:
            meta.update(
                rerank_error_code=str(exc.code),
                rerank_retryable=exc.retryable,
                rerank_attempts=exc.attempts,
                rerank_fallback_applied=True,
            )
            return self._recall(ranked_documents, top_k, meta)

        # 载荷只截短正文并保留候选前缀，索引始终对应未截断的原文。
        selected = [
            {**ranked_documents[item.index], "rerank_score": item.score}
            for item in result.items
            if item.score >= self._min_score
        ]
        meta.update(
            rerank_applied=True,
            rerank_attempts=result.attempts,
            rerank_threshold_applied=True,
            post_rerank_count=len(result.items),
            post_threshold_count=len(selected),
        )
        return selected, meta

    @staticmethod
    def _recall(
        documents: list[dict[str, Any]], top_k: int, meta: dict[str, Any]
    ) -> RerankStageOutput:
        selected = documents[:top_k]
        meta.update(post_rerank_count=len(selected), post_threshold_count=len(selected))
        return selected, meta

    def _bounded_candidates(
        self, documents: list[dict[str, Any]]
    ) -> tuple[list[str], dict[str, Any]]:
        payload_documents: list[str] = []
        total_characters = 0
        truncated_documents = 0

        for document in documents[: self._candidate_limit]:
            if total_characters >= self._max_total_characters:
                break
            raw_text = document.get("text", "")
            text = "" if raw_text is None else str(raw_text)
            remaining = self._max_total_characters - total_characters
            bounded = text[: min(self._max_document_characters, remaining)]
            if bounded != text:
                truncated_documents += 1
            payload_documents.append(bounded)
            total_characters += len(bounded)

        return (
            payload_documents,
            {
                "rerank_candidate_count": len(payload_documents),
                "rerank_candidate_limit": self._candidate_limit,
                "rerank_candidate_limit_applied": len(payload_documents)
                < len(documents),
                "rerank_payload_characters": total_characters,
                "rerank_document_character_limit": self._max_document_characters,
                "rerank_total_character_limit": self._max_total_characters,
                "rerank_truncated_document_count": truncated_documents,
            },
        )

    def _base_meta(self, *, candidate_count: int) -> dict[str, Any]:
        return {
            "rerank_enabled": self._provider.enabled,
            "rerank_applied": False,
            "rerank_model": self._provider.model or None,
            "rerank_error_code": None,
            "rerank_retryable": None,
            "rerank_attempts": 0,
            "rerank_fallback_applied": False,
            "rerank_timeout_seconds": self._provider.timeout_seconds,
            "rerank_min_score": self._min_score,
            "rerank_threshold_applied": False,
            "rerank_skip_reason": None,
            "candidate_count": candidate_count,
        }

    @staticmethod
    def _with_recall_rank(
        documents: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        if isinstance(documents, (str, bytes)) or not isinstance(documents, Sequence):
            raise TypeError("documents must be a sequence of mappings")
        ranked: list[dict[str, Any]] = []
        for index, document in enumerate(documents, 1):
            if not isinstance(document, Mapping):
                raise TypeError("documents must contain only mappings")
            ranked.append({**document, "rrf_rank": index})
        return ranked

    @staticmethod
    def _validate_positive_int(name: str, value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{name} must be a positive int")


__all__ = ["RerankStage", "RerankStageOutput"]
