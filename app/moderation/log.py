"""Журнал действий модерации (#19712): требование #18108."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Application,
    Complaint,
    ModerationActionType,
    ModerationDecision,
    ModerationLogEntry,
)
from app.moderation import errors


@dataclass(frozen=True)
class LogFilter:
    """Фильтры журнала (#18108, п. 5.2), применяются одновременно."""

    action_type: ModerationActionType | None = None
    decision: ModerationDecision | None = None
    moderator_id: uuid.UUID | None = None
    object_id: uuid.UUID | None = None
    since: datetime | None = None
    until: datetime | None = None


def _utc(moment: datetime) -> datetime:
    """Время без часового пояса считаем UTC: так время передаётся во всём API (OpenAPI)."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


async def list_entries(
    db: AsyncSession, log_filter: LogFilter, *, page: int, size: int
) -> tuple[list[ModerationLogEntry], int]:
    """Записи журнала, новые первыми, и их общее число."""
    conditions: list[ColumnElement[bool]] = []
    if log_filter.action_type is not None:
        conditions.append(ModerationLogEntry.action_type == log_filter.action_type)
    if log_filter.decision is not None:
        conditions.append(ModerationLogEntry.decision == log_filter.decision)
    if log_filter.moderator_id is not None:
        conditions.append(ModerationLogEntry.moderator_id == log_filter.moderator_id)
    if log_filter.object_id is not None:
        conditions.append(ModerationLogEntry.object_id == log_filter.object_id)
    if log_filter.since is not None:
        conditions.append(ModerationLogEntry.created_at >= _utc(log_filter.since))
    if log_filter.until is not None:
        conditions.append(ModerationLogEntry.created_at < _utc(log_filter.until))

    total = await db.scalar(select(func.count()).select_from(ModerationLogEntry).where(*conditions))
    rows = await db.scalars(
        select(ModerationLogEntry)
        .where(*conditions)
        .order_by(ModerationLogEntry.created_at.desc(), ModerationLogEntry.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    return list(rows), total or 0


@dataclass(frozen=True)
class LogEntryDetail:
    entry: ModerationLogEntry
    application: Application | None = None
    complaint: Complaint | None = None


async def get_entry(db: AsyncSession, entry_id: uuid.UUID) -> LogEntryDetail:
    """Запись журнала и заявка или жалоба, по которой принято решение (#18108, шаги 4.6-4.7)."""
    entry = await db.get(ModerationLogEntry, entry_id)
    if entry is None:
        raise errors.log_entry_not_found()
    if entry.action_type == "application":
        return LogEntryDetail(entry, application=await db.get(Application, entry.object_id))
    return LogEntryDetail(entry, complaint=await db.get(Complaint, entry.object_id))
