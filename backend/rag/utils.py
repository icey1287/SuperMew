from collections import defaultdict
from collections.abc import Callable
from itertools import zip_longest
import asyncio
import time
from typing import List, Tuple, Dict, Any

from backend.documents.retrieval import (
    DocumentRetrievalScope,
    RetrievalSnapshot,
    RetrievalTarget,
)
from backend.indexing.milvus_client import get_milvus_store
from backend.indexing.parent_chunk_store import ParentChunkStore
from backend.providers import (
    EmbeddingScope,
    ProviderCallContext,
    ProviderError,
    ProviderExecutor,
    ProviderOperation,
    ProviderPolicy,
    classify_provider_exception,
)
from backend.providers.runtime import provider_runtime
from backend.rag.reranking import rerank_documents

_settings = provider_runtime.settings
AUTO_MERGE_ENABLED = _settings.rag.auto_merge_enabled
AUTO_MERGE_THRESHOLD = _settings.rag.auto_merge_threshold
LEAF_RETRIEVE_LEVEL = _settings.rag.leaf_retrieve_level
RETRIEVAL_CANDIDATE_MULTIPLIER = _settings.rag.retrieval_candidate_multiplier
RETRIEVAL_TOP_K = _settings.rag.retrieval_top_k

RETRIEVAL_TRACE_FIELDS = (
    "retrieval_pipeline",
    "retrieval_mode",
    "candidate_k",
    "candidate_k_source",
    "retrieval_candidate_multiplier",
    "retrieval_top_k",
    "leaf_retrieve_level",
    "recall_count",
    "deduplicated_recall_count",
    "retrieval_index_id",
    "retrieval_target_count",
    "retrieval_target_results",
    "post_merge_candidate_count",
    "candidate_count",
    "auto_merge_enabled",
    "auto_merge_applied",
    "auto_merge_threshold",
    "auto_merge_replaced_chunks",
    "auto_merge_steps",
    "rerank_enabled",
    "rerank_applied",
    "rerank_model",
    "rerank_error_code",
    "rerank_retryable",
    "rerank_attempts",
    "rerank_fallback_applied",
    "rerank_timeout_seconds",
    "rerank_min_score",
    "rerank_threshold_applied",
    "rerank_skip_reason",
    "rerank_candidate_count",
    "rerank_candidate_limit",
    "rerank_candidate_limit_applied",
    "rerank_payload_characters",
    "rerank_document_character_limit",
    "rerank_total_character_limit",
    "rerank_truncated_document_count",
    "post_rerank_count",
    "post_threshold_count",
    "retrieval_empty",
)

_embedding_service = provider_runtime.embedding_service
_milvus_manager = get_milvus_store()
_parent_chunk_store = ParentChunkStore()
_document_retrieval_scope = DocumentRetrievalScope()
_provider_executor = ProviderExecutor()
EMBEDDING_PROVIDER_ID = _settings.embedding.model.rsplit("/", 1)[-1]
EMBEDDING_TIMEOUT_SECONDS = _settings.embedding.timeout_seconds
VECTOR_TIMEOUT_SECONDS = _settings.rag.vector_timeout_seconds
_VECTOR_POLICY = ProviderPolicy(max_attempts=2)


def _required_tenant_id(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("tenant_id is required for document retrieval")
    tenant_id = value.strip()
    if not tenant_id:
        raise ValueError("tenant_id is required for document retrieval")
    return tenant_id


def resolve_retrieval_snapshot(
    *,
    tenant_id: str,
    knowledge_base_id: str | None = None,
    deadline: float | None = None,
    cancellation: Callable[[], bool] | None = None,
) -> RetrievalSnapshot:
    """读取一次不可变 Catalog 检索快照；故障保持 typed Provider 语义。"""

    tenant_id = _required_tenant_id(tenant_id)
    catalog_deadline = _bounded_deadline(deadline, VECTOR_TIMEOUT_SECONDS)

    def _resolve() -> RetrievalSnapshot:
        snapshot = _document_retrieval_scope.resolve(
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            leaf_chunk_level=LEAF_RETRIEVE_LEVEL,
        )
        if snapshot.tenant_id != tenant_id:
            raise ValueError("retrieval snapshot tenant does not match request tenant")
        return snapshot

    return _provider_executor.call(
        _resolve,
        context=ProviderCallContext(
            provider="document-catalog",
            operation=ProviderOperation.VECTOR_SEARCH,
            deadline=catalog_deadline,
            cancellation=cancellation,
        ),
        policy=_VECTOR_POLICY,
    )


def _bounded_deadline(deadline: float | None, timeout_seconds: float) -> float:
    stage_deadline = time.monotonic() + timeout_seconds
    return min(deadline, stage_deadline) if deadline is not None else stage_deadline


def _remaining_timeout(deadline: float, configured_timeout: float) -> float:
    return max(min(deadline - time.monotonic(), configured_timeout), 0.001)


def _validate_retrieved_documents(value: Any) -> List[dict]:
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError("vector provider returned invalid documents")
    return value


def resolve_candidate_k(top_k: int) -> Tuple[int, Dict[str, Any]]:
    """解析 Milvus 候选池大小；RETRIEVAL_CANDIDATE_K 优先，否则 top_k × multiplier。"""
    if _settings.rag.retrieval_candidate_k is not None:
        return max(_settings.rag.retrieval_candidate_k, top_k), {
            "candidate_k_source": "env",
            "retrieval_candidate_multiplier": RETRIEVAL_CANDIDATE_MULTIPLIER,
        }
    candidate_k = max(top_k * RETRIEVAL_CANDIDATE_MULTIPLIER, top_k)
    return candidate_k, {
        "candidate_k_source": "multiplier",
        "retrieval_candidate_multiplier": RETRIEVAL_CANDIDATE_MULTIPLIER,
    }


def retrieval_trace_fields(meta: Dict[str, Any]) -> Dict[str, Any]:
    """从 retrieve meta 提取应写入 rag_trace 的检索字段。"""
    return {
        key: meta[key]
        for key in RETRIEVAL_TRACE_FIELDS
        if key in meta and meta[key] is not None
    }


def _ranking_key(document: dict) -> tuple[bool, float]:
    """精排成功的分支优先。同一来源只在相同的评分尺度内比较。"""
    rerank = document.get("rerank_score")
    if rerank is not None:
        return True, float(rerank)
    score = document.get("score")
    return False, float(score) if score is not None else float("-inf")


def interleave_documents(groups: list[list[dict]]) -> tuple[list[dict], int]:
    """交错取各组的第 1、2、… 条。重复块保留首个位置和最佳分支的整条记录。"""
    winners: dict[str, dict] = {}
    total = 0
    for tier in zip_longest(*groups):
        for doc in tier:
            if doc is None:
                continue
            total += 1
            key = doc["chunk_id"]
            if key not in winners or _ranking_key(doc) > _ranking_key(winners[key]):
                winners[key] = doc
    return [dict(doc) for doc in winners.values()], total


def _parent_matches_child_scope(parent: dict, child: dict) -> bool:
    if not isinstance(parent.get("text"), str) or not parent["text"].strip():
        return False
    if parent.get("filename") != child.get("filename"):
        return False
    for field in (
        "tenant_id",
        "knowledge_base_id",
        "document_id",
        "document_version_id",
        "index_version",
    ):
        child_value = str(child.get(field) or "").strip()
        parent_value = str(parent.get(field) or "").strip()
        if not child_value or not parent_value or parent_value != child_value:
            return False
    return True


def _merge_to_parent_level(
    docs: List[dict],
    threshold: int = 2,
    *,
    deadline: float | None = None,
    cancellation: Callable[[], bool] | None = None,
) -> Tuple[List[dict], int]:
    groups: Dict[str, List[dict]] = defaultdict(list)
    for doc in docs:
        parent_id = (doc.get("parent_chunk_id") or "").strip()
        if parent_id:
            groups[parent_id].append(doc)

    merge_parent_ids = [
        parent_id
        for parent_id, children in groups.items()
        if len(children) >= threshold
    ]
    if not merge_parent_ids:
        return docs, 0

    parent_docs = _provider_executor.call(
        lambda: _validate_retrieved_documents(
            _parent_chunk_store.get_documents_by_ids(merge_parent_ids)
        ),
        context=ProviderCallContext(
            provider="parent-chunk-store",
            operation=ProviderOperation.VECTOR_SEARCH,
            deadline=deadline,
            cancellation=cancellation,
        ),
        policy=_VECTOR_POLICY,
    )
    parent_map = {
        item.get("chunk_id", ""): item
        for item in parent_docs
        if item.get("chunk_id")
        and all(
            _parent_matches_child_scope(item, child)
            for child in groups.get(item.get("chunk_id", ""), ())
        )
    }

    merged_docs: List[dict] = []
    emitted = set()
    merged_count = 0
    for doc in docs:
        parent_id = (doc.get("parent_chunk_id") or "").strip()
        if parent_id not in parent_map:
            merged_docs.append(doc)
            continue
        if parent_id in emitted:
            continue

        children = groups[parent_id]
        best = max(children, key=_ranking_key)
        parent = dict(parent_map[parent_id])
        # 父块没有独立参与召回，沿用最强叶子的原始分数和集合内名次。
        for field in ("score", "rrf_rank"):
            if field in best:
                parent[field] = best[field]
        parent["merged_from_children"] = True
        parent["merged_child_count"] = len(children)
        merged_docs.append(parent)
        emitted.add(parent_id)
        merged_count += len(children)

    return merged_docs, merged_count


def _empty_merge_meta() -> Dict[str, Any]:
    return {
        "auto_merge_enabled": AUTO_MERGE_ENABLED,
        "auto_merge_applied": False,
        "auto_merge_threshold": AUTO_MERGE_THRESHOLD,
        "auto_merge_replaced_chunks": 0,
        "auto_merge_steps": 0,
        "post_merge_candidate_count": 0,
    }


def _auto_merge_candidates(
    docs: List[dict],
    *,
    deadline: float | None = None,
    cancellation: Callable[[], bool] | None = None,
) -> Tuple[List[dict], Dict[str, Any]]:
    """在完整召回候选上执行 L3→L2→L1 合并；不改变顺序，精排由后续步骤负责。"""
    meta = _empty_merge_meta()
    meta["post_merge_candidate_count"] = len(docs)
    if not AUTO_MERGE_ENABLED or not docs:
        return docs, meta

    parent_deadline = _bounded_deadline(deadline, VECTOR_TIMEOUT_SECONDS)
    merged_docs, merged_count_l3_l2 = _merge_to_parent_level(
        docs,
        threshold=AUTO_MERGE_THRESHOLD,
        deadline=parent_deadline,
        cancellation=cancellation,
    )
    merged_docs, merged_count_l2_l1 = _merge_to_parent_level(
        merged_docs,
        threshold=AUTO_MERGE_THRESHOLD,
        deadline=parent_deadline,
        cancellation=cancellation,
    )

    replaced_count = merged_count_l3_l2 + merged_count_l2_l1
    meta.update(
        {
            "auto_merge_applied": replaced_count > 0,
            "auto_merge_replaced_chunks": replaced_count,
            "auto_merge_steps": int(merged_count_l3_l2 > 0)
            + int(merged_count_l2_l1 > 0),
            "post_merge_candidate_count": len(merged_docs),
        }
    )
    return merged_docs, meta


def _retrieve_target(
    target: RetrievalTarget,
    *,
    dense_embedding: list[float],
    query: str,
    candidate_k: int,
    vector_deadline: float,
    cancellation: Callable[[], bool] | None,
) -> list[dict]:
    store = _milvus_manager.with_collection(target.collection_name)

    def _call() -> list[dict]:
        documents = store.hybrid_retrieve(
            dense_embedding=dense_embedding,
            query=query,
            top_k=candidate_k,
            filter_expr=target.filter_expr,
            timeout=_remaining_timeout(vector_deadline, VECTOR_TIMEOUT_SECONDS),
        )
        return [
            {**doc, "rrf_rank": position}
            for position, doc in enumerate(_validate_retrieved_documents(documents), 1)
        ]

    return _provider_executor.call(
        _call,
        context=ProviderCallContext(
            provider="milvus",
            operation=ProviderOperation.VECTOR_SEARCH,
            deadline=vector_deadline,
            cancellation=cancellation,
        ),
        policy=_VECTOR_POLICY,
    )


def _recall_targets(
    query: str,
    snapshot: RetrievalSnapshot,
    candidate_k: int,
    deadline: float | None,
    cancellation: Callable[[], bool] | None,
) -> list[list[dict]]:
    """多个集合共用一次向量化和同一检索时间预算。"""
    if not snapshot.targets:
        return []
    embedding_deadline = _bounded_deadline(deadline, EMBEDDING_TIMEOUT_SECONDS)
    embedding_context = ProviderCallContext(
        provider=EMBEDDING_PROVIDER_ID,
        operation=ProviderOperation.EMBEDDING,
        deadline=embedding_deadline,
        cancellation=cancellation,
    )
    embedding_scope = EmbeddingScope(
        namespace=_settings.embedding.cache_namespace,
        tenant_id=snapshot.tenant_id,
        index_id=snapshot.index_id,
    )

    try:
        dense_embedding = _embedding_service.embed_query(
            query,
            scope=embedding_scope,
            deadline=embedding_deadline,
            cancellation=cancellation,
        )
    except asyncio.CancelledError:
        raise
    except ProviderError:
        raise
    except Exception as exc:
        raise classify_provider_exception(
            exc,
            context=embedding_context,
            attempts=1,
            max_attempts=1,
        ) from exc

    vector_deadline = _bounded_deadline(deadline, VECTOR_TIMEOUT_SECONDS)
    return [
        _retrieve_target(
            target,
            dense_embedding=dense_embedding,
            query=query,
            candidate_k=candidate_k,
            vector_deadline=vector_deadline,
            cancellation=cancellation,
        )
        for target in snapshot.targets
    ]


def retrieve_documents(
    query: str,
    top_k: int = RETRIEVAL_TOP_K,
    *,
    tenant_id: str,
    knowledge_base_id: str | None = None,
    retrieval_snapshot: RetrievalSnapshot | None = None,
    deadline: float | None = None,
    cancellation: Callable[[], bool] | None = None,
) -> Dict[str, Any]:
    tenant_id = _required_tenant_id(tenant_id)
    snapshot = retrieval_snapshot
    if snapshot is None:
        snapshot = resolve_retrieval_snapshot(
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            deadline=deadline,
            cancellation=cancellation,
        )
    elif snapshot.tenant_id != tenant_id:
        raise ValueError("retrieval snapshot tenant does not match request tenant")
    candidate_k, candidate_config = resolve_candidate_k(top_k)
    groups = _recall_targets(query, snapshot, candidate_k, deadline, cancellation)
    deduplicated, recall_count = interleave_documents(groups)
    candidates, merge_meta = _auto_merge_candidates(
        deduplicated,
        deadline=deadline,
        cancellation=cancellation,
    )
    final_docs, rerank_meta = rerank_documents(
        runtime=provider_runtime,
        query=query,
        docs=candidates,
        top_k=top_k,
        deadline=deadline,
        cancellation=cancellation,
    )
    meta = {
        **rerank_meta,
        **merge_meta,
        **candidate_config,
        "retrieval_index_id": snapshot.index_id,
        "retrieval_mode": "hybrid" if snapshot.targets else "catalog_empty",
        "retrieval_target_count": len(snapshot.targets),
        "retrieval_target_results": [
            {"collection_name": target.collection_name, "hit_count": len(documents)}
            for target, documents in zip(snapshot.targets, groups, strict=True)
        ],
        "retrieval_pipeline": "recall_merge_rerank",
        "candidate_k": candidate_k,
        "retrieval_top_k": top_k,
        "leaf_retrieve_level": LEAF_RETRIEVE_LEVEL,
        "recall_count": recall_count,
        "deduplicated_recall_count": len(deduplicated),
        "retrieval_empty": len(final_docs) == 0,
    }
    return {"docs": final_docs, "meta": meta}
