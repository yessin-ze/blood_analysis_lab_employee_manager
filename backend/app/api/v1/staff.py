from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import require_admin
from app.db.session import get_db
from app.models import domain as dbm
from app.schemas import api as dto
from app.services.exceptions import ConflictError, NotFoundError, ValidationError

router = APIRouter(prefix="/staff", tags=["Staff & Relations"])


def _next_rank(db: Session, cycle_id: int) -> int:
    current_max = db.scalar(
        select(func.coalesce(func.max(dbm.CycleQueueEntry.rank_order), 0)).where(
            dbm.CycleQueueEntry.cycle_id == cycle_id
        )
    )
    return int(current_max or 0) + 10


def _enroll_morning_staff_in_cycles(db: Session, staff_id: int) -> None:
    cycles = db.scalars(
        select(dbm.RotationCycle).where(dbm.RotationCycle.cycle_type != dbm.CycleType.NOON)
    ).all()
    for cyc in cycles:
        existing = db.scalar(
            select(dbm.CycleQueueEntry).where(
                dbm.CycleQueueEntry.cycle_id == cyc.id,
                dbm.CycleQueueEntry.staff_id == staff_id,
            )
        )
        if existing is not None:
            existing.is_active = True
            continue
        db.add(
            dbm.CycleQueueEntry(
                cycle_id=cyc.id,
                staff_id=staff_id,
                rank_order=_next_rank(db, cyc.id),
                status=dbm.QueueStatus.READY,
                is_active=True,
            )
        )


def _deactivate_staff_couples(db: Session, staff_id: int) -> None:
    couples = db.scalars(
        select(dbm.NoonCouple).where(
            dbm.NoonCouple.is_active.is_(True),
            (dbm.NoonCouple.member_a_id == staff_id)
            | (dbm.NoonCouple.member_b_id == staff_id),
        )
    ).all()
    for couple in couples:
        couple.is_active = False
        couple_entries = db.scalars(
            select(dbm.CycleQueueEntry).where(
                dbm.CycleQueueEntry.noon_couple_id == couple.id
            )
        ).all()
        for entry in couple_entries:
            entry.is_active = False


@router.get("", response_model=list[dto.StaffRead])
def list_staff(
    active_only: bool = Query(default=True),
    role: dbm.StaffRole | None = Query(default=None),
    db: Session = Depends(get_db),
) -> list[dbm.Staff]:
    stmt = select(dbm.Staff).order_by(dbm.Staff.role, dbm.Staff.id)
    if active_only:
        stmt = stmt.where(dbm.Staff.is_active.is_(True))
    if role is not None:
        stmt = stmt.where(dbm.Staff.role == role)
    return list(db.scalars(stmt).all())


@router.post(
    "",
    response_model=dto.StaffRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
)
def create_staff(payload: dto.StaffCreate, db: Session = Depends(get_db)) -> dbm.Staff:
    member = dbm.Staff(
        full_name=payload.full_name.strip(),
        role=payload.role,
        joined_at=payload.joined_at or date.today(),
        is_active=True,
    )
    db.add(member)
    db.flush()

    if member.role == dbm.StaffRole.MORNING:
        _enroll_morning_staff_in_cycles(db, member.id)

    db.commit()
    db.refresh(member)
    return member


@router.patch(
    "/{staff_id}",
    response_model=dto.StaffRead,
    dependencies=[Depends(require_admin)],
)
def update_staff(
    staff_id: int,
    payload: dto.StaffUpdate,
    db: Session = Depends(get_db),
) -> dbm.Staff:
    member = db.get(dbm.Staff, staff_id)
    if member is None:
        raise NotFoundError(f"Staff {staff_id} not found.")

    if payload.full_name is not None:
        member.full_name = payload.full_name.strip()
    if payload.left_at is not None:
        if payload.left_at < member.joined_at:
            raise ValidationError("left_at cannot be earlier than joined_at.")
        member.left_at = payload.left_at

    if payload.role is not None and payload.role != member.role:
        member.role = payload.role
        if payload.role == dbm.StaffRole.MORNING and member.is_active:
            _enroll_morning_staff_in_cycles(db, member.id)
        elif payload.role == dbm.StaffRole.NIGHT:
            entries = db.scalars(
                select(dbm.CycleQueueEntry).where(dbm.CycleQueueEntry.staff_id == member.id)
            ).all()
            for entry in entries:
                entry.is_active = False
            _deactivate_staff_couples(db, member.id)

    if payload.is_active is not None:
        member.is_active = payload.is_active
        if not payload.is_active and member.left_at is None:
            member.left_at = date.today()
        entries = db.scalars(
            select(dbm.CycleQueueEntry).where(dbm.CycleQueueEntry.staff_id == member.id)
        ).all()
        for entry in entries:
            entry.is_active = payload.is_active and member.role == dbm.StaffRole.MORNING
        if not payload.is_active:
            _deactivate_staff_couples(db, member.id)

    db.commit()
    db.refresh(member)
    return member


# -----------------------------------------------------------------------------
# NOON COUPLES
# -----------------------------------------------------------------------------


@router.get(
    "/couples",
    response_model=list[dto.NoonCoupleRead],
    dependencies=[Depends(require_admin)],
)
def list_noon_couples(
    active_only: bool = Query(default=True),
    db: Session = Depends(get_db),
) -> list[dbm.NoonCouple]:
    stmt = select(dbm.NoonCouple).order_by(dbm.NoonCouple.id)
    if active_only:
        stmt = stmt.where(dbm.NoonCouple.is_active.is_(True))
    return list(db.scalars(stmt).all())


@router.post(
    "/couples",
    response_model=dto.NoonCoupleRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
)
def create_noon_couple(
    payload: dto.NoonCoupleCreate,
    db: Session = Depends(get_db),
) -> dbm.NoonCouple:
    for mid in (payload.member_a_id, payload.member_b_id):
        if mid is None:
            continue
        staff = db.get(dbm.Staff, mid)
        if staff is None or not staff.is_active:
            raise NotFoundError(f"Active staff member {mid} not found.")
        if staff.role != dbm.StaffRole.MORNING:
            raise ValidationError("Noon couples can only contain MORNING staff.")

    couple = dbm.NoonCouple(
        member_a_id=payload.member_a_id,
        member_b_id=payload.member_b_id,
        is_active=True,
    )
    db.add(couple)
    db.flush()

    noon_cycle = db.scalar(
        select(dbm.RotationCycle).where(
            dbm.RotationCycle.cycle_type == dbm.CycleType.NOON,
            dbm.RotationCycle.special_holiday_id.is_(None),
        )
    )
    if noon_cycle is not None:
        db.add(
            dbm.CycleQueueEntry(
                cycle_id=noon_cycle.id,
                noon_couple_id=couple.id,
                rank_order=_next_rank(db, noon_cycle.id),
                status=dbm.QueueStatus.READY,
                is_active=True,
            )
        )

    db.commit()
    db.refresh(couple)
    return couple


@router.delete(
    "/couples/{couple_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_admin)],
)
def deactivate_noon_couple(couple_id: int, db: Session = Depends(get_db)) -> None:
    couple = db.get(dbm.NoonCouple, couple_id)
    if couple is None:
        raise NotFoundError(f"NoonCouple {couple_id} not found.")
    couple.is_active = False
    entries = db.scalars(
        select(dbm.CycleQueueEntry).where(dbm.CycleQueueEntry.noon_couple_id == couple_id)
    ).all()
    for entry in entries:
        entry.is_active = False
    db.commit()


# -----------------------------------------------------------------------------
# INTERPERSONAL RELATIONS (INCOMPATIBLE / PREFERRED_NIGHT_PAIR)
# -----------------------------------------------------------------------------


@router.get(
    "/relations",
    response_model=list[dto.StaffRelationRead],
    dependencies=[Depends(require_admin)],
)
def list_relations(
    active_only: bool = Query(default=True),
    db: Session = Depends(get_db),
) -> list[dbm.StaffRelation]:
    stmt = select(dbm.StaffRelation).order_by(dbm.StaffRelation.id)
    if active_only:
        stmt = stmt.where(dbm.StaffRelation.is_active.is_(True))
    return list(db.scalars(stmt).all())


@router.post(
    "/relations",
    response_model=dto.StaffRelationRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
)
def create_relation(
    payload: dto.StaffRelationCreate,
    db: Session = Depends(get_db),
) -> dbm.StaffRelation:
    a_id, b_id = sorted((payload.staff_a_id, payload.staff_b_id))
    for sid in (a_id, b_id):
        if db.get(dbm.Staff, sid) is None:
            raise NotFoundError(f"Staff {sid} not found.")

    existing = db.scalar(
        select(dbm.StaffRelation).where(
            dbm.StaffRelation.staff_a_id == a_id,
            dbm.StaffRelation.staff_b_id == b_id,
            dbm.StaffRelation.relation_type == payload.relation_type,
        )
    )
    if existing is not None:
        if existing.is_active:
            raise ConflictError("This staff relation already exists.")
        existing.is_active = True
        db.commit()
        db.refresh(existing)
        return existing

    rel = dbm.StaffRelation(
        staff_a_id=a_id,
        staff_b_id=b_id,
        relation_type=payload.relation_type,
        is_active=True,
    )
    db.add(rel)
    db.commit()
    db.refresh(rel)
    return rel


@router.delete(
    "/relations/{relation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_admin)],
)
def deactivate_relation(relation_id: int, db: Session = Depends(get_db)) -> None:
    rel = db.get(dbm.StaffRelation, relation_id)
    if rel is None:
        raise NotFoundError(f"StaffRelation {relation_id} not found.")
    rel.is_active = False
    db.commit()