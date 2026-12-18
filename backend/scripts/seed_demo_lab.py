from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

# Allow running directly via `.venv/bin/python scripts/seed_demo_lab.py --reset`
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.db.session import SessionLocal
from app.models import domain as dbm

NIGHT_STAFF_NAMES = [
    "Amani",
    "Awatif",
    "Wiheb",
]

MORNING_STAFF_NAMES = [
    "Olfa",
    "Wided",
    "Fouzia",
    "Sabra",
    "Noura",
    "Besma",
    "Ikram",
    "Meriem",
    "Monia",
    "Sonia",
    "Nesrin",
    "Maysa",
]

# Mon-Sat Noon (AM) couples — order here sets the initial NOON queue order
NOON_COUPLE_PAIRS: list[tuple[str, str]] = [
    ("Olfa", "Wided"),
    ("Fouzia", "Sabra"),
    ("Noura", "Besma"),
    ("Ikram", "Meriem"),
    ("Monia", "Sonia"),
    ("Nesrin", "Maysa"),
]

# Incompatible staff pairs (can include Morning-Morning or Morning-Night)
INCOMPATIBLE_PAIRS: list[tuple[str, str]] = [
    ("Olfa", "Sonia"),
    ("Wided", "Sonia"),
    ("Wided", "Fouzia"),

]

PREFERRED_NIGHT_PAIRS: list[tuple[str, str]] = [
    ("Amani", "Awatif"),
]

# (staff_name, start_date, end_date, notes)
VACATIONS: list[tuple[str, date, date, str]] = [
    ("Amani", date(2026, 12, 20), date(2027, 1, 17), "Planned vacation"),
    ("Awatif", date(2026, 12, 12), date(2027, 1, 11), "Planned vacation"),
]

# Initial queue orders (reorder these later to match the secretary's current notebook)
NIGHT_QUEUE_ORDER = list(MORNING_STAFF_NAMES)
SUNDAY_MORNING_QUEUE_ORDER = list(MORNING_STAFF_NAMES)
SUNDAY_NOON_QUEUE_ORDER = list(MORNING_STAFF_NAMES)
HOLIDAY_QUEUE_ORDER = list(MORNING_STAFF_NAMES)


def _reset_dynamic_tables(db: Session) -> None:
    """Clears mutable roster/schedule data while preserving lab_settings and base cycles."""
    for model in (
        dbm.CompensationLedger,
        dbm.ShiftSwap,
        dbm.ShiftAssignment,
        dbm.NightTurnBlock,
        dbm.ScheduleRun,
        dbm.Absence,
        dbm.StaffRelation,
        dbm.CycleQueueEntry,
        dbm.NoonCouple,
        dbm.CalendarDay,
    ):
        db.execute(delete(model))

    db.execute(
        delete(dbm.RotationCycle).where(dbm.RotationCycle.special_holiday_id.is_not(None))
    )
    db.execute(delete(dbm.SpecialHoliday))
    db.execute(delete(dbm.Staff))
    db.flush()


def _ensure_standard_cycles(db: Session) -> dict[dbm.CycleType, dbm.RotationCycle]:
    defaults = (
        (dbm.CycleType.NOON, "Mon-Sat Noon Couple Cycle"),
        (dbm.CycleType.NIGHT_REPLACEMENT, "Morning-to-Night Replacement Cycle"),
        (dbm.CycleType.SUNDAY_MORNING, "Sunday Morning Cycle"),
        (dbm.CycleType.SUNDAY_NOON, "Sunday Noon Cycle"),
        (dbm.CycleType.NORMAL_HOLIDAY, "Normal Holidays Cycle"),
    )
    existing = {
        c.cycle_type: c
        for c in db.scalars(
            select(dbm.RotationCycle).where(dbm.RotationCycle.special_holiday_id.is_(None))
        ).all()
    }
    for cyc_type, name in defaults:
        if cyc_type not in existing:
            cyc = dbm.RotationCycle(cycle_type=cyc_type, name=name)
            db.add(cyc)
            db.flush()
            existing[cyc_type] = cyc
    return existing


def seed_demo_lab(reset: bool = False) -> None:
    with SessionLocal() as db:
        existing_staff_count = db.scalar(select(func.count(dbm.Staff.id))) or 0
        if existing_staff_count > 0 and not reset:
            print(
                f"Database already contains {existing_staff_count} staff members. "
                "Re-run with --reset to wipe and re-seed the lab roster."
            )
            return

        if reset:
            _reset_dynamic_tables(db)
            print("Cleared existing staff, queues, absences, and schedule runs.")

        cycles = _ensure_standard_cycles(db)

        # 1. Seed 12 MORNING + 3 NIGHT staff
        staff_by_name: dict[str, dbm.Staff] = {}

        for full_name in MORNING_STAFF_NAMES:
            member = dbm.Staff(
                full_name=full_name,
                role=dbm.StaffRole.MORNING,
                is_active=True,
                joined_at=date(2026, 1, 1),
            )
            db.add(member)
            staff_by_name[full_name] = member

        for full_name in NIGHT_STAFF_NAMES:
            member = dbm.Staff(
                full_name=full_name,
                role=dbm.StaffRole.NIGHT,
                is_active=True,
                joined_at=date(2026, 1, 1),
            )
            db.add(member)
            staff_by_name[full_name] = member

        db.flush()

        # 2. Pair the 12 MORNING staff into the 6 real Noon (AM) couples
        couples: list[dbm.NoonCouple] = []
        for name_a, name_b in NOON_COUPLE_PAIRS:
            couple = dbm.NoonCouple(
                member_a_id=staff_by_name[name_a].id,
                member_b_id=staff_by_name[name_b].id,
                is_active=True,
            )
            db.add(couple)
            couples.append(couple)

        db.flush()

        # 3. Create recurring Special Holiday (New Year's Day) with its own cycle
        new_year = dbm.SpecialHoliday(code="NEW_YEAR", name="New Year's Day")
        db.add(new_year)
        db.flush()

        ny_cycle = dbm.RotationCycle(
            cycle_type=dbm.CycleType.SPECIAL_HOLIDAY,
            special_holiday_id=new_year.id,
            name="Special Holiday Cycle - New Year's Day",
        )
        db.add(ny_cycle)
        db.flush()

        # 4. Populate persistent rotation queues
        for rank_idx, couple in enumerate(couples, start=1):
            db.add(
                dbm.CycleQueueEntry(
                    cycle_id=cycles[dbm.CycleType.NOON].id,
                    noon_couple_id=couple.id,
                    rank_order=rank_idx * 10,
                    status=dbm.QueueStatus.READY,
                    is_active=True,
                )
            )

        staff_cycle_orders = [
            (cycles[dbm.CycleType.NIGHT_REPLACEMENT], NIGHT_QUEUE_ORDER),
            (cycles[dbm.CycleType.SUNDAY_MORNING], SUNDAY_MORNING_QUEUE_ORDER),
            (cycles[dbm.CycleType.SUNDAY_NOON], SUNDAY_NOON_QUEUE_ORDER),
            (cycles[dbm.CycleType.NORMAL_HOLIDAY], HOLIDAY_QUEUE_ORDER),
            (ny_cycle, HOLIDAY_QUEUE_ORDER),
        ]
        for cyc, ordered_names in staff_cycle_orders:
            for rank_idx, full_name in enumerate(ordered_names, start=1):
                db.add(
                    dbm.CycleQueueEntry(
                        cycle_id=cyc.id,
                        staff_id=staff_by_name[full_name].id,
                        rank_order=rank_idx * 10,
                        status=dbm.QueueStatus.READY,
                        is_active=True,
                    )
                )

        # 5. Incompatible & preferred night pairs (canonical order: staff_a_id < staff_b_id)
        relations: list[dbm.StaffRelation] = []
        for name_a, name_b in INCOMPATIBLE_PAIRS:
            id_a, id_b = sorted((staff_by_name[name_a].id, staff_by_name[name_b].id))
            relations.append(
                dbm.StaffRelation(
                    staff_a_id=id_a,
                    staff_b_id=id_b,
                    relation_type=dbm.RelationType.INCOMPATIBLE,
                    is_active=True,
                )
            )
        for name_a, name_b in PREFERRED_NIGHT_PAIRS:
            id_a, id_b = sorted((staff_by_name[name_a].id, staff_by_name[name_b].id))
            relations.append(
                dbm.StaffRelation(
                    staff_a_id=id_a,
                    staff_b_id=id_b,
                    relation_type=dbm.RelationType.PREFERRED_NIGHT_PAIR,
                    is_active=True,
                )
            )
        db.add_all(relations)

        # 6. Calendar overrides & planned vacations
        db.add(
            dbm.CalendarDay(
                calendar_date=date(2027, 1, 1),
                day_type=dbm.DayType.SPECIAL_HOLIDAY,
                special_holiday_id=new_year.id,
                notes="New Year's Day",
            )
        )
        for staff_name, vac_start, vac_end, notes in VACATIONS:
            db.add(
                dbm.Absence(
                    staff_id=staff_by_name[staff_name].id,
                    start_date=vac_start,
                    end_date=vac_end,
                    absence_type=dbm.AbsenceType.VACATION,
                    notes=notes,
                )
            )

        db.commit()
        print(
            f"Seeded {len(MORNING_STAFF_NAMES)} MORNING staff, {len(NIGHT_STAFF_NAMES)} NIGHT staff, "
            f"{len(couples)} Noon couples, 6 rotation queues, {len(relations)} relations, "
            f"and {len(VACATIONS)} vacation(s)."
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed clinical lab personnel and queues.")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Delete existing staff, queues, absences, and schedules before seeding.",
    )
    args = parser.parse_args()
    seed_demo_lab(reset=args.reset)


if __name__ == "__main__":
    main()
