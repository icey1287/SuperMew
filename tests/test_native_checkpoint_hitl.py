import asyncio
import json
import sys
import unittest
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.runs.request_context import RunRequestContext
from backend.core.errors import AppError, ErrorCode
from backend.db.models import Base, Message, Run, RunCheckpoint, RunEvent, User
from backend.rag.checkpoint_runner import (
    CheckpointedRagRunner,
    HitlCheckpointRepository,
    assert_checkpoint_tenant,
)
from backend.agent.factory import runtime_factory
from backend.threads.repository import ThreadRepository
from backend.runs.repository import RunRepository
from backend.runs.resume import RunResumeCoordinator
from backend.runs.service import RunService
from backend.runs.state import RunStatus
from tests.support import TEST_MODEL_SNAPSHOT, static_model_control
from test_rag_short_circuit import FakeStructuredModel, _doc, _meta, load_pipeline


def resume_runner(runner, *, context, **kwargs):
    consumed = runner.checkpoints.consume_resume(**kwargs)
    return asyncio.run(
        runner.resume_consumed(
            run_id=kwargs["run_id"],
            consumed=consumed,
            context=context,
            worker_id=kwargs["worker_id"],
            on_progress=AsyncMock(),
        )
    )


class NativeCheckpointGraphTests(unittest.TestCase):
    QUESTION = (
        "请基于当前知识库中关于角色设定的完整说明，确认文档里提到的那个角色"
        "在最新版本中的具体属性类型，并只返回对应属性名称"
    )

    @staticmethod
    def _pipeline(*, clarify_rounds: int, rewrite: bool = False):
        calls = {"complexity": 0, "retrieve": [], "grade": 0}

        def retrieve(query, top_k=5):
            calls["retrieve"].append(query)
            return {"docs": [_doc(f"evidence for {query}")], "meta": _meta(1)}

        def complexity(schema, prompt):
            calls["complexity"] += 1
            return {"complexity": "simple", "reason": "native-checkpoint-test"}

        def grade(schema, prompt):
            calls["grade"] += 1
            if calls["grade"] <= clarify_rounds:
                return {
                    "relevance": "strong",
                    "answerability": "partial",
                    "ambiguity": "missing_slot",
                    "route": "clarify",
                    "confidence": 0.7,
                    "missing_slots": ["角色名"],
                    "hitl_prompt": "请补充角色名",
                    "hitl_options": ["丹瑾", "丹恒"],
                }
            if rewrite and calls["grade"] == clarify_rounds + 1:
                return {
                    "relevance": "weak",
                    "answerability": "partial",
                    "route": "rewrite",
                }
            return {
                "relevance": "strong",
                "answerability": "sufficient",
                "ambiguity": "none",
                "route": "answer",
                "confidence": 0.95,
            }

        pipeline = load_pipeline(retrieve_documents=retrieve)
        pipeline.model_registry.fast = lambda *_: FakeStructuredModel(complexity)
        pipeline.model_registry.grader = lambda *_: FakeStructuredModel(grade)
        return pipeline, calls

    def test_rag_state_is_json_serializable_and_contains_no_request_object(self):
        pipeline, _ = self._pipeline(clarify_rounds=0)
        state = pipeline._initial_state(
            "丹瑾是什么属性？",
            tenant_id="tenant-a",
        )

        serialized = json.dumps(state, ensure_ascii=False)

        self.assertNotIn("runtime_context_id", serialized)
        self.assertNotIn("request_context", state)
        self.assertFalse(
            any(isinstance(value, RunRequestContext) for value in state.values())
        )

    def test_durable_resume_rejects_a_different_or_missing_tenant_context(self):
        context_a = RunRequestContext.create(
            user_id="alice",
            thread_id="thread-1",
            tenant_id="tenant-a",
        )
        context_b = RunRequestContext.create(
            user_id="alice",
            thread_id="thread-1",
            tenant_id="tenant-b",
        )
        tenantless = RunRequestContext.create(
            user_id="alice",
            thread_id="thread-1",
        )
        try:
            self.assertEqual(
                "tenant-a",
                assert_checkpoint_tenant({"tenant_id": "tenant-a"}, context_a),
            )
            with self.assertRaises(AppError) as mismatched:
                assert_checkpoint_tenant({"tenant_id": "tenant-a"}, context_b)
            with self.assertRaises(AppError) as missing_context:
                assert_checkpoint_tenant({"tenant_id": "tenant-a"}, tenantless)
            with self.assertRaises(AppError) as missing_checkpoint:
                assert_checkpoint_tenant({}, context_a)
        finally:
            context_a.close()
            context_b.close()
            tenantless.close()

        self.assertEqual(ErrorCode.RUN_STATE_CONFLICT, mismatched.exception.code)
        self.assertEqual(ErrorCode.RUN_STATE_CONFLICT, missing_context.exception.code)
        self.assertEqual(
            ErrorCode.RUN_STATE_CONFLICT, missing_checkpoint.exception.code
        )


class NativeCheckpointRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        with self.Session.begin() as db:
            db.add_all(
                [
                    User(username="alice", password_hash="hash", role="user"),
                    User(username="bob", password_hash="hash", role="user"),
                ]
            )
        self.threads = ThreadRepository(self.Session)
        self.run_repository = RunRepository(self.Session)
        self.run_service = RunService(
            self.run_repository,
            model_control=static_model_control,
        )
        self.checkpoints = HitlCheckpointRepository(self.Session)
        self.coordinator = RunResumeCoordinator(
            checkpoints=self.checkpoints,
            run_service=self.run_service,
            access_validator=lambda _state: None,
        )

    def tearDown(self):
        self.engine.dispose()

    def _pause(self, *, thread_id="thread-1", request_key="request-1"):
        self.threads.create_thread(username="alice", thread_id=thread_id)
        reservation = self.run_service.create_run(
            username="alice",
            thread_id=thread_id,
            message="这个角色是什么属性？",
            idempotency_key=request_key,
        )
        claimed = self.run_service.claim_run(
            run_id=reservation.run.id,
            worker_id="worker-1",
        )
        pause = self.checkpoints.record_pause(
            run_id=claimed.id,
            worker_id="worker-1",
            fencing_token=claimed.fencing_token,
            state={
                "original_question": "这个角色是什么属性？",
                "hitl_answers": [],
                "hitl_prompt": "请补充角色名",
                "hitl_options": ["丹瑾", "丹恒"],
                "route": "clarify",
                "retrieval_status": "needs_clarification",
                "tenant_id": "default",
            },
        )
        return claimed, pause

    def test_pause_is_idempotent_and_releases_worker_ownership(self):
        claimed, pause = self._pause()
        repeated = self.checkpoints.record_pause(
            run_id=claimed.id,
            worker_id="worker-1",
            fencing_token=claimed.fencing_token,
            state={"hitl_answers": [], "hitl_prompt": "不应替换已提交的问题"},
        )

        self.assertEqual(pause, repeated)
        self.assertEqual(["丹瑾", "丹恒"], repeated.options)
        self.assertEqual("请补充角色名", repeated.prompt)
        with self.Session() as db:
            run = db.query(Run).filter(Run.id == claimed.id).one()
            message = (
                db.query(Message).filter(Message.id == run.assistant_message_id).one()
            )
            self.assertEqual(RunStatus.WAITING_INPUT, run.status)
            self.assertIsNone(run.owner_worker_id)
            self.assertIsNone(run.lease_expires_at)
            self.assertEqual("waiting_input", message.status)
            self.assertEqual(1, db.query(RunCheckpoint).count())
            self.assertEqual(
                1,
                db.query(RunEvent)
                .filter(RunEvent.event_type == "hitl.required")
                .count(),
            )

    def test_resume_token_is_owned_single_use_and_request_idempotent(self):
        claimed, pause = self._pause()

        with self.assertRaises(AppError) as denied:
            self.coordinator.accept(
                username="bob",
                run_id=claimed.id,
                hitl_token=pause.hitl_token,
                answer="丹瑾",
                idempotency_key="resume-1",
            )
        self.assertEqual(ErrorCode.RUN_NOT_FOUND, denied.exception.code)

        accepted = self.coordinator.accept(
            username="alice",
            run_id=claimed.id,
            hitl_token=pause.hitl_token,
            answer="丹瑾",
            idempotency_key="resume-1",
        )
        replayed = self.coordinator.accept(
            username="alice",
            run_id=claimed.id,
            hitl_token=pause.hitl_token,
            answer="丹瑾",
            idempotency_key="resume-1",
        )

        self.assertTrue(accepted.created)
        self.assertFalse(replayed.created)
        self.assertEqual(RunStatus.PENDING, accepted.run.status)
        self.assertEqual(accepted.run.id, replayed.run.id)
        with self.assertRaises(AppError) as conflict:
            self.coordinator.accept(
                username="alice",
                run_id=claimed.id,
                hitl_token=pause.hitl_token,
                answer="丹恒",
                idempotency_key="resume-2",
            )
        self.assertEqual(ErrorCode.IDEMPOTENCY_CONFLICT, conflict.exception.code)

        with self.Session() as db:
            checkpoint = db.query(RunCheckpoint).one()
            self.assertEqual("丹瑾", checkpoint.resume_answer)
            self.assertIsNotNone(checkpoint.consumed_at)
            self.assertEqual(
                1,
                db.query(RunEvent)
                .filter(RunEvent.event_type == "hitl.resumed")
                .count(),
            )

    def test_resume_excludes_only_the_human_wait_once_and_preserves_spent_time(self):
        claimed, pause = self._pause()
        remaining = timedelta(seconds=23)
        with self.Session.begin() as db:
            paused_at = db.query(RunCheckpoint).one().created_at
            db.get(Run, claimed.id).deadline_at = paused_at + remaining

        answered_at = paused_at + timedelta(minutes=7)
        request = dict(
            username="alice",
            run_id=claimed.id,
            hitl_token=pause.hitl_token,
            answer="Mini",
            idempotency_key="resume-after-restart",
        )
        with patch("backend.rag.checkpoint_runner.utcnow", return_value=answered_at):
            accepted = self.coordinator.accept(**request)
        self.assertEqual(
            (answered_at + remaining).isoformat(), accepted.run.deadline_at
        )

        with patch(
            "backend.rag.checkpoint_runner.utcnow",
            return_value=answered_at + timedelta(seconds=5),
        ):
            retry = self.coordinator.accept(**request)
        self.assertFalse(retry.created)
        self.assertEqual(accepted.run.deadline_at, retry.run.deadline_at)

    def test_resume_does_not_replenish_already_exhausted_execution_budget(self):
        claimed, pause = self._pause()
        with self.Session.begin() as db:
            paused_at = db.query(RunCheckpoint).one().created_at
            db.get(Run, claimed.id).deadline_at = paused_at - timedelta(seconds=1)
        answered_at = paused_at + timedelta(hours=1)
        with patch("backend.rag.checkpoint_runner.utcnow", return_value=answered_at):
            accepted = self.coordinator.accept(
                username="alice",
                run_id=claimed.id,
                hitl_token=pause.hitl_token,
                answer="P2",
                idempotency_key="resume-exhausted",
            )
        self.assertLess(accepted.run.deadline_at, answered_at.isoformat())

    def test_resume_preflight_rejects_before_checkpoint_run_or_event_writes(self):
        claimed, pause = self._pause()
        with self.Session.begin() as db:
            user = db.query(User).filter(User.username == "alice").one()
            user.role = "admin"
            run = db.query(Run).filter(Run.id == claimed.id).one()
            run.skill_name = "knowledge-base"
            run.skill_version = "1.0.0"
            run.skill_content_hash = "a" * 64
            run.skill_activation_source = "explicit_slash"

        observed = []

        def deny(state):
            observed.append(state)
            raise AppError(
                ErrorCode.POLICY_DENIED,
                "恢复权限已撤销",
                status_code=403,
            )

        coordinator = RunResumeCoordinator(
            checkpoints=self.checkpoints,
            run_service=self.run_service,
            access_validator=deny,
        )
        with self.Session() as db:
            event_count = db.query(RunEvent).count()
            fence = db.query(Run).filter(Run.id == claimed.id).one().fencing_token

        with self.assertRaises(AppError) as denied:
            coordinator.accept(
                username="alice",
                run_id=claimed.id,
                hitl_token=pause.hitl_token,
                answer="丹瑾",
                idempotency_key="resume-denied",
            )

        self.assertEqual(ErrorCode.POLICY_DENIED, denied.exception.code)
        self.assertEqual(1, len(observed))
        self.assertEqual("admin", observed[0].role)
        self.assertEqual("knowledge-base", observed[0].skill_name)
        self.assertEqual("a" * 64, observed[0].skill_content_hash)
        with self.Session() as db:
            checkpoint = db.query(RunCheckpoint).one()
            run = db.query(Run).filter(Run.id == claimed.id).one()
            self.assertIsNone(checkpoint.consumed_at)
            self.assertIsNone(checkpoint.resume_idempotency_key)
            self.assertIsNone(checkpoint.resume_answer)
            self.assertEqual(RunStatus.WAITING_INPUT, run.status)
            self.assertIsNone(run.owner_worker_id)
            self.assertIsNone(run.lease_expires_at)
            self.assertEqual(fence, run.fencing_token)
            self.assertEqual(event_count, db.query(RunEvent).count())

    def test_default_resume_validator_uses_managed_runtime_registry(self):
        claimed, pause = self._pause(request_key="managed-registry")
        managed_version = "9.9.9"
        managed_hash = "f" * 64
        with self.Session.begin() as db:
            run = db.query(Run).filter(Run.id == claimed.id).one()
            run.skill_name = "knowledge-base"
            run.skill_version = managed_version
            run.skill_content_hash = managed_hash
            run.skill_activation_source = "explicit_slash"

        validated_states = []

        class ManagedFactory:
            def validate_resume_access(self, state):
                validated_states.append(state)

        managed_factory = ManagedFactory()
        managed_control = SimpleNamespace(
            acquire_factory=lambda: nullcontext(managed_factory)
        )
        coordinator = RunResumeCoordinator(
            checkpoints=self.checkpoints,
            run_service=self.run_service,
        )

        with patch(
            "backend.capabilities.control_service.capability_control_service",
            managed_control,
        ):
            accepted = coordinator.accept(
                username="alice",
                run_id=claimed.id,
                hitl_token=pause.hitl_token,
                answer="丹瑾",
                idempotency_key="managed-registry-resume",
            )

        self.assertTrue(accepted.created)
        self.assertEqual(1, len(validated_states))
        self.assertEqual(
            (
                "knowledge-base",
                managed_version,
                managed_hash,
                "explicit_slash",
            ),
            (
                validated_states[0].skill_name,
                validated_states[0].skill_version,
                validated_states[0].skill_content_hash,
                validated_states[0].skill_activation_source,
            ),
        )
        with self.assertRaises(AppError) as static_mismatch:
            runtime_factory.validate_resume_access(validated_states[0])
        self.assertEqual(
            ErrorCode.RUN_STATE_CONFLICT,
            static_mismatch.exception.code,
        )

    def test_resume_idempotency_key_is_scoped_to_each_run(self):
        first_run, first_pause = self._pause(
            thread_id="thread-1",
            request_key="request-1",
        )
        second_run, second_pause = self._pause(
            thread_id="thread-2",
            request_key="request-2",
        )

        first = self.coordinator.accept(
            username="alice",
            run_id=first_run.id,
            hitl_token=first_pause.hitl_token,
            answer="丹瑾",
            idempotency_key="same-client-key",
        )
        second = self.coordinator.accept(
            username="alice",
            run_id=second_run.id,
            hitl_token=second_pause.hitl_token,
            answer="丹恒",
            idempotency_key="same-client-key",
        )

        self.assertTrue(first.created)
        self.assertTrue(second.created)
        pending = self.checkpoints.list_pending_resumes()
        self.assertEqual(
            {(first_run.id, "丹瑾"), (second_run.id, "丹恒")},
            {(item.run_id, item.answer) for item in pending},
        )

    def test_normal_runner_path_creates_no_durable_checkpoint(self):
        pipeline, calls = NativeCheckpointGraphTests._pipeline(clarify_rounds=0)
        self.threads.create_thread(username="alice", thread_id="thread-no-checkpoint")
        reservation = self.run_service.create_run(
            username="alice",
            thread_id="thread-no-checkpoint",
            message="丹瑾是什么属性？",
            idempotency_key="request-no-checkpoint",
        )
        claimed = self.run_service.claim_run(
            run_id=reservation.run.id,
            worker_id="worker-normal",
        )
        context = RunRequestContext.create(
            user_id="alice",
            thread_id="thread-no-checkpoint",
            tenant_id="default",
            model_snapshot=TEST_MODEL_SNAPSHOT,
        )
        runner = CheckpointedRagRunner(checkpoint_repository=self.checkpoints)
        try:
            with patch.dict(sys.modules, {"backend.rag.pipeline": pipeline}):
                outcome = runner.record_result(
                    run_id=claimed.id,
                    result=pipeline.run_rag_graph("丹瑾是什么属性？", context),
                    worker_id="worker-normal",
                    fencing_token=claimed.fencing_token,
                )
        finally:
            context.close()

        self.assertIsNone(outcome.pause)
        self.assertEqual("answerable", outcome.result["retrieval_status"])
        self.assertEqual(0, calls["complexity"])
        self.assertEqual(1, len(calls["retrieve"]))
        with self.Session() as db:
            self.assertEqual(0, db.query(RunCheckpoint).count())

    def test_runner_rebuild_resumes_from_run_checkpoint_after_process_change(self):
        self._check_resume(rewrite=False)

    def test_replayed_hitl_keeps_targeted_and_rewritten_evidence_distinct(self):
        self._check_resume(rewrite=True)

    def _check_resume(self, *, rewrite):
        pipeline, calls = NativeCheckpointGraphTests._pipeline(
            clarify_rounds=1, rewrite=rewrite
        )
        self.threads.create_thread(username="alice", thread_id="thread-runner")
        reservation = self.run_service.create_run(
            username="alice",
            thread_id="thread-runner",
            message="这个角色是什么属性？",
            idempotency_key="request-runner",
        )
        claimed = self.run_service.claim_run(
            run_id=reservation.run.id,
            worker_id="worker-start",
        )
        context = RunRequestContext.create(
            user_id="alice",
            thread_id="thread-runner",
            tenant_id="default",
            model_snapshot=TEST_MODEL_SNAPSHOT,
        )
        runner1 = CheckpointedRagRunner(
            checkpoint_repository=self.checkpoints,
        )
        runner2 = CheckpointedRagRunner(
            checkpoint_repository=self.checkpoints,
        )
        runner3 = CheckpointedRagRunner(
            checkpoint_repository=self.checkpoints,
        )
        try:
            with patch.dict(sys.modules, {"backend.rag.pipeline": pipeline}):
                paused = runner1.record_result(
                    run_id=claimed.id,
                    result=pipeline.run_rag_graph(
                        NativeCheckpointGraphTests.QUESTION, context
                    ),
                    worker_id="worker-start",
                    fencing_token=claimed.fencing_token,
                )
                with self.Session() as db:
                    durable_state = db.query(RunCheckpoint).one().state_json
                self.assertNotIn("model_snapshot", durable_state)
                self.assertNotIn("docs", durable_state)
                self.assertNotIn("context", durable_state)
                self.assertNotIn("sub_results", durable_state)
                self.assertNotIn(
                    "retrieved_chunks", durable_state.get("rag_trace") or {}
                )
                accepted = self.coordinator.accept(
                    username="alice",
                    run_id=claimed.id,
                    hitl_token=paused.pause.hitl_token,
                    answer="丹瑾",
                    idempotency_key="resume-runner",
                )
                resumed = resume_runner(
                    runner2,
                    username="alice",
                    run_id=claimed.id,
                    hitl_token=paused.pause.hitl_token,
                    answer="丹瑾",
                    idempotency_key="resume-runner",
                    context=context,
                    worker_id="worker-resume",
                    preflight=lambda _state: None,
                )
                replayed = resume_runner(
                    runner3,
                    username="alice",
                    run_id=claimed.id,
                    hitl_token=paused.pause.hitl_token,
                    answer="丹瑾",
                    idempotency_key="resume-runner",
                    context=context,
                    worker_id="worker-resume",
                    preflight=lambda _state: None,
                )
                # 回答流完成前，重启必须能从 checkpoint 取回完整证据。
                self.assertEqual(resumed.result["docs"], replayed.result["docs"])
                trace = resumed.result["rag_trace"]
                if rewrite:
                    self.assertNotEqual(
                        trace["hitl_targeted_retrieved_chunks"],
                        trace["rewrite_retrieved_chunks"],
                    )
                self.assertEqual(trace, replayed.result["rag_trace"])
                with self.Session() as db:
                    state = db.query(RunCheckpoint).one().state_json
                    self.assertNotIn("model_snapshot", state)
                    self.assertEqual(resumed.result["docs"], state["docs"])
                    self.assertEqual(
                        1,
                        json.dumps(state, ensure_ascii=False).count(
                            json.dumps(
                                resumed.result["docs"][0]["text"], ensure_ascii=False
                            )
                        ),
                    )

                final = self.run_service.complete_run(
                    run_id=claimed.id,
                    content="完成后的回答",
                    fencing_token=resumed.fencing_token,
                    rag_trace=resumed.result["rag_trace"],
                )
                with self.Session() as db:
                    state = db.query(RunCheckpoint).one().state_json
                    self.assertEqual(
                        final.assistant_message_id, state["evidence_message_id"]
                    )
                    self.assertNotIn("text", state["docs"][0])
                    self.assertNotIn("evidence for", json.dumps(state))
                after_final = resume_runner(
                    runner3,
                    username="alice",
                    run_id=claimed.id,
                    hitl_token=paused.pause.hitl_token,
                    answer="丹瑾",
                    idempotency_key="resume-runner",
                    context=context,
                    worker_id="worker-resume",
                    preflight=lambda _state: None,
                )
                self.assertEqual(resumed.result["docs"], after_final.result["docs"])
                self.assertEqual(trace, after_final.result["rag_trace"])
        finally:
            context.close()

        self.assertIsNotNone(paused.pause)
        self.assertEqual(RunStatus.PENDING, accepted.run.status)
        self.assertIsNone(resumed.pause)
        self.assertEqual("answerable", resumed.result["retrieval_status"])
        self.assertEqual("answerable", replayed.result["retrieval_status"])
        self.assertEqual(1, calls["complexity"])
        self.assertEqual(3 if rewrite else 2, len(calls["retrieve"]))
        self.assertEqual(len(calls["retrieve"]), calls["grade"])
        self.assertEqual(NativeCheckpointGraphTests.QUESTION, calls["retrieve"][0])
        self.assertIn("丹瑾", calls["retrieve"][1])
        self.assertEqual(
            resumed.result["docs"], after_final.result["rag_trace"]["retrieved_chunks"]
        )

    def test_empty_resume_is_a_completed_retrieval_when_worker_retries(self):
        claimed, pause = self._pause()
        queries = []

        def retrieve(query, **_kwargs):
            queries.append(query)
            return {"docs": [], "meta": _meta(0)}

        pipeline = load_pipeline(retrieve_documents=retrieve)
        context = RunRequestContext.create(
            user_id="alice",
            thread_id="thread-1",
            tenant_id="default",
            model_snapshot=TEST_MODEL_SNAPSHOT,
        )
        try:
            with patch.dict(sys.modules, {"backend.rag.pipeline": pipeline}):
                for _ in range(2):
                    runner = CheckpointedRagRunner(
                        checkpoint_repository=self.checkpoints
                    )
                    outcome = resume_runner(
                        runner,
                        username="alice",
                        run_id=claimed.id,
                        hitl_token=pause.hitl_token,
                        answer="丹瑾",
                        idempotency_key="empty-retrieval",
                        context=context,
                        worker_id="worker-resume",
                        preflight=lambda _state: None,
                    )
                    self.assertEqual([], outcome.result["docs"])
                    self.assertEqual("no_knowledge", outcome.result["retrieval_status"])
                    self.assertEqual(
                        [], outcome.result["rag_trace"]["retrieved_chunks"]
                    )
        finally:
            context.close()

        self.assertEqual(1, len(queries))

    def test_runner_supports_two_cross_process_clarifications_and_replay(self):
        pipeline, calls = NativeCheckpointGraphTests._pipeline(clarify_rounds=2)
        self.threads.create_thread(
            username="alice", thread_id="thread-two-clarifications"
        )
        reservation = self.run_service.create_run(
            username="alice",
            thread_id="thread-two-clarifications",
            message=NativeCheckpointGraphTests.QUESTION,
            idempotency_key="request-two-clarifications",
        )
        claimed = self.run_service.claim_run(
            run_id=reservation.run.id,
            worker_id="worker-start",
        )
        context = RunRequestContext.create(
            user_id="alice",
            thread_id="thread-two-clarifications",
            tenant_id="default",
            model_snapshot=TEST_MODEL_SNAPSHOT,
        )
        runners = [
            CheckpointedRagRunner(checkpoint_repository=self.checkpoints)
            for _ in range(4)
        ]
        try:
            with patch.dict(sys.modules, {"backend.rag.pipeline": pipeline}):
                first = runners[0].record_result(
                    run_id=claimed.id,
                    result=pipeline.run_rag_graph(
                        NativeCheckpointGraphTests.QUESTION, context
                    ),
                    worker_id="worker-start",
                    fencing_token=claimed.fencing_token,
                )
                second = resume_runner(
                    runners[1],
                    username="alice",
                    run_id=claimed.id,
                    hitl_token=first.pause.hitl_token,
                    answer="角色是丹瑾",
                    idempotency_key="resume-first",
                    context=context,
                    worker_id="worker-second",
                    preflight=lambda _state: None,
                )
                self.coordinator.accept(
                    username="alice",
                    run_id=claimed.id,
                    hitl_token=second.pause.hitl_token,
                    answer="查询当前版本",
                    idempotency_key="resume-second",
                )
                pending = self.checkpoints.list_pending_resumes()
                self.assertEqual(
                    [second.pause.hitl_token], [p.hitl_token for p in pending]
                )
                self.assertEqual("查询当前版本", pending[0].answer)
                completed = resume_runner(
                    runners[2],
                    username="alice",
                    run_id=claimed.id,
                    hitl_token=second.pause.hitl_token,
                    answer="查询当前版本",
                    idempotency_key="resume-second",
                    context=context,
                    worker_id="worker-final",
                    preflight=lambda _state: None,
                )
                replayed = resume_runner(
                    runners[3],
                    username="alice",
                    run_id=claimed.id,
                    hitl_token=second.pause.hitl_token,
                    answer="查询当前版本",
                    idempotency_key="resume-second",
                    context=context,
                    worker_id="worker-final",
                    preflight=lambda _state: None,
                )
        finally:
            context.close()

        self.assertIsNotNone(first.pause)
        self.assertIsNotNone(second.pause)
        self.assertNotEqual(first.pause.hitl_token, second.pause.hitl_token)
        self.assertIsNone(completed.pause)
        self.assertEqual("answerable", completed.result["retrieval_status"])
        self.assertEqual(
            ["角色是丹瑾", "查询当前版本"],
            completed.result["hitl_answers"],
        )
        self.assertEqual(completed.result["docs"], replayed.result["docs"])
        self.assertEqual(1, calls["complexity"])
        self.assertEqual(3, len(calls["retrieve"]))
        with self.Session() as db:
            checkpoints = db.query(RunCheckpoint).order_by(RunCheckpoint.id).all()
        self.assertEqual(2, len(checkpoints))
        self.assertTrue(all(item.consumed_at is not None for item in checkpoints))
        self.assertTrue(all("docs" in item.state_json for item in checkpoints))


class ResumeRouteContractTests(unittest.TestCase):
    def test_resume_route_uses_versioned_run_contract(self):
        from backend.api.routes.runs import router
        from backend.schemas.runs import RunResumeResponse

        route = next(
            item for item in router.routes if item.path == "/v1/runs/{run_id}/resume"
        )

        self.assertEqual({"POST"}, route.methods)
        self.assertEqual(202, route.status_code)
        self.assertIs(RunResumeResponse, route.response_model)


if __name__ == "__main__":
    unittest.main()
