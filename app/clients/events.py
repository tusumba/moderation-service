"""Клиент events-service: объект жалобы и его версии текста (OpenAPI Events, #19428).

GET /internal/events/{id} и GET /internal/clubs/{id} возвращают current_version_id: эту версию
Moderation сохраняет в жалобе, чтобы модератор видел текст на момент подачи (#18120).
GET /internal/events|clubs/{id}/versions/{versionId} отдаёт этот текст в карточку модератора
(#18107).
"""

import datetime as dt
import logging
import uuid
from typing import Annotated, Any

import httpx
from fastapi import Depends, Request
from pydantic import BaseModel, Field, ValidationError
from tusumba_common import InternalClient

from app.models import ComplaintTargetType

logger = logging.getLogger(__name__)


class EventsUnavailable(Exception):
    """events-service не ответил, ответил ошибкой или неожиданным телом."""


class Target(BaseModel):
    """Поля EventInternal и ClubInternal, нужные для жалобы."""

    id: uuid.UUID
    current_version_id: uuid.UUID
    status: str


def _optional() -> Any:
    """Необязательное поле: без значения в ответ не попадает, как в OpenAPI."""
    return Field(default=None, exclude_if=lambda value: value is None)


class TargetSnapshot(BaseModel):
    """Текст объекта на момент жалобы (схема TargetSnapshot в OpenAPI Moderation).

    Место, расписание, контакты и фото версии бывают только у секции.
    """

    version_id: uuid.UUID
    version_no: int
    title: str
    description: str | None
    meeting_place: str | None = _optional()
    schedule: str | None = _optional()
    contacts: dict[str, str] | None = _optional()
    photo_url: str | None = _optional()
    edited_at: dt.datetime


class _EventVersion(BaseModel):
    """EventVersion из OpenAPI Events."""

    id: uuid.UUID
    version_no: int
    title: str
    description: str | None = None
    created_at: dt.datetime

    def snapshot(self) -> TargetSnapshot:
        return TargetSnapshot(
            version_id=self.id,
            version_no=self.version_no,
            title=self.title,
            description=self.description,
            edited_at=self.created_at,
        )


class _ClubVersion(BaseModel):
    """ClubVersion из OpenAPI Events."""

    id: uuid.UUID
    version_no: int
    name: str
    description: str | None = None
    meeting_place: str | None = None
    schedule: str | None = None
    contacts: dict[str, str] | None = None
    # фото этой версии, а не текущей: GET /v1/clubs/{id}/versions/{versionId}/photo (#19742)
    photo_url: str | None = None
    created_at: dt.datetime

    def snapshot(self) -> TargetSnapshot:
        return TargetSnapshot(
            version_id=self.id,
            version_no=self.version_no,
            title=self.name,
            description=self.description,
            meeting_place=self.meeting_place,
            schedule=self.schedule,
            contacts=self.contacts,
            photo_url=self.photo_url,
            edited_at=self.created_at,
        )


PATHS: dict[ComplaintTargetType, str] = {"event": "/internal/events", "club": "/internal/clubs"}


class EventsClient:
    """events = EventsClient("http://events:8000"); target = await events.target("event", id)"""

    def __init__(self, base_url: str, *, client: httpx.AsyncClient | None = None) -> None:
        self._http = client or InternalClient(base_url=base_url)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def target(self, target_type: ComplaintTargetType, target_id: uuid.UUID) -> Target | None:
        """Мероприятие или секция; None, если объекта нет, он удалён или секция заблокирована."""
        path = f"{PATHS[target_type]}/{target_id}"
        try:
            response = await self._http.get(path)
        except httpx.HTTPError:
            logger.warning("events-service не ответил на %s", path, exc_info=True)
            raise EventsUnavailable from None
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            # 403 здесь значит неверный SERVICE_TOKEN: ошибка настройки, а не пользователя
            logger.error("events-service ответил %s на %s", response.status_code, path)
            raise EventsUnavailable
        try:
            target = Target.model_validate_json(response.content)
        except ValidationError:
            logger.error("events-service вернул неожиданный ответ на %s", path)
            raise EventsUnavailable from None
        # /internal/clubs/{id} отдаёт и заблокированную секцию (OpenAPI Events)
        return None if target.status == "blocked" else target

    async def version(
        self, target_type: ComplaintTargetType, target_id: uuid.UUID, version_id: uuid.UUID
    ) -> TargetSnapshot | None:
        """Текст версии; None, если версии нет. Версия удалённого объекта тоже отдаётся."""
        path = f"{PATHS[target_type]}/{target_id}/versions/{version_id}"
        try:
            response = await self._http.get(path)
        except httpx.HTTPError:
            logger.warning("events-service не ответил на %s", path, exc_info=True)
            raise EventsUnavailable from None
        if response.status_code == 404:
            logger.warning("events-service не нашёл версию %s", path)
            return None
        if response.status_code != 200:
            logger.error("events-service ответил %s на %s", response.status_code, path)
            raise EventsUnavailable
        model = _EventVersion if target_type == "event" else _ClubVersion
        try:
            return model.model_validate_json(response.content).snapshot()
        except ValidationError:
            logger.error("events-service вернул неожиданный ответ на %s", path)
            raise EventsUnavailable from None


def get_events_client(request: Request) -> EventsClient:
    client: EventsClient = request.app.state.events_client
    return client


Events = Annotated[EventsClient, Depends(get_events_client)]
