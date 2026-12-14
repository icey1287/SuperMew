from collections import defaultdict
from collections.abc import Callable
import asyncio
import time
from typing import List, Tuple, Dict, Any, Optional

from backend.documents.retrieval import (
    DocumentRetrievalScope,
    RetrievalSnapshot,
    RetrievalTarget,
)
from backend.indexing.milvus_client import (
    HybridRetrievalUnsupported,
    get_milvus_store,
)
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
from backend.rag.reranking import RerankStage

_settings = provider_runtime.settings
RERANK_TIMEOUT_SECONDS = _settings.rerank.timeout_seconds
AUTO_MERGE_ENABLED = _settings.rag.auto_merge_enabled
AUTO_MERGE_THRESHOLD = _settings.rag.auto_merge_threshold
LEAF_RETRIEVE_LEVEL = _settings.rag.leaf_retrieve_level
RETRIEVAL_CANDIDATE_MULTIPLIER = _settings.rag.retrieval_candidate_multiplier
RETRIEVAL_TOP_K = _settings.rag.retrieval_top_k
RERANK_MIN_SCORE = _settings.rerank.min_score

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
    "retrieval_required_target_count",
    "retrieval_optional_target_count",
    "retrieval_optional_missing_count",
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
    "retrieval_degraded_code",
)

_embedding_service = provider_runtime.embedding_service
_milvus_manager = get_milvus_store()
_parent_chunk_store = ParentChunkStore()
_document_retrieval_scope = DocumentRetrievalScope()
_provider_executor = ProviderExecutor()
_rerank_stage: RerankStage | None = None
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


def _effective_score(doc: dict) -> Optional[float]:
    """精排分优先，否则用召回分；用于合并聚合与合并后重排。"""
    rerank_score = doc.get("rerank_score")
    if rerank_score is not None:
        return float(rerank_score)
    score = doc.get("score")
    if score is not None:
        return float(score)
    return None


def _merge_rank_score_into(target: dict, source: dict) -> None:
    incoming = _effective_score(source)
    if incoming is None:
        return
    uses_rerank = (
        source.get("rerank_score") is not None or target.get("rerank_score") is not None
    )
    if uses_rerank:
        existing = target.get("rerank_score")
        if existing is None:
            target["rerank_score"] = incoming
        else:
            target["rerank_score"] = max(float(existing), incoming)
        return
    existing = target.get("score")
    if existing is None:
        target["score"] = incoming
    else:
        target["score"] = max(float(existing), incoming)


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
    parent_slot: Dict[str, int] = {}
    merged_count = 0
    for doc in docs:
        parent_id = (doc.get("parent_chunk_id") or "").strip()
        if not parent_id or parent_id not in parent_map:
            merged_docs.append(doc)
            continue

        if parent_id in parent_slot:
            existing = merged_docs[parent_slot[parent_id]]
            _merge_rank_score_into(existing, doc)
            merged_count += 1
            continue

        parent_doc = dict(parent_map[parent_id])
        _merge_rank_score_into(parent_doc, doc)
        parent_doc["merged_from_children"] = True
        parent_doc["merged_child_count"] = len(groups[parent_id])
        parent_slot[parent_id] = len(merged_docs)
        merged_docs.append(parent_doc)
        merged_count += 1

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


def dedupe_documents(docs: List[dict]) -> List[dict]:
    """按 chunk_id 去重；重复项保留更高 rank 分（rerank_score 优先）。"""
    by_key: Dict[str, dict] = {}
    order: List[str] = []
    for item in docs:
        chunk_id = (item.get("chunk_id") or "").strip()
        key = (
            chunk_id
            or f"{item.get('filename')}|{item.get('page_number')}|{item.get('text')}"
        )
        if key not in by_key:
            by_key[key] = item
            order.append(key)
            continue
        _merge_rank_score_into(by_key[key], item)
    return [by_key[key] for key in order]


def _get_rerank_stage() -> RerankStage:
    global _rerank_stage
    if _rerank_stage is None:
        rerank = provider_runtime.settings.rerank
        provider = provider_runtime.get_reranker_sync()
        _rerank_stage = RerankStage(
            provider,
            loop_bridge=provider_runtime.bridge,
            candidate_limit=rerank.candidate_limit,
            max_document_characters=rerank.max_document_characters,
            max_total_characters=rerank.max_total_characters,
            min_score=RERANK_MIN_SCORE,
        )
    return _rerank_stage


def _rerank_documents(
    query: str,
    docs: List[dict],
    top_k: int,
    *,
    deadline: float | None = None,
    cancellation: Callable[[], bool] | None = None,
) -> Tuple[List[dict], Dict[str, Any]]:
    stage_deadline = _bounded_deadline(deadline, RERANK_TIMEOUT_SECONDS)
    return _get_rerank_stage().run(
        query,
        docs,
        top_k,
        deadline=stage_deadline,
        cancellation=cancellation,
    )


def _retrieve_target(
    target: RetrievalTarget,
    *,
    dense_embedding: list[float],
    query: str,
    candidate_k: int,
    vector_deadline: float,
    cancellation: Callable[[], bool] | None,
) -> tuple[bool, str, List[dict]]:
    """读取单个 target；hybrid capability 降级只影响这个 target。"""

    def _call() -> tuple[bool, str, List[dict]]:
        store = _milvus_manager.with_collection(target.collection_name)
        with store.search_session() as search:
            if not search.has_collection():
                if target.required:
                    raise RuntimeError("required Milvus target collection is missing")
                return True, "missing_optional", []
            try:
                documents = search.hybrid_retrieve(
                    dense_embedding=dense_embedding,
                    query=query,
                    top_k=candidate_k,
                    filter_expr=target.filter_expr,
                    timeout=_remaining_timeout(vector_deadline, VECTOR_TIMEOUT_SECONDS),
                )
                mode = "hybrid"
            except HybridRetrievalUnsupported:
                documents = search.dense_retrieve(
                    dense_embedding=dense_embedding,
                    top_k=candidate_k,
                    filter_expr=target.filter_expr,
                    timeout=_remaining_timeout(vector_deadline, VECTOR_TIMEOUT_SECONDS),
                )
                mode = "dense_fallback"
            return False, mode, _validate_retrieved_documents(documents)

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


def _interleave_target_documents(groups: List[List[dict]]) -> List[dict]:
    """按 target 内排名交错合并，避免禁用 rerank 时单 collection 独占候选。"""

    if not groups:
        return []
    fused: List[dict] = []
    for rank in range(max((len(group) for group in groups), default=0)):
        for group in groups:
            if rank < len(group):
                fused.append(group[rank])
    return fused


def _finalize_retrieval(
    query: str,
    retrieved: List[dict],
    top_k: int,
    retrieval_mode: str,
    candidate_k: int,
    candidate_config: Dict[str, Any],
    *,
    deadline: float | None = None,
    cancellation: Callable[[], bool] | None = None,
    retrieval_degraded_code: str | None = None,
    retrieval_context: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    """生产流水线：召回候选 → Auto-merge → Rerank（top_k）→ 阈值过滤。"""
    deduplicated = dedupe_documents(retrieved)
    candidates, merge_meta = _auto_merge_candidates(
        deduplicated,
        deadline=deadline,
        cancellation=cancellation,
    )
    reranked_docs, rerank_meta = _rerank_documents(
        query=query,
        docs=candidates,
        top_k=top_k,
        deadline=deadline,
        cancellation=cancellation,
    )
    post_rerank_count = int(rerank_meta.get("post_rerank_count", len(reranked_docs)))
    threshold_applied = bool(rerank_meta.get("rerank_threshold_applied"))
    final_docs = reranked_docs
    meta = {
        **rerank_meta,
        **merge_meta,
        **candidate_config,
        **dict(retrieval_context or {}),
        "retrieval_mode": retrieval_mode,
        "retrieval_pipeline": "recall_merge_rerank",
        "candidate_k": candidate_k,
        "retrieval_top_k": top_k,
        "leaf_retrieve_level": LEAF_RETRIEVE_LEVEL,
        "recall_count": len(retrieved),
        "deduplicated_recall_count": len(deduplicated),
        "rerank_min_score": RERANK_MIN_SCORE,
        "rerank_threshold_applied": threshold_applied,
        "post_rerank_count": post_rerank_count,
        "post_threshold_count": len(final_docs),
        "retrieval_empty": len(final_docs) == 0,
        "retrieval_degraded_code": retrieval_degraded_code,
    }
    return {"docs": final_docs, "meta": meta}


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
    if not snapshot.targets:
        return _finalize_retrieval(
            query=query,
            retrieved=[],
            candidate_k=candidate_k,
            candidate_config=candidate_config,
            top_k=top_k,
            retrieval_mode="catalog_empty",
            deadline=deadline,
            cancellation=cancellation,
            retrieval_context={
                "retrieval_index_id": snapshot.index_id,
                "retrieval_target_count": 0,
                "retrieval_required_target_count": 0,
                "retrieval_optional_target_count": 0,
                "retrieval_optional_missing_count": 0,
                "retrieval_target_results": [],
            },
        )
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
    target_groups: List[List[dict]] = []
    target_results: list[dict[str, Any]] = []
    active_modes: list[str] = []
    optional_missing_count = 0
    for target in snapshot.targets:
        missing, mode, documents = _retrieve_target(
            target,
            dense_embedding=dense_embedding,
            query=query,
            candidate_k=candidate_k,
            vector_deadline=vector_deadline,
            cancellation=cancellation,
        )
        if missing:
            optional_missing_count += 1
        else:
            active_modes.append(mode)
            target_groups.append(documents)
        target_results.append(
            {
                "collection_name": target.collection_name,
                "required": bool(target.required),
                "mode": mode,
                "hit_count": len(documents),
            }
        )

    retrieved = _interleave_target_documents(target_groups)
    mode_set = set(active_modes)
    if not active_modes:
        retrieval_mode = "catalog_empty"
    elif mode_set == {"hybrid"}:
        retrieval_mode = "hybrid"
    elif mode_set == {"dense_fallback"}:
        retrieval_mode = "dense_fallback"
    else:
        retrieval_mode = "hybrid_dense_fusion"
    degraded_code = (
        "HYBRID_RETRIEVAL_DEGRADED" if "dense_fallback" in mode_set else None
    )
    retrieval_context = {
        "retrieval_index_id": snapshot.index_id,
        "retrieval_target_count": len(snapshot.targets),
        "retrieval_required_target_count": sum(
            1 for target in snapshot.targets if target.required
        ),
        "retrieval_optional_target_count": sum(
            1 for target in snapshot.targets if not target.required
        ),
        "retrieval_optional_missing_count": optional_missing_count,
        "retrieval_target_results": target_results,
    }

    return _finalize_retrieval(
        query=query,
        retrieved=retrieved,
        top_k=top_k,
        retrieval_mode=retrieval_mode,
        candidate_k=candidate_k,
        candidate_config=candidate_config,
        deadline=deadline,
        cancellation=cancellation,
        retrieval_degraded_code=degraded_code,
        retrieval_context=retrieval_context,
    )
