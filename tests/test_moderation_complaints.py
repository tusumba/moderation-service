"""Рассмотрение жалоб модератором (#19711): сценарии из требования #18107."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import httpx2
import pytest
from faststream.rabbit import RabbitBroker, RabbitQueue
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tusumba_common import ApiError
from tusumba_common.testing import make_token
from tusumba_contracts import BaseEvent, ComplaintResolved, parse_envelope

from app.db import create_engine, create_sessionmaker
from app.events import EVENT_EXCHANGE, publish_pending
from app.models import Complaint, ModerationLogEntry, OutboxMessage
from app.moderation import complaints as service
from app.moderation.validation import ComplaintDecision
from app.settings import Settings
from tests.conftest import FakeEvents

ALREADY_PROCESSED = "Жалоба уже обработана."
DECISION_UNKNOWN = "Выберите решение: confirm, reject или extra_check."
COMMENT = "Описание мероприятия вводит в заблуждение."


@dataclass(frozen=True)
class User:
    id: uuid.UUID
    headers: dict[str, str]


@pytest.fixture
def make_user(keypair: tuple[str, str]) -> Callable[..., User]:
    def make(roles: list[str] | None = None) -> User:
        user_id = uuid.uuid4()
        token = make_token(keypair[0], user_id=str(user_id), roles=roles)
        return User(user_id, {"Authorization": f"Bearer {token}"})

    return make


@pytest.fixture
def moderator(make_user: Callable[..., User]) -> User:
    return make_user(["moderator"])


@pytest.fixture
def author(make_user: Callable[..., User]) -> User:
    return make_user()


def complaint(author_id: uuid.UUID, target_type: str = "event", **fields: Any) -> Complaint:
    return Complaint(
        target_type=target_type,
        target_id=fields.pop("target_id", uuid.uuid4()),
        target_version_id=fields.pop("target_version_id", uuid.uuid4()),
        author_user_id=author_id,
        reason=fields.pop("reason", "misleading_info"),
        text=fields.pop("text", "Обещали бесплатный вход, а просят деньги."),
        **fields,
    )


async def saved(session: AsyncSession, *complaints: Complaint) -> list[Complaint]:
    session.add_all(complaints)
    await session.flush()
    return list(complaints)


async def queue(client: httpx2.AsyncClient, user: User, params: Any = None) -> httpx2.Response:
    return await client.get("/v1/moderation/complaints", params=params, headers=user.headers)


async def card(client: httpx2.AsyncClient, user: User, complaint_id: Any) -> httpx2.Response:
    return await client.get(f"/v1/moderation/complaints/{complaint_id}", headers=user.headers)


async def decide(
    client: httpx2.AsyncClient, user: User, complaint_id: Any, body: Any
) -> httpx2.Response:
    return await client.post(
        f"/v1/moderation/complaints/{complaint_id}/decision", json=body, headers=user.headers
    )


async def outbox_events(session: AsyncSession, complaint_id: uuid.UUID) -> list[BaseEvent]:
    rows = await session.scalars(
        select(OutboxMessage).where(
            OutboxMessage.payload["payload"]["complaint_id"].astext == str(complaint_id)
        )
    )
    return [parse_envelope(row.payload).payload for row in rows]


async def log_entries(session: AsyncSession, complaint_id: uuid.UUID) -> list[ModerationLogEntry]:
    rows = await session.scalars(
        select(ModerationLogEntry).where(ModerationLogEntry.object_id == complaint_id)
    )
    return list(rows)


def ids(response: httpx2.Response) -> list[str]:
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


# Доступ: только глобальная роль moderator


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/v1/moderation/complaints", None),
        ("GET", "/v1/moderation/complaints/{id}", None),
        ("POST", "/v1/moderation/complaints/{id}/decision", {"decision": "confirm"}),
    ],
)
async def test_complaint_review_requires_moderator_role(
    client: httpx2.AsyncClient,
    session: AsyncSession,
    author: User,
    method: str,
    path: str,
    body: Any,
) -> None:
    [item] = await saved(session, complaint(author.id))
    url = path.format(id=item.id)

    anonymous = await client.request(method, url, json=body)
    assert anonymous.status_code == 401
    assert anonymous.json()["error"]["code"] == "not_authenticated"

    forbidden = await client.request(method, url, json=body, headers=author.headers)
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "forbidden"

    await session.refresh(item)
    assert item.status == "new"


# Очередь жалоб (#18107, шаг 4.1)


async def test_queue_shows_open_complaints_oldest_first(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User, author: User
) -> None:
    now = datetime.now(UTC)
    old, extra, new, _confirmed = await saved(
        session,
        complaint(author.id, created_at=now - timedelta(days=3)),
        complaint(author.id, "club", status="extra_check", created_at=now - timedelta(days=2)),
        complaint(author.id, created_at=now - timedelta(days=1)),
        complaint(author.id, status="true", created_at=now - timedelta(days=4)),
    )

    response = await queue(client, moderator)
    assert ids(response) == [str(old.id), str(extra.id), str(new.id)]
    page = response.json()
    assert (page["total"], page["page"], page["size"]) == (3, 1, 20)


async def test_queue_item_shows_reason_object_and_date(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User, author: User
) -> None:
    [item] = await saved(session, complaint(author.id, reason="fraud"))
    [body] = (await queue(client, moderator)).json()["items"]
    assert body == {
        "id": str(item.id),
        "target_type": "event",
        "target_id": str(item.target_id),
        "target_version_id": str(item.target_version_id),
        "author_user_id": str(author.id),
        "reason": "fraud",
        "comment": "Обещали бесплатный вход, а просят деньги.",
        "status": "new",
        "moderator_comment": None,
        "processed_by": None,
        "created_at": body["created_at"],
        "processed_at": None,
    }


async def test_queue_filters(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User, author: User
) -> None:
    target_id = uuid.uuid4()
    on_event, on_club, confirmed, rejected = await saved(
        session,
        complaint(author.id, target_id=target_id),
        complaint(author.id, "club"),
        complaint(author.id, status="true", target_id=target_id),
        complaint(author.id, status="false"),
    )

    assert ids(await queue(client, moderator, {"target_type": "club"})) == [str(on_club.id)]
    assert ids(await queue(client, moderator, {"target_id": str(target_id)})) == [str(on_event.id)]
    assert ids(await queue(client, moderator, {"status": "false"})) == [str(rejected.id)]
    assert set(ids(await queue(client, moderator, [("status", "true"), ("status", "false")]))) == {
        str(confirmed.id),
        str(rejected.id),
    }
    all_on_target = [("status", "true"), ("status", "new"), ("target_id", str(target_id))]
    assert set(ids(await queue(client, moderator, all_on_target))) == {
        str(on_event.id),
        str(confirmed.id),
    }


async def test_queue_is_paginated(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User, author: User
) -> None:
    now = datetime.now(UTC)
    items = await saved(
        session, *(complaint(author.id, created_at=now + timedelta(minutes=i)) for i in range(3))
    )
    response = await queue(client, moderator, {"page": 2, "size": 2})
    assert ids(response) == [str(items[2].id)]
    page = response.json()
    assert (page["total"], page["page"], page["size"]) == (3, 2, 2)


async def test_empty_queue(client: httpx2.AsyncClient, moderator: User) -> None:
    response = await queue(client, moderator)
    assert response.status_code == 200
    assert response.json() == {"items": [], "total": 0, "page": 1, "size": 20}


@pytest.mark.parametrize(
    "params",
    [
        {"status": "closed"},
        {"target_type": "user"},
        {"target_id": "42"},
        {"page": "0"},
        {"size": "101"},
    ],
)
async def test_queue_rejects_invalid_params(
    client: httpx2.AsyncClient, moderator: User, params: dict[str, str]
) -> None:
    response = await queue(client, moderator, params)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


# Карточка жалобы с текстом на момент подачи (#18107, шаги 4.2-4.3)


async def test_card_shows_text_at_the_moment_of_complaint(
    client: httpx2.AsyncClient, events: FakeEvents, moderator: User, author: User
) -> None:
    """Страницу отредактировали после жалобы: модератор видит текст, на который пожаловались."""
    target_id, version_id = events.add_target("events")
    submitted = await client.post(
        "/v1/complaints",
        json={"target_type": "event", "target_id": str(target_id), "reason": "misleading_info"},
        headers=author.headers,
    )
    assert submitted.status_code == 201, submitted.text
    events.new_version("events", target_id)

    response = await card(client, moderator, submitted.json()["id"])

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["target_version_id"], body["author_user_id"], body["reason"]) == (
        str(version_id),
        str(author.id),
        "misleading_info",
    )
    assert body["target_snapshot"] == {
        "version_id": str(version_id),
        "version_no": 1,
        "title": "Мастер-класс",
        "description": "Описание версии 1",
        "edited_at": "2026-12-01T10:00:00Z",
    }
    assert events.requests[-1].url.path == (f"/internal/events/{target_id}/versions/{version_id}")


async def test_card_of_club_shows_place_schedule_contacts_and_photo(
    client: httpx2.AsyncClient,
    session: AsyncSession,
    events: FakeEvents,
    moderator: User,
    author: User,
) -> None:
    """Фото секции заменили после жалобы: в карточке фото той версии, на которую пожаловались."""
    target_id, version_id = events.add_target("clubs")
    [item] = await saved(
        session,
        complaint(author.id, "club", target_id=target_id, target_version_id=version_id),
    )
    events.new_version("clubs", target_id)

    snapshot = (await card(client, moderator, item.id)).json()["target_snapshot"]

    assert snapshot == {
        "version_id": str(version_id),
        "version_no": 1,
        "title": "Клуб настольных игр",
        "description": "Описание версии 1",
        "meeting_place": "Новосибирск, ул. Пирогова, 1, ауд. 3107",
        "schedule": "Пятница, 18:00",
        "contacts": {"telegram": "@nsu_boardgames"},
        "photo_url": f"/v1/clubs/{target_id}/versions/{version_id}/photo",
        "edited_at": "2026-12-01T10:00:00Z",
    }


@pytest.mark.parametrize(
    "failure", [httpx.ConnectError("нет связи"), 500, 403], ids=["down", "error", "bad-token"]
)
async def test_card_without_events_service_has_no_text(
    client: httpx2.AsyncClient,
    session: AsyncSession,
    events: FakeEvents,
    moderator: User,
    author: User,
    failure: Exception | int,
) -> None:
    """Причина и комментарий автора видны и без events-service (OpenAPI Moderation)."""
    [item] = await saved(session, complaint(author.id))
    events.failure = failure

    response = await card(client, moderator, item.id)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == str(item.id)
    assert body["comment"] == "Обещали бесплатный вход, а просят деньги."
    assert "target_snapshot" not in body


async def test_card_with_unknown_version_has_no_text(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User, author: User
) -> None:
    [item] = await saved(session, complaint(author.id))
    response = await card(client, moderator, item.id)
    assert response.status_code == 200, response.text
    assert "target_snapshot" not in response.json()


async def test_queue_does_not_load_texts(
    client: httpx2.AsyncClient,
    session: AsyncSession,
    events: FakeEvents,
    moderator: User,
    author: User,
) -> None:
    target_id, version_id = events.add_target("events")
    await saved(session, complaint(author.id, target_id=target_id, target_version_id=version_id))
    [item] = (await queue(client, moderator)).json()["items"]
    assert "target_snapshot" not in item
    assert events.requests == []


async def test_card_of_missing_complaint(client: httpx2.AsyncClient, moderator: User) -> None:
    response = await card(client, moderator, uuid.uuid4())
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "complaint_not_found"


# Решение (#18107, шаги 4.5-4.8, пп. 5.1-5.3)


async def test_confirm_complaint(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User, author: User
) -> None:
    """Приёмка на демо: жалоба -> модератор подтвердил -> автор видит статус «подтверждена»."""
    [item] = await saved(session, complaint(author.id))

    response = await decide(client, moderator, item.id, {"decision": "confirm", "comment": COMMENT})

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["status"], body["moderator_comment"], body["processed_by"]) == (
        "true",
        COMMENT,
        str(moderator.id),
    )
    assert body["processed_at"] is not None
    assert "target_snapshot" not in body

    mine = await client.get(f"/v1/me/complaints/{item.id}", headers=author.headers)
    assert (mine.json()["status"], mine.json()["moderator_comment"]) == ("true", COMMENT)

    [entry] = await log_entries(session, item.id)
    assert (entry.moderator_id, entry.action_type, entry.decision, entry.comment) == (
        moderator.id,
        "complaint",
        "confirmed",
        COMMENT,
    )
    [event] = await outbox_events(session, item.id)
    assert isinstance(event, ComplaintResolved)
    assert (event.decision, event.target_id, event.target_version_id, event.author_user_id) == (
        "confirmed",
        item.target_id,
        item.target_version_id,
        author.id,
    )
    assert (event.moderator_comment, event.processed_by) == (COMMENT, moderator.id)


async def test_reject_complaint_without_comment(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User, author: User
) -> None:
    """Комментарий необязателен: в отличие от заявки, требование его не требует."""
    [item] = await saved(session, complaint(author.id, "club"))

    response = await decide(client, moderator, item.id, {"decision": "reject"})

    assert response.status_code == 200, response.text
    assert (response.json()["status"], response.json()["moderator_comment"]) == ("false", None)
    [entry] = await log_entries(session, item.id)
    assert entry.decision == "rejected"
    [event] = await outbox_events(session, item.id)
    assert isinstance(event, ComplaintResolved)
    assert (event.decision, event.target_type) == ("rejected", "club")


async def test_extra_check_then_final_decision(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User, author: User
) -> None:
    """Данных недостаточно (п. 5.1): жалоба остаётся открытой, событие не публикуется."""
    [item] = await saved(session, complaint(author.id))

    extra = await decide(
        client, moderator, item.id, {"decision": "extra_check", "comment": "Запросил билет"}
    )
    assert extra.status_code == 200, extra.text
    assert extra.json()["status"] == "extra_check"
    assert await outbox_events(session, item.id) == []
    assert ids(await queue(client, moderator)) == [str(item.id)]

    final = await decide(client, moderator, item.id, {"decision": "reject"})
    assert final.status_code == 200, final.text
    assert final.json()["status"] == "false"
    # обе записи в одной тестовой транзакции, у них одинаковый now(): порядок не проверяем
    assert sorted(entry.decision for entry in await log_entries(session, item.id)) == [
        "extra_check",
        "rejected",
    ]
    assert len(await outbox_events(session, item.id)) == 1
    assert ids(await queue(client, moderator)) == []


async def test_after_resolution_author_can_complain_again(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User, author: User
) -> None:
    """Повторная жалоба запрещена только до решения (#18120, ошибка 6.2)."""
    [item] = await saved(session, complaint(author.id))
    await decide(client, moderator, item.id, {"decision": "reject"})
    await saved(session, complaint(author.id, target_id=item.target_id))


@pytest.mark.parametrize(
    ("body", "message", "field"),
    [
        ({}, "Заполните обязательные поля.", "decision"),
        ({"decision": "approve"}, DECISION_UNKNOWN, "decision"),
        ({"decision": "confirm", "comment": 5}, "Проверьте введённые данные.", "comment"),
        ({"decision": "confirm", "comment": "a" * 1001}, "Не больше 1000 символов.", "comment"),
        ([], "Проверьте введённые данные.", "body"),
    ],
)
async def test_invalid_decision(
    client: httpx2.AsyncClient,
    session: AsyncSession,
    moderator: User,
    author: User,
    body: Any,
    message: str,
    field: str,
) -> None:
    [item] = await saved(session, complaint(author.id))
    response = await decide(client, moderator, item.id, body)
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert (error["code"], error["message"]) == ("validation_error", message)
    assert [detail["field"] for detail in error["details"]] == [field]
    await session.refresh(item)
    assert item.status == "new"


async def test_decision_on_missing_complaint(client: httpx2.AsyncClient, moderator: User) -> None:
    response = await decide(client, moderator, uuid.uuid4(), {"decision": "confirm"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "complaint_not_found"


# Жалоба уже обработана (#18107, ошибка 6.1)


@pytest.mark.parametrize(
    ("status", "decision"),
    [
        ("true", "reject"),
        ("false", "confirm"),
        ("true", "extra_check"),
        ("extra_check", "extra_check"),
    ],
)
async def test_decision_on_processed_complaint(
    client: httpx2.AsyncClient,
    session: AsyncSession,
    moderator: User,
    author: User,
    status: str,
    decision: str,
) -> None:
    [item] = await saved(session, complaint(author.id, status=status))

    response = await decide(client, moderator, item.id, {"decision": decision})

    assert response.status_code == 409, response.text
    assert response.json()["error"] == {
        "code": "complaint_already_processed",
        "message": ALREADY_PROCESSED,
    }
    await session.refresh(item)
    assert item.status == status
    assert await log_entries(session, item.id) == []
    assert await outbox_events(session, item.id) == []


# С настоящими транзакциями и RabbitMQ


@dataclass
class Committed:
    """Жалобы с настоящим коммитом: блокировки и outbox видны другим сессиям."""

    sessions: async_sessionmaker[AsyncSession]
    created: list[uuid.UUID]

    async def add(self, item: Complaint) -> uuid.UUID:
        async with self.sessions.begin() as session:
            session.add(item)
            await session.flush()
        self.created.append(item.id)
        return item.id


@pytest.fixture
async def committed(settings: Settings) -> AsyncIterator[Committed]:
    """После теста удаляет его жалобы, записи журнала и события, чтобы не мешать другим тестам."""
    engine = create_engine(settings)
    data = Committed(create_sessionmaker(engine), [])
    try:
        yield data
    finally:
        async with data.sessions.begin() as session:
            ids = [str(complaint_id) for complaint_id in data.created]
            await session.execute(
                delete(OutboxMessage).where(
                    OutboxMessage.payload["payload"]["complaint_id"].astext.in_(ids)
                )
            )
            await session.execute(
                delete(ModerationLogEntry).where(ModerationLogEntry.object_id.in_(data.created))
            )
            await session.execute(delete(Complaint).where(Complaint.id.in_(data.created)))
        await engine.dispose()


async def test_concurrent_decisions_accept_only_first(committed: Committed, author: User) -> None:
    complaint_id = await committed.add(complaint(author.id))

    async def attempt(decision: ComplaintDecision) -> str:
        async with committed.sessions() as session:
            try:
                await service.decide(session, uuid.uuid4(), complaint_id, decision)
            except ApiError as exc:
                return exc.code
            return "ok"

    results = await asyncio.gather(
        attempt(ComplaintDecision("confirm", None)), attempt(ComplaintDecision("reject", None))
    )
    assert sorted(results) == ["complaint_already_processed", "ok"]

    async with committed.sessions() as session:
        assert len(await log_entries(session, complaint_id)) == 1
        assert len(await outbox_events(session, complaint_id)) == 1


async def test_complaint_resolved_is_delivered_to_broker(
    committed: Committed, rabbitmq_url: str, author: User
) -> None:
    sessions = committed.sessions
    complaint_id = await committed.add(complaint(author.id))
    moderator_id = uuid.uuid4()
    broker = RabbitBroker(rabbitmq_url)
    await broker.start()
    try:
        exchange = await broker.declare_exchange(EVENT_EXCHANGE)
        queue_ = await broker.declare_queue(
            RabbitQueue(f"test.moderation.{uuid.uuid4()}", exclusive=True, robust=False)
        )
        await queue_.bind(exchange, routing_key=ComplaintResolved.routing_key)

        async with sessions() as session:
            await service.decide(
                session, moderator_id, complaint_id, ComplaintDecision("confirm", COMMENT)
            )

        while await publish_pending(sessions, broker):
            pass
        message = await queue_.get(no_ack=True, timeout=10)
        assert message is not None
        envelope = parse_envelope(message.body)
    finally:
        await broker.stop()

    event = envelope.payload
    assert isinstance(event, ComplaintResolved)
    assert (event.complaint_id, event.decision, event.processed_by) == (
        complaint_id,
        "confirmed",
        moderator_id,
    )
    async with sessions() as session:
        [row] = await session.scalars(
            select(OutboxMessage).where(OutboxMessage.id == envelope.event_id)
        )
        assert row.published_at is not None
