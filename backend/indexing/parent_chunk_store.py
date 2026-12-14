"""父级分块文档存储（用于 Auto-merging Retriever）。"""

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
from itertools import batched

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased

from backend.db.models import ParentChunk
from backend.infra.cache import cache
from backend.infra.database import SessionLocal


_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


@dataclass(frozen=True)
class ParentVersionVerification:
    """父块版本与预期 manifest 的精确核验结果。"""

    expected_ids: tuple[str, ...]
    actual_ids: tuple[str, ...]
    missing_ids: tuple[str, ...]
    unexpected_ids: tuple[str, ...]
    duplicate_ids: tuple[str, ...]
    metadata_mismatch_ids: tuple[str, ...]
    expected_count: int
    actual_count: int
    exact: bool


def _scope_value(field: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _acl_tags(value) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        tag = item.strip()
        if not tag or tag in seen:
            continue
        seen.add(tag)
        normalized.append(tag)
    return normalized


_SCOPE_FIELDS = (
    "tenant_id",
    "knowledge_base_id",
    "document_id",
    "document_version_id",
    "section_id",
    "index_version",
)
_SHARED_FIELDS = (
    *_SCOPE_FIELDS,
    "filename",
    "file_type",
    "page_number",
    "acl_tags",
    "content_hash",
)


def _artifact_identity(value: dict) -> dict[str, str]:
    identity = {field: _scope_value(field, value.get(field)) for field in _SCOPE_FIELDS}
    content_hash = _scope_value("content_hash", value.get("content_hash"))
    if not _SHA256_RE.fullmatch(content_hash):
        raise ValueError("content_hash must be a SHA-256 hex digest")
    identity["content_hash"] = content_hash
    return identity


def _valid_parent_row(value: dict) -> bool:
    try:
        _artifact_identity(value)
    except (TypeError, ValueError):
        return False
    if isinstance(value.get("text"), str):
        return True
    return (
        "text" in value
        and value["text"] is None
        and value.get("chunk_level") == 2
        and isinstance(value.get("parent_chunk_id"), str)
        and bool(value["parent_chunk_id"])
        and value["parent_chunk_id"] == value.get("root_chunk_id")
    )


def _can_share_text(child: dict, root: dict | None) -> bool:
    """只沿真实的 L2 → L1 链接共享，不能仅凭内容哈希或 ID 序号推断。"""
    return (
        child["chunk_level"] == 2
        and root is not None
        and root.get("chunk_level") == 1
        and isinstance(root.get("text"), str)
        and child["parent_chunk_id"] == child["root_chunk_id"] == root["chunk_id"]
        and root["chunk_id"] == root.get("root_chunk_id")
        and all(key in child and child[key] == root.get(key) for key in _SHARED_FIELDS)
        and sha256(root["text"].encode()).hexdigest() == child["content_hash"]
    )


class ParentChunkStore:
    """基于 PostgreSQL + Redis 的父级分块存储。"""

    @staticmethod
    def _to_dict(item: ParentChunk) -> dict:
        return {
            **{field: getattr(item, field) for field in _SHARED_FIELDS},
            "text": item.text,
            "chunk_id": item.chunk_id,
            "parent_chunk_id": item.parent_chunk_id,
            "root_chunk_id": item.root_chunk_id,
            "chunk_level": item.chunk_level,
            "chunk_idx": item.chunk_idx,
        }

    @staticmethod
    def _cache_key(chunk_id: str) -> str:
        return f"parent_chunk:{chunk_id}"

    @staticmethod
    def _version_query(
        db,
        *,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        document_version_id: str,
        index_version: str | None,
    ):
        query = db.query(ParentChunk).filter(
            ParentChunk.tenant_id == _scope_value("tenant_id", tenant_id),
            ParentChunk.knowledge_base_id
            == _scope_value("knowledge_base_id", knowledge_base_id),
            ParentChunk.document_id == _scope_value("document_id", document_id),
            ParentChunk.document_version_id
            == _scope_value("document_version_id", document_version_id),
        )
        if index_version is not None:
            query = query.filter(
                ParentChunk.index_version
                == _scope_value("index_version", index_version)
            )
        return query

    def upsert_documents(self, docs: list[dict]) -> int:
        """一次事务写入候选版本，提交成功后才批量预热缓存。"""
        rows = []
        for doc in docs:
            chunk_id = (doc.get("chunk_id") or "").strip()
            if not chunk_id:
                continue
            if not isinstance(doc.get("text"), str):
                raise ValueError("父块必须提供正文")
            rows.append(
                {
                    **_artifact_identity(doc),
                    "chunk_id": chunk_id,
                    "acl_tags": _acl_tags(doc.get("acl_tags")),
                    "text": doc["text"],
                    "filename": doc.get("filename", ""),
                    "file_type": doc.get("file_type", ""),
                    "page_number": int(doc.get("page_number", 0) or 0),
                    "parent_chunk_id": doc.get("parent_chunk_id", ""),
                    "root_chunk_id": doc.get("root_chunk_id", ""),
                    "chunk_level": int(doc.get("chunk_level", 0) or 0),
                    "chunk_idx": int(doc.get("chunk_idx", 0) or 0),
                }
            )
        if not rows:
            return 0

        # 在切成 SQL 批次之前按 ID 配对，输入顺序与批次边界不影响结果。
        roots = {row["chunk_id"]: row for row in rows if row["chunk_level"] == 1}
        for row in rows:
            root = roots.get(row["parent_chunk_id"])
            if root and row["text"] == root["text"] and _can_share_text(row, root):
                row["text"] = None

        # chunk_id 已包含文档版本。冲突时只允许同一作用域的幂等更新。
        with SessionLocal.begin() as db:
            for batch in batched(rows, 256):
                stmt = insert(ParentChunk).values(list(batch))
                incoming = stmt.excluded
                upsert = stmt.on_conflict_do_update(
                    index_elements=[ParentChunk.chunk_id],
                    set_={col.name: col for col in incoming if col.name != "chunk_id"},
                    where=(
                        (ParentChunk.tenant_id == incoming.tenant_id)
                        & (ParentChunk.knowledge_base_id == incoming.knowledge_base_id)
                        & (ParentChunk.document_id == incoming.document_id)
                        & (
                            ParentChunk.document_version_id
                            == incoming.document_version_id
                        )
                        & (ParentChunk.index_version == incoming.index_version)
                    ),
                )
                written = db.scalars(upsert.returning(ParentChunk.chunk_id)).all()
                if len(written) != len(batch):
                    raise ValueError("父块 ID 已被其他租户或文档版本使用")

        cache.set_many_json({self._cache_key(row["chunk_id"]): row for row in rows})
        return len(rows)

    def _cached_rows(self, ids: Iterable[str]) -> dict[str, dict]:
        keys = {chunk_id: self._cache_key(chunk_id) for chunk_id in ids}
        cached = cache.get_many_json(list(keys.values()))
        results = {}
        stale = []
        for chunk_id, key in keys.items():
            item = cached.get(key)
            if (
                isinstance(item, dict)
                and item.get("chunk_id") == chunk_id
                and _valid_parent_row(item)
            ):
                results[chunk_id] = item
            elif item is not None:
                stale.append(key)
        if stale:
            cache.delete_strict(*stale)
        return results

    def _load_rows(self, ids: list[str]) -> dict[str, dict]:
        """冷缓存用主键关联把缺失的 L2 和共享的 L1 一次读回。"""
        root = aliased(ParentChunk)
        results = {}
        with SessionLocal() as db:
            pairs = (
                db.query(ParentChunk, root)
                .outerjoin(
                    root,
                    ParentChunk.text.is_(None)
                    & (ParentChunk.parent_chunk_id == root.chunk_id),
                )
                .filter(ParentChunk.chunk_id.in_(ids))
            )
            for row, source in pairs:
                item = self._to_dict(row)
                _artifact_identity(item)
                if item["text"] is None:
                    parent = self._to_dict(source) if source is not None else None
                    if not _can_share_text(item, parent):
                        raise ValueError("父块正文的来源缺失或作用域不一致")
                    results[row.parent_chunk_id] = parent
                results[row.chunk_id] = item

        if results:
            cache.set_many_json(
                {self._cache_key(key): item for key, item in results.items()}
            )
        return results

    def get_documents_by_ids(self, chunk_ids: list[str]) -> list[dict]:
        """按请求顺序还原原文。只额外批量读取本次未请求的共享根块。"""
        ordered = [key for item in chunk_ids if (key := (item or "").strip())]
        if not ordered:
            return []
        ids = dict.fromkeys(ordered)
        rows = self._cached_rows(ids)
        extra = {
            item["parent_chunk_id"]
            for item in rows.values()
            if item["text"] is None and item["parent_chunk_id"] not in ids
        }
        if extra:
            rows.update(self._cached_rows(extra))

        # 根块与子块可能独立过期。缺失时按原请求回源，冲突时两边都失效。
        invalid = set()
        for key in ids:
            item = rows.get(key)
            if item is None or item["text"] is not None:
                continue
            parent_id = item["parent_chunk_id"]
            root = rows.get(parent_id)
            if not _can_share_text(item, root):
                rows.pop(key)
                if root is not None:
                    invalid.update((key, parent_id))
        if invalid:
            cache.delete_strict(*(self._cache_key(key) for key in invalid))
            # 同批内也可能有别的引用指向冲突根块，整批从同一个数据库快照恢复。
            rows.clear()

        missing = [key for key in ids if key not in rows]
        if missing:
            rows.update(self._load_rows(missing))

        for key in ids:
            item = rows.get(key)
            if item is not None and item["text"] is None:
                rows[key] = {**item, "text": rows[item["parent_chunk_id"]]["text"]}
        return [rows[key] for key in ordered if key in rows]

    def count_by_version(
        self,
        *,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        document_version_id: str,
        index_version: str | None = None,
    ) -> int:
        db = SessionLocal()
        try:
            return self._version_query(
                db,
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
                document_version_id=document_version_id,
                index_version=index_version,
            ).count()
        finally:
            db.close()

    def verify_version(
        self,
        *,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        document_version_id: str,
        expected_chunk_ids: Iterable[str],
        index_version: str | None = None,
    ) -> ParentVersionVerification:
        """核验父块 ID、count、重复项和完整 artifact metadata。"""

        expected_ids = tuple(expected_chunk_ids)
        if any(not isinstance(item, str) or not item.strip() for item in expected_ids):
            raise ValueError("expected_chunk_ids must contain non-empty strings")
        if len(set(expected_ids)) != len(expected_ids):
            raise ValueError("expected_chunk_ids must be unique")

        with SessionLocal() as db:
            rows = self._version_query(
                db,
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
                document_version_id=document_version_id,
                index_version=index_version,
            ).all()

        actual_ids = tuple(row.chunk_id for row in rows)
        expected_set = set(expected_ids)
        actual_set = set(actual_ids)
        duplicate_ids = tuple(
            sorted(
                chunk_id for chunk_id, count in Counter(actual_ids).items() if count > 1
            )
        )
        roots = {
            row.chunk_id: self._to_dict(row) for row in rows if row.chunk_level == 1
        }
        mismatches = []
        for row in rows:
            item = self._to_dict(row)
            if (
                not isinstance(row.acl_tags, list)
                or not _valid_parent_row(item)
                or (
                    row.text is None
                    and not _can_share_text(item, roots.get(row.parent_chunk_id))
                )
            ):
                mismatches.append(row.chunk_id)
        metadata_mismatch_ids = tuple(sorted(mismatches))
        missing_ids = tuple(sorted(expected_set - actual_set))
        unexpected_ids = tuple(sorted(actual_set - expected_set))
        expected_count = len(expected_ids)
        actual_count = len(actual_ids)
        exact = (
            not missing_ids
            and not unexpected_ids
            and not duplicate_ids
            and not metadata_mismatch_ids
            and expected_count == actual_count
        )
        return ParentVersionVerification(
            expected_ids=expected_ids,
            actual_ids=actual_ids,
            missing_ids=missing_ids,
            unexpected_ids=unexpected_ids,
            duplicate_ids=duplicate_ids,
            metadata_mismatch_ids=metadata_mismatch_ids,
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
        """精确删除一个版本；缓存先删，失败时保留 DB 真相供重试。"""

        db = SessionLocal()
        try:
            query = self._version_query(
                db,
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
                document_version_id=document_version_id,
                index_version=index_version,
            )
            rows = query.all()
            chunk_ids = [row.chunk_id for row in rows]
            if not chunk_ids:
                return 0
            cache.delete_strict(*(self._cache_key(chunk_id) for chunk_id in chunk_ids))
            query.delete(synchronize_session=False)
            db.commit()
            return len(chunk_ids)
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
