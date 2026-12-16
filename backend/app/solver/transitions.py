from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone

from app.solver.schemas import (
    AssignmentOrigin,
    CalendarDayInfo,
    CompensationType,
    CycleType,
    DayType,
    PlannedCompensation,
    QueueEntry,
    QueueStatus,
    ShiftType,
    SolverInput,
    SolverOutput,
    StaffRole,
    TurnStatus,
)


@dataclass(frozen=True)
class UpdatedQueueEntry:
    entity_id: int
    rank_order: int
    status: QueueStatus
    deferred_since: datetime | None
    last_served_at: date | None


@dataclass(frozen=True)
class SubstitutionEvent:
    """Represents an approved shift substitution committed within the horizon."""

    cycle_type: CycleType
    original_entity_id: int  # staff_id (or noon_couple_id for NOON cycle)
    substitute_staff_id: int
    shift_date: date
    shift_type: ShiftType
    special_holiday_id: int | None = None


@dataclass(frozen=True)
class PublishTransitionResult:
    updated_queues: dict[CycleType, tuple[UpdatedQueueEntry, ...]]
    updated_special_holiday_queues: dict[int, tuple[UpdatedQueueEntry, ...]]
    substitution_compensations: tuple[PlannedCompensation, ...]


def compute_publish_transitions(
    solver_input: SolverInput,
    solver_output: SolverOutput,
    substitutions: tuple[SubstitutionEvent, ...] = (),
    published_at: datetime | None = None,
) -> PublishTransitionResult:
    """
    Computes deterministic queue updates and substitution compensation credits
    when a DRAFT schedule run transitions to PUBLISHED.
    """
    now = published_at or datetime.now(timezone.utc)
    staff_by_id = {s.id: s for s in solver_input.staff}

    # Map each ISO week in the horizon to its latest date (for couple last_served_at)
    week_last_date: dict[tuple[int, int], date] = {}
    cur = solver_input.start_date
    while cur <= solver_input.end_date:
        iso = cur.isocalendar()
        week_last_date[(iso.year, iso.week)] = cur
        cur = date.fromordinal(cur.toordinal() + 1)

    # Track entities that completed an obligation per standard cycle: entity_id -> served_date
    served_by_cycle: dict[CycleType, dict[int, date]] = defaultdict(dict)
    served_by_special_holiday: dict[int, dict[int, date]] = defaultdict(dict)

    # 1. Completed Morning-to-Night Replacement Turns
    paused_interrupted_staff: set[int] = set()
    for turn in solver_output.night_turns:
        if turn.status == TurnStatus.COMPLETED:
            prev = served_by_cycle[CycleType.NIGHT_REPLACEMENT].get(turn.staff_id)
            if prev is None or turn.end_date > prev:
                served_by_cycle[CycleType.NIGHT_REPLACEMENT][turn.staff_id] = turn.end_date
        elif turn.status == TurnStatus.INTERRUPTED:
            # Keep interrupted staff at their current rank; their night_turn_blocks row
            # grants front-of-line carry-over priority on the next run.
            paused_interrupted_staff.add(turn.staff_id)

    # 2. Mon-Sat Noon Couples
    for week_key, couple_id in solver_output.weekly_noon_couples.items():
        served_dt = week_last_date.get(week_key, solver_input.end_date)
        prev = served_by_cycle[CycleType.NOON].get(couple_id)
        if prev is None or served_dt > prev:
            served_by_cycle[CycleType.NOON][couple_id] = served_dt

    # 3. Sunday & Holiday Shifts
    for assignment in solver_output.assignments:
        # Substitutes do NOT consume their own queue position
        if assignment.origin == AssignmentOrigin.SUBSTITUTION:
            continue

        day_info = _resolve_day_info(assignment.shift_date, solver_input.calendar_days)
        if day_info.day_type == DayType.SUNDAY:
            if assignment.shift_type == ShiftType.MORNING:
                _record_latest(
                    served_by_cycle[CycleType.SUNDAY_MORNING],
                    assignment.staff_id,
                    assignment.shift_date,
                )
            elif assignment.shift_type == ShiftType.NOON:
                _record_latest(
                    served_by_cycle[CycleType.SUNDAY_NOON],
                    assignment.staff_id,
                    assignment.shift_date,
                )

        elif day_info.day_type == DayType.NORMAL_HOLIDAY:
            if assignment.shift_type in (ShiftType.MORNING, ShiftType.NOON):
                _record_latest(
                    served_by_cycle[CycleType.NORMAL_HOLIDAY],
                    assignment.staff_id,
                    assignment.shift_date,
                )

        elif (
            day_info.day_type == DayType.SPECIAL_HOLIDAY
            and day_info.special_holiday_id is not None
        ):
            if assignment.shift_type in (ShiftType.MORNING, ShiftType.NOON):
                _record_latest(
                    served_by_special_holiday[day_info.special_holiday_id],
                    assignment.staff_id,
                    assignment.shift_date,
                )

    # 4. Substitution Accounting:
    # - Clears the original shift-holder's cycle obligation (moves them to back of queue)
    # - Leaves substitute's queue rank untouched and awards RH/Holiday credit
    sub_compensations: list[PlannedCompensation] = []
    for sub in substitutions:
        if sub.cycle_type == CycleType.SPECIAL_HOLIDAY and sub.special_holiday_id is not None:
            _record_latest(
                served_by_special_holiday[sub.special_holiday_id],
                sub.original_entity_id,
                sub.shift_date,
            )
        else:
            _record_latest(
                served_by_cycle[sub.cycle_type],
                sub.original_entity_id,
                sub.shift_date,
            )

        sub_staff = staff_by_id.get(sub.substitute_staff_id)
        day_info = _resolve_day_info(sub.shift_date, solver_input.calendar_days)

        if (
            sub_staff is not None
            and sub_staff.role == StaffRole.MORNING
            and sub.shift_type == ShiftType.NIGHT
            and sub.shift_date.weekday() in (5, 6)
        ):
            sub_compensations.append(
                PlannedCompensation(
                    staff_id=sub.substitute_staff_id,
                    shift_date=sub.shift_date,
                    shift_type=ShiftType.NIGHT,
                    compensation_type=CompensationType.RH_DAY,
                    units=1.0,
                )
            )

        if day_info.day_type in (DayType.NORMAL_HOLIDAY, DayType.SPECIAL_HOLIDAY):
            sub_compensations.append(
                PlannedCompensation(
                    staff_id=sub.substitute_staff_id,
                    shift_date=sub.shift_date,
                    shift_type=sub.shift_type,
                    compensation_type=CompensationType.HOLIDAY_PAY,
                    units=1.0,
                )
            )

    # 5. Recompute each queue's ranks and DEFERRED flags
    updated_queues: dict[CycleType, tuple[UpdatedQueueEntry, ...]] = {}
    for cycle_type, entries in solver_input.queues.items():
        paused = (
            paused_interrupted_staff
            if cycle_type == CycleType.NIGHT_REPLACEMENT
            else frozenset()
        )
        updated_queues[cycle_type] = _advance_queue(
            entries=entries,
            served_map=served_by_cycle.get(cycle_type, {}),
            paused_entity_ids=paused,
            published_at=now,
        )

    updated_special: dict[int, tuple[UpdatedQueueEntry, ...]] = {}
    for sh_id, entries in solver_input.special_holiday_queues.items():
        updated_special[sh_id] = _advance_queue(
            entries=entries,
            served_map=served_by_special_holiday.get(sh_id, {}),
            paused_entity_ids=frozenset(),
            published_at=now,
        )

    return PublishTransitionResult(
        updated_queues=updated_queues,
        updated_special_holiday_queues=updated_special,
        substitution_compensations=tuple(sub_compensations),
    )


def _advance_queue(
    entries: tuple[QueueEntry, ...],
    served_map: dict[int, date],
    paused_entity_ids: set[int] | frozenset[int],
    published_at: datetime,
) -> tuple[UpdatedQueueEntry, ...]:
    if not entries:
        return ()

    max_dt = datetime.max.replace(tzinfo=timezone.utc)

    def effective_priority(entry: QueueEntry) -> tuple[int, datetime, int, int]:
        if entry.status == QueueStatus.DEFERRED:
            ts = entry.deferred_since or max_dt
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            return (0, ts, entry.rank_order, entry.entity_id)
        return (1, max_dt, entry.rank_order, entry.entity_id)

    ordered = sorted(entries, key=effective_priority)
    priority_index = {e.entity_id: idx for idx, e in enumerate(ordered)}

    served_indices = [
        priority_index[eid] for eid in served_map if eid in priority_index
    ]
    if not served_indices:
        return tuple(
            UpdatedQueueEntry(
                entity_id=e.entity_id,
                rank_order=e.rank_order,
                status=e.status,
                deferred_since=e.deferred_since,
                last_served_at=None,
            )
            for e in entries
        )

    max_served_idx = max(served_indices)
    next_rank = max(e.rank_order for e in entries) + 1

    # Rotate served entities to the back in chronological order of service
    served_ordered = sorted(
        (eid for eid in served_map if eid in priority_index),
        key=lambda eid: (served_map[eid], priority_index[eid]),
    )
    new_ranks: dict[int, int] = {}
    for eid in served_ordered:
        new_ranks[eid] = next_rank
        next_rank += 1

    results: list[UpdatedQueueEntry] = []
    for entry in entries:
        eid = entry.entity_id
        if eid in new_ranks:
            results.append(
                UpdatedQueueEntry(
                    entity_id=eid,
                    rank_order=new_ranks[eid],
                    status=QueueStatus.READY,
                    deferred_since=None,
                    last_served_at=served_map[eid],
                )
            )
        elif priority_index[eid] < max_served_idx and eid not in paused_entity_ids:
            # Eligible entity ahead of someone who served was skipped -> mark DEFERRED
            results.append(
                UpdatedQueueEntry(
                    entity_id=eid,
                    rank_order=entry.rank_order,
                    status=QueueStatus.DEFERRED,
                    deferred_since=entry.deferred_since or published_at,
                    last_served_at=None,
                )
            )
        else:
            results.append(
                UpdatedQueueEntry(
                    entity_id=eid,
                    rank_order=entry.rank_order,
                    status=entry.status,
                    deferred_since=entry.deferred_since,
                    last_served_at=None,
                )
            )

    return tuple(sorted(results, key=lambda r: r.rank_order))


def _record_latest(target: dict[int, date], entity_id: int, served_date: date) -> None:
    prev = target.get(entity_id)
    if prev is None or served_date > prev:
        target[entity_id] = served_date


def _resolve_day_info(
    d: date, overrides: dict[date, CalendarDayInfo]
) -> CalendarDayInfo:
    if d in overrides:
        return overrides[d]
    dt = DayType.SUNDAY if d.weekday() == 6 else DayType.WEEKDAY
    return CalendarDayInfo(calendar_date=d, day_type=dt)