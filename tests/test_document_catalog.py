import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.support import stored_upload
from datetime import timedelta

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.core.errors import AppError, ErrorCode
from backend.db.models import (
    Base,
    Document,
    DocumentCleanupJob,
    DocumentVersion,
    IndexJob,
    IndexManifest,
    KnowledgeBase,
    User,
)
from backend.documents.catalog import (
    CleanupJobExecution,
    CleanupJobStatus,
    DocumentCatalog,
    DocumentVersionStatus,
    IndexJobExecution,
    IndexJobStatus,
    ManifestEntry,
)


class DocumentCatalogTests(unittest.TestCase):
    def setUp(self):
        self.upload_dir = Path(self.enterContext(TemporaryDirectory()))
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        with self.Session.begin() as db:
            db.add(User(id=1, username="alice", password_hash="hash", role="user"))
        self.catalog = DocumentCatalog(self.Session)
        self.knowledge_base = self.catalog.ensure_knowledge_base(
            tenant_id="tenant-a",
            owner_id=1,
            name="default",
            knowledge_base_id="kb-default",
        )

    def tearDown(self):
        self.engine.dispose()

    def reserve(
        self,
        content: str,
        *,
        name: str = "guide.pdf",
        collection: str = "documents_v2",
        max_attempts: int = 3,
    ):
        return self.catalog.reserve_upload(
            tenant_id="tenant-a",
            knowledge_base_id=self.knowledge_base.id,
            owner_id=1,
            upload=stored_upload(self.upload_dir, content.encode(), name=name),
            index_version="catalog-v1",
            vector_collection=collection,
            max_attempts=max_attempts,
        )

    def claim(self, reservation):
        build = self.catalog.claim_index_job(worker_id="builder", lease_seconds=30)
        self.assertEqual(reservation.job.id, build.job.id)
        return IndexJobExecution("builder", build.job.execution_fence)

    def claim_cleanup(self, version_id):
        build = self.catalog.claim_cleanup_job(worker_id="cleaner", lease_seconds=30)
        self.assertIsNotNone(build)
        self.assertEqual(version_id, build.version.id)
        return {
            "job_id": build.job.id,
            "execution": CleanupJobExecution("cleaner", build.job.execution_fence),
        }

    def stage(self, reservation, execution=None):
        return self.catalog.record_manifest(
            job_id=reservation.job.id,
            publication_fence=reservation.publication_fence,
            execution=execution,
            entries=[
                ManifestEntry(
                    chunk_id=f"{reservation.version.id}:chunk:0",
                    store_kind="vector",
                    section_id="section-1",
                    chunk_level=1,
                ),
                ManifestEntry(
                    chunk_id=f"{reservation.version.id}:parent:0",
                    store_kind="parent",
                    section_id="section-1",
                    chunk_level=0,
                ),
            ],
            vector_chunk_count=1,
            parent_chunk_count=1,
        )

    def publish(self, reservation, execution=None):
        self.stage(reservation, execution)
        return self.catalog.publish(
            execution=execution,
            job_id=reservation.job.id,
            publication_fence=reservation.publication_fence,
            expected_current_version_id=reservation.expected_current_version_id,
        )

    def test_equal_sizes_and_a_long_shared_prefix_do_not_hide_replacement(self):
        prefix = "x" * (1024 * 1024)
        first = self.reserve(prefix + "1")
        self.publish(first)
        same = self.reserve(prefix + "1")
        self.assertTrue(same.already_current)
        self.assertEqual(first.version.id, same.version.id)
        changed = self.reserve(prefix + "2")
        self.assertTrue(changed.created)
        self.assertNotEqual(changed.version.id, first.version.id)
        self.assertEqual(changed.version.id, self.reserve(prefix + "2").version.id)
        self.assertEqual(first.version.id, self.reserve(prefix + "1").version.id)

    def test_comparison_does_not_follow_an_object_outside_the_upload_directory(self):
        upload = stored_upload(self.upload_dir, b"not a real pdf")
        with self.assertRaises(AppError) as error:
            upload.matches_object("../old.pdf")
        self.assertEqual(error.exception.code, ErrorCode.STORAGE_UNAVAILABLE)

    def test_missing_old_object_forces_a_fresh_build(self):
        first = self.reserve("document")
        self.publish(first)
        (self.upload_dir / first.version.source_object_key).unlink()
        replacement = self.reserve("document")
        self.assertTrue(replacement.created)
        self.assertEqual(first.version.id, replacement.expected_current_version_id)

    def test_idempotent_upload_only_reuses_the_index_in_the_requested_collection(self):
        first = self.reserve("version-one")
        repeated = self.reserve("version-one")

        self.assertTrue(first.created)
        self.assertFalse(repeated.created)
        self.assertEqual(first.version.id, repeated.version.id)
        self.assertEqual(first.job.id, repeated.job.id)
        self.assertEqual(first.publication_fence, repeated.publication_fence)

        rebuilt = self.reserve("version-one", collection="second_collection")
        self.assertNotEqual(first.version.id, rebuilt.version.id)
        with self.Session() as db:
            self.assertEqual(2, db.query(DocumentVersion).count())
            self.assertEqual(2, db.query(IndexJob).count())
            old = db.get(DocumentVersion, first.version.id)
            old_job = db.get(IndexJob, first.job.id)
            self.assertEqual(DocumentVersionStatus.SUPERSEDED, old.status)
            self.assertEqual(IndexJobStatus.CANCELLED, old_job.status)

    def test_reupload_uses_the_published_job_without_reconstructing_history(self):
        first = self.reserve("document")
        self.publish(first)
        copy = self.reserve("document")
        self.assertTrue(copy.already_current)
        self.assertEqual(first.job.id, copy.job.id)
        with self.Session.begin() as db:
            db.delete(db.get(IndexJob, first.job.id))
        with self.assertRaises(AppError):
            self.reserve("document")
        with self.Session() as db:
            self.assertEqual(0, db.query(IndexJob).count())

    def test_retrieval_snapshot_excludes_documents_from_inactive_knowledge_bases(self):
        self.publish(self.reserve("version-one"))
        with self.Session.begin() as db:
            kb = db.get(KnowledgeBase, self.knowledge_base.id)
            kb.status = "inactive"

        self.assertFalse(self.catalog.published_versions(tenant_id="tenant-a"))

    def test_failed_version_retry_gets_new_identity_and_refreshes_source_object(self):
        failed = self.reserve("version-one")
        self.catalog.fail(
            job_id=failed.job.id,
            publication_fence=failed.publication_fence,
            error_code="DOCUMENT_PARSE_FAILED",
        )
        source = stored_upload(
            self.upload_dir, b"x" * 99, media_type="application/octet-stream"
        )
        requeued = self.catalog.reserve_upload(
            tenant_id="tenant-a",
            knowledge_base_id=self.knowledge_base.id,
            owner_id=1,
            upload=source,
            index_version="catalog-v1",
            vector_collection="documents_v2_recreated",
        )
        self.assertTrue(requeued.created)
        self.assertNotEqual(failed.version.id, requeued.version.id)
        self.assertNotEqual(failed.job.id, requeued.job.id)
        self.assertEqual(source.object_key, requeued.version.source_object_key)
        self.assertEqual("application/octet-stream", requeued.version.media_type)
        self.assertEqual(99, requeued.version.size_bytes)
        self.assertEqual("documents_v2_recreated", requeued.version.vector_collection)
        with self.Session() as db:
            immutable_failed = db.get(DocumentVersion, failed.version.id)
            self.assertEqual(DocumentVersionStatus.FAILED, immutable_failed.status)
            self.assertEqual(2, db.query(DocumentVersion).count())
            self.assertEqual(2, db.query(IndexJob).count())

    def test_failed_candidate_does_not_change_published_current(self):
        first = self.reserve("version-one")
        self.publish(first)
        candidate = self.reserve("version-two")

        while_building = self.catalog.list_documents(
            tenant_id="tenant-a",
            knowledge_base_id=self.knowledge_base.id,
        )[0]
        self.assertEqual(first.version.id, while_building.current_version.id)

        self.catalog.fail(
            job_id=candidate.job.id,
            publication_fence=candidate.publication_fence,
            error_code="EMBEDDING_UNAVAILABLE",
            error_detail_redacted="provider unavailable",
        )
        current = self.catalog.list_documents(
            tenant_id="tenant-a",
            knowledge_base_id=self.knowledge_base.id,
        )[0]
        self.assertEqual(first.version.id, current.current_version.id)
        self.assertIsNone(current.pending_version)
        with self.Session() as db:
            failed = db.get(DocumentVersion, candidate.version.id)
            self.assertEqual(DocumentVersionStatus.FAILED, failed.status)

        first_claim = self.claim_cleanup(candidate.version.id)
        failed_cleanup = self.catalog.schedule_cleanup_retry(
            **first_claim, error_code="VECTOR_DELETE_FAILED", retry_delay_seconds=0
        )
        self.assertEqual("VECTOR_DELETE_FAILED", failed_cleanup.error_code)
        self.catalog.complete_cleanup_job(**self.claim_cleanup(candidate.version.id))
        job = self.catalog.get_job(job_id=candidate.job.id, tenant_id="tenant-a")
        self.assertEqual("EMBEDDING_UNAVAILABLE", job.error_code)
        self.assertEqual(candidate.job.current_step, job.current_step)
        self.assertIsNone(job.document_version_id)
        self.assertEqual(IndexJobStatus.FAILED, job.status)
        self.assertEqual(job, self.catalog.list_jobs(tenant_id="tenant-a")[0])
        with self.assertRaises(AppError) as hidden:
            self.catalog.get_job(job_id=job.id, tenant_id="another-tenant")
        self.assertEqual(ErrorCode.NOT_FOUND, hidden.exception.code)
        with self.Session() as db:
            self.assertIsNone(db.get(DocumentVersion, candidate.version.id))
            self.assertEqual(0, db.query(DocumentCleanupJob).count())
            self.assertEqual(1, db.query(DocumentVersion).count())
            self.assertIsNotNone(db.get(DocumentVersion, first.version.id))
        self.reserve("version-three")
        with self.Session() as db:
            self.assertIsNone(db.get(IndexJob, candidate.job.id))
        with self.assertRaises(AppError):
            self.catalog.schedule_cleanup_retry(
                **first_claim,
                error_code="LATE_CACHE_DELETE_FAILURE",
                retry_delay_seconds=0,
            )

    def test_publish_uses_fence_and_marks_previous_version_for_cleanup(self):
        first = self.reserve("version-one")
        self.publish(first)
        second = self.reserve("version-two")
        result = self.publish(second)

        self.assertTrue(result.published)
        self.assertEqual(second.version.id, result.document.current_version.id)
        self.assertIsNone(result.document.pending_version)
        with self.Session() as db:
            self.assertEqual(
                DocumentVersionStatus.SUPERSEDED,
                db.get(DocumentVersion, first.version.id).status,
            )
        self.catalog.complete_cleanup_job(**self.claim_cleanup(first.version.id))
        job = self.catalog.get_job(job_id=second.job.id, tenant_id="tenant-a")
        self.assertIsNone(job.expected_current_version_id)
        self.assertEqual("publish", job.current_step)
        self.assertEqual([job], self.catalog.list_jobs(tenant_id="tenant-a"))

        repeated = self.catalog.publish(
            job_id=second.job.id,
            publication_fence=second.publication_fence,
            expected_current_version_id=second.expected_current_version_id,
        )
        self.assertFalse(repeated.published)

    def test_stale_candidate_cannot_record_or_publish_after_new_reservation(self):
        current = self.reserve("version-one")
        self.publish(current)
        stale = self.reserve("version-two")
        self.stage(stale)
        latest = self.reserve("version-three")

        with self.assertRaises(AppError) as raised:
            self.catalog.publish(
                job_id=stale.job.id,
                publication_fence=stale.publication_fence,
                expected_current_version_id=stale.expected_current_version_id,
            )
        self.assertEqual(ErrorCode.CONFLICT, raised.exception.code)
        visible = self.catalog.list_documents(
            tenant_id="tenant-a",
            knowledge_base_id=self.knowledge_base.id,
        )[0]
        self.assertEqual(current.version.id, visible.current_version.id)
        self.assertEqual(latest.version.id, visible.pending_version.id)

    def test_stale_failure_cannot_rewrite_cancelled_job_terminal_state(self):
        stale = self.reserve("version-one")
        latest = self.reserve("version-two")

        with self.assertRaises(AppError) as raised:
            self.catalog.fail(
                job_id=stale.job.id,
                publication_fence=stale.publication_fence,
                error_code="VECTOR_STORE_UNAVAILABLE",
            )

        self.assertEqual(ErrorCode.CONFLICT, raised.exception.code)
        with self.Session() as db:
            stale_job = db.get(IndexJob, stale.job.id)
            stale_version = db.get(DocumentVersion, stale.version.id)
            document = db.query(Document).one()
            self.assertEqual(IndexJobStatus.CANCELLED, stale_job.status)
            self.assertEqual(DocumentVersionStatus.SUPERSEDED, stale_version.status)
            self.assertEqual(latest.version.id, document.pending_version_id)

    def test_manifest_is_exact_and_rejects_duplicate_or_mismatched_counts(self):
        reservation = self.reserve("version-one")
        duplicate = ManifestEntry(
            chunk_id="duplicate",
            store_kind="vector",
        )
        with self.assertRaises(AppError):
            self.catalog.record_manifest(
                job_id=reservation.job.id,
                publication_fence=reservation.publication_fence,
                entries=[duplicate, duplicate],
            )
        with self.assertRaises(AppError):
            self.catalog.record_manifest(
                job_id=reservation.job.id,
                publication_fence=reservation.publication_fence,
                entries=[duplicate],
                vector_chunk_count=2,
                parent_chunk_count=0,
            )

    def test_lease_and_progress_each_read_the_current_job_once(self):
        reservation = self.reserve("version-one")
        execution = self.claim(reservation)
        args = dict(job_id=reservation.job.id, execution=execution)
        queries = []

        @event.listens_for(self.engine, "before_cursor_execute")
        def count_selects(connection, cursor, sql, params, context, many):
            if sql.lstrip().upper().startswith("SELECT"):
                queries.append(sql)

        with self.catalog.index_write(**args):
            self.assertEqual(1, len(queries))
        self.catalog.record_progress(
            **args,
            publication_fence=reservation.publication_fence,
            current_step="vector_store",
            progress=60,
            step_state_patch={"encoded_chunks": 8, "processed_chunks": 0},
        )
        self.assertEqual(2, len(queries))
        self.assertFalse(any("knowledge_bases" in sql for sql in queries))

        self.reserve("replacement")
        with self.assertRaises(AppError) as lost:
            with self.catalog.index_write(**args):
                self.fail("a superseded worker cannot start a write")
        self.assertEqual(ErrorCode.CONFLICT, lost.exception.code)

    def test_durable_progress_and_job_queries_are_fencing_aware(self):
        reservation = self.reserve("version-one")
        execution = self.claim(reservation)
        running = self.catalog.record_progress(
            execution=execution,
            job_id=reservation.job.id,
            publication_fence=reservation.publication_fence,
            current_step="parse",
            progress=20,
            step_state_patch={"page": 2},
        )
        self.assertEqual(IndexJobStatus.RUNNING, running.status)
        self.assertEqual(1, running.attempts)
        self.assertEqual(2, running.step_state["page"])
        self.assertEqual(running.id, self.catalog.get_job(job_id=running.id).id)
        self.assertEqual(running.id, self.catalog.load_build(job_id=running.id).job.id)
        self.assertEqual(
            [running.id],
            [job.id for job in self.catalog.list_jobs(tenant_id="tenant-a")],
        )
        with self.assertRaises(AppError) as raised:
            self.catalog.record_progress(
                job_id=running.id,
                execution=execution,
                current_step="parse",
                publication_fence=reservation.publication_fence + 1,
                progress=30,
            )
        self.assertEqual(ErrorCode.CONFLICT, raised.exception.code)

    def test_cancelled_and_dead_letter_jobs_clear_pending_and_cannot_publish(self):
        current = self.reserve("version-one")
        self.publish(current)
        cancelled = self.reserve("version-two")
        dead_letter = self.reserve("version-three", max_attempts=1)
        visible = self.catalog.list_documents(tenant_id="tenant-a")[0]
        self.assertEqual(current.version.id, visible.current_version.id)
        self.assertEqual(dead_letter.version.id, visible.pending_version.id)
        with self.assertRaises(AppError):
            self.stage(cancelled)

        self.catalog.complete_cleanup_job(**self.claim_cleanup(cancelled.version.id))
        self.catalog.schedule_index_retry(
            job_id=dead_letter.job.id,
            execution=self.claim(dead_letter),
            retry_delay_seconds=1,
            error_code="EMBEDDING_TIMEOUT",
        )
        self.catalog.complete_cleanup_job(**self.claim_cleanup(dead_letter.version.id))
        receipt = self.catalog.get_job(job_id=dead_letter.job.id, tenant_id="tenant-a")
        self.assertEqual(IndexJobStatus.DEAD_LETTER, receipt.status)
        self.assertEqual("EMBEDDING_TIMEOUT", receipt.error_code)
        self.assertIsNone(receipt.document_version_id)
        self.assertIsNone(receipt.expected_current_version_id)
        self.assertEqual(1, receipt.attempts)
        visible = self.catalog.list_documents(
            tenant_id="tenant-a",
            knowledge_base_id=self.knowledge_base.id,
        )[0]
        self.assertEqual(current.version.id, visible.current_version.id)
        self.assertIsNone(visible.pending_version)
        with self.assertRaises(AppError):
            self.catalog.publish(
                job_id=dead_letter.job.id,
                publication_fence=dead_letter.publication_fence,
                expected_current_version_id=dead_letter.expected_current_version_id,
            )
        with self.Session() as db:
            self.assertEqual(
                [current.version.id], [v.id for v in db.query(DocumentVersion)]
            )
            self.assertEqual(0, db.query(DocumentCleanupJob).count())

    def test_retire_is_atomic_logical_delete_and_idempotent(self):
        current = self.reserve("version-one")
        self.publish(current)
        pending = self.reserve("version-two")

        retired = self.catalog.retire(
            tenant_id="tenant-a",
            knowledge_base_id=self.knowledge_base.id,
            canonical_name="guide.pdf",
        )
        self.assertEqual(
            {current.version.id, pending.version.id}, set(retired.cleanup_version_ids)
        )
        self.assertEqual(
            [],
            self.catalog.list_documents(
                tenant_id="tenant-a",
                knowledge_base_id=self.knowledge_base.id,
            ),
        )
        included = self.catalog.list_documents(
            tenant_id="tenant-a",
            knowledge_base_id=self.knowledge_base.id,
            include_deleted=True,
        )
        self.assertEqual("deleted", included[0].status)
        with self.Session() as db:
            pending_job = db.get(IndexJob, pending.job.id)
            self.assertEqual(IndexJobStatus.CANCELLED, pending_job.status)
            document = db.query(Document).one()
            self.assertIsNone(document.current_version_id)
            self.assertIsNone(document.pending_version_id)

        repeated = self.catalog.retire(
            tenant_id="tenant-a",
            knowledge_base_id=self.knowledge_base.id,
            canonical_name="guide.pdf",
        )
        self.assertNotEqual(retired.retirement_job_id, repeated.retirement_job_id)
        self.assertEqual(retired.cleanup_version_ids, repeated.cleanup_version_ids)

    def test_retire_unknown_or_ambiguous_name_leaves_files_untouched(self):
        with self.assertRaises(AppError) as missing:
            self.catalog.retire(tenant_id="tenant-a", canonical_name="missing.pdf")
        self.assertEqual(ErrorCode.NOT_FOUND, missing.exception.code)
        self.reserve("guide A")
        self.knowledge_base = self.catalog.ensure_knowledge_base(
            tenant_id="tenant-a", owner_id=1, name="second", knowledge_base_id="kb-two"
        )
        self.reserve("guide B")
        with self.assertRaises(AppError) as ambiguous:
            self.catalog.retire(tenant_id="tenant-a", canonical_name="guide.pdf")
        self.assertEqual(ErrorCode.CONFLICT, ambiguous.exception.code)
        self.assertEqual(2, len(self.catalog.list_documents(tenant_id="tenant-a")))
        self.assertEqual([], self.catalog.list_retirement_jobs(tenant_id="tenant-a"))

    def test_repeated_retire_preserves_cleanup_retry_backoff(self):
        current = self.reserve("version-one")
        self.publish(current)
        self.catalog.retire(
            tenant_id="tenant-a",
            knowledge_base_id=self.knowledge_base.id,
            canonical_name="guide.pdf",
        )
        with self.Session.begin() as db:
            cleanup_job = (
                db.query(DocumentCleanupJob)
                .filter(DocumentCleanupJob.document_version_id == current.version.id)
                .one()
            )
            retry_at = cleanup_job.next_retry_at + timedelta(minutes=5)
            cleanup_job.status = CleanupJobStatus.RETRY_WAIT
            cleanup_job.next_retry_at = retry_at

        self.catalog.retire(
            tenant_id="tenant-a",
            knowledge_base_id=self.knowledge_base.id,
            canonical_name="guide.pdf",
        )

        with self.Session() as db:
            cleanup_job = (
                db.query(DocumentCleanupJob)
                .filter(DocumentCleanupJob.document_version_id == current.version.id)
                .one()
            )
            self.assertEqual(CleanupJobStatus.RETRY_WAIT, cleanup_job.status)
            self.assertEqual(retry_at, cleanup_job.next_retry_at)

    def test_retired_cleanup_snapshot_cannot_alias_same_content_reupload(self):
        first = self.reserve("version-one")
        self.publish(first)
        retired = self.catalog.retire(
            tenant_id="tenant-a",
            knowledge_base_id=self.knowledge_base.id,
            canonical_name="guide.pdf",
        )
        stale_cleanup_id = retired.cleanup_version_ids[0]

        replacement = self.reserve("version-one")
        self.assertNotEqual(stale_cleanup_id, replacement.version.id)
        self.publish(replacement)
        published = self.catalog.published_versions(tenant_id="tenant-a")

        self.catalog.schedule_cleanup_retry(
            **self.claim_cleanup(stale_cleanup_id),
            error_code="VECTOR_DELETE_FAILED",
            retry_delay_seconds=0,
        )
        with self.Session() as db:
            self.assertEqual(4, db.query(IndexManifest).count())

        self.catalog.complete_cleanup_job(**self.claim_cleanup(stale_cleanup_id))
        self.assertEqual(
            published,
            self.catalog.published_versions(tenant_id="tenant-a"),
        )
        current = self.catalog.list_documents(
            tenant_id="tenant-a",
            knowledge_base_id=self.knowledge_base.id,
        )[0]
        self.assertEqual(replacement.version.id, current.current_version.id)
        with self.Session() as db:
            old = db.get(DocumentVersion, stale_cleanup_id)
            new = db.get(DocumentVersion, replacement.version.id)
            self.assertIsNone(old)
            self.assertIsNone(db.get(IndexJob, first.job.id))
            self.assertEqual(DocumentVersionStatus.READY, new.status)
            self.assertEqual(
                [new.id, new.id],
                [entry.document_version_id for entry in db.query(IndexManifest)],
            )

    def test_retirement_counts_only_confirmed_deletions_without_historical_versions(
        self,
    ):
        current = self.reserve("published")
        self.publish(current)
        pending = self.reserve("pending")
        for _ in range(2):
            self.catalog.retire(
                tenant_id="tenant-a",
                knowledge_base_id=self.knowledge_base.id,
                canonical_name="guide.pdf",
            )
        ids = {current.version.id, pending.version.id}
        for done in (1, 2):
            build = self.catalog.claim_cleanup_job(
                worker_id="cleaner", lease_seconds=30
            )
            ids.remove(build.version.id)
            self.catalog.complete_cleanup_job(
                job_id=build.job.id,
                execution=CleanupJobExecution("cleaner", build.job.execution_fence),
            )
            operations = self.catalog.list_retirement_jobs(tenant_id="tenant-a")
            self.assertEqual(2, len(operations))
            for operation in operations:
                self.assertEqual(done, operation.cleanup_completed)
                self.assertEqual(ids, set(operation.cleanup_version_ids))
                self.assertEqual(
                    ids, {job.document_version_id for job in operation.cleanup_jobs}
                )
        with self.Session() as db:
            for table in (DocumentVersion, IndexJob, DocumentCleanupJob, IndexManifest):
                self.assertEqual(0, db.query(table).count(), table.__tablename__)

    def test_document_list_loads_both_versions_without_job_or_catalog_queries(self):
        first = self.reserve("old")
        self.publish(first)
        pending = self.reserve("new")
        self.reserve("other", name="other.pdf")
        queries = []

        @event.listens_for(self.engine, "before_cursor_execute")
        def capture(connection, cursor, sql, params, context, many):
            queries.append(sql.lower())

        docs = self.catalog.list_documents(tenant_id="tenant-a")
        guide = next(row for row in docs if row.canonical_name == "guide.pdf")
        self.assertEqual(first.version.id, guide.current_version.id)
        self.assertEqual(pending.version.id, guide.pending_version.id)
        self.assertEqual(1, len(queries))
        self.assertNotIn("index_jobs", queries[0])
        self.assertNotIn("knowledge_bases", queries[0])

    def test_delete_progress_loads_all_outstanding_cleanups_in_two_queries(self):
        for i in range(4):
            name = f"manual-{i}.pdf"
            self.publish(self.reserve(name, name=name))
            self.catalog.retire(
                tenant_id="tenant-a",
                knowledge_base_id=self.knowledge_base.id,
                canonical_name=name,
            )

        queries = []

        @event.listens_for(self.engine, "before_cursor_execute")
        def count_selects(connection, cursor, sql, params, context, many):
            if sql.lstrip().upper().startswith("SELECT"):
                queries.append(sql)

        operations = self.catalog.list_retirement_jobs(tenant_id="tenant-a")
        self.assertEqual(4, len(operations))
        for operation in operations:
            self.assertEqual(1, len(operation.cleanup_jobs))
            self.assertEqual(
                operation.cleanup_version_ids,
                (operation.cleanup_jobs[0].document_version_id,),
            )
        self.assertEqual(2, len(queries))

    def test_retrieval_reads_only_published_versions_in_one_statement(self):
        current = self.reserve("manual", name="first.pdf")
        self.publish(current)
        self.reserve("pending", name="first.pdf")
        another = self.reserve("guide", name="second.pdf", collection="archive")
        self.publish(another)
        retired = self.reserve("old", name="third.pdf")
        self.publish(retired)
        self.catalog.retire(
            tenant_id="tenant-a",
            knowledge_base_id=self.knowledge_base.id,
            canonical_name="third.pdf",
        )
        queries = []

        @event.listens_for(self.engine, "before_cursor_execute")
        def observe(connection, cursor, sql, params, context, many):
            if sql.lstrip().upper().startswith("SELECT"):
                queries.append(sql.lower())

        versions = self.catalog.published_versions(
            tenant_id="tenant-a", knowledge_base_id=self.knowledge_base.id
        )
        self.assertCountEqual(
            [("documents_v2", current.version.id), ("archive", another.version.id)],
            versions,
        )
        self.assertEqual(1, len(queries))
        self.catalog.check_readiness(tenant_id="tenant-a")
        self.assertEqual(2, len(queries))
        for query in queries:
            self.assertNotIn("index_manifests", query)
            self.assertNotIn("index_jobs", query)
            self.assertNotIn("for share", query)
        self.assertFalse(self.catalog.published_versions(tenant_id="tenant-b"))
        self.assertFalse(
            self.catalog.published_versions(
                tenant_id="tenant-a", knowledge_base_id="other"
            )
        )

    def test_unpublished_and_failed_candidates_do_not_change_retrieval(self):
        empty = self.catalog.published_versions(tenant_id="tenant-a")
        self.assertFalse(empty)
        reservation = self.reserve("version-one")
        self.assertEqual(
            empty,
            self.catalog.published_versions(tenant_id="tenant-a"),
        )
        execution = self.claim(reservation)
        self.catalog.record_progress(
            job_id=reservation.job.id,
            execution=execution,
            publication_fence=reservation.publication_fence,
            current_step="parse",
            progress=20,
        )
        self.assertEqual(
            empty,
            self.catalog.published_versions(tenant_id="tenant-a"),
        )
        self.publish(reservation, execution)
        published_a = self.catalog.published_versions(tenant_id="tenant-a")
        published_b = self.catalog.published_versions(tenant_id="tenant-a")
        self.assertNotEqual(empty, published_a)
        self.assertEqual(published_a, published_b)

        failed_candidate = self.reserve("version-two")
        execution = self.claim(failed_candidate)
        self.catalog.record_progress(
            job_id=failed_candidate.job.id,
            execution=execution,
            publication_fence=failed_candidate.publication_fence,
            current_step="vector_store",
            progress=50,
        )
        self.assertEqual(
            published_a,
            self.catalog.published_versions(tenant_id="tenant-a"),
        )
        self.catalog.fail(
            job_id=failed_candidate.job.id,
            execution=execution,
            publication_fence=failed_candidate.publication_fence,
            error_code="VECTOR_STORE_UNAVAILABLE",
        )
        self.assertEqual(
            published_a,
            self.catalog.published_versions(tenant_id="tenant-a"),
        )
        self.catalog.complete_cleanup_job(
            **self.claim_cleanup(failed_candidate.version.id)
        )
        self.assertEqual(
            published_a, self.catalog.published_versions(tenant_id="tenant-a")
        )


if __name__ == "__main__":
    unittest.main()
