# --- Windows/asyncpg fix ---------------------------------------------------
# The default ProactorEventLoop on Windows does not reliably complete the
# SSL/TLS upgrade (start_tls) that asyncpg performs when connecting to a
# Postgres server that requires SSL. This surfaces as:
#   asyncio.exceptions.CancelledError  (inside start_tls)
#   -> TimeoutError                     (raised by asyncpg's connect timeout)
# on every app startup. Switching to the SelectorEventLoop fixes it. This
# MUST run before any other import that might create an event loop or
# import asyncio-dependent modules (database, asyncpg, etc.), so it's the
# very first thing in the file.
import sys
import asyncio as _asyncio

if sys.platform.startswith("win"):
    _asyncio.set_event_loop_policy(_asyncio.WindowsSelectorEventLoopPolicy())
# ---------------------------------------------------------------------------

from fastapi import FastAPI, Depends, HTTPException, status, Response, Request, UploadFile, File, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import or_, and_, func, update, text
from pydantic import BaseModel, EmailStr, field_validator, Field
# Direct Number / Extension -> "+1 (469) 392-4030"; see contact_format.py
from contact_format import phone_for_storage, extension_for_storage
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
import jwt
import os
import time
from contextlib import asynccontextmanager
import httpx
import math
from typing import List, Optional
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# All user-facing date/time text is US Central (CST/CDT), like the frontend.
APP_TIMEZONE = os.getenv("APP_TIMEZONE", "America/Chicago").strip() or "America/Chicago"
_APP_TZ = ZoneInfo(APP_TIMEZONE)

from database import engine, Base, get_db, AsyncSessionLocal, DATABASE_URL
from models import User, Requirement, Consultant, Notification, RequirementConsultantMatch, RecruiterConsultant, Application
import asyncio
from parser import is_email_body
from auth import (
    IS_PRODUCTION,
    verify_password,
    get_password_hash,
    create_access_token,
    get_current_user,
)

# ---------------------------------------------------------------------------
# Security helpers
# ---------------------------------------------------------------------------

# BUG FIX: this whitelist was never updated when the frontend table
# added sorting to more columns (Vendor Email, Work Mode, Location,
# Parse Confidence) — clicking those columns' sort arrows always 422'd
# here, surfaced by the frontend as a generic "Failed to load
# requirements" error with no indication of which column caused it.
ALLOWED_SORT_COLUMNS = {
    "received_date", "received_at", "role", "vendor", "client", "status",
    "created_at", "vendor_email", "work_mode", "location",
    "parse_confidence",
    # matched_count removed — it's computed live in Python after the DB
    # query runs (see get_requirements below), not a real column, so the
    # database has nothing to sort by for it.
}

# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------

class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1)

    @field_validator("email")
    @classmethod
    def normalise_email(cls, v: str) -> str:
        return v.lower().strip()


class LoginResponse(BaseModel):
    role: str
    name: str
    access_token: str
    # Google login only: True/False when Gmail send access is known, else None.
    gmail_connected: Optional[bool] = None
    # Google login only: lets the frontend re-open Google for the SAME account
    # (login_hint) when a consultant's first consent didn't grant gmail.send.
    email: Optional[str] = None

class NotificationResponse(BaseModel):
    id: int
    user_id: int
    title: str
    body: str
    is_read: bool
    created_at: datetime
    # Derived from the title (see notification_helper.resolve_notification_meta);
    # no DB columns behind these.
    type: Optional[str] = None
    link: Optional[str] = None
    # Extra, computed detail for grouped cards (new matches): totals, the
    # per-consultant counts and the "since" used to highlight rows on the
    # page the card opens. None for ordinary notifications.
    meta: Optional[dict] = None

    class Config:
        from_attributes = True


class GoogleLoginRequest(BaseModel):
    code: str = Field(..., min_length=1)
    redirect_uri: str = Field(..., min_length=1)

    @field_validator("redirect_uri")
    @classmethod
    def validate_redirect_uri(cls, v: str) -> str:
        allowed_hosts = os.getenv("ALLOWED_REDIRECT_HOSTS", "localhost,127.0.0.1").split(",")
        from urllib.parse import urlparse
        parsed = urlparse(v)
        host = parsed.hostname or ""
        if IS_PRODUCTION and not any(host == h.strip() or host.endswith("." + h.strip()) for h in allowed_hosts):
            raise ValueError(f"redirect_uri host '{host}' is not allowed")
        return v


class MatchedConsultantDetail(BaseModel):
    """One consultant matched to a requirement — powers the Matched card
    and side panel on the admin/recruiter Requirements page."""
    consultant_id: int
    name: str
    role: Optional[str] = None
    location: Optional[str] = None
    experience: Optional[str] = None
    work_mode: Optional[str] = None
    availability: Optional[str] = None
    # JD skills the consultant has ÷ total JD skills, 0-100.
    percent: int = 0
    matching_skills: List[str] = []
    missing_skills: List[str] = []
    applied: bool = False
    # False once this consultant's time to apply has passed (permission_service).
    apply_open: bool = True
    # When it was sent (ISO) and who sent it — shown under the Applied pill.
    applied_at: Optional[str] = None
    applied_by: Optional[str] = None


class AppliedUnmatchedDetail(BaseModel):
    """A consultant with a SENT application for a requirement who is NOT in
    its matched list — the "Applied, not matched" tab on Requirements."""
    consultant_id: int
    name: str
    role: Optional[str] = None
    location: Optional[str] = None
    # Match percentage if a (non-matching) match row exists, else None = not scored.
    percent: Optional[int] = None
    # Status of that match row (e.g. NOT_ELIGIBLE, REJECTED), None when there is none.
    match_status: Optional[str] = None
    applied_at: Optional[str] = None
    applied_by: Optional[str] = None


class ReceivedAccount(BaseModel):
    email: str
    mode: str = "public"


class RequirementResponse(BaseModel):
    model_config = {"from_attributes": True}
    id: int
    role: str
    vendor: Optional[str] = None
    vendor_email: Optional[str] = None
    client: Optional[str] = None
    location: Optional[str] = None
    employment_types: Optional[List[str]] = None
    work_mode: Optional[str] = None
    received_date: Optional[datetime] = None
    received_at: Optional[datetime] = None
    status: str
    parsed_fields: Optional[dict] = None
    vendor_contact: Optional[str] = None
    rate: Optional[str] = None
    experience: Optional[str] = None
    skills: Optional[str] = None
    parse_confidence: Optional[float] = None
    raw_email_id: Optional[int] = None
    account_email: Optional[str] = None
    mode: Optional[str] = "public"
    # Admin only: every Gmail account that received a copy of this job (the
    # copies are shown as one row). Empty for everyone else.
    received_accounts: List[ReceivedAccount] = []
    # Names of consultants matched to this requirement — scoped to the
    # caller's own roster for RECRUITER, all consultants for ADMIN, and
    # left empty for CONSULTANT (not relevant/exposed on this shared
    # admin-style endpoint for that role).
    matched_consultants: List[str] = []
    # Same consultants with match percentage + matching/missing JD skills
    # (best match first).
    matched_details: List[MatchedConsultantDetail] = []
    # Names of matched consultants who ALSO have a real SENT application
    # for this requirement — the frontend highlights these within
    # matched_consultants. Previously never populated by this endpoint at
    # all (the frontend read row.submitted_consultants, but nothing here
    # ever set it), so the highlighting never actually triggered.
    submitted_consultants: List[str] = []
    # Applied (SENT) consultants who are not in matched_details.
    applied_unmatched: List[AppliedUnmatchedDetail] = []
    # Whether THIS caller (when a CONSULTANT) already has a SENT
    # application for this requirement. Always False for RECRUITER/ADMIN
    # on this shared endpoint — "did I personally apply" only makes sense
    # for the consultant viewing their own Requirements page.
    already_applied: bool = False
    # False once the application window has passed (permission_service).
    apply_open: bool = True
    # Only meaningful when the list was opened with matched_since (from a
    # new-matches notification): True when this requirement got a match since.
    new_match: bool = False

class PaginatedRequirements(BaseModel):
    data: List[RequirementResponse]
    total: int
    page: int
    page_size: int
    total_pages: int
    # Number of new matches since matched_since for this caller (None when
    # matched_since was not sent).
    new_match_count: Optional[int] = None


class ConsultantResponse(BaseModel):
    model_config = {"from_attributes": True}

    id: str
    full_name: Optional[str] = None
    email: Optional[str] = None


# ---------------------------------------------------------------------------
# App lifespan
# ---------------------------------------------------------------------------




async def _connect_with_retry(max_attempts: int = 5, base_delay: float = 2.0):
    """
    The initial DB connection during startup has been observed to
    intermittently hang during the TLS handshake (asyncpg start_tls)
    against the remote Postgres server, then time out — while the very
    same code succeeds moments later with no changes. This looks like
    a network-layer flake (packet loss on the client's Wi-Fi affecting
    the larger TLS handshake packets specifically, since plain TCP
    connects instantly and reliably) rather than a real config problem.
    Rather than let one bad handshake kill the whole app on startup,
    retry a few times with a short backoff before giving up for real.
    """
    last_err = None
    for attempt in range(1, max_attempts + 1):
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            return
        except Exception as e:
            last_err = e
            print(f"[startup] DB connect attempt {attempt}/{max_attempts} failed: {e!r}")
            if attempt < max_attempts:
                await asyncio.sleep(base_delay * attempt)
    raise RuntimeError(f"Could not connect to database after {max_attempts} attempts") from last_err


@asynccontextmanager
async def lifespan(app: FastAPI):
    await _connect_with_retry()

    # consultant_email_tokens.is_active must exist before the gmail_connected
    # sync below reads it (create_all doesn't add columns to existing tables).
    from gmail_status_sync import ensure_gmail_token_schema
    await ensure_gmail_token_schema(engine)

    # notifications.consultant_id (nullable) — same reason: create_all() never
    # adds a column to an existing table.
    from notification_helper import ensure_notification_schema
    await ensure_notification_schema(engine)

    # Queue for consultant/requirement rematches (see matching_router.py).
    from matching_router import ensure_rematch_queue
    await ensure_rematch_queue(engine)

    # BE-13: revoked logins, failed-login counts, status before deactivation.
    from auth import ensure_auth_tables
    await ensure_auth_tables(engine)

    async with AsyncSessionLocal() as session:
        # BUG FIX ("authorize a candidate, restart the backend, they're back
        # to Unauthorized"): this used to also run an unconditional UPDATE
        # on `users.is_authorized` on every single app startup, recomputing
        # it for every CONSULTANT purely from whether they had a Gmail
        # token connected — silently overwriting whatever an admin had
        # manually set in User Management, every time the process
        # restarted (which in dev happens on every --reload, and in prod
        # on every redeploy). is_authorized is meant to be admin-controlled
        # ONLY — see the matching comment in phase7.py's Gmail-disconnect
        # endpoint, which already established that same principle for a
        # different code path. That was a reasonable ONE-TIME backfill
        # back when the is_authorized column was first introduced, but it
        # should never have stayed in the perpetual startup path — removed.
        # gmail_connected below is unaffected by this fix: unlike
        # is_authorized it isn't an admin decision, it's just a mirror of
        # whether a real token row currently exists, so re-deriving it on
        # every boot is harmless and keeps it accurate after any out-of-
        # band token changes (e.g. a token row deleted directly in the DB).
        try:
            from sqlalchemy import text
            await session.execute(text("""
                UPDATE consultants
                SET gmail_connected = CASE
                    WHEN id IN (SELECT consultant_id FROM consultant_email_tokens WHERE is_active = TRUE) THEN TRUE
                    ELSE FALSE
                END
                WHERE gmail_connected IS NULL OR gmail_connected <>
                    (id IN (SELECT consultant_id FROM consultant_email_tokens WHERE is_active = TRUE));
            """))
            await session.commit()
            print("Successfully synchronized gmail_connected state with active tokens.")
        except Exception as sync_err:
            print(f"Failed to synchronize gmail_connected state on startup: {sync_err}")

    # BUG FIX ("Gmail status not updated until server restart"): the UPDATE
    # above only reconciles gmail_connected once, at boot. Install DB
    # triggers so every later change (token saved/paused/deleted, consultant
    # made INACTIVE, user deauthorized) updates the flag immediately, whether
    # it comes from the backend, the cron worker, or a manual pgAdmin edit.
    # See gmail_status_sync.py for the full lifecycle.
    from gmail_status_sync import prepare_gmail_status_sync
    await prepare_gmail_status_sync(engine)

    # One open email per requirement + consultant (see email_queue.py).
    from email_queue import ensure_open_email_index
    await ensure_open_email_index(engine)

    yield

    # Dispose database engine and close all connection pool sockets on shutdown
    try:
        await engine.dispose()
        print("[db] Connection pool engine disposed cleanly.")
    except Exception as dispose_err:
        print(f"[db] Engine dispose error: {dispose_err}")


# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

app = FastAPI(lifespan=lifespan)

# Serves static/email_assets/company_banner.png at
# /static/email_assets/company_banner.png — used by the Email Preview
# modal (get_email_preview in phase7.py) to actually render the company
# banner in-browser, since a browser can't resolve the cid: reference the
# real sent email uses instead (see gmail_send_service.build_mime_message).
from fastapi.staticfiles import StaticFiles
app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")), name="static")


# PERF: no compression middleware existed anywhere — every JSON response
# (the Applications Tracker's paginated lists, Email Queue, dashboards)
# went over the wire uncompressed. GZipMiddleware only compresses
# responses over minimum_size (skips tiny ones where gzip overhead isn't
# worth it) and is a no-op for clients that don't send Accept-Encoding:
# gzip, so this is purely additive — no behavior change for anything that
# doesn't benefit from it.
from starlette.middleware.gzip import GZipMiddleware
app.add_middleware(GZipMiddleware, minimum_size=1000)

_DEFAULT_CORS_ORIGINS = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:3001",
]
_env_cors = os.getenv("CORS_ALLOWED_ORIGINS", "")
_CORS_ALLOWED_ORIGINS = [
    origin.strip() for origin in _env_cors.split(",") if origin.strip()
] or _DEFAULT_CORS_ORIGINS

app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# An unexpected server error used to leave the browser with a bare "Network
# Error" (the response carried no CORS headers) and nothing in the admin error
# queue. Log it for the admin and answer with a readable 500 that the browser
# is allowed to read.
from fastapi.responses import JSONResponse  # noqa: E402


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    import traceback as _tb
    _tb.print_exc()
    try:
        from error_logger import log_db_error
        await log_db_error(
            stage="unhandled_api_error", error=exc, source_type="api",
            source_id=f"{request.method} {request.url.path}"[:200],
        )
    except Exception:
        pass
    headers = {}
    origin = request.headers.get("origin")
    if origin and origin in _CORS_ALLOWED_ORIGINS:
        headers = {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Vary": "Origin",
        }
    return JSONResponse(
        status_code=500,
        content={"detail": "Something went wrong. Please try again; an admin has been alerted."},
        headers=headers,
    )

# BUG FIX ("delete/save appears to work, then reverts a moment later" —
# first seen on the Base Resume View endpoint, then again on Work
# Experience's delete-then-refetch): this app sits behind Cloudflare
# (see the httpx timeout comments in email_queue.py), which can cache a
# GET API response at the edge unless a route explicitly forbids it.
# Several places refetch immediately after a mutation (React Query's
# invalidateQueries) expecting fresh data — if that refetch is served
# from an edge cache instead of hitting this backend, it silently hands
# back pre-mutation data, which looks exactly like the mutation itself
# failed or got undone. Rather than adding Cache-Control headers to each
# endpoint one at a time as this keeps resurfacing, every /api/* response
# is now marked non-cacheable at the source. Registered AFTER CORS
# (Starlette runs middleware outermost-last-added-first on the request
# path, innermost-last-added-first on the response path) so these
# headers are the last thing set before the response actually leaves —
# nothing downstream can override them back off.
@app.middleware("http")
async def no_cache_api_responses(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


# Feeds the admin dashboard's "System health -> API Latency" figure: records
# how long each HTTP request took (until the response is ready) so
# phase8.get_api_latency_5m() can report a real 5-minute average. Skips CORS
# preflights and the health endpoints themselves, and can never break a
# request -- any failure while recording is ignored.
@app.middleware("http")
async def record_api_latency_middleware(request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    try:
        path = request.url.path
        if request.method != "OPTIONS" and path != "/health" and not path.endswith("/system-health"):
            from phase8 import record_api_latency
            record_api_latency((time.perf_counter() - started) * 1000.0)
    except Exception:
        pass
    return response
# ---------------------------------------------------------------------------
# Phase 2 router — requirement detail/status/stats, pipeline endpoints
# ---------------------------------------------------------------------------
from phase2 import router as phase2_router  # noqa: E402
from account_mode import load_account_modes, public_clause, private_clause, public_or_own_clause, effective_mode  # noqa: E402
app.include_router(phase2_router)

# ---------------------------------------------------------------------------
# Phase 3 router — consultant profiles, experience, resume, mapping
# ---------------------------------------------------------------------------
from phase3 import router as phase3_router  # noqa: E402
app.include_router(phase3_router)

# ---------------------------------------------------------------------------
# Phase 4 router — matching engine, assignment workflow
# ---------------------------------------------------------------------------
from phase4 import router as phase4_router  # noqa: E402
app.include_router(phase4_router)

from phase5 import router as phase5_router  # noqa: E402
app.include_router(phase5_router)

# ---------------------------------------------------------------------------
# Phase 6 router — resume tailoring, ATS scoring, file generation
# ---------------------------------------------------------------------------
from phase6 import router as phase6_router  # noqa: E402
app.include_router(phase6_router)

from phase7 import router as phase7_router  # noqa: E402
app.include_router(phase7_router)

from email_queue import router as email_queue_router  # noqa: E402
app.include_router(email_queue_router)

from phase8 import router as phase8_router  # noqa: E402
app.include_router(phase8_router)

from phase_users import router as phase_users_router  # noqa: E402
app.include_router(phase_users_router)


from resume_router import router as resume_router  # noqa: E402
from permission_service import RECRUITER_CAN_TARGET_ANY_CONSULTANT  # noqa: E402
app.include_router(resume_router)

from templates_router import router as templates_router  # noqa: E402
app.include_router(templates_router)

from reports_router import router as reports_router  # noqa: E402
from matching_router import router as matching_router  # noqa: E402
app.include_router(reports_router)
app.include_router(matching_router, prefix="/api/matching", tags=["matching"])

from feedback_router import router as feedback_router  # noqa: E402
app.include_router(feedback_router)

from phase8_websocket import router as phase8_websocket_router  # noqa: E402
app.include_router(phase8_websocket_router)

# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


# SECURITY FIX: /auth/login had no brute-force protection at all. BE-13: the
# failed attempts are now stored in the database, so the lockout is shared by
# every backend process and survives a restart.
# As a side effect this also caps the existing "Failed login attempt"
# admin notification to at most _LOGIN_MAX_ATTEMPTS per window per email,
# since the 429 below returns before that notification code ever runs.
_LOGIN_ATTEMPT_WINDOW_SECONDS = 15 * 60
_LOGIN_MAX_ATTEMPTS = 5


def _norm_login_key(email: str) -> str:
    return (email or "").strip().lower()


async def _check_login_rate_limit(db: AsyncSession, email: str) -> None:
    attempts = (await db.execute(
        text("SELECT COUNT(*) FROM login_failures WHERE email = :e "
             "AND failed_at > clock_timestamp() - make_interval(secs => :w)"),
        {"e": _norm_login_key(email)[:320], "w": _LOGIN_ATTEMPT_WINDOW_SECONDS},
    )).scalar_one()
    if attempts >= _LOGIN_MAX_ATTEMPTS:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Please try again in a few minutes.",
        )


async def _record_failed_login(db: AsyncSession, email: str) -> None:
    await db.execute(
        text("DELETE FROM login_failures WHERE failed_at < clock_timestamp() - make_interval(secs => :w)"),
        {"w": _LOGIN_ATTEMPT_WINDOW_SECONDS},
    )
    await db.execute(text("INSERT INTO login_failures (email) VALUES (:e)"), {"e": _norm_login_key(email)[:320]})
    await db.commit()


async def _clear_failed_logins(db: AsyncSession, email: str) -> None:
    await db.execute(text("DELETE FROM login_failures WHERE email = :e"), {"e": _norm_login_key(email)[:320]})


@app.post("/auth/login", response_model=LoginResponse)
async def login(
    request: LoginRequest,
    response: Response,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    norm_email = _norm_login_key(request.email)
    await _check_login_rate_limit(db, norm_email)

    result = await db.execute(select(User).where(func.lower(User.email) == norm_email))
    user = result.scalars().first()

    # BUG FIX: avoid user enumeration — same error for bad user or bad password
    # PERF: bcrypt is deliberately slow (~0.25s of CPU). Run it in a worker thread
    # so it doesn't freeze the event loop for every other request. Same
    # short-circuit as before: no user / no stored hash -> bcrypt never runs.
    password_ok = bool(user and user.password_hash) and await asyncio.to_thread(
        verify_password, request.password, user.password_hash
    )
    if not password_ok:
        await _record_failed_login(db, norm_email)
        try:
            from notification_helper import notify_by_role
            await notify_by_role(db, roles=["ADMIN"], title="Failed login attempt", body=f"Failed login attempt for email: {norm_email}")
        except Exception as e:
            print(f"[login-notify] FAILED: {e}")  # never let notification failure block the actual auth rejection
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    if not user.is_authorized:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is deactivated. Contact your administrator.",
        )
    if user.role == "CONSULTANT":
        consultant_status_result = await db.execute(
            select(Consultant.status).where(Consultant.user_id == user.id)
        )
        if consultant_status_result.scalar_one_or_none() == "INACTIVE":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Account is deactivated. Contact your administrator.",
            )

    await _clear_failed_logins(db, norm_email)

    token = create_access_token(data={"sub": user.email, "role": user.role})

    # Real last-login tracking — backs the admin Consultants screen's
    # "Last Login" stat, which was previously hardcoded to null on the
    # frontend since nothing ever populated it.
    user.last_login_at = datetime.now(timezone.utc)

    # Insert Login Notification
    new_notif = Notification(
        user_id=user.id,
        title="New Login Accessed",
        body=f"Successful login recorded at {datetime.now(_APP_TZ).strftime('%Y-%m-%d %I:%M:%S %p %Z')}."
    )
    db.add(new_notif)

    # Log USER_LOGIN in audit logs for live activity feed
    try:
        from phase8_audit_service import log_action
        await log_action(
            db,
            "USER_LOGIN",
            actor_user_id=str(user.id),
            actor_name=user.email,
            actor_role=user.role or "USER",
            entity_type="User",
            entity_id=str(user.id),
            metadata={"full_name": user.full_name, "email": user.email, "role": user.role},
        )
    except Exception as e:
        print(f"[login-audit] FAILED: {e}")

    await db.commit()

    # Consultant logged back in: refresh their saved Gmail token (if any) so
    # sending access is restored straight away. Runs after the response is
    # sent, so it never slows down or breaks the login itself.
    if user.role == "CONSULTANT":
        from gmail_status_sync import refresh_consultant_gmail_token_on_login
        background_tasks.add_task(refresh_consultant_gmail_token_on_login, user.id)

    return LoginResponse(role=user.role, name=user.full_name, access_token=token)


@app.post("/auth/logout")
async def logout(request: Request, db: AsyncSession = Depends(get_db)):
    # BE-13: the token stops working now, not just when it expires.
    header = request.headers.get("authorization") or ""
    if header.lower().startswith("bearer "):
        from auth import revoke_token
        await revoke_token(db, header[7:].strip())
    # We no longer pause Gmail access so that emails can continue sending in the background.
    return {"message": "Logged out successfully"}


# ---------------------------------------------------------------------------
# Google sign-in
# ---------------------------------------------------------------------------
# BUG FIX ("consultant Google login fails the first time, works after a few
# tries" + "recruiter roster doesn't show Gmail Connected after the first
# login"). Three problems in the old single-function version:
#
#  1. Google's `code` is single-use and was spent BEFORE the first DB call.
#     database.py recycled every pooled connection after 60s, so almost every
#     login had to open a brand-new TLS connection to the remote Postgres -
#     which this codebase has already seen hang/fail intermittently (see
#     _connect_with_retry). Any such flake became an unhandled 500, the user
#     landed on /login?error=server_error, and the only way out was to start
#     the whole Google flow again. The DB part is now retried with a fresh
#     session on transient connection errors, so the spent code is never lost.
#
#  2. Saving the Gmail token ran AFTER the login was already committed, in the
#     same request. If that second commit failed, the user got a 500 even
#     though their login had succeeded - and nothing was saved, so the roster
#     stayed "Not Connected". Token saving now runs in its own session, is
#     retried, and can never fail the login itself.
#
#  3. Nothing told the consultant when Google did NOT grant gmail.send (the
#     consent screen lets users untick it). The response now carries
#     gmail_connected so the frontend can say so instead of silently leaving
#     the roster at "Not Connected".
# ---------------------------------------------------------------------------

_GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
_LOGIN_DB_ATTEMPTS = 3


def _is_transient_db_error(exc: BaseException) -> bool:
    """True for connection-level failures worth retrying with a new session."""
    import sqlalchemy.exc as sa_exc
    if isinstance(exc, HTTPException):
        return False
    if isinstance(exc, sa_exc.DBAPIError) and getattr(exc, "connection_invalidated", False):
        return True
    if isinstance(exc, (sa_exc.OperationalError, sa_exc.InterfaceError, sa_exc.TimeoutError,
                        ConnectionError, asyncio.TimeoutError, OSError)):
        return True
    msg = str(exc).lower()
    return any(s in msg for s in (
        "connection was closed", "connection does not exist", "connection reset",
        "connection refused", "start_tls", "ssl", "timed out", "timeout",
        "cannot perform operation: another operation is in progress",
    ))


async def _exchange_google_code(code: str, redirect_uri: str, client_id: str, client_secret: str) -> dict:
    """Swap the auth code for tokens. Only retries when the request never
    reached Google (connect errors) - a code Google has already accepted
    can't be exchanged twice."""
    last_exc: Exception | None = None
    for attempt in range(1, 4):
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=8.0)) as client:
                token_res = await client.post(
                    "https://oauth2.googleapis.com/token",
                    data={
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "code": code,
                        "grant_type": "authorization_code",
                        "redirect_uri": redirect_uri,
                    },
                )
            break
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last_exc = exc
            print(f"[google-login] connect to Google failed (attempt {attempt}/3): {exc!r}")
            await asyncio.sleep(0.5 * attempt)
        except httpx.RequestError as exc:
            print(f"[google-login] Google token request failed: {exc!r}")
            raise HTTPException(status_code=502, detail=f"Failed to reach Google OAuth: {exc}")
    else:
        raise HTTPException(status_code=502, detail=f"Failed to reach Google OAuth: {last_exc}")

    if token_res.status_code != 200:
        # Log Google's real reason (invalid_grant / redirect_uri_mismatch / ...)
        # - previously this was swallowed, which made first-login failures
        # impossible to diagnose from the server logs.
        print(f"[google-login] token exchange rejected: status={token_res.status_code} body={token_res.text[:300]}")
        raise HTTPException(status_code=400, detail="Invalid or expired Google OAuth code")
    return token_res.json()


async def _finish_google_login_db(email: str, provider: str) -> dict:
    """Look the user up, run the same checks as before, record the login.
    Runs in its own session so it can be retried as a whole."""
    async with AsyncSessionLocal() as db:
        # Case-insensitive: users created via bulk import / older code paths
        # may have mixed-case emails, while Google always returns lowercase.
        result = await db.execute(select(User).where(func.lower(User.email) == email))
        user = result.scalars().first()

        if not user:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User not registered. Please contact your administrator.",
            )
        if not user.is_authorized:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is deactivated.")
        if user.role == "CONSULTANT":
            consultant_status_result = await db.execute(
                select(Consultant.status).where(Consultant.user_id == user.id)
            )
            if consultant_status_result.scalar_one_or_none() == "INACTIVE":
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is deactivated.")

        user.last_login_at = datetime.now(timezone.utc)
        db.add(Notification(
            user_id=user.id,
            title="New Login Accessed",
            body=f"Successful {provider} login recorded at {datetime.now(_APP_TZ).strftime('%Y-%m-%d %I:%M:%S %p %Z')}.",
        ))
        await db.commit()

        return {"id": user.id, "email": user.email, "role": user.role, "name": user.full_name}


async def _save_consultant_gmail_token(user_id: int, user_email: str, token_data: dict) -> Optional[bool]:
    """Store/refresh the consultant's Gmail send token. Never raises.

    Returns True when Gmail is connected now, False when it definitely is
    not (no send permission and nothing saved), None when unknown (a saved
    token is being refreshed in the background)."""
    from models import ConsultantEmailToken
    from gmail_send_service import encrypt_token

    access_token = token_data.get("access_token")
    refresh_token = token_data.get("refresh_token")
    expires_in = int(token_data.get("expires_in") or 3599)
    granted_scopes = (token_data.get("scope") or "").split()
    has_send_scope = _GMAIL_SEND_SCOPE in granted_scopes

    for attempt in range(1, _LOGIN_DB_ATTEMPTS + 1):
        try:
            async with AsyncSessionLocal() as db:
                consultant = (await db.execute(
                    select(Consultant).where(Consultant.user_id == user_id)
                )).scalars().first()
                if not consultant:
                    print(f"[google-login] user {user_id} is CONSULTANT but has no linked consultant row - Gmail not saved.")
                    return False

                email_token = (await db.execute(
                    select(ConsultantEmailToken).where(ConsultantEmailToken.consultant_id == consultant.id)
                )).scalars().first()

                if not (access_token and has_send_scope):
                    # Same rule as before: never overwrite a working token
                    # with a login-only one. If there's a saved token, the
                    # background refresh resumes it; if not, Gmail simply
                    # isn't connected and the consultant must grant access.
                    print(f"[google-login] consultant {consultant.id}: gmail.send NOT granted "
                          f"(scopes={granted_scopes}); saved token present={bool(email_token)}")
                    return None if email_token else False

                expiry_dt = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
                if not email_token:
                    email_token = ConsultantEmailToken(
                        consultant_id=consultant.id,
                        email_address=user_email,
                        access_token_encrypted=encrypt_token(access_token),
                        refresh_token_encrypted=encrypt_token(refresh_token) if refresh_token else None,
                        token_expiry=expiry_dt,
                        send_permission_granted=True,
                        is_active=True,
                    )
                    db.add(email_token)
                else:
                    email_token.email_address = user_email
                    email_token.access_token_encrypted = encrypt_token(access_token)
                    if refresh_token:
                        email_token.refresh_token_encrypted = encrypt_token(refresh_token)
                    email_token.token_expiry = expiry_dt
                    email_token.send_permission_granted = True
                    email_token.is_active = True  # resume access paused by logout/inactive

                consultant.gmail_connected = True
                await db.commit()
                print(f"[google-login] Gmail token saved for consultant {consultant.id}.")
                return True
        except Exception as exc:
            import sqlalchemy.exc as sa_exc
            # A parallel request inserted the row first (UNIQUE consultant_id):
            # the next attempt takes the update path.
            retryable = _is_transient_db_error(exc) or isinstance(exc, sa_exc.IntegrityError)
            print(f"[google-login] saving Gmail token failed (attempt {attempt}/{_LOGIN_DB_ATTEMPTS}): {exc!r}")
            if not retryable or attempt == _LOGIN_DB_ATTEMPTS:
                try:
                    from error_logger import log_db_error
                    await log_db_error(stage="google_login_gmail_token", error=exc)
                except Exception:
                    pass
                return False
            await asyncio.sleep(0.5 * attempt)
    return False


_GOOGLE_JWKS_CLIENT = jwt.PyJWKClient(
    "https://www.googleapis.com/oauth2/v3/certs",
    cache_keys=True,
)


@app.post("/auth/google/callback", response_model=LoginResponse)
async def google_login(
    request: GoogleLoginRequest,
    response: Response,
    background_tasks: BackgroundTasks,
):
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET")

    if not client_id or not client_secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google OAuth is not configured on this server.",
        )

    token_data = await _exchange_google_code(request.code, request.redirect_uri, client_id, client_secret)

    id_token = token_data.get("id_token")
    if not id_token:
        raise HTTPException(status_code=400, detail="Missing id_token from Google response")

    try:
        signing_key = await asyncio.to_thread(_GOOGLE_JWKS_CLIENT.get_signing_key_from_jwt, id_token)
        decoded = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=client_id,
            leeway=30,
        )
        if decoded.get("iss") not in ("https://accounts.google.com", "accounts.google.com"):
            raise jwt.InvalidIssuerError("Invalid issuer")
    except jwt.PyJWKClientConnectionError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to verify Google id_token signature at this time",
        )
    except jwt.PyJWTError as exc:
        print(f"[google-login] id_token verification failed: {exc!r}")
        raise HTTPException(status_code=401, detail="Invalid Google id_token")

    if decoded.get("email_verified") is False:
        raise HTTPException(status_code=400, detail="Google email address is not verified")

    email: str = decoded.get("email")
    if not email:
        raise HTTPException(status_code=400, detail="Google token is missing email claim")
    email = email.lower().strip()

    # The Google code is spent at this point - retry the DB work instead of
    # failing the login on a transient connection problem.
    user_info = None
    for attempt in range(1, _LOGIN_DB_ATTEMPTS + 1):
        try:
            user_info = await _finish_google_login_db(email, "Google")
            break
        except HTTPException:
            raise
        except Exception as exc:
            print(f"[google-login] DB step failed for {email} (attempt {attempt}/{_LOGIN_DB_ATTEMPTS}): {exc!r}")
            if not _is_transient_db_error(exc) or attempt == _LOGIN_DB_ATTEMPTS:
                try:
                    from error_logger import log_db_error
                    await log_db_error(stage="google_login", error=exc)
                except Exception:
                    pass
                raise HTTPException(status_code=500, detail="Login failed due to a server error. Please try again.")
            await asyncio.sleep(0.5 * attempt)

    token = create_access_token(data={"sub": user_info["email"], "role": user_info["role"]})

    gmail_connected: Optional[bool] = None
    if user_info["role"] == "CONSULTANT":
        # Only CONSULTANT logins have a consultant profile to attach a Gmail
        # token to (recruiter/admin tokens must never land on a consultant).
        gmail_connected = await _save_consultant_gmail_token(user_info["id"], user_info["email"], token_data)
        if gmail_connected is None:
            from gmail_status_sync import refresh_consultant_gmail_token_on_login
            background_tasks.add_task(refresh_consultant_gmail_token_on_login, user_info["id"])

    return LoginResponse(
        role=user_info["role"],
        name=user_info["name"],
        access_token=token,
        gmail_connected=gmail_connected,
        email=user_info["email"],
    )


# BUG FIX: sentinel/junk values leaking into the Requirements list.
# parser.py falls back to the literal string "UNKNOWN" for client/vendor/
# work_mode/employment_types whenever it can't confidently extract a real
# value (see parser.py's parse()). That's a reasonable internal sentinel,
# but the frontend rendered it verbatim as a badge ("UNKNOWN") instead of
# treating it as "no value" the way it already does for a genuinely empty
# string. Older parses also occasionally captured a stray sentence
# fragment from the email body instead of the actual field (e.g. a
# "client" of "reported issues.") — is_email_body() already exists in
# parser.py to catch full-body captures, but a short one- or two-sentence
# fragment slips past that check, so we add a cheap heuristic here too:
# a value that starts lowercase and ends in sentence punctuation reads as
# a fragment of prose, not a company/location/vendor name.
_UNKNOWN_SENTINELS = {"unknown", "n/a", "na", "none", "null", "-", "unspecified", "tbd"}


def _clean_display_value(value: Optional[str]) -> Optional[str]:
    """Normalize a raw parsed field for display. Returns None (frontend
    renders a dash) instead of a literal sentinel or a stray body fragment."""
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    if v.lower() in _UNKNOWN_SENTINELS:
        return None
    if is_email_body(v):
        return None
    if v[0].islower() and v.rstrip().endswith((".", "!", "?")) and len(v.split()) > 1:
        return None
    return v


def _clean_employment_types(values: Optional[List[str]]) -> Optional[List[str]]:
    if not values:
        return None
    cleaned = [v for v in values if v and v.strip().lower() not in _UNKNOWN_SENTINELS]
    return cleaned or None


_EMPLOYMENT_TYPE_FILTER_BUCKETS: list[list[str]] = [
    ["C2C", "CONTRACT", "C2H"],
    ["W2"],
    ["1099"],
    ["FULLTIME"],
]


def _normalize_employment_type_filter_key(raw: str) -> str:
    if not raw:
        return ""
    return "".join(ch for ch in raw.upper() if ch not in (" ", "_", "-"))


_EMPLOYMENT_TYPE_FILTER_INDEX: dict[str, list[str]] = {
    _normalize_employment_type_filter_key(member): bucket
    for bucket in _EMPLOYMENT_TYPE_FILTER_BUCKETS
    for member in bucket
}


def _normalize_employment_type_filter(employment_type: str) -> list[str]:
    key = _normalize_employment_type_filter_key(employment_type)
    return _EMPLOYMENT_TYPE_FILTER_INDEX.get(key, [employment_type])


def _coerce_skills_list(value) -> List[str]:
    """parsed_fields['skills'] is normally a List[str] (see parser.py's
    extract_skills), but older rows — or any future bad data — may have
    it stored as a raw comma-separated string. Normalize defensively so a
    single malformed row can't break the whole list response."""
    if isinstance(value, list):
        return [str(v).strip() for v in value if v and str(v).strip()]
    if isinstance(value, str) and value.strip():
        return [s.strip() for s in value.split(",") if s.strip()]
    return []


def _serialize_requirement(r: Requirement, modes=None) -> RequirementResponse:
    """Build the API row for a Requirement, filling in skills/experience
    from parsed_fields (BUG FIX: RequirementResponse.skills/experience
    were declared on the response schema but Requirement has no such
    columns at all — only parsed_fields JSON — so both always
    serialized as null/empty regardless of what was actually parsed)
    and scrubbing sentinel/junk values from the free-text display
    fields so the frontend shows a dash instead of "UNKNOWN" or a
    stray sentence fragment."""
    resp = RequirementResponse.model_validate(r)
    if modes is not None:
        # Show the owning gmail account's live mode, not the per-row copy.
        resp.mode = effective_mode(r.mode, r.account_email, modes)
    resp.client = _clean_display_value(resp.client)
    resp.location = _clean_display_value(resp.location)
    resp.vendor = _clean_display_value(resp.vendor)
    resp.work_mode = _clean_display_value(resp.work_mode)
    resp.employment_types = _clean_employment_types(resp.employment_types)

    parsed_fields = r.parsed_fields or {}
    skills = _coerce_skills_list(parsed_fields.get("skills"))
    resp.skills = ", ".join(skills) if skills else None

    experience = parsed_fields.get("experience")
    experience = str(experience).strip() if experience else None
    resp.experience = experience or None

    return resp



async def _own_mailboxes(db, user):
    """Private mailboxes a non-admin may see in a requirement's To list: their own
    email, plus (consultant) their assigned / sales recruiters -- the same
    scope that already decides which private requirements they can open."""
    emails = {(user.email or "").lower().strip()}
    if user.role == "CONSULTANT":
        cons = (await db.execute(select(Consultant).where(Consultant.user_id == user.id))).scalars().first()
        if cons:
            rows = await db.execute(
                select(User.email).join(RecruiterConsultant, RecruiterConsultant.recruiter_id == User.id)
                .where(RecruiterConsultant.consultant_id == cons.id, RecruiterConsultant.is_active == True)
            )
            emails |= {r[0].lower().strip() for r in rows.all() if r[0]}
            if cons.sales_recruiter_user_id:
                sr = (await db.execute(select(User.email).where(User.id == cons.sales_recruiter_user_id))).scalar_one_or_none()
                if sr:
                    emails.add(sr.lower().strip())
    emails.discard("")
    return emails


async def _received_accounts_for(db, req_ids, modes, allowed_private=None):
    """For each requirement id, the Gmail accounts that received a copy of the
    same job (same vendor email + role + JD hash + 7-day window), earliest copy
    first, as [{"email", "mode"}]. Lets the single card / row that is shown say
    which mailboxes it came from. allowed_private=None (admin) lists every
    account; otherwise private accounts outside that set are left out."""
    from sqlalchemy.orm import aliased as _aliased
    a = _aliased(Requirement)
    b = _aliased(Requirement)

    def _bucket(t):
        return func.coalesce(func.floor(func.extract("epoch", t.received_date) / 604800.0), -1)

    stmt = (
        select(a.id, b.id, b.account_email, b.mode)
        .select_from(a)
        .join(b, and_(
            b.jd_hash == a.jd_hash,
            func.lower(func.trim(func.coalesce(b.vendor_email, ""))) == func.lower(func.trim(func.coalesce(a.vendor_email, ""))),
            func.lower(func.trim(b.role)) == func.lower(func.trim(a.role)),
            _bucket(b) == _bucket(a),
        ))
        .where(a.id.in_(list(req_ids)))
        .order_by(a.id, b.id)
    )
    out = {}
    seen = {}
    for rid, _bid, acc, row_mode in (await db.execute(stmt)).all():
        email = (acc or "").strip()
        if not email:
            continue
        key = email.lower()
        if key in seen.setdefault(rid, set()):
            continue
        _m = effective_mode(row_mode, acc, modes)
        if allowed_private is not None and _m == "private" and key not in allowed_private:
            continue
        seen[rid].add(key)
        out.setdefault(rid, []).append({"email": email, "mode": _m})
    return out


@app.get("/api/requirements", response_model=PaginatedRequirements)
async def get_requirements(
    page: int = 1,
    page_size: int = 10,
    status: Optional[str] = None,
    search: Optional[str] = None,
    sort_by: Optional[str] = "received_date",
    sort_dir: Optional[str] = "desc",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    # BUG FIX: backs the admin dashboard's "New Matches (7d)" stat card,
    # which used to link straight to /admin/requirements with no filter at
    # all — clicking it just showed every requirement, not the matched
    # ones the card was actually counting. matched_only mirrors the exact
    # definition new-matches-count uses (distinct requirements with a
    # RequirementConsultantMatch.created_at within matched_days).
    matched_only: bool = False,
    matched_days: int = 7,
    employment_type: Optional[str] = None,
    # BUG FIX: Requirements page had no way to filter by matched
    # consultant at all — mirrors the same comma-separated-ids pattern
    # already used by /api/matching/pending and the Applications Tracker.
    consultant_id: Optional[str] = None,
    # Work mode filter (REMOTE | HYBRID | ONSITE) for the Requirements
    # page's "Work mode" dropdown. Optional — omitted means no filter.
    work_mode: Optional[str] = None,
    # Opened from a "new matches" notification: ISO timestamp (start of the
    # alert's day). Requirements that got a match at/after it are flagged
    # new_match=true and listed first; matched_since_only=true hides the rest.
    # Scoped to the caller (own matches / own roster / everyone for admin).
    matched_since: Optional[str] = None,
    matched_since_only: bool = False,
    # All Requirements "All / Public / Private" toggle. Omitted or "all" =
    # no filter. Applied on top of the role scoping below, so a recruiter's
    # "private" is still only private requirements from their own Gmail.
    visibility: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from sqlalchemy import func, case

    # Validate pagination params
    if page < 1:
        raise HTTPException(status_code=422, detail="page must be >= 1")
    if not (1 <= page_size <= 100):
        raise HTTPException(status_code=422, detail="page_size must be between 1 and 100")

    # BUG FIX: prevent SQL injection via sort_by — whitelist columns
    if sort_by not in ALLOWED_SORT_COLUMNS:
        raise HTTPException(
            status_code=422,
            detail=f"sort_by must be one of: {sorted(ALLOWED_SORT_COLUMNS)}",
        )
    if sort_dir not in ("asc", "desc"):
        raise HTTPException(status_code=422, detail="sort_dir must be 'asc' or 'desc'")

    # Validate status value. Accepts one status or a comma-separated list
    # (the Requirements page's Status filter is multi-select).
    status_list = [x.strip() for x in status.split(",") if x.strip()] if status else []
    for _st in status_list:
        if _st not in Requirement.VALID_STATUSES:
            raise HTTPException(
                status_code=422,
                detail=f"status must be one of: {sorted(Requirement.VALID_STATUSES)}",
            )

    query = select(Requirement)
    if len(status_list) == 1:
        query = query.where(Requirement.status == status_list[0])
    elif status_list:
        query = query.where(Requirement.status.in_(status_list))
    # Consultants only ever see requirements matched to THEM — all matches,
    # no time window (the Date filter narrows by received date). Enforced
    # here, not just hidden in the UI. MATCHING + APPLIED only (rejected /
    # not-eligible matches stay hidden).
    # Also enforce mode scoping: public requirements + private requirements from
    # their assigned recruiter(s) or their own email.
    if current_user.role == "CONSULTANT":
        _modes = await load_account_modes(db)  # mode lives on gmail_accounts (no per-row copy rewrite)
        own_consultant = (await db.execute(
            select(Consultant).where(Consultant.user_id == current_user.id)
        )).scalars().first()
        own_matches = select(RequirementConsultantMatch.requirement_id).where(
            RequirementConsultantMatch.consultant_id == (own_consultant.id if own_consultant else -1),
            RequirementConsultantMatch.status.in_(("MATCHING", "APPLIED")),
        )
        query = query.where(Requirement.id.in_(own_matches))

        # Mode scoping for consultant:
        if own_consultant:
            rec_assigned_q = select(User.email).join(
                RecruiterConsultant, RecruiterConsultant.recruiter_id == User.id
            ).where(
                RecruiterConsultant.consultant_id == own_consultant.id,
                RecruiterConsultant.is_active == True,
            )
            rec_emails = [r[0].lower().strip() for r in (await db.execute(rec_assigned_q)).all() if r[0]]
            if own_consultant.sales_recruiter_user_id:
                sr_res = await db.execute(select(User.email).where(User.id == own_consultant.sales_recruiter_user_id))
                sr_email = sr_res.scalar_one_or_none()
                if sr_email:
                    rec_emails.append(sr_email.lower().strip())
            user_email = (current_user.email or "").lower().strip()
            if user_email:
                rec_emails.append(user_email)
            rec_emails = list(set(rec_emails))

            if rec_emails:
                query = query.where(
                    public_or_own_clause(Requirement.mode, Requirement.account_email, _modes, rec_emails)
                )
            else:
                query = query.where(public_clause(Requirement.mode, Requirement.account_email, _modes))
        else:
            query = query.where(public_clause(Requirement.mode, Requirement.account_email, _modes))

        matched_only = False  # already scoped above; ignore the old N-day window

    elif current_user.role == "RECRUITER":
        # Mode scoping for recruiter:
        # Recruiter sees all public requirements + private requirements received on their own email
        user_email = (current_user.email or "").lower().strip()
        _modes = await load_account_modes(db)
        query = query.where(
            public_or_own_clause(Requirement.mode, Requirement.account_email, _modes, user_email)
        )
    _vis = (visibility or "").strip().lower()
    if _vis in ("public", "private"):
        _vis_modes = await load_account_modes(db)
        query = query.where(
            public_clause(Requirement.mode, Requirement.account_email, _vis_modes)
            if _vis == "public"
            else private_clause(Requirement.mode, Requirement.account_email, _vis_modes)
        )

    if matched_only:
        since = datetime.now(timezone.utc) - timedelta(days=matched_days)
        matched_subq = select(RequirementConsultantMatch.requirement_id).where(
            RequirementConsultantMatch.created_at >= since
        )
        # BUG FIX: matched_only previously checked whether ANY consultant
        # was matched to a requirement, not specifically the caller. A
        # consultant using this filter could see (and click Apply on)
        # requirements matched to someone else entirely, then hit a 403
        # from get_requirement_detail's real per-consultant ownership
        # check — "matched" and "matched to you" silently disagreed.
        # Scope to the caller's own matches when they're a consultant.
        if current_user.role == "CONSULTANT":
            cons_result = await db.execute(
                select(Consultant).where(Consultant.user_id == current_user.id)
            )
            consultant = cons_result.scalars().first()
            if consultant:
                matched_subq = matched_subq.where(
                    RequirementConsultantMatch.consultant_id == consultant.id
                )
            else:
                # No consultant profile at all — no matches are possible.
                matched_subq = matched_subq.where(False)
        query = query.where(Requirement.id.in_(matched_subq))

    filter_consultant_ids: list[int] = []
    if consultant_id:
        try:
            filter_consultant_ids = [int(x.strip()) for x in consultant_id.split(",") if x.strip()]
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid consultant_id format")
        if filter_consultant_ids:
            # BUG FIX: this subquery only checked RequirementConsultantMatch
            # itself — Pending Applications' equivalent query (matching_router.py
            # _base_stmt) also requires Consultant.status=="ACTIVE" and
            # User.is_authorized==True, so a match tied to an inactive or
            # deauthorized consultant could show up here but never on Pending
            # Applications. Joining the same two tables with the same gates
            # so both pages define "a real, current match" identically.
            matched_consultant_subq = (
                select(RequirementConsultantMatch.requirement_id)
                .join(Consultant, Consultant.id == RequirementConsultantMatch.consultant_id)
                .join(User, User.id == Consultant.user_id)
                .where(
                    RequirementConsultantMatch.consultant_id.in_(filter_consultant_ids),
                    RequirementConsultantMatch.status == "MATCHING",
                    Consultant.status == "ACTIVE",
                    User.is_authorized == True,
                )
            )
            # Recruiters can only filter by their own active roster — other
            # consultants' rows came back with an empty Matched Consultants
            # column (that column is roster-scoped further down).
            if current_user.role == "RECRUITER" and not RECRUITER_CAN_TARGET_ANY_CONSULTANT:
                matched_consultant_subq = matched_consultant_subq.where(
                    RequirementConsultantMatch.consultant_id.in_(
                        select(RecruiterConsultant.consultant_id).where(
                            RecruiterConsultant.recruiter_id == current_user.id,
                            RecruiterConsultant.is_active == True,
                        )
                    )
                )
            query = query.where(Requirement.id.in_(matched_consultant_subq))

    # New-match highlight (see matched_since above). new_match_subq is the
    # requirement ids with a match created since that time, for THIS caller.
    new_match_subq = None
    new_match_count = None
    if matched_since:
        try:
            since_dt = datetime.fromisoformat(matched_since.strip().replace("Z", "+00:00"))
            if since_dt.tzinfo is None:
                since_dt = since_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid matched_since format")
        _nm_where = [
            RequirementConsultantMatch.created_at >= since_dt,
            RequirementConsultantMatch.status.in_(("MATCHING", "APPLIED")),
        ]
        if current_user.role == "CONSULTANT":
            _own = (await db.execute(
                select(Consultant.id).where(Consultant.user_id == current_user.id)
            )).scalar_one_or_none()
            _nm_where.append(RequirementConsultantMatch.consultant_id == (_own if _own else -1))
        elif current_user.role == "RECRUITER":
            _nm_where.append(RequirementConsultantMatch.consultant_id.in_(
                select(RecruiterConsultant.consultant_id).where(
                    RecruiterConsultant.recruiter_id == current_user.id,
                    RecruiterConsultant.is_active == True,
                )
            ))
        if filter_consultant_ids:
            _nm_where.append(RequirementConsultantMatch.consultant_id.in_(filter_consultant_ids))
        new_match_subq = select(RequirementConsultantMatch.requirement_id).where(*_nm_where)
        new_match_count = int((await db.execute(
            select(func.count()).select_from(RequirementConsultantMatch).where(*_nm_where)
        )).scalar_one() or 0)
        if matched_since_only:
            query = query.where(Requirement.id.in_(new_match_subq))

    # work_mode: one value or a comma-separated list (multi-select).
    if work_mode:
        _wms = []
        for _w in work_mode.split(","):
            _n = _w.strip().upper().replace("-", "").replace(" ", "")
            if _n in ("REMOTE", "HYBRID", "ONSITE"):
                _wms.append(_n)
        if _wms:
            query = query.where(
                func.upper(func.replace(func.replace(Requirement.work_mode, "-", ""), " ", "")).in_(_wms)
            )

    # employment_type: one value or a comma-separated list (multi-select).
    if employment_type:
        raw_types = []
        for _e in employment_type.split(","):
            if _e.strip():
                for _t in _normalize_employment_type_filter(_e.strip()):
                    if _t not in raw_types:
                        raw_types.append(_t)
        if raw_types and DATABASE_URL.startswith("postgresql"):
            if len(raw_types) == 1:
                query = query.where(Requirement.employment_types.any(raw_types[0]))
            else:
                query = query.where(Requirement.employment_types.overlap(raw_types))

    if search:
        # BUG FIX: only matched role/vendor_email — searching by client,
        # vendor name, location, or rate (all shown as columns in the same
        # table) silently returned nothing. Broadened to every free-text
        # column an admin would plausibly search by.
        search_term = f"%{search}%"
        query = query.where(
            or_(
                Requirement.role.ilike(search_term),
                Requirement.vendor_email.ilike(search_term),
                Requirement.vendor.ilike(search_term),
                Requirement.client.ilike(search_term),
                Requirement.location.ilike(search_term),
                Requirement.rate.ilike(search_term),
                Requirement.work_mode.ilike(search_term),
            )
        )

    if not date_from and not matched_since:
        date_from = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d")

    if date_from:
        date_from = date_from.strip()
        try:
            from datetime import time
            if "T" in date_from:
                dt_from = datetime.fromisoformat(date_from.replace("Z", "+00:00"))
            else:
                dt_from = datetime.combine(datetime.strptime(date_from, "%Y-%m-%d").date(), time.min)
            if dt_from.tzinfo is None:
                dt_from = dt_from.replace(tzinfo=timezone.utc)
            query = query.where(Requirement.received_date >= dt_from)
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid date_from format")

    if date_to:
        date_to = date_to.strip()
        try:
            from datetime import time
            if "T" in date_to:
                dt_to = datetime.fromisoformat(date_to.replace("Z", "+00:00"))
            else:
                dt_to = datetime.combine(datetime.strptime(date_to, "%Y-%m-%d").date(), time.max)
            if dt_to.tzinfo is None:
                dt_to = dt_to.replace(tzinfo=timezone.utc)
            query = query.where(Requirement.received_date <= dt_to)
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid date_to format")

    # SAME-JOB COPIES: one vendor email received by several of our Gmail
    # accounts is saved once per private account (and again for a public
    # account processed later), so the same job was listed 3-4 times. Show
    # each job once: among the rows that already pass every filter above
    # (so a job can never vanish because its other copy is filtered out),
    # keep the copy that has a sent application, else the PUBLIC copy, else
    # the earliest. Same job = vendor email + role + JD hash + same 7-day
    # window (dedup.py's own identity). Display only -- no row is changed
    # or deleted. Postgres only; COLLAPSE_SAME_JOB_COPIES=0 switches it off.
    _collapse_on = (
        os.getenv("COLLAPSE_SAME_JOB_COPIES", "1").strip().lower() not in ("0", "false", "no", "off")
        and db.get_bind().dialect.name == "postgresql"
    )
    if _collapse_on:
        from sqlalchemy import cast as _cast, literal as _literal, Text as _Text
        _cmodes = await load_account_modes(db)
        _sent_reqs = (
            select(Application.requirement_id.label("sent_req_id"))
            .where(Application.status == "SENT", Application.requirement_id.isnot(None))
            .distinct()
            .cte("sent_reqs")
        )
        _crn = func.row_number().over(
            partition_by=[
                func.coalesce(Requirement.jd_hash, _literal("id:") + _cast(Requirement.id, _Text)),
                func.lower(func.trim(func.coalesce(Requirement.vendor_email, ""))),
                func.lower(func.trim(Requirement.role)),
                func.coalesce(func.floor(func.extract("epoch", Requirement.received_date) / 604800.0), -1),
            ],
            order_by=[
                case((_sent_reqs.c.sent_req_id.isnot(None), 0), else_=1),
                case((public_clause(Requirement.mode, Requirement.account_email, _cmodes), 0), else_=1),
                Requirement.id.asc(),
            ],
        )
        _cranked = (
            query.outerjoin(_sent_reqs, Requirement.id == _sent_reqs.c.sent_req_id)
            .with_only_columns(Requirement.id.label("rid"), _crn.label("rn"))
            .cte("collapsed_ranked")
        )
        base_select = select(Requirement).join(_cranked, Requirement.id == _cranked.c.rid).where(_cranked.c.rn == 1)
    else:
        base_select = query

    actual_sort = "received_date" if sort_by == "received_at" else sort_by
    sort_col = getattr(Requirement, actual_sort)
    # Tie-breaker on id: many rows share received_date/status, and without a
    # unique secondary key Postgres may order ties differently per query, so
    # rows repeated or went missing across pages.
    order_cols = [
        sort_col.desc() if sort_dir == "desc" else sort_col.asc(),
        Requirement.id.desc() if sort_dir == "desc" else Requirement.id.asc(),
    ]
    if new_match_subq is not None:
        # New matches first, then the caller's chosen order.
        order_cols.insert(0, case((Requirement.id.in_(new_match_subq), 0), else_=1))

    # BE-4: rank and page on ids only, then load just this page's rows,
    # without the job description (the list response does not include it).
    paged_query = (
        base_select.with_only_columns(Requirement.id, func.count().over().label("_total"))
        .order_by(*order_cols)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    raw_rows = (await db.execute(paged_query)).all()
    reqs = []
    if raw_rows:
        from sqlalchemy.orm import defer
        page_ids = [row[0] for row in raw_rows]
        by_id = {
            r.id: r
            for r in (await db.execute(
                select(Requirement).options(defer(Requirement.job_description)).where(Requirement.id.in_(page_ids))
            )).scalars().all()
        }
        reqs = [by_id[i] for i in page_ids if i in by_id]
    if raw_rows:
        total = int(raw_rows[0][1])
    elif page == 1:
        total = 0
    else:
        total = int((await db.execute(select(func.count()).select_from(base_select.subquery()))).scalar_one() or 0)
    if new_match_subq is not None and reqs:
        _flag_ids = {row[0] for row in (await db.execute(
            new_match_subq.where(RequirementConsultantMatch.requirement_id.in_([r.id for r in reqs]))
        )).all()}
        for r in reqs:
            r.new_match = r.id in _flag_ids
    if _collapse_on and reqs:
        _acc_map = await _received_accounts_for(
            db, [r.id for r in reqs], await load_account_modes(db),
            None if current_user.role == "ADMIN" else await _own_mailboxes(db, current_user),
        )
        for r in reqs:
            r.received_accounts = _acc_map.get(r.id, [])
    total_pages = math.ceil(total / page_size) if page_size > 0 else 0

    # Batch-load matched consultant names for this page in one query
    # (not per-row), scoped the same way as every other recruiter-facing
    # endpoint: RECRUITER sees only their active roster, ADMIN sees
    # everyone, CONSULTANT gets nothing here (not this endpoint's concern).
    if current_user.role in ("RECRUITER", "ADMIN") and reqs:
        req_ids = [r.id for r in reqs]
        matches_q = (
            select(RequirementConsultantMatch.requirement_id, Consultant.full_name, RequirementConsultantMatch, Consultant)
            .join(Consultant, Consultant.id == RequirementConsultantMatch.consultant_id)
            .where(
                RequirementConsultantMatch.requirement_id.in_(req_ids),
                # MATCHING = still a live match. APPLIED = a match that was
                # sent (email_queue flips the row on send) — still a match,
                # shown as "Applied" in the Matched card. REJECTED /
                # NOT_ELIGIBLE rows are history and stay out.
                RequirementConsultantMatch.status.in_(("MATCHING", "APPLIED")),
            )
        )
        if current_user.role == "RECRUITER" and not RECRUITER_CAN_TARGET_ANY_CONSULTANT:
            assigned_result = await db.execute(
                select(RecruiterConsultant.consultant_id).where(
                    RecruiterConsultant.recruiter_id == current_user.id,
                    RecruiterConsultant.is_active == True,
                )
            )
            assigned_ids = [row[0] for row in assigned_result.all()]
            matches_q = matches_q.where(RequirementConsultantMatch.consultant_id.in_(assigned_ids))

        # BUG FIX: when the caller filtered by specific consultant(s) via
        # ?consultant_id=, the Matched Consultants column still showed
        # EVERY consultant matched to the requirement, not just the
        # one(s) actually selected in the filter — confusing when you
        # picked one name and the row still listed a dozen others. Scope
        # the displayed names to the filter too, same as the requirements
        # list itself already is.
        if filter_consultant_ids:
            matches_q = matches_q.where(RequirementConsultantMatch.consultant_id.in_(filter_consultant_ids))

        from permission_service import is_open_for_application
        matches_by_req: dict[int, list[str]] = {}
        details_by_req: dict[int, list[dict]] = {}
        for req_id, name, m, c in (await db.execute(matches_q)).all():
            matches_by_req.setdefault(req_id, []).append(name)
            have = [x for x in (m.matched_skills or []) if x]
            lack = [x for x in (m.missing_skills or []) if x]
            total_jd = len(have) + len(lack)
            percent = round(len(have) * 100 / total_jd) if total_jd else int(round(float(m.match_score or 0)))
            first_role = (c.preferred_roles or "").split(",")[0].strip() or None
            exp = c.total_experience_years
            details_by_req.setdefault(req_id, []).append({
                "consultant_id": c.id,
                "name": name or "Unknown",
                "role": first_role,
                "location": c.current_location,
                "experience": (f"{float(exp):g} yrs" if exp is not None else None),
                "work_mode": c.preferred_locations,
                "availability": c.availability_status,
                "percent": max(0, min(100, percent)),
                "matching_skills": have,
                "missing_skills": lack,
                "apply_open": is_open_for_application(m.created_at),
            })
        for lst in details_by_req.values():
            lst.sort(key=lambda d: -d["percent"])

        for r in reqs:
            # matched_consultants is what's actually shown (the "Matched
            # Consultants" column) — matched_count was a separate numeric
            # column that got removed as redundant; nothing reads it
            # anymore.
            r.matched_consultants = matches_by_req.get(r.id, [])
            r.matched_details = details_by_req.get(r.id, [])

        # Which of those matched consultants already have a real SENT
        # application for this requirement — powers the "highlight
        # applied consultants" treatment in the Matched Consultants column.
        submitted_q = (
            select(
                Application.requirement_id,
                Consultant.full_name,
                Consultant.id,
                func.coalesce(Application.sent_at, Application.created_at),
                User.full_name,
            )
            .join(Consultant, Consultant.id == Application.consultant_id)
            .outerjoin(User, User.id == Application.recruiter_id)
            .where(
                Application.requirement_id.in_(req_ids),
                Application.status == "SENT",
            )
        )
        if current_user.role == "RECRUITER" and not RECRUITER_CAN_TARGET_ANY_CONSULTANT:
            submitted_q = submitted_q.where(Application.consultant_id.in_(assigned_ids))
        if filter_consultant_ids:
            submitted_q = submitted_q.where(Application.consultant_id.in_(filter_consultant_ids))

        submitted_by_req: dict[int, list[str]] = {}
        # (requirement, consultant) -> (latest sent time, sender name)
        applied_info: dict[tuple, tuple] = {}
        for req_id, name, cons_id, sent_at, sender_name in (await db.execute(submitted_q)).all():
            if name not in submitted_by_req.get(req_id, []):
                submitted_by_req.setdefault(req_id, []).append(name)
            prev = applied_info.get((req_id, cons_id))
            if prev is None or (sent_at and (prev[0] is None or sent_at > prev[0])):
                # No recruiter on the row = the consultant sent it themself.
                applied_info[(req_id, cons_id)] = (sent_at, sender_name or name)

        for r in reqs:
            r.submitted_consultants = submitted_by_req.get(r.id, [])
            applied_names = set(r.submitted_consultants)
            r.matched_details = [
                {
                    **d,
                    "applied": d["name"] in applied_names or (r.id, d["consultant_id"]) in applied_info,
                    "applied_at": (
                        applied_info[(r.id, d["consultant_id"])][0].isoformat()
                        if (r.id, d["consultant_id"]) in applied_info and applied_info[(r.id, d["consultant_id"])][0]
                        else None
                    ),
                    "applied_by": (
                        applied_info[(r.id, d["consultant_id"])][1]
                        if (r.id, d["consultant_id"]) in applied_info
                        else None
                    ),
                }
                for d in (r.matched_details or [])
            ]

        # Sent but not in the matched list -> "Applied, not matched" tab.
        matched_ids = {r.id: {d["consultant_id"] for d in (r.matched_details or [])} for r in reqs}
        unmatched_pairs = [
            (rq, cid) for (rq, cid) in applied_info if cid not in matched_ids.get(rq, set())
        ]
        unmatched_by_req: dict[int, list[dict]] = {}
        if unmatched_pairs:
            u_cids = {cid for _, cid in unmatched_pairs}
            u_rqs = {rq for rq, _ in unmatched_pairs}
            u_cons = {
                c.id: c
                for c in (await db.execute(select(Consultant).where(Consultant.id.in_(u_cids)))).scalars().all()
            }
            u_match = {
                (m.requirement_id, m.consultant_id): m
                for m in (
                    await db.execute(
                        select(RequirementConsultantMatch).where(
                            RequirementConsultantMatch.requirement_id.in_(u_rqs),
                            RequirementConsultantMatch.consultant_id.in_(u_cids),
                        )
                    )
                ).scalars().all()
            }
            for rq, cid in unmatched_pairs:
                c = u_cons.get(cid)
                m = u_match.get((rq, cid))
                percent = None
                if m is not None:
                    have = [x for x in (m.matched_skills or []) if x]
                    lack = [x for x in (m.missing_skills or []) if x]
                    total_jd = len(have) + len(lack)
                    percent = round(len(have) * 100 / total_jd) if total_jd else int(round(float(m.match_score or 0)))
                    percent = max(0, min(100, percent))
                sent_at, sender_name = applied_info[(rq, cid)]
                unmatched_by_req.setdefault(rq, []).append({
                    "consultant_id": cid,
                    "name": (c.full_name if c else None) or "Unknown",
                    "role": ((c.preferred_roles or "").split(",")[0].strip() or None) if c else None,
                    "location": c.current_location if c else None,
                    "percent": percent,
                    "match_status": m.status if m is not None else None,
                    "applied_at": sent_at.isoformat() if sent_at else None,
                    "applied_by": sender_name,
                })
            for lst in unmatched_by_req.values():
                lst.sort(key=lambda d: d["applied_at"] or "", reverse=True)
        for r in reqs:
            r.applied_unmatched = unmatched_by_req.get(r.id, [])

    # For a CONSULTANT viewing their own Requirements page, tell them
    # which of these requirements they've already sent an application
    # for — this is what the frontend's Apply link needs to switch to an
    # "Applied" badge instead of always showing "Apply", regardless of
    # whether it was actually sent.
    if current_user.role == "CONSULTANT" and reqs:
        cons_result = await db.execute(
            select(Consultant).where(Consultant.user_id == current_user.id)
        )
        consultant = cons_result.scalars().first()
        if consultant:
            req_ids = [r.id for r in reqs]
            applied_result = await db.execute(
                select(Application.requirement_id).where(
                    Application.consultant_id == consultant.id,
                    Application.requirement_id.in_(req_ids),
                    Application.status == "SENT",
                )
            )
            applied_ids = {row[0] for row in applied_result.all()}
            # A send still waiting in the queue counts too: email_queue.py
            # already refuses a second application for it.
            from models import EmailQueue
            queued_result = await db.execute(
                select(EmailQueue.requirement_id).where(
                    EmailQueue.consultant_id == consultant.id,
                    EmailQueue.requirement_id.in_(req_ids),
                    EmailQueue.status.in_(["QUEUED", "PROCESSING", "SENDING"]),
                )
            )
            applied_ids |= {row[0] for row in queued_result.all()}
            for r in reqs:
                r.already_applied = r.id in applied_ids

    from permission_service import open_requirement_ids
    _open_ids = await open_requirement_ids(db, current_user, reqs, filter_consultant_ids)
    for r in reqs:
        r.apply_open = r.id in _open_ids

    _live_modes = await load_account_modes(db)  # live Public/Private from gmail_accounts
    return PaginatedRequirements(
        data=[_serialize_requirement(r, _live_modes) for r in reqs],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
        new_match_count=new_match_count,
    )


class UpdateMeRequest(BaseModel):
    full_name: Optional[str] = None
    email: Optional[EmailStr] = None
    mobile_number: Optional[str] = None
    extension: Optional[str] = None
    linkedin_url: Optional[str] = None
    designation: Optional[str] = None
    email_signature: Optional[str] = None

    # CHANGE (Email Signature settings): Direct Number + Extension base
    # number are stored as "+1 (469) 392-4030" when they are valid US
    # numbers (the " EXT 123" part is kept). Anything else is saved exactly
    # as before -- no new rejections (contact_format.py).
    @field_validator("mobile_number")
    @classmethod
    def format_mobile_number(cls, v: Optional[str]) -> Optional[str]:
        return phone_for_storage(v)

    @field_validator("extension")
    @classmethod
    def format_extension(cls, v: Optional[str]) -> Optional[str]:
        return extension_for_storage(v)


@app.get("/auth/me")
async def get_me(
    current_user: User = Depends(get_current_user),
):
    return {
        "id": str(current_user.id),
        "full_name": current_user.full_name,
        "email": current_user.email,
        "role": current_user.role,
        "is_authorized": current_user.is_authorized,
        "is_active": current_user.is_authorized,
        "skills": current_user.skills if isinstance(current_user.skills, list) else [],
        "experience_years": float(current_user.experience_years) if current_user.experience_years is not None else None,
        # Needed by the Apply-to-Requirement page's signature preview (see
        # ApplyToRequirementPage.tsx) — these were already stored on the
        # user but never returned by this endpoint, so the frontend had no
        # way to show what the auto-appended signature will actually say.
        "mobile_number": current_user.mobile_number,
        "extension": current_user.extension,
        "linkedin_url": current_user.linkedin_url,
        "designation": current_user.designation,
        "email_signature": current_user.email_signature,
    }


_UNSAFE_HTML_TAGS = {
    "script", "style", "iframe", "object", "embed", "form",
    "input", "button", "link", "meta", "base", "svg", "math",
}


def _sanitize_email_signature(raw_html: str) -> str:
    """Strip active content (scripts, event handlers, javascript: URIs) from signature HTML."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup.find_all(_UNSAFE_HTML_TAGS):
        tag.decompose()
    for tag in soup.find_all(True):
        for attr in list(tag.attrs.keys()):
            attr_l = attr.lower()
            if attr_l.startswith("on") or attr_l == "srcdoc":
                del tag.attrs[attr]
                continue
            if attr_l in ("href", "src", "xlink:href"):
                val = tag.attrs[attr]
                if isinstance(val, list):
                    val = " ".join(val)
                val_norm = "".join(str(val).split()).lower()
                if val_norm.startswith(("javascript:", "vbscript:")):
                    del tag.attrs[attr]
                elif val_norm.startswith("data:") and not val_norm.startswith("data:image/"):
                    del tag.attrs[attr]
    return str(soup)


@app.put("/auth/me")
async def update_me(
    body: UpdateMeRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    new_token: Optional[str] = None
    if body.full_name is not None:
        current_user.full_name = body.full_name
    if body.email is not None:
        new_email = str(body.email).lower().strip()
        if new_email != (current_user.email or "").lower().strip():
            # SE-4: private requirements and mail follow the login email, so
            # only an admin may change one. An unchanged email is fine: the
            # Email Signature page sends it with every save.
            if current_user.role != "ADMIN":
                raise HTTPException(
                    status_code=403,
                    detail="Only an admin can change your login email. Please ask your admin.",
                )
            existing = (await db.execute(
                select(User.id).where(
                    func.lower(User.email) == new_email,
                    User.id != current_user.id,
                )
            )).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(status_code=409, detail="Email address is already in use.")
            current_user.email = new_email
            consultant = (await db.execute(
                select(Consultant).where(Consultant.user_id == current_user.id)
            )).scalars().first()
            if consultant is not None:
                consultant.email = new_email
            new_token = create_access_token(
                data={"sub": current_user.email, "role": current_user.role, "user_id": current_user.id}
            )
    if body.mobile_number is not None:
        current_user.mobile_number = body.mobile_number
    if body.extension is not None:
        current_user.extension = body.extension
    if body.linkedin_url is not None:
        current_user.linkedin_url = body.linkedin_url
    if body.designation is not None:
        current_user.designation = body.designation
    if body.email_signature is not None:
        current_user.email_signature = _sanitize_email_signature(body.email_signature)

    await db.commit()
    await db.refresh(current_user)
    payload = {
        "success": True,
        "user": {
            "id": str(current_user.id),
            "full_name": current_user.full_name,
            "email": current_user.email,
            "role": current_user.role,
        }
    }
    if new_token is not None:
        payload["access_token"] = new_token
    return payload


# ---------------------------------------------------------------------------
# Dynamic company banner — Spaces-backed, replaces the old static-file
# banner (static/email_assets/company_banner.png). See the comment on
# COMPANY_BANNER_S3_KEY in email_template.py and _resolve_banner_bytes in
# gmail_send_service.py for the full rationale: updating the banner here
# is immediately live everywhere (local + production, real sends +
# preview) with no file copying or redeploy — replace it once, done.
# ---------------------------------------------------------------------------

@app.get("/api/settings/company-banner")
async def get_company_banner():
    """
    Public (no auth) — streams the current company banner image. Used by
    the Email Preview modal's plain <img> tag (get_email_preview in phase7.py
    sets banner_src to this URL) — proxied through the API rather than a
    direct Spaces URL so the browser never needs a bucket CORS policy. Not
    sensitive (the same image is emailed to external vendors); uploading a
    replacement is admin-restricted below.
    """
    from gmail_send_service import _resolve_banner_bytes
    import mimetypes

    body, filename = await asyncio.to_thread(_resolve_banner_bytes)
    if body is None:
        raise HTTPException(status_code=404, detail="No company banner is set.")

    media_type = mimetypes.guess_type(filename or "banner.png")[0] or "image/png"
    return Response(content=body, media_type=media_type)


# SECURITY FIX: both image-upload endpoints below used to accept anything
# whose client-supplied Content-Type header started with "image/" — a
# header the client fully controls. That also let image/svg+xml through,
# which is XML and can carry an executable <script>, unlike a real raster
# image. This decodes the actual bytes with Pillow so only genuine
# PNG/JPEG/GIF/WEBP data is ever accepted, and returns the REAL detected
# content-type so a spoofed header can't cause a mismatched Content-Type
# on download either.
_IMAGE_EXT_BY_CONTENT_TYPE = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


MAX_IMAGE_UPLOAD_BYTES = 10 * 1024 * 1024


def _validate_and_normalize_image_upload(file_bytes: bytes) -> str:
    from PIL import Image
    import io as _io

    try:
        img = Image.open(_io.BytesIO(file_bytes))
        fmt = (img.format or "").upper()
        img.verify()
    except Exception:
        raise HTTPException(
            status_code=400,
            detail="File is not a valid image (SVG and other non-raster formats aren't supported).",
        )

    allowed_formats = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif", "WEBP": "image/webp"}
    if fmt not in allowed_formats:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported image format: {fmt or 'unknown'}. Use PNG, JPG, GIF, or WEBP.",
        )
    return allowed_formats[fmt]


@app.post("/api/v1/admin/settings/company-banner")
async def upload_company_banner(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    """
    Admin-only: replace the company banner shown in application-email
    signatures (both the real sent email and the Email Preview modal).
    Always uploaded to the SAME fixed Spaces key (COMPANY_BANNER_S3_KEY)
    so this simply overwrites the previous banner in place — no version
    tracking/cleanup needed, and every server/environment sharing the
    same Spaces bucket picks up the new one immediately on the very next
    send or preview, with no restart or redeploy.
    """
    if current_user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="Only admins can change the company banner.")

    file_bytes = await file.read(MAX_IMAGE_UPLOAD_BYTES + 1)
    if len(file_bytes) > MAX_IMAGE_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Image file must be 10 MB or smaller.")
    detected_content_type = _validate_and_normalize_image_upload(file_bytes)
    file.file.seek(0)

    from email_template import COMPANY_BANNER_S3_KEY
    from s3_service import upload_file_to_s3

    success = await asyncio.to_thread(
        upload_file_to_s3, file.file, COMPANY_BANNER_S3_KEY, content_type=detected_content_type
    )
    if not success:
        raise HTTPException(
            status_code=502,
            detail="Failed to upload banner to storage. Check Spaces/S3 credentials are configured.",
        )

    return {"success": True, "message": "Company banner updated — live on every send and preview immediately."}


# ---------------------------------------------------------------------------
# Signature images — inline images inside a user's custom email signature
# (Settings > Email Signature, ReactQuill editor). Quill's built-in image
# button base64-encodes whatever's picked directly into the saved HTML by
# default — looks fine in the editor, but Gmail/most clients strip inline
# data: URIs from a sent email body, so it silently disappears on
# delivery. These two endpoints mirror the company-banner pattern above:
# upload to Spaces once, then always serve through this backend proxy so
# the URL never expires and never needs a public bucket ACL. The Settings
# editor and the Apply-page signature preview just <img src> this URL
# directly (fine in-browser); the actual outbound email never uses this
# URL at all — see email_template.rewrite_signature_images_for_send,
# which re-embeds the same Spaces object as a real inline Content-ID
# attachment at send time instead.
# ---------------------------------------------------------------------------
SIGNATURE_IMAGE_S3_PREFIX = "signature-images/"


@app.post("/api/settings/signature-image")
async def upload_signature_image(
    request: Request,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    """Any authenticated user can upload an image into their own custom
    signature. Stored per-user (signature-images/{user_id}/{uuid}.ext) —
    each upload gets its own key (unlike the company banner's one fixed
    key) since a signature can hold more than one image and different
    users' signatures must never collide."""
    file_bytes = await file.read(MAX_IMAGE_UPLOAD_BYTES + 1)
    if len(file_bytes) > MAX_IMAGE_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Image file must be 10 MB or smaller.")
    detected_content_type = _validate_and_normalize_image_upload(file_bytes)
    file.file.seek(0)

    import uuid as _uuid
    from s3_service import upload_file_to_s3

    ext = _IMAGE_EXT_BY_CONTENT_TYPE.get(detected_content_type, ".png")
    s3_key = f"{SIGNATURE_IMAGE_S3_PREFIX}{current_user.id}/{_uuid.uuid4()}{ext}"

    success = await asyncio.to_thread(
        upload_file_to_s3, file.file, s3_key, content_type=detected_content_type
    )
    if not success:
        raise HTTPException(
            status_code=502,
            detail="Failed to upload image to storage. Check Spaces/S3 credentials are configured.",
        )

    # Absolute URL (not relative) — the Settings editor and the Apply-page
    # preview are served from a different origin than this API, so a
    # relative src would 404 there. Built from the request that received
    # this upload so it's correct locally (localhost) and in production
    # alike, with no hardcoded domain.
    url = str(request.base_url).rstrip("/") + f"/api/settings/signature-image/{s3_key}"
    return {"success": True, "key": s3_key, "url": url}


@app.get("/api/settings/signature-image/{s3_key:path}")
async def get_signature_image(s3_key: str):
    """Public (no auth) — the Settings editor and Apply-page preview both
    load this as a plain <img src>. Restricted to the signature-images/
    prefix so this can't be used to fetch arbitrary objects out of the
    bucket."""
    if not s3_key.startswith(SIGNATURE_IMAGE_S3_PREFIX):
        raise HTTPException(status_code=404, detail="Not found.")

    from s3_service import download_file_from_s3
    import mimetypes

    body, content_type = await asyncio.to_thread(download_file_from_s3, s3_key)
    if body is None:
        raise HTTPException(status_code=404, detail="Image not found.")

    media_type = content_type or mimetypes.guess_type(s3_key)[0] or "image/png"
    return Response(content=body, media_type=media_type)


@app.get("/health")
async def health_check():
    return {"status": "ok"}

# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

@app.get("/api/notifications", response_model=List[NotificationResponse])
async def get_notifications(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from notification_helper import list_for_user
    return [NotificationResponse(**d) for d in await list_for_user(db, current_user, 50)]


@app.get("/api/notifications/unread-count")
async def get_unread_notification_count(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Cheap count for the bell badge — avoids loading the whole list on every poll."""
    # Counted from the same composed list the bell shows, so the badge never
    # disagrees with the cards (a day's new matches are ONE card).
    from notification_helper import count_unread_for_user
    # A just-created "consultant removed" notice rides along so the bell can
    # toast it without opening the list (only for ~15 minutes).
    count, notice, last_activity_at = await count_unread_for_user(db, current_user)
    return {
        "unread_count": count,
        "notice": notice,
        # Lets the bell detect a same-day match top-up (card count unchanged,
        # but something genuinely new arrived) so it can still play its sound.
        "last_activity_at": last_activity_at.isoformat() if last_activity_at else None,
    }


@app.patch("/api/notifications/{notification_id}/read")
async def mark_notification_read(
    notification_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from notification_helper import mark_read
    if not await mark_read(db, current_user, notification_id):
        raise HTTPException(status_code=404, detail="Notification not found")
    return {"success": True}


@app.patch("/api/notifications/read-all")
async def mark_all_notifications_read(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await db.execute(
        update(Notification)
        .where(Notification.user_id == current_user.id, Notification.is_read == False)
        .values(is_read=True)
    )
    await db.commit()
    return {"success": True}