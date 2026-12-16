from __future__ import annotations

import math
import time
from collections import defaultdict
from datetime import date, datetime, timedelta

from ortools.sat.python import cp_model

from app.solver.schemas import (
    AssignmentOrigin,
    CalendarDayInfo,
    CompensationType,
    CycleType,
    DayType,
    ExistingNightTurn,
    LockedAssignment,
    NoonCouple,
    PlannedAssignment,
    PlannedCompensation,
    PlannedNightTurn,
    QueueEntry,
    QueueStatus,
    RuleViolation,
    ShiftType,
    SolverInput,
    SolverOutput,
    StaffMember,
    StaffRole,
    TurnStatus,
)

# Small base cost per morning turn start so dedicated night staff are maximized first,
# while staying below queue_order_deviation (500) and above split_preferred_pair (100).
_MORNING_TURN_BASE_COST = 200
_DEDICATED_BALANCE_WEIGHT = 5


class LabScheduleSolver:
    """Pure-Python OR-Tools CP-SAT scheduling engine for the clinical lab."""

    def solve(
        self,
        solver_input: SolverInput,
        time_limit_seconds: float = 10.0,
        num_workers: int = 8,
    ) -> SolverOutput:
        t0 = time.perf_counter()

        if solver_input.end_date < solver_input.start_date:
            raise ValueError("end_date must be on or after start_date")

        dates = self._build_dates(solver_input.start_date, solver_input.end_date)
        num_days = len(dates)
        date_to_idx = {d: i for i, d in enumerate(dates)}

        active_staff = [s for s in solver_input.staff if s.is_active]
        staff_by_id = {s.id: s for s in active_staff}
        morning_ids = [s.id for s in active_staff if s.role == StaffRole.MORNING]
        night_ids = [s.id for s in active_staff if s.role == StaffRole.NIGHT]
        all_staff_ids = [s.id for s in active_staff]

        active_couples = [
            c
            for c in solver_input.noon_couples
            if c.is_active and all(mid in staff_by_id for mid in c.member_ids)
        ]

        day_infos = [self._resolve_day_info(d, solver_input.calendar_days) for d in dates]
        absences = {
            (sid, date_to_idx[d])
            for sid, d in solver_input.absences
            if sid in staff_by_id and d in date_to_idx
        }

        active_turns: dict[int, ExistingNightTurn] = {}
        interrupted_turns: dict[int, ExistingNightTurn] = {}
        for blk in solver_input.existing_night_turns:
            if blk.staff_id not in staff_by_id:
                continue
            if blk.status == TurnStatus.ACTIVE:
                active_turns[blk.staff_id] = blk
            elif blk.status == TurnStatus.INTERRUPTED and blk.remaining_nights > 0:
                # Keep oldest interrupted block if multiple exist
                prev = interrupted_turns.get(blk.staff_id)
                if prev is None or blk.start_date < prev.start_date:
                    interrupted_turns[blk.staff_id] = blk

        model = cp_model.CpModel()
        cfg = solver_input.config
        weights = cfg.tier_weights
        penalties: list[cp_model.LinearExprT] = []

        # Diagnostics trackers for post-solve RuleViolation extraction
        gap_vars: dict[tuple[int, ShiftType], cp_model.IntVar] = {}
        consec_vars: dict[tuple[int, int], cp_model.IntVar] = {}
        excess_turn_vars: dict[tuple[int, int], cp_model.IntVar] = {}
        noon_night_overlap_vars: dict[tuple[int, int], cp_model.IntVar] = {}
        unnecessary_incomplete_vars: dict[int, cp_model.IntVar] = {}
        incompat_vars: list[tuple[int, ShiftType, int, int, cp_model.IntVar]] = []

        # =====================================================================
        # 1. CORE SHIFT VARIABLES: x[staff_id, day_idx, shift_type]
        # =====================================================================
        x: dict[tuple[int, int, ShiftType], cp_model.IntVar] = {}
        for sid in all_staff_ids:
            is_dedicated_night = staff_by_id[sid].role == StaffRole.NIGHT
            for d in range(num_days):
                for st in ShiftType:
                    var = model.new_bool_var(f"x_{sid}_{d}_{st.value}")
                    x[sid, d, st] = var
                    if is_dedicated_night and st != ShiftType.NIGHT:
                        model.add(var == 0)

        # =====================================================================
        # 2. HARD CONSTRAINTS: ABSENCES, 1 SHIFT/DAY, LOCKED SHIFTS
        # =====================================================================
        for sid in all_staff_ids:
            for d in range(num_days):
                if (sid, d) in absences:
                    for st in ShiftType:
                        model.add(x[sid, d, st] == 0)
                else:
                    model.add(
                        x[sid, d, ShiftType.MORNING]
                        + x[sid, d, ShiftType.NOON]
                        + x[sid, d, ShiftType.NIGHT]
                        <= 1
                    )

        locked_lookup: dict[tuple[int, int, ShiftType], LockedAssignment] = {}
        for lock in solver_input.locked_assignments:
            if lock.staff_id in staff_by_id and lock.shift_date in date_to_idx:
                d_idx = date_to_idx[lock.shift_date]
                locked_lookup[lock.staff_id, d_idx, lock.shift_type] = lock
                model.add(x[lock.staff_id, d_idx, lock.shift_type] == 1)

        # =====================================================================
        # 3. COVERAGE EQUATIONS WITH TIER 0 EMERGENCY SLACK
        # =====================================================================
        for d in range(num_days):
            dt = day_infos[d].day_type

            # Daily Night coverage (Mon–Sun + Holidays)
            g_night = model.new_int_var(0, cfg.night_slots_required, f"gap_{d}_NIGHT")
            model.add(
                sum(x[sid, d, ShiftType.NIGHT] for sid in all_staff_ids) + g_night
                == cfg.night_slots_required
            )
            gap_vars[d, ShiftType.NIGHT] = g_night
            penalties.append(g_night * weights.tier0_coverage_gap)

            if dt == DayType.WEEKDAY:
                g_noon = model.new_int_var(0, cfg.noon_slots_required, f"gap_{d}_NOON")
                model.add(
                    sum(x[sid, d, ShiftType.NOON] for sid in morning_ids) + g_noon
                    == cfg.noon_slots_required
                )
                gap_vars[d, ShiftType.NOON] = g_noon
                penalties.append(g_noon * weights.tier0_coverage_gap)

            elif dt == DayType.SUNDAY:
                g_morn = model.new_int_var(0, cfg.sunday_morning_slots, f"gap_{d}_MORNING")
                model.add(
                    sum(x[sid, d, ShiftType.MORNING] for sid in morning_ids) + g_morn
                    == cfg.sunday_morning_slots
                )
                gap_vars[d, ShiftType.MORNING] = g_morn
                penalties.append(g_morn * weights.tier0_coverage_gap)

                g_noon = model.new_int_var(0, cfg.sunday_noon_slots, f"gap_{d}_NOON")
                model.add(
                    sum(x[sid, d, ShiftType.NOON] for sid in morning_ids) + g_noon
                    == cfg.sunday_noon_slots
                )
                gap_vars[d, ShiftType.NOON] = g_noon
                penalties.append(g_noon * weights.tier0_coverage_gap)

            else:  # NORMAL_HOLIDAY or SPECIAL_HOLIDAY
                g_morn = model.new_int_var(0, cfg.holiday_morning_slots, f"gap_{d}_MORNING")
                model.add(
                    sum(x[sid, d, ShiftType.MORNING] for sid in morning_ids) + g_morn
                    == cfg.holiday_morning_slots
                )
                gap_vars[d, ShiftType.MORNING] = g_morn
                penalties.append(g_morn * weights.tier0_coverage_gap)

                g_noon = model.new_int_var(0, cfg.holiday_noon_slots, f"gap_{d}_NOON")
                model.add(
                    sum(x[sid, d, ShiftType.NOON] for sid in morning_ids) + g_noon
                    == cfg.holiday_noon_slots
                )
                gap_vars[d, ShiftType.NOON] = g_noon
                penalties.append(g_noon * weights.tier0_coverage_gap)

        # =====================================================================
        # 4. TIER 1: 1-ON / 1-OFF CONSECUTIVE NIGHT FATIGUE (ALL STAFF)
        # =====================================================================
        for sid in all_staff_ids:
            # Lookback boundary: worked night on day -1 -> day 0
            if sid in solver_input.history_worked_night_prev_day:
                v_c0 = model.new_bool_var(f"consec_{sid}_prev")
                model.add(v_c0 >= x[sid, 0, ShiftType.NIGHT])
                consec_vars[sid, -1] = v_c0
                penalties.append(v_c0 * weights.tier1_consecutive_night)

            for d in range(num_days - 1):
                v_c = model.new_bool_var(f"consec_{sid}_{d}")
                model.add(v_c >= x[sid, d, ShiftType.NIGHT] + x[sid, d + 1, ShiftType.NIGHT] - 1)
                consec_vars[sid, d] = v_c
                penalties.append(v_c * weights.tier1_consecutive_night)

        # Balance dedicated night staff workload softly
        if len(night_ids) >= 2:
            night_totals = []
            for sid in night_ids:
                tot = model.new_int_var(0, num_days, f"ded_tot_{sid}")
                model.add(tot == sum(x[sid, d, ShiftType.NIGHT] for d in range(num_days)))
                night_totals.append(tot)
            max_nt = model.new_int_var(0, num_days, "ded_max")
            min_nt = model.new_int_var(0, num_days, "ded_min")
            model.add_max_equality(max_nt, night_totals)
            model.add_min_equality(min_nt, night_totals)
            penalties.append((max_nt - min_nt) * _DEDICATED_BALANCE_WEIGHT)

        # =====================================================================
        # 5. MORNING-TO-NIGHT TURN MODEL (CARRY-OVER, INTERRUPTED & LANE CLOSURE)
        # =====================================================================
        in_turn, turn_start = self._add_night_turn_model(
            model=model,
            solver_input=solver_input,
            morning_ids=morning_ids,
            num_days=num_days,
            absences=absences,
            active_turns=active_turns,
            interrupted_turns=interrupted_turns,
            x=x,
            penalties=penalties,
            excess_turn_vars=excess_turn_vars,
            unnecessary_incomplete_vars=unnecessary_incomplete_vars,
        )

        # =====================================================================
        # 6. MORNING SHIFT EXCUSES & WEEKDAY DEFAULT MORNING ASSIGNMENT
        # =====================================================================
        for sid in morning_ids:
            for d in range(num_days):
                worked_prev_night_const = (
                    d == 0 and sid in solver_input.history_worked_night_prev_day
                )

                # Hard morning excuse during active night turn or post-night recovery
                model.add(x[sid, d, ShiftType.MORNING] <= 1 - in_turn[sid, d])
                if worked_prev_night_const:
                    model.add(x[sid, d, ShiftType.MORNING] == 0)
                elif d >= 1:
                    model.add(x[sid, d, ShiftType.MORNING] <= 1 - x[sid, d - 1, ShiftType.NIGHT])

                # On Mon–Sat weekdays, any unblocked morning staffer works Morning by default
                if day_infos[d].day_type == DayType.WEEKDAY:
                    if (sid, d) in absences or worked_prev_night_const:
                        model.add(x[sid, d, ShiftType.MORNING] == 0)
                    else:
                        blockers = [x[sid, d, ShiftType.NOON], in_turn[sid, d]]
                        if d >= 1:
                            blockers.append(x[sid, d - 1, ShiftType.NIGHT])
                        blocked = model.new_bool_var(f"m_blocked_{sid}_{d}")
                        model.add_max_equality(blocked, blockers)
                        model.add(x[sid, d, ShiftType.MORNING] == 1 - blocked)

        # =====================================================================
        # 7. MON–SAT NOON COUPLE CYCLE & TIER 1 NOON-NIGHT ISOLATION (40,000)
        # =====================================================================
        y_noon, week_keys = self._add_noon_couple_model(
            model=model,
            solver_input=solver_input,
            dates=dates,
            day_infos=day_infos,
            morning_ids=morning_ids,
            active_couples=active_couples,
            absences=absences,
            x=x,
            in_turn=in_turn,
            penalties=penalties,
            noon_night_overlap_vars=noon_night_overlap_vars,
        )

        # =====================================================================
        # 8. SUNDAY & HOLIDAY ROTATION CYCLES
        # =====================================================================
        self._add_sunday_and_holiday_cycles(
            model=model,
            solver_input=solver_input,
            day_infos=day_infos,
            morning_ids=morning_ids,
            x=x,
            penalties=penalties,
        )

        # =====================================================================
        # 9. TIER 3 INCOMPATIBILITIES, TIER 4 PREFERRED PAIRS & RE-SOLVE CHURN
        # =====================================================================
        self._add_interpersonal_and_churn_penalties(
            model=model,
            solver_input=solver_input,
            dates=dates,
            day_infos=day_infos,
            staff_by_id=staff_by_id,
            x=x,
            penalties=penalties,
            incompat_vars=incompat_vars,
        )

        # =====================================================================
        # 10. SOLVE
        # =====================================================================
        model.minimize(sum(penalties))

        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = time_limit_seconds
        solver.parameters.num_search_workers = num_workers
        status = solver.solve(model)
        solve_time_ms = (time.perf_counter() - t0) * 1000.0
        status_name = solver.status_name(status)

        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return SolverOutput(
                status=status_name,
                objective_value=None,
                solve_time_ms=solve_time_ms,
            )

        return self._extract_solution(
            solver=solver,
            status_name=status_name,
            solve_time_ms=solve_time_ms,
            solver_input=solver_input,
            dates=dates,
            day_infos=day_infos,
            staff_by_id=staff_by_id,
            morning_ids=morning_ids,
            all_staff_ids=all_staff_ids,
            active_turns=active_turns,
            interrupted_turns=interrupted_turns,
            locked_lookup=locked_lookup,
            x=x,
            in_turn=in_turn,
            y_noon=y_noon,
            week_keys=week_keys,
            gap_vars=gap_vars,
            consec_vars=consec_vars,
            excess_turn_vars=excess_turn_vars,
            noon_night_overlap_vars=noon_night_overlap_vars,
            unnecessary_incomplete_vars=unnecessary_incomplete_vars,
            incompat_vars=incompat_vars,
        )

    # -------------------------------------------------------------------------
    # MODEL SUB-BUILDERS
    # -------------------------------------------------------------------------

    def _add_night_turn_model(
        self,
        model: cp_model.CpModel,
        solver_input: SolverInput,
        morning_ids: list[int],
        num_days: int,
        absences: set[tuple[int, int]],
        active_turns: dict[int, ExistingNightTurn],
        interrupted_turns: dict[int, ExistingNightTurn],
        x: dict[tuple[int, int, ShiftType], cp_model.IntVar],
        penalties: list[cp_model.LinearExprT],
        excess_turn_vars: dict[tuple[int, int], cp_model.IntVar],
        unnecessary_incomplete_vars: dict[int, cp_model.IntVar],
    ) -> tuple[
        dict[tuple[int, int], cp_model.IntVar],
        dict[tuple[int, int], cp_model.IntVar],
    ]:
        cfg = solver_input.config
        weights = cfg.tier_weights
        target_default = cfg.night_turn_target_nights
        max_default = cfg.night_turn_max_nights

        night_ranks = self._compute_night_ranks(
            morning_ids=morning_ids,
            queue=solver_input.queues.get(CycleType.NIGHT_REPLACEMENT, ()),
            interrupted_turns=interrupted_turns,
        )

        in_turn: dict[tuple[int, int], cp_model.IntVar] = {}
        turn_start: dict[tuple[int, int], cp_model.IntVar] = {}
        turn_end: dict[tuple[int, int], cp_model.IntVar] = {}
        cum_nights: dict[tuple[int, int], cp_model.IntVar] = {}
        incomplete_end: dict[tuple[int, int], cp_model.IntVar] = {}

        # Morning night slots used each day (needed for natural lane-closure detection)
        m_used = []
        for d in range(num_days):
            mu = model.new_int_var(0, cfg.night_slots_required, f"m_used_{d}")
            model.add(mu == sum(x[sid, d, ShiftType.NIGHT] for sid in morning_ids))
            m_used.append(mu)


        total_m_nights = model.new_int_var(0, num_days * cfg.night_slots_required, "total_m_nights")
        model.add(total_m_nights == sum(m_used))
        has_morning_demand = model.new_bool_var("has_morning_demand")
        model.add(total_m_nights >= 1).only_enforce_if(has_morning_demand)
        model.add(total_m_nights == 0).only_enforce_if(has_morning_demand.negated())
        
        for sid in morning_ids:
            active_blk = active_turns.get(sid)
            interrupted_blk = interrupted_turns.get(sid)
            prev_in_turn = 1 if active_blk is not None else 0
            active_prior = active_blk.completed_nights if active_blk else 0
            interrupted_prior = interrupted_blk.completed_nights if interrupted_blk else 0
            eff_rank = night_ranks[sid]

            first_start_vars: dict[int, cp_model.IntVar] = {}
            started_before: dict[int, cp_model.IntVar] = {}

            for d in range(num_days):
                in_turn[sid, d] = model.new_bool_var(f"in_turn_{sid}_{d}")
                turn_start[sid, d] = model.new_bool_var(f"t_start_{sid}_{d}")
                turn_end[sid, d] = model.new_bool_var(f"t_end_{sid}_{d}")
                cum_nights[sid, d] = model.new_int_var(
                    0, num_days + max(active_prior, interrupted_prior), f"cum_n_{sid}_{d}"
                )

                # Every night worked by morning staff must occur inside an active turn
                model.add(x[sid, d, ShiftType.NIGHT] <= in_turn[sid, d])
                if (sid, d) in absences:
                    model.add(in_turn[sid, d] == 0)

                # Compactness (Tier 4): charge 50 per day excused from morning duty
                penalties.append(in_turn[sid, d] * weights.tier4_non_compact_turn)

                # Turn start detection
                if d == 0:
                    if prev_in_turn == 1:
                        model.add(turn_start[sid, 0] == 0)
                    else:
                        model.add(turn_start[sid, 0] == in_turn[sid, 0])
                else:
                    model.add(turn_start[sid, d] >= in_turn[sid, d] - in_turn[sid, d - 1])
                    model.add(turn_start[sid, d] <= in_turn[sid, d])
                    model.add(turn_start[sid, d] <= 1 - in_turn[sid, d - 1])

                # A fresh turn must start on a night actually worked (prevents empty turns)
                model.add(turn_start[sid, d] <= x[sid, d, ShiftType.NIGHT])

                # Queue priority + chronological ordering + morning-activation cost
                # Chronological tie-breaker (+1 per rank*remaining_day) ensures rank 0 takes
                # the earliest open lane without overpowering Tier 4 compactness (50).
                start_cost = (
                    _MORNING_TURN_BASE_COST
                    + eff_rank * weights.tier2_queue_order_deviation
                    + eff_rank * (num_days - d)
                )
                penalties.append(turn_start[sid, d] * start_cost)

            # Prevent one worker from taking 2+ turns before the rest of the pool rotates
            if len(morning_ids) >= 2:
                extra_turns = model.new_int_var(0, num_days, f"extra_turns_{sid}")
                model.add(
                    extra_turns >= sum(turn_start[sid, d] for d in range(num_days)) - 1
                )
                repeat_penalty = max(
                    weights.tier2_queue_order_deviation * len(morning_ids),
                    weights.tier3_incompatible_pair + 1_000,
                )
                penalties.append(extra_turns * repeat_penalty)

            # Track first turn start for INTERRUPTED carry-over credit
            if interrupted_prior > 0:
                for d in range(num_days):
                    fs = model.new_bool_var(f"first_start_{sid}_{d}")
                    first_start_vars[d] = fs
                    if d == 0:
                        model.add(fs == turn_start[sid, 0])
                    else:
                        sb = model.new_bool_var(f"started_before_{sid}_{d}")
                        started_before[d] = sb
                        prev_sb = started_before[d - 1] if d >= 2 else turn_start[sid, 0]
                        if d == 1:
                            model.add(sb == turn_start[sid, 0])
                        else:
                            model.add_max_equality(sb, [prev_sb, turn_start[sid, d - 1]])
                        model.add(fs <= turn_start[sid, d])
                        model.add(fs <= 1 - sb)
                        model.add(fs >= turn_start[sid, d] - sb)
                # Prioritize finishing INTERRUPTED carry-over before fresh staff are summoned
                any_start = model.new_bool_var(f"any_start_int_{sid}")
                model.add_max_equality(any_start, [turn_start[sid, d] for d in range(num_days)])
                skipped_int = model.new_bool_var(f"skipped_int_{sid}")
                model.add(skipped_int >= has_morning_demand - any_start)
                penalties.append(skipped_int * weights.tier2_incomplete_turn)

            # Running night counter & turn-end detection
            for d in range(num_days):
                model.add(cum_nights[sid, d] == 0).only_enforce_if(in_turn[sid, d].negated())

                if d == 0:
                    if prev_in_turn == 1:
                        model.add(
                            cum_nights[sid, 0] == active_prior + x[sid, 0, ShiftType.NIGHT]
                        ).only_enforce_if(in_turn[sid, 0])
                    elif interrupted_prior > 0:
                        model.add(
                            cum_nights[sid, 0] == interrupted_prior + x[sid, 0, ShiftType.NIGHT]
                        ).only_enforce_if(first_start_vars[0])
                    else:
                        model.add(
                            cum_nights[sid, 0] == x[sid, 0, ShiftType.NIGHT]
                        ).only_enforce_if(in_turn[sid, 0])
                else:
                    # Continuing existing turn
                    model.add(
                        cum_nights[sid, d] == cum_nights[sid, d - 1] + x[sid, d, ShiftType.NIGHT]
                    ).only_enforce_if([in_turn[sid, d], turn_start[sid, d].negated()])

                    # Starting a new turn
                    if interrupted_prior > 0:
                        model.add(
                            cum_nights[sid, d] == interrupted_prior + x[sid, d, ShiftType.NIGHT]
                        ).only_enforce_if(first_start_vars[d])
                        model.add(
                            cum_nights[sid, d] == x[sid, d, ShiftType.NIGHT]
                        ).only_enforce_if([turn_start[sid, d], first_start_vars[d].negated()])
                    else:
                        model.add(
                            cum_nights[sid, d] == x[sid, d, ShiftType.NIGHT]
                        ).only_enforce_if(turn_start[sid, d])

                # Turn end detection
                if d < num_days - 1:
                    model.add(turn_end[sid, d] >= in_turn[sid, d] - in_turn[sid, d + 1])
                    model.add(turn_end[sid, d] <= in_turn[sid, d])
                    model.add(turn_end[sid, d] <= 1 - in_turn[sid, d + 1])
                    # Turns close on an actual worked night (no trailing empty days)
                    model.add(turn_end[sid, d] <= x[sid, d, ShiftType.NIGHT])
                else:
                    model.add(turn_end[sid, d] == in_turn[sid, d])

                # Tier 1: Exceed Max Nights Per Turn (80,000)
                turn_max = active_blk.target_nights if (active_blk and d == 0) else max_default
                max_cap = max(max_default, turn_max)
                ex = model.new_int_var(0, num_days, f"excess_n_{sid}_{d}")
                model.add(ex >= cum_nights[sid, d] - max_cap).only_enforce_if(turn_end[sid, d])
                excess_turn_vars[sid, d] = ex
                penalties.append(ex * weights.tier1_exceed_max_nights)

                # Track early turn closings (exempting final 2 days of horizon & absences on d+2)
                if d <= num_days - 3:
                    inc = model.new_bool_var(f"inc_end_{sid}_{d}")
                    if (sid, d + 2) in absences:
                        model.add(inc == 0)
                    else:
                        model.add(
                            cum_nights[sid, d] >= target_default - target_default * inc
                        ).only_enforce_if(turn_end[sid, d])
                    incomplete_end[sid, d] = inc

            # Prevent abandoning an unfinished ACTIVE carry-over turn at day 0 unless lane closed
            if active_blk is not None and active_blk.remaining_nights > 0:
                next_check_day = (
                    1 if (sid in solver_input.history_worked_night_prev_day and num_days > 1) else 0
                )
                if (sid, next_check_day) not in absences:
                    abandoned = model.new_bool_var(f"abandoned_active_{sid}")
                    model.add(abandoned == 1 - in_turn[sid, 0])
                    # Only penalize if morning demand still exists on next_check_day
                    lane_needed = model.new_bool_var(f"active_lane_needed_{sid}")
                    model.add(m_used[next_check_day] >= 1).only_enforce_if(lane_needed)
                    model.add(m_used[next_check_day] == 0).only_enforce_if(lane_needed.negated())
                    unnec_abandon = model.new_bool_var(f"unnec_abandon_{sid}")
                    model.add(unnec_abandon >= abandoned + lane_needed - 1)
                    penalties.append(unnec_abandon * weights.tier2_incomplete_turn)

        # Tier 2: Unnecessary Incomplete Turn (10,000) vs. Natural Lane Closure (0)
        # If dedicated night staff return/join on d+2, m_used[d+2] < m_used[d], excusing
        # up to (m_used[d] - m_used[d+2]) early closers cleanly into INTERRUPTED status.
        for d in range(num_days - 2):
            m_diff = model.new_int_var(
                -cfg.night_slots_required, cfg.night_slots_required, f"m_diff_{d}"
            )
            model.add(m_diff == m_used[d] - m_used[d + 2])
            lanes_closed = model.new_int_var(0, cfg.night_slots_required, f"lanes_closed_{d}")
            model.add_max_equality(lanes_closed, [0, m_diff])

            unnec = model.new_int_var(0, len(morning_ids), f"unnec_inc_{d}")
            early_sum = sum(incomplete_end[sid, d] for sid in morning_ids)
            model.add(unnec >= early_sum - lanes_closed)
            unnecessary_incomplete_vars[d] = unnec
            penalties.append(unnec * weights.tier2_incomplete_turn)

        return in_turn, turn_start

    def _add_noon_couple_model(
        self,
        model: cp_model.CpModel,
        solver_input: SolverInput,
        dates: list[date],
        day_infos: list[CalendarDayInfo],
        morning_ids: list[int],
        active_couples: list[NoonCouple],
        absences: set[tuple[int, int]],
        x: dict[tuple[int, int, ShiftType], cp_model.IntVar],
        in_turn: dict[tuple[int, int], cp_model.IntVar],
        penalties: list[cp_model.LinearExprT],
        noon_night_overlap_vars: dict[tuple[int, int], cp_model.IntVar],
    ) -> tuple[dict[tuple[int, int], cp_model.IntVar], list[tuple[int, int]]]:
        weights = solver_input.config.tier_weights

        # Group Mon–Sat WEEKDAY indices by ISO week (iso_year, iso_week)
        week_to_days: dict[tuple[int, int], list[int]] = defaultdict(list)
        for d, info in enumerate(day_infos):
            if info.day_type == DayType.WEEKDAY:
                iso = dates[d].isocalendar()
                week_to_days[(iso.year, iso.week)].append(d)

        week_keys = sorted(week_to_days.keys())
        num_weeks = len(week_keys)
        y_noon: dict[tuple[int, int], cp_model.IntVar] = {}

        if active_couples and num_weeks > 0:
            couple_ranks = self._compute_standard_ranks(
                entity_ids=[c.id for c in active_couples],
                queue=solver_input.queues.get(CycleType.NOON, ()),
            )
            max_weeks_per_couple = max(1, math.ceil(num_weeks / len(active_couples)))

            for c in active_couples:
                for w_idx in range(num_weeks):
                    var = model.new_bool_var(f"y_noon_{c.id}_{w_idx}")
                    y_noon[c.id, w_idx] = var
                    r = couple_ranks[c.id]
                    penalties.append(
                        var * (r * weights.tier2_queue_order_deviation + r * (num_weeks - w_idx))
                    )

                # Rotate through all couples before repeating
                model.add(sum(y_noon[c.id, w] for w in range(num_weeks)) <= max_weeks_per_couple)
                # Avoid back-to-back noon weeks for the same couple when >= 2 couples exist
                if len(active_couples) >= 2:
                    for w_idx in range(num_weeks - 1):
                        b2b = model.new_bool_var(f"noon_b2b_{c.id}_{w_idx}")
                        model.add(b2b >= y_noon[c.id, w_idx] + y_noon[c.id, w_idx + 1] - 1)
                        penalties.append(b2b * weights.tier3_incompatible_pair)

            for w_idx in range(num_weeks):
                model.add(sum(y_noon[c.id, w_idx] for c in active_couples) == 1)

            # Tie chosen weekly couple to daily Mon–Sat NOON slots + Tier 1 Noon-Night isolation
            couple_members_map: dict[int, list[int]] = defaultdict(list)
            for c in active_couples:
                for mid in c.member_ids:
                    couple_members_map[mid].append(c.id)

            for w_idx, w_key in enumerate(week_keys):
                w_days = week_to_days[w_key]
                for sid in morning_ids:
                    c_ids = couple_members_map.get(sid, [])
                    is_week_noon = model.new_bool_var(f"is_wk_noon_{sid}_{w_idx}")
                    if c_ids:
                        model.add(is_week_noon == sum(y_noon[cid, w_idx] for cid in c_ids))
                    else:
                        model.add(is_week_noon == 0)

                    for d in w_days:
                        # Prefer selected couple members to work Noon; penalize split/absence
                        missed = model.new_bool_var(f"noon_miss_{sid}_{d}")
                        model.add(missed >= is_week_noon - x[sid, d, ShiftType.NOON])
                        penalties.append(missed * weights.tier4_split_preferred_pair)

                        # Penalize pulling non-couple substitutes onto Noon
                        sub = model.new_bool_var(f"noon_sub_{sid}_{d}")
                        model.add(sub >= x[sid, d, ShiftType.NOON] - is_week_noon)
                        penalties.append(sub * weights.tier4_split_preferred_pair)

                        # Tier 1 (40,000): Protect active Noon staff from being pulled to Night
                        active_noon_today = model.new_bool_var(f"act_noon_{sid}_{d}")
                        model.add_max_equality(
                            active_noon_today, [is_week_noon, x[sid, d, ShiftType.NOON]]
                        )
                        overlap = model.new_bool_var(f"noon_night_ov_{sid}_{d}")
                        model.add(overlap >= active_noon_today + in_turn[sid, d] - 1)
                        noon_night_overlap_vars[sid, d] = overlap
                        penalties.append(overlap * weights.tier1_noon_night_overlap)
        else:
            # Fallback if no couples are configured: still protect daily NOON workers from Night
            for d, info in enumerate(day_infos):
                if info.day_type == DayType.WEEKDAY:
                    for sid in morning_ids:
                        overlap = model.new_bool_var(f"noon_night_ov_{sid}_{d}")
                        model.add(overlap >= x[sid, d, ShiftType.NOON] + in_turn[sid, d] - 1)
                        noon_night_overlap_vars[sid, d] = overlap
                        penalties.append(overlap * weights.tier1_noon_night_overlap)

        # Sunday / Holiday NOON overlap protection with active night turn
        for d, info in enumerate(day_infos):
            if info.day_type != DayType.WEEKDAY:
                for sid in morning_ids:
                    overlap = model.new_bool_var(f"noon_night_ov_{sid}_{d}")
                    model.add(overlap >= x[sid, d, ShiftType.NOON] + in_turn[sid, d] - 1)
                    noon_night_overlap_vars[sid, d] = overlap
                    penalties.append(overlap * weights.tier1_noon_night_overlap)

        return y_noon, week_keys

    def _add_sunday_and_holiday_cycles(
        self,
        model: cp_model.CpModel,
        solver_input: SolverInput,
        day_infos: list[CalendarDayInfo],
        morning_ids: list[int],
        x: dict[tuple[int, int, ShiftType], cp_model.IntVar],
        penalties: list[cp_model.LinearExprT],
    ) -> None:
        cfg = solver_input.config
        weights = cfg.tier_weights
        if not morning_ids:
            return

        sunday_days = [d for d, info in enumerate(day_infos) if info.day_type == DayType.SUNDAY]
        normal_hol_days = [
            d for d, info in enumerate(day_infos) if info.day_type == DayType.NORMAL_HOLIDAY
        ]
        special_hol_map: dict[int, list[int]] = defaultdict(list)
        for d, info in enumerate(day_infos):
            if info.day_type == DayType.SPECIAL_HOLIDAY and info.special_holiday_id is not None:
                special_hol_map[info.special_holiday_id].append(d)

        # Helper to apply queue ordering + fair rotation cap within a cycle
        def apply_cycle(
            day_indices: list[int],
            shift_types: tuple[ShiftType, ...],
            slots_per_day: int,
            queue_entries: tuple[QueueEntry, ...],
            tag: str,
        ) -> None:
            if not day_indices:
                return
            ranks = self._compute_standard_ranks(morning_ids, queue_entries)
            total_slots = len(day_indices) * slots_per_day
            fair_cap = max(1, math.ceil(total_slots / len(morning_ids)))
            repeat_weight = max(
                weights.tier2_queue_order_deviation * len(morning_ids),
                weights.tier3_incompatible_pair,
            )

            for sid in morning_ids:
                r = ranks[sid]
                vars_for_staff = []
                for pos, d in enumerate(day_indices):
                    for st in shift_types:
                        v = x[sid, d, st]
                        vars_for_staff.append(v)
                        penalties.append(
                            v
                            * (
                                r * weights.tier2_queue_order_deviation
                                + r * (len(day_indices) - pos)
                            )
                        )
                excess = model.new_int_var(0, len(vars_for_staff), f"cyc_ex_{tag}_{sid}")
                model.add(excess >= sum(vars_for_staff) - fair_cap)
                penalties.append(excess * repeat_weight)

        # Sunday Morning & Sunday Noon (independent cycles; Mon–Sat Noon staff remain eligible)
        apply_cycle(
            sunday_days,
            (ShiftType.MORNING,),
            cfg.sunday_morning_slots,
            solver_input.queues.get(CycleType.SUNDAY_MORNING, ()),
            "sun_m",
        )
        apply_cycle(
            sunday_days,
            (ShiftType.NOON,),
            cfg.sunday_noon_slots,
            solver_input.queues.get(CycleType.SUNDAY_NOON, ()),
            "sun_n",
        )

        # Shared Normal Holidays cycle
        apply_cycle(
            normal_hol_days,
            (ShiftType.MORNING, ShiftType.NOON),
            cfg.holiday_morning_slots + cfg.holiday_noon_slots,
            solver_input.queues.get(CycleType.NORMAL_HOLIDAY, ()),
            "norm_hol",
        )

        # Individual Special Holiday cycles
        for sh_id, sh_days in special_hol_map.items():
            apply_cycle(
                sh_days,
                (ShiftType.MORNING, ShiftType.NOON),
                cfg.holiday_morning_slots + cfg.holiday_noon_slots,
                solver_input.special_holiday_queues.get(sh_id, ()),
                f"spec_hol_{sh_id}",
            )

    def _add_interpersonal_and_churn_penalties(
        self,
        model: cp_model.CpModel,
        solver_input: SolverInput,
        dates: list[date],
        day_infos: list[CalendarDayInfo],
        staff_by_id: dict[int, StaffMember],
        x: dict[tuple[int, int, ShiftType], cp_model.IntVar],
        penalties: list[cp_model.LinearExprT],
        incompat_vars: list[tuple[int, ShiftType, int, int, cp_model.IntVar]],
    ) -> None:
        weights = solver_input.config.tier_weights
        num_days = len(dates)

        # Tier 3: Hard Incompatibilities on 2-person shifts (NOON, NIGHT, Sunday/Holiday MORNING)
        for a, b in solver_input.incompatible_pairs:
            if a not in staff_by_id or b not in staff_by_id:
                continue
            for d in range(num_days):
                shifts_to_check = [ShiftType.NOON, ShiftType.NIGHT]
                if day_infos[d].day_type != DayType.WEEKDAY:
                    shifts_to_check.append(ShiftType.MORNING)
                for st in shifts_to_check:
                    v = model.new_bool_var(f"incompat_{a}_{b}_{d}_{st.value}")
                    model.add(v >= x[a, d, st] + x[b, d, st] - 1)
                    incompat_vars.append((d, st, a, b, v))
                    penalties.append(v * weights.tier3_incompatible_pair)

        # Tier 4: Preferred Night Pairs (bonus aligns alternating night parity cleanly)
        for a, b in solver_input.preferred_night_pairs:
            if a not in staff_by_id or b not in staff_by_id:
                continue
            for d in range(num_days):
                both = model.new_bool_var(f"pref_night_{a}_{b}_{d}")
                model.add(both <= x[a, d, ShiftType.NIGHT])
                model.add(both <= x[b, d, ShiftType.NIGHT])
                penalties.append(-both * weights.tier4_split_preferred_pair)

        # Re-Solve Stability: Minimize churn relative to previous published schedule
        if solver_input.previous_published_assignments:
            date_to_idx = {d: i for i, d in enumerate(dates)}
            prev_set = {
                (pa.staff_id, date_to_idx[pa.shift_date], pa.shift_type)
                for pa in solver_input.previous_published_assignments
                if pa.staff_id in staff_by_id and pa.shift_date in date_to_idx
            }
            for sid in staff_by_id:
                for d in range(num_days):
                    for st in ShiftType:
                        if (sid, d, st) in prev_set:
                            penalties.append((1 - x[sid, d, st]) * weights.resolve_schedule_churn)
                        else:
                            penalties.append(x[sid, d, st] * weights.resolve_schedule_churn)

    # -------------------------------------------------------------------------
    # QUEUE RANKING & SOLUTION EXTRACTION
    # -------------------------------------------------------------------------

    @staticmethod
    def _compute_standard_ranks(
        entity_ids: list[int],
        queue: tuple[QueueEntry, ...],
    ) -> dict[int, int]:
        """Orders DEFERRED (oldest deferred_since first) ahead of READY (rank_order ASC)."""
        entry_map = {e.entity_id: e for e in queue}
        max_dt = datetime.max

        def sort_key(eid: int) -> tuple[int, datetime, int, int]:
            e = entry_map.get(eid)
            if e is None:
                return (2, max_dt, 10**9, eid)
            if e.status == QueueStatus.DEFERRED:
                return (0, e.deferred_since or max_dt, e.rank_order, eid)
            return (1, max_dt, e.rank_order, eid)

        ordered = sorted(entity_ids, key=sort_key)
        return {eid: idx for idx, eid in enumerate(ordered)}

    @staticmethod
    def _compute_night_ranks(
        morning_ids: list[int],
        queue: tuple[QueueEntry, ...],
        interrupted_turns: dict[int, ExistingNightTurn],
    ) -> dict[int, int]:
        """
        Three-tier Night Replacement priority:
        1. INTERRUPTED partial-turn carry-over (oldest start_date first)
        2. DEFERRED skipped staff (oldest deferred_since first)
        3. READY queue entries (rank_order ASC)
        """
        entry_map = {e.entity_id: e for e in queue}
        max_dt = datetime.max
        max_d = date.max

        def sort_key(sid: int) -> tuple[int, date, datetime, int, int]:
            if sid in interrupted_turns:
                return (0, interrupted_turns[sid].start_date, max_dt, 0, sid)
            e = entry_map.get(sid)
            if e is None:
                return (3, max_d, max_dt, 10**9, sid)
            if e.status == QueueStatus.DEFERRED:
                return (1, max_d, e.deferred_since or max_dt, e.rank_order, sid)
            return (2, max_d, max_dt, e.rank_order, sid)

        ordered = sorted(morning_ids, key=sort_key)
        return {sid: idx for idx, sid in enumerate(ordered)}

    @staticmethod
    def _build_dates(start_date: date, end_date: date) -> list[date]:
        days = (end_date - start_date).days + 1
        return [start_date + timedelta(days=i) for i in range(days)]

    @staticmethod
    def _resolve_day_info(
        d: date, overrides: dict[date, CalendarDayInfo]
    ) -> CalendarDayInfo:
        if d in overrides:
            return overrides[d]
        dt = DayType.SUNDAY if d.weekday() == 6 else DayType.WEEKDAY
        return CalendarDayInfo(calendar_date=d, day_type=dt)

    def _extract_solution(
        self,
        solver: cp_model.CpSolver,
        status_name: str,
        solve_time_ms: float,
        solver_input: SolverInput,
        dates: list[date],
        day_infos: list[CalendarDayInfo],
        staff_by_id: dict[int, StaffMember],
        morning_ids: list[int],
        all_staff_ids: list[int],
        active_turns: dict[int, ExistingNightTurn],
        interrupted_turns: dict[int, ExistingNightTurn],
        locked_lookup: dict[tuple[int, int, ShiftType], LockedAssignment],
        x: dict[tuple[int, int, ShiftType], cp_model.IntVar],
        in_turn: dict[tuple[int, int], cp_model.IntVar],
        y_noon: dict[tuple[int, int], cp_model.IntVar],
        week_keys: list[tuple[int, int]],
        gap_vars: dict[tuple[int, ShiftType], cp_model.IntVar],
        consec_vars: dict[tuple[int, int], cp_model.IntVar],
        excess_turn_vars: dict[tuple[int, int], cp_model.IntVar],
        noon_night_overlap_vars: dict[tuple[int, int], cp_model.IntVar],
        unnecessary_incomplete_vars: dict[int, cp_model.IntVar],
        incompat_vars: list[tuple[int, ShiftType, int, int, cp_model.IntVar]],
    ) -> SolverOutput:
        cfg = solver_input.config
        weights = cfg.tier_weights
        num_days = len(dates)

        # 1. Reconstruct Morning Night Turn Blocks
        planned_turns: list[PlannedNightTurn] = []
        night_turn_map: dict[tuple[int, int], int] = {}  # (staff_id, d_idx) -> index in planned_turns

        for sid in morning_ids:
            active_blk = active_turns.get(sid)
            interrupted_blk = interrupted_turns.get(sid)
            used_interrupted = False

            # If an ACTIVE carry-over turn closed right at the month edge without working day 0+
            if active_blk is not None and solver.value(in_turn[sid, 0]) == 0:
                if active_blk.completed_nights < active_blk.target_nights:
                    planned_turns.append(
                        PlannedNightTurn(
                            staff_id=sid,
                            start_date=active_blk.start_date,
                            end_date=dates[0] - timedelta(days=1),
                            morning_excuse_until=dates[0],
                            nights_worked_in_horizon=0,
                            total_completed_nights=active_blk.completed_nights,
                            target_nights=active_blk.target_nights,
                            status=TurnStatus.INTERRUPTED,
                            carried_from_block_id=active_blk.block_id,
                        )
                    )

            d = 0
            while d < num_days:
                if solver.value(in_turn[sid, d]) == 0:
                    d += 1
                    continue

                seg_start = d
                while d < num_days and solver.value(in_turn[sid, d]) == 1:
                    d += 1
                seg_end = d - 1

                worked_days = [
                    idx
                    for idx in range(seg_start, seg_end + 1)
                    if solver.value(x[sid, idx, ShiftType.NIGHT]) == 1
                ]
                if not worked_days:
                    continue

                if seg_start == 0 and active_blk is not None:
                    prior = active_blk.completed_nights
                    target = active_blk.target_nights
                    carried_id = active_blk.block_id
                    turn_start_dt = active_blk.start_date
                elif interrupted_blk is not None and not used_interrupted:
                    prior = interrupted_blk.completed_nights
                    target = interrupted_blk.target_nights
                    carried_id = interrupted_blk.block_id
                    turn_start_dt = dates[worked_days[0]]
                    used_interrupted = True
                else:
                    prior = 0
                    target = cfg.night_turn_target_nights
                    carried_id = None
                    turn_start_dt = dates[worked_days[0]]

                last_night_idx = worked_days[-1]
                end_dt = dates[last_night_idx]
                total_completed = prior + len(worked_days)

                if total_completed >= target:
                    t_status = TurnStatus.COMPLETED
                elif last_night_idx >= num_days - 2:
                    t_status = TurnStatus.ACTIVE
                else:
                    t_status = TurnStatus.INTERRUPTED

                turn_idx = len(planned_turns)
                planned_turns.append(
                    PlannedNightTurn(
                        staff_id=sid,
                        start_date=turn_start_dt,
                        end_date=end_dt,
                        morning_excuse_until=end_dt + timedelta(days=1),
                        nights_worked_in_horizon=len(worked_days),
                        total_completed_nights=total_completed,
                        target_nights=target,
                        status=t_status,
                        carried_from_block_id=carried_id,
                    )
                )
                for w_idx in worked_days:
                    night_turn_map[sid, w_idx] = turn_idx

        # 2. Extract Shift Assignments & Compensation Events
        assignments: list[PlannedAssignment] = []
        compensations: list[PlannedCompensation] = []

        for d in range(num_days):
            cur_date = dates[d]
            day_type = day_infos[d].day_type
            for st in ShiftType:
                for sid in all_staff_ids:
                    if solver.value(x[sid, d, st]) != 1:
                        continue

                    if (sid, d, st) in locked_lookup:
                        origin = locked_lookup[sid, d, st].origin
                    elif staff_by_id[sid].role == StaffRole.NIGHT:
                        origin = AssignmentOrigin.DEDICATED
                    else:
                        origin = AssignmentOrigin.AUTO_CYCLE

                    assignments.append(
                        PlannedAssignment(
                            shift_date=cur_date,
                            shift_type=st,
                            staff_id=sid,
                            origin=origin,
                            night_turn_index=(
                                night_turn_map.get((sid, d)) if st == ShiftType.NIGHT else None
                            ),
                        )
                    )

                    # Morning staff working Sat or Sun night earn 1 RH day
                    if (
                        st == ShiftType.NIGHT
                        and staff_by_id[sid].role == StaffRole.MORNING
                        and cur_date.weekday() in (5, 6)
                    ):
                        compensations.append(
                            PlannedCompensation(
                                staff_id=sid,
                                shift_date=cur_date,
                                shift_type=st,
                                compensation_type=CompensationType.RH_DAY,
                                units=1.0,
                            )
                        )

                    # Holiday shifts are logged for monetary compensation
                    if day_type in (DayType.NORMAL_HOLIDAY, DayType.SPECIAL_HOLIDAY):
                        compensations.append(
                            PlannedCompensation(
                                staff_id=sid,
                                shift_date=cur_date,
                                shift_type=st,
                                compensation_type=CompensationType.HOLIDAY_PAY,
                                units=1.0,
                            )
                        )

        # 3. Extract Weekly Noon Couple Selections
        weekly_couples: dict[tuple[int, int], int] = {}
        for (cid, w_idx), var in y_noon.items():
            if solver.value(var) == 1:
                weekly_couples[week_keys[w_idx]] = cid

        # 4. Build Structured Violation Diagnostics (for schedule_runs.relaxed_rules_json)
        violations: list[RuleViolation] = []

        for (d, st), var in gap_vars.items():
            val = solver.value(var)
            if val > 0:
                violations.append(
                    RuleViolation(
                        tier=0,
                        code="CRITICAL_COVERAGE_GAP",
                        severity="CRITICAL",
                        shift_date=dates[d],
                        shift_type=st,
                        weight=val * weights.tier0_coverage_gap,
                        message=f"Missing {val} staff on {dates[d]} {st.value} shift.",
                    )
                )

        for (sid, d), var in consec_vars.items():
            if solver.value(var) == 1:
                dt_label = dates[0] if d == -1 else dates[d + 1]
                violations.append(
                    RuleViolation(
                        tier=1,
                        code="CONSECUTIVE_NIGHTS",
                        severity="HIGH",
                        shift_date=dt_label,
                        shift_type=ShiftType.NIGHT,
                        staff_ids=(sid,),
                        weight=weights.tier1_consecutive_night,
                        message=f"{staff_by_id[sid].full_name} worked consecutive nights ending {dt_label}.",
                    )
                )

        for (sid, d), var in excess_turn_vars.items():
            val = solver.value(var)
            if val > 0:
                violations.append(
                    RuleViolation(
                        tier=1,
                        code="EXCEED_MAX_NIGHTS_PER_TURN",
                        severity="HIGH",
                        shift_date=dates[d],
                        shift_type=ShiftType.NIGHT,
                        staff_ids=(sid,),
                        weight=val * weights.tier1_exceed_max_nights,
                        message=(
                            f"{staff_by_id[sid].full_name} exceeded max nights per turn "
                            f"by {val} on {dates[d]}."
                        ),
                    )
                )

        for (sid, d), var in noon_night_overlap_vars.items():
            if solver.value(var) == 1:
                violations.append(
                    RuleViolation(
                        tier=1,
                        code="NOON_NIGHT_OVERLAP",
                        severity="HIGH",
                        shift_date=dates[d],
                        shift_type=ShiftType.NIGHT,
                        staff_ids=(sid,),
                        weight=weights.tier1_noon_night_overlap,
                        message=(
                            f"{staff_by_id[sid].full_name} was pulled to night duty "
                            f"during Noon assignment on {dates[d]}."
                        ),
                    )
                )

        for d, var in unnecessary_incomplete_vars.items():
            val = solver.value(var)
            if val > 0:
                violations.append(
                    RuleViolation(
                        tier=2,
                        code="UNNECESSARY_INCOMPLETE_TURN",
                        severity="MEDIUM",
                        shift_date=dates[d],
                        shift_type=ShiftType.NIGHT,
                        weight=val * weights.tier2_incomplete_turn,
                        message=f"{val} night turn(s) cut short unnecessarily on {dates[d]}.",
                    )
                )

        for d, st, a, b, var in incompat_vars:
            if solver.value(var) == 1:
                violations.append(
                    RuleViolation(
                        tier=3,
                        code="INCOMPATIBLE_PAIR",
                        severity="MEDIUM",
                        shift_date=dates[d],
                        shift_type=st,
                        staff_ids=(a, b),
                        weight=weights.tier3_incompatible_pair,
                        message=(
                            f"Incompatible staff {staff_by_id[a].full_name} & "
                            f"{staff_by_id[b].full_name} paired on {dates[d]} {st.value}."
                        ),
                    )
                )

        return SolverOutput(
            status=status_name,
            objective_value=int(solver.objective_value),
            solve_time_ms=solve_time_ms,
            assignments=tuple(assignments),
            night_turns=tuple(planned_turns),
            weekly_noon_couples=weekly_couples,
            compensation_events=tuple(compensations),
            relaxed_rules=tuple(violations),
        )