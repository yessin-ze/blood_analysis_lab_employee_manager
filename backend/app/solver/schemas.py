from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum


class StaffRole(str, Enum):
    MORNING = "MORNING"
    NIGHT = "NIGHT"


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


class CompensationType(str, Enum):
    RH_DAY = "RH_DAY"
    HOLIDAY_PAY = "HOLIDAY_PAY"


@dataclass(frozen=True)
class TierWeights:
    """Penalty weights synced with lab_settings.tier_weights."""

    tier0_coverage_gap: int = 10_000_000
    tier1_consecutive_night: int = 100_000
    tier1_exceed_max_nights: int = 80_000
    tier1_noon_night_overlap: int = 40_000
    tier2_incomplete_turn: int = 10_000
    tier3_incompatible_pair: int = 5_000
    tier2_queue_order_deviation: int = 500
    tier4_split_preferred_pair: int = 100
    tier4_non_compact_turn: int = 50
    resolve_schedule_churn: int = 20


@dataclass(frozen=True)
class LabConfig:
    night_turn_target_nights: int = 3
    night_turn_max_nights: int = 3
    noon_slots_required: int = 2
    night_slots_required: int = 2
    sunday_morning_slots: int = 2
    sunday_noon_slots: int = 2
    holiday_morning_slots: int = 2
    holiday_noon_slots: int = 2
    tier_weights: TierWeights = field(default_factory=TierWeights)


@dataclass(frozen=True)
class StaffMember:
    id: int
    full_name: str
    role: StaffRole
    is_active: bool = True


@dataclass(frozen=True)
class NoonCouple:
    id: int
    member_a_id: int
    member_b_id: int | None = None
    is_active: bool = True

    @property
    def member_ids(self) -> tuple[int, ...]:
        if self.member_b_id is None:
            return (self.member_a_id,)
        return (self.member_a_id, self.member_b_id)


@dataclass(frozen=True)
class QueueEntry:
    """Represents one row in cycle_queue_entries."""

    entity_id: int  # staff_id for individual cycles, noon_couple_id for NOON cycle
    rank_order: int
    status: QueueStatus = QueueStatus.READY
    deferred_since: datetime | None = None


@dataclass(frozen=True)
class ExistingNightTurn:
    """
    Carry-over state from night_turn_blocks:
    - ACTIVE: mid-turn crossing the previous horizon boundary.
    - INTERRUPTED: paused earlier (e.g., dedicated night staff returned from vacation);
      gets front-of-line priority to finish remaining_nights.
    """

    block_id: int
    staff_id: int
    target_nights: int
    completed_nights: int
    start_date: date
    status: TurnStatus

    @property
    def remaining_nights(self) -> int:
        return max(0, self.target_nights - self.completed_nights)


@dataclass(frozen=True)
class CalendarDayInfo:
    calendar_date: date
    day_type: DayType
    special_holiday_id: int | None = None


@dataclass(frozen=True)
class LockedAssignment:
    shift_date: date
    shift_type: ShiftType
    staff_id: int
    origin: AssignmentOrigin = AssignmentOrigin.MANUAL


@dataclass(frozen=True)
class PreviousAssignment:
    """Published assignment from an earlier run used for mid-month churn minimization."""

    shift_date: date
    shift_type: ShiftType
    staff_id: int


@dataclass(frozen=True)
class SolverInput:
    start_date: date
    end_date: date
    staff: tuple[StaffMember, ...]
    noon_couples: tuple[NoonCouple, ...]
    config: LabConfig = field(default_factory=LabConfig)

    # Calendar overrides; any unlisted date defaults to SUNDAY if weekday()==6 else WEEKDAY
    calendar_days: dict[date, CalendarDayInfo] = field(default_factory=dict)

    # Approved absences as (staff_id, absence_date)
    absences: frozenset[tuple[int, date]] = field(default_factory=frozenset)

    # Interpersonal relations as canonical (staff_a_id, staff_b_id) pairs
    incompatible_pairs: tuple[tuple[int, int], ...] = ()
    preferred_night_pairs: tuple[tuple[int, int], ...] = ()

    # Standard queues keyed by CycleType; special holidays keyed by special_holiday_id
    queues: dict[CycleType, tuple[QueueEntry, ...]] = field(default_factory=dict)
    special_holiday_queues: dict[int, tuple[QueueEntry, ...]] = field(default_factory=dict)

    # Lookback boundary state from the previous published schedule
    history_worked_night_prev_day: frozenset[int] = field(default_factory=frozenset)
    history_morning_night_count_prev_day: int = 0
    existing_night_turns: tuple[ExistingNightTurn, ...] = ()

    # Exact recency dates from published schedules before start_date (for boundary cooldowns)
    history_last_night_date: dict[int, date] = field(default_factory=dict)
    history_last_noon_date: dict[int, date] = field(default_factory=dict)
    history_last_sunday_date: dict[int, date] = field(default_factory=dict)

    # Rolling workload totals from published schedules (e.g. last 30-60 days)
    history_night_shifts_count: dict[int, int] = field(default_factory=dict)
    history_noon_weeks_count: dict[int, int] = field(default_factory=dict)
    history_sunday_morning_count: dict[int, int] = field(default_factory=dict)
    history_sunday_noon_count: dict[int, int] = field(default_factory=dict)

    # Mid-month re-solve constraints
    locked_assignments: tuple[LockedAssignment, ...] = ()
    previous_published_assignments: tuple[PreviousAssignment, ...] = ()


@dataclass(frozen=True)
class RuleViolation:
    tier: int
    code: str
    severity: str  # "CRITICAL" | "HIGH" | "MEDIUM" | "LOW"
    message: str
    weight: int
    shift_date: date | None = None
    shift_type: ShiftType | None = None
    staff_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class PlannedAssignment:
    shift_date: date
    shift_type: ShiftType
    staff_id: int
    origin: AssignmentOrigin
    night_turn_index: int | None = None


@dataclass(frozen=True)
class PlannedNightTurn:
    staff_id: int
    start_date: date
    end_date: date
    morning_excuse_until: date
    nights_worked_in_horizon: int
    total_completed_nights: int
    target_nights: int
    status: TurnStatus
    carried_from_block_id: int | None = None


@dataclass(frozen=True)
class PlannedCompensation:
    staff_id: int
    shift_date: date
    shift_type: ShiftType
    compensation_type: CompensationType
    units: float = 1.0


@dataclass(frozen=True)
class SolverOutput:
    status: str
    objective_value: int | None
    solve_time_ms: float
    assignments: tuple[PlannedAssignment, ...] = ()
    night_turns: tuple[PlannedNightTurn, ...] = ()
    weekly_noon_couples: dict[tuple[int, int], int] = field(default_factory=dict)
    compensation_events: tuple[PlannedCompensation, ...] = ()
    relaxed_rules: tuple[RuleViolation, ...] = ()