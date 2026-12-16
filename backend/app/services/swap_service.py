from __future__ import annotations

from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, selectinload

from app.models import domain as dbm
from app.services.exceptions import ConflictError, NotFoundError, ValidationError


class SwapService:
    """Handles atomic shift Substitutions and Permutations with ledger & queue updates."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def record_substitution(
        self,
        assignment_id: int,
        to_staff_id: int,
        reason: str | None = None,
    ) -> dbm.ShiftSwap:
        """
        Records a one-way substitution:
        - Replaces original holder with substitute_staff_id and locks the assignment.
        - If the schedule is already PUBLISHED:
          * Moves the original holder (or couple) to MAX(rank_order) + 1 in the cycle.
          * Leaves the substitute's queue rank untouched.
          * Transfers RH_DAY / HOLIDAY_PAY credit to the substitute.
        """
        assignment = self._get_assignment(assignment_id)
        if assignment.staff_id == to_staff_id:
            raise ValidationError("Substitute staff member must differ from the current assignee.")

        from_staff = self._get_active_staff(assignment.staff_id)
        to_staff = self._get_active_staff(to_staff_id)

        self._validate_staff_eligible_for_slot(
            staff=to_staff,
            shift_date=assignment.shift_date,
            shift_type=assignment.shift_type,
            schedule_run_id=assignment.schedule_run_id,
            ignore_assignment_ids={assignment.id},
        )

        from_staff_id = from_staff.id
        assignment.staff_id = to_staff.id
        assignment.origin = dbm.AssignmentOrigin.SUBSTITUTION
        assignment.is_locked = True

        swap = dbm.ShiftSwap(
            swap_type=dbm.SwapType.SUBSTITUTION,
            original_assignment_id=assignment.id,
            from_staff_id=from_staff_id,
            to_staff_id=to_staff.id,
            paired_assignment_id=None,
            reason=reason,
        )
        self.db.add(swap)

        run = self.db.get(dbm.ScheduleRun, assignment.schedule_run_id)
        if run is not None and run.status == dbm.ScheduleRunStatus.PUBLISHED:
            self._advance_original_holder_queue(
                assignment=assignment,
                original_staff=from_staff,
            )
            self._sync_assignment_compensation(
                assignment=assignment,
                actual_worker=to_staff,
            )

        self.db.commit()
        self.db.refresh(swap)
        return swap

    def record_permutation(
        self,
        assignment_a_id: int,
        assignment_b_id: int,
        reason: str | None = None,
    ) -> dbm.ShiftSwap:
        """
        Records a mutual 1-for-1 shift exchange between two staff members.
        Both shifts become PERMUTATION and locked, and RH/Holiday credits follow
        the worker who actually performs each shift.
        """
        if assignment_a_id == assignment_b_id:
            raise ValidationError("Cannot permute an assignment with itself.")

        sa_a = self._get_assignment(assignment_a_id)
        sa_b = self._get_assignment(assignment_b_id)

        if sa_a.schedule_run_id != sa_b.schedule_run_id:
            raise ValidationError("Permuted assignments must belong to the same schedule run.")
        if sa_a.staff_id == sa_b.staff_id:
            raise ValidationError("Permuted assignments must belong to two different staff members.")

        staff_a = self._get_active_staff(sa_a.staff_id)
        staff_b = self._get_active_staff(sa_b.staff_id)
        ignored = {sa_a.id, sa_b.id}

        self._validate_staff_eligible_for_slot(
            staff=staff_b,
            shift_date=sa_a.shift_date,
            shift_type=sa_a.shift_type,
            schedule_run_id=sa_a.schedule_run_id,
            ignore_assignment_ids=ignored,
        )
        self._validate_staff_eligible_for_slot(
            staff=staff_a,
            shift_date=sa_b.shift_date,
            shift_type=sa_b.shift_type,
            schedule_run_id=sa_b.schedule_run_id,
            ignore_assignment_ids=ignored,
        )

        sa_a.staff_id, sa_b.staff_id = staff_b.id, staff_a.id
        sa_a.origin = dbm.AssignmentOrigin.PERMUTATION
        sa_b.origin = dbm.AssignmentOrigin.PERMUTATION
        sa_a.is_locked = True
        sa_b.is_locked = True

        swap = dbm.ShiftSwap(
            swap_type=dbm.SwapType.PERMUTATION,
            original_assignment_id=sa_a.id,
            paired_assignment_id=sa_b.id,
            from_staff_id=staff_a.id,
            to_staff_id=staff_b.id,
            reason=reason,
        )
        self.db.add(swap)

        run = self.db.get(dbm.ScheduleRun, sa_a.schedule_run_id)
        if run is not None and run.status == dbm.ScheduleRunStatus.PUBLISHED:
            self._sync_assignment_compensation(assignment=sa_a, actual_worker=staff_b)
            self._sync_assignment_compensation(assignment=sa_b, actual_worker=staff_a)

        self.db.commit()
        self.db.refresh(swap)
        return swap

    # -------------------------------------------------------------------------
    # VALIDATION & POST-PUBLISH LEDGER / QUEUE HELPERS
    # -------------------------------------------------------------------------

    def _validate_staff_eligible_for_slot(
        self,
        staff: dbm.Staff,
        shift_date,
        shift_type: dbm.ShiftType,
        schedule_run_id: int,
        ignore_assignment_ids: set[int],
    ) -> None:
        if staff.role == dbm.StaffRole.NIGHT and shift_type != dbm.ShiftType.NIGHT:
            raise ValidationError(
                f"{staff.full_name} is dedicated NIGHT staff and cannot work {shift_type.value}."
            )

        has_absence = self.db.scalar(
            select(dbm.Absence.id).where(
                dbm.Absence.staff_id == staff.id,
                dbm.Absence.start_date <= shift_date,
                dbm.Absence.end_date >= shift_date,
            )
        )
        if has_absence is not None:
            raise ConflictError(
                f"{staff.full_name} has an approved absence on {shift_date}."
            )

        conflict = self.db.scalar(
            select(dbm.ShiftAssignment.id).where(
                dbm.ShiftAssignment.schedule_run_id == schedule_run_id,
                dbm.ShiftAssignment.staff_id == staff.id,
                dbm.ShiftAssignment.shift_date == shift_date,
                dbm.ShiftAssignment.id.not_in(ignore_assignment_ids),
            )
        )
        if conflict is not None:
            raise ConflictError(
                f"{staff.full_name} is already assigned to another shift on {shift_date}."
            )

    def _advance_original_holder_queue(
        self,
        assignment: dbm.ShiftAssignment,
        original_staff: dbm.Staff,
    ) -> None:
        cal = self.db.get(dbm.CalendarDay, assignment.shift_date)
        day_type = (
            cal.day_type
            if cal is not None
            else (
                dbm.DayType.SUNDAY
                if assignment.shift_date.weekday() == 6
                else dbm.DayType.WEEKDAY
            )
        )

        cycle: dbm.RotationCycle | None = None
        is_couple_cycle = False

        if assignment.shift_type == dbm.ShiftType.NIGHT:
            if original_staff.role == dbm.StaffRole.MORNING:
                cycle = self._get_standard_cycle(dbm.CycleType.NIGHT_REPLACEMENT)
        elif day_type == dbm.DayType.SUNDAY:
            cyc_type = (
                dbm.CycleType.SUNDAY_MORNING
                if assignment.shift_type == dbm.ShiftType.MORNING
                else dbm.CycleType.SUNDAY_NOON
            )
            cycle = self._get_standard_cycle(cyc_type)
        elif day_type == dbm.DayType.NORMAL_HOLIDAY:
            cycle = self._get_standard_cycle(dbm.CycleType.NORMAL_HOLIDAY)
        elif day_type == dbm.DayType.SPECIAL_HOLIDAY and cal and cal.special_holiday_id:
            cycle = self.db.scalar(
                select(dbm.RotationCycle)
                .options(selectinload(dbm.RotationCycle.queue_entries))
                .where(dbm.RotationCycle.special_holiday_id == cal.special_holiday_id)
            )
        elif assignment.shift_type == dbm.ShiftType.NOON:
            cycle = self._get_standard_cycle(dbm.CycleType.NOON)
            is_couple_cycle = True

        if cycle is None or not cycle.queue_entries:
            return

        max_rank = max(e.rank_order for e in cycle.queue_entries)

        if is_couple_cycle:
            couple = self.db.scalar(
                select(dbm.NoonCouple).where(
                    dbm.NoonCouple.is_active.is_(True),
                    (dbm.NoonCouple.member_a_id == original_staff.id)
                    | (dbm.NoonCouple.member_b_id == original_staff.id),
                )
            )
            if couple is None:
                return
            entry = next(
                (e for e in cycle.queue_entries if e.noon_couple_id == couple.id),
                None,
            )
        else:
            entry = next(
                (e for e in cycle.queue_entries if e.staff_id == original_staff.id),
                None,
            )

        if entry is not None:
            entry.rank_order = max_rank + 1
            entry.status = dbm.QueueStatus.READY
            entry.deferred_since = None
            entry.last_served_at = assignment.shift_date

    def _sync_assignment_compensation(
        self,
        assignment: dbm.ShiftAssignment,
        actual_worker: dbm.Staff,
    ) -> None:
        # Remove any existing EARNED rows for this assignment before recalculating
        self.db.execute(
            delete(dbm.CompensationLedger).where(
                dbm.CompensationLedger.shift_assignment_id == assignment.id,
                dbm.CompensationLedger.status == dbm.LedgerStatus.EARNED,
            )
        )

        cal = self.db.get(dbm.CalendarDay, assignment.shift_date)
        day_type = (
            cal.day_type
            if cal is not None
            else (
                dbm.DayType.SUNDAY
                if assignment.shift_date.weekday() == 6
                else dbm.DayType.WEEKDAY
            )
        )

        if (
            assignment.shift_type == dbm.ShiftType.NIGHT
            and actual_worker.role == dbm.StaffRole.MORNING
            and assignment.shift_date.weekday() in (5, 6)
        ):
            self.db.add(
                dbm.CompensationLedger(
                    staff_id=actual_worker.id,
                    shift_assignment_id=assignment.id,
                    shift_date=assignment.shift_date,
                    compensation_type=dbm.CompensationType.RH_DAY,
                    units=Decimal("1.00"),
                    status=dbm.LedgerStatus.EARNED,
                )
            )

        if day_type in (dbm.DayType.NORMAL_HOLIDAY, dbm.DayType.SPECIAL_HOLIDAY):
            self.db.add(
                dbm.CompensationLedger(
                    staff_id=actual_worker.id,
                    shift_assignment_id=assignment.id,
                    shift_date=assignment.shift_date,
                    compensation_type=dbm.CompensationType.HOLIDAY_PAY,
                    units=Decimal("1.00"),
                    status=dbm.LedgerStatus.EARNED,
                )
            )

    def _get_standard_cycle(self, cycle_type: dbm.CycleType) -> dbm.RotationCycle | None:
        return self.db.scalar(
            select(dbm.RotationCycle)
            .options(selectinload(dbm.RotationCycle.queue_entries))
            .where(
                dbm.RotationCycle.cycle_type == cycle_type,
                dbm.RotationCycle.special_holiday_id.is_(None),
            )
        )

    def _get_assignment(self, assignment_id: int) -> dbm.ShiftAssignment:
        sa = self.db.get(dbm.ShiftAssignment, assignment_id)
        if sa is None:
            raise NotFoundError(f"ShiftAssignment {assignment_id} not found.")
        return sa

    def _get_active_staff(self, staff_id: int) -> dbm.Staff:
        staff = self.db.get(dbm.Staff, staff_id)
        if staff is None or not staff.is_active:
            raise NotFoundError(f"Active staff member {staff_id} not found.")
        return staff