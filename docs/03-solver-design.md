# 03 — Scheduling Engine Design (OR-Tools CP-SAT)

## 1. Problem Formulation
We formulate lab shift rostering as a **Constraint Programming (CP-SAT)** optimization
problem over a planning horizon `D = [0, 1, ..., H-1]` (typically 28 or 31 days),
prepended with a read-only **lookback window** `L = [-6, ..., -1]` from the previous
published schedule to preserve 1-on/1-off night recovery and carry-over night turns.

### Sets & Inputs
- `S_m`: Active Morning staff pool (baseline: 12)
- `S_n`: Active Dedicated Night staff pool (baseline: 3)
- `S = S_m ∪ S_n`: Full active staff set
- `C`: Active Mon–Sat Noon couples (`noon_couples`)
- `W`: Calendar weeks (Mon–Sat blocks) overlapping horizon `D`
- `A[s, d] ∈ {0, 1}`: 1 if staff `s` has an approved absence on day `d`
- `DayType[d] ∈ {WEEKDAY, SUNDAY, NORMAL_HOLIDAY, SPECIAL_HOLIDAY}`
- `QueueRank[cycle, e]`: Effective priority rank (`0, 1, 2, ...`), where `DEFERRED`
  entries strictly precede `READY` entries (ordered by `deferred_since ASC`, then `rank_order ASC`)
- `Incompat`: Set of pairs `(a, b)` with `relation_type = INCOMPATIBLE`
- `PrefNight`: Set of pairs `(a, b)` with `relation_type = PREFERRED_NIGHT_PAIR`

---

## 2. Core Decision Variables
1. **Shift Assignment:**
   - `x[s, d, k] ∈ {0, 1}` for `s ∈ S`, `d ∈ D`, `k ∈ {MORNING, NOON, NIGHT}`
   - *(Note: Dedicated night staff `s ∈ S_n` have `x[s, d, MORNING] = 0` and `x[s, d, NOON] = 0`.)*
2. **Weekly Noon Couple Activation:**
   - `y_noon[c, w] ∈ {0, 1}` for couple `c ∈ C`, week `w ∈ W`
3. **Morning-Staff Night Turn State:**
   - `in_turn[s, d] ∈ {0, 1}` for `s ∈ S_m`, `d ∈ D`: 1 while staff `s` is inside an
     active night replacement stretch (excused from Morning shifts).
   - `turn_start[s, d] ∈ {0, 1}`: 1 if a new night turn begins on day `d`
     (`in_turn[s, d] = 1` and `in_turn[s, d-1] = 0`).
4. **Emergency Coverage Slack (Tier 0):**
   - `gap[d, k] ∈ {0, ..., req[d, k]}`: Unfilled slots on day `d`, shift `k`.

---

## 3. Hard Constraints (Never Violated Automatically)
1. **Approved Absences:**
 A[s, d] = 1  ==>  x[s, d, MORNING] + x[s, d, NOON] + x[s, d, NIGHT] = 0
2. **At Most One Shift Per Calendar Day:**
 x[s, d, MORNING] + x[s, d, NOON] + x[s, d, NIGHT] <= 1    ∀ s ∈ S, d ∈ D
3. **Locked Shifts (Past Days, Manual Overrides & Swaps):**
 locked[s, d, k] = 1  ==>  x[s, d, k] = 1
4. **Shift Coverage Equations (with Tier 0 Slack):**
- **Night (Daily):** `sum_{s ∈ S} x[s, d, NIGHT] + gap[d, NIGHT] = night_slots_required` (2)
- **Weekday Noon (Mon–Sat):** `sum_{s ∈ S_m} x[s, d, NOON] + gap[d, NOON] = noon_slots_required` (2)
- **Sunday Morning:** `sum_{s ∈ S_m} x[s, d, MORNING] + gap[d, MORNING] = sunday_morning_slots` (2)
- **Sunday Noon:** `sum_{s ∈ S_m} x[s, d, NOON] + gap[d, NOON] = sunday_noon_slots` (2)
- **Holiday Coverage:** Mirrors required shift slots per day type (logged for `HOLIDAY_PAY`).
5. **Morning Excuse During Active Night Turn & Post-Night Recovery:**
- If `in_turn[s, d] = 1` OR `x[s, d-1, NIGHT] = 1`, then `x[s, d, MORNING] = 0`.
- Every night worked by morning staff must occur inside an active turn:
  `x[s, d, NIGHT] <= in_turn[s, d]`.

---

## 4. Tiered Soft Constraints & Objective Function
The solver minimizes the weighted sum `Z = sum(weight_i * violation_i)`. Penalty
magnitudes are separated by orders of magnitude so lower tiers degrade cleanly before
touching higher tiers.

| Tier | Rule & Modeling Expression | Default Weight |
| :--- | :--- | ---: |
| **Tier 0** | **Emergency Coverage Gap:** `gap[d, k]` | `10,000,000` |
| **Tier 1** | **Consecutive Nights (1-on/1-off Violation):** `v_consec[s, d] >= x[s, d, NIGHT] + x[s, d+1, NIGHT] - 1` | `100,000` |
| **Tier 1** | **Exceed Max Nights Per Turn:** excess nights beyond `night_turn_max_nights` (3) in a turn | `80,000` |
| **Tier 1** | **Active Noon Staff Pulled to Night:** `v_noon_night[s, d] >= x_week_noon[s, w] + in_turn[s, d] - 1` | `40,000` |
| **Tier 2** | **Incomplete Night Turn:** short of `night_turn_target_nights` (3) once summoned (unless horizon ends) | `10,000` |
| **Tier 2** | **skipping interepted worker:** the schedule has any morning night-replacement demand (sum(m_used) >= 1), ignoring an INTERRUPTED | `10,000` |
| **Tier 3** | **Incompatible Teammates on Same Shift:** `v_incompat[a, b, d, k] >= x[a, d, k] + x[b, d, k] - 1` | `5,000` |
| **Tier 2** | **Queue Order Deviation:** `(QueueRank[cycle, e] * 500)` per assigned slot/turn | `500 / rank step` |
| **Tier 4** | **Split Preferred Pair (Noon Couple or Preferred Night Pair):** penalty when only 1 partner works | `100` |
| **Tier 4** | **Non-Compact Night Turn Span:** `in_turn[s, d]` duration penalty (favors 5-day alternating `d, d+2, d+4`) | `50 / day` |
| **Re-Solve** | **Schedule Churn (Mid-Month Vacation Repair):** `|x[s, d, k] - prev_x[s, d, k]|` on unlocked published shifts | `20` |

### Why `incompatible_pair (5,000)` > `queue_order_deviation (500)`
Skipping 1 to 3 positions down a queue (cost `500–1,500`) is deliberately cheaper than
forcing two incompatible colleagues onto the same 12-hour night shift (cost `5,000`).
Conversely, if 10+ staff are unavailable or the only remaining option would violate
1-on/1-off rest (`100,000`), the solver overrides incompatibility rather than causing
severe fatigue or leaving the lab unstaffed.

---

## 5. Dedicated Night Staff Rhythm
Dedicated night staff (`S_n`) are prioritized for `NIGHT` shifts before pulling morning
staff by assigning a small base cost to every `turn_start[s, d]` for `s ∈ S_m` (`> 0`).
Under normal staffing (3 dedicated night staff, 2 slots/night, 1-on/1-off), the solver
naturally settles into the exact mathematical optimum:
- Odd nights: 2 dedicated night staff
- Even nights: 1 dedicated night staff + 1 morning replacement (active 3-alternating-night lane)

When 1 or 2 dedicated night staff have absences (`A[s, d] = 1`), the solver automatically
spawns a 2nd or 3rd morning replacement lane using the highest-priority eligible
`DEFERRED` / `READY` morning staff.

---

## 6. Post-Solve State Transitions (Committed on Publish)
Once a `DRAFT` run is reviewed and marked `PUBLISHED`, the post-processor atomically updates:
1. **`cycle_queue_entries`:**
- Entities that completed a turn/shift move to `rank_order = MAX + 1`, `status = 'READY'`, `last_served_at = date`.
- Eligible entities skipped due to Mon–Sat Noon or Absence flip to `status = 'DEFERRED'` with `deferred_since` preserved (first-skipped stays first-served).
2. **`night_turn_blocks`:**
- Completed turns are marked `COMPLETED`; turns still open on day `H-1` remain `ACTIVE` with `completed_nights < target_nights` to carry over into the next schedule run.
3. **`compensation_ledger`:**
- Every Sat or Sun `NIGHT` assignment worked by `s ∈ S_m` creates `1.00 RH_DAY` (`EARNED`).
- Every shift on `NORMAL_HOLIDAY` or `SPECIAL_HOLIDAY` creates a `HOLIDAY_PAY` entry (`EARNED`).
