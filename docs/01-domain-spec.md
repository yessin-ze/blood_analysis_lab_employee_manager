# 01 — Domain Specification: Clinical Lab Shift Scheduler

## 1. Problem Overview
A blood-analysis laboratory requires 24/7 staffing across Morning, Noon, and Night shifts
using two pools: **Morning Staff** (baseline: 12) and **Dedicated Night Staff** (baseline: 3).
Staff counts must be dynamic (add/archive personnel without breaking historical records).

### Structural Staffing Reality
Because night shifts require 2 staff/night under a 1-night-on / 1-night-off rule, 3 dedicated
night staff supply at most 1.5 person-nights/night. This creates a steady-state deficit of
1 night slot every 2 nights, filled continuously by rotating morning staff. Night-staff
vacations expand this deficit into 2 or 3 concurrent replacement lanes.

## 2. Shift Structure & Independent Rotation Cycles
| Duty | Coverage | Schedule Window | Rotation Rule | Compensation |
| :--- | :--- | :--- | :--- | :--- |
| Weekday Morning | Remaining pool | Mon–Sat | Default (excludes active Noon, Night-turn, Leave) | Standard |
| Weekday Noon | 2 staff | Mon–Sat | Weekly rotation of staff-chosen couples (Noon only) | Standard |
| Night | 2 staff | Daily (Mon–Sun) | Dedicated staff (1-on/1-off) + Morning Night Cycle | Morning staff earn 1 RH day on Sat/Sun night |
| Sunday Morning | 2 staff | Sunday | Independent Sunday Morning cycle | Standard |
| Sunday Noon | 2 staff | Sunday | Independent Sunday Noon cycle | Standard |
| Normal Holidays | Per shift | Holiday dates | Shared Normal Holiday cycle | Monetary (logged for admin) |
| Special Holidays | Per shift | Named holidays | Individual cycle per holiday | Monetary (logged for admin) |

## 3. Core Business Rules
- **Night Turn Block:** Summoned morning staff work `N` alternating nights (customizable;
  default and cap = `3`) and are excused from morning shifts across the full turn stretch.
- **Noon Isolation:** Active Mon–Sat Noon staff are deferred from night replacements until
  their noon week ends, but remain eligible for Sunday Morning/Noon cycles.
- **Deferred Priority:** Any employee skipped for night duty (noon shift or absence) holds
  front-of-line priority for the next available night lane upon return.
- **Substitutions & Permutations:** When Employee B substitutes for Employee A, A's cycle
  obligation is cleared; B receives the RH day or holiday pay and retains their existing
  queue position without extra-shift tracking.

## 4. Weighted Constraint Hierarchy
- **Tier 0 (Hard Coverage):** Maintain 2 noon, 2 night, and required Sunday/holiday slots;
  respect approved absences.
- **Tier 1 (Fatigue & Safety):** Enforce 1-on/1-off night recovery; avoid consecutive nights
  or exceeding max nights per turn (`3`).
- **Tier 2 (Cycle Fairness):** Respect deferred-first queue order; isolate active noon staff
  from night pulls; finish active turns before rotating.
- **Tier 3 (Incompatibilities):** Avoid scheduling incompatible teammates on the same shift.
- **Tier 4 (Preferences):** Keep preferred noon/night pairs together and keep turn nights compact.