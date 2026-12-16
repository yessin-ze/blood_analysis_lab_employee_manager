from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.domain import (
    AbsenceType,
    AssignmentOrigin,
    CompensationType,
    DayType,
    LedgerStatus,
    RelationType,
    ScheduleRunStatus,
    ShiftType,
    StaffRole,
    SwapType,
)


class ORMBase(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# =============================================================================
# STAFF, COUPLES & INTERPERSONAL RELATIONS
# =============================================================================


class StaffCreate(BaseModel):
    full_name: str = Field(min_length=2, max_length=120)
    role: StaffRole
    joined_at: date | None = None


class StaffUpdate(BaseModel):
    full_name: str | None = Field(default=None, min_length=2, max_length=120)
    role: StaffRole | None = None
    is_active: bool | None = None
    left_at: date | None = None


class StaffRead(ORMBase):
    id: int
    full_name: str
    role: StaffRole
    is_active: bool
    joined_at: date
    left_at: date | None
    created_at: datetime


class NoonCoupleCreate(BaseModel):
    member_a_id: int
    member_b_id: int | None = None

    @model_validator(mode="after")
    def _distinct_members(self) -> NoonCoupleCreate:
        if self.member_b_id is not None and self.member_a_id == self.member_b_id:
            raise ValueError("member_a_id and member_b_id must be distinct.")
        return self


class NoonCoupleRead(ORMBase):
    id: int
    member_a_id: int
    member_b_id: int | None
    is_active: bool
    created_at: datetime


class StaffRelationCreate(BaseModel):
    staff_a_id: int
    staff_b_id: int
    relation_type: RelationType

    @model_validator(mode="after")
    def _distinct_staff(self) -> StaffRelationCreate:
        if self.staff_a_id == self.staff_b_id:
            raise ValueError("staff_a_id and staff_b_id must be different staff members.")
        return self


class StaffRelationRead(ORMBase):
    id: int
    staff_a_id: int
    staff_b_id: int
    relation_type: RelationType
    is_active: bool
    created_at: datetime


# =============================================================================
# ABSENCES & CALENDAR HOLIDAYS
# =============================================================================


class AbsenceCreate(BaseModel):
    staff_id: int
    start_date: date
    end_date: date
    absence_type: AbsenceType
    notes: str | None = None

    @model_validator(mode="after")
    def _valid_range(self) -> AbsenceCreate:
        if self.end_date < self.start_date:
            raise ValueError("end_date must be on or after start_date.")
        return self


class AbsenceRead(ORMBase):
    id: int
    staff_id: int
    start_date: date
    end_date: date
    absence_type: AbsenceType
    notes: str | None
    created_at: datetime


class SpecialHolidayCreate(BaseModel):
    code: str = Field(min_length=2, max_length=50)
    name: str = Field(min_length=2, max_length=120)


class SpecialHolidayRead(ORMBase):
    id: int
    code: str
    name: str


class CalendarDayUpsert(BaseModel):
    calendar_date: date
    day_type: DayType
    special_holiday_id: int | None = None
    notes: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _check_special_holiday_ref(self) -> CalendarDayUpsert:
        if self.day_type == DayType.SPECIAL_HOLIDAY and self.special_holiday_id is None:
            raise ValueError("special_holiday_id is required when day_type is SPECIAL_HOLIDAY.")
        if self.day_type != DayType.SPECIAL_HOLIDAY and self.special_holiday_id is not None:
            raise ValueError("special_holiday_id must be null unless day_type is SPECIAL_HOLIDAY.")
        return self


class CalendarDayRead(ORMBase):
    calendar_date: date
    day_type: DayType
    special_holiday_id: int | None
    notes: str | None


# =============================================================================
# SCHEDULES & LAB SETTINGS
# =============================================================================


class ScheduleGenerateRequest(BaseModel):
    start_date: date
    end_date: date
    time_limit_seconds: float | None = Field(default=None, gt=0, le=120)

    @model_validator(mode="after")
    def _valid_range(self) -> ScheduleGenerateRequest:
        if self.end_date < self.start_date:
            raise ValueError("end_date must be on or after start_date.")
        return self


class ScheduleResolveRequest(BaseModel):
    from_date: date | None = None
    time_limit_seconds: float | None = Field(default=None, gt=0, le=120)


class ShiftAssignmentRead(ORMBase):
    id: int
    schedule_run_id: int
    shift_date: date
    shift_type: ShiftType
    staff_id: int
    night_turn_block_id: int | None
    origin: AssignmentOrigin
    is_locked: bool


class ScheduleRunSummary(ORMBase):
    id: int
    start_date: date
    end_date: date
    status: ScheduleRunStatus
    solver_status: str | None
    objective_score: int | None
    relaxed_rules_json: list[dict[str, Any]]
    created_at: datetime


class ScheduleRunDetail(ScheduleRunSummary):
    assignments: list[ShiftAssignmentRead]


class LabSettingsUpdate(BaseModel):
    night_turn_target_nights: int | None = Field(default=None, ge=1, le=7)
    night_turn_max_nights: int | None = Field(default=None, ge=1, le=7)
    noon_slots_required: int | None = Field(default=None, ge=1, le=10)
    night_slots_required: int | None = Field(default=None, ge=1, le=10)
    sunday_morning_slots: int | None = Field(default=None, ge=1, le=10)
    sunday_noon_slots: int | None = Field(default=None, ge=1, le=10)
    tier_weights: dict[str, int] | None = None


class LabSettingsRead(ORMBase):
    id: int
    night_turn_target_nights: int
    night_turn_max_nights: int
    noon_slots_required: int
    night_slots_required: int
    sunday_morning_slots: int
    sunday_noon_slots: int
    tier_weights: dict[str, int]
    updated_at: datetime


# =============================================================================
# SWAPS & COMPENSATION LEDGER
# =============================================================================


class SubstitutionCreate(BaseModel):
    assignment_id: int
    to_staff_id: int
    reason: str | None = None


class PermutationCreate(BaseModel):
    assignment_a_id: int
    assignment_b_id: int
    reason: str | None = None


class ShiftSwapRead(ORMBase):
    id: int
    swap_type: SwapType
    original_assignment_id: int
    paired_assignment_id: int | None
    from_staff_id: int
    to_staff_id: int
    reason: str | None
    created_at: datetime


class CompensationRead(ORMBase):
    id: int
    staff_id: int
    shift_assignment_id: int
    shift_date: date
    compensation_type: CompensationType
    units: Decimal
    status: LedgerStatus
    settled_at: datetime | None
    notes: str | None
    created_at: datetime


class CompensationSettleRequest(BaseModel):
    notes: str | None = None


class StaffCompensationBalance(BaseModel):
    staff_id: int
    full_name: str
    rh_days_earned: Decimal
    rh_days_settled: Decimal
    rh_days_balance: Decimal
    holiday_pay_earned: Decimal
    holiday_pay_settled: Decimal