"""在独立空库上验证可重复初始化、表约束和真实业务读写。"""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from tests.support import stored_upload
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from backend.db.models import Base, DocumentVersion, RunEvent, User
from backend.documents.catalog import DocumentCatalog, IndexJobExecution
from backend.events.journal import RunEventJournal
from backend.infra.database import alembic_config, schema_revisions
from backend.rag.checkpoint_runner import HitlCheckpointRepository
from backend.runs.repository import RunRepository
from backend.runs.service import RunService
from backend.threads.repository import ThreadRepository


def test_fresh_baseline(tmp_path):
    _exercise_baseline(f"sqlite:///{tmp_path / 'new.db'}", tmp_path)


def test_postgres_fresh_baseline(tmp_path):
    url = os.getenv("MIGRATIONS_POSTGRES_TEST_URL")
    if not url:
        pytest.skip("MIGRATIONS_POSTGRES_TEST_URL is not configured")
    schema = f"migration_{uuid4().hex}"
    engine = sa.create_engine(url)
    with engine.begin() as db:
        db.execute(CreateSchema(schema))
    try:
        isolated = engine.url.update_query_dict({"options": f"-csearch_path={schema}"})
        _exercise_baseline(isolated.render_as_string(hide_password=False), tmp_path)
    finally:
        with engine.begin() as db:
            db.execute(DropSchema(schema, cascade=True))
        engine.dispose()


def _exercise_baseline(url, tmp_path):
    config = alembic_config(url)
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_bases() == ["0001_initial"]
    command.upgrade(config, "head")
    engine = sa.create_engine(url)
    try:
        with engine.connect() as db:
            assert schema_revisions(db) == (scripts.get_current_head(),) * 2
            inspector = sa.inspect(db)
            assert "index_manifests" not in inspector.get_table_names()
            assert "catalog_revision" not in {
                c["name"] for c in inspector.get_columns("knowledge_bases")
            }
            assert set(inspector.get_table_names()) == set(Base.metadata.tables) | {
                "alembic_version"
            }
            assert not compare_metadata(MigrationContext.configure(db), Base.metadata)
            # Alembic 不比较 CHECK 的内容，单独核对业务约束和两个循环外键。
            for table in Base.metadata.tables.values():
                checks = {
                    c["name"] for c in inspector.get_check_constraints(table.name)
                }
                assert checks == {
                    c.name
                    for c in table.constraints
                    if isinstance(c, sa.CheckConstraint)
                }
            assert {"fk_documents_current_version", "fk_documents_pending_version"} <= {
                fk["name"] for fk in inspector.get_foreign_keys("documents")
            }
            indexes = {i["name"] for i in inspector.get_indexes("run_events")}
            assert "ix_run_events_pending" in indexes
            attempts = next(
                c
                for c in inspector.get_columns("run_events")
                if c["name"] == "publish_attempts"
            )
            assert not attempts["nullable"]
            assert not {
                "interrupt_id",
                "next_nodes_json",
                "resume_payload_json",
                "user_id",
                "thread_ref_id",
            } & {c["name"] for c in inspector.get_columns("run_checkpoints")}
            assert "content_json" not in {
                c["name"] for c in inspector.get_columns("messages")
            }
            assert "file_path" not in {
                c["name"] for c in inspector.get_columns("parent_chunks")
            }
            assert "version_counter" not in {
                c["name"] for c in inspector.get_columns("documents")
            }
            assert not {
                "embedding_model",
                "parser_version",
                "chunker_version",
                "version_number",
                "index_cleaned_at",
                "cleanup_after",
                "cleanup_error_code",
                "error_code",
                "error_detail_redacted",
            } & {c["name"] for c in inspector.get_columns("document_versions")}
            assert "uq_index_job_document_version" in {
                c["name"] for c in inspector.get_unique_constraints("index_jobs")
            }
            for table, field in (
                ("index_jobs", "execution_fence"),
                ("document_cleanup_jobs", "execution_fence"),
                ("document_retirement_jobs", "publication_fence"),
            ):
                column = next(
                    c for c in inspector.get_columns(table) if c["name"] == field
                )
                assert isinstance(column["type"], sa.BigInteger)
        sessions = sessionmaker(bind=engine, expire_on_commit=False)
        with sessions.begin() as db:
            db.add(User(username="alice", password_hash="hash"))
        with pytest.raises(sa.exc.IntegrityError), sessions.begin() as db:
            db.add(User(username="alice", password_hash="duplicate"))
        if engine.dialect.name == "postgresql":
            _check_index_write_lock(sessions, tmp_path)
        _check_pause_and_replay(sessions, config)
        command.downgrade(config, "base")
        assert set(sa.inspect(engine).get_table_names()) <= {"alembic_version"}
        command.upgrade(config, "head")
        command.check(config)
    finally:
        engine.dispose()


def _check_index_write_lock(sessions, tmp_path):
    """清理进程用 SKIP LOCKED 领取任务。实际写入结束前不能锁定同一份文件。"""
    catalog = DocumentCatalog(sessions)
    with sessions() as db:
        owner = db.scalar(sa.select(User.id).where(User.username == "alice"))
    kb = catalog.ensure_knowledge_base(tenant_id="test", name="docs", owner_id=owner)
    # 两个并发上传在同一文档锁内比较正文，只能创建一份待处理任务。
    start = Barrier(2)

    def submit():
        source = stored_upload(tmp_path, b"1")
        start.wait(timeout=5)
        return catalog.reserve_upload(
            tenant_id="test",
            knowledge_base_id=kb.id,
            owner_id=owner,
            upload=source,
            index_version="catalog-v1",
            vector_collection="docs",
        )

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(submit) for _ in range(2)]
        upload, duplicate = [future.result(timeout=10) for future in futures]
    assert upload.created != duplicate.created
    assert upload.version.id == duplicate.version.id
    assert upload.job.id == duplicate.job.id

    build = catalog.claim_index_job(worker_id="builder", lease_seconds=30)
    execution = IndexJobExecution("builder", build.job.execution_fence)
    claim = (
        sa.select(DocumentVersion.id)
        .where(DocumentVersion.id == upload.version.id)
        .with_for_update(skip_locked=True)
    )
    with sessions() as cleaner:
        with catalog.index_write(job_id=upload.job.id, execution=execution):
            assert cleaner.scalar(claim) is None
        assert cleaner.scalar(claim) == upload.version.id


def _check_pause_and_replay(sessions, config):
    threads = ThreadRepository(sessions)
    service = RunService(RunRepository(sessions))
    journal = RunEventJournal(sessions)
    checkpoints = HitlCheckpointRepository(sessions)
    threads.create_thread(username="alice", thread_id="t")
    reservation = service.create_run(
        username="alice", thread_id="t", message="编号？", idempotency_key="new"
    )
    run = service.claim_run(run_id=reservation.run.id, worker_id="first")
    pause = checkpoints.record_pause(
        run_id=run.id,
        worker_id="first",
        fencing_token=run.fencing_token,
        state={
            "tenant_id": "default",
            "original_question": "编号？",
            "hitl_answers": [],
            "hitl_prompt": "哪个项目？",
            "hitl_options": ["甲", "乙"],
            "route": "scope_select",
            "retrieval_status": "needs_scope_selection",
        },
    )
    resume = dict(
        username="alice",
        run_id=run.id,
        hitl_token=pause.hitl_token,
        answer="甲",
        idempotency_key="resume",
        preflight=lambda _: None,
    )
    checkpoints.consume_resume(**resume, worker_id=None)
    # 启动时重复应用 head 仍能领取已接受的恢复请求。
    command.upgrade(config, "head")
    pending = checkpoints.list_pending_resumes()
    assert [(p.run_id, p.answer) for p in pending] == [(run.id, "甲")]
    accepted = checkpoints.consume_resume(**resume, worker_id="next")
    service.complete_run(
        run_id=run.id, content="编号为 42", fencing_token=accepted.fencing_token
    )
    backlog = journal.pending(limit=30)
    assert backlog
    journal.mark_outbox_failure(backlog[0].outbox_id)
    with sessions() as db:
        assert db.get(RunEvent, backlog[0].outbox_id).publish_attempts == 1
    journal.mark_outbox_published(*(row.outbox_id for row in backlog))
    assert not journal.pending(limit=30)
    events = journal.read_after(username="alice", run_id=run.id)
    assert [r.event for r in backlog] == events
    assert (
        next(e.data["content"] for e in events if e.type == "message.completed")
        == "编号为 42"
    )


def test_unrelated_revision_is_not_stamped_or_replaced(tmp_path):
    url = f"sqlite:///{tmp_path / 'previous.db'}"
    engine = sa.create_engine(url)
    with engine.begin() as db:
        db.execute(
            sa.text(
                "CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)"
            )
        )
        db.execute(sa.text("INSERT INTO alembic_version VALUES ('unrelated_revision')"))
    with pytest.raises(CommandError, match="unrelated_revision"):
        command.upgrade(alembic_config(url), "head")
    with engine.connect() as db:
        assert schema_revisions(db)[0] == "unrelated_revision"
        assert sa.inspect(db).get_table_names() == ["alembic_version"]
    engine.dispose()
