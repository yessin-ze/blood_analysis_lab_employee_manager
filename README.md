# Blood Analysis Lab Employee Manager

An automated staff scheduling, rotation-queue, and compensation management application built for medical blood analysis laboratories. It pairs a **hybrid OR-Tools CP-SAT + circular FIFO queue engine** (Python / FastAPI / PostgreSQL) with an interactive **horizontal shift matrix UI** (Angular standalone components + signals).

---

## Core Capabilities

### Hybrid Scheduling Engine (`backend/app/solver/engine.py`)
- **CP-SAT + Deterministic Circular Queues:** Combines constraint optimization with ordered boolean **Circular Queue Lap** variables so every eligible staff member and Noon couple rotates fairly without starvation or repeat stacking.
- **3-Stage Solver Cascade:**
  1. **Stage 1a** — Strict fairness and standard night-turn targets.
  2. **Stage 1b** — Flexible windows and extended turns (e.g., overlapping vacations).
  3. **Stage 2** — Emergency soft fallback still protected by circular queue laps and `>= 5`-day night-turn rest cliques.
- **Constraint Hierarchy:** Enforces hard labor/role rules alongside strict penalty ordering (`Within-Lap Rank Spread < Cross-Duty Heavy Load < Incompatible Pair < Deferred Priority < Circular Queue Lap`).
- **Month-to-Month Continuity:** Persists published rotation queues, rolling 45-day duty history, and active/interrupted night-turn carry-over blocks across month boundaries.
- **Mid-Month Repair (`resolve`):** Locks past or manually swapped shifts and re-solves cleanly from any target date forward when absences, holidays, or staffing changes occur.

### Interactive Schedule Board (`frontend/`)
- **Horizontal Shift Matrix:** Displays `MORNING`, `NOON`, `NIGHT`, derived `POST-NIGHT REST`, and `ABSENT` rows across calendar dates with color-coded role chips, `LOCK` / `SUB` / `PERM` / `T<id>` tags, and Sunday/holiday column shading.
- **Shift Swaps Drawer:** 1-way **Substitutions** (role-validated) and 2-click **1-for-1 Permutations** that lock updated shifts.
- **Management Slide-Over Drawers:**
  - **Personnel & Noon Couples:** Add/deactivate staff, create or dissolve Mon–Sat Noon (`AM`) couples, and manage **Incompatible** (including cross-role) and **Preferred Night** pairs.
  - **Vacations & Absences:** Record `VACATION`, `SICK`, `RH_TAKEN`, or `OTHER` leave with **1-click Save & Update Table** mid-month repair.
  - **RH & Holiday Pay Ledger:** View per-staff open RH balances, filter ledger entries, settle earned days with notes, and **Export CSV**.
  - **Holidays & Calendar Days:** Mark normal/special holidays or reset overrides with automatic matrix highlighting and 1-click re-solve.
- **Fairness & Shift-Count Summary:** Live draft/published summary footer showing Morning-staff Night/Noon/Sunday spreads, per-employee shift and RH previews, and row-click matrix highlighting.

---

## Tech Stack

| Layer | Technologies |
| --- | --- |
| **Backend** | Python (`.venv`), FastAPI, SQLAlchemy, PostgreSQL, Google OR-Tools (CP-SAT), Pytest |
| **Frontend** | Angular (standalone components, Signals, `@if`/`@for` control flow, `HttpClient`) |

---

## Repository Structure

```text
blood_analysis_lab_employee_manager/
├── backend/
│   ├── app/
│   │   ├── api/v1/          # FastAPI routers (staff, absences, calendar, schedules, swaps, compensation)
│   │   ├── db/              # SQLAlchemy engine & session management
│   │   ├── models/          # ORM domain models
│   │   ├── services/        # SchedulerService (DB hydration, publish handoff, ledger commits)
│   │   └── solver/          # Hybrid CP-SAT + circular queue engine
│   ├── scripts/
│   │   └── seed_demo_lab.py # Demo/real lab roster, couples, relations & vacation seeder
│   └── tests/               # Solver & service regression tests
├── frontend/
│   └── src/app/
│       ├── core/models/     # TypeScript DTOs & enums (api.models.ts)
│       ├── core/services/   # LabApiService REST client
│       └── features/schedule/ # ScheduleBoardComponent (matrix, drawers, fairness footer)
└── docs/                    # Architecture, solver (03), and UI documentation (05-UI.md)
```

---

## Lab Roster Model (Seeded Example)

Running `backend/scripts/seed_demo_lab.py --reset` seeds a realistic 15-person laboratory baseline:
- **Dedicated Night Staff (3):** Amani, Awatif, Wiheb
- **Morning Staff (12):** Olfa, Wided, Fouzia, Sabra, Noura, Besma, Ikram, Meriem, Monia, Sonia, Nesrin, Maysa
- **Mon–Sat Noon (`AM`) Couples (6):** Olfa–Wided, Fouzia–Sabra, Noura–Besma, Ikram–Meriem, Monia–Sonia, Nesrin–Maysa
- **Interpersonal Constraints:** Incompatible pairs (Morning–Morning and Morning–Night) plus Preferred Night pair (`Amani + Awatif`)
- **Compensation Rules:** Morning staff working Saturday/Sunday `NIGHT` earn `RH_DAY` credits; shifts on `NORMAL_HOLIDAY` / `SPECIAL_HOLIDAY` dates record `HOLIDAY_PAY`.

---

## Local Setup & Running

### 1. Backend (FastAPI + PostgreSQL)

Ensure PostgreSQL is running and configured for the backend environment, then seed the database and start the API server:

```fish
cd backend

# Optional: clean re-seed with the 15-person lab roster & initial queues
.venv/bin/python scripts/seed_demo_lab.py --reset

# Run the backend test suite
.venv/bin/pytest -q

# Start FastAPI dev server
.venv/bin/uvicorn app.main:app --reload
```

### 2. Frontend (Angular)

```fish
cd frontend
npm install
npm start      # Dev server (proxies /api/v1 to FastAPI)
npm run build  # Production build & type check
```

---

## API Endpoints Overview

All REST endpoints are served under `/api/v1` (plus `/health`):

- **Staff, Couples & Relations:** `GET/POST /staff`, `PATCH /staff/{id}`, `GET/POST /staff/couples`, `DELETE /staff/couples/{id}`, `GET/POST /staff/relations`, `DELETE /staff/relations/{id}`
- **Absences & Calendar:** `GET/POST /absences`, `DELETE /absences/{id}`, `GET /calendar/special-holidays`, `GET/PUT /calendar/days`
- **Schedules & Settings:** `GET /schedules/settings`, `GET /schedules`, `GET /schedules/{id}`, `POST /schedules/generate`, `POST /schedules/{id}/resolve`, `POST /schedules/{id}/publish`
- **Swaps:** `GET /swaps`, `POST /swaps/substitution`, `POST /swaps/permutation`
- **Compensation:** `GET /compensation`, `GET /compensation/balances`, `POST /compensation/{id}/settle`, `GET /compensation/export.csv`

---

## Documentation

- **Solver Architecture:** See `docs/` (`03-*`) for the hybrid circular-queue + CP-SAT formulation, penalty tiers, and turn-block patterns.
- **Frontend UI Guide:** See [`docs/05-UI.md`](docs/05-UI.md) for the horizontal shift matrix layout, signal state model, slide-over workflows, and manual smoke-test checklist.