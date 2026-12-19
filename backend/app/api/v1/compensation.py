from __future__ import annotations

import csv
import io
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.api.deps import require_admin
from app.db.session import get_db
from app.models import domain as dbm
from app.schemas import api as dto
from app.services.exceptions import ConflictError, NotFoundError

router = APIRouter(
    prefix="/compensation",
    tags=["Compensation & RH Ledger"],
    dependencies=[Depends(require_admin)],
)


def _csv_safe(value: object) -> str:
    """Prefix spreadsheet formula characters to prevent Excel CSV injection."""
    text = "" if value is None else str(value)
    if text.startswith(("=", "+", "-", "@", "\t", "\r")):
        return f"'{text}"
    return text


@router.get("", response_model=list[dto.CompensationRead])
def list_compensation_entries(
    staff_id: int | None = Query(default=None),
    compensation_type: dbm.CompensationType | None = Query(default=None),
    status_filter: dbm.LedgerStatus | None = Query(default=None, alias="status"),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
) -> list[dbm.CompensationLedger]:
    stmt = select(dbm.CompensationLedger).order_by(
        dbm.CompensationLedger.shift_date.desc(), dbm.CompensationLedger.id.desc()
    )
    if staff_id is not None:
        stmt = stmt.where(dbm.CompensationLedger.staff_id == staff_id)
    if compensation_type is not None:
        stmt = stmt.where(dbm.CompensationLedger.compensation_type == compensation_type)
    if status_filter is not None:
        stmt = stmt.where(dbm.CompensationLedger.status == status_filter)
    if start_date is not None:
        stmt = stmt.where(dbm.CompensationLedger.shift_date >= start_date)
    if end_date is not None:
        stmt = stmt.where(dbm.CompensationLedger.shift_date <= end_date)
    return list(db.scalars(stmt).all())


@router.get("/balances", response_model=list[dto.StaffCompensationBalance])
def get_compensation_balances(
    db: Session = Depends(get_db),
) -> list[dto.StaffCompensationBalance]:
    staff_rows = db.scalars(select(dbm.Staff).order_by(dbm.Staff.id)).all()
    entries = db.scalars(select(dbm.CompensationLedger)).all()

    totals: dict[int, dict[tuple[dbm.CompensationType, dbm.LedgerStatus], Decimal]] = defaultdict(
        lambda: defaultdict(lambda: Decimal("0.00"))
    )
    for e in entries:
        totals[e.staff_id][e.compensation_type, e.status] += e.units

    summaries: list[dto.StaffCompensationBalance] = []
    for s in staff_rows:
        t = totals[s.id]
        rh_earned = t[dbm.CompensationType.RH_DAY, dbm.LedgerStatus.EARNED] + t[
            dbm.CompensationType.RH_DAY, dbm.LedgerStatus.SETTLED
        ]
        rh_settled = t[dbm.CompensationType.RH_DAY, dbm.LedgerStatus.SETTLED]
        hol_earned = t[dbm.CompensationType.HOLIDAY_PAY, dbm.LedgerStatus.EARNED] + t[
            dbm.CompensationType.HOLIDAY_PAY, dbm.LedgerStatus.SETTLED
        ]
        hol_settled = t[dbm.CompensationType.HOLIDAY_PAY, dbm.LedgerStatus.SETTLED]

        summaries.append(
            dto.StaffCompensationBalance(
                staff_id=s.id,
                full_name=s.full_name,
                rh_days_earned=rh_earned,
                rh_days_settled=rh_settled,
                rh_days_balance=rh_earned - rh_settled,
                holiday_pay_earned=hol_earned,
                holiday_pay_settled=hol_settled,
            )
        )
    return summaries


@router.post("/{entry_id}/settle", response_model=dto.CompensationRead)
def settle_compensation_entry(
    entry_id: int,
    payload: dto.CompensationSettleRequest,
    db: Session = Depends(get_db),
) -> dbm.CompensationLedger:
    entry = db.get(dbm.CompensationLedger, entry_id)
    if entry is None:
        raise NotFoundError(f"CompensationLedger entry {entry_id} not found.")
    if entry.status == dbm.LedgerStatus.SETTLED:
        raise ConflictError("Compensation entry is already settled.")

    entry.status = dbm.LedgerStatus.SETTLED
    entry.settled_at = datetime.now(timezone.utc)
    if payload.notes is not None:
        entry.notes = payload.notes

    db.commit()
    db.refresh(entry)
    return entry


@router.get("/export.csv")
def export_compensation_csv(
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    stmt = (
        select(dbm.CompensationLedger)
        .options(selectinload(dbm.CompensationLedger.staff))
        .order_by(dbm.CompensationLedger.shift_date, dbm.CompensationLedger.staff_id)
    )
    if start_date is not None:
        stmt = stmt.where(dbm.CompensationLedger.shift_date >= start_date)
    if end_date is not None:
        stmt = stmt.where(dbm.CompensationLedger.shift_date <= end_date)

    rows = db.scalars(stmt).all()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "entry_id",
            "staff_id",
            "staff_name",
            "shift_date",
            "compensation_type",
            "units",
            "status",
            "settled_at",
            "notes",
        ]
    )
    for r in rows:
        writer.writerow(
            [
                r.id,
                r.staff_id,
                _csv_safe(r.staff.full_name if r.staff else ""),
                r.shift_date.isoformat(),
                r.compensation_type.value,
                f"{r.units:.2f}",
                r.status.value,
                r.settled_at.isoformat() if r.settled_at else "",
                _csv_safe(r.notes or ""),
            ]
        )

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="compensation_report.csv"'},
    )