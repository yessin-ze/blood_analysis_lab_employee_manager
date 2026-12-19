export type StaffRole = 'MORNING' | 'NIGHT';
export type RelationType = 'PREFERRED_NIGHT_PAIR' | 'INCOMPATIBLE';
export type AbsenceType = 'VACATION' | 'SICK' | 'RH_TAKEN' | 'OTHER';
export type DayType = 'WEEKDAY' | 'SUNDAY' | 'NORMAL_HOLIDAY' | 'SPECIAL_HOLIDAY';
export type ShiftType = 'MORNING' | 'NOON' | 'NIGHT';
export type AssignmentOrigin =
  | 'DEDICATED'
  | 'AUTO_CYCLE'
  | 'SUBSTITUTION'
  | 'PERMUTATION'
  | 'MANUAL';
export type SwapType = 'SUBSTITUTION' | 'PERMUTATION';
export type ScheduleRunStatus = 'DRAFT' | 'PUBLISHED' | 'ARCHIVED';
export type CompensationType = 'RH_DAY' | 'HOLIDAY_PAY';
export type LedgerStatus = 'EARNED' | 'SETTLED';

export interface HealthStatus {
  status: string;
  database: string;
}

// ============================================================================
// STAFF, COUPLES & RELATIONS
// ============================================================================

export interface StaffRead {
  id: number;
  full_name: string;
  role: StaffRole;
  is_active: boolean;
  joined_at: string;
  left_at: string | null;
  created_at: string;
}

export interface StaffCreate {
  full_name: string;
  role: StaffRole;
  joined_at?: string | null;
}

export interface StaffUpdate {
  full_name?: string;
  role?: StaffRole;
  is_active?: boolean;
  left_at?: string | null;
}

export interface NoonCoupleRead {
  id: number;
  member_a_id: number;
  member_b_id: number | null;
  is_active: boolean;
  created_at: string;
}

export interface NoonCoupleCreate {
  member_a_id: number;
  member_b_id?: number | null;
}

export interface StaffRelationRead {
  id: number;
  staff_a_id: number;
  staff_b_id: number;
  relation_type: RelationType;
  is_active: boolean;
  created_at: string;
}

export interface StaffRelationCreate {
  staff_a_id: number;
  staff_b_id: number;
  relation_type: RelationType;
}

// ============================================================================
// ABSENCES & CALENDAR
// ============================================================================

export interface AbsenceRead {
  id: number;
  staff_id: number;
  start_date: string;
  end_date: string;
  absence_type: AbsenceType;
  notes: string | null;
  created_at: string;
}

export interface AbsenceCreate {
  staff_id: number;
  start_date: string;
  end_date: string;
  absence_type: AbsenceType;
  notes?: string | null;
}

export interface SpecialHolidayRead {
  id: number;
  code: string;
  name: string;
}
export interface SpecialHolidayCreate {
  code: string;
  name: string;
}


export interface CalendarDayRead {
  calendar_date: string;
  day_type: DayType;
  special_holiday_id: number | null;
  notes: string | null;
}

export interface CalendarDayUpsert {
  calendar_date: string;
  day_type: DayType;
  special_holiday_id?: number | null;
  notes?: string | null;
}

// ============================================================================
// SCHEDULES, SOLVER VIOLATIONS & SETTINGS
// ============================================================================

export interface RuleViolation {
  tier: number;
  code: string;
  message: string;
  shift_date: string | null;
  shift_type: ShiftType | null;
  staff_ids: number[];
  penalty: number;
}

export interface ShiftAssignmentRead {
  id: number;
  schedule_run_id: number;
  shift_date: string;
  shift_type: ShiftType;
  staff_id: number;
  night_turn_block_id: number | null;
  origin: AssignmentOrigin;
  is_locked: boolean;
}

export interface ScheduleRunSummary {
  id: number;
  start_date: string;
  end_date: string;
  status: ScheduleRunStatus;
  solver_status: string | null;
  objective_score: number | null;
  relaxed_rules_json: RuleViolation[];
  created_at: string;
}

export interface ScheduleRunDetail extends ScheduleRunSummary {
  assignments: ShiftAssignmentRead[];
}

export interface ScheduleGenerateRequest {
  start_date: string;
  end_date: string;
  time_limit_seconds?: number;
}

export interface ScheduleResolveRequest {
  from_date?: string | null;
  time_limit_seconds?: number;
}

export interface LabSettingsRead {
  id: number;
  night_turn_target_nights: number;
  night_turn_max_nights: number;
  noon_slots_required: number;
  night_slots_required: number;
  sunday_morning_slots: number;
  sunday_noon_slots: number;
  tier_weights: Record<string, number>;
  updated_at: string;
}

// ============================================================================
// SWAPS & COMPENSATION
// ============================================================================

export interface SubstitutionCreate {
  assignment_id: number;
  to_staff_id: number;
  reason?: string | null;
}

export interface PermutationCreate {
  assignment_a_id: number;
  assignment_b_id: number;
  reason?: string | null;
}

export interface ShiftSwapRead {
  id: number;
  swap_type: SwapType;
  original_assignment_id: number;
  paired_assignment_id: number | null;
  from_staff_id: number;
  to_staff_id: number;
  reason: string | null;
  created_at: string;
}

export interface CompensationRead {
  id: number;
  staff_id: number;
  shift_assignment_id: number;
  shift_date: string;
  compensation_type: CompensationType;
  units: string;
  status: LedgerStatus;
  settled_at: string | null;
  notes: string | null;
  created_at: string;
}

export interface StaffCompensationBalance {
  staff_id: number;
  full_name: string;
  rh_days_earned: string;
  rh_days_settled: string;
  rh_days_balance: string;
  holiday_pay_earned: string;
  holiday_pay_settled: string;
}

// ============================================================================
// AUTHENTICATION & AUDIT LOGS
// ============================================================================

export type AuthEventType =
  | 'LOGIN_SUCCESS'
  | 'LOGIN_FAILED'
  | 'LOGIN_LOCKED'
  | 'LOGOUT'
  | 'SESSION_REVOKED'
  | 'PASSWORD_CHANGED';

export interface AuthStatusResponse {
  authenticated: boolean;
  username: string | null;
  csrf_token: string | null;
}

export interface LoginRequest {
  username: string;
  password: string;
}

export interface ChangePasswordRequest {
  current_password: string;
  new_password: string;
}

export interface AuthAuditLogRead {
  id: number;
  event_type: AuthEventType;
  username_attempted: string;
  ip_address: string;
  user_agent: string;
  failure_reason: string | null;
  created_at: string;
}
