import { Component, OnInit, inject, signal } from '@angular/core';
import { RouterLink, RouterLinkActive, RouterOutlet } from '@angular/router';
import { firstValueFrom } from 'rxjs';
import { LabApiService } from './core/services/lab-api.service';

@Component({
  selector: 'app-root',
  standalone: true,
  imports: [RouterOutlet, RouterLink, RouterLinkActive],
  template: `
    <div class="app-shell">
      <header class="topbar">
        <div class="brand">
          <span class="brand-dot"></span>
          <div>
            <h1>Clinical Lab Shift Scheduler</h1>
            <small>CP-SAT Automated Roster Manager</small>
          </div>
        </div>

        <nav class="nav-links">
          <a routerLink="/schedule" routerLinkActive="active">Schedule Board</a>
        </nav>

        <div class="health-pill" [class.health-ok]="apiOnline()">
          {{ apiOnline() ? 'API & DB Connected' : 'API Offline' }}
        </div>
      </header>

      <main class="main-content">
        <router-outlet />
      </main>
    </div>
  `,
  styles: `
    :host {
      display: block;
      min-height: 100vh;
      background: #f1f5f9;
      color: #0f172a;
      font-family: Inter, system-ui, -apple-system, sans-serif;
    }
    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 0.85rem 1.5rem;
      background: #0f172a;
      color: #f8fafc;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 0.7rem;
    }
    .brand-dot {
      width: 12px;
      height: 12px;
      border-radius: 50%;
      background: #14b8a6;
    }
    .brand h1 {
      margin: 0;
      font-size: 1rem;
      font-weight: 700;
    }
    .brand small {
      color: #94a3b8;
      font-size: 0.75rem;
    }
    .nav-links a {
      color: #cbd5e1;
      text-decoration: none;
      padding: 0.4rem 0.8rem;
      border-radius: 8px;
      font-size: 0.875rem;
      font-weight: 600;
    }
    .nav-links a.active {
      background: #1e293b;
      color: #ffffff;
    }
    .health-pill {
      font-size: 0.75rem;
      font-weight: 600;
      padding: 0.3rem 0.65rem;
      border-radius: 999px;
      background: #7f1d1d;
      color: #fecaca;
    }
    .health-pill.health-ok {
      background: #064e3b;
      color: #a7f3d0;
    }
    .main-content {
      padding: 1.25rem 1.5rem 5rem;
      max-width: 1600px;
      margin: 0 auto;
    }
  `,
})
export class App implements OnInit {
  private readonly api = inject(LabApiService);
  readonly apiOnline = signal<boolean>(false);

  async ngOnInit(): Promise<void> {
    try {
      const res = await firstValueFrom(this.api.getHealth());
      this.apiOnline.set(res.status === 'ok');
    } catch {
      this.apiOnline.set(false);
    }
  }
}