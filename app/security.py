"""Authentication, password hashing, session management, and rate limiting."""

from __future__ import annotations

import hashlib
import secrets
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models import User, UserSession

_password_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    """Hash a plaintext password with Argon2id."""
    return _password_hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    """Verify a plaintext password against a stored Argon2id hash."""
    try:
        return _password_hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False


def _hash_token(raw_token: str) -> str:
    """Hash a session token with SHA-256 before storing in the database."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def prune_expired_sessions(db: Session) -> int:
    """Delete expired UserSession rows so the table does not grow unboundedly."""
    now = datetime.now(timezone.utc)
    result = db.execute(delete(UserSession).where(UserSession.expires_at <= now))
    return int(result.rowcount or 0)


def create_user_session(
    db: Session,
    user: User,
    *,
    max_age_seconds: int,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> str:
    """Create a persistent session row and return the raw cookie token."""
    prune_expired_sessions(db)
    raw_token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    sess = UserSession(
        id=_hash_token(raw_token),
        user_id=user.id,
        created_at=now,
        expires_at=now + timedelta(seconds=max_age_seconds),
        ip_address=ip_address,
        user_agent=(user_agent or "")[:255] or None,
    )
    db.add(sess)
    db.commit()
    return raw_token


def delete_user_session(db: Session, raw_token: str | None) -> None:
    """Delete a session row if present."""
    if not raw_token:
        return
    token_hash = _hash_token(raw_token)
    sess = db.get(UserSession, token_hash)
    if sess is not None:
        db.delete(sess)
        db.commit()


def revoke_all_user_sessions(db: Session, user_id: int) -> int:
    """Delete all active session rows for the given user and return the count removed."""
    result = db.execute(delete(UserSession).where(UserSession.user_id == user_id))
    return int(result.rowcount or 0)


def resolve_session_user(db: Session, raw_token: str | None) -> User | None:
    """Resolve an active user from a raw session cookie token."""
    if not raw_token:
        return None
    token_hash = _hash_token(raw_token)
    now = datetime.now(timezone.utc)
    stmt = (
        select(User)
        .join(UserSession, UserSession.user_id == User.id)
        .where(
            UserSession.id == token_hash,
            UserSession.expires_at > now,
            User.is_active.is_(True),
        )
    )
    return db.execute(stmt).scalar_one_or_none()


class LoginRateLimiter:
    """In-memory sliding-window rate limiter for per-(IP, username) and per-IP login attempts."""

    def __init__(
        self,
        max_attempts: int = 8,
        max_ip_attempts: int = 25,
        window_seconds: int = 300,
    ) -> None:
        self.max_attempts = max_attempts
        self.max_ip_attempts = max_ip_attempts
        self.window_seconds = window_seconds
        self._attempts: dict[str, list[float]] = defaultdict(list)
        self._ip_attempts: dict[str, list[float]] = defaultdict(list)

    def _prune_map(self, mapping: dict[str, list[float]], cutoff: float) -> None:
        if len(mapping) <= 256:
            return
        stale_keys = [k for k, vals in mapping.items() if not any(t > cutoff for t in vals)]
        for k in stale_keys:
            mapping.pop(k, None)

    def _recent_count(self, mapping: dict[str, list[float]], key: str, cutoff: float) -> int:
        vals = mapping.get(key)
        if not vals:
            return 0
        recent = [t for t in vals if t > cutoff]
        if recent:
            mapping[key] = recent
        else:
            mapping.pop(key, None)
        return len(recent)

    def is_blocked(self, key: str, *, ip: str | None = None) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        self._prune_map(self._attempts, cutoff)
        self._prune_map(self._ip_attempts, cutoff)
        if self._recent_count(self._attempts, key, cutoff) >= self.max_attempts:
            return True
        if ip and self._recent_count(self._ip_attempts, ip, cutoff) >= self.max_ip_attempts:
            return True
        return False

    def record_failure(self, key: str, *, ip: str | None = None) -> None:
        now = time.monotonic()
        self._attempts[key].append(now)
        if ip:
            self._ip_attempts[ip].append(now)

    def reset(self, key: str) -> None:
        self._attempts.pop(key, None)


def get_db(request: Request):
    """FastAPI dependency yielding a SQLAlchemy session from app state."""
    session_factory = request.app.state.session_factory
    db = session_factory()
    try:
        yield db
    finally:
        db.close()


def get_optional_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    """Return the authenticated user or None."""
    cookie_name = request.app.state.config.session_cookie_name
    raw_token = request.cookies.get(cookie_name)
    return resolve_session_user(db, raw_token)


def require_user(user: User | None = Depends(get_optional_user)) -> User:
    """Require an authenticated user, else raise 401/redirect."""
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": "/login"},
        )
    return user


def require_editor(user: User = Depends(require_user)) -> User:
    """Require an authenticated editor ('user') or administrator ('admin'), rejecting read-only viewers."""
    if user.role not in ("admin", "user"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Read-only viewer accounts cannot modify collection data.",
        )
    return user


def require_admin(user: User = Depends(require_user)) -> User:
    """Require an authenticated admin user, else raise 403."""
    if user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator access required.")
    return user
