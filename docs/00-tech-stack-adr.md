# 00 — Architecture & Tech Stack Decision Record

## Architecture Overview
- **Frontend:** Angular 22 (TypeScript, Standalone Components, Signal Forms) consuming a
  typed OpenAPI client generated from the backend.
- **Backend API:** FastAPI (Python 3.13/3.14) handling schedule generation, swap validation,
  absence intake, and admin compensation exports.
- **Scheduling Engine:** Google OR-Tools CP-SAT solver isolated as a pure Python domain module
  (`app/solver/`) with zero database coupling for fast unit testing.
- **Persistence:** PostgreSQL 19 managed via SQLAlchemy 2.0 and Alembic migrations.

## Key Engineering Decisions
1. **Constraint Solver over Greedy Loops:** Night-staff vacations create cascading conflicts
   across rest rules, noon isolation, and incompatibilities. CP-SAT models tiered penalty
   weights declaratively and finds optimal degradation paths automatically.
2. **Database-Enforced Integrity:** Shift uniqueness, symmetric staff relationships, and
   atomic swap/ledger updates are enforced in PostgreSQL constraints and transactions rather
   than relying solely on application checks.
3. **Decoupled Solver Domain:** Passing immutable snapshots into the solver keeps tests fast,
   deterministic, and easy to benchmark under stress scenarios.