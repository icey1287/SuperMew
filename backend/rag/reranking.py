"""仅对动态合并后的候选重排。返回原文，截断只作用于发往模型的文本。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from backend.core.settings import RerankSettings
from backend.providers.core import ProviderError
from backend.providers.runtime import ProviderRuntime


def _bounded_texts(
    candidates: list[dict], settings: RerankSettings
) -> tuple[list[str], dict[str, Any]]:
    texts: list[str] = []
    total = truncated = 0
    for document in candidates[: settings.candidate_limit]:
        remaining = settings.max_total_characters - total
        if not remaining:
            break
        raw = document["text"]
        text = raw[: min(settings.max_document_characters, remaining)]
        truncated += int(text != raw)
        texts.append(text)
        total += len(text)

    return texts, {
        "rerank_candidate_count": len(texts),
        "rerank_candidate_limit": settings.candidate_limit,
        "rerank_candidate_limit_applied": len(texts) < len(candidates),
        "rerank_payload_characters": total,
        "rerank_document_character_limit": settings.max_document_characters,
        "rerank_total_character_limit": settings.max_total_characters,
        "rerank_truncated_document_count": truncated,
    }


def rerank_documents(
    query: str,
    docs: Sequence[Mapping[str, Any]],
    top_k: int,
    *,
    runtime: ProviderRuntime,
    deadline: float | None = None,
    cancellation: Callable[[], bool] | None = None,
) -> tuple[list[dict], dict[str, Any]]:
    if cancellation is not None and cancellation():
        raise asyncio.CancelledError("rerank cancelled")
    if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k <= 0:
        raise ValueError("top_k must be a positive int")

    settings = runtime.settings.rerank
    enabled = settings.enabled
    ranked = [{**doc, "candidate_rank": i} for i, doc in enumerate(docs, 1)]
    selected = ranked[:top_k]
    meta: dict[str, Any] = {
        "candidate_count": len(ranked),
        "rerank_enabled": enabled,
        "rerank_model": settings.model.strip() if enabled else None,
        "rerank_timeout_seconds": settings.timeout_seconds if enabled else 0.0,
        "rerank_min_score": settings.min_score,
        "rerank_applied": False,
        "rerank_attempts": 0,
        "rerank_threshold_applied": False,
        "rerank_fallback_applied": False,
        "rerank_skip_reason": None,
        "rerank_error_code": None,
        "rerank_retryable": None,
        "post_rerank_count": len(selected),
        "post_threshold_count": len(selected),
    }
    if not ranked or not enabled:
        meta["rerank_skip_reason"] = "disabled" if ranked else "no_candidates"
        return selected, meta

    limit = time.monotonic() + settings.timeout_seconds
    texts, bounds = _bounded_texts(ranked, settings)
    meta.update(bounds)
    try:
        result = runtime.rerank_sync(
            query=query,
            documents=texts,
            top_n=min(top_k, len(texts)),
            deadline=limit if deadline is None else min(deadline, limit),
            cancellation=cancellation,
        )
    except ProviderError as exc:
        meta.update(
            rerank_error_code=str(exc.code),
            rerank_retryable=exc.retryable,
            rerank_attempts=exc.attempts,
            rerank_fallback_applied=True,
        )
        return selected, meta

    # 载荷始终是候选前缀，索引可以直接还原到完整原文。只有精排分才适用阈值。
    selected = [
        {**ranked[item.index], "rerank_score": item.score}
        for item in result.items
        if item.score >= settings.min_score
    ]
    meta.update(
        rerank_applied=True,
        rerank_attempts=result.attempts,
        rerank_threshold_applied=True,
        post_rerank_count=len(result.items),
        post_threshold_count=len(selected),
    )
    return selected, meta
