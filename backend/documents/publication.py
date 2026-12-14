from __future__ import annotations

import math
import os
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

from backend.core.errors import AppError, ErrorCode
from backend.core.settings import get_settings
from backend.documents.catalog import (
    BuildProfile,
    DocumentCatalog,
    DocumentRecord,
    DocumentVersionRecord,
    IndexJobExecution,
    IndexJobRecord,
    IndexJobStatus,
    ManifestEntry,
    PublicationResult,
    UploadReservation,
    VersionBuild,
)
from backend.indexing.document_loader import DocumentArtifactMetadata, DocumentLoader
from backend.indexing.milvus_client import MilvusSettings
from backend.indexing.milvus_writer import MilvusWriter
from backend.indexing.parent_chunk_store import ParentChunkStore
from backend.security.uploads import StoredUpload


UPLOAD_STEPS: tuple[tuple[str, str], ...] = (
    ("upload", "文档上传"),
    ("reserve", "候选版本准备"),
    ("parse", "解析与版本化分块"),
    ("parent_store", "候选父级分块写入"),
    ("vector_store", "向量计算与写入"),
    ("verify", "索引一致性核验"),
    ("publish", "原子发布新版本"),
)
_STEP_ORDER = tuple(key for key, _label in UPLOAD_STEPS)
_STEP_LABELS = dict(UPLOAD_STEPS)
_STEP_GLOBAL_PROGRESS = {
    "upload": 5,
    "reserve": 10,
    "parse": 30,
    "parent_store": 45,
    "vector_store": 80,
    "verify": 95,
    "publish": 100,
}


@dataclass(slots=True)
class _VectorProgress:
    """每次构建单独计速。首批不估算，后续批次平滑每个片段的耗时。"""

    total: int
    encoded: int = 0
    written: int = 0
    sampled_at: float | None = None
    seconds_per_chunk: float | None = None

    def update(self, encoded: int, written: int, retry_size: int | None) -> str:
        if retry_size is not None:
            self.seconds_per_chunk = self.sampled_at = None
            return f"向量计算超时，正在以每批 {retry_size} 个片段重试"
        if encoded > self.encoded:
            now = monotonic()
            if self.sampled_at is not None and now > self.sampled_at:
                sample = (now - self.sampled_at) / (encoded - self.encoded)
                previous = self.seconds_per_chunk
                self.seconds_per_chunk = (
                    sample if previous is None else 0.7 * previous + 0.3 * sample
                )
            self.sampled_at = now
        self.encoded = encoded
        self.written = written
        if written == self.total:
            return "候选向量已写入"
        if encoded == self.total:
            return "向量已算完，正在写入最后一批"
        return "正在计算向量"

    @property
    def percent(self) -> int:
        if self.written == self.total:
            return 100
        return min(99, round(100 * self.encoded / self.total))

    def snapshot(self) -> dict:
        return {
            "total_chunks": self.total,
            "encoded_chunks": self.encoded,
            "processed_chunks": self.written,
            "chunks_per_second": 1 / self.seconds_per_chunk
            if self.seconds_per_chunk and self.encoded < self.total
            else None,
        }


@dataclass(frozen=True, slots=True)
class DocumentPublicationConfig:
    tenant_id: str
    knowledge_base_name: str
    parser_version: str
    chunker_version: str
    embedding_model: str
    index_version: str
    vector_collection: str
    upload_dir: Path
    max_attempts: int

    @classmethod
    def from_runtime(cls) -> DocumentPublicationConfig:
        settings = get_settings()
        embedding_identity = (
            f"{settings.embedding.model}@{settings.embedding.revision}"
        )[:160]
        return cls(
            tenant_id=os.getenv("DEFAULT_TENANT_ID", "default").strip() or "default",
            knowledge_base_name=(
                os.getenv("DEFAULT_KNOWLEDGE_BASE_NAME", "默认知识库").strip()
                or "默认知识库"
            ),
            parser_version=(
                os.getenv("DOCUMENT_PARSER_VERSION", "").strip() or "document-loader-v3"
            ),
            chunker_version=(
                os.getenv("DOCUMENT_CHUNKER_VERSION", "").strip()
                or "three-level-800-100-v3"
            ),
            embedding_model=embedding_identity,
            index_version=(
                os.getenv("DOCUMENT_INDEX_VERSION", "catalog-v1").strip()
                or "catalog-v1"
            ),
            vector_collection=MilvusSettings.from_env().collection_name,
            upload_dir=settings.storage.upload_dir,
            max_attempts=settings.worker.max_attempts,
        )

    @property
    def build_profile(self) -> BuildProfile:
        return BuildProfile(
            parser_version=self.parser_version,
            chunker_version=self.chunker_version,
            embedding_model=self.embedding_model,
            index_version=self.index_version,
        )


@dataclass(frozen=True, slots=True)
class DocumentRetirementOutcome:
    document_id: str
    canonical_name: str
    chunks_deleted: int
    cleanup_required: bool = False
    cleanup_error_code: str | None = None
    cleanup_step: str | None = None
    retirement_job_id: str | None = None


def _source_path(upload_dir: Path, object_key: str) -> Path:
    root = upload_dir.resolve()
    path = (root / object_key).resolve()
    if path.parent != root:
        raise AppError(
            ErrorCode.STORAGE_UNAVAILABLE,
            "文档对象路径无效",
            status_code=503,
        )
    if not path.is_file():
        raise AppError(
            ErrorCode.STORAGE_UNAVAILABLE,
            "待处理文档对象不存在",
            status_code=503,
            retryable=True,
        )
    return path


class DocumentPublication:
    """构建并核验临时索引，发布和清理结果由持有任务的 worker 提交。"""

    def __init__(
        self,
        *,
        catalog: DocumentCatalog | None = None,
        loader: DocumentLoader | None = None,
        parent_store: ParentChunkStore | None = None,
        writer: MilvusWriter | None = None,
        config: DocumentPublicationConfig | None = None,
    ) -> None:
        self.catalog = catalog or DocumentCatalog()
        self.loader = loader or DocumentLoader()
        self.parent_store = parent_store or ParentChunkStore()
        self.writer = writer or MilvusWriter()
        self.config = config or DocumentPublicationConfig.from_runtime()

    def submit(self, stored_upload: StoredUpload, owner_id: int) -> UploadReservation:
        try:
            knowledge_base = self.catalog.ensure_knowledge_base(
                tenant_id=self.config.tenant_id,
                owner_id=owner_id,
                name=self.config.knowledge_base_name,
            )
            reservation = self.catalog.reserve_upload(
                tenant_id=self.config.tenant_id,
                knowledge_base_id=knowledge_base.id,
                canonical_name=stored_upload.original_name,
                owner_id=owner_id,
                content_sha256=stored_upload.content_sha256,
                source_object_key=stored_upload.object_key,
                media_type=stored_upload.media_type,
                size_bytes=stored_upload.size_bytes,
                processing_profile=self.config.build_profile,
                vector_collection=self.config.vector_collection,
                max_attempts=self.config.max_attempts,
            )
        except Exception:
            self._discard_upload(stored_upload)
            raise
        if reservation.version.source_object_key != stored_upload.object_key:
            self._discard_upload(stored_upload)
        return reservation

    def _discard_upload(self, stored_upload: StoredUpload) -> None:
        root = self.config.upload_dir.resolve()
        path = stored_upload.path.resolve()
        if path.parent == root:
            with suppress(OSError):
                path.unlink(missing_ok=True)

    @staticmethod
    def _manifest(documents: list[dict], store_kind: str) -> list[ManifestEntry]:
        return [
            ManifestEntry(
                chunk_id=str(document["chunk_id"]),
                content_hash=str(document["content_hash"]),
                store_kind=store_kind,
                section_id=str(document.get("section_id", "")),
                chunk_level=int(document.get("chunk_level", 0) or 0),
            )
            for document in documents
        ]

    @staticmethod
    def _assert_recorded_profile(build: VersionBuild) -> None:
        recorded = BuildProfile(
            parser_version=build.version.parser_version,
            chunker_version=build.version.chunker_version,
            embedding_model=build.version.embedding_model,
            index_version=build.version.index_version,
        )
        if recorded.fingerprint != build.version.build_fingerprint:
            raise AppError(
                ErrorCode.CONFLICT,
                "候选版本 build profile 完整性校验失败",
                status_code=409,
                safe_details={
                    "job_build_fingerprint": build.version.build_fingerprint,
                    "recorded_build_fingerprint": recorded.fingerprint,
                },
                stage="build_profile_integrity",
            )

    def _assert_worker_build_profile(self, build: VersionBuild) -> None:
        configured = self.config.build_profile
        if configured.fingerprint != build.version.build_fingerprint:
            raise AppError(
                ErrorCode.CONFLICT,
                "当前 worker 构建能力与候选版本 profile 不匹配",
                status_code=409,
                retryable=True,
                safe_details={
                    "job_build_fingerprint": build.version.build_fingerprint,
                    "worker_build_fingerprint": configured.fingerprint,
                },
                stage="worker_capability",
            )

    def run(self, job_id: str, *, execution: IndexJobExecution) -> PublicationResult:
        build = self.catalog.assert_index_lease(job_id=job_id, execution=execution)
        self._assert_recorded_profile(build)
        # 已核验的任务崩溃后只需提交发布事务。
        if build.job.status != IndexJobStatus.STAGED:
            self._assert_worker_build_profile(build)
            self._stage(build, execution)
        return self._publish_with_reconciliation(build, execution)

    def _stage(self, build: VersionBuild, execution: IndexJobExecution) -> None:
        job_id = build.job.id
        fence = build.job.publication_fence

        def check_owner() -> None:
            self.catalog.assert_index_lease(job_id=job_id, execution=execution)

        def report(
            step: str,
            percent: int,
            message: str,
            *,
            progress: int | None = None,
            vectors: _VectorProgress | None = None,
        ) -> None:
            patch = {
                "message": message,
                "active_step": step,
                "active_step_percent": percent,
            }
            if vectors is not None:
                patch.update(vectors.snapshot())
            self.catalog.update_job(
                job_id=job_id,
                publication_fence=fence,
                execution=execution,
                status=IndexJobStatus.RUNNING,
                current_step=step,
                progress=max(
                    build.job.progress, progress or _STEP_GLOBAL_PROGRESS[step]
                ),
                step_state_patch=patch,
            )

        scope = self.writer.build_version_scope(
            tenant_id=build.document.tenant_id,
            knowledge_base_id=build.document.knowledge_base_id,
            document_id=build.document.id,
            document_version_id=build.version.id,
            index_version=build.version.index_version,
            collection_name=build.version.vector_collection,
        )
        stage = "reserve"
        try:
            report(stage, 100, "文件已准备就绪", vectors=_VectorProgress(0))
            stage = "parse"
            report(stage, 5, "正在解析文件并生成三级分块", progress=12)
            check_owner()
            source_path = _source_path(
                self.config.upload_dir,
                build.version.source_object_key,
            )
            try:
                documents = self.loader.load_document(
                    str(source_path),
                    build.document.canonical_name,
                    metadata=DocumentArtifactMetadata(
                        tenant_id=build.document.tenant_id,
                        knowledge_base_id=build.document.knowledge_base_id,
                        document_id=build.document.id,
                        document_version_id=build.version.id,
                        index_version=build.version.index_version,
                    ),
                )
            except AppError:
                raise
            except Exception as exc:
                raise AppError(
                    ErrorCode.DOCUMENT_PARSE_FAILED,
                    "文档处理失败",
                    status_code=422,
                ) from exc
            check_owner()
            parent_documents = [
                document
                for document in documents
                if int(document.get("chunk_level", 0) or 0) in {1, 2}
            ]
            leaf_documents = [
                document
                for document in documents
                if int(document.get("chunk_level", 0) or 0) == 3
            ]
            if not leaf_documents:
                raise AppError(
                    ErrorCode.DOCUMENT_PARSE_FAILED,
                    "文档处理失败，未生成可检索叶子分块",
                    status_code=422,
                )
            vectors = _VectorProgress(len(leaf_documents))
            report(
                stage,
                100,
                f"分块完成，父块 {len(parent_documents)} 个，叶子 {len(leaf_documents)} 个",
                vectors=vectors,
            )
            stage = "parent_store"
            report(stage, 10, "正在写入父块", progress=32)
            # 重试只覆盖当前任务可能写到一半的临时数据。
            check_owner()
            self.parent_store.delete_by_version(
                tenant_id=scope.tenant_id,
                knowledge_base_id=scope.knowledge_base_id,
                document_id=scope.document_id,
                document_version_id=scope.document_version_id,
                index_version=scope.index_version,
            )
            check_owner()
            parent_count = self.parent_store.upsert_documents(parent_documents)
            check_owner()
            if parent_count != len(parent_documents):
                raise RuntimeError("parent chunk write count mismatch")
            parent_verification = self.parent_store.verify_version(
                tenant_id=scope.tenant_id,
                knowledge_base_id=scope.knowledge_base_id,
                document_id=scope.document_id,
                document_version_id=scope.document_version_id,
                index_version=scope.index_version,
                expected_chunk_ids=[
                    str(document["chunk_id"]) for document in parent_documents
                ],
            )
            check_owner()
            if not parent_verification.exact:
                raise RuntimeError("parent chunk exact verification failed")
            report(stage, 100, f"已核对 {parent_count} 个父块")

            stage = "vector_store"

            start = _STEP_GLOBAL_PROGRESS["parent_store"] + 1
            span = _STEP_GLOBAL_PROGRESS["vector_store"] - start

            def on_vector_progress(
                encoded: int, written: int, retry_size: int | None = None
            ) -> None:
                message = vectors.update(encoded, written, retry_size)
                report(
                    stage,
                    vectors.percent,
                    message,
                    progress=start + span * vectors.percent // 100,
                    vectors=vectors,
                )

            on_vector_progress(0, 0)
            check_owner()
            receipt = self.writer.write_versioned_documents(
                leaf_documents,
                collection_name=scope.collection_name,
                progress_callback=on_vector_progress,
                ownership_guard=check_owner,
            )
            check_owner()
            stage = "verify"
            report(stage, 25, "正在核对分块与向量清单", progress=85, vectors=vectors)
            check_owner()
            vector_verification = self.writer.verify_receipt(receipt)
            check_owner()
            if not vector_verification.exact:
                raise RuntimeError("Milvus exact verification failed")
            manifest = [
                *self._manifest(parent_documents, "parent"),
                *self._manifest(leaf_documents, "vector"),
            ]
            self.catalog.record_manifest(
                job_id=job_id,
                publication_fence=fence,
                entries=manifest,
                vector_chunk_count=len(leaf_documents),
                parent_chunk_count=len(parent_documents),
                execution=execution,
            )
        except AppError:
            raise
        except Exception as exc:
            code = (
                ErrorCode.VECTOR_STORE_UNAVAILABLE
                if stage in {"vector_store", "verify"}
                else ErrorCode.STORAGE_UNAVAILABLE
            )
            raise AppError(
                code,
                f"{_STEP_LABELS[stage]}失败",
                status_code=503,
                retryable=True,
                stage=stage,
            ) from exc

    def _publish_with_reconciliation(
        self,
        build: VersionBuild,
        execution: IndexJobExecution,
    ) -> PublicationResult:
        try:
            return self.catalog.publish(
                job_id=build.job.id,
                publication_fence=build.job.publication_fence,
                expected_current_version_id=build.job.expected_current_version_id,
                execution=execution,
            )
        except Exception as exc:
            try:
                refreshed = self.catalog.load_build(
                    job_id=build.job.id,
                    tenant_id=build.document.tenant_id,
                )
            except Exception as refresh_exc:
                raise AppError(
                    ErrorCode.STORAGE_UNAVAILABLE,
                    "发布结果暂时无法确认，候选版本已保留以便安全重试",
                    status_code=503,
                    retryable=True,
                    stage="publish",
                ) from refresh_exc
            current = refreshed.document.current_version
            if (
                refreshed.job.status == IndexJobStatus.COMPLETED
                and current is not None
                and current.id == refreshed.version.id
            ):
                previous = build.document.current_version
                return PublicationResult(
                    document=refreshed.document,
                    version=refreshed.version,
                    previous_version=(
                        previous
                        if previous is not None and previous.id != refreshed.version.id
                        else None
                    ),
                    published=True,
                )
            pending = refreshed.document.pending_version
            if (
                refreshed.job.status == IndexJobStatus.STAGED
                and pending is not None
                and pending.id == refreshed.version.id
            ):
                raise AppError(
                    ErrorCode.STORAGE_UNAVAILABLE,
                    "候选版本已完成核验，原子发布将在后续重试",
                    status_code=503,
                    retryable=True,
                    stage="publish",
                ) from exc
            raise

    def cleanup_version(
        self,
        *,
        document: DocumentRecord,
        version: DocumentVersionRecord,
        step_callback: Callable[[str], None] | None = None,
    ) -> int:
        deleted_vectors = 0
        scope = self.writer.build_version_scope(
            tenant_id=document.tenant_id,
            knowledge_base_id=document.knowledge_base_id,
            document_id=document.id,
            document_version_id=version.id,
            index_version=version.index_version,
            collection_name=version.vector_collection,
        )
        try:
            self._notify_cleanup_step(step_callback, "milvus")
            deleted_vectors = self.writer.delete_by_version(scope)
            self._notify_cleanup_step(step_callback, "parent_store")
        except AppError:
            raise
        except Exception as exc:
            raise AppError(
                ErrorCode.STORAGE_UNAVAILABLE,
                "文档向量索引清理暂时失败",
                status_code=503,
                retryable=True,
                stage="milvus",
            ) from exc
        try:
            self.parent_store.delete_by_version(
                tenant_id=scope.tenant_id,
                knowledge_base_id=scope.knowledge_base_id,
                document_id=scope.document_id,
                document_version_id=scope.document_version_id,
                index_version=scope.index_version,
            )
            self._notify_cleanup_step(step_callback, "object_store")
        except AppError:
            raise
        except Exception as exc:
            raise AppError(
                ErrorCode.STORAGE_UNAVAILABLE,
                "文档父级分块清理暂时失败",
                status_code=503,
                retryable=True,
                stage="parent_store",
            ) from exc
        try:
            self._unlink_version_object(version)
            self._notify_cleanup_step(step_callback, "finalize")
        except AppError:
            raise
        except Exception as exc:
            raise AppError(
                ErrorCode.STORAGE_UNAVAILABLE,
                "文档版本对象清理暂时失败",
                status_code=503,
                retryable=True,
                stage="object_store",
            ) from exc
        return deleted_vectors

    @staticmethod
    def _notify_cleanup_step(
        callback: Callable[[str], None] | None,
        step: str,
    ) -> None:
        if callback is not None:
            callback(step)

    def _unlink_version_object(self, version: DocumentVersionRecord) -> None:
        root = self.config.upload_dir.resolve()
        path = (root / version.source_object_key).resolve()
        if path.parent != root:
            raise AppError(
                ErrorCode.STORAGE_UNAVAILABLE,
                "文档对象清理路径无效",
                status_code=503,
            )
        path.unlink(missing_ok=True)

    def retire(
        self,
        canonical_name: str,
    ) -> DocumentRetirementOutcome:
        retirement_job_id = f"retire_{uuid4().hex}"
        document = self._find_document(canonical_name)
        if document is None:
            raise AppError(
                ErrorCode.NOT_FOUND,
                "文档不存在",
                status_code=404,
            )
        try:
            result = self.catalog.retire(
                tenant_id=self.config.tenant_id,
                knowledge_base_id=document.knowledge_base_id,
                canonical_name=canonical_name,
                retirement_job_id=retirement_job_id,
            )
        except AppError:
            raise
        except Exception as exc:
            raise AppError(
                ErrorCode.STORAGE_UNAVAILABLE,
                "文档删除 scope 暂时无法原子持久化，请重试删除",
                status_code=503,
                retryable=True,
                safe_details={
                    "logical_retired": False,
                    "catalog_scope_revoked": False,
                },
                stage="document_catalog",
            ) from exc
        if not result.found:
            raise AppError(
                ErrorCode.NOT_FOUND,
                "文档不存在",
                status_code=404,
            )
        document = self._find_document(canonical_name)
        if document is None:
            raise AppError(
                ErrorCode.CONFLICT,
                "目录删除结果缺少文档 scope",
                status_code=409,
            )
        return DocumentRetirementOutcome(
            document_id=document.id,
            canonical_name=document.canonical_name,
            chunks_deleted=0,
            cleanup_required=bool(result.cleanup_versions),
            cleanup_error_code=None,
            cleanup_step=("pending" if result.cleanup_versions else None),
            retirement_job_id=retirement_job_id,
        )

    def _find_document(self, canonical_name: str) -> DocumentRecord | None:
        offset = 0
        while True:
            documents = self.catalog.list_documents(
                tenant_id=self.config.tenant_id,
                include_deleted=True,
                limit=1000,
                offset=offset,
            )
            match = next(
                (item for item in documents if item.canonical_name == canonical_name),
                None,
            )
            if match is not None or len(documents) < 1000:
                return match
            offset += len(documents)

    def get_job_view(self, job_id: str) -> dict[str, Any]:
        return index_job_view(
            self.catalog.get_job(job_id=job_id, tenant_id=self.config.tenant_id)
        )

    def list_job_views(self, *, limit: int = 100) -> list[dict[str, Any]]:
        return [
            index_job_view(job)
            for job in self.catalog.list_jobs(
                tenant_id=self.config.tenant_id,
                limit=limit,
                offset=0,
            )
        ]


def _view_step_key(current_step: str) -> str:
    aliases = {
        "uploaded": "upload",
        "verified": "verify",
        "published": "publish",
        "failed": "publish",
        "superseded": "publish",
    }
    normalized = aliases.get(current_step, current_step)
    return normalized if normalized in _STEP_ORDER else "reserve"


def _job_message(job: IndexJobRecord, active: str) -> str:
    if job.status == IndexJobStatus.COMPLETED:
        return "文档版本已发布"
    if job.status == IndexJobStatus.CANCELLED:
        return "文档入库已取消"
    if job.status == IndexJobStatus.DEAD_LETTER:
        action = "入库失败，已达到重试上限"
    elif job.status == IndexJobStatus.FAILED:
        action = "入库失败"
    elif job.next_retry_at or job.status == IndexJobStatus.RETRY_WAIT:
        action = f"等待重试（已尝试 {job.attempts}/{job.max_attempts} 次）"
    elif job.status == IndexJobStatus.STAGED:
        return "候选索引已核验，正在发布"
    else:
        return str(job.step_state.get("message") or "等待处理")

    code = job.error_code
    if not code:
        return action
    reason = {
        ErrorCode.EMBEDDING_TIMEOUT: "单个片段的向量计算超时",
        ErrorCode.EMBEDDING_UNAVAILABLE: "向量编码服务不可用",
        ErrorCode.PROVIDER_TIMEOUT: f"{_STEP_LABELS[active]}超时",
        ErrorCode.VECTOR_STORE_TIMEOUT: "Milvus 写入或校验超时",
        ErrorCode.VECTOR_STORE_UNAVAILABLE: "向量存储不可用",
        ErrorCode.DOCUMENT_PARSE_FAILED: "无法解析文档或提取有效文字",
        ErrorCode.STORAGE_UNAVAILABLE: "存储服务不可用",
    }.get(code, _STEP_LABELS[active] + "未完成")
    return f"{action}，{reason}（{code}）"


def index_job_view(job: IndexJobRecord) -> dict[str, Any]:
    failed = job.status in {
        IndexJobStatus.FAILED,
        IndexJobStatus.CANCELLED,
        IndexJobStatus.DEAD_LETTER,
    }
    state = dict(job.step_state or {})
    active = _view_step_key(
        str(state.get("active_step") or job.current_step)
        if failed
        else job.current_step
    )
    active_percent = int(state.get("active_step_percent", 0) or 0)
    if job.status == IndexJobStatus.STAGED:
        active, active_percent = "publish", 0
    active_index = _STEP_ORDER.index(active)
    message = _job_message(job, active)
    total = int(state.get("total_chunks") or 0)
    written = int(state.get("processed_chunks") or 0)
    encoded = int(state.get("encoded_chunks", written))
    rate = None
    if (
        job.status == IndexJobStatus.RUNNING
        and active == "vector_store"
        and encoded < total
    ):
        rate = state.get("chunks_per_second")
    steps: list[dict[str, Any]] = []
    for index, key in enumerate(_STEP_ORDER):
        if job.status == IndexJobStatus.COMPLETED:
            percent, status = 100, "completed"
        elif index < active_index:
            percent, status = 100, "completed"
        elif index == active_index:
            percent = max(0, min(100, active_percent))
            if failed:
                status = "failed"
            elif job.next_retry_at or job.status == IndexJobStatus.RETRY_WAIT:
                status = "pending"
            else:
                status = "running"
        else:
            percent, status = 0, "pending"
        steps.append(
            {
                "key": key,
                "label": _STEP_LABELS[key],
                "percent": percent,
                "status": status,
                "message": message if index == active_index else "",
            }
        )
    return {
        "job_id": job.id,
        "document_id": job.document_id,
        "document_version_id": job.document_version_id,
        "filename": job.canonical_name,
        "status": str(job.status),
        "current_step": active,
        "message": message,
        "total_chunks": total,
        "encoded_chunks": encoded,
        "processed_chunks": written,
        "chunks_per_second": rate,
        "eta_seconds": math.ceil((total - encoded) / rate) if rate else None,
        "error": job.error_code,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "execution_fence": job.execution_fence,
        "next_retry_at": (
            job.next_retry_at.replace(tzinfo=UTC).isoformat()
            if job.next_retry_at
            else None
        ),
        "created_at": job.created_at.isoformat(),
        "updated_at": job.updated_at.isoformat(),
        "steps": steps,
    }


__all__ = [
    "DocumentPublication",
    "DocumentPublicationConfig",
    "DocumentRetirementOutcome",
    "UPLOAD_STEPS",
    "index_job_view",
]
