"""API 和索引 worker 各自持有一个 Milvus 客户端，集合名与过滤条件留在调用侧。"""

from __future__ import annotations

import math
import os
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from functools import cache
from threading import Lock
from time import monotonic
from dataclasses import dataclass, replace
from uuid import uuid4

from pymilvus import (
    AnnSearchRequest,
    DataType,
    MilvusClient,
    RRFRanker,
    Function,
    FunctionType,
)
from backend.security.milvus_filters import version_scope_filter

QUERY_MAX_LIMIT = 16384
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

CATALOG_METADATA_FIELDS = [
    "tenant_id",
    "knowledge_base_id",
    "document_id",
    "document_version_id",
    "section_id",
    "acl_tags",
    "index_version",
    "content_hash",
]
RETRIEVAL_OUTPUT_FIELDS = [
    "text",
    "filename",
    "file_type",
    "page_number",
    "chunk_id",
    "parent_chunk_id",
    "root_chunk_id",
    "chunk_level",
    "chunk_idx",
    *CATALOG_METADATA_FIELDS,
]
_HIT_FIELDS = frozenset(RETRIEVAL_OUTPUT_FIELDS)
_HIT_TEXT_FIELDS = {"text", "filename", "chunk_id", *CATALOG_METADATA_FIELDS} - {
    "acl_tags"
}
_CATALOG_SCHEMA_FIELDS = {
    "id",
    "dense_embedding",
    "sparse_embedding",
    *RETRIEVAL_OUTPUT_FIELDS,
}


@dataclass(frozen=True)
class MilvusSettings:
    host: str
    port: str
    collection_name: str
    uri: str
    timeout: float

    @classmethod
    def from_env(cls) -> MilvusSettings:
        host = os.getenv("MILVUS_HOST", "localhost")
        port = os.getenv("MILVUS_PORT", "19530")
        collection = os.getenv("MILVUS_COLLECTION", "embeddings_collection")
        timeout = float(os.getenv("MILVUS_TIMEOUT", "30"))
        return cls(
            host=host,
            port=port,
            collection_name=collection,
            uri=f"http://{host}:{port}",
            timeout=timeout,
        )


@dataclass(frozen=True)
class IndexVersionVerification:
    """候选索引版本与预期 manifest 的精确核验结果。"""

    expected_ids: tuple[str, ...]
    actual_ids: tuple[str, ...]
    missing_ids: tuple[str, ...]
    unexpected_ids: tuple[str, ...]
    duplicate_ids: tuple[str, ...]
    expected_count: int
    actual_count: int
    exact: bool


class _Connection:
    """只同步首次连接与进程退出，RPC 本身可在不同分支并行执行。"""

    def __init__(self) -> None:
        self.lock = Lock()
        self.client: MilvusClient | None = None


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("Milvus request deadline exceeded")
    return remaining


def _single_query_hits(results) -> list[Mapping]:
    """Validate the MilvusClient one-query response before empty-result semantics."""

    if isinstance(results, (str, bytes, Mapping)) or results is None:
        raise ValueError("invalid Milvus search response")
    try:
        outer = list(results)
    except TypeError as exc:
        raise ValueError("invalid Milvus search response") from exc
    if len(outer) != 1:
        raise ValueError("Milvus search response must contain one query result")
    raw_hits = outer[0]
    if isinstance(raw_hits, (str, bytes, Mapping)) or raw_hits is None:
        raise ValueError("invalid Milvus hits response")
    try:
        hits = list(raw_hits)
    except TypeError as exc:
        raise ValueError("invalid Milvus hits response") from exc
    if any(not isinstance(hit, Mapping) for hit in hits):
        raise ValueError("invalid Milvus hit")
    return hits


def _format_retrieval_hit(hit: Mapping) -> dict:
    entity = hit.get("entity")
    if not isinstance(entity, Mapping) or "id" not in hit:
        raise ValueError("invalid Milvus hit entity")
    if not _HIT_FIELDS.issubset(entity):
        raise ValueError("Milvus hit is missing versioned fields")
    for field in _HIT_TEXT_FIELDS:
        if not isinstance(entity[field], str) or not entity[field].strip():
            raise ValueError(f"Milvus hit is missing {field}")
    # PyMilvus 的 ARRAY 可能是 Protobuf RepeatedScalarContainer。
    tags = entity["acl_tags"]
    if isinstance(tags, (str, bytes)) or not isinstance(tags, Sequence):
        raise ValueError("invalid Milvus acl_tags")
    if not _SHA256_RE.fullmatch(entity["content_hash"]):
        raise ValueError("Milvus hit has an invalid content_hash")
    distance = hit.get("distance")
    if (
        isinstance(distance, bool)
        or not isinstance(distance, (int, float))
        or not math.isfinite(distance)
    ):
        raise ValueError("Milvus hit has an invalid distance")
    return {
        "id": hit["id"],
        **{field: entity[field] for field in RETRIEVAL_OUTPUT_FIELDS},
        "acl_tags": list(tags),
        "score": float(distance),
    }


class MilvusStore:
    def __init__(
        self,
        settings: MilvusSettings | None = None,
        *,
        _connection: _Connection | None = None,
    ):
        self._settings = settings or MilvusSettings.from_env()
        self._connection = _connection or _Connection()

    @property
    def collection_name(self) -> str:
        return self._settings.collection_name

    def with_collection(self, name: str) -> MilvusStore:
        collection_name = (name or "").strip()
        if not collection_name:
            raise ValueError("collection name must not be empty")
        return MilvusStore(
            replace(self._settings, collection_name=collection_name),
            _connection=self._connection,
        )

    def client(self, *, deadline: float | None = None) -> MilvusClient:
        connection = self._connection
        cfg = self._settings
        limit = monotonic() + cfg.timeout
        if deadline is not None:
            limit = min(limit, deadline)
        if not connection.lock.acquire(timeout=_remaining(limit)):
            raise TimeoutError("Milvus connection deadline exceeded")
        try:
            if connection.client is None:
                # 同进程的独立 Store 也不能通过 SDK 的默认别名关掉彼此的连接。
                connection.client = MilvusClient(
                    uri=cfg.uri, timeout=_remaining(limit), alias=uuid4().hex
                )
            return connection.client
        finally:
            connection.lock.release()

    def close(self) -> None:
        """由应用在所有分支退出后关闭，下一次启动仍可延迟建连。"""
        connection = self._connection
        with connection.lock:
            if connection.client is not None:
                connection.client.close()
                connection.client = None

    def hybrid_retrieve(
        self,
        dense_embedding: list[float],
        query: str,
        top_k: int = 5,
        rrf_k: int = 60,
        filter_expr: str = "",
        timeout: float | None = None,
    ) -> list[dict]:
        dense_search = AnnSearchRequest(
            data=[dense_embedding],
            anns_field="dense_embedding",
            param={"metric_type": "IP", "params": {"ef": 64}},
            limit=top_k * 2,
            expr=filter_expr,
        )
        sparse_search = AnnSearchRequest(
            data=[query],
            anns_field="sparse_embedding",
            param={"metric_type": "BM25", "params": {"drop_ratio_search": 0.2}},
            limit=top_k * 2,
            expr=filter_expr,
        )
        deadline = monotonic() + timeout if timeout is not None else None
        client = self.client(deadline=deadline)
        results = client.hybrid_search(
            collection_name=self.collection_name,
            reqs=[dense_search, sparse_search],
            ranker=RRFRanker(k=rrf_k),
            limit=top_k,
            output_fields=RETRIEVAL_OUTPUT_FIELDS,
            timeout=_remaining(deadline) if deadline is not None else None,
        )
        return [_format_retrieval_hit(hit) for hit in _single_query_hits(results)]

    @staticmethod
    def ensure_collection(
        client: MilvusClient,
        collection_name: str,
        dense_dim: int,
    ) -> None:
        if client.has_collection(collection_name):
            description = client.describe_collection(collection_name)
            if not isinstance(description, Mapping):
                raise RuntimeError("invalid Milvus collection description")
            fields = description.get("fields")
            if not isinstance(fields, (list, tuple)):
                raise RuntimeError("Milvus collection description has no fields")
            field_names = {
                field.get("name") for field in fields if isinstance(field, Mapping)
            }
            missing = sorted(_CATALOG_SCHEMA_FIELDS - field_names)
            if missing:
                raise RuntimeError(
                    "versioned Milvus collection is missing fields: "
                    + ", ".join(missing)
                )
            return

        schema = client.create_schema(auto_id=True, enable_dynamic_field=False)
        schema.add_field("id", DataType.INT64, is_primary=True, auto_id=True)
        schema.add_field("dense_embedding", DataType.FLOAT_VECTOR, dim=dense_dim)
        schema.add_field("sparse_embedding", DataType.SPARSE_FLOAT_VECTOR)
        schema.add_field(
            "text",
            DataType.VARCHAR,
            max_length=65535,
            enable_analyzer=True,
            analyzer_params={"type": "chinese"},
        )
        schema.add_field("filename", DataType.VARCHAR, max_length=255)
        schema.add_field("file_type", DataType.VARCHAR, max_length=50)
        schema.add_field("page_number", DataType.INT64)
        schema.add_field("chunk_idx", DataType.INT64)
        schema.add_field("chunk_id", DataType.VARCHAR, max_length=512)
        schema.add_field("parent_chunk_id", DataType.VARCHAR, max_length=512)
        schema.add_field("root_chunk_id", DataType.VARCHAR, max_length=512)
        schema.add_field("chunk_level", DataType.INT64)
        schema.add_field("tenant_id", DataType.VARCHAR, max_length=64)
        schema.add_field("knowledge_base_id", DataType.VARCHAR, max_length=64)
        schema.add_field("document_id", DataType.VARCHAR, max_length=64)
        schema.add_field("document_version_id", DataType.VARCHAR, max_length=64)
        schema.add_field("section_id", DataType.VARCHAR, max_length=256)
        schema.add_field(
            "acl_tags",
            DataType.ARRAY,
            element_type=DataType.VARCHAR,
            max_capacity=128,
            max_length=256,
        )
        schema.add_field("index_version", DataType.VARCHAR, max_length=64)
        schema.add_field("content_hash", DataType.VARCHAR, max_length=64)

        bm25_function = Function(
            name="text_bm25_emb",
            function_type=FunctionType.BM25,
            input_field_names=["text"],
            output_field_names=["sparse_embedding"],
        )
        schema.add_function(bm25_function)

        index_params = client.prepare_index_params()
        index_params.add_index(
            field_name="dense_embedding",
            index_type="HNSW",
            metric_type="IP",
            params={"M": 16, "efConstruction": 256},
        )
        index_params.add_index(
            field_name="sparse_embedding",
            index_type="SPARSE_INVERTED_INDEX",
            metric_type="BM25",
        )
        client.create_collection(
            collection_name=collection_name,
            schema=schema,
            index_params=index_params,
        )

    def init_versioned_collection(self, dense_dim: int) -> None:
        self.ensure_collection(self.client(), self.collection_name, dense_dim)

    def insert(self, data: list[dict]):
        return self.client().insert(self.collection_name, data)

    def query_all(
        self,
        filter_expr: str,
        output_fields: list[str],
        *,
        consistency_level: str,
    ) -> list:
        client = self.client()
        out: list = []
        offset = 0
        while True:
            batch = client.query(
                collection_name=self.collection_name,
                filter=filter_expr,
                output_fields=output_fields,
                limit=QUERY_MAX_LIMIT,
                offset=offset,
                consistency_level=consistency_level,
            )
            if not batch:
                break
            out.extend(batch)
            if len(batch) < QUERY_MAX_LIMIT:
                break
            offset += len(batch)
        return out

    def query_version_chunk_ids(
        self,
        *,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        document_version_id: str,
        index_version: str | None = None,
    ) -> list[str]:
        """读取一个精确版本 scope 中的全部 chunk ID（保留重复项）。"""

        expression = version_scope_filter(
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            document_id=document_id,
            document_version_ids=[document_version_id],
            index_version=index_version,
        )
        rows = self.query_all(
            expression,
            output_fields=["chunk_id"],
            consistency_level="Strong",
        )
        chunk_ids: list[str] = []
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError("invalid Milvus version query response")
            chunk_id = row.get("chunk_id")
            if not isinstance(chunk_id, str) or not chunk_id.strip():
                raise ValueError("Milvus version row is missing chunk_id")
            chunk_ids.append(chunk_id)
        return chunk_ids

    def verify_version(
        self,
        *,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        document_version_id: str,
        expected_chunk_ids: Iterable[str],
        index_version: str | None = None,
    ) -> IndexVersionVerification:
        """同时核验 ID 集合、物理 count 与重复 ID。"""

        expected_ids = tuple(expected_chunk_ids)
        if any(not isinstance(item, str) or not item.strip() for item in expected_ids):
            raise ValueError("expected_chunk_ids must contain non-empty strings")
        if len(set(expected_ids)) != len(expected_ids):
            raise ValueError("expected_chunk_ids must be unique")

        actual_ids = tuple(
            self.query_version_chunk_ids(
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
                document_version_id=document_version_id,
                index_version=index_version,
            )
        )
        expected_set = set(expected_ids)
        actual_set = set(actual_ids)
        duplicate_ids = tuple(
            sorted(
                chunk_id for chunk_id, count in Counter(actual_ids).items() if count > 1
            )
        )
        missing_ids = tuple(sorted(expected_set - actual_set))
        unexpected_ids = tuple(sorted(actual_set - expected_set))
        expected_count = len(expected_ids)
        actual_count = len(actual_ids)
        exact = (
            not missing_ids
            and not unexpected_ids
            and not duplicate_ids
            and expected_count == actual_count
        )
        return IndexVersionVerification(
            expected_ids=expected_ids,
            actual_ids=actual_ids,
            missing_ids=missing_ids,
            unexpected_ids=unexpected_ids,
            duplicate_ids=duplicate_ids,
            expected_count=expected_count,
            actual_count=actual_count,
            exact=exact,
        )

    def delete_by_version(
        self,
        *,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        document_version_id: str,
        index_version: str | None = None,
    ) -> int:
        """只删除一个租户、知识库、文档和版本的候选向量。"""

        result = self.delete(
            version_scope_filter(
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
                document_version_ids=[document_version_id],
                index_version=index_version,
            )
        )
        if isinstance(result, Mapping) and "delete_count" in result:
            count = result["delete_count"]
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError("invalid Milvus delete_count")
            return count
        return 0

    def delete(self, filter_expr: str):
        return self.client().delete(
            collection_name=self.collection_name, filter=filter_expr
        )

    def drop_collection(self) -> None:
        client = self.client()
        if client.has_collection(self.collection_name):
            client.drop_collection(self.collection_name)


@cache
def get_milvus_store() -> MilvusStore:
    return MilvusStore()
