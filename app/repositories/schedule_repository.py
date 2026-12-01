from __future__ import annotations

import uuid
from datetime import date, time

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.models.schedule import MasterWorkingHours, ScheduleException


class ScheduleRepository:
    def __init__(self, db: Session):
        self.db = db

    def list_working_hours(
        self, tenant_id: uuid.UUID, master_id: uuid.UUID | None, weekday: int
    ) -> list[MasterWorkingHours]:
        stmt = select(MasterWorkingHours).where(
            MasterWorkingHours.tenant_id == tenant_id,
            MasterWorkingHours.weekday == weekday,
            MasterWorkingHours.is_working.is_(True),
            or_(
                MasterWorkingHours.master_id == master_id,
                MasterWorkingHours.master_id.is_(None),
            ),
        )
        return list(self.db.scalars(stmt).all())

    def has_any_working_hours(self, tenant_id: uuid.UUID, master_id: uuid.UUID | None) -> bool:
        stmt = select(MasterWorkingHours.id).where(
            MasterWorkingHours.tenant_id == tenant_id,
            MasterWorkingHours.is_working.is_(True),
        )
        if master_id is not None:
            stmt = stmt.where(
                or_(
                    MasterWorkingHours.master_id == master_id,
                    MasterWorkingHours.master_id.is_(None),
                )
            )
        return self.db.scalar(stmt.limit(1)) is not None

    def has_schedule_configured(self, tenant_id: uuid.UUID, master_id: uuid.UUID | None) -> bool:
        """True when any weekly rows exist, even if all are `is_working=False`.

        Used to distinguish "no schedule configured" (fallback window) from
        "configured but closed on this weekday".
        """
        stmt = select(MasterWorkingHours.id).where(MasterWorkingHours.tenant_id == tenant_id)
        if master_id is not None:
            stmt = stmt.where(
                or_(
                    MasterWorkingHours.master_id == master_id,
                    MasterWorkingHours.master_id.is_(None),
                )
            )
        return self.db.scalar(stmt.limit(1)) is not None

    def list_weekly_hours_for_master(self, tenant_id: uuid.UUID, master_id: uuid.UUID) -> list[MasterWorkingHours]:
        stmt = (
            select(MasterWorkingHours)
            .where(MasterWorkingHours.tenant_id == tenant_id, MasterWorkingHours.master_id == master_id)
            .order_by(MasterWorkingHours.weekday, MasterWorkingHours.start_time)
        )
        return list(self.db.scalars(stmt).all())

    def list_exceptions(
        self, tenant_id: uuid.UUID, master_id: uuid.UUID | None, day: date
    ) -> list[ScheduleException]:
        stmt = select(ScheduleException).where(
            ScheduleException.tenant_id == tenant_id,
            ScheduleException.date == day,
            or_(
                ScheduleException.master_id == master_id,
                ScheduleException.master_id.is_(None),
            ),
        )
        return list(self.db.scalars(stmt).all())

    def list_exceptions_for_master(self, tenant_id: uuid.UUID, master_id: uuid.UUID, from_day: date, limit: int = 20) -> list[ScheduleException]:
        stmt = (
            select(ScheduleException)
            .where(
                ScheduleException.tenant_id == tenant_id,
                ScheduleException.master_id == master_id,
                ScheduleException.date >= from_day,
            )
            .order_by(ScheduleException.date, ScheduleException.start_time)
            .limit(limit)
        )
        return list(self.db.scalars(stmt).all())

    def replace_weekly_hours(self, tenant_id: uuid.UUID, master_id: uuid.UUID, rows: list[dict]) -> None:
        self.db.execute(
            delete(MasterWorkingHours).where(
                MasterWorkingHours.tenant_id == tenant_id,
                MasterWorkingHours.master_id == master_id,
            )
        )
        for row in rows:
            self.db.add(MasterWorkingHours(
                tenant_id=tenant_id,
                master_id=master_id,
                weekday=int(row["weekday"]),
                start_time=row["start_time"],
                end_time=row["end_time"],
                is_working=bool(row.get("is_working", True)),
            ))
        self.db.flush()

    def add_exception(self, tenant_id: uuid.UUID, master_id: uuid.UUID, *, day: date, start_time: time, end_time: time, exc_type: str, comment: str | None = None) -> ScheduleException:
        ex = ScheduleException(
            tenant_id=tenant_id,
            master_id=master_id,
            date=day,
            start_time=start_time,
            end_time=end_time,
            type=exc_type,
            comment=comment,
        )
        self.db.add(ex)
        self.db.flush()
        return ex

    def delete_exception(self, tenant_id: uuid.UUID, exception_id: uuid.UUID) -> bool:
        ex = self.db.scalar(select(ScheduleException).where(ScheduleException.tenant_id == tenant_id, ScheduleException.id == exception_id))
        if ex is None:
            return False
        self.db.delete(ex)
        self.db.flush()
        return True
