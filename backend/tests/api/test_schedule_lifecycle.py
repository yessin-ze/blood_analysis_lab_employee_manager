from __future__ import annotations

import csv
import io
from collections import defaultdict
from collections.abc import Generator
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.db.session import engine, get_db
from app.main import app
from app.models import domain as dbm

API = "/api/v1"


# =============================================================================
# TRANSACTIONAL POSTGRESQL FIXTURES
# =============================================================================


def _reset_dynamic_tables(db: Session) -> None:
    """Clears mutable domain tables inside the test transaction without touching base seed."""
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


def _ensure_base_seed(db: Session) -> None:
    """Ensures singleton LabSettings and standard RotationCycles exist."""
    if db.get(dbm.LabSettings, 1) is None:
        db.add(
            dbm.LabSettings(
                id=1,
                night_turn_target_nights=3,
                night_turn_max_nights=3,
                noon_slots_required=2,
                night_slots_required=2,
                sunday_morning_slots=2,
                sunday_noon_slots=2,
                tier_weights={
                    "tier0_coverage_gap": 10_000_000,
                    "tier1_consecutive_night": 100_000,
                    "tier1_exceed_max_nights": 80_000,
                    "tier1_noon_night_overlap": 40_000,
                    "tier2_incomplete_turn": 10_000,
                    "tier3_incompatible_pair": 5_000,
                    "tier2_queue_order_deviation": 500,
                    "tier4_split_preferred_pair": 100,
                    "tier4_non_compact_turn": 50,
                    "resolve_schedule_churn": 20,
                },
            )
        )

    existing_types = set(
        db.scalars(
            select(dbm.RotationCycle.cycle_type).where(
                dbm.RotationCycle.special_holiday_id.is_(None)
            )
        ).all()
    )
    defaults = (
        (dbm.CycleType.NOON, "Mon-Sat Noon Couple Cycle"),
        (dbm.CycleType.NIGHT_REPLACEMENT, "Morning-to-Night Replacement Cycle"),
        (dbm.CycleType.SUNDAY_MORNING, "Sunday Morning Cycle"),
        (dbm.CycleType.SUNDAY_NOON, "Sunday Noon Cycle"),
        (dbm.CycleType.NORMAL_HOLIDAY, "Normal Holidays Cycle"),
    )
    for cyc_type, name in defaults:
        if cyc_type not in existing_types:
            db.add(dbm.RotationCycle(cycle_type=cyc_type, name=name))
    db.flush()


@pytest.fixture()
def db_session() -> Generator[Session, None, None]:
    connection = engine.connect()
    outer_tx = connection.begin()
    session = Session(
        bind=connection,
        join_transaction_mode="create_savepoint",
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    try:
        _ensure_base_seed(session)
        _reset_dynamic_tables(session)
        session.commit()
        yield session
    finally:
        session.close()
        outer_tx.rollback()
        connection.close()


@pytest.fixture()
def client(db_session: Session) -> Generator[TestClient, None, None]:
    def _override_get_db() -> Generator[Session, None, None]:
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _seed_standard_lab_via_api(client: TestClient) -> dict[str, list[int]]:
    """Seeds 12 MORNING staff, 3 NIGHT staff, 6 Noon couples, and 1 Normal Holiday via HTTP."""
    morning_ids: list[int] = []
    for i in range(1, 13):
        resp = client.post(
            f"{API}/staff",
            json={
                "full_name": f"Morning Tech {i:02d}",
                "role": "MORNING",
                "joined_at": "2026-01-01",
            },
        )
        assert resp.status_code == 201, resp.text
        morning_ids.append(resp.json()["id"])

    night_ids: list[int] = []
    for i in range(1, 4):
        resp = client.post(
            f"{API}/staff",
            json={
                "full_name": f"Night Tech {i:02d}",
                "role": "NIGHT",
                "joined_at": "2026-01-01",
            },
        )
        assert resp.status_code == 201, resp.text
        night_ids.append(resp.json()["id"])

    couple_ids: list[int] = []
    for idx in range(0, 12, 2):
        resp = client.post(
            f"{API}/staff/couples",
            json={
                "member_a_id": morning_ids[idx],
                "member_b_id": morning_ids[idx + 1],
            },
        )
        assert resp.status_code == 201, resp.text
        couple_ids.append(resp.json()["id"])

    # Mark Christmas Day (2026-12-25) as a NORMAL_HOLIDAY to verify HOLIDAY_PAY entries
    hol_resp = client.put(
        f"{API}/calendar/days",
        json={
            "calendar_date": "2026-12-25",
            "day_type": "NORMAL_HOLIDAY",
            "special_holiday_id": None,
            "notes": "Christmas Day",
        },
    )
    assert hol_resp.status_code == 200, hol_resp.text

    return {
        "morning_ids": morning_ids,
        "night_ids": night_ids,
        "couple_ids": couple_ids,
    }


# =============================================================================
# INTEGRATION TESTS
# =============================================================================


def test_full_schedule_lifecycle_generate_swap_resolve_publish_export(
    client: TestClient,
    db_session: Session,
) -> None:
    roster = _seed_standard_lab_via_api(client)
    morning_ids = roster["morning_ids"]
    night_ids = roster["night_ids"]

    # -------------------------------------------------------------------------
    # 1. GENERATE 14-DAY DRAFT (Mon 2026-12-14 -> Sun 2026-12-27)
    # -------------------------------------------------------------------------
    gen_resp = client.post(
        f"{API}/schedules/generate",
        json={
            "start_date": "2026-12-14",
            "end_date": "2026-12-27",
            "time_limit_seconds": 10.0,
        },
    )
    assert gen_resp.status_code == 201, gen_resp.text
    draft = gen_resp.json()
    draft_id = draft["id"]

    assert draft["status"] == "DRAFT"
    assert draft["solver_status"] in ("OPTIMAL", "FEASIBLE")
    assert draft["relaxed_rules_json"] == []
    assert len(draft["assignments"]) > 0

    # Verify daily night coverage = 2 across all 14 days
    nights_by_day: dict[str, list[dict]] = defaultdict(list)
    for a in draft["assignments"]:
        if a["shift_type"] == "NIGHT":
            nights_by_day[a["shift_date"]].append(a)
    assert len(nights_by_day) == 14
    assert all(len(slots) == 2 for slots in nights_by_day.values())

    # -------------------------------------------------------------------------
    # 2. RECORD A PRE-PUBLISH SUBSTITUTION ON SUNDAY MORNING (2026-12-20)
    # -------------------------------------------------------------------------
    sunday = "2026-12-20"
    busy_on_sunday = {a["staff_id"] for a in draft["assignments"] if a["shift_date"] == sunday}
    sunday_morning_slots = [
        a
        for a in draft["assignments"]
        if a["shift_date"] == sunday and a["shift_type"] == "MORNING"
    ]
    assert len(sunday_morning_slots) == 2

    target_slot = sunday_morning_slots[0]
    original_holder_id = target_slot["staff_id"]
    substitute_id = next(sid for sid in morning_ids if sid not in busy_on_sunday)

    sub_resp = client.post(
        f"{API}/swaps/substitution",
        json={
            "assignment_id": target_slot["id"],
            "to_staff_id": substitute_id,
            "reason": "Family event coverage",
        },
    )
    assert sub_resp.status_code == 201, sub_resp.text
    swap_data = sub_resp.json()
    assert swap_data["swap_type"] == "SUBSTITUTION"
    assert swap_data["from_staff_id"] == original_holder_id
    assert swap_data["to_staff_id"] == substitute_id

    # Verify the draft assignment is updated and locked
    refreshed_draft = client.get(f"{API}/schedules/{draft_id}").json()
    updated_slot = next(a for a in refreshed_draft["assignments"] if a["id"] == target_slot["id"])
    assert updated_slot["staff_id"] == substitute_id
    assert updated_slot["origin"] == "SUBSTITUTION"
    assert updated_slot["is_locked"] is True

    # -------------------------------------------------------------------------
    # 3. MID-MONTH RE-SOLVE AFTER UNEXPECTED SICK LEAVE (2026-12-22..2026-12-24)
    # -------------------------------------------------------------------------
    # Pick a dedicated night staffer scheduled on 2026-12-22 so repair must reassign them
    sick_night_staff_id = next(
        a["staff_id"]
        for a in refreshed_draft["assignments"]
        if a["shift_date"] == "2026-12-22"
        and a["shift_type"] == "NIGHT"
        and a["staff_id"] in night_ids
    )
    abs_resp = client.post(
        f"{API}/absences",
        json={
            "staff_id": sick_night_staff_id,
            "start_date": "2026-12-22",
            "end_date": "2026-12-24",
            "absence_type": "SICK",
            "notes": "Flu leave",
        },
    )
    assert abs_resp.status_code == 201, abs_resp.text

    resolve_resp = client.post(
        f"{API}/schedules/{draft_id}/resolve",
        json={"from_date": "2026-12-22", "time_limit_seconds": 10.0},
    )
    assert resolve_resp.status_code == 201, resolve_resp.text
    repaired = resolve_resp.json()
    repaired_id = repaired["id"]

    assert repaired_id != draft_id
    assert repaired["status"] == "DRAFT"
    assert repaired["solver_status"] in ("OPTIMAL", "FEASIBLE")

    # Sick staffer must have 0 assignments during 2026-12-22..2026-12-24
    sick_window = {"2026-12-22", "2026-12-23", "2026-12-24"}
    sick_conflicts = [
        a
        for a in repaired["assignments"]
        if a["staff_id"] == sick_night_staff_id and a["shift_date"] in sick_window
    ]
    assert sick_conflicts == []

    # Locked substitution on 2026-12-20 must survive the re-solve intact
    preserved_sub = [
        a
        for a in repaired["assignments"]
        if a["shift_date"] == sunday
        and a["shift_type"] == "MORNING"
        and a["staff_id"] == substitute_id
    ]
    assert len(preserved_sub) == 1
    assert preserved_sub[0]["origin"] == "SUBSTITUTION"
    assert preserved_sub[0]["is_locked"] is True

    # All past shifts (< 2026-12-22) must match the pre-resolve draft and be locked
    before_anchor_draft = {
        (a["shift_date"], a["shift_type"], a["staff_id"])
        for a in refreshed_draft["assignments"]
        if a["shift_date"] < "2026-12-22"
    }
    before_anchor_repaired = {
        (a["shift_date"], a["shift_type"], a["staff_id"])
        for a in repaired["assignments"]
        if a["shift_date"] < "2026-12-22"
    }
    assert before_anchor_repaired == before_anchor_draft
    assert all(
        a["is_locked"] is True
        for a in repaired["assignments"]
        if a["shift_date"] < "2026-12-22"
    )

    # -------------------------------------------------------------------------
    # 4. PUBLISH THE REPAIRED SCHEDULE RUN
    # -------------------------------------------------------------------------
    pub_resp = client.post(f"{API}/schedules/{repaired_id}/publish")
    assert pub_resp.status_code == 200, pub_resp.text
    published = pub_resp.json()
    assert published["status"] == "PUBLISHED"

    # Morning staff working NIGHT shifts should now be linked to persisted NightTurnBlocks
    morning_id_set = set(morning_ids)
    morning_nights = [
        a
        for a in published["assignments"]
        if a["shift_type"] == "NIGHT" and a["staff_id"] in morning_id_set
    ]
    assert len(morning_nights) > 0
    assert all(a["night_turn_block_id"] is not None for a in morning_nights)

    # Verify queue ranks actually rotated in PostgreSQL
    db_session.expire_all()
    noon_ranks = db_session.scalars(
        select(dbm.CycleQueueEntry.rank_order)
        .join(dbm.RotationCycle)
        .where(dbm.RotationCycle.cycle_type == dbm.CycleType.NOON)
    ).all()
    assert max(noon_ranks) > 60  # Initial 6 couples had ranks 10..60

    # -------------------------------------------------------------------------
    # 5. INSPECT COMPENSATION LEDGER, SETTLE ONE ENTRY & EXPORT CSV
    # -------------------------------------------------------------------------
    comp_resp = client.get(f"{API}/compensation")
    assert comp_resp.status_code == 200, comp_resp.text
    comp_entries = comp_resp.json()

    rh_entries = [e for e in comp_entries if e["compensation_type"] == "RH_DAY"]
    hol_entries = [e for e in comp_entries if e["compensation_type"] == "HOLIDAY_PAY"]
    assert len(rh_entries) >= 2  # Two weekends with 3 dedicated night staff require >= 2 RH_DAYs
    assert len(hol_entries) == 6  # 2026-12-25: 2 Morning + 2 Noon + 2 Night

    # Settle the first RH_DAY entry and verify balances reflect it
    entry_to_settle = rh_entries[0]
    settle_resp = client.post(
        f"{API}/compensation/{entry_to_settle['id']}/settle",
        json={"notes": "RH day approved for January"},
    )
    assert settle_resp.status_code == 200, settle_resp.text
    settled = settle_resp.json()
    assert settled["status"] == "SETTLED"
    assert settled["settled_at"] is not None

    balances_resp = client.get(f"{API}/compensation/balances")
    assert balances_resp.status_code == 200, balances_resp.text
    staff_balance = next(
        b for b in balances_resp.json() if b["staff_id"] == entry_to_settle["staff_id"]
    )
    assert Decimal(staff_balance["rh_days_settled"]) >= Decimal("1.00")
    assert Decimal(staff_balance["rh_days_balance"]) == (
        Decimal(staff_balance["rh_days_earned"]) - Decimal(staff_balance["rh_days_settled"])
    )

    # Export CSV report and validate headers, row count, and settled record
    csv_resp = client.get(
        f"{API}/compensation/export.csv",
        params={"start_date": "2026-12-14", "end_date": "2026-12-27"},
    )
    assert csv_resp.status_code == 200
    assert csv_resp.headers["content-type"].startswith("text/csv")
    assert 'filename="compensation_report.csv"' in csv_resp.headers["content-disposition"]

    reader = csv.DictReader(io.StringIO(csv_resp.text))
    assert reader.fieldnames == [
        "entry_id",
        "staff_id",
        "staff_name",
        "shift_date",
        "compensation_type",
        "units",
        "status",
        "settled_at",
        "notes",
    ]
    csv_rows = list(reader)
    assert len(csv_rows) == len(comp_entries)

    exported_settled = next(r for r in csv_rows if int(r["entry_id"]) == entry_to_settle["id"])
    assert exported_settled["status"] == "SETTLED"
    assert exported_settled["units"] == "1.00"
    assert exported_settled["notes"] == "RH day approved for January"


def test_post_publish_substitution_rotates_original_and_transfers_compensation(
    client: TestClient,
    db_session: Session,
) -> None:
    roster = _seed_standard_lab_via_api(client)
    morning_ids = roster["morning_ids"]

    gen_resp = client.post(
        f"{API}/schedules/generate",
        json={"start_date": "2026-12-21", "end_date": "2026-12-27", "time_limit_seconds": 10.0},
    )
    assert gen_resp.status_code == 201
    run_id = gen_resp.json()["id"]

    pub_resp = client.post(f"{API}/schedules/{run_id}/publish")
    assert pub_resp.status_code == 200
    published = pub_resp.json()

    # Pick a Morning assignment on Christmas (2026-12-25 NORMAL_HOLIDAY)
    hol_date = "2026-12-25"
    busy_on_hol = {a["staff_id"] for a in published["assignments"] if a["shift_date"] == hol_date}
    hol_morning = next(
        a
        for a in published["assignments"]
        if a["shift_date"] == hol_date and a["shift_type"] == "MORNING"
    )
    original_id = hol_morning["staff_id"]
    substitute_id = next(sid for sid in morning_ids if sid not in busy_on_hol)

    def _normal_holiday_ranks() -> dict[int, int]:
        db_session.expire_all()
        rows = db_session.execute(
            select(dbm.CycleQueueEntry.staff_id, dbm.CycleQueueEntry.rank_order)
            .join(dbm.RotationCycle)
            .where(dbm.RotationCycle.cycle_type == dbm.CycleType.NORMAL_HOLIDAY)
        ).all()
        return {sid: rank for sid, rank in rows if sid is not None}

    ranks_before = _normal_holiday_ranks()

    swap_resp = client.post(
        f"{API}/swaps/substitution",
        json={
            "assignment_id": hol_morning["id"],
            "to_staff_id": substitute_id,
            "reason": "Post-publish holiday coverage",
        },
    )
    assert swap_resp.status_code == 201, swap_resp.text

    ranks_after = _normal_holiday_ranks()
    # Original holder advances to back of queue; substitute keeps exact previous rank
    assert ranks_after[original_id] > max(ranks_before.values())
    assert ranks_after[substitute_id] == ranks_before[substitute_id]

    # HOLIDAY_PAY credit transfers to the substitute who actually works the shift
    comp_resp = client.get(
        f"{API}/compensation",
        params={"start_date": hol_date, "end_date": hol_date, "compensation_type": "HOLIDAY_PAY"},
    )
    assert comp_resp.status_code == 200
    matching = [e for e in comp_resp.json() if e["shift_assignment_id"] == hol_morning["id"]]
    assert len(matching) == 1
    assert matching[0]["staff_id"] == substitute_id


def test_api_error_contracts_400_404_409(client: TestClient) -> None:
    roster = _seed_standard_lab_via_api(client)
    night_id = roster["night_ids"][0]

    # 404 on unknown schedule run
    assert client.get(f"{API}/schedules/999999").status_code == 404

    # Generate and publish a 7-day run
    gen = client.post(
        f"{API}/schedules/generate",
        json={"start_date": "2026-12-14", "end_date": "2026-12-20", "time_limit_seconds": 10.0},
    )
    assert gen.status_code == 201
    run = gen.json()

    # 400 when attempting to substitute dedicated NIGHT staff onto a MORNING shift
    morning_slot = next(a for a in run["assignments"] if a["shift_type"] == "MORNING")
    bad_swap = client.post(
        f"{API}/swaps/substitution",
        json={"assignment_id": morning_slot["id"], "to_staff_id": night_id},
    )
    assert bad_swap.status_code == 400

    # Publish once -> 200, publishing again -> 409 Conflict
    assert client.post(f"{API}/schedules/{run['id']}/publish").status_code == 200
    assert client.post(f"{API}/schedules/{run['id']}/publish").status_code == 409