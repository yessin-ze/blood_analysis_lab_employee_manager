from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import require_admin
from app.db.session import get_db
from app.models import domain as dbm
from app.schemas import api as dto
from app.services.swap_service import SwapService

router = APIRouter(
    prefix="/swaps",
    tags=["Swaps"],
    dependencies=[Depends(require_admin)],
)


@router.get("", response_model=list[dto.ShiftSwapRead])
def list_swaps(db: Session = Depends(get_db)) -> list[dbm.ShiftSwap]:
    return list(
        db.scalars(select(dbm.ShiftSwap).order_by(dbm.ShiftSwap.created_at.desc())).all()
    )


@router.post(
    "/substitution",
    response_model=dto.ShiftSwapRead,
    status_code=status.HTTP_201_CREATED,
)
def create_substitution(
    payload: dto.SubstitutionCreate,
    db: Session = Depends(get_db),
) -> dbm.ShiftSwap:
    return SwapService(db).record_substitution(
        assignment_id=payload.assignment_id,
        to_staff_id=payload.to_staff_id,
        reason=payload.reason,
    )


@router.post(
    "/permutation",
    response_model=dto.ShiftSwapRead,
    status_code=status.HTTP_201_CREATED,
)
def create_permutation(
    payload: dto.PermutationCreate,
    db: Session = Depends(get_db),
) -> dbm.ShiftSwap:
    return SwapService(db).record_permutation(
        assignment_a_id=payload.assignment_a_id,
        assignment_b_id=payload.assignment_b_id,
        reason=payload.reason,
    )