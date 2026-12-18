# 03 — Scheduling Engine Design (Hybrid Circular-Queue + OR-Tools CP-SAT)

## 1. Problem Formulation
We formulate lab shift rostering as a **hybrid Constraint Programming (CP-SAT)** optimization
problem over a planning horizon `D = [0, 1, ..., H-1]` (typically 28–31 days, and up to
multi-month quarters). The engine embeds the lab's traditional **circular FIFO rotation queues**
directly into CP-SAT via convex **lap variables**, while letting the solver untangle vacations,
Noon–Night clashes, rest buffers, and incompatible pairs globally.

Each solve receives read-only **boundary and rolling history** from previously published
schedules before `start_date` to preserve 1-on/1-off night recovery, carry-over night turns,
cross-month rest cooldowns, and multi-month workload balance.

### Sets & Inputs
- `S_m`: Active Morning staff pool (baseline: 12)
- `S_n`: Active Dedicated Night staff pool (baseline: 3)
- `S = S_m ∪ S_n`: Full active staff set
- `C`: Active Mon–Sat Noon couples (`noon_couples`, baseline: 6)
- `W`: ISO calendar weeks overlapping horizon `D` (tracking both Mon–Sat `week_days` and full 7-day `all_week_days`)
- `A[s, d] ∈ {0, 1}`: 1 if staff `s` has an approved absence on day `d`
- `DayType[d] ∈ {WEEKDAY, SUNDAY, NORMAL_HOLIDAY, SPECIAL_HOLIDAY}`
- `QueueRank[cycle, e]`: 0-based priority rank (`0, 1, 2, ...`) where carry-over turns
  (for `NIGHT_REPLACEMENT`) precede `DEFERRED` entries (`deferred_since ASC`), which precede
  `READY` entries (`rank_order ASC`)
- `Incompat`: Canonical pairs `(a, b)` with `relation_type = INCOMPATIBLE`
- `PrefNight`: Canonical pairs `(a, b)` with `relation_type = PREFERRED_NIGHT_PAIR`
- **Boundary & Carry-Over State:**
  - `history_worked_night_prev_day`: Staff who worked `NIGHT` on `start_date - 1`
  - `existing_night_turns`: Open `ACTIVE` (mid-turn across horizon border) or `INTERRUPTED`
    (paused earlier when dedicated staff returned) carry-over blocks
- **Cross-Month Rolling History (from published schedules prior to `start_date`):**
  - Exact recency dates: `history_last_night_date`, `history_last_noon_date`, `history_last_sunday_date`
  - Rolling totals (last 30–60 days): `history_night_shifts_count`, `history_noon_weeks_count`,
    `history_sunday_morning_count`, `history_sunday_noon_count`

---

## 2. Three-Stage Strict-Fairness Cascade
Rather than mixing hard operational rules with emergency slack in a single pass,
`LabScheduleSolver.solve()` executes a deterministic **3-stage cascade** and returns the first
`OPTIMAL` or `FEASIBLE` solution:

| Stage | Budget Share | Enforced Hard Rules | Relaxations Allowed |
| :--- | :---: | :--- | :--- |
| **Stage 1a (Strict)** | 55% | Exact coverage, 1-on/1-off night rest, dedicated night utilization, Mon–Sat Noon–Night isolation, full Mon–Sat morning coverage, hard round-robin fairness spreads (`<= 1`), full day/week cooldown windows | Target 3-night turns only (`FULL` / `BOUNDARY` / `CUTOFF` / carry-overs) |
| **Stage 1b (Flexible Window)** | 25% | Same hard coverage, fatigue, isolation, and round-robin count floors as Stage 1a | Relaxes night rest gap down to `5–10` days, softens rolling N-week Noon & back-to-back Sunday windows, permits `EXTENDED` turns up to `night_turn_max_nights` |
| **Stage 2 (Emergency Fallback)** | 20% | Absences, single-shift-per-day, locked shifts, `>= 5`-day night-turn rest cliques, and Circular Queue Laps | Converts coverage, 1-on/1-off rest, dedicated idle gaps, Noon–Night isolation, standalone emergency nights, and fairness floors into heavily weighted soft penalties logged as `RuleViolation` entries |

Total solve time scales automatically with horizon length (`time_limit_seconds` default `10s`;
raised to at least `18s` for `> 35` days and `25s` for `> 60` days).

---

## 3. Core Decision Variables & Block-Pattern Night Turns
1. **Shift Assignment:**
   - `x[s, d, k] ∈ {0, 1}` for `s ∈ S`, `d ∈ D`, `k ∈ {MORNING, NOON, NIGHT}`
   - Dedicated night staff (`s ∈ S_n`) are fixed to `x[s, d, MORNING] = 0` and `x[s, d, NOON] = 0`.
2. **Weekly Noon Couple Activation:**
   - `wc[w, c] ∈ {0, 1}` for ISO week `w ∈ W` and active couple `c ∈ C` (`sum_c wc[w, c] = 1`).
3. **Explicit Morning-to-Night Turn Blocks (`_TurnBlock`):**
   Instead of unconstrained per-day turn flags, morning night replacements are modeled as
   pre-generated alternating-night block variables (`d, d+2, d+4, ...`) filtered for absences:
   - `FULL`: Standard `target_nights` (3) alternating nights.
   - `EXTENDED`: Up to `night_turn_max_nights` (Stage 1b/2 only).
   - `BOUNDARY`: Starts near the horizon end and carries over into the next schedule as `ACTIVE`.
   - `CARRY_ACTIVE` / `CARRY_INTERRUPTED`: Continues a prior-month open or interrupted turn.
   - `CUTOFF` / `RESUME`: Generated only on days where returning dedicated night staff reduce
     needed morning lanes (`lanes_freed > 0`); allows a clean early exit and callback completion
     after `_CUTOFF_MIN_REST_DAYS = 3`.
   - `emerg_n[s, d]`: Single-night fallback variable enabled only for manually locked nights or
     Stage 2 emergency recovery (`penalty = 500,000`).
4. **Circular Queue Lap Variables:**
   - Ordered booleans `lap[e, 0] >= lap[e, 1] >= ... >= lap[e, L-1]` plus `overflow[e]` linked to
     each entity's duty count (see Section 5).
5. **Stage 2 Emergency Slacks:**
   - `gap[d, k]` (coverage), `consec[s, d]` (back-to-back nights), `ded_idle[s, d]` (dedicated
     night idle gap), `in_turn[s, d]` and `nn_ov[s, d]` (Noon–Night overlap).

---

## 4. Hard Constraints
### Always Hard (Stages 1a, 1b, and 2)
1. **Approved Absences:**
   `A[s, d] = 1  ==>  x[s, d, MORNING] + x[s, d, NOON] + x[s, d, NIGHT] = 0`
2. **At Most One Shift Per Calendar Day:**
   `x[s, d, MORNING] + x[s, d, NOON] + x[s, d, NIGHT] <= 1    ∀ s ∈ S, d ∈ D`
3. **Locked Shifts (Manual Overrides, Swaps, Past Days):**
   `locked[s, d, k] = 1  ==>  x[s, d, k] = 1`
4. **Exact Night-to-Block Linking & Day-Level Rest Cliques:**
   - `x[s, d, NIGHT] = sum(blocks covering night d) + emerg_n[s, d]` for `s ∈ S_m`.
   - Every selected block occupies a cooldown span `[start_d .. end_d + rest_days]`, enforced via
     native `add_at_most_one` cliques (`rest_days = full_rest_days` for completed turns, `3` for
     vacation cutoffs, and `>= 5` even in Stage 2) so turns never overlap or chain back-to-back.
   - Interrupted carry-over and in-horizon cutoff turns must complete before the same worker can
     start a new fresh turn.
5. **Post-Night Recovery & Full Mon–Sat Morning Coverage:**
   - On `WEEKDAY` (Mon–Sat), every present morning worker who is not on `NIGHT` today, recovering
     from `NIGHT` yesterday, or on `NOON` today is assigned `MORNING`:
     `night_excused[s, d] + x[s, d, NOON] + x[s, d, MORNING] = 1`
   - On `SUNDAY` and holidays, night duty and post-night recovery strictly exclude `MORNING` and
     `NOON` (`<= 1`).

### Hard in Stage 1a / 1b (Soft in Stage 2)
6. **Exact Daily Shift Coverage:**
   - **Night (Daily):** `sum_{s ∈ S} x[s, d, NIGHT] = night_slots_required` (2)
   - **Weekday Noon (Mon–Sat):** `sum_{s ∈ S_m} x[s, d, NOON] = noon_slots_required` (2)
   - **Sunday Morning / Noon:** `sunday_morning_slots` (2) and `sunday_noon_slots` (2)
   - **Holiday Morning / Noon:** `holiday_morning_slots` (2) and `holiday_noon_slots` (2)
7. **1-on / 1-off Night Rest:**
   - `x[s, 0, NIGHT] = 0` if `s ∈ history_worked_night_prev_day`, and
     `x[s, d, NIGHT] + x[s, d+1, NIGHT] <= 1` for all `d`.
8. **Mon–Sat Noon Couple Integrity & Noon–Night Isolation:**
   - Both members of the selected weekly couple `wc[w, c]` must be present all week (Mon–Sat) and
     assigned `NOON` together.
   - Neither member of `wc[w, c]` may have any night block touching any of the 7 days of week `w`
     (including Sunday) or ending on the day before week `w`'s Mon–Sat window (`end_d + 1`),
     enforced via native `add_at_most_one` cliques (or `only_enforce_if(wc)`).
9. **Round-Robin Count Floors & Cooldown Windows:**
   - Spread between `max` and `min` counts across eligible staff/couples is bounded by `<= 1`
     for Night turns, Noon weeks, Sunday Morning, Sunday Noon, and Sunday Total (and night-shift
     spread `<= target_nights` in Stage 1a, `<= max_nights` in Stage 1b).
   - Stage 1a additionally enforces full N-week Noon rotation windows, no back-to-back Sundays
     (when roster capacity allows), and adaptive `full_rest_days` between night turns (typically
     `14–21` days in steady-state 12-person rosters).

---

## 5. Circular Queue Laps & Cross-Duty Fairness
A flat static cost (`rank * weight`) fails whenever a hard floor relaxes or an employee drops
below an availability threshold: low-rank staff stay permanently "cheap" and take repeat turns
while high-rank staff stay at zero.

To replicate the lab secretary's circular FIFO notebook inside CP-SAT, `_add_circular_queue_laps()`
decomposes every entity's duty count `cnt[e]` into ordered boolean **laps**:

```text
cnt[e] = lap[e, 0] + lap[e, 1] + ... + lap[e, L-1] + overflow[e]
lap[e, 0] >= lap[e, 1] >= ... >= lap[e, L-1]
```

Each lap `k` is priced as:
- **Lap 1 (`k = 0`):** `rank[e] * rank_step` (plus `DEFERRED_PRIORITY_BONUS = 15,000` for `READY`
  entities whenever at least one `DEFERRED` entity is waiting in that queue).
- **Lap `k >= 1`:** `(deferred_offset) + k * lap_jump + rank[e] * rank_step`.

Because `lap_jump >= max(25,000, N * rank_step + 15,000)` strictly exceeds the entire within-lap
rank spread, **completing a duty mathematically moves that employee or couple to the back of the
line**: giving the very last person in line their 1st duty is always drastically cheaper than
giving the very first person a 2nd duty—even after vacations or in Stage 2 fallback.

### Applied Queues & Within-Lap Rank Priority
For default `tier2_queue_order_deviation = 500`, rank steps are deliberately staggered so
heavier multi-day commitments win ties over single shifts, while staying below cross-duty and
incompatibility thresholds:

| Queue / Dimension | Entity | Within-Lap `rank_step` | Max Spread (12 staff / 6 couples) | `lap_jump` |
| :--- | :--- | ---: | ---: | ---: |
| **Mon–Sat Noon** | Noon Couple | `400` (`4/5 * w`) | `2,000` | `>= 25,000` |
| **Night Replacement** | Morning Staff | `275` (`11/20 * w`) | `3,025` | `>= 25,000` |
| **Sunday Morning** | Morning Staff | `200` (`2/5 * w`) | `2,200` | `>= 25,000` |
| **Sunday Noon** | Morning Staff | `200` (`2/5 * w`) | `2,200` | `>= 25,000` |
| **Sunday Total** | Morning Staff | `0` | `0` | `10,000` |
| **Normal Holidays** | Morning Staff | `200` (`2/5 * w`) | `2,200` | `>= 25,000` |
| **Cross-Duty Heavy Load** | `night_turns + noon_weeks` | `0` | `0` | `3,500` |

Tiny chronological tie-breakers (`rank * remaining_weeks_or_days`) keep earlier dates assigned
in strict front-to-back FIFO order within the same lap.

### Why the Hierarchy Works
`within-lap rank spread (<= 3,025)  <  cross-duty heavy load (3,500)  <  incompatible pair (5,000)  <  deferred priority (15,000)  <  circular queue lap (25,000)`

- **Prevents aligned-queue stacking:** Even if `NOON` and `NIGHT_REPLACEMENT` queues start in the
  same staff order (`1..12`), the `3,500` cross-duty lap jump stops CP-SAT from stacking both Noon
  and Night onto Staff 1–4 while leaving Staff 9–12 idle.
- **Never breaks interpersonal safety or FIFO laps:** Avoiding an incompatible pairing (`5,000`),
  honoring a `DEFERRED` return (`15,000`), and finishing Lap 1 before starting Lap 2 (`25,000`)
  always take precedence over cross-duty smoothing.

---

## 6. Tiered Soft Constraints, Penalties & Cross-Month History
The solver minimizes `Z = sum(weight_i * violation_i)`. Configurable weights come from
`LabConfig.tier_weights`; internal structural guards preserve tier separation:

| Tier | Rule & Modeling Expression | Default / Internal Weight |
| :--- | :--- | ---: |
| **Tier 0** | **Emergency Coverage Gap (Stage 2):** `gap[d, k]` | `10,000,000` |
| **Tier 1** | **Unexcused Standalone Emergency Night (Stage 2):** `emerg_n[s, d]` | `500,000` |
| **Tier 1** | **Active Noon–Night Overlap (Stage 2):** `max(tier1_noon_night_overlap, 300,000)` | `300,000` |
| **Tier 1** | **Dedicated Night Idle Gap (Stage 2):** 2 consecutive unscheduled nights without absence | `200,000` |
| **Tier 1** | **Consecutive Nights Violation (Stage 2):** `consec[s, d]` (1-on/1-off breach) | `100,000` |
| **Tier 2** | **Missed Carry-Over Active Turn:** failing to continue an open prior-month turn | `100,000` |
| **Tier 2** | **Fairness Spread / Window Overflow (Stage 1b/2):** excess Noon, Night, or Sunday repeats | `60,000` |
| **Tier 2** | **Skipping Interrupted Worker:** starting a fresh turn while an `INTERRUPTED` worker awaits callback | `40,000` |
| **Tier 2** | **Extended Night Turn (Stage 1b/2):** extra night beyond `night_turn_target_nights` (3) | `35,000 / extra night` |
| **Tier 2** | **Circular Queue Lap Jump:** starting Lap `k+1` before eligible coworkers finish Lap `k` | `>= 25,000 / lap` |
| **Tier 2** | **Deferred Queue Priority Bonus:** protects `DEFERRED` entities on Lap 1 | `15,000` |
| **History** | **Cross-Month Rolling Spread & Catch-Up:** cumulative min/max spread (`8,000–10,000`) + per-duty history weight (`1,500–4,000`) | `1,500–10,000` |
| **Tier 3** | **Incompatible Teammates on Same Shift:** `v_incompat[a, b, d, k]` (checked on Noon/Night daily, plus Morning on Sundays) | `5,000` |
| **Fairness** | **Cross-Duty Heavy-Load Guard:** `night_turns + noon_weeks` lap jump (`min(3,500, incompat - 1,500)`) | `3,500` |
| **Tier 2** | **Within-Lap Queue Rank Deviation:** `rank * rank_step` (`400` Noon / `275` Night / `200` Sun) | `200–400 / rank` |
| **Base** | **Morning Night Turn Base & Preference Cost:** prefers dedicated night staff over morning replacements | `200 / turn + 150 / night` |
| **Tier 4** | **Split Preferred Night Pair:** penalty when only one partner of `PrefNight` works `NIGHT` | `100 / night` |
| **Re-Solve** | **Schedule Churn (Mid-Month Repair):** `(1 - x[s, d, k])` on unlocked previously published shifts | `20 / shift` |

### Cross-Month Boundary Cooldowns
- **Night Turns:** Using `history_last_night_date`, fresh turns starting within `full_rest_days`
  of the previous month's last night are blocked in Stage 1a/1b (and gaps `< 5` days remain
  hard-blocked even in Stage 2). Carry-over turns and manually locked shifts are exempt.
- **Noon Couples:** Using Monday-to-Monday ISO week distance from `history_last_noon_date`,
  back-to-back weeks (`weeks_apart == 1`) are blocked in Stage 1a/1b and the full rolling
  `N`-couple window (`1 < weeks_apart < |C|`) is enforced in Stage 1a.
- **Sundays:** Using `history_last_sunday_date`, workers who served the final Sunday of the
  previous month are blocked from the first Sunday of the new horizon in Stage 1a (unless locked).

---

## 7. Dedicated Night Staff Rhythm & Vacation Cutoffs
Dedicated night staff (`S_n`) are prioritized for `NIGHT` shifts and constrained against
unexcused multi-day idle gaps whenever available (`x[nid, d, NIGHT] + x[nid, d+1, NIGHT] = 1`
in Stage 1a/1b while `avail_ded <= 2 * night_slots_required`).

Under baseline staffing (3 dedicated night staff, 2 nightly slots, 1-on/1-off), the schedule
naturally settles into the exact mathematical rhythm:
- **Odd nights:** 2 dedicated night staff
- **Even nights:** 1 dedicated night staff + 1 morning replacement (running a 3-alternating-night block)

When 1 or 2 dedicated night staff take leave (`A[s, d] = 1`), the solver spawns additional
morning replacement lanes from the front of the `NIGHT_REPLACEMENT` circular queue. When a
dedicated night worker returns and closes a lane (`lanes_freed > 0`), the active morning worker
can cleanly exit via a `CUTOFF` block and receive front-of-line priority (`_INTERRUPTED_SKIP_PENALTY = 40,000`)
to complete their remaining 1–2 nights via a `RESUME` block (or carry over as `INTERRUPTED`
into the next horizon).

---

## 8. Post-Solve State Transitions (Committed on Publish)
Once a `DRAFT` run is reviewed and marked `PUBLISHED`, the post-processor atomically updates:
1. **`cycle_queue_entries`:**
   - Entities that completed a turn/shift move to the back of their queue (`rank_order = MAX + 1`,
     `status = 'READY'`, `last_served_at = date`).
   - Eligible entities skipped while lower-priority peers served flip to `status = 'DEFERRED'`
     with `deferred_since` preserved (oldest deferred stays first-served on the next run).
   - Post-publish substitutions rotate the *