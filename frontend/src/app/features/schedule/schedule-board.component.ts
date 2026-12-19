import { CommonModule } from '@angular/common';
import { HttpErrorResponse } from '@angular/common/http';
import { Component, OnInit, computed, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { firstValueFrom } from 'rxjs';
import {
  AbsenceRead,
  AbsenceType,
  AuthAuditLogRead,
  AuthEventType,
  CalendarDayRead,
  CompensationRead,
  CompensationType,
  DayType,
  LedgerStatus,
  NoonCoupleRead,
  RelationType,
  RuleViolation,
  ScheduleRunDetail,
  ScheduleRunSummary,
  ShiftAssignmentRead,
  ShiftType,
  SpecialHolidayRead,
  StaffCompensationBalance,
  StaffRead,
  StaffRelationRead,
  StaffRole,
} from '../../core/models/api.models';
import { AuthService } from '../../core/services/auth.service';
import { LabApiService } from '../../core/services/lab-api.service';

interface CalendarColumn {
  isoDate: string;
  weekdayShort: string;
  dayNumber: string;
  monthShort: string;
  dayType: DayType;
  holidayNote: string | null;
}

interface StaffFairnessRow {
  staffId: number;
  fullName: string;
  role: StaffRole;
  isActive: boolean;
  weekdayMorning: number;
  weekdayNoon: number;
  night: number;
  sundayMorning: number;
  sundayNoon: number;
  holiday: number;
  rhEarned: number;
  absentDays: number;
  totalShifts: number;
}

type SidePanel =
  | 'NONE'
  | 'STAFF'
  | 'VACATION'
  | 'COMPENSATION'
  | 'CALENDAR'
  | 'SECURITY';

@Component({
  selector: 'app-schedule-board',
  standalone: true,
  imports: [CommonModule, FormsModule],
  templateUrl: './schedule-board.component.html',
  styleUrl: './schedule-board.component.css',
})
export class ScheduleBoardComponent implements OnInit {
  private readonly api = inject(LabApiService);
  readonly auth = inject(AuthService);

  // Read-only employee view preview toggle (admins can preview employee view without logging out)
  readonly previewEmployeeView = signal<boolean>(false);
  readonly isAdminUi = computed(
    () => this.auth.isAuthenticated() && !this.previewEmployeeView(),
  );

  // Login modal state
  readonly showLoginModal = signal<boolean>(false);
  readonly loginUsername = signal<string>('');
  readonly loginPassword = signal<string>('');
  readonly loginError = signal<string | null>(null);
  readonly loginBusy = signal<boolean>(false);

  // Security & Login Audit Log drawer state
  readonly authLogs = signal<AuthAuditLogRead[]>([]);
  readonly authLogFilter = signal<'ALL' | 'ALERTS' | AuthEventType>('ALL');
  readonly currentPassword = signal<string>('');
  readonly newPassword = signal<string>('');
  readonly confirmNewPassword = signal<string>('');
  readonly passwordChangeSuccess = signal<string | null>(null);
  readonly passwordChangeError = signal<string | null>(null);

  readonly filteredAuthLogs = computed(() => {
    const filter = this.authLogFilter();
    const logs = this.authLogs();
    if (filter === 'ALL') return logs;
    if (filter === 'ALERTS') {
      return logs.filter(
        (l) => l.event_type === 'LOGIN_FAILED' || l.event_type === 'LOGIN_LOCKED',
      );
    }
    return logs.filter((l) => l.event_type === filter);
  });

  readonly recentFailedLoginCount = computed(
    () =>
      this.authLogs().filter(
        (l) => l.event_type === 'LOGIN_FAILED' || l.event_type === 'LOGIN_LOCKED',
      ).length,
  );

  readonly shiftRows: readonly ShiftType[] = ['MORNING', 'NOON', 'NIGHT'];
  readonly absenceTypes: readonly AbsenceType[] = ['VACATION', 'SICK', 'RH_TAKEN', 'OTHER'];

  // Loaded data signals
  readonly allStaff = signal<StaffRead[]>([]);
  readonly noonCouples = signal<NoonCoupleRead[]>([]);
  readonly relations = signal<StaffRelationRead[]>([]);
  readonly runs = signal<ScheduleRunSummary[]>([]);
  readonly activeRun = signal<ScheduleRunDetail | null>(null);
  readonly calendarDays = signal<CalendarDayRead[]>([]);
  readonly specialHolidays = signal<SpecialHolidayRead[]>([]);
  readonly allCalendarOverrides = signal<CalendarDayRead[]>([]);

  // Holidays & Calendar panel form state
  readonly calDate = signal<string>('');
  readonly calDayType = signal<DayType>('NORMAL_HOLIDAY');
  readonly calSpecialHolidayId = signal<number | null>(null);
  readonly calNotes = signal<string>('');
  readonly absences = signal<AbsenceRead[]>([]);
  readonly compensationBalances = signal<StaffCompensationBalance[]>([]);
  readonly compensationEntries = signal<CompensationRead[]>([]);

  // Compensation panel state
  readonly compStartDate = signal<string>('');
  readonly compEndDate = signal<string>('');
  readonly compStaffFilterId = signal<number | null>(null);
  readonly compStatusFilter = signal<'ALL' | LedgerStatus>('ALL');
  readonly compTypeFilter = signal<'ALL' | CompensationType>('ALL');
  readonly settlingEntryId = signal<number | null>(null);
  readonly settleNotes = signal<string>('');

  // Form & UI state signals
  readonly startDate = signal<string>('2027-01-01');
  readonly endDate = signal<string>('2027-01-31');
  readonly resolveFromDate = signal<string>('2027-01-01');
  readonly highlightedStaffId = signal<number | null>(null);
  readonly showWeekdayMorning = signal<boolean>(false);
  readonly showAlerts = signal<boolean>(false);
  readonly showFairnessSummary = signal<boolean>(true);

  readonly isLoading = signal<boolean>(false);
  readonly isBusy = signal<boolean>(false);
  readonly errorMessage = signal<string | null>(null);
  readonly successMessage = signal<string | null>(null);

  // Side drawer & pending repair banner state
  readonly activePanel = signal<SidePanel>('NONE');
  readonly pendingRepairDate = signal<string | null>(null);
  readonly pendingRepairReason = signal<string | null>(null);

  // Add/Remove Personnel form state
  readonly newStaffName = signal<string>('');
  readonly newStaffRole = signal<StaffRole>('MORNING');
  readonly newStaffPartnerId = signal<number | null>(null);
  readonly confirmRemoveStaffId = signal<number | null>(null);
  readonly coupleMemberAId = signal<number | null>(null);
  readonly coupleMemberBId = signal<number | null>(null);
  readonly relationType = signal<RelationType>('INCOMPATIBLE');
  readonly relationStaffAId = signal<number | null>(null);
  readonly relationStaffBId = signal<number | null>(null);

  // Vacation / Absence form state
  readonly vacStaffId = signal<number | null>(null);
  readonly vacType = signal<AbsenceType>('VACATION');
  readonly vacStartDate = signal<string>('');
  readonly vacEndDate = signal<string>('');
  readonly vacNotes = signal<string>('');

  // Swap drawer state
  readonly selectedAssignment = signal<ShiftAssignmentRead | null>(null);
  readonly swapMode = signal<'SUBSTITUTION' | 'PERMUTATION'>('SUBSTITUTION');
  readonly substituteStaffId = signal<number | null>(null);
  readonly pairedAssignment = signal<ShiftAssignmentRead | null>(null);
  readonly swapReason = signal<string>('');

  // Active staff list (used for dropdowns & management)
  readonly staff = computed(() => this.allStaff().filter((s) => s.is_active));

  readonly morningStaff = computed(() =>
    this.staff().filter((s) => s.role === 'MORNING'),
  );

  readonly nightStaff = computed(() =>
    this.staff().filter((s) => s.role === 'NIGHT'),
  );

  // Lookup across active + inactive staff so historical schedules keep real names
  readonly staffById = computed(() => {
    const map = new Map<number, StaffRead>();
    for (const s of this.allStaff()) {
      map.set(s.id, s);
    }
    return map;
  });

  readonly pairedMorningIds = computed(() => {
    const ids = new Set<number>();
    for (const c of this.noonCouples()) {
      if (!c.is_active) continue;
      ids.add(c.member_a_id);
      if (c.member_b_id !== null) ids.add(c.member_b_id);
    }
    return ids;
  });

  readonly unpairedMorningStaff = computed(() => {
    const paired = this.pairedMorningIds();
    return this.morningStaff().filter((s) => !paired.has(s.id));
  });

  readonly incompatibleRelations = computed(() =>
    this.relations().filter((r) => r.is_active && r.relation_type === 'INCOMPATIBLE'),
  );

  readonly preferredNightRelations = computed(() =>
    this.relations().filter((r) => r.is_active && r.relation_type === 'PREFERRED_NIGHT_PAIR'),
  );

  readonly relationEligibleStaff = computed(() =>
    this.relationType() === 'PREFERRED_NIGHT_PAIR' ? this.nightStaff() : this.staff(),
  );

  readonly calendarDayMap = computed(() => {
    const map = new Map<string, CalendarDayRead>();
    for (const d of this.calendarDays()) {
      map.set(d.calendar_date, d);
    }
    return map;
  });

  readonly markedCalendarDays = computed(() =>
    this.allCalendarOverrides()
      .filter((d) => !this.isDefaultCalendarDay(d))
      .sort((a, b) => a.calendar_date.localeCompare(b.calendar_date)),
  );

  readonly activeRunHolidayCount = computed(() => {
    const run = this.activeRun();
    if (!run) return this.markedCalendarDays().length;
    return this.markedCalendarDays().filter((d) =>
      this.isDateInActiveRun(d.calendar_date),
    ).length;
  });

  readonly calOverlapsActiveRun = computed(() => {
    const d = this.calDate();
    return d !== '' && this.isDateInActiveRun(d);
  });

  readonly dateColumns = computed<CalendarColumn[]>(() => {
    const run = this.activeRun();
    if (!run) return [];

    const overrides = this.calendarDayMap();
    const cols: CalendarColumn[] = [];
    const cur = new Date(`${run.start_date}T00:00:00`);
    const end = new Date(`${run.end_date}T00:00:00`);

    while (cur <= end) {
      const iso = this.toIsoDate(cur);
      const override = overrides.get(iso);
      const dayType: DayType =
        override?.day_type ?? (cur.getDay() === 0 ? 'SUNDAY' : 'WEEKDAY');

      cols.push({
        isoDate: iso,
        weekdayShort: cur.toLocaleDateString('en-US', { weekday: 'short' }),
        dayNumber: String(cur.getDate()).padStart(2, '0'),
        monthShort: cur.toLocaleDateString('en-US', { month: 'short' }),
        dayType,
        holidayNote: override?.notes ?? null,
      });
      cur.setDate(cur.getDate() + 1);
    }
    return cols;
  });

  readonly schedulePeriodLabel = computed(() => {
    const run = this.activeRun();
    if (!run) return '';
    const start = new Date(`${run.start_date}T00:00:00`);
    const end = new Date(`${run.end_date}T00:00:00`);
    const sameMonth =
      start.getFullYear() === end.getFullYear() && start.getMonth() === end.getMonth();
    if (sameMonth) {
      return start.toLocaleDateString('en-US', { month: 'long', year: 'numeric' });
    }
    return `${run.start_date} – ${run.end_date}`;
  });

  readonly assignmentGrid = computed(() => {
    const grid = new Map<string, ShiftAssignmentRead[]>();
    const run = this.activeRun();
    if (!run) return grid;

    for (const a of run.assignments) {
      const key = `${a.shift_date}|${a.shift_type}`;
      const list = grid.get(key) ?? [];
      list.push(a);
      grid.set(key, list);
    }
    for (const list of grid.values()) {
      list.sort((a, b) => a.staff_id - b.staff_id);
    }
    return grid;
  });

  readonly absencesByDate = computed(() => {
    const map = new Map<string, AbsenceRead[]>();
    for (const col of this.dateColumns()) {
      const matches = this.absences().filter(
        (ab) => ab.start_date <= col.isoDate && ab.end_date >= col.isoDate,
      );
      if (matches.length > 0) {
        map.set(col.isoDate, matches);
      }
    }
    return map;
  });

  readonly activeRunAbsencesCount = computed(() => {
    const run = this.activeRun();
    if (!run) return this.absences().length;
    return this.absences().filter((ab) =>
      this.doesRangeOverlapRun(ab.start_date, ab.end_date, run),
    ).length;
  });

  readonly vacOverlapsActiveRun = computed(() => {
    const run = this.activeRun();
    const s = this.vacStartDate();
    const e = this.vacEndDate();
    if (!run || !s || !e || s > e) return false;
    return this.doesRangeOverlapRun(s, e, run);
  });

  readonly postNightRestByDate = computed(() => {
    const map = new Map<string, number[]>();
    const cols = this.dateColumns();
    const grid = this.assignmentGrid();
    const absByDate = this.absencesByDate();

    for (let i = 1; i < cols.length; i++) {
      const prevIso = cols[i - 1].isoDate;
      const curIso = cols[i].isoDate;
      const prevNights = grid.get(`${prevIso}|NIGHT`) ?? [];
      const curAbsentIds = new Set((absByDate.get(curIso) ?? []).map((a) => a.staff_id));

      const restingMorningIds = prevNights
        .map((a) => a.staff_id)
        .filter((sid) => this.staffRole(sid) === 'MORNING' && !curAbsentIds.has(sid));

      if (restingMorningIds.length > 0) {
        map.set(curIso, restingMorningIds);
      }
    }
    return map;
  });

  readonly fairnessRows = computed<StaffFairnessRow[]>(() => {
    const run = this.activeRun();
    if (!run) return [];

    const dayTypeByIso = new Map<string, DayType>();
    for (const col of this.dateColumns()) {
      dayTypeByIso.set(col.isoDate, col.dayType);
    }

    // Seed rows with all active staff plus any inactive staff who appear in this run
    const rowMap = new Map<number, StaffFairnessRow>();
    const ensureRow = (staffId: number): StaffFairnessRow => {
      let row = rowMap.get(staffId);
      if (!row) {
        const member = this.staffById().get(staffId);
        row = {
          staffId,
          fullName: member?.full_name ?? `Staff #${staffId}`,
          role: member?.role ?? 'MORNING',
          isActive: member?.is_active ?? false,
          weekdayMorning: 0,
          weekdayNoon: 0,
          night: 0,
          sundayMorning: 0,
          sundayNoon: 0,
          holiday: 0,
          rhEarned: 0,
          absentDays: 0,
          totalShifts: 0,
        };
        rowMap.set(staffId, row);
      }
      return row;
    };

    for (const member of this.staff()) {
      ensureRow(member.id);
    }

    for (const a of run.assignments) {
      const row = ensureRow(a.staff_id);
      const dayType = dayTypeByIso.get(a.shift_date) ?? 'WEEKDAY';
      const isHoliday =
        dayType === 'NORMAL_HOLIDAY' || dayType === 'SPECIAL_HOLIDAY';

      row.totalShifts += 1;

      if (a.shift_type === 'NIGHT') {
        row.night += 1;
        const dow = new Date(`${a.shift_date}T00:00:00`).getDay();
        if (row.role === 'MORNING' && (dow === 0 || dow === 6)) {
          row.rhEarned += 1;
        }
      } else if (dayType === 'SUNDAY') {
        if (a.shift_type === 'MORNING') row.sundayMorning += 1;
        else if (a.shift_type === 'NOON') row.sundayNoon += 1;
      } else if (isHoliday) {
        row.holiday += 1;
      } else if (a.shift_type === 'MORNING') {
        row.weekdayMorning += 1;
      } else if (a.shift_type === 'NOON') {
        row.weekdayNoon += 1;
      }
    }

    // Count absent days inside the active run horizon
    for (const absList of this.absencesByDate().values()) {
      const seenStaff = new Set<number>();
      for (const ab of absList) {
        if (seenStaff.has(ab.staff_id)) continue;
        seenStaff.add(ab.staff_id);
        if (rowMap.has(ab.staff_id)) {
          rowMap.get(ab.staff_id)!.absentDays += 1;
        }
      }
    }

    return Array.from(rowMap.values()).sort((a, b) => {
      if (a.role !== b.role) return a.role === 'MORNING' ? -1 : 1;
      return a.staffId - b.staffId;
    });
  });

  readonly morningFairnessSpread = computed(() => {
    const rows = this.fairnessRows().filter((r) => r.role === 'MORNING' && r.isActive);
    if (rows.length === 0) {
      return { night: '0–0', noon: '0–0', sunday: '0–0' };
    }
    const range = (vals: number[]) => `${Math.min(...vals)}–${Math.max(...vals)}`;
    return {
      night: range(rows.map((r) => r.night)),
      noon: range(rows.map((r) => r.weekdayNoon)),
      sunday: range(rows.map((r) => r.sundayMorning + r.sundayNoon)),
    };
  });

  readonly fairnessTotals = computed(() => {
    const totals = {
      weekdayMorning: 0,
      weekdayNoon: 0,
      night: 0,
      sundayMorning: 0,
      sundayNoon: 0,
      holiday: 0,
      rhEarned: 0,
      absentDays: 0,
      totalShifts: 0,
    };
    for (const r of this.fairnessRows()) {
      totals.weekdayMorning += r.weekdayMorning;
      totals.weekdayNoon += r.weekdayNoon;
      totals.night += r.night;
      totals.sundayMorning += r.sundayMorning;
      totals.sundayNoon += r.sundayNoon;
      totals.holiday += r.holiday;
      totals.rhEarned += r.rhEarned;
      totals.absentDays += r.absentDays;
      totals.totalShifts += r.totalShifts;
    }
    return totals;
  });

  readonly eligibleSubstitutes = computed(() => {
    const target = this.selectedAssignment();
    if (!target) return [];

    return this.staff().filter((member) => {
      if (member.id === target.staff_id) return false;
      if (member.role === 'NIGHT' && target.shift_type !== 'NIGHT') return false;
      return true;
    });
  });

  readonly totalOpenRhBalance = computed(() =>
    this.compensationBalances().reduce(
      (sum, row) => sum + (Number(row.rh_days_balance) || 0),
      0,
    ),
  );

  readonly compensationCsvUrl = computed(() =>
    this.api.getCompensationCsvUrl(
      this.compStartDate() || undefined,
      this.compEndDate() || undefined,
    ),
  );

  readonly filteredCompensationEntries = computed(() => {
    const staffId = this.compStaffFilterId();
    const status = this.compStatusFilter();
    const type = this.compTypeFilter();

    return this.compensationEntries().filter((entry) => {
      if (staffId !== null && entry.staff_id !== staffId) return false;
      if (status !== 'ALL' && entry.status !== status) return false;
      if (type !== 'ALL' && entry.compensation_type !== type) return false;
      return true;
    });
  });

  ngOnInit(): void {
    void this.loadInitialData();
  }

  async loadInitialData(): Promise<void> {
    this.isLoading.set(true);
    this.clearMessages();
    try {
      const authenticated = await this.auth.checkSession();
      await this.loadPublicData();
      if (authenticated) {
        await this.loadAdminData();
      } else {
        this.clearAdminDataLocally();
      }
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isLoading.set(false);
    }
  }

  private async loadPublicData(preferredRunId?: number): Promise<void> {
    const [staffList, runList, absenceList, allCalDays] = await Promise.all([
      firstValueFrom(this.api.listStaff(false)),
      firstValueFrom(this.api.listScheduleRuns()),
      firstValueFrom(this.api.listAbsences()),
      firstValueFrom(this.api.listCalendarDays()),
    ]);

    this.allStaff.set(staffList);
    this.runs.set(runList);
    this.absences.set(absenceList);
    this.allCalendarOverrides.set(allCalDays);

    const targetId =
      preferredRunId && runList.some((r) => r.id === preferredRunId)
        ? preferredRunId
        : (runList[0]?.id ?? null);

    if (targetId !== null) {
      await this.selectRun(targetId);
    } else {
      this.activeRun.set(null);
      this.calendarDays.set([]);
    }
  }

  private async loadAdminData(): Promise<void> {
    const [coupleList, relationList, balances, compEntries, specialList] =
      await Promise.all([
        firstValueFrom(this.api.listNoonCouples(true)),
        firstValueFrom(this.api.listRelations(true)),
        firstValueFrom(this.api.getCompensationBalances()),
        firstValueFrom(this.api.listCompensation()),
        firstValueFrom(this.api.listSpecialHolidays()),
      ]);

    this.noonCouples.set(coupleList);
    this.relations.set(relationList);
    this.compensationBalances.set(balances);
    this.compensationEntries.set(compEntries);
    this.specialHolidays.set(specialList);
  }

  private clearAdminDataLocally(): void {
    this.noonCouples.set([]);
    this.relations.set([]);
    this.compensationBalances.set([]);
    this.compensationEntries.set([]);
    this.specialHolidays.set([]);
    this.authLogs.set([]);
    this.pendingRepairDate.set(null);
    this.pendingRepairReason.set(null);
    this.previewEmployeeView.set(false);
    this.closePanel();
    this.closeSwapDrawer();
  }

  async selectRun(runId: number): Promise<void> {
    this.isLoading.set(true);
    this.clearMessages();
    this.closeSwapDrawer();
    this.clearPendingRepair();
    try {
      const detail = await firstValueFrom(this.api.getScheduleRun(runId));
      this.activeRun.set(detail);
      this.startDate.set(detail.start_date);
      this.endDate.set(detail.end_date);
      this.resolveFromDate.set(detail.start_date);
      this.showAlerts.set(detail.relaxed_rules_json.some((v) => v.tier <= 1));

      const [days, abs] = await Promise.all([
        firstValueFrom(this.api.listCalendarDays(detail.start_date, detail.end_date)),
        firstValueFrom(this.api.listAbsences()),
      ]);
      this.calendarDays.set(days);
      this.absences.set(abs);
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isLoading.set(false);
    }
  }

  // =========================================================================
  // SIDE PANELS (PERSONNEL & VACATIONS)
  // =========================================================================

  openPanel(panel: SidePanel): void {
    if (!this.isAdminUi()) return;
    if (this.activePanel() === panel) {
      this.closePanel();
      return;
    }
    this.closeSwapDrawer();
    this.confirmRemoveStaffId.set(null);
    this.settlingEntryId.set(null);
    this.settleNotes.set('');
    this.activePanel.set(panel);

    if (panel === 'VACATION') {
      const run = this.activeRun();
      const defaultDate = run?.start_date ?? this.startDate();
      if (!this.vacStartDate()) this.vacStartDate.set(defaultDate);
      if (!this.vacEndDate()) this.vacEndDate.set(defaultDate);
    } else if (panel === 'COMPENSATION') {
      void this.refreshCompensation();
    } else if (panel === 'CALENDAR') {
      const run = this.activeRun();
      if (!this.calDate()) {
        this.calDate.set(run?.start_date ?? this.startDate());
      }
      void this.loadCalendarPanel();
    } else if (panel === 'SECURITY') {
      this.passwordChangeError.set(null);
      this.passwordChangeSuccess.set(null);
      void this.refreshAuthLogs();
    }
  }

  closePanel(): void {
    this.activePanel.set('NONE');
    this.confirmRemoveStaffId.set(null);
    this.settlingEntryId.set(null);
    this.settleNotes.set('');
  }

  // =========================================================================
  // PERSONNEL & NOON COUPLES ACTIONS
  // =========================================================================

  async onAddStaff(): Promise<void> {
    const name = this.newStaffName().trim();
    if (!name) {
      this.errorMessage.set('Enter a full name before adding personnel.');
      return;
    }

    this.isBusy.set(true);
    this.clearMessages();
    try {
      const role = this.newStaffRole();
      const created = await firstValueFrom(
        this.api.createStaff({ full_name: name, role }),
      );

      const partnerId = role === 'MORNING' ? this.newStaffPartnerId() : null;
      if (partnerId !== null) {
        await firstValueFrom(
          this.api.createNoonCouple({
            member_a_id: partnerId,
            member_b_id: created.id,
          }),
        );
      }

      await this.refreshStaffAndCouples();
      this.newStaffName.set('');
      this.newStaffPartnerId.set(null);
      this.successMessage.set(
        partnerId
          ? `Added ${created.full_name} (${created.role}) and paired with ${this.staffName(partnerId)}.`
          : `Added ${created.full_name} (${created.role}) to the active roster.`,
      );
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  async onRemoveStaff(member: StaffRead): Promise<void> {
    this.isBusy.set(true);
    this.clearMessages();
    try {
      await firstValueFrom(
        this.api.updateStaff(member.id, { is_active: false }),
      );
      await this.refreshStaffAndCouples();
      this.confirmRemoveStaffId.set(null);

      if (this.highlightedStaffId() === member.id) {
        this.highlightedStaffId.set(null);
      }

      const run = this.activeRun();
      const affectedDates =
        run?.assignments
          .filter((a) => a.staff_id === member.id)
          .map((a) => a.shift_date)
          .sort() ?? [];

      if (run && affectedDates.length > 0) {
        this.pendingRepairDate.set(affectedDates[0]);
        this.pendingRepairReason.set(
          `${member.full_name} was removed but has ${affectedDates.length} shift(s) in Run #${run.id}.`,
        );
      }

      this.successMessage.set(
        `${member.full_name} deactivated and removed from active rotation queues.`,
      );
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  async onCreateCouple(): Promise<void> {
    const aId = this.coupleMemberAId();
    const bId = this.coupleMemberBId();
    if (!aId || !bId || aId === bId) {
      this.errorMessage.set('Select two different unpaired morning staff members.');
      return;
    }

    this.isBusy.set(true);
    this.clearMessages();
    try {
      await firstValueFrom(
        this.api.createNoonCouple({ member_a_id: aId, member_b_id: bId }),
      );
      await this.refreshStaffAndCouples();
      this.coupleMemberAId.set(null);
      this.coupleMemberBId.set(null);
      this.successMessage.set(
        `Noon couple created: ${this.staffName(aId)} – ${this.staffName(bId)}.`,
      );
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  async onDeactivateCouple(couple: NoonCoupleRead): Promise<void> {
    this.isBusy.set(true);
    this.clearMessages();
    try {
      await firstValueFrom(this.api.deactivateNoonCouple(couple.id));
      await this.refreshStaffAndCouples();
      this.successMessage.set('Noon couple dissolved. Both members can now be re-paired.');
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  onRelationTypeChange(type: RelationType): void {
    this.relationType.set(type);
    this.relationStaffAId.set(null);
    this.relationStaffBId.set(null);
  }

  async onCreateRelation(): Promise<void> {
    const aId = this.relationStaffAId();
    const bId = this.relationStaffBId();
    const type = this.relationType();

    if (!aId || !bId || aId === bId) {
      this.errorMessage.set('Select two different staff members for the pair rule.');
      return;
    }

    const duplicate = this.relations().some(
      (r) =>
        r.is_active &&
        r.relation_type === type &&
        ((r.staff_a_id === aId && r.staff_b_id === bId) ||
          (r.staff_a_id === bId && r.staff_b_id === aId)),
    );
    if (duplicate) {
      this.errorMessage.set('This pair rule already exists.');
      return;
    }

    this.isBusy.set(true);
    this.clearMessages();
    try {
      await firstValueFrom(
        this.api.createRelation({
          staff_a_id: aId,
          staff_b_id: bId,
          relation_type: type,
        }),
      );
      this.relations.set(await firstValueFrom(this.api.listRelations(true)));
      this.relationStaffAId.set(null);
      this.relationStaffBId.set(null);

      const label =
        type === 'INCOMPATIBLE'
          ? `${this.staffName(aId)} ≠ ${this.staffName(bId)}`
          : `${this.staffName(aId)} + ${this.staffName(bId)}`;

      if (type === 'INCOMPATIBLE') {
        const run = this.activeRun();
        if (run) {
          const shiftsA = new Set(
            run.assignments
              .filter((a) => a.staff_id === aId)
              .map((a) => `${a.shift_date}|${a.shift_type}`),
          );
          const conflictDates = run.assignments
            .filter((a) => a.staff_id === bId && shiftsA.has(`${a.shift_date}|${a.shift_type}`))
            .map((a) => a.shift_date)
            .sort();

          if (conflictDates.length > 0) {
            this.pendingRepairDate.set(conflictDates[0]);
            this.pendingRepairReason.set(
              `Incompatible pair ${label} shares ${conflictDates.length} shift(s) in Run #${run.id}.`,
            );
          }
        }
      }

      this.successMessage.set(
        type === 'INCOMPATIBLE'
          ? `Added incompatible pair: ${label}.`
          : `Added preferred night pair: ${label}.`,
      );
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  async onDeactivateRelation(rel: StaffRelationRead): Promise<void> {
    this.isBusy.set(true);
    this.clearMessages();
    try {
      await firstValueFrom(this.api.deactivateRelation(rel.id));
      this.relations.set(await firstValueFrom(this.api.listRelations(true)));
      const sep = rel.relation_type === 'INCOMPATIBLE' ? '≠' : '+';
      this.successMessage.set(
        `Removed pair rule: ${this.staffName(rel.staff_a_id)} ${sep} ${this.staffName(rel.staff_b_id)}.`,
      );
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  // =========================================================================
  // VACATIONS / ABSENCES & 1-CLICK SCHEDULE REPAIR
  // =========================================================================

  async onAddVacation(autoUpdateTable: boolean): Promise<void> {
    const staffId = this.vacStaffId();
    const start = this.vacStartDate();
    const end = this.vacEndDate();

    if (!staffId) {
      this.errorMessage.set('Select an employee for the vacation.');
      return;
    }
    if (!start || !end) {
      this.errorMessage.set('Select both start and end dates.');
      return;
    }
    if (end < start) {
      this.errorMessage.set('End date cannot be earlier than start date.');
      return;
    }

    this.isBusy.set(true);
    this.clearMessages();
    try {
      const created = await firstValueFrom(
        this.api.createAbsence({
          staff_id: staffId,
          start_date: start,
          end_date: end,
          absence_type: this.vacType(),
          notes: this.vacNotes().trim() || null,
        }),
      );

      this.absences.set(await firstValueFrom(this.api.listAbsences()));
      this.vacNotes.set('');

      const empName = this.staffName(created.staff_id);
      const run = this.activeRun();
      const overlaps = run !== null && this.doesRangeOverlapRun(start, end, run);

      if (autoUpdateTable && run && overlaps) {
        const repairFrom = this.computeRepairFrom(start, run);
        const repaired = await firstValueFrom(
          this.api.resolveSchedule(run.id, {
            from_date: repairFrom,
            time_limit_seconds: 10,
          }),
        );
        await this.refreshRunsAndSelect(repaired.id);
        this.closePanel();
        this.successMessage.set(
          `Saved ${empName}'s ${created.absence_type} (${start} → ${end}) and updated schedule into Draft #${repaired.id} from ${repairFrom}.`,
        );
      } else {
        if (run && overlaps) {
          const repairFrom = this.computeRepairFrom(start, run);
          this.pendingRepairDate.set(repairFrom);
          this.pendingRepairReason.set(
            `${empName} is marked ${created.absence_type} (${start} → ${end}), overlapping Run #${run.id}.`,
          );
        }
        this.successMessage.set(
          `Recorded ${created.absence_type} for ${empName} (${start} → ${end}).`,
        );
      }
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  async onDeleteVacation(ab: AbsenceRead): Promise<void> {
    this.isBusy.set(true);
    this.clearMessages();
    try {
      await firstValueFrom(this.api.deleteAbsence(ab.id));
      this.absences.set(await firstValueFrom(this.api.listAbsences()));

      const empName = this.staffName(ab.staff_id);
      const run = this.activeRun();
      if (run && this.doesRangeOverlapRun(ab.start_date, ab.end_date, run)) {
        const repairFrom = this.computeRepairFrom(ab.start_date, run);
        this.pendingRepairDate.set(repairFrom);
        this.pendingRepairReason.set(
          `Removed ${empName}'s ${ab.absence_type} (${ab.start_date} → ${ab.end_date}) inside Run #${run.id}.`,
        );
      }

      this.successMessage.set(
        `Deleted ${ab.absence_type} for ${empName} (${ab.start_date} → ${ab.end_date}).`,
      );
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  async onApplyPendingRepair(): Promise<void> {
    const fromDate = this.pendingRepairDate();
    if (!fromDate) return;
    this.resolveFromDate.set(fromDate);
    this.closePanel();
    await this.onResolveRun();
  }

  clearPendingRepair(): void {
    this.pendingRepairDate.set(null);
    this.pendingRepairReason.set(null);
  }

  // =========================================================================
  // SCHEDULE GENERATE / RE-SOLVE / PUBLISH
  // =========================================================================

  async onGenerateDraft(): Promise<void> {
    this.isBusy.set(true);
    this.clearMessages();
    try {
      const created = await firstValueFrom(
        this.api.generateSchedule({
          start_date: this.startDate(),
          end_date: this.endDate(),
          time_limit_seconds: 10,
        }),
      );
      await this.refreshRunsAndSelect(created.id);
      this.successMessage.set(
        `Draft #${created.id} generated (${created.solver_status ?? 'SOLVED'}).`,
      );
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  async onResolveRun(): Promise<void> {
    const run = this.activeRun();
    if (!run) return;

    this.isBusy.set(true);
    this.clearMessages();
    try {
      const fromDate = this.resolveFromDate();
      const repaired = await firstValueFrom(
        this.api.resolveSchedule(run.id, {
          from_date: fromDate,
          time_limit_seconds: 10,
        }),
      );
      await this.refreshRunsAndSelect(repaired.id);
      this.successMessage.set(
        `Repaired draft #${repaired.id} created from ${fromDate} onward.`,
      );
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  async onPublishRun(): Promise<void> {
    const run = this.activeRun();
    if (!run || run.status !== 'DRAFT') return;

    this.isBusy.set(true);
    this.clearMessages();
    try {
      const published = await firstValueFrom(this.api.publishSchedule(run.id));
      await this.refreshRunsAndSelect(published.id);
      await this.refreshCompensation();
      this.successMessage.set(
        `Schedule #${published.id} published. Queues, Night Turns, and RH Ledger updated.`,
      );
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  // =========================================================================
  // SHIFT SWAPS
  // =========================================================================

  onSelectAssignment(assignment: ShiftAssignmentRead): void {
    if (!this.isAdminUi()) return;
    this.closePanel();
    const current = this.selectedAssignment();
    if (
      current &&
      this.swapMode() === 'PERMUTATION' &&
      current.id !== assignment.id &&
      current.staff_id !== assignment.staff_id
    ) {
      this.pairedAssignment.set(assignment);
      return;
    }

    this.selectedAssignment.set(assignment);
    this.pairedAssignment.set(null);
    this.substituteStaffId.set(null);
    this.swapReason.set('');
  }

  setSwapMode(mode: 'SUBSTITUTION' | 'PERMUTATION'): void {
    this.swapMode.set(mode);
    this.pairedAssignment.set(null);
    this.substituteStaffId.set(null);
  }

  closeSwapDrawer(): void {
    this.selectedAssignment.set(null);
    this.pairedAssignment.set(null);
    this.substituteStaffId.set(null);
    this.swapReason.set('');
  }

  async submitSwap(): Promise<void> {
    const run = this.activeRun();
    const target = this.selectedAssignment();
    if (!run || !target) return;

    this.isBusy.set(true);
    this.clearMessages();
    try {
      if (this.swapMode() === 'SUBSTITUTION') {
        const subId = this.substituteStaffId();
        if (!subId) {
          this.errorMessage.set('Select a substitute staff member first.');
          return;
        }
        await firstValueFrom(
          this.api.recordSubstitution({
            assignment_id: target.id,
            to_staff_id: Number(subId),
            reason: this.swapReason().trim() || null,
          }),
        );
        this.successMessage.set('Substitution recorded and shift locked.');
      } else {
        const paired = this.pairedAssignment();
        if (!paired) {
          this.errorMessage.set('Click a second shift on the grid to complete the permutation.');
          return;
        }
        await firstValueFrom(
          this.api.recordPermutation({
            assignment_a_id: target.id,
            assignment_b_id: paired.id,
            reason: this.swapReason().trim() || null,
          }),
        );
        this.successMessage.set('1-for-1 Permutation recorded and both shifts locked.');
      }
      this.closeSwapDrawer();
      await this.selectRun(run.id);
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  // =========================================================================
  // TEMPLATE HELPERS
  // =========================================================================

  getCellAssignments(isoDate: string, shiftType: ShiftType): ShiftAssignmentRead[] {
    return this.assignmentGrid().get(`${isoDate}|${shiftType}`) ?? [];
  }

  staffName(staffId: number): string {
    return this.staffById().get(staffId)?.full_name ?? `Staff #${staffId}`;
  }

  staffRole(staffId: number): string {
    return this.staffById().get(staffId)?.role ?? 'MORNING';
  }

  couplePartnerName(staffId: number): string | null {
    for (const c of this.noonCouples()) {
      if (!c.is_active) continue;
      if (c.member_a_id === staffId && c.member_b_id !== null) {
        return this.staffName(c.member_b_id);
      }
      if (c.member_b_id === staffId) {
        return this.staffName(c.member_a_id);
      }
    }
    return null;
  }

  isAbsenceInActiveRun(ab: AbsenceRead): boolean {
    const run = this.activeRun();
    return run !== null && this.doesRangeOverlapRun(ab.start_date, ab.end_date, run);
  }

  violationClass(v: RuleViolation): string {
    if (v.tier === 0) return 'alert-critical';
    if (v.tier === 1) return 'alert-warning';
    return 'alert-info';
  }

  onRunSelectChange(event: Event): void {
    const val = Number((event.target as HTMLSelectElement).value);
    if (!Number.isNaN(val) && val > 0) {
      void this.selectRun(val);
    }
  }

  onHighlightStaffChange(event: Event): void {
    const raw = (event.target as HTMLSelectElement).value;
    this.highlightedStaffId.set(raw ? Number(raw) : null);
  }

  onNewStaffRoleChange(role: StaffRole): void {
    this.newStaffRole.set(role);
    if (role !== 'MORNING') {
      this.newStaffPartnerId.set(null);
    }
  }

  printSchedule(): void {
    window.print();
  }

  toggleWeekdayMorning(): void {
    this.showWeekdayMorning.update((v) => !v);
  }

  toggleAlerts(): void {
    this.showAlerts.update((v) => !v);
  }

  toggleFairnessSummary(): void {
    this.showFairnessSummary.update((v) => !v);
  }

  toggleHighlightStaff(staffId: number): void {
    this.highlightedStaffId.update((cur) => (cur === staffId ? null : staffId));
  }

  isSpecialOrSunday(col: CalendarColumn): boolean {
    return col.dayType !== 'WEEKDAY';
  }

  rowContainsHighlightedStaff(col: CalendarColumn): boolean {
    const targetId = this.highlightedStaffId();
    if (targetId === null) return false;

    const shifts: ShiftType[] =
      this.showWeekdayMorning() || this.isSpecialOrSunday(col)
        ? ['NOON', 'NIGHT', 'MORNING']
        : ['NOON', 'NIGHT'];

    for (const st of shifts) {
      if (this.getCellAssignments(col.isoDate, st).some((a) => a.staff_id === targetId)) {
        return true;
      }
    }
    if ((this.postNightRestByDate().get(col.isoDate) ?? []).includes(targetId)) {
      return true;
    }
    if ((this.absencesByDate().get(col.isoDate) ?? []).some((ab) => ab.staff_id === targetId)) {
      return true;
    }
    return false;
  }

  private doesRangeOverlapRun(
    start: string,
    end: string,
    run: ScheduleRunDetail,
  ): boolean {
    return start <= run.end_date && end >= run.start_date;
  }

  private computeRepairFrom(start: string, run: ScheduleRunDetail): string {
    if (start < run.start_date) return run.start_date;
    if (start > run.end_date) return run.end_date;
    return start;
  }

  private async refreshStaffAndCouples(): Promise<void> {
    const [staffList, coupleList, relationList] = await Promise.all([
      firstValueFrom(this.api.listStaff(false)),
      firstValueFrom(this.api.listNoonCouples(true)),
      firstValueFrom(this.api.listRelations(true)),
    ]);
    this.allStaff.set(staffList);
    this.noonCouples.set(coupleList);
    this.relations.set(relationList);
  }

  private async refreshRunsAndSelect(runId: number): Promise<void> {
    const runList = await firstValueFrom(this.api.listScheduleRuns());
    this.runs.set(runList);
    await this.selectRun(runId);
  }

  private clearMessages(): void {
    this.errorMessage.set(null);
    this.successMessage.set(null);
  }

  private toIsoDate(d: Date): string {
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, '0');
    const day = String(d.getDate()).padStart(2, '0');
    return `${y}-${m}-${day}`;
  }

  private extractError(err: unknown): string {
    if (err instanceof HttpErrorResponse) {
      const detail = err.error?.detail;
      if (typeof detail === 'string') return detail;
      return `API Error (${err.status}): ${err.statusText || 'Request failed'}`;
    }
    return 'Unexpected error communicating with the scheduler API.';
  }

  // =========================================================================
  // RH & HOLIDAY PAY COMPENSATION LEDGER
  // =========================================================================

  async onFilterCompensation(): Promise<void> {
    const start = this.compStartDate();
    const end = this.compEndDate();
    if (start && end && end < start) {
      this.errorMessage.set('End date cannot be earlier than start date.');
      return;
    }
    this.isBusy.set(true);
    this.clearMessages();
    try {
      await this.refreshCompensation();
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  async onUseActiveRunCompDates(): Promise<void> {
    const run = this.activeRun();
    if (!run) return;
    this.compStartDate.set(run.start_date);
    this.compEndDate.set(run.end_date);
    await this.onFilterCompensation();
  }

  async onClearCompDates(): Promise<void> {
    this.compStartDate.set('');
    this.compEndDate.set('');
    this.compStaffFilterId.set(null);
    this.compStatusFilter.set('ALL');
    this.compTypeFilter.set('ALL');
    await this.onFilterCompensation();
  }

  selectCompStaffFilter(staffId: number): void {
    this.compStaffFilterId.update((cur) => (cur === staffId ? null : staffId));
  }

  startSettleEntry(entry: CompensationRead): void {
    this.settlingEntryId.set(entry.id);
    this.settleNotes.set(entry.notes ?? '');
  }

  cancelSettleEntry(): void {
    this.settlingEntryId.set(null);
    this.settleNotes.set('');
  }

  async onConfirmSettle(entry: CompensationRead): Promise<void> {
    this.isBusy.set(true);
    this.clearMessages();
    try {
      await firstValueFrom(
        this.api.settleCompensation(entry.id, this.settleNotes().trim() || undefined),
      );
      this.settlingEntryId.set(null);
      this.settleNotes.set('');
      await this.refreshCompensation();
      this.successMessage.set(
        `Settled ${this.formatCompType(entry.compensation_type)} for ${this.staffName(entry.staff_id)} (${entry.shift_date}).`,
      );
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  formatUnits(raw: string | number): string {
    const num = Number(raw);
    if (Number.isNaN(num)) return String(raw);
    return Number.isInteger(num) ? String(num) : num.toFixed(2).replace(/0$/, '');
  }

  isPositive(raw: string): boolean {
    return (Number(raw) || 0) > 0;
  }

  formatCompType(type: CompensationType): string {
    return type === 'RH_DAY' ? 'RH Day' : 'Holiday Pay';
  }

  private async refreshCompensation(): Promise<void> {
    const [balances, entries] = await Promise.all([
      firstValueFrom(this.api.getCompensationBalances()),
      firstValueFrom(
        this.api.listCompensation(
          this.compStartDate() || undefined,
          this.compEndDate() || undefined,
        ),
      ),
    ]);
    this.compensationBalances.set(balances);
    this.compensationEntries.set(entries);
  }

  // =========================================================================
  // HOLIDAYS & CALENDAR DAY OVERRIDES
  // =========================================================================

  onCalDayTypeChange(type: DayType): void {
    this.calDayType.set(type);
    if (type !== 'SPECIAL_HOLIDAY') {
      this.calSpecialHolidayId.set(null);
    }
  }

  editCalendarDay(day: CalendarDayRead): void {
    this.calDate.set(day.calendar_date);
    this.calDayType.set(day.day_type);
    this.calSpecialHolidayId.set(day.special_holiday_id);
    this.calNotes.set(day.notes ?? '');
  }

  async onSaveCalendarDay(autoUpdateTable: boolean): Promise<void> {
    const calDate = this.calDate();
    const dayType = this.calDayType();
    const specialId = dayType === 'SPECIAL_HOLIDAY' ? this.calSpecialHolidayId() : null;

    if (!calDate) {
      this.errorMessage.set('Select a date before saving the calendar override.');
      return;
    }
    if (dayType === 'SPECIAL_HOLIDAY' && specialId === null) {
      this.errorMessage.set(
        this.specialHolidays().length === 0
          ? 'No special holidays are configured in the database yet.'
          : 'Select a special holiday from the list for this date.',
      );
      return;
    }

    this.isBusy.set(true);
    this.clearMessages();
    try {
      await firstValueFrom(
        this.api.upsertCalendarDay({
          calendar_date: calDate,
          day_type: dayType,
          special_holiday_id: specialId,
          notes: this.calNotes().trim() || null,
        }),
      );

      await this.refreshCalendarData();
      this.calNotes.set('');

      const label =
        dayType === 'SPECIAL_HOLIDAY'
          ? (this.specialHolidayName(specialId) ?? 'Special Holiday')
          : this.formatDayType(dayType);

      const run = this.activeRun();
      const overlaps = run !== null && this.isDateInActiveRun(calDate);

      if (autoUpdateTable && run && overlaps) {
        const repairFrom = this.computeRepairFrom(calDate, run);
        const repaired = await firstValueFrom(
          this.api.resolveSchedule(run.id, {
            from_date: repairFrom,
            time_limit_seconds: 10,
          }),
        );
        await this.refreshRunsAndSelect(repaired.id);
        this.closePanel();
        this.successMessage.set(
          `Marked ${calDate} as ${label} and updated schedule into Draft #${repaired.id} from ${repairFrom}.`,
        );
      } else {
        if (run && overlaps) {
          const repairFrom = this.computeRepairFrom(calDate, run);
          this.pendingRepairDate.set(repairFrom);
          this.pendingRepairReason.set(
            `${calDate} was updated to ${label}, overlapping Run #${run.id}.`,
          );
        }
        this.successMessage.set(`Saved calendar override: ${calDate} → ${label}.`);
      }
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  async onResetCalendarDay(day: CalendarDayRead): Promise<void> {
    const defaultType = this.defaultDayTypeFor(day.calendar_date);

    this.isBusy.set(true);
    this.clearMessages();
    try {
      await firstValueFrom(
        this.api.upsertCalendarDay({
          calendar_date: day.calendar_date,
          day_type: defaultType,
          special_holiday_id: null,
          notes: null,
        }),
      );
      await this.refreshCalendarData();

      const run = this.activeRun();
      if (run && this.isDateInActiveRun(day.calendar_date)) {
        const repairFrom = this.computeRepairFrom(day.calendar_date, run);
        this.pendingRepairDate.set(repairFrom);
        this.pendingRepairReason.set(
          `Reset ${day.calendar_date} back to ${this.formatDayType(defaultType)} inside Run #${run.id}.`,
        );
      }
      this.successMessage.set(
        `Reset ${day.calendar_date} back to ${this.formatDayType(defaultType)}.`,
      );
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  isDateInActiveRun(isoDate: string): boolean {
    const run = this.activeRun();
    return run !== null && isoDate >= run.start_date && isoDate <= run.end_date;
  }

  specialHolidayName(id: number | null): string | null {
    if (id === null) return null;
    return this.specialHolidays().find((h) => h.id === id)?.name ?? `Special #${id}`;
  }

  formatDayType(type: DayType): string {
    switch (type) {
      case 'NORMAL_HOLIDAY':
        return 'Normal Holiday';
      case 'SPECIAL_HOLIDAY':
        return 'Special Holiday';
      case 'SUNDAY':
        return 'Sunday';
      default:
        return 'Weekday';
    }
  }

  private defaultDayTypeFor(isoDate: string): DayType {
    const dt = new Date(`${isoDate}T00:00:00`);
    return dt.getDay() === 0 ? 'SUNDAY' : 'WEEKDAY';
  }

  private isDefaultCalendarDay(day: CalendarDayRead): boolean {
    return (
      day.day_type === this.defaultDayTypeFor(day.calendar_date) &&
      !day.special_holiday_id &&
      !day.notes
    );
  }

  private async loadCalendarPanel(): Promise<void> {
    try {
      await this.refreshCalendarData();
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    }
  }

  private async refreshCalendarData(): Promise<void> {
    const run = this.activeRun();
    const [specialList, allDays, runDays] = await Promise.all([
      firstValueFrom(this.api.listSpecialHolidays()),
      firstValueFrom(this.api.listCalendarDays()),
      run
        ? firstValueFrom(this.api.listCalendarDays(run.start_date, run.end_date))
        : Promise.resolve<CalendarDayRead[]>([]),
    ]);
    this.specialHolidays.set(specialList);
    this.allCalendarOverrides.set(allDays);
    if (run) {
      this.calendarDays.set(runDays);
    }
  }

  // =========================================================================
  // AUTHENTICATION, READ-ONLY TOGGLE & LOGIN AUDIT LOGS
  // =========================================================================

  toggleEmployeeViewPreview(): void {
    if (!this.auth.isAuthenticated()) return;
    const next = !this.previewEmployeeView();
    this.previewEmployeeView.set(next);
    if (next) {
      this.closePanel();
      this.closeSwapDrawer();
    }
  }

  openLoginModal(): void {
    this.closePanel();
    this.closeSwapDrawer();
    this.loginError.set(null);
    this.loginPassword.set('');
    this.showLoginModal.set(true);
  }

  closeLoginModal(): void {
    this.showLoginModal.set(false);
    this.loginPassword.set('');
    this.loginError.set(null);
  }

  async onSubmitLogin(): Promise<void> {
    const username = this.loginUsername().trim();
    const password = this.loginPassword();
    if (!username || !password) {
      this.loginError.set('Enter both username and password.');
      return;
    }

    this.loginBusy.set(true);
    this.loginError.set(null);
    this.clearMessages();
    try {
      await this.auth.login(username, password);
      this.loginPassword.set(''); // wipe secret from memory immediately
      this.showLoginModal.set(false);
      this.previewEmployeeView.set(false);

      const currentRunId = this.activeRun()?.id;
      await Promise.all([
        this.loadPublicData(currentRunId),
        this.loadAdminData(),
      ]);
      this.successMessage.set(`Signed in as ${this.auth.username()}.`);
    } catch (err) {
      this.loginPassword.set('');
      this.loginError.set(this.extractError(err));
    } finally {
      this.loginBusy.set(false);
    }
  }

  async onLogout(): Promise<void> {
    this.isBusy.set(true);
    this.clearMessages();
    try {
      await this.auth.logout();
      this.clearAdminDataLocally();
      await this.loadPublicData();
      this.successMessage.set('Signed out. Board switched to Employee Read-Only view.');
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  async onLogoutAllDevices(): Promise<void> {
    this.isBusy.set(true);
    this.clearMessages();
    try {
      await this.auth.logoutAllDevices();
      this.clearAdminDataLocally();
      await this.loadPublicData();
      this.successMessage.set('Revoked all active admin sessions.');
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  async onChangePassword(): Promise<void> {
    this.passwordChangeError.set(null);
    this.passwordChangeSuccess.set(null);

    const cur = this.currentPassword();
    const next = this.newPassword();
    const confirm = this.confirmNewPassword();

    if (!cur || !next) {
      this.passwordChangeError.set('Enter your current and new password.');
      return;
    }
    if (next.length < 12) {
      this.passwordChangeError.set('New password must be at least 12 characters.');
      return;
    }
    if (next !== confirm) {
      this.passwordChangeError.set('New passwords do not match.');
      return;
    }

    this.isBusy.set(true);
    try {
      await this.auth.changePassword(cur, next);
      this.currentPassword.set('');
      this.newPassword.set('');
      this.confirmNewPassword.set('');
      this.passwordChangeSuccess.set(
        'Password updated. All other active sessions have been signed out.',
      );
      await this.refreshAuthLogs();
    } catch (err) {
      this.currentPassword.set('');
      this.passwordChangeError.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  async refreshAuthLogs(): Promise<void> {
    if (!this.auth.isAuthenticated()) return;
    try {
      const logs = await firstValueFrom(this.auth.listAuditLogs(150, 0));
      this.authLogs.set(logs);
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    }
  }

  formatAuthEvent(event: AuthEventType): string {
    switch (event) {
      case 'LOGIN_SUCCESS':
        return 'Login OK';
      case 'LOGIN_FAILED':
        return 'Failed Login';
      case 'LOGIN_LOCKED':
        return 'Locked Out';
      case 'LOGOUT':
        return 'Sign Out';
      case 'SESSION_REVOKED':
        return 'Sessions Revoked';
      case 'PASSWORD_CHANGED':
        return 'Password Changed';
    }
  }

  formatTimestamp(iso: string): string {
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return iso;
    return dt.toLocaleString(undefined, {
      year: 'numeric',
      month: 'short',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
  }
}