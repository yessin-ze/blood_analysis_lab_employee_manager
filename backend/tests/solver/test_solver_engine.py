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

    # Also simulate Morning_7 (id=7, off on Sunday) substituting for Morning_4 (id=4)
    # on Sunday Morning (Morning_1 is absent; Morning_2 rests after Sat Dec 19 Night,
    # so Morning_3..6 fill the 4 Sunday slots).
    sun = date(2026, 12, 20)
    subs = (
        SubstitutionEvent(
            cycle_type=CycleType.SUNDAY_MORNING,
            original_entity_id=4,
            substitute_staff_id=7,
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
    # substitute (7) kept original rank (70) without penalty.
    sun_m_q = {e.entity_id: e for e in res.updated_queues[CycleType.SUNDAY_MORNING]}
    assert sun_m_q[4].rank_order > 120
    assert sun_m_q[7].rank_order == 70

    # Substitute (5) working Saturday Night earned 1.0 RH_DAY
    assert any(
        c.staff_id == 5 and c.compensation_type == CompensationType.RH_DAY and c.units == 1.0
        for c in res.substitution_compensations
    )
def test_no_dedicated_fake_vacations_and_full_3_night_turns() -> None:
    staff, couples = _build_baseline_roster()
    queues = _build_default_queues(staff, couples)
    start = date(2026, 12, 14)
    end = start + timedelta(days=41)  # 6 full weeks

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
    # Zero Tier 0/1/2 violations (including DEDICATED_NIGHT_IDLE_GAP and INCOMPLETE_NIGHT_TURN_EXIT)
    assert [v for v in out.relaxed_rules if v.tier <= 2] == []

    # Dedicated night staff (13, 14, 15) must never sit out 2 consecutive days
    night_by_staff: dict[int, set[date]] = defaultdict(set)
    for a in out.assignments:
        if a.shift_type == ShiftType.NIGHT:
            night_by_staff[a.staff_id].add(a.shift_date)

    for nid in (13, 14, 15):
        for offset in range(41):
            d0 = start + timedelta(days=offset)
            d1 = start + timedelta(days=offset + 1)
            assert (d0 in night_by_staff[nid]) or (d1 in night_by_staff[nid])

    # Every non-boundary morning night turn must finish all 3 nights
    for turn in out.night_turns:
        if turn.end_date < end - timedelta(days=1):
            assert turn.total_completed_nights == 3
            assert turn.status == TurnStatus.COMPLETED
    
def test_three_month_long_horizon_noon_night_and_sunday_fairness() -> None:
    staff, couples = _build_baseline_roster()
    queues = _build_default_queues(staff, couples)
    start = date(2026, 12, 14)  # Monday
    end = start + timedelta(days=90)  # 91 days = 13 full weeks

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
    assert [v for v in out.relaxed_rules if v.tier <= 2] == []

    # 1. Noon couple fairness: every couple gets 2 or 3 weeks (max - min <= 1)
    #    and at least 5 full rest weeks between Noon weeks (index gap >= 6).
    ordered_weeks = sorted(out.weekly_noon_couples.keys())
    assert len(ordered_weeks) == 13
    weeks_by_couple: dict[int, list[int]] = {c.id: [] for c in couples}
    for idx, wk in enumerate(ordered_weeks):
        weeks_by_couple[out.weekly_noon_couples[wk]].append(idx)

    noon_counts = [len(idxs) for idxs in weeks_by_couple.values()]
    assert max(noon_counts) - min(noon_counts) <= 1
    assert min(noon_counts) == 2 and max(noon_counts) == 3
    for idxs in weeks_by_couple.values():
        for a, b in zip(idxs, idxs[1:]):
            assert b - a >= 6

    # 2. Morning night-shift & turn fairness across all 12 morning staff
    morning_ids = [s.id for s in staff if s.role == StaffRole.MORNING]
    nights_per_morning = {sid: 0 for sid in morning_ids}
    turns_per_morning = {sid: 0 for sid in morning_ids}
    sun_m = {sid: 0 for sid in morning_ids}
    sun_n = {sid: 0 for sid in morning_ids}

    for a in out.assignments:
        if a.staff_id not in nights_per_morning:
            continue
        if a.shift_type == ShiftType.NIGHT:
            nights_per_morning[a.staff_id] += 1
        elif a.shift_date.weekday() == 6:
            if a.shift_type == ShiftType.MORNING:
                sun_m[a.staff_id] += 1
            elif a.shift_type == ShiftType.NOON:
                sun_n[a.staff_id] += 1

    for t in out.night_turns:
        turns_per_morning[t.staff_id] += 1
        if t.end_date < end - timedelta(days=1):
            assert t.total_completed_nights == 3

    assert max(turns_per_morning.values()) - min(turns_per_morning.values()) <= 1
    assert max(nights_per_morning.values()) - min(nights_per_morning.values()) <= 3

    # 3. Sunday fairness (Morning, Noon, and Combined)
    assert max(sun_m.values()) - min(sun_m.values()) <= 1
    assert max(sun_n.values()) - min(sun_n.values()) <= 1
    sun_tot = [sun_m[sid] + sun_n[sid] for sid in morning_ids]
    assert max(sun_tot) - min(sun_tot) <= 1



def test_cross_month_history_enforces_cooldowns_and_balances_workload() -> None:
    staff, couples = _build_baseline_roster()
    queues = _build_default_queues(staff, couples)

    # Month 2: Mon 2027-01-04 -> Sun 2027-01-31 (4 weeks)
    start = date(2027, 1, 4)
    end = date(2027, 1, 31)

    # Simulate Month 1 history:
    # - Morning_1 (id=1) just finished a 3-night turn on Sat 2027-01-02 (heavy Month 1)
    # - Couple 1 just worked Noon last week (Mon Dec 28 -> Sat Jan 2)
    # - Morning_2 (id=2) just worked Sunday Jan 3 and had 2 Sundays in Month 1
    out = LabScheduleSolver().solve(
        SolverInput(
            start_date=start,
            end_date=end,
            staff=staff,
            noon_couples=couples,
            queues=queues,
            history_last_night_date={1: date(2027, 1, 2)},
            history_night_shifts_count={1: 6, 2: 3, 3: 3, 4: 3},
            history_last_noon_date={1: date(2027, 1, 2), 2: date(2026, 12, 26)},
            history_noon_weeks_count={1: 1, 2: 1},
            history_last_sunday_date={2: date(2027, 1, 3)},
            history_sunday_morning_count={2: 2},
        )
    )

    assert out.status in ("OPTIMAL", "FEASIBLE")
    assert [v for v in out.relaxed_rules if v.tier <= 2] == []

    # 1. Morning_1 cannot start a fresh night turn inside the 14-day rest window after Jan 2
    m1_nights = sorted(
        a.shift_date for a in out.assignments if a.staff_id == 1 and a.shift_type == ShiftType.NIGHT
    )
    if m1_nights:
        assert (m1_nights[0] - date(2027, 1, 2)).days - 1 >= 14

    # 2. Couple 1 cannot work Week 1 Noon (back-to-back across Dec/Jan border)
    first_week = (start.isocalendar().year, start.isocalendar().week)
    assert out.weekly_noon_couples[first_week] != 1

    # 3. Morning_2 cannot work the very next Sunday (Jan 10) right after Jan 3
    m2_first_sun = [
        a for a in out.assignments if a.staff_id == 2 and a.shift_date == date(2027, 1, 10)
    ]
    assert m2_first_sun == []


def test_circular_queue_laps_prevent_starvation_and_stacking() -> None:
    staff, couples = _build_baseline_roster()
    queues = _build_default_queues(staff, couples)

    # 4-week horizon with Morning_10 (id=10) on a 10-day vacation (drops below 70% avail)
    start = date(2027, 2, 1)
    end = date(2027, 2, 28)
    absences = frozenset((10, date(2027, 2, 1) + timedelta(days=i)) for i in range(10))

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
    assert [v for v in out.relaxed_rules if v.tier <= 2] == []

    morning_ids = [s.id for s in staff if s.role == StaffRole.MORNING]
    couple_members = {c.id: c.member_ids for c in couples}

    noon_weeks_per_staff = {sid: 0 for sid in morning_ids}
    for cid in out.weekly_noon_couples.values():
        for mid in couple_members[cid]:
            noon_weeks_per_staff[mid] += 1

    night_turns_per_staff = {sid: 0 for sid in morning_ids}
    for nt in out.night_turns:
        night_turns_per_staff[nt.staff_id] += 1

    # 1. No Noon couple repeats before all 6 couples take Lap 1
    assert max(noon_weeks_per_staff.values()) <= 1

    # 2. No morning worker takes 2 Night turns while any coworker has 0
    assert max(night_turns_per_staff.values()) <= 1

    # 3. Every morning worker (including vacationing Morning_10!) takes at least 1 heavy duty
    #    (either Noon or Night), so nobody is "spared" while others get tortured
    heavy_load = {
        sid: noon_weeks_per_staff[sid] + night_turns_per_staff[sid]
        for sid in morning_ids
    }
    assert min(heavy_load.values()) >= 1
    assert max(heavy_load.values()) - min(heavy_load.values()) <= 1
