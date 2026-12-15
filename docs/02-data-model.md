# 02 — Data Model & Persistence Specification

## 1. Core Design Invariants
- **Dynamic Staff Pool:** Staff are never hard-deleted; setting `is_active = FALSE`
  deactivates their queue entries while preserving historical shifts and RH/pay records.
- **Deferred-First Queues:** Every rotation cycle orders eligible entries by:
  1. `status = 'DEFERRED'` ordered by `deferred_since ASC`
  2. `status = 'READY'` ordered by `rank_order ASC`
- **Atomic Substitutions:** When Employee B substitutes for Employee A, a single database
  transaction updates `shift_assignments`, records `shift_swaps`, advances/clears A's cycle
  obligation, credits B in `compensation_ledger` (if Sat/Sun night or holiday), and leaves
  B's queue `rank_order` unchanged.
- **Noon vs. Sunday Isolation:** Mon–Sat Noon couples are deferred from Night Replacement
  lanes but remain eligible for Sunday Morning and Sunday Noon cycles.

## 2. PostgreSQL Schema (`schema.sql`)

```sql
-- ==========================================
-- 1. ENUM TYPES
-- ==========================================
CREATE TYPE staff_role AS ENUM ('MORNING', 'NIGHT');
CREATE TYPE relation_type AS ENUM ('PREFERRED_NIGHT_PAIR', 'INCOMPATIBLE');
CREATE TYPE absence_type AS ENUM ('VACATION', 'SICK', 'RH_TAKEN', 'OTHER');
CREATE TYPE day_type AS ENUM ('WEEKDAY', 'SUNDAY', 'NORMAL_HOLIDAY', 'SPECIAL_HOLIDAY');
CREATE TYPE shift_type AS ENUM ('MORNING', 'NOON', 'NIGHT');
CREATE TYPE cycle_type AS ENUM (
    'NOON',
    'NIGHT_REPLACEMENT',
    'SUNDAY_MORNING',
    'SUNDAY_NOON',
    'NORMAL_HOLIDAY',
    'SPECIAL_HOLIDAY'
);
CREATE TYPE queue_status AS ENUM ('READY', 'DEFERRED', 'ACTIVE');
CREATE TYPE turn_status AS ENUM ('ACTIVE', 'COMPLETED', 'INTERRUPTED');
CREATE TYPE assignment_origin AS ENUM ('DEDICATED', 'AUTO_CYCLE', 'SUBSTITUTION', 'PERMUTATION', 'MANUAL');
CREATE TYPE swap_type AS ENUM ('SUBSTITUTION', 'PERMUTATION');
CREATE TYPE schedule_run_status AS ENUM ('DRAFT', 'PUBLISHED', 'ARCHIVED');
CREATE TYPE compensation_type AS ENUM ('RH_DAY', 'HOLIDAY_PAY');
CREATE TYPE ledger_status AS ENUM ('EARNED', 'SETTLED');

-- ==========================================
-- 2. STAFF, COUPLES, RELATIONS & ABSENCES
-- ==========================================
CREATE TABLE staff (
    id              BIGSERIAL PRIMARY KEY,
    full_name       VARCHAR(120) NOT NULL,
    role            staff_role NOT NULL,
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    joined_at       DATE NOT NULL DEFAULT CURRENT_DATE,
    left_at         DATE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_staff_dates CHECK (left_at IS NULL OR left_at >= joined_at)
);

-- Staff-chosen Mon–Sat Noon couples (member_b_id nullable to handle odd headcounts gracefully)
CREATE TABLE noon_couples (
    id              BIGSERIAL PRIMARY KEY,
    member_a_id     BIGINT NOT NULL REFERENCES staff(id),
    member_b_id     BIGINT REFERENCES staff(id),
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_distinct_couple CHECK (member_b_id IS NULL OR member_a_id <> member_b_id)
);

-- Symmetric interpersonal rules (preferred night pairs & hard incompatibilities)
CREATE TABLE staff_relations (
    id              BIGSERIAL PRIMARY KEY,
    staff_a_id      BIGINT NOT NULL REFERENCES staff(id),
    staff_b_id      BIGINT NOT NULL REFERENCES staff(id),
    relation_type   relation_type NOT NULL,
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_canonical_pair CHECK (staff_a_id < staff_b_id),
    CONSTRAINT uq_staff_relation UNIQUE (staff_a_id, staff_b_id, relation_type)
);

CREATE TABLE absences (
    id              BIGSERIAL PRIMARY KEY,
    staff_id        BIGINT NOT NULL REFERENCES staff(id),
    start_date      DATE NOT NULL,
    end_date        DATE NOT NULL,
    absence_type    absence_type NOT NULL,
    notes           TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_absence_range CHECK (end_date >= start_date)
);
CREATE INDEX idx_absences_staff_dates ON absences (staff_id, start_date, end_date);

-- ==========================================
-- 3. CALENDAR & HOLIDAYS
-- ==========================================
CREATE TABLE special_holidays (
    id              BIGSERIAL PRIMARY KEY,
    code            VARCHAR(50) NOT NULL UNIQUE,
    name            VARCHAR(120) NOT NULL
);

CREATE TABLE calendar_days (
    calendar_date       DATE PRIMARY KEY,
    day_type            day_type NOT NULL,
    special_holiday_id  BIGINT REFERENCES special_holidays(id),
    notes               VARCHAR(200),
    CONSTRAINT chk_special_holiday_ref CHECK (
        (day_type = 'SPECIAL_HOLIDAY' AND special_holiday_id IS NOT NULL) OR
        (day_type <> 'SPECIAL_HOLIDAY' AND special_holiday_id IS NULL)
    )
);

-- ==========================================
-- 4. PERSISTENT ROTATION QUEUES
-- ==========================================
CREATE TABLE rotation_cycles (
    id                  BIGSERIAL PRIMARY KEY,
    cycle_type          cycle_type NOT NULL,
    special_holiday_id  BIGINT REFERENCES special_holidays(id),
    name                VARCHAR(120) NOT NULL,
    CONSTRAINT chk_cycle_special_holiday CHECK (
        (cycle_type = 'SPECIAL_HOLIDAY' AND special_holiday_id IS NOT NULL) OR
        (cycle_type <> 'SPECIAL_HOLIDAY' AND special_holiday_id IS NULL)
    )
);

-- Enforce one global cycle per standard type, and one per special holiday
CREATE UNIQUE INDEX uq_standard_cycle
    ON rotation_cycles (cycle_type)
    WHERE special_holiday_id IS NULL;

CREATE UNIQUE INDEX uq_special_holiday_cycle
    ON rotation_cycles (special_holiday_id)
    WHERE special_holiday_id IS NOT NULL;

CREATE TABLE cycle_queue_entries (
    id              BIGSERIAL PRIMARY KEY,
    cycle_id        BIGINT NOT NULL REFERENCES rotation_cycles(id),
    staff_id        BIGINT REFERENCES staff(id),
    noon_couple_id  BIGINT REFERENCES noon_couples(id),
    rank_order      BIGINT NOT NULL,
    status          queue_status NOT NULL DEFAULT 'READY',
    deferred_since  TIMESTAMPTZ,
    last_served_at  DATE,
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    CONSTRAINT chk_exactly_one_entity CHECK (
        ((staff_id IS NOT NULL)::INT + (noon_couple_id IS NOT NULL)::INT) = 1
    ),
    CONSTRAINT chk_deferred_timestamp CHECK (
        (status = 'DEFERRED' AND deferred_since IS NOT NULL) OR
        (status <> 'DEFERRED')
    )
);

CREATE UNIQUE INDEX uq_cycle_staff ON cycle_queue_entries (cycle_id, staff_id) WHERE staff_id IS NOT NULL;
CREATE UNIQUE INDEX uq_cycle_couple ON cycle_queue_entries (cycle_id, noon_couple_id) WHERE noon_couple_id IS NOT NULL;
CREATE INDEX idx_cycle_priority ON cycle_queue_entries (cycle_id, is_active, status, deferred_since, rank_order);

-- ==========================================
-- 5. SCHEDULING, NIGHT TURNS & SWAPS
-- ==========================================
CREATE TABLE schedule_runs (
    id                  BIGSERIAL PRIMARY KEY,
    start_date          DATE NOT NULL,
    end_date            DATE NOT NULL,
    status              schedule_run_status NOT NULL DEFAULT 'DRAFT',
    solver_status       VARCHAR(40),
    objective_score     BIGINT,
    relaxed_rules_json  JSONB NOT NULL DEFAULT '[]'::JSONB,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_schedule_range CHECK (end_date >= start_date)
);

CREATE TABLE night_turn_blocks (
    id                      BIGSERIAL PRIMARY KEY,
    staff_id                BIGINT NOT NULL REFERENCES staff(id),
    target_nights           SMALLINT NOT NULL DEFAULT 3 CHECK (target_nights > 0),
    completed_nights        SMALLINT NOT NULL DEFAULT 0 CHECK (completed_nights >= 0),
    start_date              DATE NOT NULL,
    morning_excuse_until    DATE NOT NULL,
    status                  turn_status NOT NULL DEFAULT 'ACTIVE',
    CONSTRAINT chk_turn_excuse_date CHECK (morning_excuse_until >= start_date)
);
CREATE INDEX idx_night_turns_staff_status ON night_turn_blocks (staff_id, status);

CREATE TABLE shift_assignments (
    id                  BIGSERIAL PRIMARY KEY,
    schedule_run_id     BIGINT NOT NULL REFERENCES schedule_runs(id),
    shift_date          DATE NOT NULL,
    shift_type          shift_type NOT NULL,
    staff_id            BIGINT NOT NULL REFERENCES staff(id),
    night_turn_block_id BIGINT REFERENCES night_turn_blocks(id),
    origin              assignment_origin NOT NULL,
    is_locked           BOOLEAN NOT NULL DEFAULT FALSE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_staff_shift_slot UNIQUE (schedule_run_id, shift_date, shift_type, staff_id)
);
CREATE INDEX idx_assignments_date_shift ON shift_assignments (shift_date, shift_type);
CREATE INDEX idx_assignments_staff_date ON shift_assignments (staff_id, shift_date);

CREATE TABLE shift_swaps (
    id                      BIGSERIAL PRIMARY KEY,
    swap_type               swap_type NOT NULL,
    original_assignment_id  BIGINT NOT NULL REFERENCES shift_assignments(id),
    from_staff_id           BIGINT NOT NULL REFERENCES staff(id),
    to_staff_id             BIGINT NOT NULL REFERENCES staff(id),
    paired_assignment_id    BIGINT REFERENCES shift_assignments(id),
    reason                  TEXT,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_swap_distinct_staff CHECK (from_staff_id <> to_staff_id),
    CONSTRAINT chk_permutation_pair CHECK (
        (swap_type = 'PERMUTATION' AND paired_assignment_id IS NOT NULL) OR
        (swap_type = 'SUBSTITUTION' AND paired_assignment_id IS NULL)
    )
);

-- ==========================================
-- 6. COMPENSATION LEDGER & SETTINGS
-- ==========================================
CREATE TABLE compensation_ledger (
    id                  BIGSERIAL PRIMARY KEY,
    staff_id            BIGINT NOT NULL REFERENCES staff(id),
    shift_assignment_id BIGINT NOT NULL REFERENCES shift_assignments(id),
    shift_date          DATE NOT NULL,
    compensation_type   compensation_type NOT NULL,
    units               NUMERIC(4, 2) NOT NULL DEFAULT 1.00,
    status              ledger_status NOT NULL DEFAULT 'EARNED',
    settled_at          TIMESTAMPTZ,
    notes               TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_assignment_comp UNIQUE (shift_assignment_id, compensation_type)
);

CREATE TABLE lab_settings (
    id                          SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    night_turn_target_nights    SMALLINT NOT NULL DEFAULT 3 CHECK (night_turn_target_nights > 0),
    night_turn_max_nights       SMALLINT NOT NULL DEFAULT 3 CHECK (night_turn_max_nights >= night_turn_target_nights),
    noon_slots_required         SMALLINT NOT NULL DEFAULT 2 CHECK (noon_slots_required > 0),
    night_slots_required        SMALLINT NOT NULL DEFAULT 2 CHECK (night_slots_required > 0),
    sunday_morning_slots        SMALLINT NOT NULL DEFAULT 2 CHECK (sunday_morning_slots > 0),
    sunday_noon_slots           SMALLINT NOT NULL DEFAULT 2 CHECK (sunday_noon_slots > 0),
    tier_weights                JSONB NOT NULL DEFAULT '{
        "tier1_consecutive_night": 100000,
        "tier1_exceed_max_nights": 80000,
        "tier2_noon_night_overlap": 10000,
        "tier2_queue_order_deviation": 500,
        "tier3_incompatible_pair": 5000,
        "tier4_split_preferred_pair": 100,
        "tier4_non_compact_turn": 50
    }'::JSONB,
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);