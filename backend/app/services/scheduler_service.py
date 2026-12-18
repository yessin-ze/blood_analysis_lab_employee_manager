from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, selectinload

from app.core.config import get_settings
from app.models import domain as dbm
from app.services.exceptions import ConflictError, NotFoundError, ValidationError
from app.solver import schemas as ss
from app.solver.engine import LabScheduleSolver
from app.solver.transitions import (
    SubstitutionEvent,
    compute_publish_transitions,
)


class SchedulerService:
    """Orchestrates schedule generation, mid-month re-solving, and publishing."""

    def __init__(self, db: Session, solver: LabScheduleSolver | None = None) -> None:
        self.db = db
        self.solver = solver or LabScheduleSolver()
        self.settings = get_settings()

    # -------------------------------------------------------------------------
    # PUBLIC WORKFLOWS
    # -------------------------------------------------------------------------

    def generate_draft(
        self,
        start_date: date,
        end_date: date,
        time_limit_seconds: float | None = None,
    ) -> dbm.ScheduleRun:
        if end_date < start_date:
            raise ValidationError("end_date must be on or after start_date.")

        solver_input = self._build_solver_input(start_date=start_date, end_date=end_date)
        limit = time_limit_seconds or self.settings.solver_default_time_limit_seconds
        output = self.solver.solve(
            solver_input=solver_input,
            time_limit_seconds=limit,
            num_workers=self.settings.solver_num_workers,
        )

        if output.status not in ("OPTIMAL", "FEASIBLE"):
            raise ConflictError(
                f"Solver could not produce a feasible schedule (status={output.status})."
            )

        run = dbm.ScheduleRun(
            start_date=start_date,
            end_date=end_date,
            status=dbm.ScheduleRunStatus.DRAFT,
            solver_status=output.status,
            objective_score=output.objective_value,
            relaxed_rules_json=[self._serialize_violation(v) for v in output.relaxed_rules],
        )
        self.db.add(run)
        self.db.flush()

        for item in output.assignments:
            self.db.add(
                dbm.ShiftAssignment(
                    schedule_run_id=run.id,
                    shift_date=item.shift_date,
                    shift_type=dbm.ShiftType(item.shift_type.value),
                    staff_id=item.staff_id,
                    origin=dbm.AssignmentOrigin(item.origin.value),
                    is_locked=False,
                )
            )

        self.db.commit()
        self.db.refresh(run)
        return run

    def resolve_run(
        self,
        run_id: int,
        from_date: date | None = None,
        time_limit_seconds: float | None = None,
    ) -> dbm.ScheduleRun:
        """
        Re-solves an existing schedule run after mid-month absences or staff changes.
        Locks past days (< anchor_date) and manually locked shifts, while minimizing
        churn on unaffected future shifts.
        """
        base_run = self._get_run_with_assignments(run_id)
        anchor = from_date or date.today()
        if anchor < base_run.start_date:
            anchor = base_run.start_date
        if anchor > base_run.end_date:
            raise ValidationError("from_date cannot be after the schedule run's end_date.")

        locked: list[ss.LockedAssignment] = []
        previous: list[ss.PreviousAssignment] = []

        for a in base_run.assignments:
            st = ss.ShiftType(a.shift_type.value)
            previous.append(
                ss.PreviousAssignment(
                    shift_date=a.shift_date,
                    shift_type=st,
                    staff_id=a.staff_id,
                )
            )
            if a.shift_date < anchor or a.is_locked:
                locked.append(
                    ss.LockedAssignment(
                        shift_date=a.shift_date,
                        shift_type=st,
                        staff_id=a.staff_id,
                        origin=ss.AssignmentOrigin(a.origin.value),
                    )
                )

        solver_input = self._build_solver_input(
            start_date=base_run.start_date,
            end_date=base_run.end_date,
            locked_assignments=tuple(locked),
            previous_published_assignments=tuple(previous),
        )

        limit = time_limit_seconds or self.settings.solver_default_time_limit_seconds
        output = self.solver.solve(
            solver_input=solver_input,
            time_limit_seconds=limit,
            num_workers=self.settings.solver_num_workers,
        )

        if output.status not in ("OPTIMAL", "FEASIBLE"):
            raise ConflictError(
                f"Mid-month re-solve could not find a feasible repair (status={output.status})."
            )

        repaired_run = dbm.ScheduleRun(
            start_date=base_run.start_date,
            end_date=base_run.end_date,
            status=dbm.ScheduleRunStatus.DRAFT,
            solver_status=output.status,
            objective_score=output.objective_value,
            relaxed_rules_json=[self._serialize_violation(v) for v in output.relaxed_rules],
        )
        self.db.add(repaired_run)
        self.db.flush()

        locked_keys = {(la.shift_date, la.shift_type, la.staff_id) for la in locked}
        for item in output.assignments:
            was_locked = (item.shift_date, item.shift_type, item.staff_id) in locked_keys
            self.db.add(
                dbm.ShiftAssignment(
                    schedule_run_id=repaired_run.id,
                    shift_date=item.shift_date,
                    shift_type=dbm.ShiftType(item.shift_type.value),
                    staff_id=item.staff_id,
                    origin=dbm.AssignmentOrigin(item.origin.value),
                    is_locked=was_locked,
                )
            )

        self.db.commit()
        self.db.refresh(repaired_run)
        return repaired_run

    def publish_run(
        self,
        run_id: int,
        published_at: datetime | None = None,
    ) -> dbm.ScheduleRun:
        """
        Atomically publishes a DRAFT schedule run:
        1. Archives overlapping PUBLISHED runs.
        2. Commits NightTurnBlock progress (ACTIVE / COMPLETED / INTERRUPTED).
        3. Advances CycleQueueEntry ranks and DEFERRED flags.
        4. Records RH_DAY and HOLIDAY_PAY entries in CompensationLedger.
        """
        run = self._get_run_with_assignments(run_id)
        if run.status != dbm.ScheduleRunStatus.DRAFT:
            raise ConflictError(
                f"Only DRAFT schedules can be published (current status={run.status.value})."
            )

        pub_ts = published_at or datetime.now(timezone.utc)

        # 1. Archive any overlapping PUBLISHED runs
        overlapping = self.db.scalars(
            select(dbm.ScheduleRun).where(
                dbm.ScheduleRun.id != run.id,
                dbm.ScheduleRun.status == dbm.ScheduleRunStatus.PUBLISHED,
                dbm.ScheduleRun.start_date <= run.end_date,
                dbm.ScheduleRun.end_date >= run.start_date,
            )
        ).all()
        for prev_run in overlapping:
            prev_run.status = dbm.ScheduleRunStatus.ARCHIVED

        # 2. Build SolverInput snapshot and reconstruct final SolverOutput from DB rows
        solver_input = self._build_solver_input(
            start_date=run.start_date,
            end_date=run.end_date,
        )
        reconstructed_output = self._reconstruct_output_from_run(run, solver_input)

        # 3. Persist NightTurnBlock updates and link ShiftAssignment.night_turn_block_id
        self._commit_night_turn_blocks(run, solver_input, reconstructed_output)

        # 4. Collect any SUBSTITUTION swaps recorded on this DRAFT before publishing
        substitutions = self._load_run_substitutions(run, solver_input)

        # 5. Compute and apply CycleQueueEntry transitions
        transitions = compute_publish_transitions(
            solver_input=solver_input,
            solver_output=reconstructed_output,
            substitutions=substitutions,
            published_at=pub_ts,
        )
        self._apply_queue_transitions(transitions)

        # 6. Populate CompensationLedger (RH_DAY & HOLIDAY_PAY)
        self._commit_compensation_ledger(run, solver_input, reconstructed_output)

        run.status = dbm.ScheduleRunStatus.PUBLISHED
        self.db.commit()
        self.db.refresh(run)
        return run

    # -------------------------------------------------------------------------
    # DATABASE -> SOLVER INPUT HYDRATION
    # -------------------------------------------------------------------------

    def _build_solver_input(
        self,
        start_date: date,
        end_date: date,
        locked_assignments: tuple[ss.LockedAssignment, ...] = (),
        previous_published_assignments: tuple[ss.PreviousAssignment, ...] = (),
    ) -> ss.SolverInput:
        lab_cfg = self._load_lab_config()

        staff_rows = self.db.scalars(
            select(dbm.Staff)
            .where(dbm.Staff.is_active.is_(True))
            .order_by(dbm.Staff.id)
        ).all()
        staff_members = tuple(
            ss.StaffMember(
                id=s.id,
                full_name=s.full_name,
                role=ss.StaffRole(s.role.value),
                is_active=s.is_active,
            )
            for s in staff_rows
        )

        couple_rows = self.db.scalars(
            select(dbm.NoonCouple)
            .where(dbm.NoonCouple.is_active.is_(True))
            .order_by(dbm.NoonCouple.id)
        ).all()
        noon_couples = tuple(
            ss.NoonCouple(
                id=c.id,
                member_a_id=c.member_a_id,
                member_b_id=c.member_b_id,
                is_active=c.is_active,
            )
            for c in couple_rows
        )

        # Calendar overrides (include start_date - 1 for lookback context)
        cal_rows = self.db.scalars(
            select(dbm.CalendarDay).where(
                dbm.CalendarDay.calendar_date >= start_date - timedelta(days=1),
                dbm.CalendarDay.calendar_date <= end_date,
            )
        ).all()
        calendar_days = {
            c.calendar_date: ss.CalendarDayInfo(
                calendar_date=c.calendar_date,
                day_type=ss.DayType(c.day_type.value),
                special_holiday_id=c.special_holiday_id,
            )
            for c in cal_rows
        }

        # Expand approved absences + employment boundary dates into (staff_id, date) pairs
        absence_set: set[tuple[int, date]] = set()
        absence_rows = self.db.scalars(
            select(dbm.Absence).where(
                dbm.Absence.start_date <= end_date,
                dbm.Absence.end_date >= start_date,
            )
        ).all()
        for ab in absence_rows:
            cur = max(start_date, ab.start_date)
            stop = min(end_date, ab.end_date)
            while cur <= stop:
                absence_set.add((ab.staff_id, cur))
                cur += timedelta(days=1)

        for s in staff_rows:
            if s.joined_at > start_date:
                cur = start_date
                stop = min(end_date, s.joined_at - timedelta(days=1))
                while cur <= stop:
                    absence_set.add((s.id, cur))
                    cur += timedelta(days=1)
            if s.left_at is not None and s.left_at < end_date:
                cur = max(start_date, s.left_at + timedelta(days=1))
                while cur <= end_date:
                    absence_set.add((s.id, cur))
                    cur += timedelta(days=1)

        # Interpersonal relations
        rel_rows = self.db.scalars(
            select(dbm.StaffRelation).where(dbm.StaffRelation.is_active.is_(True))
        ).all()
        incompatible_pairs: list[tuple[int, int]] = []
        preferred_night_pairs: list[tuple[int, int]] = []
        for rel in rel_rows:
            pair = (rel.staff_a_id, rel.staff_b_id)
            if rel.relation_type == dbm.RelationType.INCOMPATIBLE:
                incompatible_pairs.append(pair)
            elif rel.relation_type == dbm.RelationType.PREFERRED_NIGHT_PAIR:
                preferred_night_pairs.append(pair)

        # Rotation queues
        cycle_rows = self.db.scalars(
            select(dbm.RotationCycle).options(selectinload(dbm.RotationCycle.queue_entries))
        ).all()
        standard_queues: dict[ss.CycleType, tuple[ss.QueueEntry, ...]] = {}
        special_queues: dict[int, tuple[ss.QueueEntry, ...]] = {}

        for cyc in cycle_rows:
            entries = tuple(
                ss.QueueEntry(
                    entity_id=(
                        e.noon_couple_id
                        if cyc.cycle_type == dbm.CycleType.NOON
                        else e.staff_id
                    ),
                    rank_order=e.rank_order,
                    status=ss.QueueStatus(e.status.value),
                    deferred_since=e.deferred_since,
                )
                for e in cyc.queue_entries
                if e.is_active
                and (e.noon_couple_id is not None or e.staff_id is not None)
            )
            if (
                cyc.cycle_type == dbm.CycleType.SPECIAL_HOLIDAY
                and cyc.special_holiday_id is not None
            ):
                special_queues[cyc.special_holiday_id] = entries
            else:
                standard_queues[ss.CycleType(cyc.cycle_type.value)] = entries

        # Lookback boundary: who worked NIGHT on start_date - 1 in a PUBLISHED schedule
        prev_day = start_date - timedelta(days=1)
        prev_night_rows = self.db.execute(
            select(dbm.ShiftAssignment.staff_id, dbm.Staff.role)
            .join(dbm.ScheduleRun, dbm.ShiftAssignment.schedule_run_id == dbm.ScheduleRun.id)
            .join(dbm.Staff, dbm.ShiftAssignment.staff_id == dbm.Staff.id)
            .where(
                dbm.ScheduleRun.status == dbm.ScheduleRunStatus.PUBLISHED,
                dbm.ShiftAssignment.shift_date == prev_day,
                dbm.ShiftAssignment.shift_type == dbm.ShiftType.NIGHT,
            )
        ).all()
        prev_night_staff = frozenset(row[0] for row in prev_night_rows)
        prev_morning_night_count = sum(
            1 for _, role in prev_night_rows if role == dbm.StaffRole.MORNING
        )

        # Carry-over ACTIVE / INTERRUPTED night turn blocks (active staff only, prior to start_date)
        turn_rows = self.db.scalars(
            select(dbm.NightTurnBlock)
            .join(dbm.Staff, dbm.NightTurnBlock.staff_id == dbm.Staff.id)
            .where(
                dbm.Staff.is_active.is_(True),
                dbm.NightTurnBlock.start_date < start_date,
                dbm.NightTurnBlock.status.in_(
                    [dbm.TurnStatus.ACTIVE, dbm.TurnStatus.INTERRUPTED]
                ),
            )
        ).all()
        existing_turns = tuple(
            ss.ExistingNightTurn(
                block_id=t.id,
                staff_id=t.staff_id,
                target_nights=t.target_nights,
                completed_nights=t.completed_nights,
                start_date=t.start_date,
                status=ss.TurnStatus(t.status.value),
            )
            for t in turn_rows
        )

        rolling_history = self._load_rolling_history(start_date, noon_couples)

        return ss.SolverInput(
            start_date=start_date,
            end_date=end_date,
            staff=staff_members,
            noon_couples=noon_couples,
            config=lab_cfg,
            calendar_days=calendar_days,
            absences=frozenset(absence_set),
            incompatible_pairs=tuple(incompatible_pairs),
            preferred_night_pairs=tuple(preferred_night_pairs),
            queues=standard_queues,
            special_holiday_queues=special_queues,
            history_worked_night_prev_day=prev_night_staff,
            history_morning_night_count_prev_day=prev_morning_night_count,
            existing_night_turns=existing_turns,
            locked_assignments=locked_assignments,
            previous_published_assignments=previous_published_assignments,
            **rolling_history,
        )

    def _load_rolling_history(
        self,
        start_date: date,
        noon_couples: tuple[ss.NoonCouple, ...] | list[ss.NoonCouple],
        lookback_days: int = 45,
    ) -> dict[str, dict]:
        window_start = start_date - timedelta(days=lookback_days)
        window_end = start_date - timedelta(days=1)

        rows = self.db.scalars(
            select(dbm.ShiftAssignment)
            .join(dbm.ScheduleRun, dbm.ShiftAssignment.schedule_run_id == dbm.ScheduleRun.id)
            .where(
                dbm.ScheduleRun.status == dbm.ScheduleRunStatus.PUBLISHED,
                dbm.ShiftAssignment.shift_date >= window_start,
                dbm.ShiftAssignment.shift_date <= window_end,
            )
        ).all()

        member_to_couple = {
            mid: c.id for c in noon_couples if c.is_active for mid in c.member_ids
        }

        last_night_date: dict[int, date] = {}
        last_noon_date: dict[int, date] = {}
        last_sunday_date: dict[int, date] = {}

        night_counts: dict[int, int] = defaultdict(int)
        noon_weeks_seen: dict[int, set[tuple[int, int]]] = defaultdict(set)
        sun_m_counts: dict[int, int] = defaultdict(int)
        sun_n_counts: dict[int, int] = defaultdict(int)

        for a in rows:
            sid = a.staff_id
            dt = a.shift_date
            st = a.shift_type

            if st == dbm.ShiftType.NIGHT:
                night_counts[sid] += 1
                if sid not in last_night_date or dt > last_night_date[sid]:
                    last_night_date[sid] = dt

            if dt.weekday() == 6:  # Sunday
                if st == dbm.ShiftType.MORNING:
                    sun_m_counts[sid] += 1
                elif st == dbm.ShiftType.NOON:
                    sun_n_counts[sid] += 1
                if st in (dbm.ShiftType.MORNING, dbm.ShiftType.NOON):
                    if sid not in last_sunday_date or dt > last_sunday_date[sid]:
                        last_sunday_date[sid] = dt
            elif st == dbm.ShiftType.NOON:
                cid = member_to_couple.get(sid)
                if cid is not None:
                    iso = dt.isocalendar()
                    noon_weeks_seen[cid].add((iso.year, iso.week))
                    if cid not in last_noon_date or dt > last_noon_date[cid]:
                        last_noon_date[cid] = dt

        return {
            "history_last_night_date": last_night_date,
            "history_last_noon_date": last_noon_date,
            "history_last_sunday_date": last_sunday_date,
            "history_night_shifts_count": dict(night_counts),
            "history_noon_weeks_count": {cid: len(wks) for cid, wks in noon_weeks_seen.items()},
            "history_sunday_morning_count": dict(sun_m_counts),
            "history_sunday_noon_count": dict(sun_n_counts),
        }

    def _load_lab_config(self) -> ss.LabConfig:
        row = self.db.get(dbm.LabSettings, 1)
        if row is None:
            return ss.LabConfig()

        raw_weights = row.tier_weights or {}
        valid_fields = ss.TierWeights.__dataclass_fields__.keys()
        filtered_weights = {
            k: int(v) for k, v in raw_weights.items() if k in valid_fields
        }
        return ss.LabConfig(
            night_turn_target_nights=row.night_turn_target_nights,
            night_turn_max_nights=row.night_turn_max_nights,
            noon_slots_required=row.noon_slots_required,
            night_slots_required=row.night_slots_required,
            sunday_morning_slots=row.sunday_morning_slots,
            sunday_noon_slots=row.sunday_noon_slots,
            tier_weights=ss.TierWeights(**filtered_weights),
        )

    # -------------------------------------------------------------------------
    # PUBLISH RECONSTRUCTION & STATE PERSISTENCE
    # -------------------------------------------------------------------------

    def _reconstruct_output_from_run(
        self,
        run: dbm.ScheduleRun,
        solver_input: ss.SolverInput,
    ) -> ss.SolverOutput:
        """
        Rebuilds SolverOutput from persisted ShiftAssignment rows so manual edits
        and swaps made while in DRAFT are respected during queue & ledger updates.
        """
        staff_by_id = {s.id: s for s in solver_input.staff}
        existing_by_staff: dict[int, ss.ExistingNightTurn] = {}
        for blk in solver_input.existing_night_turns:
            prev = existing_by_staff.get(blk.staff_id)
            if prev is None or blk.status == ss.TurnStatus.ACTIVE:
                existing_by_staff[blk.staff_id] = blk

        # Group morning-staff NIGHT assignments into turns
        night_dates_by_staff: dict[int, list[date]] = defaultdict(list)
        for a in run.assignments:
            st_member = staff_by_id.get(a.staff_id)
            if (
                a.shift_type == dbm.ShiftType.NIGHT
                and st_member is not None
                and st_member.role == ss.StaffRole.MORNING
            ):
                night_dates_by_staff[a.staff_id].append(a.shift_date)

        planned_turns: list[ss.PlannedNightTurn] = []
        turn_idx_lookup: dict[tuple[int, date], int] = {}
        target_default = solver_input.config.night_turn_target_nights
        max_nights = solver_input.config.night_turn_max_nights

        for sid, worked_dates in night_dates_by_staff.items():
            worked_dates.sort()
            carry = existing_by_staff.get(sid)

            # Split into contiguous turns (gap > 3 days or reached max_nights starts a new turn)
            segments: list[list[date]] = []
            cur_seg: list[date] = []
            for d in worked_dates:
                if not cur_seg:
                    cur_seg = [d]
                    continue
                prior_nights = carry.completed_nights if (carry and len(segments) == 0) else 0
                seg_max = max(
                    max_nights,
                    carry.target_nights if (carry and len(segments) == 0) else target_default,
                )
                if (d - cur_seg[-1]).days > 3 or (prior_nights + len(cur_seg)) >= seg_max:
                    segments.append(cur_seg)
                    cur_seg = [d]
                else:
                    cur_seg.append(d)
            if cur_seg:
                segments.append(cur_seg)

            for seg_i, seg in enumerate(segments):
                use_carry = carry is not None and seg_i == 0
                prior = carry.completed_nights if use_carry else 0
                target = carry.target_nights if use_carry else target_default
                carried_id = carry.block_id if use_carry else None
                start_dt = (
                    carry.start_date
                    if (use_carry and carry.status == ss.TurnStatus.ACTIVE)
                    else seg[0]
                )
                end_dt = seg[-1]
                total_done = prior + len(seg)

                if total_done >= target:
                    t_status = ss.TurnStatus.COMPLETED
                elif (run.end_date - end_dt).days <= 1:
                    t_status = ss.TurnStatus.ACTIVE
                else:
                    t_status = ss.TurnStatus.INTERRUPTED

                idx = len(planned_turns)
                planned_turns.append(
                    ss.PlannedNightTurn(
                        staff_id=sid,
                        start_date=start_dt,
                        end_date=end_dt,
                        morning_excuse_until=end_dt + timedelta(days=1),
                        nights_worked_in_horizon=len(seg),
                        total_completed_nights=total_done,
                        target_nights=target,
                        status=t_status,
                        carried_from_block_id=carried_id,
                    )
                )
                for d in seg:
                    turn_idx_lookup[(sid, d)] = idx

        # Handle ACTIVE carry-over blocks that worked 0 nights in this horizon -> INTERRUPTED
        for sid, carry in existing_by_staff.items():
            if carry.status == ss.TurnStatus.ACTIVE and sid not in night_dates_by_staff:
                planned_turns.append(
                    ss.PlannedNightTurn(
                        staff_id=sid,
                        start_date=carry.start_date,
                        end_date=run.start_date - timedelta(days=1),
                        morning_excuse_until=run.start_date,
                        nights_worked_in_horizon=0,
                        total_completed_nights=carry.completed_nights,
                        target_nights=carry.target_nights,
                        status=ss.TurnStatus.INTERRUPTED,
                        carried_from_block_id=carry.block_id,
                    )
                )

        # Reconstruct assignments & compensation events
        planned_assignments: list[ss.PlannedAssignment] = []
        compensations: list[ss.PlannedCompensation] = []
        weekday_noon_by_week: dict[tuple[int, int], set[int]] = defaultdict(set)

        for a in run.assignments:
            st_enum = ss.ShiftType(a.shift_type.value)
            st_member = staff_by_id.get(a.staff_id)
            day_info = solver_input.calendar_days.get(
                a.shift_date,
                ss.CalendarDayInfo(
                    calendar_date=a.shift_date,
                    day_type=(
                        ss.DayType.SUNDAY if a.shift_date.weekday() == 6 else ss.DayType.WEEKDAY
                    ),
                ),
            )

            if st_enum == ss.ShiftType.NOON and day_info.day_type == ss.DayType.WEEKDAY:
                iso = a.shift_date.isocalendar()
                weekday_noon_by_week[(iso.year, iso.week)].add(a.staff_id)

            planned_assignments.append(
                ss.PlannedAssignment(
                    shift_date=a.shift_date,
                    shift_type=st_enum,
                    staff_id=a.staff_id,
                    origin=ss.AssignmentOrigin(a.origin.value),
                    night_turn_index=(
                        turn_idx_lookup.get((a.staff_id, a.shift_date))
                        if st_enum == ss.ShiftType.NIGHT
                        else None
                    ),
                )
            )

            if (
                st_enum == ss.ShiftType.NIGHT
                and st_member is not None
                and st_member.role == ss.StaffRole.MORNING
                and a.shift_date.weekday() in (5, 6)
            ):
                compensations.append(
                    ss.PlannedCompensation(
                        staff_id=a.staff_id,
                        shift_date=a.shift_date,
                        shift_type=st_enum,
                        compensation_type=ss.CompensationType.RH_DAY,
                        units=1.0,
                    )
                )

            if day_info.day_type in (ss.DayType.NORMAL_HOLIDAY, ss.DayType.SPECIAL_HOLIDAY):
                compensations.append(
                    ss.PlannedCompensation(
                        staff_id=a.staff_id,
                        shift_date=a.shift_date,
                        shift_type=st_enum,
                        compensation_type=ss.CompensationType.HOLIDAY_PAY,
                        units=1.0,
                    )
                )

        # Match each ISO week's Mon-Sat Noon workers back to a NoonCouple
        weekly_couples: dict[tuple[int, int], int] = {}
        for week_key, worker_ids in weekday_noon_by_week.items():
            best_couple_id: int | None = None
            best_overlap = 0
            for c in solver_input.noon_couples:
                overlap = len(worker_ids.intersection(c.member_ids))
                if overlap > best_overlap:
                    best_overlap = overlap
                    best_couple_id = c.id
            if best_couple_id is not None:
                weekly_couples[week_key] = best_couple_id

        return ss.SolverOutput(
            status=run.solver_status or "OPTIMAL",
            objective_value=run.objective_score,
            solve_time_ms=0.0,
            assignments=tuple(planned_assignments),
            night_turns=tuple(planned_turns),
            weekly_noon_couples=weekly_couples,
            compensation_events=tuple(compensations),
        )

    def _commit_night_turn_blocks(
        self,
        run: dbm.ScheduleRun,
        solver_input: ss.SolverInput,
        output: ss.SolverOutput,
    ) -> None:
        assignment_by_key = {
            (a.staff_id, a.shift_date): a
            for a in run.assignments
            if a.shift_type == dbm.ShiftType.NIGHT
        }

        for turn in output.night_turns:
            if turn.carried_from_block_id is not None:
                block = self.db.get(dbm.NightTurnBlock, turn.carried_from_block_id)
                if block is not None:
                    block.completed_nights = turn.total_completed_nights
                    block.morning_excuse_until = turn.morning_excuse_until
                    block.status = dbm.TurnStatus(turn.status.value)
                else:
                    block = dbm.NightTurnBlock(
                        staff_id=turn.staff_id,
                        target_nights=turn.target_nights,
                        completed_nights=turn.total_completed_nights,
                        start_date=turn.start_date,
                        morning_excuse_until=turn.morning_excuse_until,
                        status=dbm.TurnStatus(turn.status.value),
                    )
                    self.db.add(block)
                    self.db.flush()
            else:
                block = dbm.NightTurnBlock(
                    staff_id=turn.staff_id,
                    target_nights=turn.target_nights,
                    completed_nights=turn.total_completed_nights,
                    start_date=turn.start_date,
                    morning_excuse_until=turn.morning_excuse_until,
                    status=dbm.TurnStatus(turn.status.value),
                )
                self.db.add(block)
                self.db.flush()

            cur = max(run.start_date, turn.start_date)
            stop = min(run.end_date, turn.end_date)
            while cur <= stop:
                sa = assignment_by_key.get((turn.staff_id, cur))
                if sa is not None:
                    sa.night_turn_block_id = block.id
                cur += timedelta(days=1)

    def _load_run_substitutions(
        self,
        run: dbm.ScheduleRun,
        solver_input: ss.SolverInput,
    ) -> tuple[SubstitutionEvent, ...]:
        assignment_ids = [a.id for a in run.assignments]
        if not assignment_ids:
            return ()

        swap_rows = self.db.scalars(
            select(dbm.ShiftSwap).where(
                dbm.ShiftSwap.swap_type == dbm.SwapType.SUBSTITUTION,
                dbm.ShiftSwap.original_assignment_id.in_(assignment_ids),
            )
        ).all()
        if not swap_rows:
            return ()

        by_id = {a.id: a for a in run.assignments}
        staff_by_id = {s.id: s for s in solver_input.staff}
        couple_by_member: dict[int, int] = {}
        for c in solver_input.noon_couples:
            for mid in c.member_ids:
                couple_by_member[mid] = c.id

        events: list[SubstitutionEvent] = []
        for sw in swap_rows:
            sa = by_id.get(sw.original_assignment_id)
            if sa is None:
                continue
            day_info = solver_input.calendar_days.get(
                sa.shift_date,
                ss.CalendarDayInfo(
                    calendar_date=sa.shift_date,
                    day_type=(
                        ss.DayType.SUNDAY if sa.shift_date.weekday() == 6 else ss.DayType.WEEKDAY
                    ),
                ),
            )
            cyc_type, entity_id, sh_id = self._resolve_cycle_for_assignment(
                shift_date=sa.shift_date,
                shift_type=sa.shift_type,
                day_info=day_info,
                staff_id=sw.from_staff_id,
                staff_role=staff_by_id[sw.from_staff_id].role,
                couple_by_member=couple_by_member,
            )
            if cyc_type is not None and entity_id is not None:
                events.append(
                    SubstitutionEvent(
                        cycle_type=cyc_type,
                        original_entity_id=entity_id,
                        substitute_staff_id=sw.to_staff_id,
                        shift_date=sa.shift_date,
                        shift_type=ss.ShiftType(sa.shift_type.value),
                        special_holiday_id=sh_id,
                    )
                )
        return tuple(events)

    def _apply_queue_transitions(self, transitions: Any) -> None:
        cycles = self.db.scalars(
            select(dbm.RotationCycle).options(selectinload(dbm.RotationCycle.queue_entries))
        ).all()

        for cyc in cycles:
            if (
                cyc.cycle_type == dbm.CycleType.SPECIAL_HOLIDAY
                and cyc.special_holiday_id is not None
            ):
                updated_list = transitions.updated_special_holiday_queues.get(
                    cyc.special_holiday_id, ()
                )
            else:
                updated_list = transitions.updated_queues.get(
                    ss.CycleType(cyc.cycle_type.value), ()
                )

            by_entity = {u.entity_id: u for u in updated_list}
            for entry in cyc.queue_entries:
                eid = (
                    entry.noon_couple_id
                    if cyc.cycle_type == dbm.CycleType.NOON
                    else entry.staff_id
                )
                upd = by_entity.get(eid)
                if upd is None:
                    continue
                entry.rank_order = upd.rank_order
                entry.status = dbm.QueueStatus(upd.status.value)
                entry.deferred_since = upd.deferred_since
                if upd.last_served_at is not None:
                    entry.last_served_at = upd.last_served_at

    def _commit_compensation_ledger(
        self,
        run: dbm.ScheduleRun,
        solver_input: ss.SolverInput,
        output: ss.SolverOutput,
    ) -> None:
        assignment_lookup = {
            (a.staff_id, a.shift_date, ss.ShiftType(a.shift_type.value)): a
            for a in run.assignments
        }

        for comp in output.compensation_events:
            sa = assignment_lookup.get((comp.staff_id, comp.shift_date, comp.shift_type))
            if sa is None:
                continue

            existing = self.db.scalar(
                select(dbm.CompensationLedger).where(
                    dbm.CompensationLedger.shift_assignment_id == sa.id,
                    dbm.CompensationLedger.compensation_type
                    == dbm.CompensationType(comp.compensation_type.value),
                )
            )
            if existing is not None:
                continue

            self.db.add(
                dbm.CompensationLedger(
                    staff_id=comp.staff_id,
                    shift_assignment_id=sa.id,
                    shift_date=comp.shift_date,
                    compensation_type=dbm.CompensationType(comp.compensation_type.value),
                    units=Decimal(f"{comp.units:.2f}"),
                    status=dbm.LedgerStatus.EARNED,
                )
            )

    @staticmethod
    def _resolve_cycle_for_assignment(
        shift_date: date,
        shift_type: dbm.ShiftType,
        day_info: ss.CalendarDayInfo,
        staff_id: int,
        staff_role: ss.StaffRole,
        couple_by_member: dict[int, int],
    ) -> tuple[ss.CycleType | None, int | None, int | None]:
        if shift_type == dbm.ShiftType.NIGHT:
            if staff_role == ss.StaffRole.MORNING:
                return ss.CycleType.NIGHT_REPLACEMENT, staff_id, None
            return None, None, None

        if day_info.day_type == ss.DayType.SUNDAY:
            cyc = (
                ss.CycleType.SUNDAY_MORNING
                if shift_type == dbm.ShiftType.MORNING
                else ss.CycleType.SUNDAY_NOON
            )
            return cyc, staff_id, None

        if day_info.day_type == ss.DayType.NORMAL_HOLIDAY:
            return ss.CycleType.NORMAL_HOLIDAY, staff_id, None

        if day_info.day_type == ss.DayType.SPECIAL_HOLIDAY:
            return ss.CycleType.SPECIAL_HOLIDAY, staff_id, day_info.special_holiday_id

        if shift_type == dbm.ShiftType.NOON:
            couple_id = couple_by_member.get(staff_id)
            if couple_id is not None:
                return ss.CycleType.NOON, couple_id, None

        return None, None, None

    def _get_run_with_assignments(self, run_id: int) -> dbm.ScheduleRun:
        run = self.db.scalar(
            select(dbm.ScheduleRun)
            .options(selectinload(dbm.ScheduleRun.assignments))
            .where(dbm.ScheduleRun.id == run_id)
        )
        if run is None:
            raise NotFoundError(f"ScheduleRun {run_id} not found.")
        return run

    @staticmethod
    def _serialize_violation(v: ss.RuleViolation) -> dict[str, Any]:
        raw = asdict(v)
        if raw.get("shift_date") is not None:
            raw["shift_date"] = raw["shift_date"].isoformat()
        if raw.get("shift_type") is not None:
            raw["shift_type"] = v.shift_type.value
        raw["staff_ids"] = list(v.staff_ids)
        return raw