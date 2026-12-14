"""文档版本向量化、精确核验与按版本清理。"""

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from itertools import batched

from backend.core.errors import AppError, ErrorCode
from backend.core.settings import EmbeddingSettings
from backend.providers.core import ProviderCode, ProviderError
from backend.providers.embedding import EmbeddingScope, EmbeddingService
from backend.providers.runtime import provider_runtime
from backend.indexing.manifest import IndexVersionVerification
from backend.indexing.milvus_client import (
    CATALOG_METADATA_FIELDS,
    MilvusStore,
    get_milvus_store,
)

VectorProgressCallback = Callable[[int, int, int | None], None]

CATALOG_COLLECTION_SUFFIX = "_catalog_v1"
_VERSION_SCOPE_FIELDS = (
    "tenant_id",
    "knowledge_base_id",
    "document_id",
    "document_version_id",
    "index_version",
)
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


@dataclass(frozen=True)
class IndexVersionScope:
    """即使写入失败也足以精确定位候选版本的清理 scope。"""

    collection_name: str
    tenant_id: str
    knowledge_base_id: str
    document_id: str
    document_version_id: str
    index_version: str

    def __post_init__(self) -> None:
        for field in (
            "collection_name",
            "tenant_id",
            "knowledge_base_id",
            "document_id",
            "document_version_id",
            "index_version",
        ):
            value = getattr(self, field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field} must be a non-empty string")
            object.__setattr__(self, field, value.strip())


@dataclass(frozen=True)
class IndexWriteReceipt(IndexVersionScope):
    """一次候选索引写入的可核验回执。"""

    chunk_ids: tuple[str, ...]
    attempted_count: int
    inserted_count: int
    batch_count: int

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.chunk_ids or any(not item for item in self.chunk_ids):
            raise ValueError("chunk_ids must contain non-empty IDs")
        if len(set(self.chunk_ids)) != len(self.chunk_ids):
            raise ValueError("chunk_ids must be unique")
        if self.attempted_count != len(self.chunk_ids):
            raise ValueError("attempted_count must equal the receipt chunk count")
        if self.inserted_count != self.attempted_count:
            raise ValueError("inserted_count must equal attempted_count")
        if self.batch_count <= 0:
            raise ValueError("batch_count must be positive")


def _required_string(document: Mapping, field: str) -> str:
    value = document.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"versioned document requires non-empty {field}")
    return value.strip()


def _normalize_acl_tags(value) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError("acl_tags must be a collection of strings")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError("acl_tags must contain strings")
        tag = item.strip()
        if not tag or tag in seen:
            continue
        seen.add(tag)
        normalized.append(tag)
    return normalized


def _insert_count(response: dict, expected: int) -> int:
    """校验 Milvus insert 回执中的实际写入数量。"""

    count = response.get("insert_count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise RuntimeError("Milvus returned an invalid insert count")
    if count != expected:
        raise RuntimeError(
            f"Milvus inserted {count} records, expected {expected} for the batch"
        )
    return count


class MilvusWriter:
    """文档版本向量化并写入独立的 Catalog collection。"""

    def __init__(
        self,
        embedding_service: EmbeddingService | None = None,
        milvus_manager: MilvusStore | None = None,
        *,
        embedding_settings: EmbeddingSettings | None = None,
    ):
        self.embedding_settings = (
            embedding_settings or provider_runtime.settings.embedding
        )
        self.embedding_service = embedding_service or provider_runtime.embedding_service
        self.milvus_manager = milvus_manager or get_milvus_store()

    def _store_for_collection(self, collection_name: str | None) -> MilvusStore:
        if collection_name is None:
            collection_name = (
                f"{self.milvus_manager.collection_name}{CATALOG_COLLECTION_SUFFIX}"
            )
        if collection_name == self.milvus_manager.collection_name:
            return self.milvus_manager
        return self.milvus_manager.with_collection(collection_name)

    def build_version_scope(
        self,
        *,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        document_version_id: str,
        index_version: str,
        collection_name: str | None = None,
    ) -> IndexVersionScope:
        """在写入前创建可供失败补偿使用的稳定 scope。"""

        store = self._store_for_collection(collection_name)
        return IndexVersionScope(
            collection_name=store.collection_name,
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            document_id=document_id,
            document_version_id=document_version_id,
            index_version=index_version,
        )

    def _encode_batch(
        self,
        batch: tuple[dict, ...],
        *,
        scope: EmbeddingScope,
        size: int,
        written: int,
        progress: VectorProgressCallback | None,
        ownership_guard: Callable[[], None] | None,
    ) -> tuple[dict[str, list[float]], int]:
        """在一次写入内按长度分组，减少补齐。按片段 ID 取回向量，保持写入顺序。"""
        ordered = sorted(batch, key=lambda doc: len(doc["text"]))
        by_id: dict[str, list[float]] = {}
        while len(by_id) < len(ordered):
            if ownership_guard:
                ownership_guard()
            offset = len(by_id)
            group = ordered[offset : offset + size]
            try:
                vectors = self.embedding_service.embed_documents(
                    [doc["text"] for doc in group],
                    scope=scope,
                    deadline=time.monotonic()
                    + self.embedding_settings.document_timeout_seconds,
                )
            except ProviderError as exc:
                if exc.code != ProviderCode.PROVIDER_TIMEOUT:
                    raise
                if len(group) == 1:
                    raise AppError(
                        ErrorCode.EMBEDDING_TIMEOUT,
                        "单个片段的向量计算超时",
                        status_code=504,
                        retryable=True,
                        stage="embedding",
                    ) from exc
                size = len(group) // 2
                if progress:
                    progress(written + offset, written, size)
                continue
            if len(vectors) != len(group):
                raise RuntimeError(
                    "embedding provider returned an unexpected vector count"
                )
            for doc, vector in zip(group, vectors, strict=True):
                by_id[doc["chunk_id"]] = vector
            if progress:
                progress(written + len(by_id), written, None)
        return by_id, size

    def write_versioned_documents(
        self,
        documents: list[dict],
        *,
        collection_name: str | None = None,
        batch_size: int | None = None,
        progress_callback: VectorProgressCallback | None = None,
        ownership_guard: Callable[[], None] | None = None,
    ) -> IndexWriteReceipt:
        """写入候选版本。回调依次报告已编码数、已确认写入数和可选的缩批大小。"""

        if not documents:
            raise ValueError("versioned documents must not be empty")
        encode_size = self.embedding_settings.document_batch_size
        if batch_size is None:
            batch_size = max(32, encode_size)
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")

        # 按插入顺序保留唯一 ID，供写库和清单核对共用。
        rows: dict[str, dict] = {}
        expected_scope: tuple[str, ...] | None = None
        for document in documents:
            if not isinstance(document, Mapping):
                raise ValueError("versioned documents must be mappings")
            normalized = dict(document)
            normalized["text"] = _required_string(document, "text")
            normalized["filename"] = _required_string(document, "filename")
            normalized["file_type"] = _required_string(document, "file_type")
            for field in CATALOG_METADATA_FIELDS:
                if field == "acl_tags":
                    normalized[field] = _normalize_acl_tags(document.get(field))
                else:
                    normalized[field] = _required_string(document, field)
            if not _SHA256_RE.fullmatch(normalized["content_hash"]):
                raise ValueError("content_hash must be a SHA-256 hex digest")

            chunk_id = _required_string(document, "chunk_id")
            if chunk_id in rows:
                raise ValueError(f"duplicate versioned chunk_id: {chunk_id}")
            normalized["chunk_id"] = chunk_id

            scope = tuple(normalized[field] for field in _VERSION_SCOPE_FIELDS)
            if expected_scope is None:
                expected_scope = scope
            elif scope != expected_scope:
                raise ValueError("all versioned documents must share one version scope")
            rows[chunk_id] = normalized

        assert expected_scope is not None
        store = self._store_for_collection(collection_name)
        store.init_versioned_collection(self.embedding_settings.dimension)

        tenant_id, knowledge_base_id, document_id, version_id, index_version = (
            expected_scope
        )
        scope = IndexVersionScope(
            collection_name=store.collection_name,
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            document_id=document_id,
            document_version_id=version_id,
            index_version=index_version,
        )
        if ownership_guard:
            ownership_guard()
        store.delete_by_version(
            tenant_id=scope.tenant_id,
            knowledge_base_id=scope.knowledge_base_id,
            document_id=scope.document_id,
            document_version_id=scope.document_version_id,
            index_version=scope.index_version,
        )
        if ownership_guard:
            ownership_guard()

        embedding_scope = EmbeddingScope(
            namespace=self.embedding_settings.cache_namespace,
            tenant_id=tenant_id,
            index_id=version_id,
        )
        inserted_count = 0
        batch_count = 0
        for batch in batched(rows.values(), batch_size):
            vectors, encode_size = self._encode_batch(
                batch,
                scope=embedding_scope,
                size=encode_size,
                written=inserted_count,
                progress=progress_callback,
                ownership_guard=ownership_guard,
            )
            if ownership_guard:
                ownership_guard()
            insert_data = [
                {
                    "dense_embedding": vectors[document["chunk_id"]],
                    "text": document["text"],
                    "filename": document["filename"],
                    "file_type": document["file_type"],
                    "page_number": int(document.get("page_number", 0) or 0),
                    "chunk_idx": int(document.get("chunk_idx", 0) or 0),
                    "chunk_id": document["chunk_id"],
                    "parent_chunk_id": document.get("parent_chunk_id", ""),
                    "root_chunk_id": document.get("root_chunk_id", ""),
                    "chunk_level": int(document.get("chunk_level", 0) or 0),
                    **{field: document[field] for field in CATALOG_METADATA_FIELDS},
                }
                for document in batch
            ]
            response = store.insert(insert_data)
            if ownership_guard:
                ownership_guard()
            inserted_count += _insert_count(response, len(batch))
            batch_count += 1
            if progress_callback:
                progress_callback(inserted_count, inserted_count, None)

        return IndexWriteReceipt(
            collection_name=store.collection_name,
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            document_id=document_id,
            document_version_id=version_id,
            index_version=index_version,
            chunk_ids=tuple(rows),
            attempted_count=len(rows),
            inserted_count=inserted_count,
            batch_count=batch_count,
        )

    def verify_receipt(self, receipt: IndexWriteReceipt) -> IndexVersionVerification:
        store = self._store_for_collection(receipt.collection_name)
        return store.verify_version(
            tenant_id=receipt.tenant_id,
            knowledge_base_id=receipt.knowledge_base_id,
            document_id=receipt.document_id,
            document_version_id=receipt.document_version_id,
            index_version=receipt.index_version,
            expected_chunk_ids=receipt.chunk_ids,
        )

    def delete_by_version(self, scope: IndexVersionScope) -> int:
        store = self._store_for_collection(scope.collection_name)
        return store.delete_by_version(
            tenant_id=scope.tenant_id,
            knowledge_base_id=scope.knowledge_base_id,
            document_id=scope.document_id,
            document_version_id=scope.document_version_id,
            index_version=scope.index_version,
        )
