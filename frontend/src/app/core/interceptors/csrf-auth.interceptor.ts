import { HttpErrorResponse, HttpInterceptorFn } from '@angular/common/http';
import { inject } from '@angular/core';
import { catchError, throwError } from 'rxjs';

import { AuthService } from '../services/auth.service';

const STATE_CHANGING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);
const CREDENTIAL_CHECK_PATHS = new Set([
  '/api/v1/auth/login',
  '/api/v1/auth/change-password',
]);

export const csrfAuthInterceptor: HttpInterceptorFn = (req, next) => {
  // Only attach cookies & CSRF tokens to same-origin /api/ requests
  if (!req.url.startsWith('/api/')) {
    return next(req);
  }

  const auth = inject(AuthService);
  let headers = req.headers;

  if (STATE_CHANGING_METHODS.has(req.method.toUpperCase())) {
    const token = auth.csrfToken();
    if (token) {
      headers = headers.set('X-CSRF-Token', token);
    }
  }

  const secureReq = req.clone({
    withCredentials: true,
    headers,
  });

  return next(secureReq).pipe(
    catchError((err: unknown) => {
      // Session expired or revoked server-side -> drop UI back to read-only immediately
      if (
        err instanceof HttpErrorResponse &&
        err.status === 401 &&
        !CREDENTIAL_CHECK_PATHS.has(req.url)
      ) {
        auth.clearSessionLocally();
      }
      return throwError(() => err);
    }),
  );
};
