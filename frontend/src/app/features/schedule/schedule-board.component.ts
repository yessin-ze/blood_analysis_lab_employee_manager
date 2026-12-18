import { CommonModule } from '@angular/common';
import { HttpErrorResponse } from '@angular/common/http';
import { Component, OnInit, computed, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { firstValueFrom } from 'rxjs';
import {
  AbsenceRead,
  CalendarDayRead,
  DayType,
  RuleViolation,
  ScheduleRunDetail,
  ScheduleRunSummary,
  ShiftAssignmentRead,
  ShiftType,
  StaffRead,
} from '../../core/models/api.models';
import { LabApiService } from '../../core/services/lab-api.service';

interface CalendarColumn {
  isoDate: string;
  weekdayShort: string;
  dayNumber: string;
  monthShort: string;
  dayType: DayType;
  holidayNote: string | null;
}

@Component({
  selector: 'app-schedule-board',
  standalone: true,
  imports: [CommonModule, FormsModule],
  templateUrl: './schedule-board.component.html',
  styleUrl: './schedule-board.component.css',
})
export class ScheduleBoardComponent implements OnInit {
  private readonly api = inject(LabApiService);

  readonly shiftRows: readonly ShiftType[] = ['MORNING', 'NOON', 'NIGHT'];

  // Loaded data signals
  readonly staff = signal<StaffRead[]>([]);
  readonly runs = signal<ScheduleRunSummary[]>([]);
  readonly activeRun = signal<ScheduleRunDetail | null>(null);
  readonly calendarDays = signal<CalendarDayRead[]>([]);
  readonly absences = signal<AbsenceRead[]>([]);

  // Form & UI state signals
  readonly startDate = signal<string>('2026-12-14');
  readonly endDate = signal<string>('2026-12-27');
  readonly resolveFromDate = signal<string>('2026-12-21');
  readonly highlightedStaffId = signal<number | null>(null);

  readonly isLoading = signal<boolean>(false);
  readonly isBusy = signal<boolean>(false);
  readonly errorMessage = signal<string | null>(null);
  readonly successMessage = signal<string | null>(null);

  // Swap drawer state
  readonly selectedAssignment = signal<ShiftAssignmentRead | null>(null);
  readonly swapMode = signal<'SUBSTITUTION' | 'PERMUTATION'>('SUBSTITUTION');
  readonly substituteStaffId = signal<number | null>(null);
  readonly pairedAssignment = signal<ShiftAssignmentRead | null>(null);
  readonly swapReason = signal<string>('');

  // Derived lookups
  readonly staffById = computed(() => {
    const map = new Map<number, StaffRead>();
    for (const s of this.staff()) {
      map.set(s.id, s);
    }
    return map;
  });

  readonly calendarDayMap = computed(() => {
    const map = new Map<string, CalendarDayRead>();
    for (const d of this.calendarDays()) {
      map.set(d.calendar_date, d);
    }
    return map;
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
  readonly eligibleSubstitutes = computed(() => {
    const target = this.selectedAssignment();
    if (!target) return [];

    return this.staff().filter((member) => {
      if (member.id === target.staff_id) return false;
      if (member.role === 'NIGHT' && target.shift_type !== 'NIGHT') return false;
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
      const [staffList, runList] = await Promise.all([
        firstValueFrom(this.api.listStaff(true)),
        firstValueFrom(this.api.listScheduleRuns()),
      ]);
      this.staff.set(staffList);
      this.runs.set(runList);

      if (runList.length > 0) {
        await this.selectRun(runList[0].id);
      }
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isLoading.set(false);
    }
  }

  async selectRun(runId: number): Promise<void> {
    this.isLoading.set(true);
    this.clearMessages();
    this.closeSwapDrawer();
    try {
      const detail = await firstValueFrom(this.api.getScheduleRun(runId));
      this.activeRun.set(detail);
      this.startDate.set(detail.start_date);
      this.endDate.set(detail.end_date);
      this.resolveFromDate.set(detail.start_date);

      const [days, abs] = await Promise.all([
        firstValueFrom(this.api.listCalendarDays(detail.start_date, detail.end_date)),
        firstValueFrom(this.api.listAbsences(detail.start_date, detail.end_date)),
      ]);
      this.calendarDays.set(days);
      this.absences.set(abs);
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isLoading.set(false);
    }
  }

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
      const repaired = await firstValueFrom(
        this.api.resolveSchedule(run.id, {
          from_date: this.resolveFromDate(),
          time_limit_seconds: 10,
        }),
      );
      await this.refreshRunsAndSelect(repaired.id);
      this.successMessage.set(
        `Repaired draft #${repaired.id} created from ${this.resolveFromDate()} onward.`,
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
      this.successMessage.set(
        `Schedule #${published.id} published. Queues, Night Turns, and RH Ledger updated.`,
      );
    } catch (err) {
      this.errorMessage.set(this.extractError(err));
    } finally {
      this.isBusy.set(false);
    }
  }

  onSelectAssignment(assignment: ShiftAssignmentRead): void {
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

  getCellAssignments(isoDate: string, shiftType: ShiftType): ShiftAssignmentRead[] {
    return this.assignmentGrid().get(`${isoDate}|${shiftType}`) ?? [];
  }

  staffName(staffId: number): string {
    return this.staffById().get(staffId)?.full_name ?? `Staff #${staffId}`;
  }

  staffRole(staffId: number): string {
    return this.staffById().get(staffId)?.role ?? 'MORNING';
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
}