from unittest.mock import patch

import pytest
from pymilvus.exceptions import ErrorCode, MilvusException

from backend.documents.retrieval import RetrievalSnapshot, RetrievalTarget
from backend.indexing import milvus_client
from backend.providers import ProviderCode, ProviderError, ProviderExecutor
from test_rag_latency_guards import load_utils


def _utils(**overrides):
    env = {
        "RERANK_MODEL": "",
        "RERANK_BINDING_HOST": "",
        "RERANK_API_KEY": "",
        "AUTO_MERGE_ENABLED": "false",
    }
    env.update(overrides)
    utils, _embedding = load_utils(env)
    utils._provider_executor = ProviderExecutor(sleeper=lambda _seconds: None)
    return utils


def _target(
    collection: str,
    *,
    filter_expr: str = "chunk_level == 3",
):
    return RetrievalTarget(
        collection_name=collection,
        filter_expr=filter_expr,
    )


def _snapshot(*targets, index_id="index-current", tenant_id="tenant-a"):
    return RetrievalSnapshot(
        tenant_id=tenant_id,
        index_id=index_id,
        targets=tuple(targets),
    )


class Scope:
    def __init__(self, snapshot=None, error=None):
        self.snapshot = snapshot
        self.error = error
        self.calls = []

    def resolve(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.snapshot


class Embedding:
    def __init__(self):
        self.calls = []

    def embed_query(self, query, **kwargs):
        self.calls.append((query, kwargs))
        return [0.1, 0.2]


class TargetStore:
    def __init__(self, *, hybrid=None, hybrid_error=None):
        self.hybrid = list(hybrid or [])
        self.hybrid_error = hybrid_error
        self.hybrid_calls = []

    def hybrid_retrieve(self, **kwargs):
        self.hybrid_calls.append(kwargs)
        if self.hybrid_error:
            raise self.hybrid_error
        return list(self.hybrid)


class RoutedStore:
    def __init__(self, stores):
        self.stores = dict(stores)
        self.requested = []

    def with_collection(self, name):
        self.requested.append(name)
        return self.stores[name]


def _doc(chunk_id, text, score=0.9):
    return {
        "chunk_id": chunk_id,
        "text": text,
        "filename": "guide.pdf",
        "page_number": 1,
        "score": score,
    }


def test_versioned_only_uses_snapshot_index_and_exact_target_filter():
    utils = _utils()
    target = _target(
        "catalog_v1",
        filter_expr='tenant_id == "tenant-a" and document_version_id in ["v2"]',
    )
    scope = Scope(_snapshot(target, index_id="manifest-fingerprint"))
    embedding = Embedding()
    store = TargetStore(hybrid=[_doc("v2::chunk-1", "versioned evidence")])
    utils._document_retrieval_scope = scope
    utils._embedding_service = embedding
    utils._milvus_manager = RoutedStore({"catalog_v1": store})

    result = utils.retrieve_documents("question", top_k=2, tenant_id="tenant-a")

    assert [item["chunk_id"] for item in result["docs"]] == ["v2::chunk-1"]
    assert scope.calls == [
        {
            "tenant_id": "tenant-a",
            "knowledge_base_id": None,
            "leaf_chunk_level": 3,
        }
    ]
    embedding_scope = embedding.calls[0][1]["scope"]
    assert embedding_scope.tenant_id == "tenant-a"
    assert embedding_scope.index_id == "manifest-fingerprint"
    assert store.hybrid_calls[0]["filter_expr"] == target.filter_expr
    assert result["meta"]["retrieval_index_id"] == "manifest-fingerprint"
    assert result["meta"]["retrieval_target_count"] == 1


def test_one_hybrid_call_per_target_without_existence_probe():
    utils = _utils()
    utils._milvus_manager = milvus_client.MilvusStore()
    with patch.object(milvus_client, "MilvusClient") as connect:
        client = connect.return_value
        client.hybrid_search.return_value = [[]]
        result = utils.retrieve_documents(
            "question",
            tenant_id="tenant-a",
            retrieval_snapshot=_snapshot(_target("catalog_v1")),
        )
    connect.assert_called_once()
    client.has_collection.assert_not_called()
    client.hybrid_search.assert_called_once()
    client.search.assert_not_called()
    client.close.assert_not_called()
    utils._milvus_manager.close()
    client.close.assert_called_once()
    assert result["meta"]["retrieval_mode"] == "hybrid"


def test_index_not_found_is_an_explicit_failure_even_if_dense_search_would_succeed():
    utils = _utils()
    utils._milvus_manager = milvus_client.MilvusStore()
    with patch.object(milvus_client, "MilvusClient") as connect:
        client = connect.return_value
        client.hybrid_search.side_effect = MilvusException(
            code=ErrorCode.INDEX_NOT_FOUND, message="index missing"
        )
        client.search.return_value = [[]]
        with pytest.raises(ProviderError) as raised:
            utils.retrieve_documents(
                "question",
                tenant_id="tenant-a",
                retrieval_snapshot=_snapshot(_target("catalog_v1")),
            )
    assert raised.value.code == ProviderCode.VECTOR_STORE_UNAVAILABLE
    client.search.assert_not_called()
    connect.assert_called_once()
    client.close.assert_not_called()
    utils._milvus_manager.close()
    client.close.assert_called_once()


def test_pre_resolved_snapshot_skips_catalog_resolution():
    utils = _utils()
    target = _target("catalog_v1")
    snapshot = _snapshot(target, index_id="request-snapshot")
    scope = Scope(_snapshot(index_id="must-not-load"))
    utils._document_retrieval_scope = scope
    utils._embedding_service = Embedding()
    utils._milvus_manager = RoutedStore(
        {"catalog_v1": TargetStore(hybrid=[_doc("chunk-1", "evidence")])}
    )

    result = utils.retrieve_documents(
        "question",
        top_k=1,
        tenant_id="tenant-a",
        retrieval_snapshot=snapshot,
    )

    assert scope.calls == []
    assert result["meta"]["retrieval_index_id"] == "request-snapshot"


def test_retrieval_requires_an_explicit_nonempty_tenant_before_catalog_access():
    utils = _utils()
    scope = Scope(_snapshot(index_id="unused"))
    utils._document_retrieval_scope = scope

    with pytest.raises(TypeError, match="tenant_id"):
        utils.retrieve_documents("question", top_k=1)
    with pytest.raises(ValueError, match="tenant_id"):
        utils.retrieve_documents("question", top_k=1, tenant_id=" ")

    assert scope.calls == []


def test_catalog_snapshot_cannot_switch_the_requested_tenant():
    utils = _utils()
    scope = Scope(_snapshot(index_id="foreign-index", tenant_id="tenant-b"))
    embedding = Embedding()
    utils._document_retrieval_scope = scope
    utils._embedding_service = embedding

    with pytest.raises(ProviderError) as raised:
        utils.retrieve_documents("question", top_k=1, tenant_id="tenant-a")

    assert raised.value.code == ProviderCode.VECTOR_STORE_UNAVAILABLE
    assert embedding.calls == []


def test_zero_target_snapshot_short_circuits_without_embedding_or_milvus():
    utils = _utils()
    embedding = Embedding()
    utils._document_retrieval_scope = Scope(_snapshot(index_id="empty-index"))
    utils._embedding_service = embedding

    class ForbiddenMilvus:
        def with_collection(self, _name):
            raise AssertionError("empty catalog must not touch Milvus")

    utils._milvus_manager = ForbiddenMilvus()

    result = utils.retrieve_documents("question", top_k=2, tenant_id="tenant-a")

    assert result["docs"] == []
    assert result["meta"]["retrieval_mode"] == "catalog_empty"
    assert result["meta"]["retrieval_index_id"] == "empty-index"
    assert result["meta"]["retrieval_target_count"] == 0
    assert embedding.calls == []


def test_multiple_catalog_collections_are_routed_and_deduplicated():
    utils = _utils()
    primary = _target("catalog_v1")
    archive = _target("archive_catalog_v1")
    utils._document_retrieval_scope = Scope(_snapshot(primary, archive))
    utils._embedding_service = Embedding()
    utils._milvus_manager = RoutedStore(
        {
            "catalog_v1": TargetStore(
                hybrid=[
                    _doc("versioned-1", "new evidence"),
                    _doc("shared", "shared evidence", 0.8),
                ]
            ),
            "archive_catalog_v1": TargetStore(
                hybrid=[
                    _doc("archive-1", "archive evidence"),
                    _doc("shared", "shared evidence", 0.7),
                ]
            ),
        }
    )

    result = utils.retrieve_documents("question", top_k=5, tenant_id="tenant-a")

    assert [item["chunk_id"] for item in result["docs"]] == [
        "versioned-1",
        "archive-1",
        "shared",
    ]
    assert [item["rrf_rank"] for item in result["docs"]] == [1, 1, 2]
    assert [item["candidate_rank"] for item in result["docs"]] == [1, 2, 3]
    assert result["meta"]["recall_count"] == 4
    assert result["meta"]["deduplicated_recall_count"] == 3
    assert result["meta"]["retrieval_target_results"] == [
        {"collection_name": "catalog_v1", "hit_count": 2},
        {"collection_name": "archive_catalog_v1", "hit_count": 2},
    ]
    assert len(utils._embedding_service.calls) == 1


def test_collection_scores_do_not_mutate_the_original_branch_or_reorder_shared_hits():
    utils = _utils()
    first = _doc("shared", "common", 0.02)
    best = _doc("shared", "common", 0.03)
    branches = [[first, _doc("last", "same text")], [_doc("other", "same text"), best]]
    documents, total = utils.interleave_documents(branches)
    assert total == 4
    assert [d["chunk_id"] for d in documents] == ["shared", "other", "last"]
    assert documents[0]["score"] == 0.03
    documents[0]["score"] = 1.0
    assert first["score"] == 0.02 and best["score"] == 0.03


def test_missing_collection_never_turns_partial_recall_into_a_success():
    utils = _utils()
    primary, archive = _target("current"), _target("archive")
    utils._document_retrieval_scope = Scope(_snapshot(primary, archive))
    utils._embedding_service = Embedding()
    current = TargetStore(hybrid=[_doc("v2::hit", "evidence")])
    missing = TargetStore(
        hybrid_error=MilvusException(code=100, message="collection not found")
    )
    utils._milvus_manager = RoutedStore({"current": current, "archive": missing})

    with pytest.raises(ProviderError) as raised:
        utils.retrieve_documents("question", top_k=1, tenant_id="tenant-a")

    assert raised.value.code == ProviderCode.VECTOR_STORE_UNAVAILABLE
    assert len(current.hybrid_calls) == 1
    assert len(missing.hybrid_calls) == 2
    assert len(utils._embedding_service.calls) == 1


def test_catalog_failure_is_typed_before_embedding_and_never_becomes_empty():
    utils = _utils()
    scope = Scope(error=ConnectionError("catalog unavailable"))
    embedding = Embedding()
    utils._document_retrieval_scope = scope
    utils._embedding_service = embedding

    with pytest.raises(ProviderError) as raised:
        utils.retrieve_documents("question", top_k=1, tenant_id="tenant-a")

    assert raised.value.code == ProviderCode.VECTOR_STORE_UNAVAILABLE
    assert len(scope.calls) == 2
    assert embedding.calls == []


def test_parent_expansion_failure_is_typed_and_retried():
    utils = _utils(AUTO_MERGE_ENABLED="true", AUTO_MERGE_THRESHOLD="2")
    first = _doc("leaf-1", "first")
    second = _doc("leaf-2", "second")
    first["parent_chunk_id"] = "parent-1"
    second["parent_chunk_id"] = "parent-1"
    utils._document_retrieval_scope = Scope(_snapshot(_target("catalog")))
    utils._embedding_service = Embedding()
    utils._milvus_manager = RoutedStore(
        {"catalog": TargetStore(hybrid=[first, second])}
    )

    class BrokenParentStore:
        def __init__(self):
            self.calls = 0

        def get_documents_by_ids(self, _chunk_ids):
            self.calls += 1
            raise ConnectionError("parent store unavailable")

    parent_store = BrokenParentStore()
    utils._parent_chunk_store = parent_store

    with pytest.raises(ProviderError) as raised:
        utils.retrieve_documents("question", top_k=2, tenant_id="tenant-a")

    assert raised.value.code == ProviderCode.VECTOR_STORE_UNAVAILABLE
    assert parent_store.calls == 2


def test_parent_expansion_observes_shared_retrieval_deadline(monkeypatch):
    utils = _utils(AUTO_MERGE_ENABLED="true", AUTO_MERGE_THRESHOLD="2")
    first = _doc("leaf-1", "first")
    second = _doc("leaf-2", "second")
    first["parent_chunk_id"] = "parent-1"
    second["parent_chunk_id"] = "parent-1"
    utils._document_retrieval_scope = Scope(_snapshot(_target("catalog")))
    utils._embedding_service = Embedding()
    utils._milvus_manager = RoutedStore(
        {"catalog": TargetStore(hybrid=[first, second])}
    )

    class Clock:
        now = 0.0

        def monotonic(self):
            return self.now

    clock = Clock()

    class SlowParentStore:
        def get_documents_by_ids(self, _chunk_ids):
            clock.now = 11.0
            return []

    utils._parent_chunk_store = SlowParentStore()
    utils._provider_executor = ProviderExecutor(
        clock=clock.monotonic,
        sleeper=lambda seconds: setattr(clock, "now", clock.now + seconds),
    )
    monkeypatch.setattr(utils.time, "monotonic", clock.monotonic)

    with pytest.raises(ProviderError) as raised:
        utils.retrieve_documents("question", top_k=2, tenant_id="tenant-a")

    assert raised.value.code == ProviderCode.PROVIDER_TIMEOUT


def test_parent_expansion_observes_cancellation_after_store_call():
    utils = _utils(AUTO_MERGE_ENABLED="true", AUTO_MERGE_THRESHOLD="2")
    first = _doc("leaf-1", "first")
    second = _doc("leaf-2", "second")
    first["parent_chunk_id"] = "parent-1"
    second["parent_chunk_id"] = "parent-1"
    utils._document_retrieval_scope = Scope(_snapshot(_target("catalog")))
    utils._embedding_service = Embedding()
    utils._milvus_manager = RoutedStore(
        {"catalog": TargetStore(hybrid=[first, second])}
    )
    cancelled = False

    class CancellingParentStore:
        def get_documents_by_ids(self, _chunk_ids):
            nonlocal cancelled
            cancelled = True
            return []

    utils._parent_chunk_store = CancellingParentStore()

    with pytest.raises(utils.asyncio.CancelledError):
        utils.retrieve_documents(
            "question",
            top_k=2,
            tenant_id="tenant-a",
            cancellation=lambda: cancelled,
        )
