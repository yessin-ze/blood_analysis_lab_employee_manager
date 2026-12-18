import { HttpClient, HttpParams } from '@angular/common/http';
import { Injectable, inject } from '@angular/core';
import { Observable } from 'rxjs';
import {
  AbsenceCreate,
  AbsenceRead,
  CalendarDayRead,
  CalendarDayUpsert,
  CompensationRead,
  HealthStatus,
  LabSettingsRead,
  NoonCoupleCreate,
  NoonCoupleRead,
  PermutationCreate,
  ScheduleGenerateRequest,
  ScheduleResolveRequest,
  ScheduleRunDetail,
  ScheduleRunSummary,
  ShiftSwapRead,
  SpecialHolidayRead,
  StaffCompensationBalance,
  StaffCreate,
  StaffRead,
  StaffRelationCreate,
  StaffRelationRead,
  StaffRole,
  StaffUpdate,
  SubstitutionCreate,
} from '../models/api.models';

@Injectable({ providedIn: 'root' })
export class LabApiService {
  private readonly http = inject(HttpClient);
  private readonly api = '/api/v1';

  // --- Health ---
  getHealth(): Observable<HealthStatus> {
    return this.http.get<HealthStatus>('/health');
  }

  // --- Staff, Couples & Relations ---
  listStaff(activeOnly = true, role?: StaffRole): Observable<StaffRead[]> {
    let params = new HttpParams().set('active_only', activeOnly);
    if (role) {
      params = params.set('role', role);
    }
    return this.http.get<StaffRead[]>(`${this.api}/staff`, { params });
  }

  createStaff(payload: StaffCreate): Observable<StaffRead> {
    return this.http.post<StaffRead>(`${this.api}/staff`, payload);
  }

  updateStaff(staffId: number, payload: StaffUpdate): Observable<StaffRead> {
    return this.http.patch<StaffRead>(`${this.api}/staff/${staffId}`, payload);
  }

  listNoonCouples(activeOnly = true): Observable<NoonCoupleRead[]> {
    return this.http.get<NoonCoupleRead[]>(`${this.api}/staff/couples`, {
      params: new HttpParams().set('active_only', activeOnly),
    });
  }

  createNoonCouple(payload: NoonCoupleCreate): Observable<NoonCoupleRead> {
    return this.http.post<NoonCoupleRead>(`${this.api}/staff/couples`, payload);
  }

  deactivateNoonCouple(coupleId: number): Observable<void> {
    return this.http.delete<void>(`${this.api}/staff/couples/${coupleId}`);
  }

  listRelations(activeOnly = true): Observable<StaffRelationRead[]> {
    return this.http.get<StaffRelationRead[]>(`${this.api}/staff/relations`, {
      params: new HttpParams().set('active_only', activeOnly),
    });
  }

  createRelation(payload: StaffRelationCreate): Observable<StaffRelationRead> {
    return this.http.post<StaffRelationRead>(`${this.api}/staff/relations`, payload);
  }

  deactivateRelation(relationId: number): Observable<void> {
    return this.http.delete<void>(`${this.api}/staff/relations/${relationId}`);
  }

  // --- Absences & Calendar ---
  listAbsences(startDate?: string, endDate?: string): Observable<AbsenceRead[]> {
    let params = new HttpParams();
    if (startDate) params = params.set('start_date', startDate);
    if (endDate) params = params.set('end_date', endDate);
    return this.http.get<AbsenceRead[]>(`${this.api}/absences`, { params });
  }

  createAbsence(payload: AbsenceCreate): Observable<AbsenceRead> {
    return this.http.post<AbsenceRead>(`${this.api}/absences`, payload);
  }

  deleteAbsence(absenceId: number): Observable<void> {
    return this.http.delete<void>(`${this.api}/absences/${absenceId}`);
  }

  listSpecialHolidays(): Observable<SpecialHolidayRead[]> {
    return this.http.get<SpecialHolidayRead[]>(`${this.api}/calendar/special-holidays`);
  }

  listCalendarDays(startDate?: string, endDate?: string): Observable<CalendarDayRead[]> {
    let params = new HttpParams();
    if (startDate) params = params.set('start_date', startDate);
    if (endDate) params = params.set('end_date', endDate);
    return this.http.get<CalendarDayRead[]>(`${this.api}/calendar/days`, { params });
  }

  upsertCalendarDay(payload: CalendarDayUpsert): Observable<CalendarDayRead> {
    return this.http.put<CalendarDayRead>(`${this.api}/calendar/days`, payload);
  }

  // --- Schedules & Settings ---
  getLabSettings(): Observable<LabSettingsRead> {
    return this.http.get<LabSettingsRead>(`${this.api}/schedules/settings`);
  }

  listScheduleRuns(): Observable<ScheduleRunSummary[]> {
    return this.http.get<ScheduleRunSummary[]>(`${this.api}/schedules`);
  }

  getScheduleRun(runId: number): Observable<ScheduleRunDetail> {
    return this.http.get<ScheduleRunDetail>(`${this.api}/schedules/${runId}`);
  }

  generateSchedule(payload: ScheduleGenerateRequest): Observable<ScheduleRunDetail> {
    return this.http.post<ScheduleRunDetail>(`${this.api}/schedules/generate`, payload);
  }

  resolveSchedule(
    runId: number,
    payload: ScheduleResolveRequest,
  ): Observable<ScheduleRunDetail> {
    return this.http.post<ScheduleRunDetail>(
      `${this.api}/schedules/${runId}/resolve`,
      payload,
    );
  }

  publishSchedule(runId: number): Observable<ScheduleRunDetail> {
    return this.http.post<ScheduleRunDetail>(`${this.api}/schedules/${runId}/publish`, {});
  }

  // --- Swaps ---
  listSwaps(): Observable<ShiftSwapRead[]> {
    return this.http.get<ShiftSwapRead[]>(`${this.api}/swaps`);
  }

  recordSubstitution(payload: SubstitutionCreate): Observable<ShiftSwapRead> {
    return this.http.post<ShiftSwapRead>(`${this.api}/swaps/substitution`, payload);
  }

  recordPermutation(payload: PermutationCreate): Observable<ShiftSwapRead> {
    return this.http.post<ShiftSwapRead>(`${this.api}/swaps/permutation`, payload);
  }

  // --- Compensation ---
  listCompensation(startDate?: string, endDate?: string): Observable<CompensationRead[]> {
    let params = new HttpParams();
    if (startDate) params = params.set('start_date', startDate);
    if (endDate) params = params.set('end_date', endDate);
    return this.http.get<CompensationRead[]>(`${this.api}/compensation`, { params });
  }

  getCompensationBalances(): Observable<StaffCompensationBalance[]> {
    return this.http.get<StaffCompensationBalance[]>(`${this.api}/compensation/balances`);
  }

  settleCompensation(entryId: number, notes?: string): Observable<CompensationRead> {
    return this.http.post<CompensationRead>(`${this.api}/compensation/${entryId}/settle`, {
      notes: notes ?? null,
    });
  }

  getCompensationCsvUrl(startDate?: string, endDate?: string): string {
    const query = new URLSearchParams();
    if (startDate) query.set('start_date', startDate);
    if (endDate) query.set('end_date', endDate);
    const qs = query.toString();
    return qs ? `${this.api}/compensation/export.csv?${qs}` : `${this.api}/compensation/export.csv`;
  }
}