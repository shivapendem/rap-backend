# auth.py
# ---------------------------------------------------------------------------
# Shared authentication utilities.
# Extracted from main.py so routers (phase3.py, future phases) can import
# without creating a circular dependency with main.py.
#
# main.py  → imports from auth.py
# phase3.py → imports from auth.py
# No circular dependency.
# ---------------------------------------------------------------------------

import hashlib
import logging
import os
import uuid
import warnings
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException, Request, status
from passlib.context import CryptContext
from sqlalchemy import column, exists, table, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from database import get_db
from models import User, Consultant

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants — identical to what was inline in main.py
# ---------------------------------------------------------------------------

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto", bcrypt__truncate_error=False)

# SECURITY FIX: NODE_ENV is a Node.js convention and is never set in this
# Python backend's environment (confirmed absent from .env), so
# IS_PRODUCTION silently evaluated to False everywhere it gates something
# — including the Google OAuth audience check and the Host-header check
# in main.py — even in production. ENVIRONMENT is the new, correct
# variable to set going forward. NODE_ENV is kept as a fallback purely so
# this can't regress any environment that happens to already set it.
IS_PRODUCTION = os.getenv("ENVIRONMENT", os.getenv("NODE_ENV", "")).lower() == "production"

SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    if IS_PRODUCTION:
        raise RuntimeError("SECRET_KEY env var must be set in production.")
    SECRET_KEY = "dev-only-insecure-secret-key-change-in-production"
    warnings.warn(
        "SECRET_KEY env var not set. Using insecure default — DO NOT use in production.",
        UserWarning,
        stacklevel=2,
    )

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_HOURS = int(os.getenv("ACCESS_TOKEN_EXPIRE_HOURS", "120"))

# ---------------------------------------------------------------------------
# Auth utility functions — copied verbatim from main.py
# ---------------------------------------------------------------------------

def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


def create_access_token(data: dict, expires_delta: timedelta = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(hours=ACCESS_TOKEN_EXPIRE_HOURS))
    # BE-13: jti makes every login's token different, so one can be revoked
    # without touching another issued in the same second.
    to_encode.update({"exp": expire, "jti": uuid.uuid4().hex})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str) -> dict:
    """Decode and verify a JWT; raises HTTPException on failure."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")


# ---------------------------------------------------------------------------
# BE-13: account security tables. Same definitions as db_structure.sql.
# ---------------------------------------------------------------------------

_AUTH_DDL = (
    """
    CREATE TABLE IF NOT EXISTS revoked_tokens (
        token_hash text PRIMARY KEY,
        expires_at timestamptz NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS login_failures (
        id        bigserial PRIMARY KEY,
        email     text NOT NULL,
        failed_at timestamptz NOT NULL DEFAULT clock_timestamp()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_login_failures_email ON login_failures (email, failed_at)",
    """
    CREATE TABLE IF NOT EXISTS consultant_prior_status (
        consultant_id bigint PRIMARY KEY,
        status        text NOT NULL
    )
    """,
)


async def ensure_auth_tables(engine) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("SELECT pg_advisory_xact_lock(726004, 0)"))
        for statement in _AUTH_DDL:
            await conn.execute(text(statement))


_revoked = table("revoked_tokens", column("token_hash"))


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def revoke_token(db: AsyncSession, token: str) -> None:
    """Make one token unusable before it expires. Commits."""
    try:
        payload = decode_access_token(token)
    except HTTPException:
        return  # already unusable
    await db.execute(text("DELETE FROM revoked_tokens WHERE expires_at < NOW()"))
    await db.execute(
        text("INSERT INTO revoked_tokens (token_hash, expires_at) VALUES (:h, to_timestamp(:e)) "
             "ON CONFLICT (token_hash) DO NOTHING"),
        {"h": _token_hash(token), "e": payload["exp"]},
    )
    await db.commit()


async def is_token_revoked(db: AsyncSession, token: str) -> bool:
    return bool((await db.execute(
        text("SELECT EXISTS (SELECT 1 FROM revoked_tokens WHERE token_hash = :h)"),
        {"h": _token_hash(token)},
    )).scalar())


async def remember_status_before_inactive(db: AsyncSession, consultant) -> None:
    """Call BEFORE setting a consultant INACTIVE. Does not commit."""
    if consultant.status and consultant.status != "INACTIVE":
        await db.execute(
            text("INSERT INTO consultant_prior_status (consultant_id, status) VALUES (:c, :s) "
                 "ON CONFLICT (consultant_id) DO UPDATE SET status = EXCLUDED.status"),
            {"c": consultant.id, "s": consultant.status},
        )


async def status_on_reactivation(db: AsyncSession, consultant) -> str:
    """The status a reactivated consultant should have. A consultant who is not
    inactive keeps the current one; otherwise the one held before, else ACTIVE."""
    if consultant.status and consultant.status != "INACTIVE":
        return consultant.status
    previous = (await db.execute(
        text("DELETE FROM consultant_prior_status WHERE consultant_id = :c RETURNING status"),
        {"c": consultant.id},
    )).scalar()
    return previous or "ACTIVE"


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> User:
    """Dependency: extract and verify the JWT token from the Authorization header, return the User."""
    token = None

    auth_header = request.headers.get("authorization")
    if auth_header and auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()

    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

    payload = decode_access_token(token)
    email: str = payload.get("sub")
    if not email:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token payload")

    # Single OUTER JOIN query fetches both User and linked Consultant.status
    # in one round-trip instead of 2 sequential queries per request.
    result = await db.execute(
        select(
            User,
            Consultant.status,
            # BE-13: logged-out token? Checked in the same round-trip.
            exists().where(_revoked.c.token_hash == _token_hash(token)).label("revoked"),
        )
        .outerjoin(Consultant, Consultant.user_id == User.id)
        .where(User.email == email)
        .limit(1)
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    user, consultant_status, revoked = row
    if revoked:
        # Same wording as an expired token, which the frontend already handles.
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expired")

    # BUG FIX ("deactivating a consultant doesn't stop them from logging
    # in" / "should automatically kick a currently-logged-in consultant
    # out"): this used to only check `is_authorized` for ADMIN/RECRUITER
    # (`user.role in ("ADMIN", "RECRUITER") and not user.is_authorized`),
    # excluding CONSULTANT entirely. Worse, it never checked
    # Consultant.status at all, for any role. A JWT is a bearer token —
    # once issued it stays valid for ACCESS_TOKEN_EXPIRE_HOURS regardless
    # of anything that happens afterward, UNLESS something re-validates
    # the account on every request. get_current_user runs on every single
    # protected endpoint, so it's the one place that can actually catch
    # this: an admin deactivating a consultant (either via User
    # Management, which sets is_authorized=False, or via the Consultants
    # page, which sets Consultant.status="INACTIVE") had zero effect on a
    # consultant who was already logged in — they kept full access with
    # their existing token until it expired, up to 24h later. The login
    # endpoints (/auth/login, /auth/google/callback) already correctly
    # block a *fresh* login attempt for a deactivated consultant, but
    # that's not enough on its own to enforce "deactivated == no access."
    # Check is_authorized for every role now, and additionally check
    # Consultant.status for CONSULTANT — the same two checks
    # /auth/login and /auth/google/callback already perform at login
    # time — so deactivation takes effect on this user's very next
    # request, not just their next login attempt.
    #
    # DETAIL STRING: kept as the exact "User not found or inactive" text
    # (not the friendlier "Account is deactivated..." wording used at
    # /auth/login) on purpose — api.ts's global response interceptor
    # already matches this exact 401 + detail combo, clears the stored
    # token, and redirects to /login?error=account_deactivated. Frontend
    # dashboards already poll on a timer regardless of user activity
    # (useNotifications.ts every 30s, useConsultantDashboard.ts every
    # 60s), so a consultant who's just sitting on their dashboard when an
    # admin deactivates them gets auto-logged-out within well under a
    # minute — no new frontend code, new endpoint, or websocket needed;
    # this reuses that existing interceptor exactly as originally wired.
    if not user.is_authorized:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive")
    if user.role == "CONSULTANT" and consultant_status == "INACTIVE":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive")
    return user