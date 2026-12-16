from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ENUM, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.session import Base


# =============================================================================
# 1. PYTHON & POSTGRESQL ENUM DEFINITIONS (13 TYPES)
# =============================================================================


class StaffRole(str, Enum):
    MORNING = "MORNING"
    NIGHT = "NIGHT"


class RelationType(str, Enum):
    PREFERRED_NIGHT_PAIR = "PREFERRED_NIGHT_PAIR"
    INCOMPATIBLE = "INCOMPATIBLE"


class AbsenceType(str, Enum):
    VACATION = "VACATION"
    SICK = "SICK"
    RH_TAKEN = "RH_TAKEN"
    OTHER = "OTHER"


class DayType(str, Enum):
    WEEKDAY = "WEEKDAY"
    SUNDAY = "SUNDAY"
    NORMAL_HOLIDAY = "NORMAL_HOLIDAY"
    SPECIAL_HOLIDAY = "SPECIAL_HOLIDAY"


class ShiftType(str, Enum):
    MORNING = "MORNING"
    NOON = "NOON"
    NIGHT = "NIGHT"


class CycleType(str, Enum):
    NOON = "NOON"
    NIGHT_REPLACEMENT = "NIGHT_REPLACEMENT"
    SUNDAY_MORNING = "SUNDAY_MORNING"
    SUNDAY_NOON = "SUNDAY_NOON"
    NORMAL_HOLIDAY = "NORMAL_HOLIDAY"
    SPECIAL_HOLIDAY = "SPECIAL_HOLIDAY"


class QueueStatus(str, Enum):
    READY = "READY"
    DEFERRED = "DEFERRED"
    ACTIVE = "ACTIVE"


class TurnStatus(str, Enum):
    ACTIVE = "ACTIVE"
    COMPLETED = "COMPLETED"
    INTERRUPTED = "INTERRUPTED"


class AssignmentOrigin(str, Enum):
    DEDICATED = "DEDICATED"
    AUTO_CYCLE = "AUTO_CYCLE"
    SUBSTITUTION = "SUBSTITUTION"
    PERMUTATION = "PERMUTATION"
    MANUAL = "MANUAL"


class SwapType(str, Enum):
    SUBSTITUTION = "SUBSTITUTION"
    PERMUTATION = "PERMUTATION"


class ScheduleRunStatus(str, Enum):
    DRAFT = "DRAFT"
    PUBLISHED = "PUBLISHED"
    ARCHIVED = "ARCHIVED"


class CompensationType(str, Enum):
    RH_DAY = "RH_DAY"
    HOLIDAY_PAY = "HOLIDAY_PAY"


class LedgerStatus(str, Enum):
    EARNED = "EARNED"
    SETTLED = "SETTLED"


def _pg_enum(enum_cls: type[Enum], pg_name: str) -> ENUM:
    return ENUM(enum_cls, name=pg_name, create_type=False)


# =============================================================================
# 2. STAFF, COUPLES, RELATIONS & ABSENCES
# =============================================================================


class Staff(Base):
    __tablename__ = "staff"
    __table_args__ = (
        CheckConstraint("left_at IS NULL OR left_at >= joined_at", name="chk_staff_dates"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    role: Mapped[StaffRole] = mapped_column(_pg_enum(StaffRole, "staff_role"), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("TRUE")
    )
    joined_at: Mapped[date] = mapped_column(
        Date, nullable=False, server_default=func.current_date()
    )
    left_at: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    absences: Mapped[list[Absence]] = relationship(back_populates="staff")
    night_turn_blocks: Mapped[list[NightTurnBlock]] = relationship(back_populates="staff")
    shift_assignments: Mapped[list[ShiftAssignment]] = relationship(back_populates="staff")
    compensation_entries: Mapped[list[CompensationLedger]] = relationship(back_populates="staff")


class NoonCouple(Base):
    __tablename__ = "noon_couples"
    __table_args__ = (
        CheckConstraint(
            "member_b_id IS NULL OR member_a_id <> member_b_id",
            name="chk_distinct_couple",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    member_a_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("staff.id"), nullable=False)
    member_b_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("staff.id"), nullable=True
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("TRUE")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    member_a: Mapped[Staff] = relationship(foreign_keys=[member_a_id])
    member_b: Mapped[Staff | None] = relationship(foreign_keys=[member_b_id])


class StaffRelation(Base):
    __tablename__ = "staff_relations"
    __table_args__ = (
        CheckConstraint("staff_a_id < staff_b_id", name="chk_canonical_pair"),
        UniqueConstraint("staff_a_id", "staff_b_id", "relation_type", name="uq_staff_relation"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    staff_a_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("staff.id"), nullable=False)
    staff_b_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("staff.id"), nullable=False)
    relation_type: Mapped[RelationType] = mapped_column(
        _pg_enum(RelationType, "relation_type"), nullable=False
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("TRUE")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    staff_a: Mapped[Staff] = relationship(foreign_keys=[staff_a_id])
    staff_b: Mapped[Staff] = relationship(foreign_keys=[staff_b_id])


class Absence(Base):
    __tablename__ = "absences"
    __table_args__ = (
        CheckConstraint("end_date >= start_date", name="chk_absence_range"),
        Index("idx_absences_staff_dates", "staff_id", "start_date", "end_date"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    staff_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("staff.id"), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    absence_type: Mapped[AbsenceType] = mapped_column(
        _pg_enum(AbsenceType, "absence_type"), nullable=False
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    staff: Mapped[Staff] = relationship(back_populates="absences")


# =============================================================================
# 3. CALENDAR & HOLIDAYS
# =============================================================================


class SpecialHoliday(Base):
    __tablename__ = "special_holidays"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)

    calendar_days: Mapped[list[CalendarDay]] = relationship(back_populates="special_holiday")
    rotation_cycle: Mapped[RotationCycle | None] = relationship(
        back_populates="special_holiday", uselist=False
    )


class CalendarDay(Base):
    __tablename__ = "calendar_days"
    __table_args__ = (
        CheckConstraint(
            "(day_type = 'SPECIAL_HOLIDAY' AND special_holiday_id IS NOT NULL) OR "
            "(day_type <> 'SPECIAL_HOLIDAY' AND special_holiday_id IS NULL)",
            name="chk_special_holiday_ref",
        ),
    )

    calendar_date: Mapped[date] = mapped_column(Date, primary_key=True)
    day_type: Mapped[DayType] = mapped_column(_pg_enum(DayType, "day_type"), nullable=False)
    special_holiday_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("special_holidays.id"), nullable=True
    )
    notes: Mapped[str | None] = mapped_column(String(200), nullable=True)

    special_holiday: Mapped[SpecialHoliday | None] = relationship(back_populates="calendar_days")


# =============================================================================
# 4. PERSISTENT ROTATION QUEUES
# =============================================================================


class RotationCycle(Base):
    __tablename__ = "rotation_cycles"
    __table_args__ = (
        CheckConstraint(
            "(cycle_type = 'SPECIAL_HOLIDAY' AND special_holiday_id IS NOT NULL) OR "
            "(cycle_type <> 'SPECIAL_HOLIDAY' AND special_holiday_id IS NULL)",
            name="chk_cycle_special_holiday",
        ),
        Index(
            "uq_standard_cycle",
            "cycle_type",
            unique=True,
            postgresql_where=text("special_holiday_id IS NULL"),
        ),
        Index(
            "uq_special_holiday_cycle",
            "special_holiday_id",
            unique=True,
            postgresql_where=text("special_holiday_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    cycle_type: Mapped[CycleType] = mapped_column(
        _pg_enum(CycleType, "cycle_type"), nullable=False
    )
    special_holiday_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("special_holidays.id"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)

    special_holiday: Mapped[SpecialHoliday | None] = relationship(back_populates="rotation_cycle")
    queue_entries: Mapped[list[CycleQueueEntry]] = relationship(
        back_populates="cycle", cascade="all, delete-orphan"
    )


class CycleQueueEntry(Base):
    __tablename__ = "cycle_queue_entries"
    __table_args__ = (
        CheckConstraint(
            "((staff_id IS NOT NULL)::INT + (noon_couple_id IS NOT NULL)::INT) = 1",
            name="chk_exactly_one_entity",
        ),
        CheckConstraint(
            "(status = 'DEFERRED' AND deferred_since IS NOT NULL) OR (status <> 'DEFERRED')",
            name="chk_deferred_timestamp",
        ),
        Index(
            "uq_cycle_staff",
            "cycle_id",
            "staff_id",
            unique=True,
            postgresql_where=text("staff_id IS NOT NULL"),
        ),
        Index(
            "uq_cycle_couple",
            "cycle_id",
            "noon_couple_id",
            unique=True,
            postgresql_where=text("noon_couple_id IS NOT NULL"),
        ),
        Index(
            "idx_cycle_priority",
            "cycle_id",
            "is_active",
            "status",
            "deferred_since",
            "rank_order",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    cycle_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("rotation_cycles.id"), nullable=False
    )
    staff_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("staff.id"), nullable=True
    )
    noon_couple_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("noon_couples.id"), nullable=True
    )
    rank_order: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[QueueStatus] = mapped_column(
        _pg_enum(QueueStatus, "queue_status"),
        nullable=False,
        default=QueueStatus.READY,
        server_default=text("'READY'"),
    )
    deferred_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_served_at: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("TRUE")
    )

    cycle: Mapped[RotationCycle] = relationship(back_populates="queue_entries")
    staff: Mapped[Staff | None] = relationship()
    noon_couple: Mapped[NoonCouple | None] = relationship()


# =============================================================================
# 5. SCHEDULING, NIGHT TURNS & SWAPS
# =============================================================================


class ScheduleRun(Base):
    __tablename__ = "schedule_runs"
    __table_args__ = (
        CheckConstraint("end_date >= start_date", name="chk_schedule_range"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[ScheduleRunStatus] = mapped_column(
        _pg_enum(ScheduleRunStatus, "schedule_run_status"),
        nullable=False,
        default=ScheduleRunStatus.DRAFT,
        server_default=text("'DRAFT'"),
    )
    solver_status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    objective_score: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    relaxed_rules_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    assignments: Mapped[list[ShiftAssignment]] = relationship(
        back_populates="schedule_run", cascade="all, delete-orphan"
    )


class NightTurnBlock(Base):
    __tablename__ = "night_turn_blocks"
    __table_args__ = (
        CheckConstraint("target_nights > 0", name="chk_target_nights_pos"),
        CheckConstraint("completed_nights >= 0", name="chk_completed_nights_nonneg"),
        CheckConstraint("morning_excuse_until >= start_date", name="chk_turn_excuse_date"),
        Index("idx_night_turns_staff_status", "staff_id", "status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    staff_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("staff.id"), nullable=False)
    target_nights: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=3, server_default=text("3")
    )
    completed_nights: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default=text("0")
    )
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    morning_excuse_until: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[TurnStatus] = mapped_column(
        _pg_enum(TurnStatus, "turn_status"),
        nullable=False,
        default=TurnStatus.ACTIVE,
        server_default=text("'ACTIVE'"),
    )

    staff: Mapped[Staff] = relationship(back_populates="night_turn_blocks")
    assignments: Mapped[list[ShiftAssignment]] = relationship(back_populates="night_turn_block")


class ShiftAssignment(Base):
    __tablename__ = "shift_assignments"
    __table_args__ = (
        UniqueConstraint(
            "schedule_run_id",
            "shift_date",
            "shift_type",
            "staff_id",
            name="uq_staff_shift_slot",
        ),
        Index("idx_assignments_date_shift", "shift_date", "shift_type"),
        Index("idx_assignments_staff_date", "staff_id", "shift_date"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    schedule_run_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("schedule_runs.id"), nullable=False
    )
    shift_date: Mapped[date] = mapped_column(Date, nullable=False)
    shift_type: Mapped[ShiftType] = mapped_column(
        _pg_enum(ShiftType, "shift_type"), nullable=False
    )
    staff_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("staff.id"), nullable=False)
    night_turn_block_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("night_turn_blocks.id"), nullable=True
    )
    origin: Mapped[AssignmentOrigin] = mapped_column(
        _pg_enum(AssignmentOrigin, "assignment_origin"), nullable=False
    )
    is_locked: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("FALSE")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    schedule_run: Mapped[ScheduleRun] = relationship(back_populates="assignments")
    staff: Mapped[Staff] = relationship(back_populates="shift_assignments")
    night_turn_block: Mapped[NightTurnBlock | None] = relationship(back_populates="assignments")
    compensation_entries: Mapped[list[CompensationLedger]] = relationship(
        back_populates="shift_assignment"
    )


class ShiftSwap(Base):
    __tablename__ = "shift_swaps"
    __table_args__ = (
        CheckConstraint("from_staff_id <> to_staff_id", name="chk_swap_distinct_staff"),
        CheckConstraint(
            "(swap_type = 'PERMUTATION' AND paired_assignment_id IS NOT NULL) OR "
            "(swap_type = 'SUBSTITUTION' AND paired_assignment_id IS NULL)",
            name="chk_permutation_pair",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    swap_type: Mapped[SwapType] = mapped_column(_pg_enum(SwapType, "swap_type"), nullable=False)
    original_assignment_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("shift_assignments.id"), nullable=False
    )
    from_staff_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("staff.id"), nullable=False)
    to_staff_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("staff.id"), nullable=False)
    paired_assignment_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("shift_assignments.id"), nullable=True
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    original_assignment: Mapped[ShiftAssignment] = relationship(
        foreign_keys=[original_assignment_id]
    )
    paired_assignment: Mapped[ShiftAssignment | None] = relationship(
        foreign_keys=[paired_assignment_id]
    )
    from_staff: Mapped[Staff] = relationship(foreign_keys=[from_staff_id])
    to_staff: Mapped[Staff] = relationship(foreign_keys=[to_staff_id])


# =============================================================================
# 6. COMPENSATION LEDGER & SETTINGS
# =============================================================================


class CompensationLedger(Base):
    __tablename__ = "compensation_ledger"
    __table_args__ = (
        UniqueConstraint(
            "shift_assignment_id", "compensation_type", name="uq_assignment_comp"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    staff_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("staff.id"), nullable=False)
    shift_assignment_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("shift_assignments.id"), nullable=False
    )
    shift_date: Mapped[date] = mapped_column(Date, nullable=False)
    compensation_type: Mapped[CompensationType] = mapped_column(
        _pg_enum(CompensationType, "compensation_type"), nullable=False
    )
    units: Mapped[Decimal] = mapped_column(
        Numeric(4, 2), nullable=False, default=Decimal("1.00"), server_default=text("1.00")
    )
    status: Mapped[LedgerStatus] = mapped_column(
        _pg_enum(LedgerStatus, "ledger_status"),
        nullable=False,
        default=LedgerStatus.EARNED,
        server_default=text("'EARNED'"),
    )
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    staff: Mapped[Staff] = relationship(back_populates="compensation_entries")
    shift_assignment: Mapped[ShiftAssignment] = relationship(
        back_populates="compensation_entries"
    )


class LabSettings(Base):
    __tablename__ = "lab_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="chk_lab_settings_singleton"),
        CheckConstraint("night_turn_target_nights > 0", name="chk_target_gt_0"),
        CheckConstraint(
            "night_turn_max_nights >= night_turn_target_nights",
            name="chk_max_gte_target",
        ),
        CheckConstraint("noon_slots_required > 0", name="chk_noon_slots_gt_0"),
        CheckConstraint("night_slots_required > 0", name="chk_night_slots_gt_0"),
        CheckConstraint("sunday_morning_slots > 0", name="chk_sun_m_slots_gt_0"),
        CheckConstraint("sunday_noon_slots > 0", name="chk_sun_n_slots_gt_0"),
    )

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    night_turn_target_nights: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=3, server_default=text("3")
    )
    night_turn_max_nights: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=3, server_default=text("3")
    )
    noon_slots_required: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=2, server_default=text("2")
    )
    night_slots_required: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=2, server_default=text("2")
    )
    sunday_morning_slots: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=2, server_default=text("2")
    )
    sunday_noon_slots: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=2, server_default=text("2")
    )
    tier_weights: Mapped[dict[str, int]] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )