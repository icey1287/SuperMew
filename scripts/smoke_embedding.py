"""发布阶段真实 Embedding 模型离线烟测。"""

from __future__ import annotations

import math
import os
import time
from collections.abc import Sequence
from importlib import metadata

from backend.providers.embedding import EmbeddingScope
from backend.providers.runtime import provider_runtime


def _require_offline_mode() -> None:
    required = ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")
    missing = [name for name in required if os.getenv(name) != "1"]
    if missing:
        names = ", ".join(missing)
        raise RuntimeError(f"真实模型 smoke 必须强制离线；请设置 {names}=1")


def _validate_vector(
    vector: Sequence[float],
    *,
    expected_dimension: int,
    label: str,
) -> float:
    if len(vector) != expected_dimension:
        raise RuntimeError(
            f"{label} 向量维度错误：expected={expected_dimension}, actual={len(vector)}"
        )
    if not all(math.isfinite(value) for value in vector):
        raise RuntimeError(f"{label} 向量包含非有限值")
    norm = math.sqrt(sum(value * value for value in vector))
    if not math.isclose(norm, 1.0, rel_tol=1e-5, abs_tol=1e-5):
        raise RuntimeError(f"{label} 向量未归一化：norm={norm:.8f}")
    return norm


def main() -> None:
    _require_offline_mode()
    embedding = provider_runtime.settings.embedding
    service = provider_runtime.embedding_service
    scope = EmbeddingScope(
        namespace="release-smoke",
        tenant_id="release-smoke",
        index_id=f"{embedding.model}@{embedding.revision}",
    )

    provider_runtime.start_sync()
    try:
        query = service.embed_query(
            "如何验证知识库检索的查询向量？",
            scope=scope,
        )
        documents = service.embed_documents(
            [
                "查询向量用于在知识库中召回相关证据。",
                "文档向量必须与查询向量保持相同维度。",
            ],
            scope=scope,
            deadline=time.monotonic() + embedding.document_timeout_seconds,
        )
        query_norm = _validate_vector(
            query,
            expected_dimension=embedding.dimension,
            label="query",
        )
        document_norms = [
            _validate_vector(
                vector,
                expected_dimension=embedding.dimension,
                label=f"document[{index}]",
            )
            for index, vector in enumerate(documents)
        ]
    finally:
        provider_runtime.close_sync()

    norms = ", ".join(f"{value:.6f}" for value in document_norms)
    versions = {
        name: metadata.version(name)
        for name in ("sentence-transformers", "torch", "transformers")
    }
    print(
        "Embedding 离线 smoke 通过："
        f"model={embedding.model}, revision={embedding.revision}, "
        f"device={embedding.device}, dimension={embedding.dimension}, "
        f"query_norm={query_norm:.6f}, document_norms=[{norms}], versions={versions}"
    )


if __name__ == "__main__":
    main()
