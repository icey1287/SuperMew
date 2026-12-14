from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC
from typing import Callable

from sqlalchemy import update
from sqlalchemy.orm import Session
from sqlalchemy.orm.query import RowReturningQuery

from backend.core.errors import AppError, ErrorCode
from backend.db.models import (
    Message,
    Thread,
    Run,
    RunEvent,
    utcnow,
    User,
)
from backend.events.contracts import RunEventType, RunEventV1, new_run_event
from backend.infra.database import SessionLocal


SessionFactory = Callable[[], Session]


@dataclass(frozen=True)
class JournalAppend:
    event: RunEventV1
    outbox_id: int


def _message_data(message: Message) -> dict:
    return {
        "message_id": message.id,
        "content": message.content,
        "status": message.status,
        "rag_trace": message.rag_trace,
    }


def append_event_in_session(
    db: Session,
    *,
    run: Run,
    thread_id: str,
    event_type: RunEventType | str,
    data: dict | None = None,
    completed_message: Message | None = None,
) -> JournalAppend:
    if (event_type == RunEventType.MESSAGE_COMPLETED) != (
        completed_message is not None
    ):
        raise ValueError("message.completed 只能由助手消息提交生成")
    run.last_event_sequence += 1
    event = new_run_event(
        sequence=run.last_event_sequence,
        run_id=run.id,
        thread_id=thread_id,
        event_type=event_type,
        data=_message_data(completed_message) if completed_message else data,
    )
    created_at = event.timestamp.astimezone(UTC).replace(tzinfo=None)
    row = RunEvent(
        event_id=event.event_id,
        run_id=run.id,
        sequence=event.sequence,
        schema_version=event.schema_version,
        event_type=event.type.value,
        # 已终结的助手消息不可修改，事件只保存同一事务中的引用。
        payload_json={"message_ref": completed_message.id}
        if completed_message
        else event.data,
        created_at=created_at,
    )
    db.add(row)
    db.flush()
    return JournalAppend(event=event, outbox_id=row.id)


class RunEventJournal:
    """PostgreSQL durable event journal adapter。"""

    def __init__(self, session_factory: SessionFactory = SessionLocal):
        self._session_factory = session_factory

    def append(
        self,
        *,
        run_id: str,
        event_type: RunEventType | str,
        data: dict | None = None,
        worker_id: str | None = None,
        fencing_token: int | None = None,
    ) -> JournalAppend:
        db = self._session_factory()
        try:
            with db.begin():
                run = db.query(Run).filter(Run.id == run_id).with_for_update().first()
                if not run:
                    raise AppError(
                        ErrorCode.RUN_NOT_FOUND, "Run 不存在", status_code=404
                    )
                if worker_id is not None or fencing_token is not None:
                    if (
                        worker_id is None
                        or fencing_token is None
                        or run.owner_worker_id != worker_id
                        or run.fencing_token != fencing_token
                        or run.status not in {"running", "cancelling"}
                    ):
                        raise AppError(
                            ErrorCode.RUN_STATE_CONFLICT,
                            "当前 worker 不再拥有该 Run 的事件写权限",
                            status_code=409,
                        )
                thread = db.query(Thread).filter(Thread.id == run.thread_ref_id).one()
                return append_event_in_session(
                    db,
                    run=run,
                    thread_id=thread.thread_id,
                    event_type=event_type,
                    data=data,
                )
        finally:
            db.close()

    @staticmethod
    def _to_event(row: RunEvent, thread_id: str, message: Message | None) -> RunEventV1:
        data = row.payload_json or {}
        if row.event_type == RunEventType.MESSAGE_COMPLETED:
            if message is None or data.get("message_ref") != message.id:
                raise AppError(
                    ErrorCode.RUN_STATE_CONFLICT,
                    "完成事件缺少所属的助手消息",
                    status_code=500,
                )
            data = _message_data(message)
        return RunEventV1(
            schema_version=row.schema_version,
            event_id=row.event_id,
            sequence=row.sequence,
            run_id=row.run_id,
            thread_id=thread_id,
            type=row.event_type,
            timestamp=row.created_at.replace(tzinfo=UTC),
            data=data,
        )

    def assert_access(self, *, username: str, run_id: str) -> str:
        db = self._session_factory()
        try:
            row = (
                db.query(Thread.thread_id)
                .join(Run, Run.thread_ref_id == Thread.id)
                .join(User, User.id == Run.user_id)
                .filter(Run.id == run_id, User.username == username)
                .first()
            )
            if not row:
                raise AppError(ErrorCode.RUN_NOT_FOUND, "Run 不存在", status_code=404)
            return row[0]
        finally:
            db.close()

    @staticmethod
    def _events(db: Session) -> RowReturningQuery[tuple[RunEvent, str, Message | None]]:
        return (
            db.query(RunEvent, Thread.thread_id, Message)
            .select_from(RunEvent)
            .join(Run, Run.id == RunEvent.run_id)
            .join(Thread, Thread.id == Run.thread_ref_id)
            .outerjoin(
                Message,
                (RunEvent.event_type == RunEventType.MESSAGE_COMPLETED)
                & (Message.id == Run.assistant_message_id)
                & (Message.thread_ref_id == Thread.id)
                & (Message.run_id == Run.id)
                & (Message.message_type == "ai"),
            )
        )

    def pending(self, limit: int) -> list[JournalAppend]:
        with self._session_factory() as db:
            rows = (
                self._events(db)
                .filter(RunEvent.published_at.is_(None))
                .order_by(RunEvent.id)
                .limit(limit)
            )
            return [
                JournalAppend(
                    event=self._to_event(row, thread_id, message), outbox_id=row.id
                )
                for row, thread_id, message in rows
            ]

    def read_after(
        self,
        *,
        run_id: str,
        after: int = 0,
        limit: int = 500,
        username: str | None = None,
    ) -> list[RunEventV1]:
        db = self._session_factory()
        try:
            query = self._events(db).filter(
                RunEvent.run_id == run_id, RunEvent.sequence > max(after, 0)
            )
            if username is not None:
                query = query.join(User, User.id == Run.user_id).filter(
                    User.username == username
                )
            rows = (
                query.order_by(RunEvent.sequence.asc())
                .limit(max(1, min(limit, 1000)))
                .all()
            )
            if username is not None and not rows:
                self.assert_access(username=username, run_id=run_id)
            return [
                self._to_event(row, thread_id, message)
                for row, thread_id, message in rows
            ]
        finally:
            db.close()

    def mark_outbox_published(self, *row_ids: int) -> None:
        with self._session_factory() as db, db.begin():
            db.execute(
                update(RunEvent)
                .where(RunEvent.id.in_(row_ids), RunEvent.published_at.is_(None))
                .values(published_at=utcnow())
            )

    def mark_outbox_failure(self, row_id: int) -> None:
        with self._session_factory() as db, db.begin():
            db.execute(
                update(RunEvent)
                .where(RunEvent.id == row_id, RunEvent.published_at.is_(None))
                .values(publish_attempts=RunEvent.publish_attempts + 1)
            )


journal = RunEventJournal()
