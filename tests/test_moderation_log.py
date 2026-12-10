"""Журнал действий модерации (#19712): сценарии из требования #18108."""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import httpx2
import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from tusumba_common.testing import make_token

from app.models import Application, ModerationLogEntry
from tests.conftest import FakeEvents

NOT_OPENED = "Не удалось открыть детали действия."
COMMENT = "В описании обещан бесплатный вход, на деле билет платный."

EVENT_DATA = {
    "title": "Посвящение в студенты ФИТ",
    "description": "Концерт, конкурсы и дискотека для первокурсников.",
    "date": "2026-12-20",
    "place_address": "Новосибирск, ул. Пирогова, 1, Большая актовая аудитория",
    "is_free": True,
}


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


NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def entry(
    minutes_ago: int = 0,
    *,
    action_type: str = "application",
    decision: str = "approved",
    moderator_id: uuid.UUID | None = None,
    object_id: uuid.UUID | None = None,
    comment: str | None = None,
) -> ModerationLogEntry:
    return ModerationLogEntry(
        moderator_id=moderator_id or uuid.uuid4(),
        action_type=action_type,
        object_id=object_id or uuid.uuid4(),
        decision=decision,
        comment=comment,
        created_at=NOW - timedelta(minutes=minutes_ago),
    )


async def saved(session: AsyncSession, *rows: Any) -> list[Any]:
    session.add_all(rows)
    await session.flush()
    return list(rows)


async def log(client: httpx2.AsyncClient, user: User, params: Any = None) -> httpx2.Response:
    return await client.get("/v1/moderation/log", params=params, headers=user.headers)


async def details(client: httpx2.AsyncClient, user: User, entry_id: Any) -> httpx2.Response:
    return await client.get(f"/v1/moderation/log/{entry_id}", headers=user.headers)


def ids(response: httpx2.Response) -> list[str]:
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


# Доступ: только глобальная роль moderator


@pytest.mark.parametrize("path", ["/v1/moderation/log", "/v1/moderation/log/{id}"])
async def test_log_requires_moderator_role(
    client: httpx2.AsyncClient, session: AsyncSession, author: User, path: str
) -> None:
    [row] = await saved(session, entry())
    url = path.format(id=row.id)

    anonymous = await client.get(url)
    assert anonymous.status_code == 401
    assert anonymous.json()["error"]["code"] == "not_authenticated"

    forbidden = await client.get(url, headers=author.headers)
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "forbidden"


# Список действий (#18108, шаги 4.1-4.5, п. 5.1)


async def test_log_shows_actions_newest_first(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User
) -> None:
    old, new, middle = await saved(session, entry(30), entry(10), entry(20))
    response = await log(client, moderator)
    assert ids(response) == [str(new.id), str(middle.id), str(old.id)]
    page = response.json()
    assert (page["total"], page["page"], page["size"]) == (3, 1, 20)


async def test_log_item_shows_type_object_time_moderator_and_decision(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User
) -> None:
    [row] = await saved(
        session, entry(action_type="complaint", decision="confirmed", comment=COMMENT)
    )
    [item] = (await log(client, moderator)).json()["items"]
    assert item == {
        "id": str(row.id),
        "moderator_id": str(row.moderator_id),
        "action_type": "complaint",
        "object_id": str(row.object_id),
        "decision": "confirmed",
        "comment": COMMENT,
        "created_at": "2026-12-10T12:00:00Z",
    }


async def test_empty_log(client: httpx2.AsyncClient, moderator: User) -> None:
    response = await log(client, moderator)
    assert response.status_code == 200
    assert response.json() == {"items": [], "total": 0, "page": 1, "size": 20}


async def test_log_is_paginated(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User
) -> None:
    rows = await saved(session, *(entry(minutes) for minutes in range(3)))
    response = await log(client, moderator, {"page": 2, "size": 2})
    assert ids(response) == [str(rows[2].id)]
    page = response.json()
    assert (page["total"], page["page"], page["size"]) == (3, 2, 2)


# Фильтры (#18108, п. 5.2)


async def test_log_filters(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User
) -> None:
    ivan, olga = uuid.uuid4(), uuid.uuid4()
    complaint_id = uuid.uuid4()
    approved, rejected, extra, confirmed = await saved(
        session,
        entry(40, moderator_id=ivan),
        entry(30, decision="rejected", moderator_id=olga, comment="Нет адреса"),
        entry(20, action_type="complaint", decision="extra_check", object_id=complaint_id),
        entry(10, action_type="complaint", decision="confirmed", object_id=complaint_id),
    )

    assert ids(await log(client, moderator, {"action_type": "application"})) == [
        str(rejected.id),
        str(approved.id),
    ]
    assert ids(await log(client, moderator, {"decision": "rejected"})) == [str(rejected.id)]
    assert ids(await log(client, moderator, {"moderator_id": str(ivan)})) == [str(approved.id)]
    assert ids(await log(client, moderator, {"object_id": str(complaint_id)})) == [
        str(confirmed.id),
        str(extra.id),
    ]
    both = {"action_type": "complaint", "decision": "confirmed"}
    assert ids(await log(client, moderator, both)) == [str(confirmed.id)]
    nothing = {"action_type": "complaint", "moderator_id": str(ivan)}
    assert ids(await log(client, moderator, nothing)) == []


async def test_log_filters_by_period(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User
) -> None:
    """from - включительно, to - не включая: соседние периоды не пересекаются."""
    old, edge, new = await saved(session, entry(120), entry(60), entry(0))
    edge_time = (NOW - timedelta(minutes=60)).isoformat()

    assert ids(await log(client, moderator, {"from": edge_time})) == [str(new.id), str(edge.id)]
    assert ids(await log(client, moderator, {"to": edge_time})) == [str(old.id)]
    period = {"from": (NOW - timedelta(minutes=90)).isoformat(), "to": NOW.isoformat()}
    assert ids(await log(client, moderator, period)) == [str(edge.id)]


async def test_time_without_zone_is_utc(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User
) -> None:
    [row] = await saved(session, entry(0))
    assert ids(await log(client, moderator, {"from": "2026-12-10T12:00:00"})) == [str(row.id)]
    assert ids(await log(client, moderator, {"from": "2026-12-10T12:00:01"})) == []


@pytest.mark.parametrize(
    "params",
    [
        {"action_type": "event"},
        {"decision": "confirm"},
        {"moderator_id": "42"},
        {"object_id": "abc"},
        {"from": "вчера"},
        {"to": "2026-13-01"},
        {"page": "0"},
        {"size": "101"},
    ],
)
async def test_log_rejects_invalid_params(
    client: httpx2.AsyncClient, moderator: User, params: dict[str, str]
) -> None:
    response = await log(client, moderator, params)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


# Подробности действия (#18108, шаги 4.6-4.7, ошибка 6.3)


async def test_details_of_application_decision(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User, author: User
) -> None:
    [application] = await saved(
        session, Application(type="event", author_user_id=author.id, payload=EVENT_DATA)
    )
    decided = await client.post(
        f"/v1/moderation/applications/{application.id}/decision",
        json={"decision": "approve"},
        headers=moderator.headers,
    )
    assert decided.status_code == 200, decided.text
    [item] = (await log(client, moderator, {"object_id": str(application.id)})).json()["items"]

    response = await details(client, moderator, item["id"])

    assert response.status_code == 200, response.text
    body = response.json()
    assert {key: body[key] for key in item} == item
    assert (body["action_type"], body["decision"], body["moderator_id"]) == (
        "application",
        "approved",
        str(moderator.id),
    )
    assert body["application"] == decided.json()
    assert "complaint" not in body


async def test_details_of_complaint_decision_match_processed_complaint(
    client: httpx2.AsyncClient, events: FakeEvents, moderator: User, author: User
) -> None:
    """Критерий #19712: объект, действие и результат в журнале совпадают с обработанной жалобой."""
    target_id, version_id = events.add_target("events")
    submitted = await client.post(
        "/v1/complaints",
        json={"target_type": "event", "target_id": str(target_id), "reason": "fraud"},
        headers=author.headers,
    )
    assert submitted.status_code == 201, submitted.text
    complaint_id = submitted.json()["id"]
    decided = await client.post(
        f"/v1/moderation/complaints/{complaint_id}/decision",
        json={"decision": "confirm", "comment": COMMENT},
        headers=moderator.headers,
    )
    assert decided.status_code == 200, decided.text

    [item] = (await log(client, moderator, {"action_type": "complaint"})).json()["items"]
    assert (item["object_id"], item["decision"], item["comment"], item["moderator_id"]) == (
        complaint_id,
        "confirmed",
        COMMENT,
        str(moderator.id),
    )

    body = (await details(client, moderator, item["id"])).json()
    complaint = body["complaint"]
    assert (complaint["id"], complaint["status"], complaint["moderator_comment"]) == (
        complaint_id,
        "true",
        COMMENT,
    )
    assert (complaint["processed_by"], complaint["processed_at"]) == (
        decided.json()["processed_by"],
        decided.json()["processed_at"],
    )
    assert complaint["target_snapshot"]["version_id"] == str(version_id)
    assert "application" not in body


async def test_details_of_complaint_without_events_service(
    client: httpx2.AsyncClient,
    session: AsyncSession,
    events: FakeEvents,
    moderator: User,
    author: User,
) -> None:
    target_id, _ = events.add_target("clubs")
    submitted = await client.post(
        "/v1/complaints",
        json={"target_type": "club", "target_id": str(target_id), "reason": "spam"},
        headers=author.headers,
    )
    complaint_id = submitted.json()["id"]
    await client.post(
        f"/v1/moderation/complaints/{complaint_id}/decision",
        json={"decision": "extra_check"},
        headers=moderator.headers,
    )
    [item] = (await log(client, moderator)).json()["items"]
    events.failure = httpx.ConnectError("нет связи")

    response = await details(client, moderator, item["id"])

    assert response.status_code == 200, response.text
    complaint = response.json()["complaint"]
    assert (complaint["id"], complaint["status"]) == (complaint_id, "extra_check")
    assert "target_snapshot" not in complaint


async def test_details_without_object(
    client: httpx2.AsyncClient, session: AsyncSession, moderator: User
) -> None:
    """Объекта нет в базе: показываем саму запись журнала, без заявки и жалобы."""
    [row] = await saved(session, entry())
    response = await details(client, moderator, row.id)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == str(row.id)
    assert "application" not in body
    assert "complaint" not in body


async def test_details_of_missing_entry(client: httpx2.AsyncClient, moderator: User) -> None:
    response = await details(client, moderator, uuid.uuid4())
    assert response.status_code == 404
    assert response.json()["error"] == {"code": "log_entry_not_found", "message": NOT_OPENED}
