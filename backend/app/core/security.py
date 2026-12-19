from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.auth import AuthAuditLog, AuthEventType

# OWASP-aligned Argon2id parameters
_hasher = PasswordHasher(
    time_cost=3,
    memory_cost=65536,  # 64 MiB
    parallelism=4,
    hash_len=32,
    salt_len=16,
)

# Precomputed once at import for constant-time dummy verification on unknown usernames
_DUMMY_HASH = _hasher.hash("dummy-password-for-timing-equalization-only")

SESSION_COOKIE_NAME = "lab_admin_session"
SESSION_IDLE_MINUTES = int(os.getenv("SESSION_IDLE_MINUTES", "30"))
SESSION_ABSOLUTE_HOURS = int(os.getenv("SESSION_ABSOLUTE_HOURS", "12"))
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "true").lower() == "true"
TRUST_PROXY_HEADERS = os.getenv("TRUST_PROXY_HEADERS", "true").lower() == "true"

LOCKOUT_WINDOW_MINUTES = 15
MAX_FAILS_PER_IP = 5
MAX_FAILS_PER_USERNAME = 10
MIN_PASSWORD_LEN = 12
MAX_PASSWORD_LEN = 128


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str | None, candidate: str) -> tuple[bool, bool]:
    """
    Returns (is_valid, needs_rehash).
    Always runs Argon2id verification even if password_hash is None to prevent
    username enumeration via timing side-channels.
    """
    target_hash = password_hash if password_hash else _DUMMY_HASH
    try:
        _hasher.verify(target_hash, candidate)
        if password_hash is None:
            return False, False
        return True, _hasher.check_needs_rehash(password_hash)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False, False


def generate_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def sanitize_log_field(value: str | None, max_len: int) -> str:
    """Strips CR/LF control characters to prevent log injection and caps length."""
    if not value:
        return ""
    cleaned = value.replace("\r", " ").replace("\n", " ").strip()
    return cleaned[:max_len]


def get_client_ip(request: Request) -> str:
    """
    Only trusts X-Real-IP when running behind our internal Nginx proxy where
    port 8000 is not directly exposed and Nginx overwrites X-Real-IP with $remote_addr.
    """
    if TRUST_PROXY_HEADERS:
        real_ip = request.headers.get("X-Real-IP")
        if real_ip:
            return sanitize_log_field(real_ip, 45)
    client_host = request.client.host if request.client else "unknown"
    return sanitize_log_field(client_host, 45)


def get_user_agent(request: Request) -> str:
    return sanitize_log_field(request.headers.get("User-Agent", "unknown"), 255)


def check_login_lockout(db: Session, ip_address: str, username: str) -> tuple[bool, str | None]:
    """Sliding-window brute-force lockout backed by auth_audit_logs."""
    cutoff = utcnow() - timedelta(minutes=LOCKOUT_WINDOW_MINUTES)

    ip_fails = db.scalar(
        select(func.count(AuthAuditLog.id)).where(
            AuthAuditLog.ip_address == ip_address,
            AuthAuditLog.event_type == AuthEventType.LOGIN_FAILED,
            AuthAuditLog.created_at >= cutoff,
        )
    ) or 0
    if ip_fails >= MAX_FAILS_PER_IP:
        return True, "ip_rate_limit"

    user_fails = db.scalar(
        select(func.count(AuthAuditLog.id)).where(
            AuthAuditLog.username_attempted == username,
            AuthAuditLog.event_type == AuthEventType.LOGIN_FAILED,
            AuthAuditLog.created_at >= cutoff,
        )
    ) or 0
    if user_fails >= MAX_FAILS_PER_USERNAME:
        return True, "account_rate_limit"

    return False, None


def record_auth_event(
    db: Session,
    *,
    event_type: AuthEventType,
    username_attempted: str,
    ip_address: str,
    user_agent: str,
    admin_user_id: int | None = None,
    failure_reason: str | None = None,
) -> None:
    db.add(
        AuthAuditLog(
            event_type=event_type,
            admin_user_id=admin_user_id,
            username_attempted=sanitize_log_field(username_attempted, 64),
            ip_address=sanitize_log_field(ip_address, 45),
            user_agent=sanitize_log_field(user_agent, 255),
            failure_reason=failure_reason,
        )
    )