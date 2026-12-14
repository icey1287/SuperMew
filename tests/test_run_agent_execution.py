import asyncio
import sys
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain_core.messages import AIMessage
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

from backend.agent.factory import AgentRuntimeFactory
from backend.agent.runtime import (
    AgentRuntimeEvent,
    AgentRuntimeResult,
)
from backend.core.errors import AppError, ErrorCode
from backend.db.models import Base, Message, Run, ToolAudit, User
from backend.events.bus import PersistentEventBus
from backend.events.journal import RunEventJournal
from backend.providers import ProviderCode, ProviderError, ProviderOperation
from backend.rag.checkpoint_runner import (
    CheckpointedRagRunner,
    HitlCheckpointRepository,
)
from backend.runs.agent_executor import RunAgentExecutor, _MessageDeltaBatcher
from backend.runs.cancellation import CancellationRegistry, RunExecutionManager
from backend.threads.repository import ThreadRepository
from backend.runs.repository import RunRepository
from backend.runs.resume import RunResumeCoordinator
from backend.runs.service import RunService
from tests.support import TEST_MODEL_SNAPSHOT, static_model_control
from backend.runs.state import MultitaskStrategy
from backend.skills import ActivatedSkill, SkillPin
from backend.tools.catalog import build_default_tool_registry
from backend.guardrails import RunToolApprovalGrant
from test_agent_runtime import ScriptedChatModel
from test_native_checkpoint_hitl import NativeCheckpointGraphTests
from test_rag_short_circuit import FakeStructuredModel


class FakeRuntime:
    def __init__(self, factory):
        self.factory = factory

    async def astream(self, request):
        self.factory.requests.append(request)
        if self.factory.skill_to_activate is not None:
            self.factory.create_kwargs[-1]["on_skill_activate"](
                self.factory.skill_to_activate
            )
        self.factory.active += 1
        self.factory.max_active = max(self.factory.max_active, self.factory.active)
        try:
            if self.factory.failure is not None:
                raise self.factory.failure
            if self.factory.emit_tool_trace:
                yield AgentRuntimeEvent(
                    type="custom",
                    data={
                        "type": "trace",
                        "trace": {
                            "stage": "tool.started",
                            "tool_name": "fake_tool",
                            "tool_call_id": "call-fake",
                            "tool_audit_key": "d" * 64,
                            "elapsed_ms": 0,
                            "tool_args": {"query": "private acquisition target"},
                        },
                    },
                )
                yield AgentRuntimeEvent(
                    type="custom",
                    data={
                        "type": "trace",
                        "trace": {
                            "stage": "tool.completed",
                            "tool_name": "fake_tool",
                            "tool_call_id": "call-fake",
                            "tool_audit_key": "d" * 64,
                            "elapsed_ms": 1,
                            "duration_ms": 1,
                            "result_size": 128,
                            "artifacts": [
                                {
                                    "artifact_id": "art_report_1",
                                    "name": "/private/var/run/report.json",
                                    "media_type": "application/json",
                                    "uri": "/api/artifacts/art_report_1",
                                    "size_bytes": 128,
                                    "sha256": "c" * 64,
                                    "metadata": {
                                        "host_path": "/private/var/run/report.json",
                                    },
                                },
                                {
                                    "artifact_id": "art_unsafe_1",
                                    "name": "unsafe.json",
                                    "media_type": "application/json",
                                    "uri": "/private/var/run/unsafe.json",
                                },
                            ],
                            "audit_metadata": {
                                "statement_fingerprint": "a" * 64,
                            },
                            "guardrail_audit": {
                                "decision": "ALLOW",
                                "reason_code": "ALLOWED",
                                "policy_version": "1.1.0",
                                "policy_hash": "b" * 64,
                                "safe_metadata": {
                                    "context_complete": True,
                                    "tool_name": "fake_tool",
                                    "private_destination": "internal.example",
                                },
                            },
                            "tool_args": {"query": "private acquisition target"},
                        },
                    },
                )
            if self.factory.emit_rag_warning:
                yield AgentRuntimeEvent(
                    type="custom",
                    data={
                        "type": "rag_warning",
                        "warning": {
                            "code": "RERANK_TIMEOUT",
                            "stage": "rerank",
                            "retryable": True,
                            "fallback_applied": True,
                            "attempts": 2,
                        },
                    },
                )
            if self.factory.delay_seconds:
                await asyncio.sleep(self.factory.delay_seconds)
            for index, chunk in enumerate(self.factory.chunks):
                yield AgentRuntimeEvent(type="content", content=chunk)
                if index == 0 and self.factory.release_after_first is not None:
                    self.factory.first_chunk_published.set()
                    await self.factory.release_after_first.wait()
                if self.factory.failure_after_chunk is not None:
                    raise self.factory.failure_after_chunk
            yield AgentRuntimeEvent(
                type="completed",
                result=AgentRuntimeResult(
                    content="".join(self.factory.chunks),
                    rag_trace=None,
                    runtime_trace=(),
                ),
            )
        finally:
            self.factory.active -= 1


class FakeRuntimeFactory:
    def __init__(self):
        self.requests = []
        self.create_kwargs = []
        self.delay_seconds = 0.0
        self.first_chunk_published = asyncio.Event()
        self.release_after_first: asyncio.Event | None = None
        self.active = 0
        self.max_active = 0
        self.emit_tool_trace = False
        self.emit_rag_warning = False
        self.failure: Exception | None = None
        self.failure_after_chunk: Exception | None = None
        self.chunks = ("你", "好")
        self.skill_to_activate: ActivatedSkill | None = None
        self.tools = build_default_tool_registry()
        self.tool_ceiling = frozenset({"search_knowledge_base"})
        self.validation_requests = []
        self.validation_error: Exception | None = None
        self.denied_roles: set[str] = set()

    def validate_access(self, **kwargs):
        self.validation_requests.append(kwargs)
        if self.validation_error is not None:
            raise self.validation_error
        return kwargs["allowed_tools"]

    def validate_resume_access(self, state):
        self.validation_requests.append(state)
        if self.validation_error is not None:
            raise self.validation_error
        if state.role in self.denied_roles:
            raise AppError(
                ErrorCode.POLICY_DENIED,
                "恢复权限已撤销",
                status_code=403,
            )
        return self.tool_ceiling

    def create(self, request_context, **kwargs):
        self.create_kwargs.append({"request_context": request_context, **kwargs})
        return FakeRuntime(self)


class CheckpointRuntimeFactory:
    def __init__(self):
        self.create_kwargs = []
        self.tools = build_default_tool_registry()
        self.tool_ceiling = frozenset({"search_knowledge_base"})
        self.validation_requests = []
        self.validation_error: Exception | None = None
        self.denied_roles: set[str] = set()

    def validate_access(self, **kwargs):
        self.validation_requests.append(kwargs)
        if self.validation_error is not None:
            raise self.validation_error
        if not kwargs["required_tools"].issubset(kwargs["allowed_tools"]):
            raise AppError(
                ErrorCode.POLICY_DENIED,
                "恢复所需工具当前不可用。",
                status_code=403,
            )
        return kwargs["allowed_tools"]

    def validate_resume_access(self, state):
        self.validation_requests.append(state)
        if self.validation_error is not None:
            raise self.validation_error
        if state.role in self.denied_roles:
            raise AppError(
                ErrorCode.POLICY_DENIED,
                "恢复权限已撤销",
                status_code=403,
            )
        return self.tool_ceiling

    def create(self, request_context, **kwargs):
        self.create_kwargs.append(kwargs)
        search = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "search_knowledge_base",
                    "args": {"query": NativeCheckpointGraphTests.QUESTION},
                    "id": "call-search",
                }
            ],
        )
        responses = (
            [search, AIMessage(content="等待用户输入时不应发送")]
            if kwargs["allowed_tools"]
            else [AIMessage(content="恢复后的答案")]
        )
        models = Mock()
        models.get.return_value = ScriptedChatModel(responses=responses)
        return AgentRuntimeFactory(models=models, tools=self.tools).create(
            request_context, **kwargs
        )


class MessageDeltaBatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_flushes_on_size_time_window_and_close(self):
        published: list[str] = []
        published_event = asyncio.Event()

        async def publish(content: str) -> None:
            published.append(content)
            published_event.set()

        batcher = _MessageDeltaBatcher(
            run_id="run_batch_test",
            publish=publish,
            max_characters=5,
            flush_seconds=0.01,
        )

        batcher.append("ab")
        batcher.append("cde")
        await asyncio.wait_for(published_event.wait(), timeout=1)
        self.assertEqual(["abcde"], published)

        published_event.clear()
        batcher.append("time")
        await asyncio.wait_for(published_event.wait(), timeout=1)
        self.assertEqual(["abcde", "time"], published)

        published_event.clear()
        batcher.append("tail")
        await batcher.close()
        self.assertEqual(["abcde", "time", "tail"], published)


class RunAgentExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            # 执行器和 HITL 在不同线程写入，不能同时操作同一 SQLite 事务。
            poolclass=QueuePool,
            pool_size=1,
            max_overflow=0,
            pool_timeout=3,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        with self.Session.begin() as db:
            db.add(User(username="alice", password_hash="hash", role="user"))
        self.threads = ThreadRepository(self.Session)
        self.repository = RunRepository(self.Session)
        self.service = RunService(
            self.repository,
            model_control=static_model_control,
        )
        self.journal = RunEventJournal(self.Session)
        self.events = PersistentEventBus(self.journal, transport=None)
        self.registry = CancellationRegistry(transport=None)
        self.manager = RunExecutionManager(self.service, self.registry)
        self.checkpoints = HitlCheckpointRepository(self.Session)
        self.checkpoint_runner = CheckpointedRagRunner(
            checkpoint_repository=self.checkpoints,
        )
        self.runtime_factory = FakeRuntimeFactory()
        self.executor = RunAgentExecutor(
            run_service=self.service,
            runtime_builder=lambda: nullcontext(self.runtime_factory),
            events=self.events,
            manager=self.manager,
            worker_id="worker-agent-test",
            checkpoint_runner=self.checkpoint_runner,
        )

    async def asyncTearDown(self):
        await self.executor.close()
        self.engine.dispose()

    async def test_run_flows_through_runtime_events_and_atomic_finalize(self):
        self.threads.create_thread(username="alice", thread_id="thread-1")
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-1",
            message="打个招呼",
            idempotency_key="request-1",
        )

        with (
            patch.object(
                self.service,
                "get_run",
                wraps=self.service.get_run,
            ) as get_run,
            patch.object(
                self.repository,
                "load_execution_snapshot",
                wraps=self.repository.load_execution_snapshot,
            ) as load_execution_snapshot,
        ):
            task = await self.executor.spawn_once(
                username="alice",
                run_id=reservation.run.id,
            )
            self.assertIsNotNone(task)
            await task

        get_run.assert_not_called()
        load_execution_snapshot.assert_called_once()

        with self.Session() as db:
            run = db.query(Run).filter(Run.id == reservation.run.id).one()
            assistant = (
                db.query(Message).filter(Message.id == run.assistant_message_id).one()
            )
            self.assertEqual("succeeded", run.status)
            self.assertEqual("你好", assistant.content)
            self.assertEqual("completed", assistant.status)

        events = self.journal.read_after(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertEqual(
            [
                "run.created",
                "run.started",
                "message.delta",
                "message.completed",
                "run.completed",
            ],
            [item.type.value for item in events],
        )
        self.assertEqual(list(range(1, 6)), [item.sequence for item in events])
        self.assertEqual(
            ["你好"],
            [item.data["content"] for item in events if item.type == "message.delta"],
        )
        self.assertEqual("打个招呼", self.runtime_factory.requests[0].user_text)
        self.assertEqual([], self.runtime_factory.requests[0].history)
        self.assertEqual(
            reservation.run.id,
            self.runtime_factory.create_kwargs[0]["run_id"],
        )
        self.assertGreater(
            self.runtime_factory.create_kwargs[0]["deadline_seconds"],
            0,
        )
        self.assertEqual(
            "default",
            self.runtime_factory.create_kwargs[0]["tenant_id"],
        )
        self.assertEqual(
            "default",
            self.runtime_factory.create_kwargs[0]["request_context"].tenant_id,
        )
        self.assertEqual("run", self.runtime_factory.create_kwargs[0]["channel"])
        self.assertIsNone(self.runtime_factory.create_kwargs[0]["approval_grant"])
        self.assertEqual(
            reservation.run.model_catalog_hash,
            self.runtime_factory.create_kwargs[0]["model_snapshot"].catalog_hash,
        )

        self.threads.create_thread(username="alice", thread_id="thread-1")
        replay = self.service.create_run(
            username="alice",
            thread_id="thread-1",
            message="打个招呼",
            idempotency_key="request-1",
        )
        self.assertFalse(replay.created)
        repeated_task = await self.executor.spawn_once(
            username="alice",
            run_id=replay.run.id,
        )
        self.assertIsNotNone(repeated_task)
        await repeated_task
        self.assertEqual(
            5,
            len(
                self.journal.read_after(
                    username="alice",
                    run_id=reservation.run.id,
                )
            ),
        )

    async def test_failure_flushes_buffered_delta_before_terminal_events(self):
        self.runtime_factory.failure_after_chunk = RuntimeError("provider failed")
        self.threads.create_thread(username="alice", thread_id="thread-delta-failure")
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-delta-failure",
            message="输出后失败",
            idempotency_key="delta-failure-1",
        )

        task = await self.executor.spawn_once(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertIsNotNone(task)
        await task

        events = self.journal.read_after(
            username="alice",
            run_id=reservation.run.id,
        )
        event_types = [item.type.value for item in events]
        self.assertLess(
            event_types.index("message.delta"),
            event_types.index("message.completed"),
        )
        self.assertEqual("run.failed", event_types[-1])
        delta = next(item for item in events if item.type.value == "message.delta")
        self.assertEqual("你", delta.data["content"])
        with self.Session() as db:
            run = db.query(Run).filter(Run.id == reservation.run.id).one()
            assistant = (
                db.query(Message).filter(Message.id == run.assistant_message_id).one()
            )
            self.assertEqual("你", assistant.content)
            self.assertEqual("incomplete", assistant.status)

    async def test_cancellation_flushes_buffered_delta_and_partial_content(self):
        self.runtime_factory.release_after_first = asyncio.Event()
        self.threads.create_thread(username="alice", thread_id="thread-delta-cancel")
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-delta-cancel",
            message="输出后取消",
            idempotency_key="delta-cancel-1",
        )

        task = await self.executor.spawn_once(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertIsNotNone(task)
        await self.runtime_factory.first_chunk_published.wait()
        self.service.request_cancel(
            username="alice",
            run_id=reservation.run.id,
        )
        await self.registry.request_cancel(reservation.run.id, propagate=False)
        await task

        events = self.journal.read_after(
            username="alice",
            run_id=reservation.run.id,
        )
        event_types = [item.type.value for item in events]
        self.assertLess(
            event_types.index("message.delta"),
            event_types.index("message.completed"),
        )
        self.assertEqual("run.cancelled", event_types[-1])
        delta = next(item for item in events if item.type.value == "message.delta")
        self.assertEqual("你", delta.data["content"])
        with self.Session() as db:
            run = db.query(Run).filter(Run.id == reservation.run.id).one()
            assistant = (
                db.query(Message).filter(Message.id == run.assistant_message_id).one()
            )
            self.assertEqual("你", assistant.content)
            self.assertEqual("incomplete", assistant.status)

    async def test_plain_language_web_intent_routes_web_research_before_runtime_build(
        self,
    ):
        self.runtime_factory.tool_ceiling = frozenset(
            {"search_knowledge_base", "web_search", "web_fetch"}
        )
        self.threads.create_thread(username="alice", thread_id="thread-auto-web-skill")
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-auto-web-skill",
            message="查一下python目前的最新版本",
            idempotency_key="auto-web-skill-request",
        )

        task = await self.executor.spawn_once(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertIsNotNone(task)
        await task

        create_kwargs = self.runtime_factory.create_kwargs[-1]
        self.assertEqual("web-research", create_kwargs["routed_skill"])
        self.assertIsNone(create_kwargs["pinned_skill"])

    async def test_current_version_question_routes_web_research_before_runtime_build(
        self,
    ):
        self.runtime_factory.tool_ceiling = frozenset(
            {"search_knowledge_base", "web_search", "web_fetch"}
        )
        self.threads.create_thread(
            username="alice", thread_id="thread-current-version-web-skill"
        )
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-current-version-web-skill",
            message="Python 3.13 当前最新维护版本是什么？",
            idempotency_key="current-version-web-skill-request",
        )

        task = await self.executor.spawn_once(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertIsNotNone(task)
        await task

        create_kwargs = self.runtime_factory.create_kwargs[-1]
        self.assertEqual("web-research", create_kwargs["routed_skill"])
        self.assertIsNone(create_kwargs["pinned_skill"])

    async def test_runtime_role_and_skill_pin_are_persisted_with_owner_fence(self):
        activated = ActivatedSkill(
            name="knowledge-base",
            version="1.0.0",
            description="Knowledge base",
            allowed_tools=frozenset({"search_knowledge_base"}),
            content="# Knowledge Base",
            pin=SkillPin(
                name="knowledge-base",
                version="1.0.0",
                content_hash="a" * 64,
            ),
            source="explicit_slash",
        )
        self.runtime_factory.skill_to_activate = activated
        self.threads.create_thread(username="alice", thread_id="thread-skill-pin")
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-skill-pin",
            message="/knowledge-base 查询发布流程",
            idempotency_key="skill-pin-request",
        )

        task = await self.executor.spawn_once(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertIsNotNone(task)
        await task

        create_kwargs = self.runtime_factory.create_kwargs[-1]
        self.assertIsInstance(create_kwargs["user_db_id"], int)
        self.assertEqual(frozenset({"user"}), create_kwargs["roles"])
        with self.Session() as db:
            run = db.query(Run).filter(Run.id == reservation.run.id).one()
            self.assertEqual("knowledge-base", run.skill_name)
            self.assertEqual("1.0.0", run.skill_version)
            self.assertEqual("a" * 64, run.skill_content_hash)
            self.assertEqual("explicit_slash", run.skill_activation_source)

    async def test_run_bound_approval_survives_execution_snapshot_rebuild(self):
        self.threads.create_thread(username="alice", thread_id="thread-approved-tool")
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-approved-tool",
            message="导出报表",
            idempotency_key="approved-tool-request",
            tenant_id="tenant-a",
            channel="run",
            approved_tools=frozenset({"export_report"}),
        )

        task = await self.executor.spawn_once(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertIsNotNone(task)
        await task

        create_kwargs = self.runtime_factory.create_kwargs[-1]
        grant = create_kwargs["approval_grant"]
        self.assertIsInstance(grant, RunToolApprovalGrant)
        self.assertEqual("tenant-a", create_kwargs["tenant_id"])
        self.assertEqual("tenant-a", create_kwargs["request_context"].tenant_id)
        self.assertEqual("run", create_kwargs["channel"])
        self.assertTrue(
            grant.allows(
                "export_report",
                user_id="alice",
                tenant_id="tenant-a",
                thread_id="thread-approved-tool",
                run_id=reservation.run.id,
            )
        )
        with self.Session() as db:
            run = db.query(Run).filter(Run.id == reservation.run.id).one()
            self.assertEqual("tenant-a", run.tenant_id)
            self.assertEqual("run", run.channel)
            self.assertEqual(["export_report"], run.approved_tools_json)

    async def test_empty_final_answer_fails_run_and_replays_failure(self):
        models = Mock()
        models.get.return_value = ScriptedChatModel(responses=[AIMessage(content="")])
        self.runtime_factory = AgentRuntimeFactory(models=models)
        self.threads.create_thread(username="alice", thread_id="empty-answer")
        run = self.service.create_run(
            username="alice",
            thread_id="empty-answer",
            message="打个招呼",
            idempotency_key="empty-answer",
        ).run

        await self.executor.execute(username="alice", run_id=run.id)

        saved = self.service.get_run(username="alice", run_id=run.id)
        self.assertEqual("failed", saved.status)
        self.assertEqual("MODEL_UNAVAILABLE", saved.error_code)
        events = self.journal.read_after(username="alice", run_id=run.id)
        self.assertEqual("run.failed", events[-1].type.value)
        self.assertNotIn("run.completed", [event.type.value for event in events])
        self.assertEqual("MODEL_UNAVAILABLE", events[-1].data["error"]["code"])

    async def test_provider_failure_keeps_typed_code_and_redacted_terminal_payload(
        self,
    ):
        self.runtime_factory.failure = ProviderError.from_code(
            ProviderCode.EMBEDDING_UNAVAILABLE,
            provider="embedding-model",
            operation=ProviderOperation.EMBEDDING,
            attempts=2,
            max_attempts=2,
        )
        self.threads.create_thread(
            username="alice", thread_id="thread-provider-failure"
        )
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-provider-failure",
            message="触发 provider 故障 secret-token",
            idempotency_key="request-provider-failure",
        )

        task = await self.executor.spawn_once(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertIsNotNone(task)
        await task

        run = self.repository.get(username="alice", run_id=reservation.run.id)
        self.assertEqual("failed", run.status)
        self.assertEqual("EMBEDDING_UNAVAILABLE", run.error_code)
        self.assertEqual("EMBEDDING_UNAVAILABLE", run.error["code"])
        self.assertTrue(run.error["retryable"])
        self.assertEqual("embedding", run.error["stage"])
        self.assertNotIn("secret-token", str(run.error))

        with self.Session() as db:
            assistant = (
                db.query(Message).filter(Message.id == run.assistant_message_id).one()
            )
            self.assertEqual("failed", assistant.status)
            self.assertNotIn("secret-token", assistant.content)

        events = self.journal.read_after(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertEqual("run.failed", events[-1].type.value)
        self.assertEqual(
            "EMBEDDING_UNAVAILABLE",
            events[-1].data["error"]["code"],
        )
        self.assertNotIn("secret-token", str(events[-1].data))

    async def test_model_call_limit_keeps_specific_terminal_payload(self):
        self.runtime_factory.failure = ModelCallLimitExceededError(
            thread_count=4,
            run_count=4,
            thread_limit=None,
            run_limit=4,
        )
        self.threads.create_thread(
            username="alice", thread_id="thread-model-call-limit"
        )
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-model-call-limit",
            message="触发模型调用上限",
            idempotency_key="request-model-call-limit",
        )

        task = await self.executor.spawn_once(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertIsNotNone(task)
        await task

        run = self.repository.get(username="alice", run_id=reservation.run.id)
        self.assertEqual("failed", run.status)
        self.assertEqual("MODEL_CALL_LIMIT_EXCEEDED", run.error_code)
        self.assertEqual("model_budget", run.error["stage"])
        events = self.journal.read_after(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertEqual(
            "MODEL_CALL_LIMIT_EXCEEDED",
            events[-1].data["error"]["code"],
        )

    async def test_rerank_warning_is_replayed_without_failing_the_run(self):
        self.runtime_factory.emit_rag_warning = True
        self.threads.create_thread(username="alice", thread_id="thread-rerank-warning")
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-rerank-warning",
            message="测试 rerank 降级",
            idempotency_key="request-rerank-warning",
        )

        task = await self.executor.spawn_once(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertIsNotNone(task)
        await task

        run = self.repository.get(username="alice", run_id=reservation.run.id)
        self.assertEqual("succeeded", run.status)
        events = self.journal.read_after(
            username="alice",
            run_id=reservation.run.id,
        )
        warnings = [item for item in events if item.type.value == "warning.created"]
        self.assertEqual(1, len(warnings))
        self.assertEqual("RERANK_TIMEOUT", warnings[0].data["code"])
        self.assertTrue(warnings[0].data["fallback_applied"])
        self.assertEqual("run.completed", events[-1].type.value)

    async def test_process_worker_identity_is_unique_even_with_shared_prefix(self):
        first = RunAgentExecutor(
            run_service=self.service,
            runtime_builder=lambda: nullcontext(self.runtime_factory),
            events=self.events,
            manager=self.manager,
            checkpoint_runner=self.checkpoint_runner,
        )
        second = RunAgentExecutor(
            run_service=self.service,
            runtime_builder=lambda: nullcontext(self.runtime_factory),
            events=self.events,
            manager=self.manager,
            checkpoint_runner=self.checkpoint_runner,
        )
        try:
            self.assertNotEqual(first.worker_id, second.worker_id)
        finally:
            await first.close()
            await second.close()

    async def test_executor_drains_promoted_queued_runs_in_order(self):
        self.threads.create_thread(username="alice", thread_id="thread-queue")
        first = self.service.create_run(
            username="alice",
            thread_id="thread-queue",
            message="第一条",
            idempotency_key="queue-1",
        )
        self.threads.create_thread(username="alice", thread_id="thread-queue")
        second = self.service.create_run(
            username="alice",
            thread_id="thread-queue",
            message="第二条",
            idempotency_key="queue-2",
            multitask_strategy=MultitaskStrategy.ENQUEUE,
        )

        task = await self.executor.spawn_once(
            username="alice",
            run_id=first.run.id,
        )
        self.assertIsNotNone(task)
        await task
        second_task = await self.executor.spawn_once(
            username="alice",
            run_id=second.run.id,
        )
        self.assertIsNotNone(second_task)
        await second_task

        self.assertEqual(
            "succeeded",
            self.service.get_run(username="alice", run_id=first.run.id).status,
        )
        self.assertEqual(
            "succeeded",
            self.service.get_run(username="alice", run_id=second.run.id).status,
        )
        self.assertEqual(
            ["第一条", "第二条"],
            [request.user_text for request in self.runtime_factory.requests],
        )

    async def test_executor_renews_lease_while_runtime_is_active(self):
        self.runtime_factory.delay_seconds = 0.05
        self.executor.heartbeat_seconds = 0.01
        self.threads.create_thread(username="alice", thread_id="thread-heartbeat")
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-heartbeat",
            message="慢一点回答",
            idempotency_key="heartbeat-1",
        )

        with patch.object(
            self.service,
            "heartbeat",
            wraps=self.service.heartbeat,
        ) as heartbeat:
            task = await self.executor.spawn_once(
                username="alice",
                run_id=reservation.run.id,
            )
            self.assertIsNotNone(task)
            await task

        self.assertGreaterEqual(heartbeat.call_count, 1)

    async def test_durable_cancelling_state_stops_runtime_without_signal(self):
        self.runtime_factory.delay_seconds = 0.05
        self.executor.heartbeat_seconds = 0.01
        self.threads.create_thread(username="alice", thread_id="thread-durable-cancel")
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-durable-cancel",
            message="只依赖数据库取消",
            idempotency_key="durable-cancel-1",
        )

        task = await self.executor.spawn_once(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertIsNotNone(task)
        for _ in range(50):
            if self.runtime_factory.requests:
                break
            await asyncio.sleep(0.002)
        self.assertTrue(self.runtime_factory.requests)

        cancelling = self.service.request_cancel(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertEqual("cancelling", cancelling.status)
        await task

        cancelled = self.service.get_run(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertEqual("cancelled", cancelled.status)
        self.assertEqual("RUN_CANCELLED", cancelled.error_code)

    async def test_executor_limits_cross_thread_runtime_concurrency(self):
        self.runtime_factory.delay_seconds = 0.05
        self.executor._semaphore = asyncio.Semaphore(1)
        self.threads.create_thread(username="alice", thread_id="thread-limit-1")
        first = self.service.create_run(
            username="alice",
            thread_id="thread-limit-1",
            message="第一条并发任务",
            idempotency_key="limit-1",
        )
        self.threads.create_thread(username="alice", thread_id="thread-limit-2")
        second = self.service.create_run(
            username="alice",
            thread_id="thread-limit-2",
            message="第二条并发任务",
            idempotency_key="limit-2",
        )

        first_task = await self.executor.spawn_once(
            username="alice",
            run_id=first.run.id,
        )
        second_task = await self.executor.spawn_once(
            username="alice",
            run_id=second.run.id,
        )
        self.assertIsNotNone(first_task)
        self.assertIsNotNone(second_task)
        await asyncio.gather(first_task, second_task)

        self.assertEqual(1, self.runtime_factory.max_active)

    async def test_runtime_trace_event_precedes_answer_delta(self):
        self.runtime_factory.emit_tool_trace = True
        self.threads.create_thread(username="alice", thread_id="thread-trace-order")
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-trace-order",
            message="先调用工具",
            idempotency_key="trace-order-1",
        )
        task = await self.executor.spawn_once(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertIsNotNone(task)
        await task

        events = self.journal.read_after(
            username="alice",
            run_id=reservation.run.id,
        )
        event_types = [item.type.value for item in events]
        self.assertLess(
            event_types.index("tool.started"),
            event_types.index("tool.completed"),
        )
        self.assertLess(
            event_types.index("tool.completed"),
            event_types.index("artifact.created"),
        )
        self.assertLess(
            event_types.index("artifact.created"),
            event_types.index("message.delta"),
        )
        with self.Session() as db:
            audit = (
                db.query(ToolAudit).filter(ToolAudit.run_id == reservation.run.id).one()
            )
            self.assertEqual("fake_tool", audit.tool_name)
            self.assertEqual("ALLOW", audit.decision)
            self.assertEqual("ALLOWED", audit.reason_code)
            self.assertEqual("1.1.0", audit.policy_version)
            self.assertEqual("b" * 64, audit.policy_hash)
            self.assertTrue(audit.success)
            self.assertNotIn("先调用工具", str(audit.metadata_json))
            self.assertEqual(
                {"statement_fingerprint": "a" * 64},
                audit.metadata_json["tool_observability"],
            )
        tool_event = next(
            item for item in events if item.type.value == "tool.completed"
        )
        started_event = next(
            item for item in events if item.type.value == "tool.started"
        )
        artifact_event = next(
            item for item in events if item.type.value == "artifact.created"
        )
        self.assertEqual(
            {
                "stage": "tool.started",
                "elapsed_ms": 0,
                "tool_name": "fake_tool",
                "tool_call_id": "call-fake",
            },
            started_event.data,
        )
        self.assertEqual("ALLOW", tool_event.data["guardrail_decision"])
        self.assertEqual("ALLOWED", tool_event.data["reason_code"])
        self.assertNotIn("audit_metadata", tool_event.data)
        self.assertNotIn("guardrail_audit", tool_event.data)
        self.assertNotIn("tool_audit_key", tool_event.data)
        self.assertNotIn("tool_args", tool_event.data)
        self.assertNotIn("b" * 64, str(tool_event.data))
        self.assertNotIn("internal.example", str(tool_event.data))
        self.assertEqual(
            {
                "artifact_id": "art_report_1",
                "name": "report.json",
                "media_type": "application/json",
                "uri": "/api/artifacts/art_report_1",
                "size_bytes": 128,
                "sha256": "c" * 64,
                "tool_name": "fake_tool",
                "tool_call_id": "call-fake",
            },
            artifact_event.data,
        )
        self.assertNotIn("metadata", artifact_event.data)
        self.assertNotIn("/private/", str(artifact_event.data))
        self.assertEqual(1, event_types.count("artifact.created"))

    async def test_owned_event_append_rejects_stale_writer_after_terminal(self):
        self.runtime_factory.release_after_first = asyncio.Event()
        delta_persisted = asyncio.Event()
        publish = self.events.publish

        async def observe_publish(**kwargs):
            event = await publish(**kwargs)
            if event.type.value == "message.delta":
                delta_persisted.set()
            return event

        self.threads.create_thread(username="alice", thread_id="thread-stale-writer")
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-stale-writer",
            message="先输出一半",
            idempotency_key="stale-writer-1",
        )
        with patch.object(self.events, "publish", side_effect=observe_publish):
            task = await self.executor.spawn_once(
                username="alice",
                run_id=reservation.run.id,
            )
            self.assertIsNotNone(task)
            await self.runtime_factory.first_chunk_published.wait()
            await asyncio.wait_for(delta_persisted.wait(), timeout=2)
            running = self.service.get_run(
                username="alice",
                run_id=reservation.run.id,
            )

            self.service.fail_run(
                run_id=running.id,
                error_code="ORPHAN_RUN",
                message="运行已由新 owner 回收。",
                fencing_token=running.fencing_token,
                partial=True,
            )
            self.runtime_factory.release_after_first.set()
            await task

        events = self.journal.read_after(
            username="alice",
            run_id=running.id,
        )
        event_types = [item.type.value for item in events]
        self.assertEqual("run.failed", event_types[-1])
        self.assertEqual(1, event_types.count("message.delta"))

    async def test_shutdown_is_interrupted_and_start_recovers_promoted_pending(self):
        self.runtime_factory.delay_seconds = 60
        self.threads.create_thread(username="alice", thread_id="thread-restart")
        first = self.service.create_run(
            username="alice",
            thread_id="thread-restart",
            message="第一条慢任务",
            idempotency_key="restart-1",
        )
        self.threads.create_thread(username="alice", thread_id="thread-restart")
        second = self.service.create_run(
            username="alice",
            thread_id="thread-restart",
            message="第二条待恢复",
            idempotency_key="restart-2",
            multitask_strategy=MultitaskStrategy.ENQUEUE,
        )
        first_task = await self.executor.spawn_once(
            username="alice",
            run_id=first.run.id,
        )
        self.assertIsNotNone(first_task)
        while not self.runtime_factory.requests:
            await asyncio.sleep(0)

        await self.executor.close()

        interrupted = self.service.get_run(username="alice", run_id=first.run.id)
        promoted = self.service.get_run(username="alice", run_id=second.run.id)
        self.assertEqual("failed", interrupted.status)
        self.assertEqual("RUN_INTERRUPTED", interrupted.error_code)
        self.assertEqual("pending", promoted.status)

        self.runtime_factory.delay_seconds = 0
        await self.executor.start()
        recovered_task = await self.executor.spawn_once(
            username="alice",
            run_id=second.run.id,
        )
        self.assertIsNotNone(recovered_task)
        await recovered_task
        self.assertEqual(
            "succeeded",
            self.service.get_run(username="alice", run_id=second.run.id).status,
        )

    async def test_queued_resume_keeps_execute_task_open_until_resume_finishes(self):
        execute_started = asyncio.Event()
        release_execute = asyncio.Event()
        resume_started = asyncio.Event()
        release_resume = asyncio.Event()
        resume_finished = asyncio.Event()

        async def execute(**_kwargs):
            execute_started.set()
            await release_execute.wait()

        async def resume(**_kwargs):
            resume_started.set()
            await release_resume.wait()
            resume_finished.set()

        with (
            patch.object(self.executor, "execute", side_effect=execute),
            patch.object(self.executor, "resume", side_effect=resume),
        ):
            execute_task = await self.executor.spawn_once(
                username="alice",
                run_id="queued-resume-run",
            )
            self.assertIsNotNone(execute_task)
            await execute_started.wait()

            queued_task = await self.executor.resume_once(
                username="alice",
                run_id="queued-resume-run",
                hitl_token="hitl-token",
                answer="补充信息",
                idempotency_key="queued-resume-1",
            )
            self.assertIs(execute_task, queued_task)

            release_execute.set()
            await asyncio.wait_for(resume_started.wait(), timeout=1)
            self.assertFalse(execute_task.done())

            release_resume.set()
            await execute_task

        self.assertTrue(resume_finished.is_set())

    async def test_nested_parallel_steps_are_grouped_and_replayed_before_the_tool_finishes(
        self,
    ):
        pipeline, calls = NativeCheckpointGraphTests._pipeline(clarify_rounds=0)
        questions = ["丹瑾是什么属性？", "丹恒是什么属性？"]
        pipeline.model_registry.fast = lambda: FakeStructuredModel(
            lambda *_: {"complexity": "complex", "sub_questions": questions}
        )
        factory = CheckpointRuntimeFactory()
        self.executor.runtime_builder = lambda: nullcontext(factory)
        self.threads.create_thread(username="alice", thread_id="thread-parallel")
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-parallel",
            message=NativeCheckpointGraphTests.QUESTION,
            idempotency_key="parallel-1",
        )
        run_id = reservation.run.id
        with patch.dict(sys.modules, {"backend.rag.pipeline": pipeline}):
            task = await self.executor.spawn_once(username="alice", run_id=run_id)
            await task
        events = self.journal.read_after(username="alice", run_id=run_id)
        kinds = [e.type.value for e in events]
        self.assertEqual("run.completed", kinds[-1])
        self.assertCountEqual(questions, calls["retrieve"])
        self.assertEqual(1, kinds.count("tool.started"))
        self.assertEqual(1, kinds.count("tool.completed"))
        self.assertLess(kinds.index("tool.started"), kinds.index("tool.progress"))
        self.assertNotIn("tool.progress", kinds[kinds.index("tool.completed") :])
        steps = [e.data["step"] for e in events if e.type.value == "tool.progress"]
        self.assertCountEqual(
            [("子问题 1", questions[0]), ("子问题 2", questions[1])],
            [
                (step["group"], step["group_label"])
                for step in steps
                if step["label"] == "正在检索知识库..."
            ],
        )
        self.assertLess(kinds.index("tool.completed"), kinds.index("message.completed"))

    async def test_run_hitl_resumes_same_checkpoint_and_finalizes(self):
        pipeline, calls = NativeCheckpointGraphTests._pipeline(clarify_rounds=1)
        runtime_factory = CheckpointRuntimeFactory()
        self.executor.runtime_builder = lambda: nullcontext(runtime_factory)
        coordinator = RunResumeCoordinator(
            checkpoints=self.checkpoints,
            run_service=self.service,
            access_validator=runtime_factory.validate_resume_access,
        )
        self.threads.create_thread(username="alice", thread_id="thread-hitl-runtime")
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-hitl-runtime",
            message=NativeCheckpointGraphTests.QUESTION,
            idempotency_key="hitl-runtime-1",
        )

        with patch.dict(sys.modules, {"backend.rag.pipeline": pipeline}):
            task = await self.executor.spawn_once(
                username="alice",
                run_id=reservation.run.id,
            )
            self.assertIsNotNone(task)
            await task

            waiting = self.service.get_run(
                username="alice",
                run_id=reservation.run.id,
            )
            self.assertEqual("waiting_input", waiting.status)
            events = self.journal.read_after(
                username="alice",
                run_id=reservation.run.id,
            )
            hitl_event = next(item for item in events if item.type == "hitl.required")
            hitl_token = hitl_event.data["hitl_token"]
            event_types = [item.type.value for item in events]
            self.assertNotIn("message.delta", event_types)
            self.assertNotIn("message.completed", event_types)
            self.assertEqual("hitl.required", event_types[-1])
            self.assertIn("tool.started", event_types)
            self.assertIn("tool.progress", event_types)
            with self.Session() as db:
                audit = db.query(ToolAudit).filter_by(run_id=reservation.run.id).one()
                self.assertEqual("search_knowledge_base", audit.tool_name)
                self.assertTrue(audit.success)
            # 管理员此时切换了模型。重启恢复只能使用 Run 已保存的目录。
            self.service.model_control = Mock()
            self.service.model_control.runtime_snapshot.side_effect = AssertionError(
                "resume must not fetch a new model catalog"
            )

            accepted = coordinator.accept(
                username="alice",
                run_id=reservation.run.id,
                hitl_token=hitl_token,
                answer="丹瑾",
                idempotency_key="hitl-resume-1",
            )
            self.assertEqual("pending", accepted.run.status)
            with self.Session.begin() as db:
                db.query(User).filter(User.username == "alice").one().role = "admin"
            await self.executor.close()
            # This test targets checkpoint recovery; keep the unrelated pending-Run
            # sweep off the single SQLite connection used by the resume transaction.
            with (
                patch.object(self.repository, "list_pending", return_value=[]),
                patch.object(
                    self.repository,
                    "get_internal",
                    wraps=self.repository.get_internal,
                ) as get_internal,
                patch.object(
                    self.repository,
                    "load_execution_snapshot",
                    wraps=self.repository.load_execution_snapshot,
                ) as load_execution_snapshot,
            ):
                await self.executor.start()
                resume_task = await self.executor.resume_once(
                    username="alice",
                    run_id=reservation.run.id,
                    hitl_token=hitl_token,
                    answer="丹瑾",
                    idempotency_key="hitl-resume-1",
                )
                self.assertIsNotNone(resume_task)
                await resume_task

            get_internal.assert_not_called()
            load_execution_snapshot.assert_called_once()

        completed = self.service.get_run(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertEqual("succeeded", completed.status)
        with self.Session() as db:
            assistant = (
                db.query(Message)
                .filter(Message.id == completed.assistant_message_id)
                .one()
            )
            self.assertEqual("恢复后的答案", assistant.content)
            self.assertEqual("completed", assistant.status)
        final_events = self.journal.read_after(
            username="alice",
            run_id=reservation.run.id,
        )
        final_event_types = [item.type.value for item in final_events]
        self.assertEqual("run.completed", final_event_types[-1])
        self.assertEqual(2, final_event_types.count("run.started"))
        self.assertEqual(1, final_event_types.count("hitl.resumed"))
        resumed_events = final_events[final_event_types.index("hitl.resumed") + 1 :]
        labels = [
            e.data["step"]["label"]
            for e in resumed_events
            if e.type.value == "tool.progress"
        ]
        self.assertEqual(1, labels.count("使用 HITL 补充进行针对性检索"))
        self.assertNotIn("正在分析问题复杂度...", labels)
        self.assertLess(
            final_event_types.index("tool.completed"),
            final_event_types.index("run.waiting_input"),
        )
        self.assertLess(
            final_event_types.index("tool.progress"),
            final_event_types.index("tool.completed"),
        )
        self.assertEqual(1, calls["complexity"])
        self.assertEqual(2, len(calls["retrieve"]))
        self.assertEqual([TEST_MODEL_SNAPSHOT] * 3, pipeline.model_registry.snapshots)
        self.assertEqual(2, len(runtime_factory.create_kwargs))
        self.assertEqual(3, len(runtime_factory.validation_requests))
        self.assertEqual("user", runtime_factory.validation_requests[0].role)
        self.assertEqual("admin", runtime_factory.validation_requests[1].role)
        self.assertEqual("admin", runtime_factory.validation_requests[2].role)
        self.assertEqual(
            frozenset({"admin"}),
            runtime_factory.create_kwargs[-1]["roles"],
        )

    async def test_worker_resume_revalidates_before_claim_or_rag_side_effects(self):
        pipeline, calls = NativeCheckpointGraphTests._pipeline(clarify_rounds=1)
        runtime_factory = CheckpointRuntimeFactory()
        self.executor.runtime_builder = lambda: nullcontext(runtime_factory)
        coordinator = RunResumeCoordinator(
            checkpoints=self.checkpoints,
            run_service=self.service,
            access_validator=runtime_factory.validate_resume_access,
        )
        self.threads.create_thread(username="alice", thread_id="thread-hitl-revoked")
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-hitl-revoked",
            message=NativeCheckpointGraphTests.QUESTION,
            idempotency_key="hitl-revoked-1",
        )

        with patch.dict(sys.modules, {"backend.rag.pipeline": pipeline}):
            task = await self.executor.spawn_once(
                username="alice",
                run_id=reservation.run.id,
            )
            self.assertIsNotNone(task)
            await task
            hitl_token = next(
                item.data["hitl_token"]
                for item in self.journal.read_after(
                    username="alice",
                    run_id=reservation.run.id,
                )
                if item.type.value == "hitl.required"
            )
            accepted = coordinator.accept(
                username="alice",
                run_id=reservation.run.id,
                hitl_token=hitl_token,
                answer="丹瑾",
                idempotency_key="hitl-revoked-resume",
            )
            event_count = len(
                self.journal.read_after(
                    username="alice",
                    run_id=reservation.run.id,
                )
            )
            runtime_factory.validation_error = AppError(
                ErrorCode.POLICY_DENIED,
                "恢复权限已撤销",
                status_code=403,
            )

            with self.assertRaises(AppError) as denied:
                await self.executor.resume(
                    username="alice",
                    run_id=reservation.run.id,
                    hitl_token=hitl_token,
                    answer="丹瑾",
                    idempotency_key="hitl-revoked-resume",
                )

        self.assertEqual(ErrorCode.POLICY_DENIED, denied.exception.code)
        current = self.repository.get(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertEqual("pending", current.status)
        self.assertIsNone(current.owner_worker_id)
        self.assertIsNone(current.lease_expires_at)
        self.assertEqual(accepted.run.fencing_token, current.fencing_token)
        self.assertEqual(1, calls["complexity"])
        self.assertEqual(1, len(calls["retrieve"]))
        self.assertEqual(
            event_count,
            len(
                self.journal.read_after(
                    username="alice",
                    run_id=reservation.run.id,
                )
            ),
        )
        self.assertEqual(2, len(runtime_factory.validation_requests))

    async def test_worker_revalidates_snapshot_after_role_revoked_post_claim(self):
        pipeline, calls = NativeCheckpointGraphTests._pipeline(clarify_rounds=1)
        runtime_factory = CheckpointRuntimeFactory()
        self.executor.runtime_builder = lambda: nullcontext(runtime_factory)
        coordinator = RunResumeCoordinator(
            checkpoints=self.checkpoints,
            run_service=self.service,
            access_validator=runtime_factory.validate_resume_access,
        )
        self.threads.create_thread(
            username="alice", thread_id="thread-hitl-post-claim-revoke"
        )
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-hitl-post-claim-revoke",
            message=NativeCheckpointGraphTests.QUESTION,
            idempotency_key="hitl-post-claim-revoke-1",
        )

        with patch.dict(sys.modules, {"backend.rag.pipeline": pipeline}):
            task = await self.executor.spawn_once(
                username="alice",
                run_id=reservation.run.id,
            )
            self.assertIsNotNone(task)
            await task
            hitl_token = next(
                item.data["hitl_token"]
                for item in self.journal.read_after(
                    username="alice",
                    run_id=reservation.run.id,
                )
                if item.type.value == "hitl.required"
            )
            coordinator.accept(
                username="alice",
                run_id=reservation.run.id,
                hitl_token=hitl_token,
                answer="丹瑾",
                idempotency_key="hitl-post-claim-revoke-resume",
            )
            runtime_factory.denied_roles.add("admin")
            consume_resume = self.checkpoints.consume_resume

            def consume_then_revoke(**kwargs):
                consumed = consume_resume(**kwargs)
                with self.Session.begin() as db:
                    db.query(User).filter(User.username == "alice").one().role = "admin"
                return consumed

            with patch.object(
                self.checkpoints,
                "consume_resume",
                side_effect=consume_then_revoke,
            ):
                await self.executor.resume(
                    username="alice",
                    run_id=reservation.run.id,
                    hitl_token=hitl_token,
                    answer="丹瑾",
                    idempotency_key="hitl-post-claim-revoke-resume",
                )

        current = self.repository.get(
            username="alice",
            run_id=reservation.run.id,
        )
        self.assertEqual("failed", current.status)
        self.assertEqual("POLICY_DENIED", current.error_code)
        self.assertEqual(1, calls["complexity"])
        self.assertEqual(1, len(calls["retrieve"]))
        self.assertEqual(1, len(runtime_factory.create_kwargs))
        self.assertEqual(3, len(runtime_factory.validation_requests))
        self.assertEqual(
            ["user", "user", "admin"],
            [item.role for item in runtime_factory.validation_requests],
        )

    async def test_fast_hitl_reply_is_queued_after_initial_task(self):
        pipeline, calls = NativeCheckpointGraphTests._pipeline(clarify_rounds=1)
        runtime_factory = CheckpointRuntimeFactory()
        pause_recorded = asyncio.Event()
        release_initial = asyncio.Event()
        execute = self.manager.execute

        async def hold_initial_task(**kwargs):
            await execute(**kwargs)
            if not pause_recorded.is_set():
                pause_recorded.set()
                await release_initial.wait()

        self.manager.execute = hold_initial_task
        self.executor.runtime_builder = lambda: nullcontext(runtime_factory)
        coordinator = RunResumeCoordinator(
            checkpoints=self.checkpoints,
            run_service=self.service,
            access_validator=runtime_factory.validate_resume_access,
        )
        self.threads.create_thread(username="alice", thread_id="thread-fast-hitl")
        reservation = self.service.create_run(
            username="alice",
            thread_id="thread-fast-hitl",
            message=NativeCheckpointGraphTests.QUESTION,
            idempotency_key="fast-hitl-1",
        )

        with patch.dict(sys.modules, {"backend.rag.pipeline": pipeline}):
            initial_task = await self.executor.spawn_once(
                username="alice",
                run_id=reservation.run.id,
            )
            self.assertIsNotNone(initial_task)
            await asyncio.wait_for(pause_recorded.wait(), timeout=10)
            events = self.journal.read_after(
                username="alice",
                run_id=reservation.run.id,
            )
            hitl_token = next(
                item.data["hitl_token"]
                for item in events
                if item.type == "hitl.required"
            )
            coordinator.accept(
                username="alice",
                run_id=reservation.run.id,
                hitl_token=hitl_token,
                answer="丹瑾",
                idempotency_key="fast-hitl-resume-1",
            )
            reused = await self.executor.resume_once(
                username="alice",
                run_id=reservation.run.id,
                hitl_token=hitl_token,
                answer="丹瑾",
                idempotency_key="fast-hitl-resume-1",
            )
            self.assertIs(initial_task, reused)
            release_initial.set()
            await initial_task
            resume_task = self.executor._tasks.get(reservation.run.id)
            if resume_task is not None:
                await resume_task
            current = self.service.get_run(
                username="alice",
                run_id=reservation.run.id,
            )

        self.assertEqual("succeeded", current.status)
        self.assertEqual(1, calls["complexity"])
        self.assertEqual(2, len(calls["retrieve"]))


if __name__ == "__main__":
    unittest.main()
