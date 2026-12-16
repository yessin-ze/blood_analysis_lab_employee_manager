# 04 — Backend API & Service Architecture (FastAPI + SQLAlchemy 2.0)

## 1. Layered Architecture Overview
The backend (`backend/app/`) bridges the PostgreSQL persistence layer with the pure-Python
OR-Tools CP-SAT engine (`app/solver/`) using a strict layered design:

1. **Configuration & Session (`app/core/config.py`, `app/db/session.py`)**
   - Loads environment settings from `.env` via `pydantic-settings` and normalizes
     `postgresql://` URLs to `postgresql+psycopg://` (psycopg v3).
   - Configures SQLAlchemy 2.0 `Engine` (`pool_pre_ping=True`) and per-request `get_db()`
     session injection.
2. **ORM Layer (`app/models/domain.py`)**
   - Maps all 14 PostgreSQL tables and 13 custom enums (`create_type=False`) using
     SQLAlchemy 2.0 `Mapped[...]` annotations.
   - Alembic SQL migrations (`backend/sql/001_schema.sql`) remain the sole source of truth
     for DDL, partial unique indexes, and `CHECK` constraints.
3. **Service Layer (`app/services/`)**
   - `SchedulerService`: Hydrates live DB state into immutable `SolverInput` snapshots,
     persists `DRAFT` runs, repairs published schedules (`resolve_run`), and commits
     atomic publish transitions (`publish_run`).
   - `SwapService`: Executes validated `SUBSTITUTION` and `PERMUTATION` workflows, locks
     swapped assignments against re-solves, and synchronizes post-publish queue ranks
     and `compensation_ledger` rows.
   - `exceptions.py`: Raises transport-agnostic domain exceptions (`NotFoundError`,
     `ConflictError`, `ValidationError`) mapped to HTTP status codes in `app/main.py`.
4. **HTTP & DTO Layer (`app/schemas/api.py`, `app/api/v1/`)**
   - Pydantic v2 request/response schemas enforce range, distinct-member, and holiday
     reference invariants before hitting the database.
   - Mounted under `/api/v1` with CORS configured for the Angular frontend
     (`http://localhost:4200`).

---

## 2. Module Layout

```text
backend/
├── pyproject.toml
└── app/
    ├── main.py                      # FastAPI app, CORS, /health, global exception handlers
    ├── core/config.py               # Settings & DATABASE_URL normalization
    ├── db/session.py                # SQLAlchemy 2.0 Engine, Base, SessionLocal, get_db()
    ├── models/domain.py             # 14 ORM models + 13 PostgreSQL enum mappings
    ├── schemas/api.py               # Pydantic v2 DTOs & validators
    ├── services/
    │   ├── exceptions.py            # NotFoundError, ConflictError, ValidationError
    │   ├── scheduler_service.py     # generate_draft, resolve_run, publish_run
    │   └── swap_service.py          # record_substitution, record_permutation
    ├── solver/                      # Pure-Python CP-SAT engine (Step 3)
    └── api/v1/
        ├── router.py                # Aggregates all v1 routers
        ├── staff.py                 # Staff, Noon Couples, Interpersonal Relations
        ├── absences.py              # Absences, Special Holidays, Calendar Overrides
        ├── schedules.py             # Settings, Generate, Resolve, Publish
        ├── swaps.py                 # Substitutions & Permutations
        └── compensation.py          # Ledger queries, Balances, Settle, CSV export