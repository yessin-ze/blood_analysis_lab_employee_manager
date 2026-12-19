import { HttpClient, HttpParams } from '@angular/common/http';
import { Injectable, computed, inject, signal } from '@angular/core';
import { Observable, firstValueFrom } from 'rxjs';

import {
  AuthAuditLogRead,
  AuthStatusResponse,
  ChangePasswordRequest,
  LoginRequest,
} from '../models/api.models';

@Injectable({ providedIn: 'root' })
export class AuthService {
  private readonly http = inject(HttpClient);
  private readonly baseUrl = '/api/v1/auth';

  // Strictly in-memory signals (never persisted to localStorage/sessionStorage)
  private readonly _authenticated = signal<boolean>(false);
  private readonly _username = signal<string | null>(null);
  private readonly _csrfToken = signal<string | null>(null);
  private readonly _initialized = signal<boolean>(false);

  readonly isAuthenticated = this._authenticated.asReadonly();
  readonly username = this._username.asReadonly();
  readonly csrfToken = this._csrfToken.asReadonly();
  readonly initialized = this._initialized.asReadonly();
  readonly displayName = computed(() => this._username() ?? 'Employee (Read-Only)');

  async checkSession(): Promise<boolean> {
    try {
      const res = await firstValueFrom(
        this.http.get<AuthStatusResponse>(`${this.baseUrl}/me`),
      );
      this.applyStatus(res);
      return res.authenticated;
    } catch {
      this.clearSessionLocally();
      return false;
    } finally {
      this._initialized.set(true);
    }
  }

  async login(username: string, password: string): Promise<AuthStatusResponse> {
    const payload: LoginRequest = { username: username.trim(), password };
    const res = await firstValueFrom(
      this.http.post<AuthStatusResponse>(`${this.baseUrl}/login`, payload),
    );
    this.applyStatus(res);
    return res;
  }

  async logout(): Promise<void> {
    try {
      await firstValueFrom(this.http.post<void>(`${this.baseUrl}/logout`, {}));
    } finally {
      this.clearSessionLocally();
    }
  }

  async logoutAllDevices(): Promise<void> {
    try {
      await firstValueFrom(
        this.http.post<void>(`${this.baseUrl}/logout-all`, {}),
      );
    } finally {
      this.clearSessionLocally();
    }
  }

  async changePassword(
    currentPassword: string,
    newPassword: string,
  ): Promise<void> {
    const payload: ChangePasswordRequest = {
      current_password: currentPassword,
      new_password: newPassword,
    };
    await firstValueFrom(
      this.http.post<void>(`${this.baseUrl}/change-password`, payload),
    );
  }

  listAuditLogs(limit = 150, offset = 0): Observable<AuthAuditLogRead[]> {
    const params = new HttpParams()
      .set('limit', String(limit))
      .set('offset', String(offset));
    return this.http.get<AuthAuditLogRead[]>(`${this.baseUrl}/logs`, { params });
  }

  clearSessionLocally(): void {
    this._authenticated.set(false);
    this._username.set(null);
    this._csrfToken.set(null);
  }

  private applyStatus(res: AuthStatusResponse): void {
    if (res.authenticated && res.csrf_token) {
      this._authenticated.set(true);
      this._username.set(res.username);
      this._csrfToken.set(res.csrf_token);
    } else {
      this.clearSessionLocally();
    }
  }
}
