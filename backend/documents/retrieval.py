from __future__ import annotations

import re
from dataclasses import dataclass

from backend.documents.catalog import DocumentCatalog
from backend.security.milvus_filters import (
    and_filter,
    eq_filter,
    version_identity_filter,
)


_COLLECTION_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,159}$")


@dataclass(frozen=True, slots=True)
class RetrievalTarget:
    """一次查询可读取的单个 Milvus collection 与不可变 filter。"""

    collection_name: str
    filter_expr: str


@dataclass(frozen=True, slots=True)
class RetrievalSnapshot:
    """由 PostgreSQL current pointer 投影出的查询快照。"""

    tenant_id: str
    targets: tuple[RetrievalTarget, ...]


def _collection_name(value: str) -> str:
    normalized = str(value or "").strip()
    if not _COLLECTION_RE.fullmatch(normalized):
        raise ValueError("invalid Milvus collection name in document catalog")
    return normalized


class DocumentRetrievalScope:
    """按集合汇总当前可见版本，为整轮检索固定过滤条件。"""

    def __init__(
        self,
        catalog: DocumentCatalog | None = None,
    ) -> None:
        self._catalog = catalog or DocumentCatalog()

    def resolve(
        self,
        *,
        tenant_id: str,
        knowledge_base_id: str | None = None,
        leaf_chunk_level: int = 3,
    ) -> RetrievalSnapshot:
        tenant = str(tenant_id or "").strip()
        if not tenant:
            raise ValueError("tenant_id must not be empty")
        if leaf_chunk_level < 0:
            raise ValueError("leaf_chunk_level must not be negative")

        by_collection: dict[str, list[str]] = {}
        for collection, version_id in self._catalog.published_versions(
            tenant_id=tenant, knowledge_base_id=knowledge_base_id
        ):
            by_collection.setdefault(_collection_name(collection), []).append(
                version_id
            )

        targets = tuple(
            RetrievalTarget(
                collection_name=collection,
                filter_expr=and_filter(
                    eq_filter("tenant_id", tenant),
                    version_identity_filter(sorted(version_ids)),
                    eq_filter("chunk_level", leaf_chunk_level),
                ),
            )
            for collection, version_ids in sorted(by_collection.items())
        )
        return RetrievalSnapshot(tenant_id=tenant, targets=targets)


__all__ = ["DocumentRetrievalScope", "RetrievalSnapshot", "RetrievalTarget"]
