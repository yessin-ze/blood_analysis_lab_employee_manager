from __future__ import annotations

from datetime import timedelta
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.core import security as sec
from app.db.session import get_db
from app.models.auth import AdminSession, AdminUser

STATE_CHANGING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _load_valid_session(request: Request, db: Session) -> AdminSession | None:
    raw_token = request.cookies.get(sec.SESSION_COOKIE_NAME)
    if not raw_token:
        return None

    token_digest = sec.hash_token(raw_token)
    session = db.scalar(
        select(AdminSession)
        .options(joinedload(AdminSession.admin_user))
        .where(AdminSession.token_hash == token_digest)
    )
    if session is None or session.revoked_at is not None:
        return None

    now = sec.utcnow()
    idle_deadline = session.last_seen_at + timedelta(minutes=sec.SESSION_IDLE_MINUTES)

    if now > session.expires_at or now > idle_deadline or not session.admin_user.is_active:
        session.revoked_at = now
        db.commit()
        return None

    # Refresh sliding idle timer (throttle DB writes to once per minute)
    if (now - session.last_seen_at).total_seconds() >= 60:
        session.last_seen_at = now
        db.commit()

    return session


def get_optional_admin_session(
    request: Request,
    db: Session = Depends(get_db),
) -> AdminSession | None:
    return _load_valid_session(request, db)


def require_admin_session(
    request: Request,
    db: Session = Depends(get_db),
) -> AdminSession:
    session = _load_valid_session(request, db)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin authentication required.",
        )

    # Enforce Synchronizer CSRF Token on all state-changing requests
    if request.method in STATE_CHANGING_METHODS:
        csrf_header = request.headers.get("X-CSRF-Token", "")
        if not csrf_header or not sec.constant_time_equals(session.csrf_token, csrf_header):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid or missing CSRF token.",
            )

    return session


def require_admin(session: AdminSession = Depends(require_admin_session)) -> AdminUser:
    return session.admin_user