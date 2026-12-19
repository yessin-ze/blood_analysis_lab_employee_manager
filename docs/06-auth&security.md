# 06 — Authentication, Access Control & LAN Security Architecture

This document details the security architecture of the **Blood Analysis Lab Employee Manager** for an on-premises, LAN-hosted medical laboratory deployment with no dedicated IT department. The design aligns with **OWASP ASVS / Session Management** and **NIST SP 800-63B** guidelines.

> Related documentation: `docs/03` (Scheduling engine), [`docs/05-UI.md`](05-UI.md) (Frontend UI architecture).

---

## 1. Threat Model & Security Goals

The application runs on a single lab host accessible over the local network so employees can view published shift schedules from lab PCs or phones, while only the lab secretary (admin) can edit schedules, personnel, absences, and payroll.

| Threat Vector | Risk in a Medical Lab LAN | Mitigation Implemented |
| --- | --- | --- |
| **Broken Access Control on `GET` Routes** | Unauthenticated LAN users reading sick-leave notes, interpersonal conflicts (`StaffRelation`), draft schedules, or RH/payroll ledgers | Strict least-privilege RBAC; public access allow-listed to `PUBLISHED` schedules, staff names/roles, calendar days, and note-stripped absences |
| **Credential Sniffing on Shared Wi-Fi** | Cleartext HTTP leaking admin passwords or session cookies on the lab Wi-Fi | Mandatory LAN HTTPS (TLS 1.2/1.3) via Nginx, HTTP→HTTPS `301` redirect, `COOKIE_SECURE=true` |
| **XSS Token Theft & Unrevocable JWTs** | Storing bearer tokens in `localStorage` allows script theft and prevents instant server-side sign-out | Opaque 256-bit random session tokens in `HttpOnly; Secure; SameSite=Strict` cookies; only SHA-256 hashes stored in PostgreSQL |
| **Cross-Site Request Forgery (CSRF)** | Malicious web page triggering state-changing admin requests using the browser's session cookie | **Synchronizer Token Pattern** (`X-CSRF-Token` tied to DB session, held in Angular memory only) + `SameSite=Strict` |
| **Online Brute-Force & Credential Stuffing** | Automated guessing of the secretary password from any device on the LAN | Dual-layer defense: Nginx edge `limit_req` (`5r/m`, `burst=3`) + DB sliding-window lockout (`5` fails/15m per IP, `10` fails/15m per account) |
| **Username Enumeration & Password DoS** | Timing differences revealing valid usernames, or giant passwords exhausting CPU/RAM | Constant-time dummy Argon2id verification on unknown users; `128`-char password cap; uniform `"Invalid credentials."` error |
| **Session Fixation & Walk-Away Exposure** | Reusing pre-login tokens or leaving the secretary workstation unlocked | Fresh session + CSRF tokens minted on every login; `30`-minute idle timeout + `12`-hour absolute expiration; `Cache-Control: no-store` |
| **Unmonitored Intrusion Attempts** | No visibility into failed login spikes or unauthorized access attempts | Append-only `auth_audit_logs` table (no `PATCH`/`DELETE` endpoints) surfaced in the Admin Security drawer |
| **Log Injection & CSV Formula Injection** | Malicious `User-Agent`/headers forging log lines, or notes executing Excel macros on CSV export | CR/LF stripping + length capping (`sanitize_log_field`); CSV cell formula prefix sanitization recommended on export |

---

## 2. Backend Authentication Architecture (`backend/`)

### 2.1 Core Security Modules

| File | Responsibility |
| --- | --- |
| `app/models/auth.py` | SQLAlchemy models (`AdminUser`, `AdminSession`, `AuthAuditLog`, `AuthEventType`), registered in `app/models/__init__.py` and migrated via Alembic |
| `app/core/security.py` | Argon2id password hashing/verification, SHA-256 token hashing, timing-safe comparison, proxy-aware client IP extraction, log sanitization, sliding-window lockout |
| `app/api/deps.py` | Fail-closed FastAPI dependencies (`get_optional_admin_session`, `require_admin_session`, `require_admin`) enforcing session validity, timeouts, and CSRF |
| `app/api/v1/auth.py` | Auth lifecycle and read-only audit endpoints mounted under `/api/v1/auth` |
| `app/main.py` | Production OpenAPI docs toggle (`ENABLE_API_DOCS`), strict CORS allow-list, `no-store` cache headers for `/auth` and `/compensation` |
| `scripts/create_admin.py` | Interactive `getpass` CLI bootstrap so plaintext passwords never enter Git, `.env`, shell history, or `ps aux` |

### 2.2 Cryptographic & Session Parameters

- **Password Hashing (`argon2-cffi` — Argon2id):**
  - `time_cost = 3`, `memory_cost = 65536` (64 MiB), `parallelism = 4`, `hash_len = 32`, `salt_len = 16`.
  - Transparently upgrades legacy hashes via `check_needs_rehash()` on successful login.
  - Password length policy: minimum `12` characters, maximum `128` characters.
- **Session Cookies (`lab_admin_session`):**
  - Token entropy: `secrets.token_urlsafe(32)` (256 bits).
  - Storage: `SHA-256` hex digest persisted in `admin_sessions.token_hash` (a read-only DB dump cannot be replayed).
  - Cookie flags: `HttpOnly`, `Secure` (`COOKIE_SECURE=true`), `SameSite=Strict`, `Path=/api`.
  - Expiration: `30` minutes idle (`SESSION_IDLE_MINUTES`, refreshed at most once per 60s to throttle DB writes) and `12` hours absolute (`SESSION_ABSOLUTE_HOURS`).
- **CSRF Protection:**
  - `require_admin_session` enforces `X-CSRF-Token` on all `POST`, `PUT`, `PATCH`, and `DELETE` requests using `hmac.compare_digest()` against `admin_sessions.csrf_token`.
- **Client IP Resolution (`TRUST_PROXY_HEADERS=true`):**
  - Trusts `X-Real-IP` only because backend port `8000` is unexposed outside Docker's internal network and Nginx unconditionally overwrites `X-Real-IP` with `$remote_addr`.

### 2.3 Auth & Audit API Endpoints (`/api/v1/auth`)

| Method & Route | Guard | Behavior |
| --- | --- | --- |
| `GET /auth/me` | Optional session | Returns `{ authenticated, username, csrf_token }`; never fails with `401` |
| `POST /auth/login` | Public + Rate/Lockout | Validates lockout + Argon2id, mints fresh session + CSRF token, sets `HttpOnly` cookie, logs `LOGIN_SUCCESS` / `LOGIN_FAILED` / `LOGIN_LOCKED` |
| `POST /auth/logout` | Admin + CSRF | Revokes current session (`revoked_at`), clears cookie, logs `LOGOUT` |
| `POST /auth/logout-all` | Admin + CSRF | Revokes all active sessions for the admin user, clears cookie, logs `SESSION_REVOKED` |
| `POST /auth/change-password` | Admin + CSRF | Verifies current password, hashes new password, revokes all **other** active sessions immediately, logs `PASSWORD_CHANGED` |
| `GET /auth/logs` | Admin | Returns reverse-chronological, paginated (`limit <= 500`) rows from `auth_audit_logs` |

### 2.4 Append-Only Audit Log Schema (`auth_audit_logs`)

Records `event_type` (`LOGIN_SUCCESS`, `LOGIN_FAILED`, `LOGIN_LOCKED`, `LOGOUT`, `SESSION_REVOKED`, `PASSWORD_CHANGED`), `admin_user_id`, `username_attempted`, `ip_address`, `user_agent` (sanitized), `failure_reason` (`unknown_user`, `inactive_user`, `bad_password`, `ip_rate_limit`, `account_rate_limit`), and UTC `created_at`. Indexed on `(ip_address, created_at)` and `(username_attempted, created_at)` to power fast sliding-window lockouts.

---

## 3. Least-Privilege Access Control Matrix

Routers containing strictly private HR data (`compensation`, `swaps`) apply `dependencies=[Depends(require_admin)]` at the **router level** (fail-closed by default). Publicly readable endpoints strip sensitive fields via Pydantic `.model_copy()` without mutating SQLAlchemy ORM instances.

| Endpoint Group | Unauthenticated LAN Employee | Authenticated Admin (`require_admin` + CSRF on writes) |
| --- | --- | --- |
| `GET /schedules` | `PUBLISHED` runs only | All runs (`DRAFT`, `PUBLISHED`, `ARCHIVED`) |
| `GET /schedules/{id}` | `PUBLISHED` only (`404` on drafts to prevent ID enumeration); `relaxed_rules_json` stripped to `[]` | Full run detail including solver conflict alerts |
| `POST /schedules/generate`, `/{id}/resolve`, `/{id}/publish` | Blocked (`401`) | Allowed |
| `GET/PATCH /schedules/settings` | Blocked (`401`) | Allowed |
| `GET /staff` | Allowed (names & roles required to render matrix) | Allowed |
| `POST /staff`, `PATCH /staff/{id}` | Blocked (`401`) | Allowed |
| `GET/POST/DELETE /staff/couples` & `/staff/relations` | **Blocked (`401`)** (protects interpersonal conflicts) | Allowed |
| `GET /absences` | Allowed with `notes` stripped to `null` | Full records including HR/medical notes |
| `POST/DELETE /absences` | Blocked (`401`) | Allowed |
| `GET /calendar/days` | Allowed (holiday matrix shading) | Allowed |
| `PUT /calendar/days`, `GET/POST /calendar/special-holidays` | Blocked (`401`) | Allowed |
| `GET/POST /swaps/*` | **Blocked (`401`)** (router-level guard) | Allowed |
| `GET/POST /compensation/*` & `/export.csv` | **Blocked (`401`)** (router-level guard) | Allowed |
| `GET /auth/logs` | **Blocked (`401`)** | Read-only |

---

## 4. Frontend Security Layer (`frontend/`)

- **`AuthService` (`frontend/src/app/core/services/auth.service.ts`):**
  - Stores `isAuthenticated`, `username`, and `csrfToken` strictly in private Angular signals in RAM—**zero writes** to `localStorage`, `sessionStorage`, or non-HttpOnly cookies.
  - Exposes `checkSession()`, `login()`, `logout()`, `logoutAllDevices()`, `changePassword()`, and `listAuditLogs()`.
- **`csrfAuthInterceptor` (`frontend/src/app/core/interceptors/csrf-auth.interceptor.ts`):**
  - Scoped exclusively to same-origin `/api/` URLs; registered via `provideHttpClient(withInterceptors([csrfAuthInterceptor]))` in `app.config.ts`.
  - Sets `withCredentials: true` and injects `X-CSRF-Token` on `POST`, `PUT`, `PATCH`, and `DELETE`.
  - On any unexpected `401` (excluding `/auth/login` and `/auth/change-password`), immediately clears local auth state so expired or revoked sessions snap back to read-only view.
- **Least-Privilege Hydration & UI Gating (`ScheduleBoardComponent`):**
  - Splits startup into `loadPublicData()` (always runs) and `loadAdminData()` (runs only when `auth.checkSession()` returns `true`), preventing `401` noise for employees.
  - Signing out or revoking sessions invokes `clearAdminDataLocally()`, wiping `noonCouples`, `relations`, `compensation*`, `authLogs`, and draft state from client memory.
  - **Employee View Toggle (`previewEmployeeView` / `isAdminUi`):** Lets signed-in admins preview the read-only board (disabling shift chips, swap drawer, and admin panels) without signing out.
  - **Login Modal & Security Drawer:** Clears password signals immediately after submission or error; surfaces reverse-chronological login logs with red/amber highlighting for `LOGIN_FAILED` and `LOGIN_LOCKED`, event filtering, password rotation, and **Sign Out All Devices**.

---

## 5. Network Isolation, Nginx Edge & Local LAN PKI

### 5.1 Container & Network Boundaries (`docker-compose.yml`)

- **`db` (PostgreSQL 16)** and **`backend` (FastAPI):** Attached strictly to Docker's internal bridge network with **no published host ports**.
- **`frontend` (Nginx 1.27):** The sole LAN entry point (`80:80` redirecting `301` to `443:443`), mounting only `./deploy/certs/server` as read-only (`:ro`).
- **Production Backend Env Defaults:** `COOKIE_SECURE=true`, `TRUST_PROXY_HEADERS=true`, `ENABLE_API_DOCS=false`, `SESSION_IDLE_MINUTES=30`, `SESSION_ABSOLUTE_HOURS=12`.

### 5.2 Nginx Edge Hardening (`frontend/nginx.conf`)

- TLS 1.2 & TLS 1.3 with modern AEAD ciphers, `ssl_session_tickets off`, `server_tokens off`, and `client_max_body_size 1m`.
- Edge rate limit on `location = /api/v1/auth/login`: `limit_req_zone ... rate=5r/m`, `burst=3 nodelay`, returning `429`.
- Browser defense headers:
  - `X-Content-Type-Options: nosniff`
  - `X-Frame-Options: DENY`
  - `Referrer-Policy: no-referrer`
  - `Permissions-Policy: geolocation=(), microphone=(), camera=()`
  - `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self';`

### 5.3 Local LAN PKI & Zero-IT Operational Trade-offs

`deploy/setup_lab.sh` generates a 2-tier **ECDSA P-256** (`prime256v1`) PKI on-site:

1. **Lab Local Root CA (`deploy/certs/ca/lab-root-ca.crt` / `.key`, 10-year validity):** Generated once and reused across IP changes so trusted lab devices never need re-enrollment.
2. **Server Leaf Certificate (`deploy/certs/server/lab.crt` / `.key`, 825-day max validity):** Signed with explicit SANs (`IP:<LAB_IP>`, `IP:127.0.0.1`, `DNS:localhost`, `DNS:<LAB_HOST>.local`).

**Critical Operational Controls for a Zero-IT Lab:**

- **CA Private Key Hygiene:** Move `deploy/certs/ca/lab-root-ca.key` off the lab PC to an encrypted offline USB immediately after signing so a compromise of the lab host cannot forge certificates for external domains. For additional defense-in-depth, constrain the Root CA with X.509 `nameConstraints` restricted to the lab LAN subnet (e.g., `192.168.1.0/255.255.255.0`), `127.0.0.1`, and `.local`.
- **HSTS vs. Expiration Lockout Trade-off:** Enabling a long `Strict-Transport-Security` header on a LAN IP removes the browser bypass option; if `lab.crt` expires after 825 days or the router reassigns the IP without a DHCP reservation, browsers will hard-block the app. For hands-off zero-IT deployments, either **omit HSTS on the LAN IP** (retaining the `301` HTTPS redirect and `COOKIE_SECURE=true`) or enforce a static router DHCP reservation + `avahi-daemon` (`.local`) + scheduled renewal prior to expiration.
- **Host-Level File Isolation:** Deploy under `/opt/lab-manager` owned by `root:root` with `chmod 600` on `.env` and `deploy/certs/server/lab.key` so the desktop user session cannot read private keys or PostgreSQL credentials.
- **Git Hygiene:** `.env` and `deploy/certs/` are listed in `.gitignore` and must never be committed.
- **Auto-Recovery:** `systemctl enable --now docker` plus `restart: unless-stopped` brings all containers up automatically after power outages or reboots; a 1-click Desktop launcher (`Lab-Schedule.desktop`) ensures containers are running and opens `https://<LAB_IP>`.

---

## 6. Security Verification Checklist

Run these checks before handing the host over to the lab:

1. **Unauthenticated RBAC & Privacy:**
   - `GET /api/v1/staff/relations`, `GET /api/v1/compensation/balances`, `GET /api/v1/swaps`, `GET /api/v1/auth/logs` → **`401`**.
   - `GET /api/v1/schedules` → **`200`** containing only `PUBLISHED` runs; `GET /api/v1/schedules/<draft_id>` → **`404`**.
   - `GET /api/v1/absences` → **`200`** with `notes: null` on all items.
2. **CSRF Enforcement:**
   - `POST /api/v1/auth/logout` with a valid session cookie and **no** `X-CSRF-Token` header → **`403`**.
   - Same request with valid `X-CSRF-Token` → **`204`**.
3. **Session Revocation & Cookie Flags:**
   - Replaying the cookie after `/logout` or `/logout-all` → **`401`**.
   - Browser DevTools confirms `lab_admin_session` has `HttpOnly`, `Secure`, and `SameSite=Strict`, and `localStorage` is empty.
4. **Brute-Force Lockout & Audit Integrity:**
   - 5 consecutive bad passwords from one IP return `401` and log `LOGIN_FAILED`; subsequent attempts return **`429`** and log `LOGIN_LOCKED`.
   - Admin **Security & Logs** drawer displays the exact LAN IP (`X-Real-IP`, not the Docker bridge IP `172.x.x.x`) and sanitized `User-Agent`.
5. **Transport & Boot Recovery:**
   - `curl -sI http://<LAB_IP>` returns `301` to `https://<LAB_IP>`.
   - `openssl verify -CAfile lab-root-ca.crt lab.crt` returns `OK`.
   - Rebooting the lab PC brings `db`, `backend`, and `frontend` back online automatically without manual login.

---

## 7. Planned Hardening Next Steps

- **Automated Security Test Suite (`backend/tests/test_auth_security.py`):** Pytest regression coverage for fail-closed RBAC, draft IDOR (`404`), CSRF rejection (`403`), sliding-window lockout (`429`), password rotation session revocation, and timing/enumeration safety.
- **Automated PostgreSQL Backups:** Scheduled daily `pg_dump` container keeping 30 days of compressed backups on disk (plus periodic off-box copy).
- **CSV Formula Sanitization:** Escape leading `=`, `+`, `-`, `@`, `\t`, and `\r` characters in `export_compensation_csv`.
- **Root-Isolated Installer Update:** Finalize `deploy/setup_lab.sh` with `/opt/lab-manager` permissions, X.509 `nameConstraints`, and LAN-safe HSTS policy.
