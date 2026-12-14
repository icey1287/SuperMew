import json
import unittest

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.core.errors import AppError, ErrorCode
from backend.db.models import (
    Base,
    Message,
    ParentChunk,
    Run,
    RunEvent,
    User,
)
from backend.events.bus import PersistentEventBus
from backend.events.journal import RunEventJournal
from backend.events.outbox import OutboxPublisher
from backend.events.redis_transport import RedisEventTransport
from backend.events.sse import format_sse_event
from backend.threads.repository import ThreadRepository
from backend.runs.repository import RunRepository
from backend.runs.service import RunService
from tests.support import static_model_control


class FakeTransport:
    def __init__(self):
        self.events = []

    async def publish(self, event):
        self.events.append(event)

    async def close(self):
        return None


class FakeRedisClient:
    def __init__(self):
        self.added = []

    async def xadd(self, key, fields, **kwargs):
        self.added.append((key, fields, kwargs))
        return kwargs["id"]

    async def xread(self, _streams, **_kwargs):
        key, fields, kwargs = self.added[-1]
        return [(key, [(kwargs["id"], fields)])]

    async def aclose(self):
        return None


class EventBusTests(unittest.IsolatedAsyncioTestCase):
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
        self.repository = RunRepository(self.Session)
        self.service = RunService(
            self.repository,
            model_control=static_model_control,
        )
        self.journal = RunEventJournal(self.Session)

    def tearDown(self):
        self.engine.dispose()

    def create_run(self):
        self.threads.create_thread(username="alice", thread_id="thread-1")
        return self.service.create_run(
            username="alice",
            thread_id="thread-1",
            message="hello",
            idempotency_key="request-1",
        )

    async def test_lifecycle_events_are_monotonic_and_terminal_is_last(self):
        reservation = self.create_run()
        claimed = self.service.claim_run(
            run_id=reservation.run.id,
            worker_id="worker-1",
        )
        self.service.complete_run(
            run_id=claimed.id,
            content="answer",
            fencing_token=claimed.fencing_token,
            input_tokens=2,
            output_tokens=3,
        )

        events = self.journal.read_after(
            username="alice",
            run_id=claimed.id,
        )
        self.assertEqual(
            list(range(1, len(events) + 1)), [item.sequence for item in events]
        )
        self.assertEqual(
            [
                "run.created",
                "run.started",
                "usage.updated",
                "message.completed",
                "run.completed",
            ],
            [item.type.value for item in events],
        )
        with self.Session() as db:
            run = db.query(Run).filter(Run.id == claimed.id).one()
            message = (
                db.query(Message).filter(Message.id == run.assistant_message_id).one()
            )
            self.assertEqual("answer", message.content)
            self.assertEqual(len(events), run.last_event_sequence)
            self.assertEqual(
                len(events),
                db.query(RunEvent).filter(RunEvent.published_at.is_(None)).count(),
            )

    async def test_single_passage_replays_without_a_text_table(self):
        run = self.service.claim_run(
            run_id=self.create_run().run.id, worker_id="worker-1"
        )
        trace = {
            "retrieved_chunks": [
                {
                    "filename": "手册.pdf",
                    "text": "节能模式可使用 180 分钟。",
                    "chunk_id": "c1",
                    "document_id": "doc",
                    "document_version_id": "v1",
                    "index_version": "index",
                    "section_id": "section",
                    "content_hash": "a" * 64,
                }
            ]
        }
        self.service.complete_run(
            run_id=run.id,
            content="180 分钟 [1]",
            fencing_token=run.fencing_token,
            rag_trace=trace,
        )
        replay = self.journal.read_after(username="alice", run_id=run.id, after=2)
        self.assertEqual(trace, replay[0].data["rag_trace"])
        with self.Session() as db:
            stored = db.scalar(
                text("SELECT rag_trace FROM messages WHERE message_type='ai'")
            )
        self.assertEqual(trace, json.loads(stored))

    async def test_completed_message_replays_original_evidence_after_reindex(self):
        reservation = self.create_run()
        run = self.service.claim_run(run_id=reservation.run.id, worker_id="worker-1")
        chunk = {
            "filename": "说明.pdf",
            "chunk_id": "v1::chunk",
            "text": "旧版的原文",
            "document_id": "doc",
            "document_version_id": "v1",
            "index_version": "index",
            "section_id": "section",
            "content_hash": "a" * 64,
        }
        trace = {
            "retrieved_chunks": [chunk],
            "initial_retrieved_chunks": [chunk],
            "sub_traces": [
                {"retrieved_chunks": [{**chunk, "score": 0.7}, chunk]},
                {"retrieved_chunks": [{**chunk, "text": "另一段文字"}, chunk]},
            ],
        }
        self.service.complete_run(
            run_id=run.id,
            content="有依据的回答",
            fencing_token=run.fencing_token,
            rag_trace=trace,
        )
        with self.Session.begin() as db:
            db.add(
                ParentChunk(
                    chunk_id="v2::chunk",
                    tenant_id="default",
                    knowledge_base_id="kb",
                    section_id="section",
                    index_version="index",
                    content_hash="b" * 64,
                    document_id="doc",
                    document_version_id="v2",
                    filename="说明.pdf",
                    text="新版本的内容",
                )
            )
            stored = db.scalar(
                text("SELECT rag_trace FROM messages WHERE message_type='ai'")
            )
            self.assertEqual(1, stored.count(json.dumps(chunk["text"])))
            event = db.query(RunEvent).filter_by(event_type="message.completed").one()
            self.assertEqual(
                {"message_ref": run.assistant_message_id}, event.payload_json
            )
        expected = {
            "message_id": run.assistant_message_id,
            "status": "completed",
            "content": "有依据的回答",
            "rag_trace": trace,
        }
        replay = self.journal.read_after(username="alice", run_id=run.id, after=2)
        self.assertEqual(expected, replay[0].data)
        history = self.threads.list_messages_before(
            "alice", "thread-1", before=None, limit=2
        )
        self.assertEqual(trace, history[0].rag_trace)
        transport = FakeTransport()
        await OutboxPublisher(transport, self.Session).publish_pending()
        self.assertEqual(replay, transport.events[-2:])

        for invalid in (expected, {"message_ref": run.user_message_id}):
            with self.Session.begin() as db:
                event = (
                    db.query(RunEvent).filter_by(event_type="message.completed").one()
                )
                event.payload_json = invalid
            with self.assertRaises(AppError):
                self.journal.read_after(username="alice", run_id=run.id, after=2)

    async def test_missing_answer_cannot_be_replaced_by_an_inline_event(self):
        reservation = self.create_run()
        run = self.service.claim_run(run_id=reservation.run.id, worker_id="worker-1")
        with self.Session.begin() as db:
            db.delete(db.get(Message, run.assistant_message_id))
        with self.assertRaises(AppError):
            self.service.complete_run(
                run_id=run.id, content="answer", fencing_token=run.fencing_token
            )
        self.assertEqual(
            "running", self.service.get_run(username="alice", run_id=run.id).status
        )
        self.assertEqual([], self.journal.read_after(run_id=run.id, after=2))

    async def test_replay_after_sequence_and_sse_projection(self):
        reservation = self.create_run()
        claimed = self.service.claim_run(
            run_id=reservation.run.id,
            worker_id="worker-1",
        )
        self.service.complete_run(
            run_id=claimed.id,
            content="done",
            fencing_token=claimed.fencing_token,
        )
        bus = PersistentEventBus(self.journal, transport=None)
        replay = []
        async for item in bus.subscribe(
            username="alice",
            run_id=claimed.id,
            after=1,
            heartbeat_seconds=0.01,
        ):
            if item is not None:
                replay.append(item)
        self.assertEqual([2, 3, 4], [item.sequence for item in replay])
        frame = format_sse_event(replay[-1])
        self.assertIn("id: 4\n", frame)
        self.assertIn("event: run.completed\n", frame)

    async def test_nonterminal_subscription_emits_heartbeat(self):
        reservation = self.create_run()
        bus = PersistentEventBus(self.journal, transport=None)
        stream = bus.subscribe(
            username="alice",
            run_id=reservation.run.id,
            after=1,
            heartbeat_seconds=0.01,
        )
        self.assertIsNone(await anext(stream))
        await stream.aclose()

    async def test_outbox_publisher_is_idempotent(self):
        self.create_run()
        transport = FakeTransport()
        publisher = OutboxPublisher(transport, self.Session)
        self.assertEqual(1, await publisher.publish_pending())
        self.assertEqual(0, await publisher.publish_pending())
        self.assertEqual(1, len(transport.events))
        with self.Session() as db:
            row = db.query(RunEvent).one()
            self.assertIsNotNone(row.published_at)

    async def test_retry_preserves_order_and_replays_the_same_envelopes(self):
        reservation = self.create_run()
        claimed = self.service.claim_run(
            run_id=reservation.run.id, worker_id="worker-1"
        )
        self.service.complete_run(
            run_id=claimed.id,
            content="answer",
            fencing_token=claimed.fencing_token,
            rag_trace={"retrieved_chunks": [{"text": "evidence"}]},
        )
        expected = self.journal.read_after(run_id=claimed.id, username="alice")

        class Interrupted(FakeTransport):
            async def publish(self, event):
                if event.sequence == 2:
                    raise ConnectionError("offline")
                await super().publish(event)

        first = Interrupted()
        self.assertEqual(
            1, await OutboxPublisher(first, self.Session).publish_pending()
        )
        with self.Session() as db:
            rows = db.query(RunEvent).order_by(RunEvent.sequence).all()
            self.assertEqual([0, 1, 0, 0], [row.publish_attempts for row in rows])
            self.assertEqual(
                [True, False, False, False],
                [row.published_at is not None for row in rows],
            )
        second = FakeTransport()
        publisher = OutboxPublisher(second, self.Session)
        self.assertEqual(3, await publisher.publish_pending())
        self.assertEqual(0, await publisher.publish_pending())
        self.assertEqual(expected, first.events + second.events)

    async def test_redis_transport_uses_sequence_as_stream_id(self):
        reservation = self.create_run()
        event = self.journal.read_after(
            username="alice",
            run_id=reservation.run.id,
        )[0]
        transport = RedisEventTransport("redis://unused")
        fake = FakeRedisClient()
        transport._client = fake
        await transport.publish(event)
        self.assertEqual("1-0", fake.added[0][2]["id"])
        replay = await transport.wait_after(
            run_id=event.run_id,
            after=0,
            block_ms=1,
        )
        self.assertEqual(event, replay[0])

    async def test_event_ownership_is_enforced(self):
        reservation = self.create_run()
        with self.assertRaises(AppError) as raised:
            self.journal.read_after(
                username="bob",
                run_id=reservation.run.id,
            )
        self.assertEqual(ErrorCode.RUN_NOT_FOUND, raised.exception.code)

    async def test_duplicate_finalize_does_not_append_terminal_event_twice(self):
        reservation = self.create_run()
        claimed = self.service.claim_run(
            run_id=reservation.run.id,
            worker_id="worker-1",
        )
        self.service.complete_run(
            run_id=claimed.id,
            content="done",
            fencing_token=claimed.fencing_token,
        )
        self.service.complete_run(
            run_id=claimed.id,
            content="done",
            fencing_token=claimed.fencing_token,
        )
        with self.Session() as db:
            terminal_count = (
                db.query(RunEvent)
                .filter(
                    RunEvent.run_id == claimed.id,
                    RunEvent.event_type == "run.completed",
                )
                .count()
            )
            self.assertEqual(1, terminal_count)


if __name__ == "__main__":
    unittest.main()
