import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from faststream.rabbit import RabbitBroker, RabbitQueue
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tusumba_contracts import ApplicationRejected, BaseEvent, EventEnvelope

from app.db import create_engine, create_sessionmaker
from app.events import EVENT_EXCHANGE, enqueue_event, publish_pending, subscribe_event
from app.main import create_app
from app.models import OutboxMessage, ProcessedEvent
from app.settings import Settings


def rejected_event() -> ApplicationRejected:
    return ApplicationRejected(
        application_id=uuid.uuid4(),
        type="event",
        author_user_id=uuid.uuid4(),
        moderator_comment="Отклонено",
        processed_by=uuid.uuid4(),
        processed_at=datetime.now(UTC),
    )


async def test_committed_outbox_is_published_and_duplicate_is_ignored(
    settings: Settings, rabbitmq_url: str
) -> None:
    engine = create_engine(settings)
    sessions = create_sessionmaker(engine)
    event = rejected_event()
    consumed = asyncio.Event()
    processed: list[uuid.UUID] = []

    async def handle(session: AsyncSession, envelope: EventEnvelope[BaseEvent]) -> None:
        processed.append(envelope.event_id)
        consumed.set()

    try:
        async with sessions.begin() as session:
            event_id = enqueue_event(session, event)

        async with sessions() as session:
            row = await session.get(OutboxMessage, event_id)
            assert row is not None and row.published_at is None

        broker = RabbitBroker(rabbitmq_url)
        subscribe_event(
            broker,
            sessions,
            queue="moderation.applications",
            routing_key=ApplicationRejected.routing_key,
            handler=handle,
        )
        await broker.start()
        try:
            assert await publish_pending(sessions, broker) == 1
            await asyncio.wait_for(consumed.wait(), timeout=10)

            async def processed_marker_committed() -> None:
                while True:
                    async with sessions() as session:
                        if await session.get(ProcessedEvent, event_id) is not None:
                            return
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(processed_marker_committed(), timeout=10)
            async with sessions() as session:
                row = await session.get(OutboxMessage, event_id)
                assert row is not None and row.published_at is not None

            async with sessions.begin() as session:
                row = await session.get(OutboxMessage, event_id)
                assert row is not None
                row.published_at = None
            assert await publish_pending(sessions, broker) == 1
            await asyncio.sleep(0.3)
            assert processed == [event_id]
        finally:
            await broker.stop()
    finally:
        await engine.dispose()


async def test_unroutable_event_remains_pending_and_other_routes_are_published(
    settings: Settings,
) -> None:
    app = create_app(settings.model_copy(update={"outbox_poll_seconds": 3600.0}))
    unroutable = rejected_event().envelope()
    routable = rejected_event().envelope()
    queue_name = f"test.outbox.{uuid.uuid4()}"
    missing_key = f"{queue_name}.missing"
    ready_key = f"{queue_name}.ready"

    async with app.router.lifespan_context(app):
        sessions: async_sessionmaker[AsyncSession] = app.state.sessionmaker
        broker: RabbitBroker = app.state.broker
        exchange = await broker.declare_exchange(EVENT_EXCHANGE)
        queue = await broker.declare_queue(RabbitQueue(queue_name, exclusive=True, robust=False))
        await queue.bind(exchange, routing_key=ready_key)

        async with sessions.begin() as session:
            now = datetime.now(UTC)
            session.add_all(
                [
                    OutboxMessage(
                        id=unroutable.event_id,
                        routing_key=missing_key,
                        payload=unroutable.model_dump(mode="json"),
                        created_at=now - timedelta(seconds=1),
                    ),
                    OutboxMessage(
                        id=routable.event_id,
                        routing_key=ready_key,
                        payload=routable.model_dump(mode="json"),
                        created_at=now,
                    ),
                ]
            )

        try:
            assert await publish_pending(sessions, broker) == 1
            async with sessions() as session:
                pending = await session.get(OutboxMessage, unroutable.event_id)
                sent = await session.get(OutboxMessage, routable.event_id)
                assert pending is not None and pending.published_at is None
                assert sent is not None and sent.published_at is not None
            message = await queue.get(no_ack=True)
            assert message is not None and message.message_id == str(routable.event_id)

            await queue.bind(exchange, routing_key=missing_key)
            assert await publish_pending(sessions, broker) == 1
            message = await queue.get(no_ack=True)
            assert message is not None and message.message_id == str(unroutable.event_id)
            async with sessions() as session:
                sent = await session.get(OutboxMessage, unroutable.event_id)
                assert sent is not None and sent.published_at is not None
        finally:
            async with sessions.begin() as session:
                await session.execute(
                    delete(OutboxMessage).where(
                        OutboxMessage.id.in_([unroutable.event_id, routable.event_id])
                    )
                )


async def test_failed_handler_rolls_back_deduplication_and_domain_change(
    settings: Settings,
) -> None:
    engine = create_engine(settings)
    sessions = create_sessionmaker(engine)
    event = rejected_event().envelope()
    message = event.model_dump(mode="json")
    event_id = event.event_id
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("CREATE TABLE moderation.delivery_probe (event_id uuid PRIMARY KEY)")
            )

        async def fails(session: AsyncSession, envelope: EventEnvelope[BaseEvent]) -> None:
            await session.execute(
                text("INSERT INTO delivery_probe (event_id) VALUES (:id)"), {"id": event_id}
            )
            raise RuntimeError("handler failed")

        with pytest.raises(RuntimeError, match="handler failed"):
            from app.events import process_event

            await process_event(sessions, message, fails)

        async with sessions() as session:
            assert await session.get(ProcessedEvent, event_id) is None
            assert await session.scalar(text("SELECT count(*) FROM delivery_probe")) == 0

        async def succeeds(session: AsyncSession, envelope: EventEnvelope[BaseEvent]) -> None:
            await session.execute(
                text("INSERT INTO delivery_probe (event_id) VALUES (:id)"), {"id": event_id}
            )

        from app.events import process_event

        assert await process_event(sessions, message, succeeds) is True
        assert await process_event(sessions, message, succeeds) is False
        async with sessions() as session:
            assert await session.get(ProcessedEvent, event_id) is not None
            assert await session.scalar(text("SELECT count(*) FROM delivery_probe")) == 1
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("DROP TABLE IF EXISTS moderation.delivery_probe"))
        await engine.dispose()
