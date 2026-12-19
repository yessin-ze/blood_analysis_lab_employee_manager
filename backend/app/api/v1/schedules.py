from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.api.deps import get_optional_admin_session, require_admin
from app.db.session import get_db
from app.models import domain as dbm
from app.models.auth import AdminSession
from app.schemas import api as dto
from app.services.exceptions import NotFoundError, ValidationError
from app.services.scheduler_service import SchedulerService

router = APIRouter(prefix="/schedules", tags=["Schedules & Settings"])


def _load_run(db: Session, run_id: int) -> dbm.ScheduleRun:
    run = db.scalar(
        select(dbm.ScheduleRun)
        .options(selectinload(dbm.ScheduleRun.assignments))
        .where(dbm.ScheduleRun.id == run_id)
    )
    if run is None:
        raise NotFoundError(f"ScheduleRun {run_id} not found.")
    return run


@router.get(
    "/settings",
    response_model=dto.LabSettingsRead,
    dependencies=[Depends(require_admin)],
)
def get_lab_settings(db: Session = Depends(get_db)) -> dbm.LabSettings:
    settings = db.get(dbm.LabSettings, 1)
    if settings is None:
        raise NotFoundError("LabSettings row (id=1) not found.")
    return settings


@router.patch(
    "/settings",
    response_model=dto.LabSettingsRead,
    dependencies=[Depends(require_admin)],
)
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
def list_schedule_runs(
    admin_session: AdminSession | None = Depends(get_optional_admin_session),
    db: Session = Depends(get_db),
) -> list[dbm.ScheduleRun]:
    stmt = select(dbm.ScheduleRun).order_by(dbm.ScheduleRun.created_at.desc())
    if admin_session is None:
        stmt = stmt.where(dbm.ScheduleRun.status == dbm.ScheduleRunStatus.PUBLISHED)
    return list(db.scalars(stmt).all())


@router.get("/{run_id}", response_model=dto.ScheduleRunDetail)
def get_schedule_run(
    run_id: int,
    admin_session: AdminSession | None = Depends(get_optional_admin_session),
    db: Session = Depends(get_db),
) -> dto.ScheduleRunDetail:
    run = _load_run(db, run_id)
    if admin_session is None and run.status != dbm.ScheduleRunStatus.PUBLISHED:
        # Return 404 (not 403) so unauthenticated users cannot enumerate draft run IDs
        raise NotFoundError(f"ScheduleRun {run_id} not found.")

    detail = dto.ScheduleRunDetail.model_validate(run)
    if admin_session is None:
        # Never expose solver conflict alerts (which may cite incompatible staff pairs)
        return detail.model_copy(update={"relaxed_rules_json": []})
    return detail


@router.post(
    "/generate",
    response_model=dto.ScheduleRunDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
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
    return _load_run(db, run.id)


@router.post(
    "/{run_id}/resolve",
    response_model=dto.ScheduleRunDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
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
    return _load_run(db, repaired.id)


@router.post(
    "/{run_id}/publish",
    response_model=dto.ScheduleRunDetail,
    dependencies=[Depends(require_admin)],
)
def publish_schedule(run_id: int, db: Session = Depends(get_db)) -> dbm.ScheduleRun:
    service = SchedulerService(db)
    published = service.publish_run(run_id=run_id)
    return _load_run(db, published.id)