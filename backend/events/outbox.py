from __future__ import annotations

import asyncio
import logging
from backend.core.settings import get_settings
from backend.events.journal import RunEventJournal, SessionFactory
from backend.events.redis_transport import RedisEventTransport
from backend.infra.database import SessionLocal


logger = logging.getLogger(__name__)


class OutboxPublisher:
    def __init__(
        self,
        transport: RedisEventTransport,
        session_factory: SessionFactory = SessionLocal,
    ) -> None:
        self.transport = transport
        self.journal = RunEventJournal(session_factory)

    async def publish_pending(self, limit: int | None = None) -> int:
        batch_size = limit or get_settings().runs.outbox_batch_size
        items = await asyncio.to_thread(self.journal.pending, batch_size)
        sent = []
        for item in items:
            try:
                await self.transport.publish(item.event)
            except Exception:
                await asyncio.to_thread(
                    self.journal.mark_outbox_failure, item.outbox_id
                )
                logger.warning(
                    "run event outbox publish failed id=%s",
                    item.outbox_id,
                    exc_info=True,
                )
                break
            sent.append(item.outbox_id)
        if sent:
            # 统一确认。若确认前进程退出，Redis Streams 的序列号保证重投幂等。
            await asyncio.to_thread(self.journal.mark_outbox_published, *sent)
        return len(sent)

    async def run(self, stop_event: asyncio.Event) -> None:
        interval = get_settings().runs.event_poll_interval_seconds
        while not stop_event.is_set():
            try:
                published = await self.publish_pending()
            except Exception:
                logger.warning("run event outbox loop failed", exc_info=True)
                published = 0
            if published:
                continue
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except TimeoutError:
                continue

    async def close(self) -> None:
        await self.transport.close()


default_transport = RedisEventTransport()
default_publisher = OutboxPublisher(default_transport)
