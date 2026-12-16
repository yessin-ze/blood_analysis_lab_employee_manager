from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from app.solver.engine import LabScheduleSolver
from app.solver.schemas import (
    CompensationType,
    CycleType,
    ExistingNightTurn,
    NoonCouple,
    QueueEntry,
    QueueStatus,
    ShiftType,
    SolverInput,
    StaffMember,
    StaffRole,
    TurnStatus,
)
from app.solver.transitions import (
    SubstitutionEvent,
    compute_publish_transitions,
)


def _build_baseline_roster() -> tuple[tuple[StaffMember, ...], tuple[NoonCouple, ...]]:
    morning = tuple(
        StaffMember(id=i, full_name=f"Morning_{i}", role=StaffRole.MORNING)
        for i in range(1, 13)
    )
    night = tuple(
        StaffMember(id=i, full_name=f"Night_{i - 12}", role=StaffRole.NIGHT)
        for i in range(13, 16)
    )
    couples = tuple(
        NoonCouple(id=i, member_a_id=2 * i - 1, member_b_id=2 * i)
        for i in range(1, 7)
    )
    return morning + night, couples


def _build_default_queues(
    staff: tuple[StaffMember, ...],
    couples: tuple[NoonCouple, ...],
) -> dict[CycleType, tuple[QueueEntry, ...]]:
    morning_ids = [s.id for s in staff if s.role == StaffRole.MORNING]
    return {
        CycleType.NOON: tuple(
            QueueEntry(entity_id=c.id, rank_order=idx * 10)
            for idx, c in enumerate(couples, start=1)
        ),
        CycleType.NIGHT_REPLACEMENT: tuple(
            QueueEntry(entity_id=sid, rank_order=idx * 10)
            for idx, sid in enumerate(morning_ids, start=1)
        ),
        CycleType.SUNDAY_MORNING: tuple(
            QueueEntry(entity_id=sid, rank_order=idx * 10)
            for idx, sid in enumerate(morning_ids, start=1)
        ),
        CycleType.SUNDAY_NOON: tuple(
            QueueEntry(entity_id=sid, rank_order=idx * 10)
            for idx, sid in enumerate(morning_ids, start=1)
        ),
        CycleType.NORMAL_HOLIDAY: tuple(
            QueueEntry(entity_id=sid, rank_order=idx * 10)
            for idx, sid in enumerate(morning_ids, start=1)
        ),
    }


def test_steady_state_12_morning_3_night_zero_violations() -> None:
    staff, couples = _build_baseline_roster()
    queues = _build_default_queues(staff, couples)
    start = date(2026, 12, 14)  # Monday
    end = start + timedelta(days=13)  # 2 full weeks

    out = LabScheduleSolver().solve(
        SolverInput(
            start_date=start,
            end_date=end,
            staff=staff,
            noon_couples=couples,
            queues=queues,
        )
    )

    assert out.status in ("OPTIMAL", "FEASIBLE")
    assert out.relaxed_rules == ()

    by_day_shift: dict[tuple[date, ShiftType], list[int]] = defaultdict(list)
    nights_by_staff: dict[int, list[date]] = defaultdict(list)
    for a in out.assignments:
        by_day_shift[a.shift_date, a.shift_type].append(a.staff_id)
        if a.shift_type == ShiftType.NIGHT:
            nights_by_staff[a.staff_id].append(a.shift_date)

    for offset in range(14):
        d = start + timedelta(days=offset)
        assert len(by_day_shift[d, ShiftType.NIGHT]) == 2
        assert len(by_day_shift[d, ShiftType.NOON]) == 2
        if d.weekday() == 6:  # Sunday
            assert len(by_day_shift[d, ShiftType.MORNING]) == 2

    # Verify strict 1-on / 1-off rest for every worker
    for sid, worked_dates in nights_by_staff.items():
        worked_dates.sort()
        for d1, d2 in zip(worked_dates, worked_dates[1:]):
            assert (d2 - d1).days >= 2, f"Staff {sid} worked consecutive nights {d1}, {d2}"


def test_two_night_staff_on_vacation_spawns_lanes_with_noon_isolation() -> None:
    staff, couples = _build_baseline_roster()
    queues = _build_default_queues(staff, couples)
    start = date(2026, 12, 14)  # Monday
    end = start + timedelta(days=13)

    # Night_2 (14) and Night_3 (15) go on a 5-day vacation Dec 14-18
    absences = frozenset(
        (sid, start + timedelta(days=d))
        for sid in (14, 15)
        for d in range(5)
    )

    out = LabScheduleSolver().solve(
        SolverInput(
            start_date=start,
            end_date=end,
            staff=staff,
            noon_couples=couples,
            queues=queues,
            absences=absences,
        )
    )

    assert out.status in ("OPTIMAL", "FEASIBLE")
    # Zero Tier 0 coverage gaps and zero Tier 1 fatigue/noon-overlap violations
    tier0_or_1 = [v for v in out.relaxed_rules if v.tier <= 1]
    assert tier0_or_1 == []

    # Verify no worker works both Mon-Sat Noon and Night in the same week
    week_noon_staff: dict[tuple[int, int], set[int]] = defaultdict(set)
    for a in out.assignments:
        if a.shift_type == ShiftType.NOON and a.shift_date.weekday() != 6:
            iso = a.shift_date.isocalendar()
            week_noon_staff[(iso.year, iso.week)].add(a.staff_id)

    for a in out.assignments:
        if a.shift_type == ShiftType.NIGHT:
            iso = a.shift_date.isocalendar()
            assert a.staff_id not in week_noon_staff[(iso.year, iso.week)]


def test_interrupted_turn_carry_over_gets_front_of_line_priority() -> None:
    staff, couples = _build_baseline_roster()
    queues = _build_default_queues(staff, couples)
    start = date(2026, 12, 14)
    end = start + timedelta(days=6)

    # Morning_9 (id=9, rank 90 near the back of READY queue) has an INTERRUPTED block
    # with 2/3 completed nights from an earlier schedule.
    interrupted = (
        ExistingNightTurn(
            block_id=42,
            staff_id=9,
            target_nights=3,
            completed_nights=2,
            start_date=date(2026, 12, 5),
            status=TurnStatus.INTERRUPTED,
        ),
    )

    out = LabScheduleSolver().solve(
        SolverInput(
            start_date=start,
            end_date=end,
            staff=staff,
            noon_couples=couples,
            queues=queues,
            existing_night_turns=interrupted,
        )
    )

    turns_for_9 = [t for t in out.night_turns if t.staff_id == 9]
    assert len(turns_for_9) == 1
    assert turns_for_9[0].carried_from_block_id == 42
    assert turns_for_9[0].nights_worked_in_horizon == 1
    assert turns_for_9[0].total_completed_nights == 3
    assert turns_for_9[0].status == TurnStatus.COMPLETED


def test_incompatible_pair_not_scheduled_together() -> None:
    staff, couples = _build_baseline_roster()
    queues = _build_default_queues(staff, couples)
    start = date(2026, 12, 14)
    end = start + timedelta(days=13)

    # Mark Morning_1 (1) and Morning_3 (3) incompatible
    out = LabScheduleSolver().solve(
        SolverInput(
            start_date=start,
            end_date=end,
            staff=staff,
            noon_couples=couples,
            queues=queues,
            incompatible_pairs=((1, 3),),
        )
    )

    by_slot: dict[tuple[date, ShiftType], set[int]] = defaultdict(set)
    for a in out.assignments:
        if a.shift_type in (ShiftType.NOON, ShiftType.NIGHT) or a.shift_date.weekday() == 6:
            by_slot[a.shift_date, a.shift_type].add(a.staff_id)

    for slot, members in by_slot.items():
        assert not ({1, 3} <= members), f"Incompatible pair 1 & 3 shared {slot}"


def test_publish_transitions_deferred_priority_and_substitution_accounting() -> None:
    staff, couples = _build_baseline_roster()
    queues = _build_default_queues(staff, couples)
    start = date(2026, 12, 14)
    end = start + timedelta(days=6)

    # Morning_1 (rank 10) is on vacation for the whole week, so Morning_2 (rank 20)
    # steps into the night replacement turn instead.
    absences = frozenset((1, start + timedelta(days=d)) for d in range(7))
    solver_input = SolverInput(
        start_date=start,
        end_date=end,
        staff=staff,
        noon_couples=couples,
        queues=queues,
        absences=absences,
    )
    out = LabScheduleSolver().solve(solver_input)

    # Also simulate Morning_6 (id=6) substituting for Morning_4 (id=4) on Sunday Morning
    sun = date(2026, 12, 20)
    subs = (
        SubstitutionEvent(
            cycle_type=CycleType.SUNDAY_MORNING,
            original_entity_id=4,
            substitute_staff_id=6,
            shift_date=sun,
            shift_type=ShiftType.MORNING,
        ),
        # Morning_5 substitutes for Morning_3 on Saturday Night -> earns RH_DAY
        SubstitutionEvent(
            cycle_type=CycleType.NIGHT_REPLACEMENT,
            original_entity_id=3,
            substitute_staff_id=5,
            shift_date=date(2026, 12, 19),
            shift_type=ShiftType.NIGHT,
        ),
    )

    pub_ts = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
    res = compute_publish_transitions(
        solver_input=solver_input,
        solver_output=out,
        substitutions=subs,
        published_at=pub_ts,
    )

    night_q = {e.entity_id: e for e in res.updated_queues[CycleType.NIGHT_REPLACEMENT]}
    # Morning_1 was skipped while Morning_2 served -> marked DEFERRED
    assert night_q[1].status == QueueStatus.DEFERRED
    assert night_q[1].deferred_since == pub_ts
    # Morning_2 completed turn -> rotated to back of queue as READY
    assert night_q[2].status == QueueStatus.READY
    assert night_q[2].rank_order > 120

    # Substitution accounting: original holder (4) moved to back of SUNDAY_MORNING;
    # substitute (6) kept original rank (60) without penalty.
    sun_m_q = {e.entity_id: e for e in res.updated_queues[CycleType.SUNDAY_MORNING]}
    assert sun_m_q[4].rank_order > 120
    assert sun_m_q[6].rank_order == 60

    # Substitute (5) working Saturday Night earned 1.0 RH_DAY
    assert any(
        c.staff_id == 5 and c.compensation_type == CompensationType.RH_DAY and c.units == 1.0
        for c in res.substitution_compensations
    )