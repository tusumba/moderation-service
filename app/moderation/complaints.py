"""Рассмотрение жалоб модератором (#19711): требование #18107."""

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tusumba_contracts import ComplaintResolved

from app.clients.events import EventsClient, EventsUnavailable, TargetSnapshot
from app.complaints import errors as complaint_errors
from app.events import enqueue_event
from app.models import (
    Complaint,
    ComplaintStatus,
    ComplaintTargetType,
    ModerationDecision,
    ModerationLogEntry,
)
from app.moderation import errors
from app.moderation.validation import ComplaintDecision, ComplaintDecisionKind

logger = logging.getLogger(__name__)

OPEN_STATUSES: tuple[ComplaintStatus, ...] = ("new", "extra_check")

# решение модератора -> статус жалобы и решение в журнале (data-model.md, moderation_log)
NEW_STATUS: dict[ComplaintDecisionKind, ComplaintStatus] = {
    "confirm": "true",
    "reject": "false",
    "extra_check": "extra_check",
}
LOG_DECISION: dict[ComplaintDecisionKind, ModerationDecision] = {
    "confirm": "confirmed",
    "reject": "rejected",
    "extra_check": "extra_check",
}


async def list_queue(
    db: AsyncSession,
    *,
    statuses: list[ComplaintStatus],
    target_type: ComplaintTargetType | None,
    target_id: uuid.UUID | None,
    page: int,
    size: int,
) -> tuple[list[Complaint], int]:
    """Жалобы для модератора, старые первыми: первой рассматривается та, что ждёт дольше."""
    conditions: list[ColumnElement[bool]] = [Complaint.status.in_(statuses)]
    if target_type is not None:
        conditions.append(Complaint.target_type == target_type)
    if target_id is not None:
        conditions.append(Complaint.target_id == target_id)

    total = await db.scalar(select(func.count()).select_from(Complaint).where(*conditions))
    rows = await db.scalars(
        select(Complaint)
        .where(*conditions)
        .order_by(Complaint.created_at, Complaint.id)
        .offset((page - 1) * size)
        .limit(size)
    )
    return list(rows), total or 0


async def get(db: AsyncSession, complaint_id: uuid.UUID) -> Complaint:
    complaint = await db.get(Complaint, complaint_id)
    if complaint is None:
        raise complaint_errors.complaint_not_found()
    return complaint


async def snapshot(events: EventsClient, complaint: Complaint) -> TargetSnapshot | None:
    """Текст объекта на момент подачи (#18107, шаг 4.3).

    Если events-service не ответил, карточка открывается без текста: причина и комментарий
    автора всё равно нужны модератору (OpenAPI Moderation, GET /v1/moderation/complaints/{id}).
    """
    try:
        return await events.version(
            complaint.target_type, complaint.target_id, complaint.target_version_id
        )
    except EventsUnavailable:
        logger.warning("Карточка жалобы %s открыта без текста объекта", complaint.id)
        return None


async def decide(
    db: AsyncSession, moderator_id: uuid.UUID, complaint_id: uuid.UUID, decision: ComplaintDecision
) -> Complaint:
    """Сохраняет решение, запись журнала и событие ComplaintResolved одной транзакцией.

    Строка жалобы блокируется до коммита: второй модератор дождётся первого и получит 409.
    На дополнительную проверку отправляется только новая жалоба; confirm и reject закрывают
    жалобу и публикуют ComplaintResolved, автор видит результат в «моих жалобах» (#18121).
    """
    complaint = await db.scalar(
        select(Complaint).where(Complaint.id == complaint_id).with_for_update()
    )
    if complaint is None:
        raise complaint_errors.complaint_not_found()
    if complaint.status not in OPEN_STATUSES or (
        decision.kind == "extra_check" and complaint.status == "extra_check"
    ):
        raise errors.complaint_already_processed()

    now = datetime.now(UTC)
    complaint.status = NEW_STATUS[decision.kind]
    complaint.moderator_comment = decision.comment
    complaint.processed_by = moderator_id
    complaint.processed_at = now
    log_decision = LOG_DECISION[decision.kind]
    db.add(
        ModerationLogEntry(
            moderator_id=moderator_id,
            action_type="complaint",
            object_id=complaint.id,
            decision=log_decision,
            comment=decision.comment,
        )
    )
    if log_decision in ("confirmed", "rejected"):
        enqueue_event(
            db,
            ComplaintResolved(
                complaint_id=complaint.id,
                target_type=complaint.target_type,
                target_id=complaint.target_id,
                target_version_id=complaint.target_version_id,
                author_user_id=complaint.author_user_id,
                decision=log_decision,
                moderator_comment=decision.comment,
                processed_by=moderator_id,
                processed_at=now,
            ),
        )
    await db.commit()
    return complaint
