from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_optional_admin_session, require_admin
from app.db.session import get_db
from app.models import domain as dbm
from app.models.auth import AdminSession
from app.schemas import api as dto
from app.services.exceptions import ConflictError, NotFoundError

router = APIRouter(tags=["Absences & Calendar"])


@router.get("/absences", response_model=list[dto.AbsenceRead])
def list_absences(
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    staff_id: int | None = Query(default=None),
    admin_session: AdminSession | None = Depends(get_optional_admin_session),
    db: Session = Depends(get_db),
) -> list[dto.AbsenceRead]:
    stmt = select(dbm.Absence).order_by(dbm.Absence.start_date, dbm.Absence.id)
    if start_date is not None:
        stmt = stmt.where(dbm.Absence.end_date >= start_date)
    if end_date is not None:
        stmt = stmt.where(dbm.Absence.start_date <= end_date)
    if staff_id is not None:
        stmt = stmt.where(dbm.Absence.staff_id == staff_id)

    rows = db.scalars(stmt).all()
    if admin_session is not None:
        return [dto.AbsenceRead.model_validate(r) for r in rows]

    # Public LAN view: strip private HR/medical notes without mutating ORM objects
    return [
        dto.AbsenceRead.model_validate(r).model_copy(update={"notes": None})
        for r in rows
    ]


@router.post(
    "/absences",
    response_model=dto.AbsenceRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
)
def create_absence(
    payload: dto.AbsenceCreate,
    db: Session = Depends(get_db),
) -> dbm.Absence:
    staff = db.get(dbm.Staff, payload.staff_id)
    if staff is None:
        raise NotFoundError(f"Staff {payload.staff_id} not found.")

    absence = dbm.Absence(
        staff_id=payload.staff_id,
        start_date=payload.start_date,
        end_date=payload.end_date,
        absence_type=payload.absence_type,
        notes=payload.notes,
    )
    db.add(absence)
    db.commit()
    db.refresh(absence)
    return absence


@router.delete(
    "/absences/{absence_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_admin)],
)
def delete_absence(absence_id: int, db: Session = Depends(get_db)) -> None:
    absence = db.get(dbm.Absence, absence_id)
    if absence is None:
        raise NotFoundError(f"Absence {absence_id} not found.")
    db.delete(absence)
    db.commit()


# -----------------------------------------------------------------------------
# SPECIAL HOLIDAYS & CALENDAR DAY OVERRIDES
# -----------------------------------------------------------------------------


@router.get(
    "/calendar/special-holidays",
    response_model=list[dto.SpecialHolidayRead],
    dependencies=[Depends(require_admin)],
)
def list_special_holidays(db: Session = Depends(get_db)) -> list[dbm.SpecialHoliday]:
    return list(
        db.scalars(select(dbm.SpecialHoliday).order_by(dbm.SpecialHoliday.id)).all()
    )


@router.post(
    "/calendar/special-holidays",
    response_model=dto.SpecialHolidayRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
)
def create_special_holiday(
    payload: dto.SpecialHolidayCreate,
    db: Session = Depends(get_db),
) -> dbm.SpecialHoliday:
    code = payload.code.strip().upper()
    existing = db.scalar(select(dbm.SpecialHoliday).where(dbm.SpecialHoliday.code == code))
    if existing is not None:
        raise ConflictError(f"Special holiday code '{code}' already exists.")

    sh = dbm.SpecialHoliday(code=code, name=payload.name.strip())
    db.add(sh)
    db.flush()

    cycle = dbm.RotationCycle(
        cycle_type=dbm.CycleType.SPECIAL_HOLIDAY,
        special_holiday_id=sh.id,
        name=f"Special Holiday Cycle - {sh.name}",
    )
    db.add(cycle)
    db.flush()

    morning_staff = db.scalars(
        select(dbm.Staff)
        .where(dbm.Staff.is_active.is_(True), dbm.Staff.role == dbm.StaffRole.MORNING)
        .order_by(dbm.Staff.id)
    ).all()
    for idx, staff in enumerate(morning_staff, start=1):
        db.add(
            dbm.CycleQueueEntry(
                cycle_id=cycle.id,
                staff_id=staff.id,
                rank_order=idx * 10,
                status=dbm.QueueStatus.READY,
                is_active=True,
            )
        )

    db.commit()
    db.refresh(sh)
    return sh


@router.get("/calendar/days", response_model=list[dto.CalendarDayRead])
def list_calendar_days(
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
) -> list[dbm.CalendarDay]:
    stmt = select(dbm.CalendarDay).order_by(dbm.CalendarDay.calendar_date)
    if start_date is not None:
        stmt = stmt.where(dbm.CalendarDay.calendar_date >= start_date)
    if end_date is not None:
        stmt = stmt.where(dbm.CalendarDay.calendar_date <= end_date)
    return list(db.scalars(stmt).all())


@router.put(
    "/calendar/days",
    response_model=dto.CalendarDayRead,
    dependencies=[Depends(require_admin)],
)
def upsert_calendar_day(
    payload: dto.CalendarDayUpsert,
    db: Session = Depends(get_db),
) -> dbm.CalendarDay:
    if payload.special_holiday_id is not None:
        if db.get(dbm.SpecialHoliday, payload.special_holiday_id) is None:
            raise NotFoundError(f"SpecialHoliday {payload.special_holiday_id} not found.")

    day = db.get(dbm.CalendarDay, payload.calendar_date)
    if day is None:
        day = dbm.CalendarDay(
            calendar_date=payload.calendar_date,
            day_type=payload.day_type,
            special_holiday_id=payload.special_holiday_id,
            notes=payload.notes,
        )
        db.add(day)
    else:
        day.day_type = payload.day_type
        day.special_holiday_id = payload.special_holiday_id
        day.notes = payload.notes

    db.commit()
    db.refresh(day)
    return day