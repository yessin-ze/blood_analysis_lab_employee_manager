from __future__ import annotations

from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.api.deps import get_optional_admin_session, require_admin_session
from app.core import security as sec
from app.db.session import get_db
from app.models.auth import AdminSession, AdminUser, AuthAuditLog, AuthEventType

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=sec.MAX_PASSWORD_LEN)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=sec.MAX_PASSWORD_LEN)
    new_password: str = Field(..., min_length=sec.MIN_PASSWORD_LEN, max_length=sec.MAX_PASSWORD_LEN)


class AuthStatusResponse(BaseModel):
    authenticated: bool
    username: str | None = None
    csrf_token: str | None = None


class AuditLogRead(BaseModel):
    id: int
    event_type: str
    username_attempted: str
    ip_address: str
    user_agent: str
    failure_reason: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


def _set_session_cookie(response: Response, raw_token: str) -> None:
    response.set_cookie(
        key=sec.SESSION_COOKIE_NAME,
        value=raw_token,
        httponly=True,
        secure=sec.COOKIE_SECURE,
        samesite="strict",
        path="/api",
        max_age=sec.SESSION_ABSOLUTE_HOURS * 3600,
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        key=sec.SESSION_COOKIE_NAME,
        path="/api",
        httponly=True,
        secure=sec.COOKIE_SECURE,
        samesite="strict",
    )


@router.get("/me", response_model=AuthStatusResponse)
def get_auth_status(session: AdminSession | None = Depends(get_optional_admin_session)):
    if session is None:
        return AuthStatusResponse(authenticated=False)
    return AuthStatusResponse(
        authenticated=True,
        username=session.admin_user.username,
        csrf_token=session.csrf_token,
    )


@router.post("/login", response_model=AuthStatusResponse)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    username = payload.username.strip().lower()
    ip_addr = sec.get_client_ip(request)
    user_agent = sec.get_user_agent(request)

    is_locked, lock_reason = sec.check_login_lockout(db, ip_addr, username)
    if is_locked:
        sec.record_auth_event(
            db,
            event_type=AuthEventType.LOGIN_LOCKED,
            username_attempted=username,
            ip_address=ip_addr,
            user_agent=user_agent,
            failure_reason=lock_reason,
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Try again in 15 minutes.",
        )

    user = db.scalar(select(AdminUser).where(AdminUser.username == username))
    valid, needs_rehash = sec.verify_password(
        user.password_hash if user else None,
        payload.password,
    )

    if not valid or user is None or not user.is_active:
        reason = "unknown_user" if user is None else ("inactive_user" if not user.is_active else "bad_password")
        sec.record_auth_event(
            db,
            event_type=AuthEventType.LOGIN_FAILED,
            admin_user_id=user.id if user else None,
            username_attempted=username,
            ip_address=ip_addr,
            user_agent=user_agent,
            failure_reason=reason,
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials.",
        )

    if needs_rehash:
        user.password_hash = sec.hash_password(payload.password)

    # Always mint fresh tokens on login (prevents session fixation)
    raw_token = sec.generate_token()
    csrf_token = sec.generate_token()
    now = sec.utcnow()

    db.add(
        AdminSession(
            admin_user_id=user.id,
            token_hash=sec.hash_token(raw_token),
            csrf_token=csrf_token,
            ip_address=ip_addr,
            user_agent=user_agent,
            created_at=now,
            last_seen_at=now,
            expires_at=now + timedelta(hours=sec.SESSION_ABSOLUTE_HOURS),
        )
    )
    sec.record_auth_event(
        db,
        event_type=AuthEventType.LOGIN_SUCCESS,
        admin_user_id=user.id,
        username_attempted=user.username,
        ip_address=ip_addr,
        user_agent=user_agent,
    )
    db.commit()

    _set_session_cookie(response, raw_token)
    return AuthStatusResponse(authenticated=True, username=user.username, csrf_token=csrf_token)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    request: Request,
    response: Response,
    session: AdminSession = Depends(require_admin_session),
    db: Session = Depends(get_db),
):
    session.revoked_at = sec.utcnow()
    sec.record_auth_event(
        db,
        event_type=AuthEventType.LOGOUT,
        admin_user_id=session.admin_user_id,
        username_attempted=session.admin_user.username,
        ip_address=sec.get_client_ip(request),
        user_agent=sec.get_user_agent(request),
    )
    db.commit()
    _clear_session_cookie(response)


@router.post("/logout-all", status_code=status.HTTP_204_NO_CONTENT)
def logout_all_sessions(
    request: Request,
    response: Response,
    session: AdminSession = Depends(require_admin_session),
    db: Session = Depends(get_db),
):
    now = sec.utcnow()
    db.execute(
        update(AdminSession)
        .where(
            AdminSession.admin_user_id == session.admin_user_id,
            AdminSession.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    sec.record_auth_event(
        db,
        event_type=AuthEventType.SESSION_REVOKED,
        admin_user_id=session.admin_user_id,
        username_attempted=session.admin_user.username,
        ip_address=sec.get_client_ip(request),
        user_agent=sec.get_user_agent(request),
    )
    db.commit()
    _clear_session_cookie(response)


@router.post("/change-password", status_code=status.HTTP_204_NO_CONTENT)
def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    session: AdminSession = Depends(require_admin_session),
    db: Session = Depends(get_db),
):
    user = session.admin_user
    valid, _ = sec.verify_password(user.password_hash, payload.current_password)
    if not valid:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Current password is incorrect.")

    now = sec.utcnow()
    user.password_hash = sec.hash_password(payload.new_password)
    user.password_changed_at = now

    # Revoke all OTHER active sessions so stolen cookies die immediately
    db.execute(
        update(AdminSession)
        .where(
            AdminSession.admin_user_id == user.id,
            AdminSession.id != session.id,
            AdminSession.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    sec.record_auth_event(
        db,
        event_type=AuthEventType.PASSWORD_CHANGED,
        admin_user_id=user.id,
        username_attempted=user.username,
        ip_address=sec.get_client_ip(request),
        user_agent=sec.get_user_agent(request),
    )
    db.commit()


@router.get("/logs", response_model=list[AuditLogRead])
def list_auth_logs(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _session: AdminSession = Depends(require_admin_session),
    db: Session = Depends(get_db),
):
    rows = db.scalars(
        select(AuthAuditLog)
        .order_by(AuthAuditLog.created_at.desc(), AuthAuditLog.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return list(rows)