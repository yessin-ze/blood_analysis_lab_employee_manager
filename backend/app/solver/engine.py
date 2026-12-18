from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

from ortools.sat.python import cp_model

from app.solver.schemas import (
    AssignmentOrigin,
    CalendarDayInfo,
    CompensationType,
    CycleType,
    DayType,
    ExistingNightTurn,
    PlannedAssignment,
    PlannedCompensation,
    PlannedNightTurn,
    QueueEntry,
    QueueStatus,
    RuleViolation,
    ShiftType,
    SolverInput,
    SolverOutput,
    StaffRole,
    TurnStatus,
)

_MORNING_TURN_BASE_COST = 200
_MORNING_NIGHT_PREF_COST = 150
_EMERGENCY_SINGLE_NIGHT_PENALTY = 500_000
_NOON_NIGHT_ISOLATION_FLOOR = 300_000
_DEDICATED_IDLE_PENALTY = 200_000
_INCOMPLETE_TURN_PENALTY = 100_000
_TURN_REPEAT_PENALTY = 60_000
_NOON_REPEAT_PENALTY = 60_000
_SUNDAY_REPEAT_PENALTY = 60_000
_INTERRUPTED_SKIP_PENALTY = 40_000
_OVER_TARGET_NIGHT_PENALTY = 35_000
_CUTOFF_TIEBREAKER = 50
_CUTOFF_MIN_REST_DAYS = 3

# Circular queue lap & cross-duty fairness weights
_QUEUE_LAP_JUMP_FLOOR = 25_000
_SUNDAY_TOTAL_LAP_JUMP = 10_000
_DEFERRED_PRIORITY_BONUS = 15_000
_CROSS_DUTY_HEAVY_JUMP = 3_500

# Cross-month rolling equality catch-up weights
_HIST_NIGHT_PER_SHIFT_WEIGHT = 1_500
_HIST_NIGHT_SPREAD_WEIGHT = 8_000
_HIST_NOON_PER_WEEK_WEIGHT = 4_000
_HIST_NOON_SPREAD_WEIGHT = 10_000
_HIST_SUN_ROLE_WEIGHT = 2_000
_HIST_SUN_TOTAL_WEIGHT = 1_500
_HIST_SUN_SPREAD_WEIGHT = 8_000


@dataclass(frozen=True)
class _TurnBlock:
    var: cp_model.IntVar
    staff_id: int
    start_d: int
    end_d: int
    nights: tuple[int, ...]
    k: int
    kind: str  # FULL | EXTENDED | BOUNDARY | CARRY_ACTIVE | CARRY_INTERRUPTED | CUTOFF | RESUME
    target_n: int
    prior_nights: int = 0
    carried_block_id: int | None = None
    carry_start_date: date | None = None


class LabScheduleSolver:
    """
    Hybrid CP-SAT scheduling engine for the clinical blood analysis lab.
    Combines circular FIFO queue laps (secretary round-robin fairness) with a
    strict-fairness-first CP-SAT cascade (Stage 1a -> Stage 1b -> Stage 2 fallback),
    day-level night-turn rest cliques, and cross-month rolling fairness memory.
    """

    def solve(
        self,
        solver_input: SolverInput,
        time_limit_seconds: float = 10.0,
        num_workers: int = 8,
    ) -> SolverOutput:
        t0 = time.perf_counter()

        num_days = (solver_input.end_date - solver_input.start_date).days + 1
        if num_days <= 0:
            raise ValueError("end_date must be on or after start_date")

        total_budget = (
            max(time_limit_seconds, 25.0)
            if num_days > 60
            else (max(time_limit_seconds, 18.0) if num_days > 35 else time_limit_seconds)
        )

        # Stage 1a: Hard coverage/fatigue + hard fairness counts + full day/week cooldowns (3-night turns)
        # Stage 1b: Hard coverage/fatigue + hard fairness counts + >=10-day turn rest (allows 4-night turns)
        # Stage 2 : Soft-penalty emergency fallback (still enforces >=5-day turn rest + circular queue laps)
        stages = (
            (True, True, False, 0.55),
            (True, False, True, 0.25),
            (False, False, True, 0.20),
        )

        last_output: SolverOutput | None = None
        for idx, (strict_fairness, strict_window, allow_extended, frac) in enumerate(stages):
            elapsed = time.perf_counter() - t0
            remaining = max(2.0, total_budget - elapsed)
            stage_limit = (
                remaining
                if idx == len(stages) - 1
                else min(remaining, max(3.0, total_budget * frac))
            )

            out = self._solve_stage(
                solver_input=solver_input,
                time_limit_seconds=stage_limit,
                num_workers=num_workers,
                strict_fairness=strict_fairness,
                strict_window=strict_window,
                allow_extended=allow_extended,
                t0=t0,
            )
            last_output = out
            if out.status in ("OPTIMAL", "FEASIBLE"):
                return out

        assert last_output is not None
        return last_output

    def _solve_stage(
        self,
        solver_input: SolverInput,
        time_limit_seconds: float,
        num_workers: int,
        strict_fairness: bool,
        strict_window: bool,
        allow_extended: bool,
        t0: float,
    ) -> SolverOutput:
        num_days = (solver_input.end_date - solver_input.start_date).days + 1
        dates = [solver_input.start_date + timedelta(days=d) for d in range(num_days)]
        date_to_idx = {dt: idx for idx, dt in enumerate(dates)}

        active_staff = [s for s in solver_input.staff if s.is_active]
        morning_staff = [s for s in active_staff if s.role == StaffRole.MORNING]
        night_staff = [s for s in active_staff if s.role == StaffRole.NIGHT]
        morning_ids = [s.id for s in morning_staff]
        night_ids = [s.id for s in night_staff]
        all_staff_ids = [s.id for s in active_staff]

        cfg = solver_input.config
        weights = cfg.tier_weights

        model = cp_model.CpModel()
        penalties: list[cp_model.LinearExprT] = []

        # 1. Core Decision Variables: x[staff_id, day_idx, shift_type]
        x: dict[tuple[int, int, ShiftType], cp_model.IntVar] = {}
        for sid in all_staff_ids:
            for d in range(num_days):
                for st in ShiftType:
                    x[sid, d, st] = model.new_bool_var(f"x_{sid}_{d}_{st.value}")

        # 2. Hard Role, Absence, Single-Shift-Per-Day & Locked-Shift Constraints
        for s in active_staff:
            for d, dt in enumerate(dates):
                if s.role == StaffRole.NIGHT:
                    model.add(x[s.id, d, ShiftType.MORNING] == 0)
                    model.add(x[s.id, d, ShiftType.NOON] == 0)

                if (s.id, dt) in solver_input.absences:
                    for st in ShiftType:
                        model.add(x[s.id, d, st] == 0)
                else:
                    if not (
                        strict_fairness
                        and s.role == StaffRole.MORNING
                        and _day_type(dt, solver_input.calendar_days) == DayType.WEEKDAY
                    ):
                        model.add_at_most_one(x[s.id, d, st] for st in ShiftType)

        locked_lookup: dict[tuple[int, int, ShiftType], AssignmentOrigin] = {}
        for la in solver_input.locked_assignments:
            if la.shift_date in date_to_idx:
                d_idx = date_to_idx[la.shift_date]
                if (la.staff_id, d_idx, la.shift_type) in x:
                    model.add(x[la.staff_id, d_idx, la.shift_type] == 1)
                    locked_lookup[(la.staff_id, d_idx, la.shift_type)] = la.origin

        # 3. Daily Shift Coverage (Hard in Stage 1a/1b; Tier 0 Slack in Stage 2)
        gap_vars: list[tuple[int, ShiftType, cp_model.IntVar]] = []
        for d, dt in enumerate(dates):
            day_type = _day_type(dt, solver_input.calendar_days)
            if day_type == DayType.SUNDAY:
                req_noon = cfg.sunday_noon_slots
                req_special_morning = cfg.sunday_morning_slots
            elif day_type in (DayType.NORMAL_HOLIDAY, DayType.SPECIAL_HOLIDAY):
                req_noon = cfg.holiday_noon_slots
                req_special_morning = cfg.holiday_morning_slots
            else:
                req_noon = cfg.noon_slots_required
                req_special_morning = None

            if strict_fairness:
                model.add(
                    sum(x[sid, d, ShiftType.NIGHT] for sid in all_staff_ids)
                    == cfg.night_slots_required
                )
                model.add(
                    sum(x[sid, d, ShiftType.NOON] for sid in morning_ids)
                    == req_noon
                )
                if req_special_morning is not None:
                    model.add(
                        sum(x[sid, d, ShiftType.MORNING] for sid in morning_ids)
                        == req_special_morning
                    )
            else:
                night_gap = model.new_int_var(0, cfg.night_slots_required, f"gap_n_{d}")
                model.add(
                    sum(x[sid, d, ShiftType.NIGHT] for sid in all_staff_ids) + night_gap
                    == cfg.night_slots_required
                )
                gap_vars.append((d, ShiftType.NIGHT, night_gap))
                penalties.append(night_gap * weights.tier0_coverage_gap)

                noon_gap = model.new_int_var(0, req_noon, f"gap_noon_{d}")
                model.add(
                    sum(x[sid, d, ShiftType.NOON] for sid in morning_ids) + noon_gap
                    == req_noon
                )
                gap_vars.append((d, ShiftType.NOON, noon_gap))
                penalties.append(noon_gap * weights.tier0_coverage_gap)

                if req_special_morning is not None:
                    m_gap = model.new_int_var(0, req_special_morning, f"gap_m_{d}")
                    model.add(
                        sum(x[sid, d, ShiftType.MORNING] for sid in morning_ids) + m_gap
                        == req_special_morning
                    )
                    gap_vars.append((d, ShiftType.MORNING, m_gap))
                    penalties.append(m_gap * weights.tier0_coverage_gap)

        # 4. 1-on / 1-off Night Rest (Hard in Stage 1a/1b; Tier 1 Soft in Stage 2)
        consec_vars: list[tuple[int, int, cp_model.IntVar]] = []
        for sid in all_staff_ids:
            if sid in solver_input.history_worked_night_prev_day:
                if strict_fairness:
                    model.add(x[sid, 0, ShiftType.NIGHT] == 0)
                else:
                    c0 = model.new_bool_var(f"consec_prev_{sid}")
                    model.add(c0 >= x[sid, 0, ShiftType.NIGHT])
                    consec_vars.append((sid, 0, c0))
                    penalties.append(c0 * weights.tier1_consecutive_night)

            for d in range(num_days - 1):
                if strict_fairness:
                    model.add_at_most_one(
                        [x[sid, d, ShiftType.NIGHT], x[sid, d + 1, ShiftType.NIGHT]]
                    )
                else:
                    c = model.new_bool_var(f"consec_{sid}_{d}")
                    model.add(c >= x[sid, d, ShiftType.NIGHT] + x[sid, d + 1, ShiftType.NIGHT] - 1)
                    consec_vars.append((sid, d + 1, c))
                    penalties.append(c * weights.tier1_consecutive_night)

        # 5. Dedicated Night Staff 1-on/1-off Utilization (No Unexcused Multi-Day Gaps)
        #    and Preference for Dedicated Night Staff Over Morning Replacements
        avail_ded = [
            sum(1 for nid in night_ids if (nid, dt) not in solver_input.absences)
            for dt in dates
        ]
        ded_idle_vars: list[tuple[int, int, cp_model.IntVar]] = []
        max_full_ded = 2 * cfg.night_slots_required
        for nid in night_ids:
            for d in range(num_days - 1):
                if (
                    (nid, dates[d]) not in solver_input.absences
                    and (nid, dates[d + 1]) not in solver_input.absences
                    and avail_ded[d] <= max_full_ded
                    and avail_ded[d + 1] <= max_full_ded
                ):
                    if strict_fairness:
                        model.add(
                            x[nid, d, ShiftType.NIGHT] + x[nid, d + 1, ShiftType.NIGHT] == 1
                        )
                    else:
                        idle = model.new_bool_var(f"ded_idle_{nid}_{d}")
                        model.add(
                            x[nid, d, ShiftType.NIGHT]
                            + x[nid, d + 1, ShiftType.NIGHT]
                            + idle
                            >= 1
                        )
                        ded_idle_vars.append((nid, d, idle))
                        penalties.append(idle * _DEDICATED_IDLE_PENALTY)

        for d in range(num_days):
            for sid in morning_ids:
                penalties.append(x[sid, d, ShiftType.NIGHT] * _MORNING_NIGHT_PREF_COST)

        # 6. Block-Pattern Morning-to-Night Replacement Turns & Full-Roster Mornings
        (
            in_turn,
            blocks_by_staff,
            emerg_night,
            unexcused_emerg_vars,
            has_carry_or_cutoff,
            full_rest_days,
            fresh_counts,
        ) = self._add_night_turn_block_model(
            model=model,
            x=x,
            dates=dates,
            morning_ids=morning_ids,
            avail_ded=avail_ded,
            locked_lookup=locked_lookup,
            solver_input=solver_input,
            penalties=penalties,
            strict_fairness=strict_fairness,
            strict_window=strict_window,
            allow_extended=allow_extended,
        )

        # 7. Mon-Sat Noon Couple Circular Queue + Tier 1 Noon-Night Isolation
        week_couple_vars, noon_night_overlap_vars, noon_repeat_vars, staff_noon_weeks = (
            self._add_noon_couple_model(
                model=model,
                x=x,
                in_turn=in_turn,
                blocks_by_staff=blocks_by_staff,
                emerg_night=emerg_night,
                has_carry_or_cutoff=has_carry_or_cutoff,
                full_rest_days=full_rest_days,
                dates=dates,
                morning_ids=morning_ids,
                solver_input=solver_input,
                penalties=penalties,
                strict_fairness=strict_fairness,
                strict_window=strict_window,
            )
        )

        # 7b. Cross-Duty Heavy-Load Relief (prevents stacking Noon + Night on the same staff
        #     while coworkers sit at zero, without overriding incompatible pairs or queue laps)
        if morning_ids and staff_noon_weeks:
            heavy_jump = min(
                _CROSS_DUTY_HEAVY_JUMP,
                max(0, weights.tier3_incompatible_pair - 1_500),
            )
            if heavy_jump > 0:
                heavy_counts = {
                    sid: fresh_counts[sid] + staff_noon_weeks.get(sid, 0)
                    for sid in morning_ids
                }
                self._add_circular_queue_laps(
                    model=model,
                    count_exprs=heavy_counts,
                    ranks={sid: 0 for sid in morning_ids},
                    deferred_ids=set(),
                    max_laps=min(8, max(2, (num_days // 5) + 2)),
                    rank_step=0,
                    lap_jump=heavy_jump,
                    deferred_bonus=0,
                    prefix="heavy_lap",
                    penalties=penalties,
                )

        # 8. Sunday & Holiday Circular Queues + Cross-Month Memory
        self._add_sunday_and_holiday_queues(
            model=model,
            x=x,
            dates=dates,
            morning_ids=morning_ids,
            locked_lookup=locked_lookup,
            solver_input=solver_input,
            penalties=penalties,
            strict_fairness=strict_fairness,
            strict_window=strict_window,
        )

        # 9. Interpersonal Relations (Tier 3 Incompatible / Tier 4 Preferred Night Pair)
        incompat_vars = self._add_interpersonal_relations(
            model=model,
            x=x,
            dates=dates,
            all_staff_ids=all_staff_ids,
            solver_input=solver_input,
            penalties=penalties,
        )

        # 10. Mid-Month Re-Solve Churn Minimization
        if solver_input.previous_published_assignments:
            prev_set = {
                (pa.staff_id, date_to_idx[pa.shift_date], pa.shift_type)
                for pa in solver_input.previous_published_assignments
                if pa.shift_date in date_to_idx
            }
            for key in prev_set:
                if key in x:
                    penalties.append((1 - x[key]) * weights.resolve_schedule_churn)

        # Solve stage
        model.minimize(sum(penalties))
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = time_limit_seconds
        solver.parameters.num_search_workers = num_workers

        status_code = solver.solve(model)
        status_name = solver.status_name(status_code)
        solve_ms = (time.perf_counter() - t0) * 1000.0

        if status_code not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return SolverOutput(
                status=status_name,
                objective_value=None,
                solve_time_ms=solve_ms,
            )

        return self._extract_solution(
            solver=solver,
            status_name=status_name,
            solve_ms=solve_ms,
            solver_input=solver_input,
            dates=dates,
            active_staff=active_staff,
            morning_ids=morning_ids,
            x=x,
            blocks_by_staff=blocks_by_staff,
            emerg_night=emerg_night,
            unexcused_emerg_vars=unexcused_emerg_vars,
            week_couple_vars=week_couple_vars,
            locked_lookup=locked_lookup,
            gap_vars=gap_vars,
            consec_vars=consec_vars,
            ded_idle_vars=ded_idle_vars,
            noon_night_overlap_vars=noon_night_overlap_vars,
            noon_repeat_vars=noon_repeat_vars,
            incompat_vars=incompat_vars,
        )

    # -------------------------------------------------------------------------
    # SHARED HELPER: SECRETARY'S CIRCULAR QUEUE LAPS INSIDE CP-SAT
    # -------------------------------------------------------------------------

    def _add_circular_queue_laps(
        self,
        model: cp_model.CpModel,
        count_exprs: dict[int, cp_model.LinearExprT],
        ranks: dict[int, int],
        deferred_ids: set[int],
        max_laps: int,
        rank_step: int,
        lap_jump: int,
        deferred_bonus: int,
        prefix: str,
        penalties: list[cp_model.LinearExprT],
    ) -> None:
        """
        Decomposes each entity's count into ordered boolean laps:
            count == lap_0 + lap_1 + ... + lap_{L-1} + overflow
            lap_0 >= lap_1 >= ... >= lap_{L-1}
        Pricing lap k at (k * lap_jump + rank * rank_step) mathematically sends
        an entity to the back of the circular queue as soon as it finishes a duty,
        guaranteeing everyone available completes Lap 1 before anyone starts Lap 2.
        """
        if not count_exprs or max_laps <= 0:
            return

        entity_ids = list(count_exprs.keys())
        active_deferred = deferred_ids & set(entity_ids)
        use_deferred_bonus = (
            deferred_bonus > 0
            and bool(active_deferred)
            and len(active_deferred) < len(entity_ids)
        )

        for eid in entity_ids:
            rank = ranks.get(eid, len(entity_ids))
            laps = [
                model.new_bool_var(f"{prefix}_{eid}_{k}")
                for k in range(max_laps)
            ]
            for k in range(max_laps - 1):
                model.add(laps[k] >= laps[k + 1])

            overflow = model.new_int_var(0, 100, f"{prefix}_ov_{eid}")
            model.add(sum(laps) + overflow == count_exprs[eid])

            is_def = eid in active_deferred
            for k, lv in enumerate(laps):
                if k == 0:
                    cost = (0 if (is_def or not use_deferred_bonus) else deferred_bonus) + (
                        rank * rank_step
                    )
                else:
                    cost = (
                        (deferred_bonus if use_deferred_bonus else 0)
                        + k * lap_jump
                        + rank * rank_step
                    )
                if cost > 0:
                    penalties.append(lv * cost)

            ov_cost = (
                (deferred_bonus if use_deferred_bonus else 0)
                + max_laps * lap_jump
                + rank * rank_step
            )
            if ov_cost > 0:
                penalties.append(overflow * ov_cost)

    # -------------------------------------------------------------------------
    # SUBMODEL: BLOCK-PATTERN MORNING-TO-NIGHT TURNS & FULL-ROSTER MORNINGS
    # -------------------------------------------------------------------------

    def _add_night_turn_block_model(
        self,
        model: cp_model.CpModel,
        x: dict[tuple[int, int, ShiftType], cp_model.IntVar],
        dates: list[date],
        morning_ids: list[int],
        avail_ded: list[int],
        locked_lookup: dict[tuple[int, int, ShiftType], AssignmentOrigin],
        solver_input: SolverInput,
        penalties: list[cp_model.LinearExprT],
        strict_fairness: bool,
        strict_window: bool,
        allow_extended: bool,
    ) -> tuple[
        dict[tuple[int, int], cp_model.IntVar],
        dict[int, list[_TurnBlock]],
        dict[tuple[int, int], cp_model.IntVar],
        list[tuple[int, int, cp_model.IntVar]],
        dict[int, bool],
        int,
        dict[int, cp_model.LinearExprT],
    ]:
        num_days = len(dates)
        cfg = solver_input.config
        weights = cfg.tier_weights

        ordered_iso_weeks = sorted(
            {(dt.isocalendar().year, dt.isocalendar().week) for dt in dates}
        )
        num_iso_weeks = len(ordered_iso_weeks)
        week_to_idx = {wk: i for i, wk in enumerate(ordered_iso_weeks)}
        day_to_week_idx = [
            week_to_idx[(dt.isocalendar().year, dt.isocalendar().week)] for dt in dates
        ]

        night_ranks = _compute_night_ranks(morning_ids, solver_input)
        night_deferred_raw = _get_deferred_ids(
            solver_input.queues.get(CycleType.NIGHT_REPLACEMENT, ())
        )
        night_deferred: set[int] = set()

        carry_over_by_staff: dict[int, ExistingNightTurn] = {}
        for blk in solver_input.existing_night_turns:
            prev = carry_over_by_staff.get(blk.staff_id)
            if prev is None or blk.status == TurnStatus.ACTIVE:
                carry_over_by_staff[blk.staff_id] = blk

        # Dedicated night staff vacation-return detection
        def _needed_lanes(avail_dedicated: int) -> int:
            return max(0, 2 * cfg.night_slots_required - avail_dedicated)

        lanes_freed: dict[int, int] = {}
        lane_drop_exit_days: set[int] = set()
        for t in range(1, num_days):
            freed = max(0, _needed_lanes(avail_ded[t - 1]) - _needed_lanes(avail_ded[t]))
            if freed > 0:
                lanes_freed[t] = freed
                for d_exit in (t - 2, t - 1):
                    if 0 <= d_exit < num_days - 1:
                        lane_drop_exit_days.add(d_exit)

        has_pre_interrupted = any(
            blk.status == TurnStatus.INTERRUPTED
            or (blk.status == TurnStatus.ACTIVE and (blk.staff_id, dates[0]) in solver_input.absences)
            for blk in carry_over_by_staff.values()
        )
        m_used: list[cp_model.IntVar] = []
        has_morning_demand: cp_model.IntVar | None = None
        if lanes_freed or has_pre_interrupted:
            for d in range(num_days):
                mu = model.new_int_var(0, cfg.night_slots_required, f"m_used_{d}")
                model.add(mu == sum(x[sid, d, ShiftType.NIGHT] for sid in morning_ids))
                m_used.append(mu)

        if has_pre_interrupted:
            total_m_nights = model.new_int_var(
                0, num_days * cfg.night_slots_required, "total_m_nights"
            )
            model.add(total_m_nights == sum(m_used))
            has_morning_demand = model.new_bool_var("has_morning_demand")
            model.add(total_m_nights >= 1).only_enforce_if(has_morning_demand)
            model.add(total_m_nights == 0).only_enforce_if(has_morning_demand.negated())

        in_turn: dict[tuple[int, int], cp_model.IntVar] = {}
        emerg_night: dict[tuple[int, int], cp_model.IntVar] = {}
        unexcused_emerg_vars: list[tuple[int, int, cp_model.IntVar]] = []

        blocks_by_staff: dict[int, list[_TurnBlock]] = defaultdict(list)
        fresh_blocks: dict[int, list[_TurnBlock]] = defaultdict(list)
        cutoff_blocks: dict[int, list[_TurnBlock]] = defaultdict(list)
        resume_blocks: dict[int, list[_TurnBlock]] = defaultdict(list)
        completion_blocks: dict[int, list[_TurnBlock]] = defaultdict(list)
        has_carry_or_cutoff: dict[int, bool] = {}

        fresh_counts: dict[int, cp_model.LinearExprT] = {}
        total_night_counts: dict[int, cp_model.LinearExprT] = {}
        eligible_for_balance: list[int] = []

        def _block_feasible(sid: int, nights: tuple[int, ...]) -> bool:
            return all(
                0 <= day_idx < num_days
                and (sid, dates[day_idx]) not in solver_input.absences
                for day_idx in nights
            )

        for sid in morning_ids:
            carry = carry_over_by_staff.get(sid)
            target_n = carry.target_nights if carry else cfg.night_turn_target_nights
            avail_days = sum(
                1 for dt in dates if (sid, dt) not in solver_input.absences
            )
            if avail_days >= min(num_days, max(2 * target_n, int(0.70 * num_days))):
                eligible_for_balance.append(sid)

        # Day-level minimum rest gap after any completed/full night turn ends (end_d -> next start_d)
        est_morning_nights = sum(
            max(0.0, cfg.night_slots_required - (avail_ded[d] / 2.0))
            for d in range(num_days)
        )
        est_turns = max(1.0, est_morning_nights / max(1, cfg.night_turn_target_nights))
        avg_cycle_days = (num_days * max(1, len(eligible_for_balance))) / est_turns

        if strict_window:
            if avg_cycle_days >= 24.0:
                full_rest_days = min(21, max(14, int(0.40 * avg_cycle_days)))
            else:
                full_rest_days = max(6, int(0.35 * avg_cycle_days))
        elif strict_fairness:
            full_rest_days = min(10, max(5, int(0.30 * avg_cycle_days)))
        else:
            full_rest_days = 5

        for sid in morning_ids:
            carry = carry_over_by_staff.get(sid)
            raw_active = (
                carry.completed_nights
                if (carry and carry.status == TurnStatus.ACTIVE)
                else 0
            )
            raw_interrupted = (
                carry.completed_nights
                if (carry and carry.status == TurnStatus.INTERRUPTED)
                else 0
            )
            if raw_active > 0 and (sid, dates[0]) in solver_input.absences:
                active_prior = 0
                interrupted_prior = raw_active
            else:
                active_prior = raw_active
                interrupted_prior = raw_interrupted

            init_debt = active_prior + interrupted_prior
            if init_debt == 0 and sid in night_deferred_raw:
                night_deferred.add(sid)

            target_n = carry.target_nights if carry else cfg.night_turn_target_nights
            max_n = max(cfg.night_turn_max_nights, target_n)
            gen_max_k = max_n if allow_extended else target_n
            rank = night_ranks[sid]

            # A. Carry-over ACTIVE turn from previous schedule
            carry_active_vars: list[cp_model.IntVar] = []
            if active_prior > 0 and active_prior < target_n:
                rem = target_n - active_prior
                start_d0 = 1 if sid in solver_input.history_worked_night_prev_day else 0
                for k in range(1, rem + 1):
                    nights = tuple(start_d0 + 2 * i for i in range(k))
                    if not _block_feasible(sid, nights):
                        continue
                    end_d = nights[-1]
                    is_complete = k == rem
                    is_boundary = start_d0 + 2 * k >= num_days
                    is_cutoff = (not is_complete) and (not is_boundary) and (
                        end_d in lane_drop_exit_days
                    )
                    if not (is_complete or is_boundary or is_cutoff):
                        continue
                    v = model.new_bool_var(f"blk_ca_{sid}_{start_d0}_{k}")
                    blk = _TurnBlock(
                        var=v,
                        staff_id=sid,
                        start_d=start_d0,
                        end_d=end_d,
                        nights=nights,
                        k=k,
                        kind="CUTOFF" if is_cutoff else "CARRY_ACTIVE",
                        target_n=target_n,
                        prior_nights=active_prior,
                        carried_block_id=carry.block_id if carry else None,
                        carry_start_date=carry.start_date if carry else None,
                    )
                    blocks_by_staff[sid].append(blk)
                    carry_active_vars.append(v)
                    if is_complete:
                        completion_blocks[sid].append(blk)
                    elif is_cutoff:
                        cutoff_blocks[sid].append(blk)
                        penalties.append(v * _CUTOFF_TIEBREAKER)

                if carry_active_vars:
                    model.add_at_most_one(carry_active_vars)
                    if 0 not in lanes_freed and 1 not in lanes_freed:
                        missed_ca = model.new_bool_var(f"missed_ca_{sid}")
                        model.add(missed_ca >= 1 - sum(carry_active_vars))
                        penalties.append(missed_ca * _INCOMPLETE_TURN_PENALTY)

            # B. Carry-over INTERRUPTED turn from previous schedule (front-of-line priority)
            carry_int_blocks: list[_TurnBlock] = []
            if interrupted_prior > 0 and interrupted_prior < target_n:
                rem = target_n - interrupted_prior
                for d in range(num_days):
                    for k in range(1, rem + 1):
                        nights = tuple(d + 2 * i for i in range(k))
                        if not _block_feasible(sid, nights):
                            continue
                        end_d = nights[-1]
                        is_complete = k == rem
                        is_boundary = d + 2 * k >= num_days
                        is_cutoff = (not is_complete) and (not is_boundary) and (
                            end_d in lane_drop_exit_days
                        )
                        if not (is_complete or is_boundary or is_cutoff):
                            continue
                        v = model.new_bool_var(f"blk_ci_{sid}_{d}_{k}")
                        blk = _TurnBlock(
                            var=v,
                            staff_id=sid,
                            start_d=d,
                            end_d=end_d,
                            nights=nights,
                            k=k,
                            kind="CUTOFF" if is_cutoff else "CARRY_INTERRUPTED",
                            target_n=target_n,
                            prior_nights=interrupted_prior,
                            carried_block_id=carry.block_id if carry else None,
                            carry_start_date=carry.start_date if carry else None,
                        )
                        blocks_by_staff[sid].append(blk)
                        carry_int_blocks.append(blk)
                        if is_complete:
                            completion_blocks[sid].append(blk)
                        elif is_cutoff:
                            cutoff_blocks[sid].append(blk)
                            penalties.append(v * _CUTOFF_TIEBREAKER)

                if carry_int_blocks:
                    model.add_at_most_one(b.var for b in carry_int_blocks)
                    assert has_morning_demand is not None
                    skipped_int = model.new_bool_var(f"skipped_pre_int_{sid}")
                    model.add(
                        skipped_int >= has_morning_demand - sum(b.var for b in carry_int_blocks)
                    )
                    penalties.append(skipped_int * _INTERRUPTED_SKIP_PENALTY)

            # C. Standard FULL (3-night), optional EXTENDED (4-night), BOUNDARY & CUTOFF blocks
            #    Queue rank pricing is handled by circular queue laps below; blocks only carry
            #    the base cost plus a tiny chronological FIFO tie-breaker.
            for d in range(num_days):
                week_rem = num_iso_weeks - day_to_week_idx[d]
                turn_cost = _MORNING_TURN_BASE_COST + rank * week_rem

                for k in range(target_n, gen_max_k + 1):
                    nights = tuple(d + 2 * i for i in range(k))
                    if not _block_feasible(sid, nights):
                        continue
                    end_d = nights[-1]
                    kind = "FULL" if k == target_n else "EXTENDED"
                    v = model.new_bool_var(f"blk_{kind.lower()}_{sid}_{d}_{k}")
                    blk = _TurnBlock(
                        var=v,
                        staff_id=sid,
                        start_d=d,
                        end_d=end_d,
                        nights=nights,
                        k=k,
                        kind=kind,
                        target_n=target_n,
                    )
                    blocks_by_staff[sid].append(blk)
                    fresh_blocks[sid].append(blk)
                    completion_blocks[sid].append(blk)
                    extra_cost = (k - target_n) * _OVER_TARGET_NIGHT_PENALTY
                    penalties.append(v * (turn_cost + extra_cost))

                for k in range(1, target_n):
                    nights = tuple(d + 2 * i for i in range(k))
                    if not _block_feasible(sid, nights):
                        continue
                    end_d = nights[-1]
                    if d + 2 * k >= num_days:
                        v = model.new_bool_var(f"blk_bnd_{sid}_{d}_{k}")
                        blk = _TurnBlock(
                            var=v,
                            staff_id=sid,
                            start_d=d,
                            end_d=end_d,
                            nights=nights,
                            k=k,
                            kind="BOUNDARY",
                            target_n=target_n,
                        )
                        blocks_by_staff[sid].append(blk)
                        fresh_blocks[sid].append(blk)
                        penalties.append(v * turn_cost)
                    elif end_d in lane_drop_exit_days:
                        v = model.new_bool_var(f"blk_cut_{sid}_{d}_{k}")
                        blk = _TurnBlock(
                            var=v,
                            staff_id=sid,
                            start_d=d,
                            end_d=end_d,
                            nights=nights,
                            k=k,
                            kind="CUTOFF",
                            target_n=target_n,
                        )
                        blocks_by_staff[sid].append(blk)
                        fresh_blocks[sid].append(blk)
                        cutoff_blocks[sid].append(blk)
                        penalties.append(v * (turn_cost + _CUTOFF_TIEBREAKER))

            # D. RESUME blocks (ONLY if sid has at least one vacation CUTOFF block)
            if cutoff_blocks[sid]:
                model.add_at_most_one(b.var for b in cutoff_blocks[sid])
                cutoffs_by_rem: dict[int, list[_TurnBlock]] = defaultdict(list)
                for cb in cutoff_blocks[sid]:
                    rem = cb.target_n - (cb.prior_nights + cb.k)
                    if rem > 0:
                        cutoffs_by_rem[rem].append(cb)

                min_res_offset = _CUTOFF_MIN_REST_DAYS + 1
                for rem, cb_list in cutoffs_by_rem.items():
                    earliest_end = min(cb.end_d for cb in cb_list)
                    for d_res in range(earliest_end + min_res_offset, num_days):
                        nights = tuple(d_res + 2 * i for i in range(rem))
                        if not _block_feasible(sid, nights):
                            continue
                        eligible_cuts = [
                            cb.var
                            for cb in cb_list
                            if cb.end_d + min_res_offset <= d_res
                        ]
                        if not eligible_cuts:
                            continue
                        v = model.new_bool_var(f"blk_res_{sid}_{d_res}_{rem}")
                        model.add(v <= sum(eligible_cuts))
                        blk = _TurnBlock(
                            var=v,
                            staff_id=sid,
                            start_d=d_res,
                            end_d=nights[-1],
                            nights=nights,
                            k=rem,
                            kind="RESUME",
                            target_n=target_n,
                        )
                        blocks_by_staff[sid].append(blk)
                        resume_blocks[sid].append(blk)
                        completion_blocks[sid].append(blk)

                if resume_blocks[sid]:
                    model.add(
                        sum(b.var for b in resume_blocks[sid])
                        <= sum(b.var for b in cutoff_blocks[sid])
                    )

            # Finish carry-over interrupted or in-horizon cutoff turns BEFORE starting any new fresh turn
            if carry_int_blocks:
                for fb in fresh_blocks[sid]:
                    prior_ci = [
                        ci.var
                        for ci in carry_int_blocks
                        if ci.end_d < fb.start_d
                    ]
                    if prior_ci:
                        model.add(fb.var <= sum(prior_ci))
                    else:
                        model.add(fb.var == 0)

            if cutoff_blocks[sid]:
                for fb in fresh_blocks[sid]:
                    prior_cuts = [
                        cb.var
                        for cb in cutoff_blocks[sid]
                        if cb.end_d < fb.start_d
                    ]
                    if prior_cuts:
                        prior_res = [
                            rb.var
                            for rb in resume_blocks[sid]
                            if rb.end_d < fb.start_d
                        ]
                        model.add(fb.var + sum(prior_cuts) - sum(prior_res) <= 1)

            # Boundary cooldown from previous published month (fresh turns only; never blocks carry-overs)
            last_n_dt = solver_input.history_last_night_date.get(sid)
            if init_debt == 0 and last_n_dt is not None and last_n_dt < solver_input.start_date:
                soft_boundary_gap = max(full_rest_days, 10)
                for fb in fresh_blocks[sid]:
                    if any(
                        (sid, day_idx, ShiftType.NIGHT) in locked_lookup
                        for day_idx in fb.nights
                    ):
                        continue
                    gap_days = (dates[fb.start_d] - last_n_dt).days - 1
                    if gap_days < full_rest_days:
                        if strict_fairness or gap_days < 5:
                            model.add(fb.var == 0)
                        else:
                            penalties.append(fb.var * _TURN_REPEAT_PENALTY)
                    elif (not strict_fairness) and gap_days < soft_boundary_gap:
                        penalties.append(fb.var * _TURN_REPEAT_PENALTY)

            has_carry_or_cutoff[sid] = (init_debt > 0) or bool(cutoff_blocks[sid])

            # E. Link blocks (+ locked/Stage-2 emergency fallback) to x[NIGHT],
            #    day-level rest cliques across ALL block types, and full Mon-Sat mornings
            blocks_on_night: dict[int, list[cp_model.IntVar]] = defaultdict(list)
            blocks_covering: dict[int, list[cp_model.IntVar]] = defaultdict(list)
            blocks_cooldown: dict[int, list[cp_model.IntVar]] = defaultdict(list)

            for blk in blocks_by_staff[sid]:
                for day_idx in blk.nights:
                    blocks_on_night[day_idx].append(blk.var)
                if not strict_fairness:
                    for day_idx in range(blk.start_d, blk.end_d + 1):
                        blocks_covering[day_idx].append(blk.var)

                rest_days = (
                    _CUTOFF_MIN_REST_DAYS
                    if blk.kind == "CUTOFF"
                    else full_rest_days
                )
                cd_end = min(num_days - 1, blk.end_d + rest_days)
                for day_idx in range(blk.start_d, cd_end + 1):
                    blocks_cooldown[day_idx].append(blk.var)

            for d, dt in enumerate(dates):
                is_absent = (sid, dt) in solver_input.absences
                is_locked_night = (sid, d, ShiftType.NIGHT) in locked_lookup
                allow_emerg = (not is_absent) and ((not strict_fairness) or is_locked_night)

                em: cp_model.IntVar | None = None
                if allow_emerg:
                    em = model.new_bool_var(f"emerg_n_{sid}_{d}")
                    emerg_night[sid, d] = em
                    if not is_locked_night:
                        unexcused_emerg_vars.append((sid, d, em))
                        penalties.append(em * _EMERGENCY_SINGLE_NIGHT_PENALTY)

                night_terms = list(blocks_on_night[d])
                if em is not None:
                    night_terms.append(em)
                if night_terms:
                    model.add(x[sid, d, ShiftType.NIGHT] == sum(night_terms))
                else:
                    model.add(x[sid, d, ShiftType.NIGHT] == 0)

                # Native clique enforces no overlapping blocks AND full day-level rest after every block
                cd_terms = blocks_cooldown[d]
                if len(cd_terms) > 1:
                    model.add_at_most_one(cd_terms)

                # Stage 2 needs per-day in_turn for soft Noon-Night isolation;
                # Stage 1a/1b enforce Noon-Night isolation directly via per-week block cliques.
                if not strict_fairness:
                    it = model.new_bool_var(f"in_turn_{sid}_{d}")
                    in_turn[sid, d] = it
                    cov_terms = blocks_covering[d]
                    if cov_terms and em is not None:
                        cov_sum = sum(cov_terms)
                        model.add(it >= cov_sum)
                        model.add(it >= em)
                        model.add(it <= cov_sum + em)
                    elif cov_terms:
                        model.add(it == sum(cov_terms))
                    elif em is not None:
                        model.add(it == em)
                    else:
                        model.add(it == 0)

                # Exact night / post-night sleep recovery excuse & full Mon-Sat mornings
                if not is_absent:
                    has_locked_day = (
                        (sid, d, ShiftType.MORNING) in locked_lookup
                        or (sid, d, ShiftType.NOON) in locked_lookup
                    )
                    has_locked_prev_night = (
                        (d == 0 and sid in solver_input.history_worked_night_prev_day)
                        or (d > 0 and (sid, d - 1, ShiftType.NIGHT) in locked_lookup)
                    )

                    if has_locked_day and has_locked_prev_night:
                        model.add_at_most_one(x[sid, d, st] for st in ShiftType)
                    elif strict_fairness:
                        if d == 0:
                            ne_expr: cp_model.LinearExprT = (
                                1
                                if sid in solver_input.history_worked_night_prev_day
                                else x[sid, 0, ShiftType.NIGHT]
                            )
                        else:
                            ne_expr = (
                                x[sid, d, ShiftType.NIGHT] + x[sid, d - 1, ShiftType.NIGHT]
                            )

                        if _day_type(dt, solver_input.calendar_days) == DayType.WEEKDAY:
                            model.add(
                                ne_expr
                                + x[sid, d, ShiftType.NOON]
                                + x[sid, d, ShiftType.MORNING]
                                == 1
                            )
                        else:
                            model.add(
                                ne_expr
                                + x[sid, d, ShiftType.NOON]
                                + x[sid, d, ShiftType.MORNING]
                                <= 1
                            )
                    else:
                        ne = model.new_bool_var(f"night_exc_{sid}_{d}")
                        if d == 0:
                            if sid in solver_input.history_worked_night_prev_day:
                                model.add(ne == 1)
                            else:
                                model.add(ne == x[sid, 0, ShiftType.NIGHT])
                        else:
                            model.add_max_equality(
                                ne, [x[sid, d, ShiftType.NIGHT], x[sid, d - 1, ShiftType.NIGHT]]
                            )
                        if _day_type(dt, solver_input.calendar_days) == DayType.WEEKDAY:
                            model.add(
                                ne
                                + x[sid, d, ShiftType.NOON]
                                + x[sid, d, ShiftType.MORNING]
                                == 1
                            )
                        else:
                            model.add(
                                x[sid, d, ShiftType.MORNING] + x[sid, d, ShiftType.NOON]
                                <= 1 - ne
                            )

            fresh_counts[sid] = sum(b.var for b in fresh_blocks[sid]) + (
                1 if init_debt > 0 else 0
            )
            total_night_counts[sid] = (
                sum(x[sid, d, ShiftType.NIGHT] for d in range(num_days)) + init_debt
            )

        # F. Circular Queue Laps + Hard/Soft Round-Robin Balance Across Morning Staff
        if morning_ids:
            night_rank_step = (
                max(2, (weights.tier2_queue_order_deviation * 11) // 20)
                if weights.tier2_queue_order_deviation > 0
                else 0
            )
            night_lap_jump = max(
                _QUEUE_LAP_JUMP_FLOOR,
                len(morning_ids) * night_rank_step + 15_000,
            )
            self._add_circular_queue_laps(
                model=model,
                count_exprs=fresh_counts,
                ranks=night_ranks,
                deferred_ids=night_deferred,
                max_laps=min(6, max(2, num_days // 7 + 2)),
                rank_step=night_rank_step,
                lap_jump=night_lap_jump,
                deferred_bonus=_DEFERRED_PRIORITY_BONUS,
                prefix="night_lap",
                penalties=penalties,
            )

            max_possible_turns = max(
                2, min(num_iso_weeks + 1, num_days // max(1, cfg.night_turn_target_nights) + 1)
            )
            min_n_starts = model.new_int_var(0, max_possible_turns, "min_night_starts")
            max_n_starts = model.new_int_var(0, max_possible_turns, "max_night_starts")
            for sid in morning_ids:
                model.add(max_n_starts >= fresh_counts[sid])
            for sid in eligible_for_balance:
                model.add(min_n_starts <= fresh_counts[sid])
            if not eligible_for_balance:
                model.add(min_n_starts == 0)

            max_possible_nights = num_days + cfg.night_turn_max_nights
            min_n_shifts = model.new_int_var(0, max_possible_nights, "min_night_shifts")
            max_n_shifts = model.new_int_var(0, max_possible_nights, "max_night_shifts")
            for sid in morning_ids:
                model.add(max_n_shifts >= total_night_counts[sid])
            for sid in eligible_for_balance:
                model.add(min_n_shifts <= total_night_counts[sid])
            if not eligible_for_balance:
                model.add(min_n_shifts == 0)

            allowed_night_spread = (
                cfg.night_turn_target_nights if strict_window else cfg.night_turn_max_nights
            )
            if strict_fairness:
                model.add(max_n_starts - min_n_starts <= 1)
                model.add(max_n_shifts - min_n_shifts <= allowed_night_spread)
            else:
                spread_ex = model.new_int_var(0, max_possible_turns, "night_spread_ex")
                model.add(spread_ex >= max_n_starts - min_n_starts - 1)
                penalties.append(spread_ex * _TURN_REPEAT_PENALTY)

                shift_spread_ex = model.new_int_var(
                    0, max_possible_nights, "night_shift_spread_ex"
                )
                model.add(shift_spread_ex >= max_n_shifts - min_n_shifts - allowed_night_spread)
                penalties.append(shift_spread_ex * _TURN_REPEAT_PENALTY)

            # Cross-month rolling night equality (steer turns toward under-utilized staff from prior month)
            if solver_input.history_night_shifts_count:
                for sid in morning_ids:
                    hist_n = solver_input.history_night_shifts_count.get(sid, 0)
                    if hist_n > 0:
                        for d in range(num_days):
                            penalties.append(
                                x[sid, d, ShiftType.NIGHT]
                                * (hist_n * _HIST_NIGHT_PER_SHIFT_WEIGHT)
                            )

                if eligible_for_balance:
                    max_hist_n = max(
                        solver_input.history_night_shifts_count.get(sid, 0)
                        for sid in morning_ids
                    )
                    cum_ub = max_hist_n + num_days + cfg.night_turn_max_nights
                    cum_min_n = model.new_int_var(0, cum_ub, "cum_min_nights")
                    cum_max_n = model.new_int_var(0, cum_ub, "cum_max_nights")
                    for sid in eligible_for_balance:
                        cum_expr = (
                            solver_input.history_night_shifts_count.get(sid, 0)
                            + total_night_counts[sid]
                        )
                        model.add(cum_min_n <= cum_expr)
                        model.add(cum_max_n >= cum_expr)
                    penalties.append((cum_max_n - cum_min_n) * _HIST_NIGHT_SPREAD_WEIGHT)

        # G. Vacation-cutoff capacity & callback priority (only active when lanes_freed > 0)
        if lanes_freed:
            for t, freed in lanes_freed.items():
                cut_vars_t = [
                    b.var
                    for sid in morning_ids
                    for b in cutoff_blocks[sid]
                    if b.end_d in (t - 2, t - 1)
                ]
                if cut_vars_t:
                    model.add(sum(cut_vars_t) <= freed)

            for d_end in sorted(lane_drop_exit_days):
                cut_here = [
                    b.var
                    for sid in morning_ids
                    for b in cutoff_blocks[sid]
                    if b.end_d == d_end
                ]
                if not cut_here:
                    continue
                if d_end + 2 < num_days:
                    comp_here = [
                        b.var
                        for sid in morning_ids
                        for b in completion_blocks[sid]
                        if b.end_d == d_end
                    ]
                    diff_var = model.new_int_var(
                        -cfg.night_slots_required - len(morning_ids),
                        cfg.night_slots_required,
                        f"drop_diff_{d_end}",
                    )
                    model.add(diff_var == m_used[d_end] - sum(comp_here) - m_used[d_end + 2])
                    actual_drop = model.new_int_var(
                        0, cfg.night_slots_required, f"actual_drop_{d_end}"
                    )
                    model.add_max_equality(actual_drop, [diff_var, 0])
                    model.add(sum(cut_here) <= actual_drop)
                else:
                    model.add(sum(cut_here) == 0)

            min_res_offset = _CUTOFF_MIN_REST_DAYS + 1
            for d in range(num_days):
                fresh_on_d = [
                    b.var
                    for sid in morning_ids
                    for b in fresh_blocks[sid]
                    if b.start_d == d
                ]
                if not fresh_on_d:
                    continue
                any_fresh_d = model.new_bool_var(f"any_fresh_d_{d}")
                model.add_max_equality(any_fresh_d, fresh_on_d)

                for sid in morning_ids:
                    if not cutoff_blocks[sid] or (sid, dates[d]) in solver_input.absences:
                        continue
                    prior_cuts = [
                        b.var
                        for b in cutoff_blocks[sid]
                        if b.end_d + min_res_offset <= d
                    ]
                    if not prior_cuts:
                        continue
                    prior_resumes = [b.var for b in resume_blocks[sid] if b.start_d <= d]
                    sk = model.new_bool_var(f"skip_cut_cb_{sid}_{d}")
                    model.add(
                        sk
                        >= sum(prior_cuts)
                        - sum(prior_resumes)
                        + any_fresh_d
                        - 1
                    )
                    penalties.append(sk * _INTERRUPTED_SKIP_PENALTY)

        return (
            in_turn,
            blocks_by_staff,
            emerg_night,
            unexcused_emerg_vars,
            has_carry_or_cutoff,
            full_rest_days,
            fresh_counts,
        )

    # -------------------------------------------------------------------------
    # SUBMODEL: MON-SAT NOON COUPLE CIRCULAR QUEUE & TIER 1 NOON-NIGHT ISOLATION
    # -------------------------------------------------------------------------

    def _add_noon_couple_model(
        self,
        model: cp_model.CpModel,
        x: dict[tuple[int, int, ShiftType], cp_model.IntVar],
        in_turn: dict[tuple[int, int], cp_model.IntVar],
        blocks_by_staff: dict[int, list[_TurnBlock]],
        emerg_night: dict[tuple[int, int], cp_model.IntVar],
        has_carry_or_cutoff: dict[int, bool],
        full_rest_days: int,
        dates: list[date],
        morning_ids: list[int],
        solver_input: SolverInput,
        penalties: list[cp_model.LinearExprT],
        strict_fairness: bool,
        strict_window: bool,
    ) -> tuple[
        dict[tuple[tuple[int, int], int], cp_model.IntVar],
        list[tuple[int, int, cp_model.IntVar]],
        list[tuple[int, cp_model.IntVar]],
        dict[int, cp_model.LinearExprT],
    ]:
        weights = solver_input.config.tier_weights
        morning_set = set(morning_ids)

        active_couples = [
            c
            for c in solver_input.noon_couples
            if c.is_active and c.member_a_id in morning_set
        ]

        week_days: dict[tuple[int, int], list[int]] = defaultdict(list)
        all_week_days: dict[tuple[int, int], list[int]] = defaultdict(list)
        for d, dt in enumerate(dates):
            iso = dt.isocalendar()
            all_week_days[(iso.year, iso.week)].append(d)
            if _day_type(dt, solver_input.calendar_days) != DayType.SUNDAY:
                week_days[(iso.year, iso.week)].append(d)

        ordered_weeks = sorted(week_days.keys())
        num_weeks = len(ordered_weeks)

        noon_queue_entries = solver_input.queues.get(CycleType.NOON, ())
        noon_ranks = _compute_standard_ranks(
            [c.id for c in active_couples],
            noon_queue_entries,
        )
        noon_deferred = _get_deferred_ids(noon_queue_entries)

        avail_weeks_count: dict[int, int] = defaultdict(int)
        couple_week_avail: dict[tuple[tuple[int, int], int], bool] = {}
        for wk in ordered_weeks:
            days_in_week = week_days[wk]
            for c in active_couples:
                all_present = all(
                    (mid, dates[d]) not in solver_input.absences
                    for d in days_in_week
                    for mid in c.member_ids
                    if mid in morning_set
                )
                couple_week_avail[(wk, c.id)] = all_present
                if all_present:
                    avail_weeks_count[c.id] += 1

        eff_couples = [c for c in active_couples if avail_weeks_count[c.id] > 0]
        eligible_noon_min = [
            c
            for c in eff_couples
            if avail_weeks_count[c.id] >= max(1, int(0.70 * num_weeks))
        ]
        if not eligible_noon_min:
            eligible_noon_min = eff_couples

        week_couple_vars: dict[tuple[tuple[int, int], int], cp_model.IntVar] = {}
        couple_active_on_day: dict[tuple[int, int], cp_model.IntVar] = {}

        for w_idx, week_key in enumerate(ordered_weeks):
            days_in_week = week_days[week_key]
            wk_first_dt = dates[days_in_week[0]]
            wk_monday = wk_first_dt - timedelta(days=wk_first_dt.weekday())
            week_vars = []

            for c in active_couples:
                wc = model.new_bool_var(f"wc_{w_idx}_{c.id}")
                week_couple_vars[(week_key, c.id)] = wc
                week_vars.append(wc)

                if strict_fairness and not couple_week_avail[(week_key, c.id)]:
                    model.add(wc == 0)

                # Tiny chronological FIFO tie-breaker (rank pricing lives on circular laps below)
                penalties.append(wc * (noon_ranks[c.id] * (num_weeks - w_idx)))

                if w_idx > 0:
                    prev_wc = week_couple_vars[(ordered_weeks[w_idx - 1], c.id)]
                    if strict_fairness and len(eff_couples) >= 2:
                        model.add_at_most_one([wc, prev_wc])
                    else:
                        b2b = model.new_bool_var(f"noon_b2b_{w_idx}_{c.id}")
                        model.add(b2b >= wc + prev_wc - 1)
                        penalties.append(b2b * weights.tier3_incompatible_pair)

                # Cross-month Noon spacing (Monday-to-Monday ISO week distance)
                last_noon_dt = solver_input.history_last_noon_date.get(c.id)
                if last_noon_dt is not None and last_noon_dt < solver_input.start_date:
                    last_monday = last_noon_dt - timedelta(days=last_noon_dt.weekday())
                    weeks_apart = (wk_monday - last_monday).days // 7
                    if weeks_apart == 1:
                        if strict_fairness and len(eff_couples) >= 2:
                            model.add(wc == 0)
                        else:
                            penalties.append(wc * weights.tier3_incompatible_pair)
                    elif 1 < weeks_apart < len(eff_couples):
                        if strict_window:
                            model.add(wc == 0)
                        else:
                            penalties.append(wc * _NOON_REPEAT_PENALTY)

                hist_nw = solver_input.history_noon_weeks_count.get(c.id, 0)
                if hist_nw > 0:
                    penalties.append(wc * (hist_nw * _HIST_NOON_PER_WEEK_WEIGHT))

                if not strict_fairness:
                    for d in days_in_week:
                        dt = dates[d]
                        ca = model.new_bool_var(f"ca_{c.id}_{d}")
                        couple_active_on_day[(c.id, d)] = ca
                        model.add(ca <= wc)

                        for mid in c.member_ids:
                            if mid in morning_set and (mid, dt) not in solver_input.absences:
                                model.add(x[mid, d, ShiftType.NOON] >= ca)

            if week_vars:
                model.add_exactly_one(week_vars)

        member_to_couples: dict[int, list[int]] = defaultdict(list)
        for c in active_couples:
            for mid in c.member_ids:
                member_to_couples[mid].append(c.id)

        for week_key in ordered_weeks:
            for d in week_days[week_key]:
                dt = dates[d]
                for mid in morning_ids:
                    cids = member_to_couples.get(mid, [])
                    if not cids:
                        model.add(x[mid, d, ShiftType.NOON] == 0)
                    elif strict_fairness:
                        if (mid, dt) not in solver_input.absences:
                            model.add(
                                x[mid, d, ShiftType.NOON]
                                == sum(week_couple_vars[(week_key, cid)] for cid in cids)
                            )
                    else:
                        model.add(
                            x[mid, d, ShiftType.NOON]
                            <= sum(couple_active_on_day[(cid, d)] for cid in cids)
                        )

        noon_repeat_vars: list[tuple[int, cp_model.IntVar]] = []
        staff_noon_weeks: dict[int, cp_model.LinearExprT] = {}
        if active_couples and num_weeks > 0:
            total_w_by_c = {
                c.id: sum(week_couple_vars[(wk, c.id)] for wk in ordered_weeks)
                for c in active_couples
            }
            for mid in morning_ids:
                cids = member_to_couples.get(mid, [])
                if cids:
                    staff_noon_weeks[mid] = sum(total_w_by_c[cid] for cid in cids)

            noon_rank_step = (
                max(1, (weights.tier2_queue_order_deviation * 4) // 5)
                if weights.tier2_queue_order_deviation > 0
                else 0
            )
            noon_lap_jump = max(
                _QUEUE_LAP_JUMP_FLOOR,
                len(active_couples) * noon_rank_step + 15_000,
            )
            self._add_circular_queue_laps(
                model=model,
                count_exprs=total_w_by_c,
                ranks=noon_ranks,
                deferred_ids=noon_deferred,
                max_laps=min(6, num_weeks),
                rank_step=noon_rank_step,
                lap_jump=noon_lap_jump,
                deferred_bonus=_DEFERRED_PRIORITY_BONUS,
                prefix="noon_lap",
                penalties=penalties,
            )

            win_len = min(len(eff_couples), num_weeks)

            if strict_fairness:
                use_direct_bounds = (
                    len(eff_couples) > 0
                    and len(eff_couples) == len(active_couples)
                    and len(eligible_noon_min) == len(eff_couples)
                    and all(
                        avail_weeks_count[c.id] >= (num_weeks // len(eff_couples))
                        for c in eff_couples
                    )
                )
                if use_direct_bounds:
                    min_fair = num_weeks // len(eff_couples)
                    max_fair = (num_weeks + len(eff_couples) - 1) // len(eff_couples)
                    for c in eff_couples:
                        model.add(total_w_by_c[c.id] >= min_fair)
                        model.add(total_w_by_c[c.id] <= max_fair)
                else:
                    min_noon_w = model.new_int_var(0, num_weeks, "min_noon_weeks")
                    max_noon_w = model.new_int_var(0, num_weeks, "max_noon_weeks")
                    for c in active_couples:
                        model.add(max_noon_w >= total_w_by_c[c.id])
                    for c in eligible_noon_min:
                        model.add(min_noon_w <= total_w_by_c[c.id])
                    if not eligible_noon_min:
                        model.add(min_noon_w == 0)
                    model.add(max_noon_w - min_noon_w <= 1)

                if win_len >= 2:
                    for c in eff_couples:
                        for w0 in range(num_weeks - win_len + 1):
                            win_vars = [
                                week_couple_vars[(ordered_weeks[k], c.id)]
                                for k in range(w0, w0 + win_len)
                            ]
                            if strict_window:
                                model.add_at_most_one(win_vars)
                            else:
                                win_ex = model.new_int_var(
                                    0, win_len, f"noon_win_{c.id}_{w0}"
                                )
                                model.add(win_ex >= sum(win_vars) - 1)
                                penalties.append(win_ex * _NOON_REPEAT_PENALTY)
            else:
                num_c = max(1, len(eff_couples) or len(active_couples))
                min_fair_weeks = num_weeks // num_c
                max_fair_weeks = (num_weeks + num_c - 1) // num_c

                for c in active_couples:
                    total_w = total_w_by_c[c.id]
                    over_w = model.new_int_var(0, num_weeks, f"noon_over_{c.id}")
                    model.add(over_w >= total_w - max_fair_weeks)
                    noon_repeat_vars.append((c.id, over_w))
                    penalties.append(over_w * _NOON_REPEAT_PENALTY)

                    if min_fair_weeks > 0 and c in eligible_noon_min:
                        under_w = model.new_int_var(0, num_weeks, f"noon_under_{c.id}")
                        model.add(under_w >= min_fair_weeks - total_w)
                        penalties.append(under_w * _NOON_REPEAT_PENALTY)

                    if win_len >= 2:
                        for w0 in range(num_weeks - win_len + 1):
                            win_ex = model.new_int_var(
                                0, win_len, f"noon_win_{c.id}_{w0}"
                            )
                            model.add(
                                win_ex
                                >= sum(
                                    week_couple_vars[(ordered_weeks[k], c.id)]
                                    for k in range(w0, w0 + win_len)
                                )
                                - 1
                            )
                            penalties.append(win_ex * _NOON_REPEAT_PENALTY)

            # Cross-month rolling Noon-week cumulative balance
            if solver_input.history_noon_weeks_count and eligible_noon_min:
                max_hist_nw = max(
                    solver_input.history_noon_weeks_count.get(c.id, 0)
                    for c in active_couples
                )
                cum_min_nw = model.new_int_var(0, max_hist_nw + num_weeks, "cum_min_noon_w")
                cum_max_nw = model.new_int_var(0, max_hist_nw + num_weeks, "cum_max_noon_w")
                for c in eligible_noon_min:
                    cum_nw = (
                        solver_input.history_noon_weeks_count.get(c.id, 0)
                        + total_w_by_c[c.id]
                    )
                    model.add(cum_min_nw <= cum_nw)
                    model.add(cum_max_nw >= cum_nw)
                penalties.append((cum_max_nw - cum_min_nw) * _HIST_NOON_SPREAD_WEIGHT)

        # Tier 1: Noon-Night Isolation across all 7 days of the ISO week (including Sunday)
        nn_penalty = max(weights.tier1_noon_night_overlap, _NOON_NIGHT_ISOLATION_FLOOR)
        noon_night_overlap_vars: list[tuple[int, int, cp_model.IntVar]] = []

        if strict_fairness:
            for week_key in ordered_weeks:
                wk_all_days = set(all_week_days[week_key])
                wk_mon_sat = set(week_days[week_key])
                for c in active_couples:
                    wc = week_couple_vars[(week_key, c.id)]
                    for mid in c.member_ids:
                        if mid not in morning_set:
                            continue
                        touching = [
                            b.var
                            for b in blocks_by_staff[mid]
                            if any(b.start_d <= d <= b.end_d for d in wk_all_days)
                            or (b.end_d + 1 in wk_mon_sat)
                        ]
                        emerg_touching = [
                            emerg_night[mid, d]
                            for d in wk_all_days
                            if (mid, d) in emerg_night
                        ]
                        if not touching and not emerg_touching:
                            continue

                        if (
                            full_rest_days >= 8
                            and not has_carry_or_cutoff.get(mid, False)
                            and not emerg_touching
                        ):
                            model.add_at_most_one([wc, *touching])
                        else:
                            model.add(
                                sum(touching) + sum(emerg_touching) == 0
                            ).only_enforce_if(wc)
        else:
            for week_key in ordered_weeks:
                for d in all_week_days[week_key]:
                    for c in active_couples:
                        wc = week_couple_vars[(week_key, c.id)]
                        for mid in c.member_ids:
                            if mid in morning_set:
                                ov = model.new_bool_var(f"nn_ov_{mid}_{d}")
                                model.add(ov >= wc + in_turn[(mid, d)] - 1)
                                noon_night_overlap_vars.append((mid, d, ov))
                                penalties.append(ov * nn_penalty)

        return week_couple_vars, noon_night_overlap_vars, noon_repeat_vars, staff_noon_weeks

    # -------------------------------------------------------------------------
    # SUBMODEL: SUNDAY & HOLIDAY CIRCULAR QUEUES + ROUND-ROBIN FAIRNESS
    # -------------------------------------------------------------------------

    def _add_sunday_and_holiday_queues(
        self,
        model: cp_model.CpModel,
        x: dict[tuple[int, int, ShiftType], cp_model.IntVar],
        dates: list[date],
        morning_ids: list[int],
        locked_lookup: dict[tuple[int, int, ShiftType], AssignmentOrigin],
        solver_input: SolverInput,
        penalties: list[cp_model.LinearExprT],
        strict_fairness: bool,
        strict_window: bool,
    ) -> None:
        cfg = solver_input.config
        weights = cfg.tier_weights
        weight = weights.tier2_queue_order_deviation
        sun_rank_step = max(1, (weight * 2) // 5) if weight > 0 else 0

        sun_m_entries = solver_input.queues.get(CycleType.SUNDAY_MORNING, ())
        sun_n_entries = solver_input.queues.get(CycleType.SUNDAY_NOON, ())
        norm_hol_entries = solver_input.queues.get(CycleType.NORMAL_HOLIDAY, ())

        sun_m_ranks = _compute_standard_ranks(morning_ids, sun_m_entries)
        sun_n_ranks = _compute_standard_ranks(morning_ids, sun_n_entries)
        norm_hol_ranks = _compute_standard_ranks(morning_ids, norm_hol_entries)
        spec_hol_ranks = {
            sh_id: _compute_standard_ranks(morning_ids, entries)
            for sh_id, entries in solver_input.special_holiday_queues.items()
        }

        sunday_days: list[int] = []
        normal_holiday_days: list[int] = []

        for d, dt in enumerate(dates):
            day_info = solver_input.calendar_days.get(dt)
            day_type = _day_type(dt, solver_input.calendar_days)

            if day_type == DayType.SUNDAY:
                sunday_days.append(d)
            elif day_type == DayType.NORMAL_HOLIDAY:
                normal_holiday_days.append(d)
            elif day_type == DayType.SPECIAL_HOLIDAY and day_info and day_info.special_holiday_id:
                ranks = spec_hol_ranks.get(day_info.special_holiday_id, {})
                for sid in morning_ids:
                    r = ranks.get(sid, len(morning_ids))
                    for st in (ShiftType.MORNING, ShiftType.NOON):
                        penalties.append(x[sid, d, st] * (r * weight))

        # Tiny chronological FIFO tie-breakers (rank pricing lives on circular laps below)
        num_suns = len(sunday_days)
        for s_idx, d in enumerate(sunday_days):
            rem = num_suns - s_idx
            for sid in morning_ids:
                penalties.append(x[sid, d, ShiftType.MORNING] * (sun_m_ranks[sid] * rem))
                penalties.append(x[sid, d, ShiftType.NOON] * (sun_n_ranks[sid] * rem))

        num_hols = len(normal_holiday_days)
        for h_idx, d in enumerate(normal_holiday_days):
            rem = num_hols - h_idx
            for sid in morning_ids:
                for st in (ShiftType.MORNING, ShiftType.NOON):
                    penalties.append(x[sid, d, st] * (norm_hol_ranks[sid] * rem))

        if morning_ids and sunday_days:
            cnt_sm_by_sid = {
                sid: sum(x[sid, d, ShiftType.MORNING] for d in sunday_days)
                for sid in morning_ids
            }
            cnt_sn_by_sid = {
                sid: sum(x[sid, d, ShiftType.NOON] for d in sunday_days)
                for sid in morning_ids
            }
            cnt_tot_by_sid = {
                sid: cnt_sm_by_sid[sid] + cnt_sn_by_sid[sid]
                for sid in morning_ids
            }

            sun_lap_jump = max(
                _QUEUE_LAP_JUMP_FLOOR,
                len(morning_ids) * sun_rank_step + 15_000,
            )
            self._add_circular_queue_laps(
                model=model,
                count_exprs=cnt_sm_by_sid,
                ranks=sun_m_ranks,
                deferred_ids=_get_deferred_ids(sun_m_entries),
                max_laps=min(6, num_suns),
                rank_step=sun_rank_step,
                lap_jump=sun_lap_jump,
                deferred_bonus=_DEFERRED_PRIORITY_BONUS,
                prefix="sun_m_lap",
                penalties=penalties,
            )
            self._add_circular_queue_laps(
                model=model,
                count_exprs=cnt_sn_by_sid,
                ranks=sun_n_ranks,
                deferred_ids=_get_deferred_ids(sun_n_entries),
                max_laps=min(6, num_suns),
                rank_step=sun_rank_step,
                lap_jump=sun_lap_jump,
                deferred_bonus=_DEFERRED_PRIORITY_BONUS,
                prefix="sun_n_lap",
                penalties=penalties,
            )
            self._add_circular_queue_laps(
                model=model,
                count_exprs=cnt_tot_by_sid,
                ranks={sid: 0 for sid in morning_ids},
                deferred_ids=set(),
                max_laps=min(6, num_suns),
                rank_step=0,
                lap_jump=_SUNDAY_TOTAL_LAP_JUMP,
                deferred_bonus=0,
                prefix="sun_tot_lap",
                penalties=penalties,
            )

            avail_suns = {
                sid: sum(
                    1 for d in sunday_days if (sid, dates[d]) not in solver_input.absences
                )
                for sid in morning_ids
            }
            eligible_sun = [
                sid for sid in morning_ids if avail_suns[sid] >= max(1, int(0.75 * num_suns))
            ]

            n_m = len(morning_ids)
            total_sm = num_suns * cfg.sunday_morning_slots
            total_sn = num_suns * cfg.sunday_noon_slots
            total_st = total_sm + total_sn
            min_sm_c, max_sm_c = total_sm // n_m, (total_sm + n_m - 1) // n_m
            min_sn_c, max_sn_c = total_sn // n_m, (total_sn + n_m - 1) // n_m
            min_st_c, max_st_c = total_st // n_m, (total_st + n_m - 1) // n_m

            use_direct_sun = (
                strict_fairness
                and len(eligible_sun) == n_m
                and all(avail_suns[sid] >= max_st_c for sid in morning_ids)
            )

            if use_direct_sun:
                for sid in morning_ids:
                    model.add(cnt_sm_by_sid[sid] >= min_sm_c)
                    model.add(cnt_sm_by_sid[sid] <= max_sm_c)
                    model.add(cnt_sn_by_sid[sid] >= min_sn_c)
                    model.add(cnt_sn_by_sid[sid] <= max_sn_c)
                    model.add(cnt_tot_by_sid[sid] >= min_st_c)
                    model.add(cnt_tot_by_sid[sid] <= max_st_c)
            else:
                min_sm = model.new_int_var(0, num_suns, "min_sun_m")
                max_sm = model.new_int_var(0, num_suns, "max_sun_m")
                min_sn = model.new_int_var(0, num_suns, "min_sun_n")
                max_sn = model.new_int_var(0, num_suns, "max_sun_n")
                min_st = model.new_int_var(0, num_suns, "min_sun_tot")
                max_st = model.new_int_var(0, num_suns, "max_sun_tot")

                for sid in morning_ids:
                    model.add(max_sm >= cnt_sm_by_sid[sid])
                    model.add(max_sn >= cnt_sn_by_sid[sid])
                    model.add(max_st >= cnt_tot_by_sid[sid])
                    if sid in eligible_sun:
                        model.add(min_sm <= cnt_sm_by_sid[sid])
                        model.add(min_sn <= cnt_sn_by_sid[sid])
                        model.add(min_st <= cnt_tot_by_sid[sid])

                if not eligible_sun:
                    model.add(min_sm == 0)
                    model.add(min_sn == 0)
                    model.add(min_st == 0)

                if strict_fairness:
                    model.add(max_sm - min_sm <= 1)
                    model.add(max_sn - min_sn <= 1)
                    model.add(max_st - min_st <= 1)
                else:
                    for name, hi, lo in (
                        ("sun_m_sp", max_sm, min_sm),
                        ("sun_n_sp", max_sn, min_sn),
                        ("sun_t_sp", max_st, min_st),
                    ):
                        sp = model.new_int_var(0, num_suns, name)
                        model.add(sp >= hi - lo - 1)
                        penalties.append(sp * _SUNDAY_REPEAT_PENALTY)

            sun_slots_total = cfg.sunday_morning_slots + cfg.sunday_noon_slots
            if num_suns >= 2 and len(eligible_sun) >= 2 * sun_slots_total + 3:
                for sid in morning_ids:
                    for i in range(num_suns - 1):
                        d0, d1 = sunday_days[i], sunday_days[i + 1]
                        pair_vars = [
                            x[sid, d0, ShiftType.MORNING],
                            x[sid, d0, ShiftType.NOON],
                            x[sid, d1, ShiftType.MORNING],
                            x[sid, d1, ShiftType.NOON],
                        ]
                        if strict_window:
                            model.add_at_most_one(pair_vars)
                        else:
                            b2b = model.new_bool_var(f"sun_b2b_{sid}_{i}")
                            model.add(b2b >= sum(pair_vars) - 1)
                            penalties.append(b2b * weights.tier3_incompatible_pair)

            # Boundary Sunday cooldown (no back-to-back across last Sunday of prior month)
            first_sun_d = sunday_days[0]
            first_sun_dt = dates[first_sun_d]
            for sid in morning_ids:
                last_sun_dt = solver_input.history_last_sunday_date.get(sid)
                if last_sun_dt is None or not (0 < (first_sun_dt - last_sun_dt).days <= 7):
                    continue
                if (
                    (sid, first_sun_d, ShiftType.MORNING) in locked_lookup
                    or (sid, first_sun_d, ShiftType.NOON) in locked_lookup
                ):
                    continue
                first_pair = (
                    x[sid, first_sun_d, ShiftType.MORNING]
                    + x[sid, first_sun_d, ShiftType.NOON]
                )
                if strict_window and len(eligible_sun) >= 2 * sun_slots_total + 3:
                    model.add(first_pair == 0)
                else:
                    penalties.append(first_pair * weights.tier3_incompatible_pair)

            # Cross-month rolling Sunday equality
            if (
                solver_input.history_sunday_morning_count
                or solver_input.history_sunday_noon_count
            ):
                for sid in morning_ids:
                    hist_sm = solver_input.history_sunday_morning_count.get(sid, 0)
                    hist_sn = solver_input.history_sunday_noon_count.get(sid, 0)
                    hist_st = hist_sm + hist_sn
                    if hist_st > 0:
                        for d in sunday_days:
                            penalties.append(
                                x[sid, d, ShiftType.MORNING]
                                * (
                                    hist_sm * _HIST_SUN_ROLE_WEIGHT
                                    + hist_st * _HIST_SUN_TOTAL_WEIGHT
                                )
                            )
                            penalties.append(
                                x[sid, d, ShiftType.NOON]
                                * (
                                    hist_sn * _HIST_SUN_ROLE_WEIGHT
                                    + hist_st * _HIST_SUN_TOTAL_WEIGHT
                                )
                            )

                if eligible_sun:
                    max_hist_st = max(
                        solver_input.history_sunday_morning_count.get(sid, 0)
                        + solver_input.history_sunday_noon_count.get(sid, 0)
                        for sid in morning_ids
                    )
                    cum_min_st = model.new_int_var(0, max_hist_st + num_suns, "cum_min_sun")
                    cum_max_st = model.new_int_var(0, max_hist_st + num_suns, "cum_max_sun")
                    for sid in eligible_sun:
                        hist_st = (
                            solver_input.history_sunday_morning_count.get(sid, 0)
                            + solver_input.history_sunday_noon_count.get(sid, 0)
                        )
                        cum_st = hist_st + cnt_tot_by_sid[sid]
                        model.add(cum_min_st <= cum_st)
                        model.add(cum_max_st >= cum_st)
                    penalties.append((cum_max_st - cum_min_st) * _HIST_SUN_SPREAD_WEIGHT)

        if morning_ids and normal_holiday_days:
            cnt_hol_by_sid = {
                sid: sum(
                    x[sid, d, ShiftType.MORNING] + x[sid, d, ShiftType.NOON]
                    for d in normal_holiday_days
                )
                for sid in morning_ids
            }
            hol_lap_jump = max(
                _QUEUE_LAP_JUMP_FLOOR,
                len(morning_ids) * sun_rank_step + 15_000,
            )
            self._add_circular_queue_laps(
                model=model,
                count_exprs=cnt_hol_by_sid,
                ranks=norm_hol_ranks,
                deferred_ids=_get_deferred_ids(norm_hol_entries),
                max_laps=min(6, num_hols),
                rank_step=sun_rank_step,
                lap_jump=hol_lap_jump,
                deferred_bonus=_DEFERRED_PRIORITY_BONUS,
                prefix="hol_lap",
                penalties=penalties,
            )

            hol_slots = cfg.holiday_morning_slots + cfg.holiday_noon_slots
            max_hol = max(
                1,
                (num_hols * hol_slots + len(morning_ids) - 1) // len(morning_ids),
            )
            for sid in morning_ids:
                ex_h = model.new_int_var(0, num_hols, f"hol_rep_{sid}")
                model.add(ex_h >= cnt_hol_by_sid[sid] - max_hol)
                penalties.append(ex_h * _SUNDAY_REPEAT_PENALTY)

    # -------------------------------------------------------------------------
    # SUBMODEL: INTERPERSONAL RELATIONS (TIER 3 & TIER 4)
    # -------------------------------------------------------------------------

    def _add_interpersonal_relations(
        self,
        model: cp_model.CpModel,
        x: dict[tuple[int, int, ShiftType], cp_model.IntVar],
        dates: list[date],
        all_staff_ids: list[int],
        solver_input: SolverInput,
        penalties: list[cp_model.LinearExprT],
    ) -> list[tuple[int, int, int, ShiftType, cp_model.IntVar]]:
        weights = solver_input.config.tier_weights
        staff_set = set(all_staff_ids)
        incompat_vars: list[tuple[int, int, int, ShiftType, cp_model.IntVar]] = []

        for a_id, b_id in solver_input.incompatible_pairs:
            if a_id not in staff_set or b_id not in staff_set:
                continue
            for d, dt in enumerate(dates):
                day_type = _day_type(dt, solver_input.calendar_days)
                checked_shifts = (
                    (ShiftType.MORNING, ShiftType.NOON, ShiftType.NIGHT)
                    if day_type == DayType.SUNDAY
                    else (ShiftType.NOON, ShiftType.NIGHT)
                )
                for st in checked_shifts:
                    flag = model.new_bool_var(f"incompat_{a_id}_{b_id}_{d}_{st.value}")
                    model.add(flag >= x[a_id, d, st] + x[b_id, d, st] - 1)
                    incompat_vars.append((a_id, b_id, d, st, flag))
                    penalties.append(flag * weights.tier3_incompatible_pair)

        for a_id, b_id in solver_input.preferred_night_pairs:
            if a_id not in staff_set or b_id not in staff_set:
                continue
            for d in range(len(dates)):
                together = model.new_bool_var(f"pref_n_{a_id}_{b_id}_{d}")
                model.add(together <= x[a_id, d, ShiftType.NIGHT])
                model.add(together <= x[b_id, d, ShiftType.NIGHT])
                model.add(together >= x[a_id, d, ShiftType.NIGHT] + x[b_id, d, ShiftType.NIGHT] - 1)
                penalties.append((1 - together) * weights.tier4_split_preferred_pair)

        return incompat_vars

    # -------------------------------------------------------------------------
    # SOLUTION EXTRACTION & AUDIT REPORTING
    # -------------------------------------------------------------------------

    def _extract_solution(
        self,
        solver: cp_model.CpSolver,
        status_name: str,
        solve_ms: float,
        solver_input: SolverInput,
        dates: list[date],
        active_staff: list,
        morning_ids: list[int],
        x: dict[tuple[int, int, ShiftType], cp_model.IntVar],
        blocks_by_staff: dict[int, list[_TurnBlock]],
        emerg_night: dict[tuple[int, int], cp_model.IntVar],
        unexcused_emerg_vars: list[tuple[int, int, cp_model.IntVar]],
        week_couple_vars: dict[tuple[tuple[int, int], int], cp_model.IntVar],
        locked_lookup: dict[tuple[int, int, ShiftType], AssignmentOrigin],
        gap_vars: list[tuple[int, ShiftType, cp_model.IntVar]],
        consec_vars: list[tuple[int, int, cp_model.IntVar]],
        ded_idle_vars: list[tuple[int, int, cp_model.IntVar]],
        noon_night_overlap_vars: list[tuple[int, int, cp_model.IntVar]],
        noon_repeat_vars: list[tuple[int, cp_model.IntVar]],
        incompat_vars: list[tuple[int, int, int, ShiftType, cp_model.IntVar]],
    ) -> SolverOutput:
        num_days = len(dates)
        cfg = solver_input.config
        weights = cfg.tier_weights
        staff_by_id = {s.id: s for s in active_staff}

        # 1. Reconstruct Morning-to-Night Replacement Turns directly from selected blocks
        night_turns: list[PlannedNightTurn] = []
        turn_index_by_staff_day: dict[tuple[int, int], int] = {}

        for sid in morning_ids:
            chosen = sorted(
                (b for b in blocks_by_staff[sid] if solver.value(b.var) == 1),
                key=lambda b: b.start_d,
            )
            has_resume = any(b.kind == "RESUME" for b in chosen)

            for b in chosen:
                start_dt = (
                    b.carry_start_date
                    if (
                        b.carry_start_date is not None
                        and b.kind in ("CARRY_ACTIVE", "CUTOFF")
                        and b.prior_nights > 0
                    )
                    else dates[b.start_d]
                )
                end_dt = dates[b.end_d]

                if b.kind == "RESUME":
                    total_done = b.target_n
                else:
                    total_done = b.prior_nights + b.k

                if b.kind == "CUTOFF" and has_resume:
                    t_status = TurnStatus.COMPLETED
                elif total_done >= b.target_n:
                    t_status = TurnStatus.COMPLETED
                elif b.start_d + 2 * b.k >= num_days or b.end_d == num_days - 1:
                    t_status = TurnStatus.ACTIVE
                else:
                    t_status = TurnStatus.INTERRUPTED

                turn_idx = len(night_turns)
                night_turns.append(
                    PlannedNightTurn(
                        staff_id=sid,
                        start_date=start_dt,
                        end_date=end_dt,
                        morning_excuse_until=end_dt + timedelta(days=1),
                        nights_worked_in_horizon=b.k,
                        total_completed_nights=total_done,
                        target_nights=b.target_n,
                        status=t_status,
                        carried_from_block_id=b.carried_block_id,
                    )
                )
                for day_idx in b.nights:
                    turn_index_by_staff_day[(sid, day_idx)] = turn_idx

            # Handle any locked/emergency single-night fallbacks
            emerg_days = [
                d
                for d in range(num_days)
                if (sid, d) in emerg_night and solver.value(emerg_night[sid, d]) == 1
            ]
            if emerg_days:
                seg_days = [emerg_days[0]]
                groups: list[list[int]] = []
                for d_val in emerg_days[1:]:
                    if d_val - seg_days[-1] <= 2:
                        seg_days.append(d_val)
                    else:
                        groups.append(seg_days)
                        seg_days = [d_val]
                groups.append(seg_days)

                for grp in groups:
                    end_dt = dates[grp[-1]]
                    t_status = (
                        TurnStatus.COMPLETED
                        if len(grp) >= cfg.night_turn_target_nights
                        else (
                            TurnStatus.ACTIVE
                            if grp[-1] >= num_days - 2
                            else TurnStatus.INTERRUPTED
                        )
                    )
                    turn_idx = len(night_turns)
                    night_turns.append(
                        PlannedNightTurn(
                            staff_id=sid,
                            start_date=dates[grp[0]],
                            end_date=end_dt,
                            morning_excuse_until=end_dt + timedelta(days=1),
                            nights_worked_in_horizon=len(grp),
                            total_completed_nights=len(grp),
                            target_nights=cfg.night_turn_target_nights,
                            status=t_status,
                        )
                    )
                    for day_idx in grp:
                        turn_index_by_staff_day[(sid, day_idx)] = turn_idx

        # 2. Extract Assignments & Compensation Events (RH_DAY & HOLIDAY_PAY)
        assignments: list[PlannedAssignment] = []
        compensations: list[PlannedCompensation] = []

        for d, dt in enumerate(dates):
            day_type = _day_type(dt, solver_input.calendar_days)
            for s in active_staff:
                for st in ShiftType:
                    if solver.value(x[s.id, d, st]) != 1:
                        continue

                    if (s.id, d, st) in locked_lookup:
                        origin = locked_lookup[(s.id, d, st)]
                    elif s.role == StaffRole.NIGHT and st == ShiftType.NIGHT:
                        origin = AssignmentOrigin.DEDICATED
                    else:
                        origin = AssignmentOrigin.AUTO_CYCLE

                    assignments.append(
                        PlannedAssignment(
                            shift_date=dt,
                            shift_type=st,
                            staff_id=s.id,
                            origin=origin,
                            night_turn_index=(
                                turn_index_by_staff_day.get((s.id, d))
                                if st == ShiftType.NIGHT
                                else None
                            ),
                        )
                    )

                    if (
                        s.role == StaffRole.MORNING
                        and st == ShiftType.NIGHT
                        and dt.weekday() in (5, 6)
                    ):
                        compensations.append(
                            PlannedCompensation(
                                staff_id=s.id,
                                shift_date=dt,
                                shift_type=st,
                                compensation_type=CompensationType.RH_DAY,
                                units=1.0,
                            )
                        )

                    if day_type in (DayType.NORMAL_HOLIDAY, DayType.SPECIAL_HOLIDAY):
                        compensations.append(
                            PlannedCompensation(
                                staff_id=s.id,
                                shift_date=dt,
                                shift_type=st,
                                compensation_type=CompensationType.HOLIDAY_PAY,
                                units=1.0,
                            )
                        )

        # 3. Weekly Noon Couples Selected
        weekly_couples: dict[tuple[int, int], int] = {}
        for (week_key, cid), var in week_couple_vars.items():
            if solver.value(var) == 1:
                weekly_couples[week_key] = cid

        # 4. Collect Structured Rule Violations for Audit Log
        violations: list[RuleViolation] = []

        for d, st, gvar in gap_vars:
            gap_val = solver.value(gvar)
            if gap_val > 0:
                violations.append(
                    RuleViolation(
                        tier=0,
                        code="CRITICAL_COVERAGE_GAP",
                        severity="CRITICAL",
                        message=f"Missing {gap_val} staff on {dates[d]} {st.value} shift.",
                        weight=gap_val * weights.tier0_coverage_gap,
                        shift_date=dates[d],
                        shift_type=st,
                    )
                )

        for sid, d, cvar in consec_vars:
            if solver.value(cvar) == 1:
                name = staff_by_id[sid].full_name
                violations.append(
                    RuleViolation(
                        tier=1,
                        code="CONSECUTIVE_NIGHT_REST_VIOLATION",
                        severity="HIGH",
                        message=f"{name} assigned back-to-back nights ending {dates[d]}.",
                        weight=weights.tier1_consecutive_night,
                        shift_date=dates[d],
                        shift_type=ShiftType.NIGHT,
                        staff_ids=(sid,),
                    )
                )

        for nid, d, ivar in ded_idle_vars:
            if solver.value(ivar) == 1:
                name = staff_by_id[nid].full_name
                violations.append(
                    RuleViolation(
                        tier=1,
                        code="DEDICATED_NIGHT_IDLE_GAP",
                        severity="HIGH",
                        message=(
                            f"Dedicated night staff {name} left unscheduled for 2 consecutive "
                            f"nights ({dates[d]}–{dates[d + 1]}) without absence."
                        ),
                        weight=_DEDICATED_IDLE_PENALTY,
                        shift_date=dates[d],
                        shift_type=ShiftType.NIGHT,
                        staff_ids=(nid,),
                    )
                )

        for sid, d, ovar in noon_night_overlap_vars:
            if solver.value(ovar) == 1:
                name = staff_by_id[sid].full_name
                violations.append(
                    RuleViolation(
                        tier=1,
                        code="NOON_NIGHT_ISOLATION_BREACH",
                        severity="HIGH",
                        message=f"{name} overlapped Mon-Sat Noon couple duty with Night turn on {dates[d]}.",
                        weight=weights.tier1_noon_night_overlap,
                        shift_date=dates[d],
                        staff_ids=(sid,),
                    )
                )

        for sid, d, evar in unexcused_emerg_vars:
            if solver.value(evar) == 1:
                name = staff_by_id[sid].full_name
                violations.append(
                    RuleViolation(
                        tier=2,
                        code="INCOMPLETE_NIGHT_TURN_EXIT",
                        severity="MEDIUM",
                        message=f"{name} assigned an unexcused standalone night shift on {dates[d]}.",
                        weight=_EMERGENCY_SINGLE_NIGHT_PENALTY,
                        shift_date=dates[d],
                        shift_type=ShiftType.NIGHT,
                        staff_ids=(sid,),
                    )
                )

        for cid, rvar in noon_repeat_vars:
            rep_val = solver.value(rvar)
            if rep_val > 0:
                violations.append(
                    RuleViolation(
                        tier=2,
                        code="NOON_COUPLE_REPEAT",
                        severity="MEDIUM",
                        message=f"Noon Couple #{cid} repeated {rep_val} extra week(s) before full rotation.",
                        weight=rep_val * _NOON_REPEAT_PENALTY,
                    )
                )

        for a_id, b_id, d, st, fvar in incompat_vars:
            if solver.value(fvar) == 1:
                na, nb = staff_by_id[a_id].full_name, staff_by_id[b_id].full_name
                violations.append(
                    RuleViolation(
                        tier=3,
                        code="INCOMPATIBLE_PAIR_SCHEDULED",
                        severity="LOW",
                        message=f"Incompatible staff {na} and {nb} co-scheduled on {dates[d]} {st.value}.",
                        weight=weights.tier3_incompatible_pair,
                        shift_date=dates[d],
                        shift_type=st,
                        staff_ids=(a_id, b_id),
                    )
                )

        return SolverOutput(
            status=status_name,
            objective_value=int(round(solver.objective_value)),
            solve_time_ms=solve_ms,
            assignments=tuple(assignments),
            night_turns=tuple(night_turns),
            weekly_noon_couples=weekly_couples,
            compensation_events=tuple(compensations),
            relaxed_rules=tuple(violations),
        )


# =============================================================================
# QUEUE PRIORITY & CALENDAR HELPERS
# =============================================================================


def _day_type(dt: date, overrides: dict[date, CalendarDayInfo]) -> DayType:
    if dt in overrides:
        return overrides[dt].day_type
    return DayType.SUNDAY if dt.weekday() == 6 else DayType.WEEKDAY


def _get_deferred_ids(entries: tuple[QueueEntry, ...]) -> set[int]:
    return {e.entity_id for e in entries if e.status == QueueStatus.DEFERRED}


def _compute_standard_ranks(
    entity_ids: list[int],
    entries: tuple[QueueEntry, ...],
) -> dict[int, int]:
    """
    Orders entities by persistent fairness queue priority:
      1. DEFERRED entities (oldest deferred_since timestamp first)
      2. READY / ACTIVE entities (lowest rank_order first)
      3. Unlisted entities appended in deterministic ID order
    Returns 0-based integer rank (0 = front of queue).
    """
    entry_map = {e.entity_id: e for e in entries}
    max_dt = date.max

    def sort_key(eid: int) -> tuple:
        entry = entry_map.get(eid)
        if entry is None:
            return (2, max_dt, 10**9, eid)
        if entry.status == QueueStatus.DEFERRED:
            ts = entry.deferred_since.date() if entry.deferred_since else max_dt
            return (0, ts, entry.rank_order, eid)
        return (1, max_dt, entry.rank_order, eid)

    ordered = sorted(entity_ids, key=sort_key)
    return {eid: idx for idx, eid in enumerate(ordered)}


def _compute_night_ranks(
    morning_ids: list[int],
    solver_input: SolverInput,
) -> dict[int, int]:
    """
    Orders morning staff for night replacement turns:
      0. ACTIVE / INTERRUPTED carry-over night turn blocks (oldest start_date first)
      1. DEFERRED queue entries (oldest deferred_since first)
      2. READY queue entries (lowest rank_order first)
    """
    entry_map = {
        e.entity_id: e for e in solver_input.queues.get(CycleType.NIGHT_REPLACEMENT, ())
    }
    carry_map: dict[int, ExistingNightTurn] = {}
    for blk in solver_input.existing_night_turns:
        prev = carry_map.get(blk.staff_id)
        if prev is None or blk.start_date < prev.start_date:
            carry_map[blk.staff_id] = blk

    max_dt = date.max

    def sort_key(sid: int) -> tuple:
        if sid in carry_map:
            return (0, carry_map[sid].start_date, 0, sid)
        entry = entry_map.get(sid)
        if entry is None:
            return (3, max_dt, 10**9, sid)
        if entry.status == QueueStatus.DEFERRED:
            ts = entry.deferred_since.date() if entry.deferred_since else max_dt
            return (1, ts, entry.rank_order, sid)
        return (2, max_dt, entry.rank_order, sid)

    ordered = sorted(morning_ids, key=sort_key)
    return {sid: idx for idx, sid in enumerate(ordered)}