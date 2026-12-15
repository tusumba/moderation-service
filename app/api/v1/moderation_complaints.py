"""Очередь жалоб, карточка с текстом на момент подачи и решение модератора (#19711)."""

import datetime as dt
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Body, Query
from pydantic import BaseModel, Field

from app.api.deps import ModeratorId
from app.clients.events import Events, TargetSnapshot
from app.db import Session
from app.models import Complaint, ComplaintReason, ComplaintStatus, ComplaintTargetType
from app.moderation import complaints as service
from app.moderation.validation import parse_complaint_decision

router = APIRouter(prefix="/moderation", tags=["moderation-complaints"])

# Тело разбираем сами (validation.py): в OpenAPI это ComplaintDecisionRequest.
RawBody = Annotated[Any, Body()]


class ModeratorComplaintOut(BaseModel):
    """Жалоба глазами модератора (схема ModeratorComplaint в OpenAPI).

    target_snapshot есть только в карточке и только если events-service ответил.
    """

    id: uuid.UUID
    target_type: ComplaintTargetType
    target_id: uuid.UUID
    target_version_id: uuid.UUID
    author_user_id: uuid.UUID
    reason: ComplaintReason
    comment: str | None
    status: ComplaintStatus
    moderator_comment: str | None
    processed_by: uuid.UUID | None
    created_at: dt.datetime
    processed_at: dt.datetime | None
    target_snapshot: TargetSnapshot | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @classmethod
    def of(
        cls, complaint: Complaint, snapshot: TargetSnapshot | None = None
    ) -> "ModeratorComplaintOut":
        return cls(
            id=complaint.id,
            target_type=complaint.target_type,
            target_id=complaint.target_id,
            target_version_id=complaint.target_version_id,
            author_user_id=complaint.author_user_id,
            reason=complaint.reason,
            comment=complaint.text,
            status=complaint.status,
            moderator_comment=complaint.moderator_comment,
            processed_by=complaint.processed_by,
            created_at=complaint.created_at,
            processed_at=complaint.processed_at,
            target_snapshot=snapshot,
        )


class ModeratorComplaintPage(BaseModel):
    items: list[ModeratorComplaintOut]
    total: int
    page: int
    size: int


@router.get("/complaints")
async def list_complaints(
    _: ModeratorId,
    db: Session,
    status: Annotated[list[ComplaintStatus] | None, Query()] = None,
    target_type: ComplaintTargetType | None = None,
    target_id: uuid.UUID | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ModeratorComplaintPage:
    rows, total = await service.list_queue(
        db,
        statuses=status or list(service.OPEN_STATUSES),
        target_type=target_type,
        target_id=target_id,
        page=page,
        size=size,
    )
    return ModeratorComplaintPage(
        items=[ModeratorComplaintOut.of(row) for row in rows], total=total, page=page, size=size
    )


@router.get("/complaints/{id}")
async def get_complaint(
    _: ModeratorId, db: Session, events: Events, id: uuid.UUID
) -> ModeratorComplaintOut:
    complaint = await service.get(db, id)
    return ModeratorComplaintOut.of(complaint, await service.snapshot(events, complaint))


@router.post("/complaints/{id}/decision")
async def decide_complaint(
    moderator_id: ModeratorId, db: Session, id: uuid.UUID, body: RawBody
) -> ModeratorComplaintOut:
    """Решение не ждёт events-service: ответ без target_snapshot, текст есть в карточке."""
    decision = parse_complaint_decision(body)
    return ModeratorComplaintOut.of(await service.decide(db, moderator_id, id, decision))
