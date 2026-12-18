import { Routes } from '@angular/router';
import { ScheduleBoardComponent } from './features/schedule/schedule-board.component';

export const routes: Routes = [
  { path: '', redirectTo: 'schedule', pathMatch: 'full' },
  { path: 'schedule', component: ScheduleBoardComponent },
];