"""Журнал действий модерации: список с фильтрами и подробности действия (#19712)."""

import datetime as dt
import uuid
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from app.api.deps import ModeratorId
from app.api.v1.applications import ApplicationOut
from app.api.v1.moderation_complaints import ModeratorComplaintOut
from app.clients.events import Events
from app.db import Session
from app.models import ModerationActionType, ModerationDecision, ModerationLogEntry
from app.moderation import complaints
from app.moderation import log as service

router = APIRouter(prefix="/moderation", tags=["moderation-log"])


class ModerationLogEntryOut(BaseModel):
    """Запись журнала (схема ModerationLogEntry в OpenAPI)."""

    id: uuid.UUID
    moderator_id: uuid.UUID
    action_type: ModerationActionType
    object_id: uuid.UUID
    decision: ModerationDecision
    comment: str | None
    created_at: dt.datetime

    @classmethod
    def of(cls, entry: ModerationLogEntry) -> "ModerationLogEntryOut":
        return cls(
            id=entry.id,
            moderator_id=entry.moderator_id,
            action_type=entry.action_type,
            object_id=entry.object_id,
            decision=entry.decision,
            comment=entry.comment,
            created_at=entry.created_at,
        )


class ModerationLogEntryDetailOut(ModerationLogEntryOut):
    """Запись журнала и объект действия: заполнено одно из полей application или complaint."""

    application: ApplicationOut | None = Field(default=None, exclude_if=lambda value: value is None)
    complaint: ModeratorComplaintOut | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ModerationLogPage(BaseModel):
    items: list[ModerationLogEntryOut]
    total: int
    page: int
    size: int


@router.get("/log")
async def list_log(
    _: ModeratorId,
    db: Session,
    action_type: ModerationActionType | None = None,
    decision: ModerationDecision | None = None,
    moderator_id: uuid.UUID | None = None,
    object_id: uuid.UUID | None = None,
    since: Annotated[dt.datetime | None, Query(alias="from")] = None,
    until: Annotated[dt.datetime | None, Query(alias="to")] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ModerationLogPage:
    log_filter = service.LogFilter(
        action_type=action_type,
        decision=decision,
        moderator_id=moderator_id,
        object_id=object_id,
        since=since,
        until=until,
    )
    rows, total = await service.list_entries(db, log_filter, page=page, size=size)
    return ModerationLogPage(
        items=[ModerationLogEntryOut.of(row) for row in rows], total=total, page=page, size=size
    )


@router.get("/log/{id}")
async def get_log_entry(
    _: ModeratorId, db: Session, events: Events, id: uuid.UUID
) -> ModerationLogEntryDetailOut:
    """Для жалобы - с текстом объекта на момент подачи, если events-service ответил."""
    detail = await service.get_entry(db, id)
    application, complaint = None, None
    if detail.application is not None:
        application = ApplicationOut.of(detail.application)
    if detail.complaint is not None:
        snapshot = await complaints.snapshot(events, detail.complaint)
        complaint = ModeratorComplaintOut.of(detail.complaint, snapshot)
    return ModerationLogEntryDetailOut(
        **ModerationLogEntryOut.of(detail.entry).model_dump(),
        application=application,
        complaint=complaint,
    )
