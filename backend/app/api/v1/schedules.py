from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.db.session import get_db
from app.models import domain as dbm
from app.schemas import api as dto
from app.services.exceptions import NotFoundError, ValidationError
from app.services.scheduler_service import SchedulerService

router = APIRouter(prefix="/schedules", tags=["Schedules & Settings"])


@router.get("/settings", response_model=dto.LabSettingsRead)
def get_lab_settings(db: Session = Depends(get_db)) -> dbm.LabSettings:
    settings = db.get(dbm.LabSettings, 1)
    if settings is None:
        raise NotFoundError("LabSettings row (id=1) not found.")
    return settings


@router.patch("/settings", response_model=dto.LabSettingsRead)
def update_lab_settings(
    payload: dto.LabSettingsUpdate,
    db: Session = Depends(get_db),
) -> dbm.LabSettings:
    settings = db.get(dbm.LabSettings, 1)
    if settings is None:
        raise NotFoundError("LabSettings row (id=1) not found.")

    target = payload.night_turn_target_nights or settings.night_turn_target_nights
    maximum = payload.night_turn_max_nights or settings.night_turn_max_nights
    if maximum < target:
        raise ValidationError("night_turn_max_nights must be >= night_turn_target_nights.")

    for field_name in (
        "night_turn_target_nights",
        "night_turn_max_nights",
        "noon_slots_required",
        "night_slots_required",
        "sunday_morning_slots",
        "sunday_noon_slots",
    ):
        val = getattr(payload, field_name)
        if val is not None:
            setattr(settings, field_name, val)

    if payload.tier_weights is not None:
        merged = dict(settings.tier_weights or {})
        merged.update(payload.tier_weights)
        settings.tier_weights = merged

    db.commit()
    db.refresh(settings)
    return settings


@router.get("", response_model=list[dto.ScheduleRunSummary])
def list_schedule_runs(db: Session = Depends(get_db)) -> list[dbm.ScheduleRun]:
    return list(
        db.scalars(select(dbm.ScheduleRun).order_by(dbm.ScheduleRun.created_at.desc())).all()
    )


@router.get("/{run_id}", response_model=dto.ScheduleRunDetail)
def get_schedule_run(run_id: int, db: Session = Depends(get_db)) -> dbm.ScheduleRun:
    run = db.scalar(
        select(dbm.ScheduleRun)
        .options(selectinload(dbm.ScheduleRun.assignments))
        .where(dbm.ScheduleRun.id == run_id)
    )
    if run is None:
        raise NotFoundError(f"ScheduleRun {run_id} not found.")
    return run


@router.post(
    "/generate",
    response_model=dto.ScheduleRunDetail,
    status_code=status.HTTP_201_CREATED,
)
def generate_schedule(
    payload: dto.ScheduleGenerateRequest,
    db: Session = Depends(get_db),
) -> dbm.ScheduleRun:
    service = SchedulerService(db)
    run = service.generate_draft(
        start_date=payload.start_date,
        end_date=payload.end_date,
        time_limit_seconds=payload.time_limit_seconds,
    )
    return get_schedule_run(run.id, db)


@router.post(
    "/{run_id}/resolve",
    response_model=dto.ScheduleRunDetail,
    status_code=status.HTTP_201_CREATED,
)
def resolve_schedule(
    run_id: int,
    payload: dto.ScheduleResolveRequest,
    db: Session = Depends(get_db),
) -> dbm.ScheduleRun:
    service = SchedulerService(db)
    repaired = service.resolve_run(
        run_id=run_id,
        from_date=payload.from_date,
        time_limit_seconds=payload.time_limit_seconds,
    )
    return get_schedule_run(repaired.id, db)


@router.post("/{run_id}/publish", response_model=dto.ScheduleRunDetail)
def publish_schedule(run_id: int, db: Session = Depends(get_db)) -> dbm.ScheduleRun:
    service = SchedulerService(db)
    published = service.publish_run(run_id=run_id)
    return get_schedule_run(published.id, db)