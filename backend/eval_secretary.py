from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

from app.solver.engine import LabScheduleSolver
from app.solver.schemas import (
    CycleType,
    NoonCouple,
    QueueEntry,
    QueueStatus,
    ShiftType,
    SolverInput,
    StaffMember,
    StaffRole,
)

STAFF = (
    # Morning (1..12)
    StaffMember(1, "Olfa", StaffRole.MORNING),
    StaffMember(2, "Wided", StaffRole.MORNING),
    StaffMember(3, "Fouzia", StaffRole.MORNING),
    StaffMember(4, "Sabra", StaffRole.MORNING),
    StaffMember(5, "Noura", StaffRole.MORNING),
    StaffMember(6, "Besma", StaffRole.MORNING),
    StaffMember(7, "Ikram", StaffRole.MORNING),
    StaffMember(8, "Meriem", StaffRole.MORNING),
    StaffMember(9, "Monia", StaffRole.MORNING),
    StaffMember(10, "Sonia", StaffRole.MORNING),
    StaffMember(11, "Nesrin", StaffRole.MORNING),
    StaffMember(12, "Maysa", StaffRole.MORNING),
    # Dedicated Night (13..15)
    StaffMember(13, "Amani", StaffRole.NIGHT),
    StaffMember(14, "Awatif", StaffRole.NIGHT),
    StaffMember(15, "Wiheb", StaffRole.NIGHT),
)

COUPLES = (
    NoonCouple(1, 1, 2),    # Olfa - Wided
    NoonCouple(2, 3, 4),    # Fouzia - Sabra
    NoonCouple(3, 5, 6),    # Noura - Besma
    NoonCouple(4, 7, 8),    # Ikram - Meriem
    NoonCouple(5, 9, 10),   # Monia - Sonia
    NoonCouple(6, 11, 12),  # Nesrin - Maysa
)

INCOMPATIBLE = (
    (1, 10),   # Olfa - Sonia
    (2, 10),   # Wided - Sonia
    (2, 3),    # Wided - Fouzia
    (4, 15),   # Sabra - Wiheb
)

# Edit these orders to match the secretary's real queue from picture #4
NIGHT_QUEUE_IDS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]
NOON_QUEUE_IDS = [1, 2, 3, 4, 5, 6]
SUNDAY_M_QUEUE_IDS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]
SUNDAY_N_QUEUE_IDS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]

# Optional vacations: (staff_id, date(YYYY, M, D))
ABSENCES: frozenset[tuple[int, date]] = frozenset()


def _q(ids: list[int]) -> tuple[QueueEntry, ...]:
    return tuple(
        QueueEntry(entity_id=eid, rank_order=(idx + 1) * 10, status=QueueStatus.READY)
        for idx, eid in enumerate(ids)
    )


def main() -> None:
    start = date(2027, 1, 1)
    end = date(2027, 1, 31)

    solver_input = SolverInput(
        start_date=start,
        end_date=end,
        staff=STAFF,
        noon_couples=COUPLES,
        incompatible_pairs=INCOMPATIBLE,
        absences=ABSENCES,
        queues={
            CycleType.NOON: _q(NOON_QUEUE_IDS),
            CycleType.NIGHT_REPLACEMENT: _q(NIGHT_QUEUE_IDS),
            CycleType.SUNDAY_MORNING: _q(SUNDAY_M_QUEUE_IDS),
            CycleType.SUNDAY_NOON: _q(SUNDAY_N_QUEUE_IDS),
            CycleType.NORMAL_HOLIDAY: _q(NIGHT_QUEUE_IDS),
        },
    )

    out = LabScheduleSolver().solve(solver_input)
    names = {s.id: s.full_name for s in STAFF}
    by_day: dict[tuple[date, ShiftType], list[str]] = defaultdict(list)
    for a in out.assignments:
        by_day[(a.shift_date, a.shift_type)].append(names[a.staff_id])

    print(f"Status: {out.status} | Time: {out.solve_time_ms:.0f} ms | Violations: {len(out.relaxed_rules)}\n")
    print(f"{'Date':<14} | {'Sun Morning':<18} | {'Noon (AM)':<18} | {'Night':<18}")
    print("-" * 76)

    cur = start
    while cur <= end:
        day_lbl = cur.strftime("%a %d/%m")
        sun_m = " - ".join(by_day[(cur, ShiftType.MORNING)]) if cur.weekday() == 6 else ""
        noon = " - ".join(by_day[(cur, ShiftType.NOON)])
        night = " - ".join(by_day[(cur, ShiftType.NIGHT)])
        print(f"{day_lbl:<14} | {sun_m:<18} | {noon:<18} | {night:<18}")
        cur += timedelta(days=1)

    print("\n--- Fairness Summary (Morning Staff) ---")
    noon_w = defaultdict(int)
    couple_map = {c.id: c.member_ids for c in COUPLES}
    for cid in out.weekly_noon_couples.values():
        for mid in couple_map[cid]:
            noon_w[mid] += 1

    night_cnt = defaultdict(int)
    sun_cnt = defaultdict(int)
    for a in out.assignments:
        if a.shift_type == ShiftType.NIGHT:
            night_cnt[a.staff_id] += 1
        if a.shift_date.weekday() == 6 and a.shift_type in (ShiftType.MORNING, ShiftType.NOON):
            sun_cnt[a.staff_id] += 1

    print(f"{'Name':<10} | {'Noon Wks':<8} | {'Nights':<6} | {'Sundays':<7}")
    print("-" * 40)
    for s in STAFF:
        if s.role == StaffRole.MORNING:
            print(f"{s.full_name:<10} | {noon_w[s.id]:<8} | {night_cnt[s.id]:<6} | {sun_cnt[s.id]:<7}")

    if out.relaxed_rules:
        print("\n--- Relaxed Rules ---")
        for v in out.relaxed_rules:
            print(f"[T{v.tier} {v.severity}] {v.message}")


if __name__ == "__main__":
    main()
