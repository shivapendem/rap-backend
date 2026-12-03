# phase8.py
# ---------------------------------------------------------------------------
# Phase 8 — Admin Monitoring & Observability
#
# Endpoints: audit logs, error queue, manual review, AI usage/cost tracking,
# dashboard stats, system health, duplicates view, applications view.
#
# Auth: uses your existing auth.py SECRET_KEY/ALGORITHM via decode_access_token.
# Admin-only — every route requires role == "ADMIN".
#
# Does NOT touch your existing User/Consultant/Requirement/Application tables
# for business logic — only reads/writes its own 6 monitoring tables.
# ---------------------------------------------------------------------------

import csv
import io
import logging
import math
import os
from datetime import datetime, timezone, date, timedelta
from zoneinfo import ZoneInfo
from typing import Optional, List

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, and_, or_, text
from sqlalchemy.future import select as fselect

from database import get_db
from auth import decode_access_token, get_current_user
from models import (
    Application,
    AuditLog,
    ProcessingError,
    ManualReviewQueue,
    AIUsageLog,
    AppSetting,
)
from phase8_audit_service import log_action, build_metadata_preview, describe_audit_rows
from phase8_ai_usage_service import get_budget_threshold, set_budget_threshold, estimate_cost
# Redis health check for the System health card (was phase8_cache.py,
# which was deleted). Optional: Redis being down never breaks the app.
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")


async def check_redis_health() -> bool:
    try:
        import redis.asyncio as aioredis
        r = await aioredis.from_url(REDIS_URL, decode_responses=True)
        await r.ping()
        await r.aclose()
        return True
    except Exception as e:
        logging.getLogger("rap.cache").warning(f"Redis health check failed: {e}")
        return False

router = APIRouter(prefix="/api/v1/admin", tags=["Phase 8 - Admin Monitoring"])

# Admin team's local calendar day for date-only filters below — was IST,
# now CST (US Central). Real IANA zone (not a fixed offset) so CST/CDT
# daylight-saving transitions are handled correctly.
_CST_ZONE = ZoneInfo("America/Chicago")

# The Error Queue groups messages in SQL with split_part, which Postgres has
# and the SQLite dev fallback does not — see errors_grouped.
try:
    from models import _is_postgres as _IS_POSTGRES
except Exception:  # pragma: no cover - defensive, models always defines it
    _IS_POSTGRES = False


# ---------------------------------------------------------------------------
# Auth dependency — built on your existing auth.py, Bearer-token style
# (separate from your cookie-based get_current_user, since Swagger/admin
# tools typically send "Authorization: Bearer <token>")
# ---------------------------------------------------------------------------

from fastapi.security import OAuth2PasswordBearer

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login", auto_error=False)


async def require_admin(
    request: Request,
    token: Optional[str] = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Accepts only a Bearer token from the Authorization header.

    SECURITY FIX: this used to trust the "role" claim inside the JWT alone,
    so a demoted, deactivated or even deleted admin kept full admin access
    until their token expired (24h) — and could create new admins with it.
    The role is now re-read from the database on every request through
    get_current_user (the same check every other router uses), which also
    rejects deactivated users and inactive consultants.

    Still returns {"sub": email, "role": ...} so every endpoint that reads
    current_user.get("sub") / .get("role") keeps working unchanged.
    """
    # get_current_user reads the Authorization header itself and raises 401
    # ("Not authenticated" / "Invalid token" / "Session expired" /
    # "User not found or inactive") exactly like the rest of the API.
    user = await get_current_user(request, db)
    if user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="Admin access required")
    return {"sub": user.email, "role": user.role}


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class AuditLogRowDTO(BaseModel):
    id: str
    actor_name: Optional[str] = None
    actor_role: Optional[str] = None
    action: str
    entity_type: Optional[str] = None
    entity_id: Optional[str] = None
    metadata_preview: str = ""
    ip_address: Optional[str] = None
    created_at: str
    # Readable form (dashboard Recent activity / Audit Logs): actor's name,
    # "assigned 8 consultants to" + target name + " · Surya P., +6",
    # a tag label and Field/Before/After changes for the detail popup.
    actor_display: Optional[str] = None
    verb: Optional[str] = None
    target: Optional[str] = None
    extra: Optional[str] = None
    tag: Optional[str] = None
    changes: List[dict] = []


class PaginatedAuditLogsDTO(BaseModel):
    data: List[AuditLogRowDTO]
    total: int
    page: int
    page_size: int
    total_pages: int


class CSVExportResponseDTO(BaseModel):
    success: bool
    message: str


class ProcessingErrorRowDTO(BaseModel):
    id: str
    source_type: Optional[str] = None
    source_id: Optional[str] = None
    error_stage: str
    error_message: str
    occurred_at: str
    resolved_at: Optional[str] = None
    # Exposed so the Error Queue can show state, the real stack trace and how
    # many times a row has already been retried. All are existing columns on
    # processing_errors that this endpoint simply never returned.
    status: Optional[str] = None
    stack_trace: Optional[str] = None
    retry_count: int = 0
    category: Optional[str] = None


class ErrorGroupDTO(BaseModel):
    """One cause, with every occurrence of it folded into a single row."""
    signature: str
    error_stage: str
    category: str
    count: int
    last_occurred: str
    sample_message: str
    sample_id: str
    source_type: Optional[str] = None


class ErrorGroupsDTO(BaseModel):
    data: List[ErrorGroupDTO]
    total_groups: int
    total_errors: int
    # True when the grouping was computed over a capped sample instead of the
    # whole table (the SQLite dev path, which has no split_part).
    approximate: bool = False


class ErrorSummaryDTO(BaseModel):
    total: int
    by_category: dict


class ErrorActionResultDTO(BaseModel):
    success: bool
    affected: int = 0
    requeued: int = 0
    message: str = ""


class ErrorBulkBody(BaseModel):
    action: str                       # "retry" | "dismiss"
    ids: Optional[List[str]] = None
    signature: Optional[str] = None   # with error_stage, acts on a whole group
    error_stage: Optional[str] = None
    date_filter: Optional[str] = None


class PaginatedErrorsDTO(BaseModel):
    data: List[ProcessingErrorRowDTO]
    total: int
    page: int
    page_size: int
    total_pages: int


class ReviewQueueRowDTO(BaseModel):
    id: str
    error_id: str
    status: str
    review_notes: Optional[str] = None
    created_at: str


class PaginatedReviewDTO(BaseModel):
    data: List[ReviewQueueRowDTO]
    total: int
    page: int
    page_size: int
    total_pages: int


class ReviewActionRequest(BaseModel):
    notes: Optional[str] = None
    correction_data: Optional[dict] = None


class OpenAIUsageDTO(BaseModel):
    tokens_limit: str
    tokens_remaining: str
    tokens_used_pct: float
    tokens_reset: str

class AIUsageStatsDTO(BaseModel):
    total_cost_usd: float
    total_calls: int
    budget_usd: float
    budget_used_pct: float
    # AI-USAGE FIX: optional extras (defaults keep older clients working)
    total_tokens: int = 0
    resume_generation_tokens: int = 0
    resume_generation_cost_usd: float = 0.0
    resume_generation_count: int = 0
    period: str = "month_to_date"


class SetBudgetRequest(BaseModel):
    budget_usd: float = Field(..., gt=0, description="AI spend budget in USD, must be greater than 0")


class EmailIntakeDayDTO(BaseModel):
    day: str
    Parsed: int = 0
    Parsed_NR: int = Field(0, alias="Parsed - NR")
    Parsed_Dup: int = Field(0, alias="Parsed - Dup")
    Failed: int = 0
    Pending: int = 0

    class Config:
        populate_by_name = True

class ErrorRateDTO(BaseModel):
    error_rate_pct: float
    trend: str
    prev_pct: float

class AIUsageLogRowDTO(BaseModel):
    id: str
    timestamp: str
    purpose: str
    model: str
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: float
    consultant_id: Optional[str] = None
    consultant_name: Optional[str] = None
    requirement_id: Optional[str] = None

class PaginatedAIUsageDTO(BaseModel):
    data: list[AIUsageLogRowDTO]
    total: int
    page: int
    page_size: int
    total_pages: int

class CostPerConsultantDTO(BaseModel):
    consultant_id: str
    consultant_name: str
    total_cost_usd: float
    total_resumes_generated: int
    avg_cost_per_resume_usd: float

class AdminStatsDTO(BaseModel):
    total_audit_events: int
    open_errors: int
    pending_reviews: int
    total_ai_cost_usd: float

class DashboardReportSummaryDTO(BaseModel):
    # Today (America/Chicago) only. emails_processed = real requirements
    # (gmail_emails.status_desc = 'Parsed') = public + private.
    emails_processed: int = 0
    emails_processed_public: int = 0
    emails_processed_private: int = 0
    jobs_applied: int = 0
    emails_sent: int = 0

class AdminDashboardSummaryDTO(BaseModel):
    # Top 6 stat cards
    emails_ingested_today: int
    unique_requirements_7d: int
    new_matches_7d: int
    applications_sent_7d: int
    open_errors: int
    ai_cost_month_usd: float
    # 4 sub-row stat cards
    classifier_health: "ClassifierHealthDTO"
    pending_applications_count: int
    openai_usage: "OpenAIUsageDTO"
    reports_summary: DashboardReportSummaryDTO

class ClassifierHealthDTO(BaseModel):
    unclassified_count: int
    processed_last_5_min: int
    last_classified_at: Optional[datetime] = None
    minutes_since_last_cycle: Optional[float] = None
    status: str  # "healthy" | "stuck" | "no_recent_activity"

class HealthIndicator(BaseModel):
    name: str
    status: str
    detail: Optional[str] = None


class SystemHealthDTO(BaseModel):
    status: str
    indicators: List[HealthIndicator]
    # Real measurements for the dashboard's "System health" widget. All
    # optional/defaulted so anything that only reads status/indicators is
    # unaffected. *_status are traffic lights: "green" | "amber" | "red".
    api_latency_ms: Optional[float] = None       # 5-minute average
    api_latency_samples: int = 0                 # requests behind that average
    api_latency_status: Optional[str] = None
    queue_depth: Optional[int] = None            # jobs waiting for a cron worker
    queue_breakdown: Optional[dict] = None
    queue_status: Optional[str] = None
    db_connections_used: Optional[int] = None
    db_connections_max: Optional[int] = None
    db_pool_usage_pct: Optional[float] = None
    db_pool_status: Optional[str] = None


class DuplicateGroupDTO(BaseModel):
    dedup_key: str
    role: str
    vendor_email: Optional[str] = None
    count: int
    first_seen: str
    last_seen: str
    raw_email_ids: List[str] = []


class PaginatedDuplicatesDTO(BaseModel):
    data: List[DuplicateGroupDTO]
    total: int
    page: int
    page_size: int
    total_pages: int


class ApplicationSentRowDTO(BaseModel):
    id: str
    timestamp: str
    consultant_name: str
    consultant_id: str
    requirement_id: str
    role: str
    vendor_email: str
    ats_score: Optional[float] = None
    resume_id: Optional[str] = None
    status: str
    candidate_id: Optional[str] = None
    job_posting_id: Optional[str] = None
    match_score: Optional[float] = None
    applied_at: Optional[str] = None
    # BUG FIX: client and gmail_message_id were UI table columns with no
    # backing field at all — always blank regardless of real data.
    # sent_by_name/role were completely missing too (frontend hardcoded
    # sentBy: ""). All populated below from real columns/joins.
    client: Optional[str] = None
    gmail_message_id: Optional[str] = None
    sent_by_name: Optional[str] = None
    sent_by_role: Optional[str] = None
    # Real file name of the attached resume (Resume column pill).
    resume_filename: Optional[str] = None
    # BUG FIX: "Applications Sent (7d)" undercounted real sends — the
    # frontend's date filter (admin.api.ts) already checked `sent_at`
    # first, before falling back to `timestamp` (created_at) or
    # `applied_at`, but this endpoint never returned sent_at at all. That
    # matters because created_at is set once at row creation and never
    # changes, and applied_at is preserved as-is on updates
    # (`existing_app.applied_at or now`) — neither refreshes when an
    # existing consultant+requirement Application row gets re-sent. Only
    # Application.sent_at is genuinely updated to "now" on every real
    # send, so it's the only field that correctly reflects recent activity
    # when re-applying to an existing match (which is the common case with
    # a large pre-existing match backlog).
    sent_at: Optional[str] = None
    # BUG FIX: resume_id alone (generated_resume_id) missed every
    # application sent via the email-queue/Apply flow, which never links
    # a GeneratedResume — only a raw attachment path. resume_available
    # reflects either source so the Resume column shows correctly for all
    # of them, not just the ATS-gated recruiter confirm-send flow.
    resume_available: bool = False
    # Shown in the tracker row and its email popup.
    consultant_email: Optional[str] = None
    error_message: Optional[str] = None


class PaginatedApplicationsDTO(BaseModel):
    data: List[ApplicationSentRowDTO]
    total: int
    page: int
    page_size: int
    total_pages: int
    # Counts per status for the tracker's "All Statuses" dropdown — same
    # filters as the list, ignoring status. Keys: ALL, SENT, PENDING, FAILED.
    status_counts: Optional[dict] = None


# ---------------------------------------------------------------------------
# Audit Logs
# ---------------------------------------------------------------------------

@router.get("/audit-logs", response_model=PaginatedAuditLogsDTO)
async def list_audit_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    action: Optional[str] = None,
    entity_type: Optional[str] = None,
    search: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    filters = []
    # Multi-select: comma-separated, e.g. action=USER_UPDATED,USER_CREATED
    action_list = [a.strip() for a in (action or "").split(",") if a.strip()]
    entity_list = [e.strip() for e in (entity_type or "").split(",") if e.strip()]
    if action_list:
        filters.append(AuditLog.action.in_(action_list))
    if entity_list:
        filters.append(AuditLog.entity_type.in_(entity_list))
    if date_from:
        # BUG FIX: date_to below appends "T23:59:59+00:00" so the compared
        # value is tz-aware, matching AuditLog.created_at's tz-aware
        # TIMESTAMP column — date_from was parsed bare, giving a naive
        # datetime compared against a tz-aware column. Match date_to's
        # handling so both ends of the range are interpreted the same way.
        filters.append(AuditLog.created_at >= datetime.fromisoformat(date_from + "T00:00:00+00:00"))
    if date_to:
        filters.append(AuditLog.created_at <= datetime.fromisoformat(date_to + "T23:59:59+00:00"))
    if search:
        filters.append(AuditLog.actor_name.ilike(f"%{search}%"))

    base_filter = and_(*filters) if filters else True

    total = (await db.execute(select(func.count()).select_from(AuditLog).where(base_filter))).scalar_one()

    rows = (await db.execute(
        select(AuditLog).where(base_filter).order_by(AuditLog.created_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()

    described = await describe_audit_rows(db, rows)

    def _readable_preview(r):
        d = described.get(r.id)
        if not d:
            return build_metadata_preview(r.meta)
        # Details column = the sentence without the actor (shown separately).
        return " ".join(p for p in (d["verb"], d["target"]) if p) + (d["extra"] or "")

    data = [
        AuditLogRowDTO(
            id=str(r.id),
            actor_name=r.actor_name,
            actor_role=r.actor_role,
            action=r.action,
            entity_type=r.entity_type,
            entity_id=r.entity_id,
            metadata_preview=_readable_preview(r),
            ip_address=r.ip_address,
            created_at=r.created_at.isoformat() if r.created_at else "",
            actor_display=(described.get(r.id) or {}).get("actor_display"),
            verb=(described.get(r.id) or {}).get("verb"),
            target=(described.get(r.id) or {}).get("target"),
            extra=(described.get(r.id) or {}).get("extra"),
            tag=(described.get(r.id) or {}).get("tag"),
            changes=(described.get(r.id) or {}).get("changes") or [],
        )
        for r in rows
    ]
    return PaginatedAuditLogsDTO(
        data=data, total=total, page=page, page_size=page_size,
        total_pages=math.ceil(total / page_size) or 1,
    )


class AuditLogFacetsDTO(BaseModel):
    actions: List[str]
    entity_types: List[str]


@router.get("/audit-logs/facets", response_model=AuditLogFacetsDTO)
async def get_audit_log_facets(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    """
    Real distinct action/entity_type values currently present in
    audit_logs — used to build the Action Type / Entity Type filter
    options dynamically.

    BUG FIX: the frontend's Action Type filter chips and Entity Type
    dropdown were a hardcoded guessed list (LOGIN, LOGOUT, GENERATE, SEND,
    CONNECT, DISCONNECT, MATCH, ERROR, PARSE, ARCHIVE / User, Requirement,
    Consultant, Resume, Email, OAuth, System) that doesn't match what this
    codebase actually logs anywhere (the real values written by
    log_action() are things like USER_CREATED, USER_UPDATED, USER_DELETED,
    USER_STATUS_CHANGED, CONSULTANT_ASSIGNED, ERROR_RETRY,
    REVIEW_APPROVED, REVIEW_REJECTED / User, Consultant, ManualReviewQueue,
    ProcessingError). Since the backend filter does an exact match
    (`AuditLog.action == action`), clicking any of the guessed chips
    filtered for a value that had never once been logged — always
    returning zero rows, which is exactly why the filter looked broken.
    """
    actions_result = await db.execute(
        select(AuditLog.action).where(AuditLog.action.isnot(None)).distinct().order_by(AuditLog.action)
    )
    entity_types_result = await db.execute(
        select(AuditLog.entity_type).where(AuditLog.entity_type.isnot(None)).distinct().order_by(AuditLog.entity_type)
    )
    return AuditLogFacetsDTO(
        actions=[row[0] for row in actions_result.all()],
        entity_types=[row[0] for row in entity_types_result.all()],
    )


# ---------------------------------------------------------------------------
# Applications management
# ---------------------------------------------------------------------------

from models import ApplicationsDetailView

@router.get("/applications", response_model=PaginatedApplicationsDTO)
async def list_applications(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    consultant_id: Optional[str] = None,
    requirement_id: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    sort_dir: str = Query("desc"),
    created_from: Optional[str] = None,
    # Day-wise filter (Today / 7 days / 30 days / Custom) — ISO timestamps.
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
) -> PaginatedApplicationsDTO:
    """Return paginated applications with optional filters."""
    filters = []
    # Day-wise filter: sent time, or created time for rows never sent.
    def _parse_dt(v: Optional[str]):
        if not v:
            return None
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date format")
    _from, _to = _parse_dt(date_from), _parse_dt(date_to)
    _when = func.coalesce(ApplicationsDetailView.sent_at, ApplicationsDetailView.created_at)
    if _from:
        filters.append(_when >= _from)
    if _to:
        filters.append(_when <= _to)
    # DASHBOARD FIX: optional date filter so the dashboard can get a real
    # count. "YYYY-MM-DD" = start of that day in US Central time.
    if created_from:
        try:
            _cf = created_from.strip()
            if len(_cf) == 10:
                _cf_dt = datetime.strptime(_cf, "%Y-%m-%d").replace(tzinfo=ZoneInfo("America/Chicago"))
            else:
                _cf_dt = datetime.fromisoformat(_cf.replace("Z", "+00:00"))
            filters.append(ApplicationsDetailView.created_at >= _cf_dt)
        except ValueError:
            pass
    if consultant_id:
        try:
            ids = [int(x.strip()) for x in consultant_id.split(",") if x.strip()]
            if ids:
                filters.append(ApplicationsDetailView.consultant_id.in_(ids))
        except ValueError:
            pass
    if requirement_id:
        try:
            filters.append(ApplicationsDetailView.requirement_id == int(requirement_id))
        except ValueError:
            pass
    # One or more statuses, comma-separated (multi-select Status dropdown).
    # FAILED also matches QUEUED (a failed application being replayed).
    # Kept aside so the status counts can ignore it.
    status_clause = None
    if status and status.strip():
        _vals = {v.strip().upper() for v in status.split(",") if v.strip()}
        if "FAILED" in _vals:
            _vals.add("QUEUED")
        status_clause = ApplicationsDetailView.status.in_(sorted(_vals))
    if search and search.strip():
        term = f"%{search.strip()}%"
        filters.append(
            or_(
                ApplicationsDetailView.consultant_name.ilike(term),
                ApplicationsDetailView.requirement_role.ilike(term),
                ApplicationsDetailView.requirement_vendor_email.ilike(term),
                ApplicationsDetailView.requirement_client.ilike(term),
            )
        )
    # Status counts for the "All Statuses" dropdown: every filter except status.
    _counts_q = select(ApplicationsDetailView.status, func.count(ApplicationsDetailView.application_id)).select_from(ApplicationsDetailView)
    if filters:
        _counts_q = _counts_q.where(and_(*filters))
    _by_status = {
        (st or "").upper(): n
        for st, n in (await db.execute(_counts_q.group_by(ApplicationsDetailView.status))).all()
    }
    status_counts = {
        "ALL": sum(_by_status.values()),
        "SENT": _by_status.get("SENT", 0),
        "PENDING": _by_status.get("PENDING", 0),
        "FAILED": _by_status.get("FAILED", 0) + _by_status.get("QUEUED", 0),
    }
    if status_clause is not None:
        filters.append(status_clause)

    base_filter = and_(*filters) if filters else True

    count_q = select(func.count(ApplicationsDetailView.application_id)).select_from(ApplicationsDetailView).where(base_filter)
    total = (await db.execute(count_q)).scalar_one()

    q = select(ApplicationsDetailView).where(base_filter)
    order = ApplicationsDetailView.created_at.desc() if sort_dir == "desc" else ApplicationsDetailView.created_at.asc()

    results = (await db.execute(
        q.order_by(order)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )).scalars().all()

    # consultant email + failure reason come straight from their own tables
    # (one extra query for this page) so the v_applications_detail view
    # doesn't need a migration.
    _ids = [r.application_id for r in results]
    _extra = {}
    if _ids:
        from models import Application as _App, Consultant as _Cons
        _rows = (await db.execute(
            select(_App.id, _App.error_message, _Cons.email)
            .join(_Cons, _Cons.id == _App.consultant_id)
            .where(_App.id.in_(_ids))
        )).all()
        _extra = {r[0]: (r[1], r[2]) for r in _rows}

    _resume_ids = [r.generated_resume_id for r in results if r.generated_resume_id]
    _resume_names = {}
    if _resume_ids:
        from models import GeneratedResume as _GR
        _resume_names = {
            r[0]: r[1]
            for r in (await db.execute(
                select(_GR.id, _GR.filename).where(_GR.id.in_(_resume_ids))
            )).all()
        }

    def _resume_name(row):
        name = _resume_names.get(row.generated_resume_id) if row.generated_resume_id else None
        if name:
            return name
        if row.resume_attachment_path:
            from email_queue import original_filename_from_ref
            return original_filename_from_ref(row.resume_attachment_path)
        return None

    data = [
        ApplicationSentRowDTO(
            resume_filename=_resume_name(row),
            consultant_email=(_extra.get(row.application_id) or (None, None))[1],
            error_message=((_extra.get(row.application_id) or (None, None))[0] if row.status == "FAILED" else None),
            id=str(row.application_id),
            timestamp=row.created_at.isoformat() if row.created_at else "",
            consultant_name=row.consultant_name if row.consultant_name else str(row.consultant_id),
            consultant_id=str(row.consultant_id),
            requirement_id=str(row.requirement_id),
            role=row.requirement_role if row.requirement_role else "UNKNOWN",
            vendor_email=row.vendor_email or "",
            ats_score=float(row.ats_score_at_send) if row.ats_score_at_send else None,
            resume_id=str(row.generated_resume_id) if row.generated_resume_id else None,
            status=row.status or "QUEUED",
            candidate_id=None,
            job_posting_id=None,
            match_score=None,
            applied_at=row.applied_at.isoformat() if row.applied_at else None,
            client=row.requirement_client,
            gmail_message_id=row.gmail_message_id,
            sent_by_name=row.recruiter_name or row.consultant_name,
            sent_by_role="RECRUITER" if row.recruiter_id else ("CONSULTANT" if row.consultant_id else None),
            sent_at=row.sent_at.isoformat() if row.sent_at else None,
            # BUG FIX: this only ever checked generated_resume_id, despite
            # this DTO field's own docstring above saying it should
            # reflect either source. generated_resume_id is only set by
            # the ATS-gated recruiter confirm-send flow — every
            # application sent through the ordinary Apply / email-queue
            # flow (the vast majority) attaches its resume via
            # resume_attachment_path instead and NEVER gets a
            # generated_resume_id, so the Resume column showed "—" for
            # nearly every row in the tracker regardless of whether a
            # resume actually went out. Requires resume_attachment_path
            # to be added to the v_applications_detail view — see the
            # MIGRATION REQUIRED note on that column in models.py.
            resume_available=bool(row.generated_resume_id or row.resume_attachment_path),
        )
        for row in results
    ]
    return PaginatedApplicationsDTO(
        data=data,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=math.ceil(total / page_size) or 1,
        status_counts=status_counts,
    )

@router.post("/applications", response_model=ApplicationSentRowDTO)
async def create_application(
    payload: ApplicationSentRowDTO,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
) -> ApplicationSentRowDTO:
    """Create a new application record. UI supplies required fields via payload."""
    new_app = Application(
        consultant_id=payload.consultant_id,
        requirement_id=payload.requirement_id,
        vendor_email=payload.vendor_email,
        status=payload.status,
        ats_score_at_send=payload.ats_score,
    )
    db.add(new_app)
    await db.commit()
    await db.refresh(new_app)
    return ApplicationSentRowDTO(
        id=str(new_app.id),
        timestamp=new_app.created_at.isoformat() if new_app.created_at else "",
        consultant_name=payload.consultant_name,
        consultant_id=new_app.consultant_id,
        requirement_id=new_app.requirement_id,
        role=payload.role,
        vendor_email=new_app.vendor_email,
        ats_score=None,
        resume_id=None,
        status=new_app.status,
    )


def _csv_cst(value) -> str:
    """UTC timestamp -> 'YYYY-MM-DD HH:MM:SS CDT/CST' in US Central."""
    if not value:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_CST_ZONE).strftime("%Y-%m-%d %H:%M:%S %Z")


@router.get("/audit-logs/export")
async def export_audit_logs_csv(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    rows = (await db.execute(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(5000))).scalars().all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "actor_name", "actor_role", "action", "entity_type", "entity_id", "created_at"])
    for r in rows:
        # CST fix: was r.created_at.isoformat() (UTC) -- the CSV now shows
        # the same US Central time the Audit Logs screen shows.
        writer.writerow([r.id, r.actor_name, r.actor_role, r.action, r.entity_type, r.entity_id,
                          _csv_cst(r.created_at)])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=audit_logs.csv"},
    )


# ---------------------------------------------------------------------------
# Error Queue
# ---------------------------------------------------------------------------

@router.get("/errors", response_model=PaginatedErrorsDTO)
async def list_errors(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    date_filter: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    status: Optional[str] = Query("OPEN", description="OPEN | CLOSED | ALL"),
    category: Optional[str] = None,
    error_stage: Optional[str] = None,
    signature: Optional[str] = None,
    search: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    # The category chips (Email, Database, ...) map to real stage names via
    # this cache. It used to be filled only by /errors/groups, so on a fresh
    # server the chips filtered nothing. Always refresh it first.
    await _refresh_stage_cache(db)
    filters = []
    # Only unresolved errors by default. The queue used to return dismissed
    # and resolved rows too, which is most of why the count ran to tens of
    # thousands; "ALL" keeps the old behaviour for anyone who wants it.
    if status and status.upper() != "ALL":
        filters.append(ProcessingError.status == status.upper())
    if error_stage:
        filters.append(ProcessingError.error_stage == error_stage)
    if category:
        stages = _stages_for_category(category)
        if stages is not None:
            filters.append(ProcessingError.error_stage.in_(stages))
    if signature:
        filters.append(ProcessingError.error_message.like(signature.rstrip() + "%"))
    if search and search.strip():
        term = f"%{search.strip()}%"
        filters.append(or_(
            ProcessingError.error_message.ilike(term),
            ProcessingError.error_stage.ilike(term),
            ProcessingError.source_id.ilike(term),
        ))
    # Date range (US Central calendar days, both ends included).
    filters.extend(_range_filters(date_from, date_to))
    if date_filter:
        try:
            d = date.fromisoformat(date_filter)
            # BUG FIX ("selecting the 11th shows the 12th's data"): this
            # used to treat date_filter as a UTC calendar day, but the
            # table renders occurred_at in the browser's local time
            # (ErrorTable.tsx: new Date(...).toLocaleString() with no
            # explicit UTC), and this app's admins are CST-based (US
            # Central time). Interpret the selected date as a CST/CDT
            # calendar day instead, matching what's actually shown in
            # the table. Uses a real zoneinfo timezone rather than a
            # fixed offset so the CST (UTC-6) / CDT (UTC-5) daylight-
            # saving switch is handled automatically instead of being
            # off by an hour for roughly half the year.
            start_local = datetime.combine(d, datetime.min.time(), tzinfo=_CST_ZONE)
            start_dt = start_local.astimezone(timezone.utc)
            end_dt = (start_local + timedelta(days=1)).astimezone(timezone.utc)
            filters.append(ProcessingError.occurred_at >= start_dt)
            filters.append(ProcessingError.occurred_at < end_dt)
        except ValueError:
            pass
            
    base_filter = and_(*filters) if filters else True

    total = (await db.execute(select(func.count()).select_from(ProcessingError).where(base_filter))).scalar_one()
    rows = (await db.execute(
        select(ProcessingError).where(base_filter).order_by(ProcessingError.occurred_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()

    data = [
        ProcessingErrorRowDTO(
            id=str(r.id), source_type=r.source_type, source_id=r.source_id,
            error_stage=r.error_stage, error_message=r.error_message,
            occurred_at=r.occurred_at.isoformat() if r.occurred_at else "",
            resolved_at=r.resolved_at.isoformat() if r.resolved_at else None,
            status=r.status, stack_trace=r.stack_trace, retry_count=r.retry_count or 0,
            category=_category_for_stage(r.error_stage),
        )
        for r in rows
    ]
    return PaginatedErrorsDTO(data=data, total=total, page=page, page_size=page_size,
                               total_pages=math.ceil(total / page_size) or 1)





# ---------------------------------------------------------------------------
# Error Queue: grouping, summary and actions
# ---------------------------------------------------------------------------

# Every error_stage the pipeline writes, bucketed into the handful of
# categories the Error Queue screen filters by.
_CATEGORY_RULES = [
    ("Email", ("email", "send", "gmail")),
    ("Parsing", ("parse", "parser", "extract", "ingest")),
    ("Matching", ("match",)),
    ("Resume", ("resume", "generate")),
    ("Database", ("db", "database", "migration", "sql")),
]


def _category_for_stage(stage: Optional[str]) -> str:
    st = (stage or "").lower()
    for name, needles in _CATEGORY_RULES:
        if any(n in st for n in needles):
            return name
    return "Other"


def _stages_for_category(category: str):
    """None = do not filter (unknown category)."""
    wanted = (category or "").strip().lower()
    if not wanted or wanted == "all":
        return None
    for name, _ in _CATEGORY_RULES:
        if name.lower() == wanted:
            return None if name == "Other" else _STAGE_CACHE.get(name)
    return None


# Filled lazily per request from the stages actually present in the table, so
# a new stage name starts being categorised without a code change.
_STAGE_CACHE: dict = {}


async def _refresh_stage_cache(db: AsyncSession) -> None:
    rows = (await db.execute(select(ProcessingError.error_stage).distinct())).scalars().all()
    buckets: dict = {}
    for st in rows:
        buckets.setdefault(_category_for_stage(st), []).append(st)
    _STAGE_CACHE.clear()
    _STAGE_CACHE.update(buckets)


def _range_filters(date_from: Optional[str], date_to: Optional[str]):
    """occurred_at between two US Central calendar days, both included."""
    out = []
    try:
        if date_from:
            d0 = date.fromisoformat(date_from)
            out.append(ProcessingError.occurred_at >= datetime.combine(d0, datetime.min.time(), tzinfo=_CST_ZONE).astimezone(timezone.utc))
        if date_to:
            d1 = date.fromisoformat(date_to)
            end_local = datetime.combine(d1, datetime.min.time(), tzinfo=_CST_ZONE) + timedelta(days=1)
            out.append(ProcessingError.occurred_at < end_local.astimezone(timezone.utc))
    except ValueError:
        pass
    return out


def _date_filters(date_filter: Optional[str]):
    out = []
    if date_filter:
        try:
            d = date.fromisoformat(date_filter)
            start_local = datetime.combine(d, datetime.min.time(), tzinfo=_CST_ZONE)
            out.append(ProcessingError.occurred_at >= start_local.astimezone(timezone.utc))
            out.append(ProcessingError.occurred_at < (start_local + timedelta(days=1)).astimezone(timezone.utc))
        except ValueError:
            pass
    return out


def _signature_of(message: str) -> str:
    """The part of a message before its first bracket, which is where the
    per-row detail (an address, an id) lives. 'Email not enabled for this
    user (a@b.com)' and the next 41,229 like it collapse to one signature."""
    return (message or "").split("(")[0].strip()


@router.get("/errors/summary", response_model=ErrorSummaryDTO)
async def errors_summary(
    date_filter: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    status: Optional[str] = Query("OPEN"),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
) -> ErrorSummaryDTO:
    """Counts per category, for the chips above the list."""
    filters = _date_filters(date_filter) + _range_filters(date_from, date_to)
    if status and status.upper() != "ALL":
        filters.append(ProcessingError.status == status.upper())
    base = and_(*filters) if filters else True

    rows = (await db.execute(
        select(ProcessingError.error_stage, func.count().label("n"))
        .where(base).group_by(ProcessingError.error_stage)
    )).all()

    by_cat: dict = {}
    total = 0
    for stage, n in rows:
        by_cat[_category_for_stage(stage)] = by_cat.get(_category_for_stage(stage), 0) + int(n)
        total += int(n)
    return ErrorSummaryDTO(total=total, by_category=by_cat)


@router.get("/errors/groups", response_model=ErrorGroupsDTO)
async def errors_grouped(
    date_filter: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    status: Optional[str] = Query("OPEN"),
    category: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
) -> ErrorGroupsDTO:
    """
    The Error Queue's default view: one row per cause instead of one row per
    occurrence. Tens of thousands of identical "Email not enabled for this
    user (...)" rows are a single group with a count, so the screen shows
    what is actually wrong rather than a wall of repeats.

    The grouping runs in SQL on Postgres (split_part on the first bracket).
    On the SQLite dev path there is no split_part, so it groups in Python
    over the most recent 5,000 rows and reports approximate = true.
    """
    await _refresh_stage_cache(db)

    filters = _date_filters(date_filter) + _range_filters(date_from, date_to)
    if status and status.upper() != "ALL":
        filters.append(ProcessingError.status == status.upper())
    if category and category.lower() != "all":
        stages = _stages_for_category(category)
        if stages is not None:
            filters.append(ProcessingError.error_stage.in_(stages))
    if search and search.strip():
        term = f"%{search.strip()}%"
        filters.append(or_(
            ProcessingError.error_message.ilike(term),
            ProcessingError.error_stage.ilike(term),
        ))
    base = and_(*filters) if filters else True

    total_errors = (await db.execute(
        select(func.count()).select_from(ProcessingError).where(base)
    )).scalar_one()

    groups = []
    approximate = False

    if _IS_POSTGRES:
        sig = func.btrim(func.split_part(ProcessingError.error_message, "(", 1))
        rows = (await db.execute(
            select(
                sig.label("sig"),
                ProcessingError.error_stage,
                func.count().label("n"),
                func.max(ProcessingError.occurred_at).label("last_at"),
                func.min(ProcessingError.error_message).label("sample"),
                func.min(ProcessingError.id).label("sample_id"),
                func.min(ProcessingError.source_type).label("source_type"),
            )
            .where(base)
            .group_by(sig, ProcessingError.error_stage)
            .order_by(func.count().desc())
            .limit(limit)
        )).all()
        for sg, stage, n, last_at, sample, sample_id, src in rows:
            groups.append(ErrorGroupDTO(
                signature=sg or (sample or "")[:120], error_stage=stage,
                category=_category_for_stage(stage), count=int(n),
                last_occurred=last_at.isoformat() if last_at else "",
                sample_message=sample or "", sample_id=str(sample_id), source_type=src,
            ))
    else:
        approximate = True
        recent = (await db.execute(
            select(ProcessingError).where(base)
            .order_by(ProcessingError.occurred_at.desc()).limit(5000)
        )).scalars().all()
        acc: dict = {}
        for r in recent:
            key = (_signature_of(r.error_message), r.error_stage)
            cur = acc.get(key)
            if cur is None:
                acc[key] = {"n": 1, "last": r.occurred_at, "sample": r.error_message,
                            "id": r.id, "src": r.source_type}
            else:
                cur["n"] += 1
                if r.occurred_at and (cur["last"] is None or r.occurred_at > cur["last"]):
                    cur["last"] = r.occurred_at
        for (sg, stage), v in sorted(acc.items(), key=lambda kv: -kv[1]["n"])[:limit]:
            groups.append(ErrorGroupDTO(
                signature=sg, error_stage=stage, category=_category_for_stage(stage),
                count=v["n"], last_occurred=v["last"].isoformat() if v["last"] else "",
                sample_message=v["sample"], sample_id=str(v["id"]), source_type=v["src"],
            ))

    return ErrorGroupsDTO(data=groups, total_groups=len(groups),
                          total_errors=int(total_errors), approximate=approximate)


async def _requeue_email_for(db: AsyncSession, err) -> bool:
    """A failed send is the one stage that can genuinely be run again: put its
    email back in the queue and let the existing worker send it. Returns True
    only when a queue item was actually re-queued."""
    if _category_for_stage(err.error_stage) != "Email":
        return False
    from models import EmailQueue
    ident = err.source_id
    if not ident or not str(ident).isdigit():
        return False
    item = (await db.execute(
        select(EmailQueue).where(EmailQueue.id == int(ident))
    )).scalars().first()
    if not item or item.status != "FAILED":
        return False
    item.status = "QUEUED"
    item.status_text = None
    item.scheduled_at = datetime.now(timezone.utc)
    return True


@router.get("/errors/{error_id}")
async def get_error_detail(
    error_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    """One error with its Entity Context filled in. The error rows rarely carry
    raw_email_id / requirement_id / consultant_id themselves, so they are
    followed from the thing that failed: an email-queue item leads to its
    requirement, consultant and the raw email the requirement came from."""
    err = (await db.execute(
        select(ProcessingError).where(ProcessingError.id == error_id)
    )).scalars().first()
    if not err:
        raise HTTPException(status_code=404, detail="Error not found")

    raw_email_id = err.raw_email_id
    requirement_id = err.requirement_id
    consultant_id = err.consultant_id
    extra: dict = {}
    if isinstance(err.additional_context, dict):
        extra.update({str(k): str(v) for k, v in err.additional_context.items() if v is not None})

    try:
        ident = err.source_id
        if (err.source_type or "").lower() == "email_queue" and ident and str(ident).isdigit():
            from models import EmailQueue
            item = (await db.execute(select(EmailQueue).where(EmailQueue.id == int(ident)))).scalars().first()
            if item:
                extra.setdefault("Queue item", str(item.id))
                if item.from_email:
                    extra.setdefault("From email", item.from_email)
                if item.to_email:
                    extra.setdefault("To email", item.to_email)
                if item.subject:
                    extra.setdefault("Subject", item.subject)
                consultant_id = consultant_id or (str(item.consultant_id) if item.consultant_id is not None else None)
                requirement_id = requirement_id or (str(item.requirement_id) if item.requirement_id is not None else None)
        if consultant_id and str(consultant_id).isdigit():
            from models import Consultant as _Cons
            c = (await db.execute(select(_Cons).where(_Cons.id == int(consultant_id)))).scalars().first()
            if c and c.full_name:
                extra.setdefault("Consultant", c.full_name)
        if requirement_id and str(requirement_id).isdigit():
            from models import Requirement as _Req
            rq = (await db.execute(select(_Req).where(_Req.id == int(requirement_id)))).scalars().first()
            if rq:
                raw_email_id = raw_email_id or (str(getattr(rq, "raw_email_id", None)) if getattr(rq, "raw_email_id", None) is not None else None)
                title = getattr(rq, "title", None) or getattr(rq, "job_title", None)
                if title:
                    extra.setdefault("Requirement", str(title))
    except Exception:
        # Context is a convenience: never let a lookup hide the error itself.
        pass

    return {
        "id": str(err.id),
        "source_type": err.source_type,
        "source_id": err.source_id,
        "error_stage": err.error_stage,
        "error_message": err.error_message,
        "occurred_at": err.occurred_at.isoformat() if err.occurred_at else "",
        "resolved_at": err.resolved_at.isoformat() if err.resolved_at else None,
        "status": err.status,
        "stack_trace": err.stack_trace,
        "retry_count": err.retry_count or 0,
        "category": _category_for_stage(err.error_stage),
        "raw_email_id": str(raw_email_id) if raw_email_id else None,
        "requirement_id": str(requirement_id) if requirement_id else None,
        "consultant_id": str(consultant_id) if consultant_id else None,
        "additional": extra,
    }


@router.post("/errors/{error_id}/retry", response_model=ErrorActionResultDTO)
async def retry_error(
    error_id: int,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
) -> ErrorActionResultDTO:
    """
    Records a retry attempt and, for a failed send, actually re-queues the
    email. Other stages have no automatic re-run yet, so the response says so
    rather than pretending the work was redone.
    """
    err = (await db.execute(select(ProcessingError).where(ProcessingError.id == error_id))).scalars().first()
    if not err:
        raise HTTPException(status_code=404, detail="Error not found")

    requeued = await _requeue_email_for(db, err)
    err.retry_count = (err.retry_count or 0) + 1
    err.last_retry_at = datetime.now(timezone.utc)
    if requeued:
        err.status = "CLOSED"
        err.resolved_at = datetime.now(timezone.utc)
    await db.commit()
    return ErrorActionResultDTO(
        success=True, affected=1, requeued=1 if requeued else 0,
        message="Email put back in the send queue." if requeued
        else "Attempt recorded. This stage has no automatic re-run, so fix the cause and the next run will pick it up.",
    )


@router.post("/errors/{error_id}/close", response_model=ErrorActionResultDTO)
async def close_error(
    error_id: int,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
) -> ErrorActionResultDTO:
    """Dismiss one error: it leaves the queue, nothing is reprocessed."""
    err = (await db.execute(select(ProcessingError).where(ProcessingError.id == error_id))).scalars().first()
    if not err:
        raise HTTPException(status_code=404, detail="Error not found")
    err.status = "CLOSED"
    err.resolved_at = datetime.now(timezone.utc)
    await db.commit()
    return ErrorActionResultDTO(success=True, affected=1, message="Error dismissed.")


@router.post("/errors/bulk", response_model=ErrorActionResultDTO)
async def bulk_error_action(
    body: ErrorBulkBody,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
) -> ErrorActionResultDTO:
    """
    Retry or dismiss many errors at once: either an explicit list of ids, or
    a whole group (its signature plus stage), which is what "Retry all" on a
    group card sends.
    """
    action = (body.action or "").lower()
    if action not in ("retry", "dismiss"):
        raise HTTPException(status_code=422, detail="action must be 'retry' or 'dismiss'")

    filters = [ProcessingError.status == "OPEN"]
    if body.ids:
        ids = [int(i) for i in body.ids if str(i).isdigit()][:5000]
        if not ids:
            raise HTTPException(status_code=422, detail="No valid error ids")
        filters.append(ProcessingError.id.in_(ids))
    elif body.signature is not None:
        filters.append(ProcessingError.error_message.like(body.signature.rstrip() + "%"))
        if body.error_stage:
            filters.append(ProcessingError.error_stage == body.error_stage)
        filters += _date_filters(body.date_filter)
    else:
        raise HTTPException(status_code=422, detail="Pass ids, or a signature")

    # Capped so one click can never run away with the whole table.
    rows = (await db.execute(
        select(ProcessingError).where(and_(*filters)).limit(5000)
    )).scalars().all()

    now = datetime.now(timezone.utc)
    requeued = 0
    for err in rows:
        if action == "retry":
            if await _requeue_email_for(db, err):
                requeued += 1
                err.status = "CLOSED"
                err.resolved_at = now
            err.retry_count = (err.retry_count or 0) + 1
            err.last_retry_at = now
        else:
            err.status = "CLOSED"
            err.resolved_at = now
    await db.commit()

    if action == "dismiss":
        msg = f"Dismissed {len(rows)} errors."
    elif requeued:
        msg = f"Re-queued {requeued} of {len(rows)} emails. The rest have no automatic re-run."
    else:
        msg = f"Recorded a retry on {len(rows)} errors. This stage has no automatic re-run."
    return ErrorActionResultDTO(success=True, affected=len(rows), requeued=requeued, message=msg)


# ---------------------------------------------------------------------------
# Manual Review Queue
# ---------------------------------------------------------------------------

@router.get("/review-queue", response_model=PaginatedReviewDTO)
async def list_review_queue(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    status: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    filters = [ManualReviewQueue.status == status] if status else []
    base_filter = and_(*filters) if filters else True

    total = (await db.execute(select(func.count()).select_from(ManualReviewQueue).where(base_filter))).scalar_one()
    rows = (await db.execute(
        select(ManualReviewQueue).where(base_filter).order_by(ManualReviewQueue.created_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()

    data = [
        ReviewQueueRowDTO(
            id=str(r.id), error_id=str(r.error_id), status=r.status,
            review_notes=r.review_notes,
            created_at=r.created_at.isoformat() if r.created_at else "",
        )
        for r in rows
    ]
    return PaginatedReviewDTO(data=data, total=total, page=page, page_size=page_size,
                               total_pages=math.ceil(total / page_size) or 1)


@router.post("/review-queue/{review_id}/approve")
async def approve_review(
    review_id: int,
    body: ReviewActionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    result = await db.execute(select(ManualReviewQueue).where(ManualReviewQueue.id == review_id))
    review = result.scalars().first()
    if not review:
        raise HTTPException(status_code=404, detail="Review item not found")
    review.status = "APPROVED"
    review.review_notes = body.notes
    review.correction_data = body.correction_data
    await log_action(db, "REVIEW_APPROVED",
        actor_user_id=current_user.get("sub"), actor_name=current_user.get("sub", ""),
        actor_role=current_user.get("role", ""), entity_type="ManualReviewQueue", entity_id=str(review_id))
    await db.commit()
    return {"success": True, "message": "Review approved."}


@router.post("/review-queue/{review_id}/reject")
async def reject_review(
    review_id: int,
    body: ReviewActionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    result = await db.execute(select(ManualReviewQueue).where(ManualReviewQueue.id == review_id))
    review = result.scalars().first()
    if not review:
        raise HTTPException(status_code=404, detail="Review item not found")
    review.status = "REJECTED"
    review.review_notes = body.notes
    await log_action(db, "REVIEW_REJECTED",
        actor_user_id=current_user.get("sub"), actor_name=current_user.get("sub", ""),
        actor_role=current_user.get("role", ""), entity_type="ManualReviewQueue", entity_id=str(review_id))
    await db.commit()
    return {"success": True, "message": "Review rejected."}


# ---------------------------------------------------------------------------
# AI Usage / Cost Tracking
# ---------------------------------------------------------------------------

@router.get("/ai-usage/logs", response_model=PaginatedAIUsageDTO)
async def ai_usage_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    sort_by: Optional[str] = Query("timestamp"),
    sort_dir: Optional[str] = Query("desc"),
    purpose: Optional[str] = None,
    consultant_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    filters = []
    if purpose:
        filters.append(AIUsageLog.purpose == purpose)
    if consultant_id:
        filters.append(AIUsageLog.consultant_id == consultant_id)
        
    base_filter = and_(*filters) if filters else True

    total = (await db.execute(select(func.count()).select_from(AIUsageLog).where(base_filter))).scalar_one()
    
    order_col = AIUsageLog.created_at
    if sort_by == "estimated_cost_usd":
        order_col = AIUsageLog.estimated_cost
    elif sort_by == "input_tokens":
        order_col = AIUsageLog.input_tokens
    
    if sort_dir == "asc":
        order_clause = order_col.asc()
    else:
        order_clause = order_col.desc()
        
    rows = (await db.execute(
        select(AIUsageLog).where(base_filter).order_by(order_clause)
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()

    data = [
        AIUsageLogRowDTO(
            id=str(r.id),
            timestamp=r.created_at.isoformat() if r.created_at else "",
            purpose=r.purpose,
            model=r.model,
            input_tokens=r.input_tokens,
            output_tokens=r.output_tokens,
            estimated_cost_usd=round(float(r.estimated_cost), 6) if r.estimated_cost else 0.0,
            consultant_id=r.consultant_id,
            consultant_name=r.consultant_name,
            requirement_id=r.requirement_id
        )
        for r in rows
    ]
    return PaginatedAIUsageDTO(data=data, total=total, page=page, page_size=page_size,
                               total_pages=math.ceil(total / page_size) or 1)

@router.get("/ai-usage/consultants", response_model=list[CostPerConsultantDTO])
async def ai_usage_consultants(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    query = (
        select(
            AIUsageLog.consultant_id,
            AIUsageLog.consultant_name,
            func.sum(AIUsageLog.estimated_cost).label("total_cost"),
            func.count().label("total_calls")
        )
        .where(AIUsageLog.consultant_id != None)
        .group_by(AIUsageLog.consultant_id, AIUsageLog.consultant_name)
    )
    
    res = await db.execute(query)
    rows = res.all()
    
    data = []
    for row in rows:
        c_id, c_name, t_cost, t_calls = row
        t_cost = float(t_cost or 0)
        data.append(CostPerConsultantDTO(
            consultant_id=c_id,
            consultant_name=c_name or c_id,
            total_cost_usd=round(t_cost, 4),
            total_resumes_generated=t_calls,
            avg_cost_per_resume_usd=round(t_cost / t_calls, 4) if t_calls > 0 else 0.0
        ))
    
    return sorted(data, key=lambda x: x.total_cost_usd, reverse=True)

async def _logged_openai_resume_usage(db: AsyncSession, since: datetime):
    """(tokens, cost_usd, count) of OpenAI calls WE logged in ai_usage_logs
    (AI resume tailoring, GPT-6 Luna, from rap_python_cron). OpenAI's own
    usage/costs API already includes these calls, so they are subtracted
    from the OpenAI totals to get email-parsing usage — otherwise every AI
    resume was counted twice (once as "Parsing", once as "Resume")."""
    row = (await db.execute(
        select(
            func.coalesce(func.sum(AIUsageLog.input_tokens + AIUsageLog.output_tokens), 0),
            func.coalesce(func.sum(AIUsageLog.estimated_cost), 0),
            func.count(AIUsageLog.id),
        ).where(
            AIUsageLog.created_at >= since,
            AIUsageLog.purpose != "email_parsing",
            AIUsageLog.model.ilike("gpt%"),
        )
    )).one()
    return int(row[0] or 0), float(row[1] or 0), int(row[2] or 0)


@router.get("/ai-usage/stats", response_model=AIUsageStatsDTO)
async def ai_usage_stats(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    import openai_usage_client as ouc

    month_ts = ouc.month_start_ts()
    try:
        cost_buckets = await ouc.fetch_costs_buckets(month_ts)
        usage_buckets = await ouc.fetch_usage_buckets(month_ts)
    except ouc.OpenAIUsageError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"OpenAI usage API unavailable: {e}")

    summary = ouc.summarize(usage_buckets or [], cost_buckets=cost_buckets)

    # Claude resume-generation usage this month (our own ai_usage_logs;
    # 'email_parsing' rows are excluded -- they are OpenAI, counted above).
    month_start = datetime.fromtimestamp(month_ts, timezone.utc)
    resume_tokens, resume_cost, resume_count = (await db.execute(
        select(
            func.coalesce(func.sum(AIUsageLog.input_tokens + AIUsageLog.output_tokens), 0),
            func.coalesce(func.sum(AIUsageLog.estimated_cost), 0),
            func.count(AIUsageLog.id),
        ).where(AIUsageLog.created_at >= month_start, AIUsageLog.purpose != "email_parsing")
    )).one()

    # OpenAI totals include the AI resume calls -> parsing = OpenAI - resumes.
    oa_res_tokens, oa_res_cost, oa_res_count = await _logged_openai_resume_usage(db, month_start)
    parsing_cost = max(0.0, float(summary["cost_usd"] or 0) - oa_res_cost)
    parsing_tokens = max(0, int(summary["tokens"] or 0) - oa_res_tokens)
    parsing_calls = max(0, int(summary["requests"] or 0) - oa_res_count)

    budget = await get_budget_threshold(db)
    # Budget covers ALL AI spend: email parsing + resume generation.
    total_cost = parsing_cost + float(resume_cost or 0)
    used_pct = (total_cost / budget * 100) if budget > 0 else 0.0
    return AIUsageStatsDTO(
        total_cost_usd=round(parsing_cost, 4),
        total_calls=parsing_calls,
        budget_usd=budget,
        budget_used_pct=round(used_pct, 2),
        total_tokens=parsing_tokens,
        resume_generation_tokens=int(resume_tokens or 0),
        resume_generation_cost_usd=round(float(resume_cost or 0), 4),
        resume_generation_count=int(resume_count or 0),
    )


@router.put("/ai-usage/budget", response_model=AIUsageStatsDTO)
async def update_ai_budget(
    body: SetBudgetRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    updated_by = current_user.get("sub")
    await set_budget_threshold(db, body.budget_usd, updated_by=updated_by)
    return AIUsageStatsDTO(total_cost_usd=0.0, total_calls=0, budget_usd=body.budget_usd, budget_used_pct=0.0)

def format_large_number(num: int) -> str:
    if num >= 1_000_000_000:
        return f"{num / 1_000_000_000:.1f}B".replace(".0B", "B")
    if num >= 1_000_000:
        return f"{num / 1_000_000:.1f}M".replace(".0M", "M")
    if num >= 1_000:
        return f"{num / 1_000:.1f}k".replace(".0k", "k")
    return str(num)


@router.get("/ai-usage/daily")
async def ai_usage_daily(
    days: int = Query(30, ge=1, le=365),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    import openai_usage_client as ouc

    start_ts = ouc.days_start_ts(days)
    try:
        cost_buckets = await ouc.fetch_costs_buckets(start_ts)
    except ouc.OpenAIUsageError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"OpenAI costs API unavailable: {e}")

    openai_daily = ouc.daily_costs_from_api(cost_buckets or [])

    start_dt = datetime.fromtimestamp(start_ts, timezone.utc)
    day_col = func.date(func.timezone("UTC", AIUsageLog.created_at))
    rows = (await db.execute(
        select(day_col, func.coalesce(func.sum(AIUsageLog.estimated_cost), 0))
        .where(AIUsageLog.created_at >= start_dt, AIUsageLog.purpose != "email_parsing")
        .group_by(day_col)
    )).all()
    resume_daily = {str(d): float(c or 0) for d, c in rows}
    # Same day split for OpenAI-billed resume calls (GPT-6 Luna): they are
    # inside openai_daily already, so take them out of the parsing line.
    oa_rows = (await db.execute(
        select(day_col, func.coalesce(func.sum(AIUsageLog.estimated_cost), 0))
        .where(AIUsageLog.created_at >= start_dt, AIUsageLog.purpose != "email_parsing",
               AIUsageLog.model.ilike("gpt%"))
        .group_by(day_col)
    )).all()
    for d, c in oa_rows:
        key = str(d)
        if key in openai_daily:
            openai_daily[key] = max(0.0, openai_daily[key] - float(c or 0))

    if cost_buckets is None and not resume_daily:
        return []
    all_days = sorted(set(openai_daily) | set(resume_daily))
    return [
        {"date": d, "cost_usd": openai_daily.get(d, 0.0), "resume_cost_usd": resume_daily.get(d, 0.0)}
        for d in all_days
    ]

# ---------------------------------------------------------------------------
# Dashboard Stats & System Health
# ---------------------------------------------------------------------------

@router.get("/email-intake-chart", response_model=list[EmailIntakeDayDTO])
async def email_intake_chart(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    from datetime import datetime, timedelta
    import zoneinfo
    
    tz = zoneinfo.ZoneInfo("America/Chicago")
    today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    
    # 7 days including today (today and 6 previous days)
    start_date = today - timedelta(days=6)
    
    # Aggregate directly in SQL by CST day instead of transferring tens of thousands of rows
    res = await db.execute(
        text("""
            SELECT 
                to_char(COALESCE(fetched_at, date) AT TIME ZONE 'America/Chicago', 'YYYY-MM-DD') AS day_key,
                COUNT(*) FILTER (WHERE status_desc = 'Parsed') AS parsed,
                COUNT(*) FILTER (WHERE status_desc = 'Parsed - NR') AS parsed_nr,
                COUNT(*) FILTER (WHERE status_desc = 'Parsed - Dup') AS parsed_dup,
                COUNT(*) FILTER (WHERE status_desc = 'Failed') AS failed,
                COUNT(*) FILTER (WHERE status_desc = 'Pending') AS pending,
                COUNT(*) FILTER (WHERE status_desc IS NULL AND processed = true) AS fallback_parsed,
                COUNT(*) FILTER (WHERE status_desc IS NULL AND (processed IS NULL OR processed = false)) AS fallback_pending
            FROM gmail_emails
            WHERE COALESCE(fetched_at, date) >= :start
            GROUP BY 1
        """),
        {"start": start_date.astimezone(zoneinfo.ZoneInfo("UTC"))}
    )
    rows = res.mappings().all()
    
    days = {}
    for i in range(7):
        d = (today - timedelta(days=6 - i))
        days[d.strftime("%Y-%m-%d")] = EmailIntakeDayDTO(
            day=d.strftime("%a")
        )
    
    for row in rows:
        day_key = row.get("day_key")
        if day_key not in days:
            continue
            
        bucket = days[day_key]
        bucket.Parsed = int(row.get("parsed") or 0) + int(row.get("fallback_parsed") or 0)
        bucket.Parsed_NR = int(row.get("parsed_nr") or 0)
        bucket.Parsed_Dup = int(row.get("parsed_dup") or 0)
        bucket.Failed = int(row.get("failed") or 0)
        bucket.Pending = int(row.get("pending") or 0) + int(row.get("fallback_pending") or 0)

    return list(days.values())

@router.get("/error-rate", response_model=ErrorRateDTO)
async def error_rate(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    from datetime import datetime, timedelta
    import zoneinfo
    
    tz = zoneinfo.ZoneInfo("America/Chicago")
    today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    
    seven_days_ago = today - timedelta(days=7)
    fourteen_days_ago = today - timedelta(days=14)
    
    # Current window (7 days ago to today)
    curr_emails_res = await db.execute(
        text("SELECT COUNT(*) FROM gmail_emails WHERE COALESCE(fetched_at, date) >= :start AND COALESCE(fetched_at, date) < :end"),
        {"start": seven_days_ago.astimezone(zoneinfo.ZoneInfo("UTC")), "end": today.astimezone(zoneinfo.ZoneInfo("UTC"))}
    )
    current_emails = curr_emails_res.scalar_one() or 0
    
    curr_errors_res = await db.execute(
        text("SELECT COUNT(*) FROM processing_errors WHERE occurred_at >= :start AND occurred_at < :end"),
        {"start": seven_days_ago.astimezone(zoneinfo.ZoneInfo("UTC")), "end": today.astimezone(zoneinfo.ZoneInfo("UTC"))}
    )
    current_errors = curr_errors_res.scalar_one() or 0
    
    # Previous window (14 days ago to 7 days ago)
    prev_emails_res = await db.execute(
        text("SELECT COUNT(*) FROM gmail_emails WHERE COALESCE(fetched_at, date) >= :start AND COALESCE(fetched_at, date) < :end"),
        {"start": fourteen_days_ago.astimezone(zoneinfo.ZoneInfo("UTC")), "end": seven_days_ago.astimezone(zoneinfo.ZoneInfo("UTC"))}
    )
    prev_emails = prev_emails_res.scalar_one() or 0
    
    prev_errors_res = await db.execute(
        text("SELECT COUNT(*) FROM processing_errors WHERE occurred_at >= :start AND occurred_at < :end"),
        {"start": fourteen_days_ago.astimezone(zoneinfo.ZoneInfo("UTC")), "end": seven_days_ago.astimezone(zoneinfo.ZoneInfo("UTC"))}
    )
    prev_errors = prev_errors_res.scalar_one() or 0
    
    error_rate_pct = (current_errors / current_emails * 100) if current_emails > 0 else 0.0
    prev_pct = (prev_errors / prev_emails * 100) if prev_emails > 0 else 0.0
    
    if abs(error_rate_pct - prev_pct) < 0.1:
        trend = "stable"
    elif error_rate_pct > prev_pct:
        trend = "up"
    else:
        trend = "down"
        
    return ErrorRateDTO(
        error_rate_pct=error_rate_pct,
        trend=trend,
        prev_pct=prev_pct
    )



# ---------------------------------------------------------------------------
# System health — real numbers for the admin dashboard widget
#
#   * API latency  : average duration of the HTTP requests this process served
#                    in the last 5 minutes (sampled by the timing middleware
#                    in main.py via record_api_latency()). In-memory and
#                    per-process, like the other counters in this app (the
#                    backend is run as a single uvicorn worker); it starts
#                    empty after a restart.
#   * Queue depth  : work waiting for the PM2 cron workers (this app has no
#                    Celery) -- reparse requests, re-match requests, queued
#                    outgoing application emails, emails the Gmail sync has
#                    not parsed yet, and emails waiting in the OpenAI batch
#                    pipeline.
#   * DB pool      : Postgres connections currently open to this database as
#                    a share of the server's max_connections (so it includes
#                    the cron workers too). Falls back to this process's own
#                    SQLAlchemy pool when pg_stat_activity isn't available.
# ---------------------------------------------------------------------------
import logging as _logging
import time as _time
from collections import deque as _deque

_health_log = _logging.getLogger("rap.health")

_API_LATENCY_WINDOW_SECONDS = 300
_api_latency_samples = _deque(maxlen=20000)  # (monotonic_seconds, duration_ms)


def record_api_latency(duration_ms: float) -> None:
    """Called by the timing middleware in main.py for each HTTP request."""
    _api_latency_samples.append((_time.monotonic(), float(duration_ms)))


def get_api_latency_5m():
    """(average_ms, sample_count) over the last 5 minutes, or (None, 0)."""
    cutoff = _time.monotonic() - _API_LATENCY_WINDOW_SECONDS
    while _api_latency_samples and _api_latency_samples[0][0] < cutoff:
        _api_latency_samples.popleft()
    snapshot = list(_api_latency_samples)
    if not snapshot:
        return None, 0
    return sum(ms for _, ms in snapshot) / len(snapshot), len(snapshot)


def _traffic_light(value, amber_at, red_at) -> str:
    if value is None:
        return "green"
    if value >= red_at:
        return "red"
    if value >= amber_at:
        return "amber"
    return "green"


async def _safe_count(db: AsyncSession, name: str, sql: str):
    try:
        return int((await db.execute(text(sql))).scalar() or 0)
    except Exception as e:
        await db.rollback()  # a failed statement poisons the Postgres transaction
        _health_log.warning("system-health: %s count failed: %s", name, e)
        return None


# The queue counts scan a few tables, so cache them briefly: several admins
# with the dashboard open still cost one set of queries per interval.
_QUEUE_CACHE: dict = {"at": 0.0, "value": None}
_QUEUE_CACHE_TTL_SECONDS = 10


async def _queue_depth(db: AsyncSession):
    """(total_or_None, breakdown) of jobs waiting for the cron workers."""
    now = _time.monotonic()
    if _QUEUE_CACHE["value"] is not None and now - _QUEUE_CACHE["at"] < _QUEUE_CACHE_TTL_SECONDS:
        return _QUEUE_CACHE["value"]

    breakdown = {
        # cron_reparse.py: "Reparse Requested" / "Reparsing"
        "reparse": await _safe_count(
            db, "reparse",
            "SELECT COUNT(*) FROM gmail_emails WHERE status_desc IN ('Reparse Requested', 'Reparsing')"),
        # cron_reparse.py: REMATCH_REQUESTED / REMATCHING
        "rematch": await _safe_count(
            db, "rematch",
            "SELECT COUNT(*) FROM requirements WHERE status IN ('REMATCH_REQUESTED', 'REMATCHING')"),
        # cron_email_queue.py: outgoing application emails
        "email_send": await _safe_count(
            db, "email_send",
            "SELECT COUNT(*) FROM email_queue WHERE status IN ('QUEUED', 'PROCESSING')"),
        # cron_gmail_sync.py -> requirements_sync.py: same selection rule the
        # sync uses (unparsed or auto-retryable failed emails inside the 14-day
        # window, no requirement yet, fewer than 3 recorded failures).
        "email_parse": await _safe_count(
            db, "email_parse",
            "SELECT COUNT(*) FROM gmail_emails ge "
            "WHERE (ge.status_desc IS NULL OR ge.status_desc = 'Pending' OR ge.status_desc = 'Failed') "
            "AND ge.date >= NOW() - INTERVAL '14 days' "
            "AND NOT EXISTS (SELECT 1 FROM requirements r WHERE r.raw_email_id = ge.id) "
            "AND (SELECT COUNT(*) FROM processing_errors pe "
            "     WHERE pe.source_type = 'gmail_emails' AND pe.source_id = CAST(ge.id AS TEXT)) < 3"),
        # cron_batch_submit.py / cron_batch_retrieve.py: OpenAI batch pipeline
        "batch_parse": await _safe_count(
            db, "batch_parse",
            "SELECT COUNT(*) FROM gmail_emails WHERE status_desc IN ('Batch Queued', 'Batch Submitted')"),
        # cron_resume_ai.py: AI resume tailoring (GPT-6 Luna)
        "resume_ai": await _safe_count(
            db, "resume_ai",
            "SELECT COUNT(*) FROM resumes WHERE status IN ('ai_queued', 'ai_running')"),
    }
    known = [v for v in breakdown.values() if v is not None]
    total = sum(known) if known else None
    _QUEUE_CACHE["at"], _QUEUE_CACHE["value"] = now, (total, breakdown)
    return total, breakdown


async def _db_connection_usage(db: AsyncSession):
    """(used, max, pct) -- or (None, None, None) if it can't be measured."""
    try:
        row = (await db.execute(text(
            "SELECT (SELECT COUNT(*) FROM pg_stat_activity WHERE datname = current_database()), "
            "current_setting('max_connections')::int"
        ))).first()
        used, limit = int(row[0]), int(row[1])
        if limit > 0:
            return used, limit, round(used * 100.0 / limit, 1)
    except Exception as e:
        await db.rollback()
        _health_log.info("system-health: pg_stat_activity unavailable (%s); using engine pool", e)
    try:
        from database import engine
        pool = engine.sync_engine.pool
        capacity = pool.size() + max(getattr(pool, "_max_overflow", 0), 0)
        if capacity > 0:
            used = pool.checkedout()
            return used, capacity, round(used * 100.0 / capacity, 1)
    except Exception as e:
        _health_log.info("system-health: engine pool usage unavailable: %s", e)
    return None, None, None


@router.get("/system-health", response_model=SystemHealthDTO)
async def system_health(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    indicators = []

    try:
        await db.execute(select(1))
        indicators.append(HealthIndicator(name="database", status="ok"))
    except Exception as e:
        indicators.append(HealthIndicator(name="database", status="error", detail=str(e)))

    redis_ok = await check_redis_health()
    indicators.append(HealthIndicator(name="redis", status="ok" if redis_ok else "unavailable"))

    overall = "ok" if all(i.status == "ok" for i in indicators if i.name == "database") else "degraded"

    latency_ms, latency_samples = get_api_latency_5m()
    queue_total, queue_breakdown = await _queue_depth(db)
    db_used, db_max, db_pct = await _db_connection_usage(db)

    return SystemHealthDTO(
        status=overall,
        indicators=indicators,
        api_latency_ms=round(latency_ms, 1) if latency_ms is not None else None,
        api_latency_samples=latency_samples,
        api_latency_status=_traffic_light(latency_ms, 500, 1000),   # normal under 500 ms
        queue_depth=queue_total,
        queue_breakdown=queue_breakdown,
        queue_status=_traffic_light(queue_total, 50, 200),          # normal under 50 jobs
        db_connections_used=db_used,
        db_connections_max=db_max,
        db_pool_usage_pct=db_pct,
        db_pool_status=_traffic_light(db_pct, 80, 90),              # normal under 80%
    )


# ---------------------------------------------------------------------------
# Duplicates view (reads PARSE audit events with is_duplicate flag)
# ---------------------------------------------------------------------------

@router.get("/duplicates", response_model=PaginatedDuplicatesDTO)
async def list_duplicates(
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db), _: dict = Depends(require_admin),
):
    result = await db.execute(
        select(AuditLog).where(AuditLog.action == "PARSE").order_by(AuditLog.created_at.desc())
    )
    dup_rows = [r for r in result.scalars().all() if (r.meta or {}).get("is_duplicate")]

    groups: dict = {}
    for r in dup_rows:
        meta = r.meta or {}
        key = meta.get("dedup_key", r.entity_id or "unknown")
        if key not in groups:
            groups[key] = {"dedup_key": key, "role": meta.get("role", "UNKNOWN"),
                           "vendor_email": meta.get("vendor_email"),
                           "raw_email_ids": [], "first_seen": r.created_at, "last_seen": r.created_at}
        groups[key]["raw_email_ids"].append(r.entity_id or "")
        if r.created_at < groups[key]["first_seen"]: groups[key]["first_seen"] = r.created_at
        if r.created_at > groups[key]["last_seen"]:  groups[key]["last_seen"] = r.created_at

    group_list = sorted(groups.values(), key=lambda g: g["last_seen"], reverse=True)
    total = len(group_list)
    page_data = group_list[(page - 1) * page_size: page * page_size]

    return PaginatedDuplicatesDTO(
        data=[DuplicateGroupDTO(
            dedup_key=g["dedup_key"], role=g["role"], vendor_email=g["vendor_email"],
            count=len(g["raw_email_ids"]),
            first_seen=g["first_seen"].isoformat() if hasattr(g["first_seen"], "isoformat") else str(g["first_seen"]),
            last_seen=g["last_seen"].isoformat() if hasattr(g["last_seen"], "isoformat") else str(g["last_seen"]),
            raw_email_ids=g["raw_email_ids"][:10],
        ) for g in page_data],
        total=total, page=page, page_size=page_size, total_pages=math.ceil(total / page_size) or 1,
    )


# ---------------------------------------------------------------------------
# Applications Sent view (reads SEND audit events)
# ---------------------------------------------------------------------------

@router.get("/applications-feed", response_model=PaginatedApplicationsDTO)
async def list_applications_feed(
    page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
    sort_dir: str = Query("desc"), consultant_id: Optional[str] = None,
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    db: AsyncSession = Depends(get_db), _: dict = Depends(require_admin),
):
    filters = [AuditLog.action.in_(["SEND", "APPLICATION_SENT"])]
    # Same date_from tz-consistency fix as list_audit_logs above.
    if date_from: filters.append(AuditLog.created_at >= datetime.fromisoformat(date_from + "T00:00:00+00:00"))
    if date_to: filters.append(AuditLog.created_at <= datetime.fromisoformat(date_to + "T23:59:59+00:00"))
    # BUG FIX: consultant_id was being filtered in Python AFTER the DB
    # already paginated (.offset()/.limit()) on the unfiltered set — total
    # counted every send regardless of consultant, and any given page could
    # come back empty even when the filtered consultant had matching rows
    # elsewhere in the full result set. Push the filter into the JSONB
    # query itself so counting and pagination both reflect the actual
    # filtered set.
    if consultant_id:
        filters.append(AuditLog.meta["consultant_id"].astext == consultant_id)

    total = (await db.execute(select(func.count()).select_from(AuditLog).where(and_(*filters)))).scalar_one()
    order = AuditLog.created_at.desc() if sort_dir == "desc" else AuditLog.created_at.asc()
    rows = (await db.execute(
        select(AuditLog).where(and_(*filters)).order_by(order)
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()

    data = []
    for r in rows:
        meta = r.meta or {}
        data.append(ApplicationSentRowDTO(
            id=str(r.id), timestamp=r.created_at.isoformat() if r.created_at else "",
            consultant_name=meta.get("consultant_name", r.actor_name or ""),
            consultant_id=meta.get("consultant_id", r.actor_user_id or ""),
            requirement_id=meta.get("requirement_id", r.entity_id or ""),
            role=meta.get("role", "UNKNOWN"),
            vendor_email=meta.get("recipient", meta.get("vendor_email", "")),
            ats_score=meta.get("ats_score"), resume_id=meta.get("resume_id"),
            status=meta.get("delivery_status", "SENT"),
        ))
    return PaginatedApplicationsDTO(data=data, total=total, page=page,
        page_size=page_size, total_pages=math.ceil(total / page_size) or 1)


@router.get("/dashboard-summary", response_model=AdminDashboardSummaryDTO)
async def get_dashboard_summary(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    """
    Consolidated single endpoint for the Admin Dashboard.
    Groups the 6 top-row cards, Classifier Status, Pending Applications,
    OpenAI Usage Limits, and 7-Day Reporting Summary into a single request,
    eliminating 10+ separate round-trips and OPTIONS pre-flights on dashboard mount.
    """
    import os
    import openai_usage_client as ouc
    from models import Requirement, RequirementConsultantMatch, EmailQueue

    now_utc = datetime.now(timezone.utc)
    seven_days_ago = now_utc - timedelta(days=7)
    now_cst = now_utc.astimezone(_CST_ZONE)
    today_start_cst = now_cst.replace(hour=0, minute=0, second=0, microsecond=0)
    today_start_utc = today_start_cst.astimezone(timezone.utc)
    month_start_utc = now_utc.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    # 1. Emails Ingested Today
    emails_ingested_today = (await db.execute(
        text("SELECT COUNT(*) FROM gmail_emails WHERE date >= :date_from"),
        {"date_from": today_start_utc}
    )).scalar_one()

    # 2. Unique Requirements (7d)
    unique_req_7d = (await db.execute(
        select(func.count()).select_from(Requirement).where(Requirement.received_date >= seven_days_ago)
    )).scalar_one()

    # 3. New Matches (7d)
    new_matches_7d = (await db.execute(
        select(func.count(func.distinct(RequirementConsultantMatch.requirement_id)))
        .where(RequirementConsultantMatch.created_at >= seven_days_ago)
    )).scalar_one()

    # 4. Applications Sent (7d)
    apps_sent_7d = (await db.execute(
        select(func.count()).select_from(Application)
        .where(Application.status == "SENT", Application.sent_at >= seven_days_ago)
    )).scalar_one()

    # 5. Open Errors
    open_errors = (await db.execute(
        select(func.count()).select_from(ProcessingError).where(ProcessingError.status == "OPEN")
    )).scalar_one()

    # 6. AI Cost this month — same formula as the AI Usage page:
    # email parsing (OpenAI bill minus the GPT-6 Luna resume calls it already
    # contains) + every resume generation we logged. Before, resume calls were
    # counted twice (inside the OpenAI bill AND from ai_usage_logs).
    claude_cost = (await db.execute(
        select(func.coalesce(func.sum(AIUsageLog.estimated_cost), 0))
        .where(AIUsageLog.created_at >= month_start_utc, AIUsageLog.purpose != "email_parsing")
    )).scalar_one()

    openai_cost = 0.0
    openai_total_tokens = 0
    try:
        month_ts = ouc.month_start_ts()
        cost_buckets = await ouc.fetch_costs_buckets(month_ts)
        usage_buckets = await ouc.fetch_usage_buckets(month_ts)
        summary = ouc.summarize(usage_buckets or [], cost_buckets=cost_buckets)
        openai_cost = summary["cost_usd"]
        openai_total_tokens = summary["tokens"]
    except Exception:
        pass

    _oa_tok, oa_res_cost, _oa_cnt = await _logged_openai_resume_usage(db, month_start_utc)
    parsing_cost = max(0.0, float(openai_cost or 0) - oa_res_cost) if openai_cost else 0.0
    ai_cost_month_usd = round(float(claude_cost or 0) + parsing_cost, 2)

    # 7. Classifier Health
    unclassified_count = (await db.execute(
        text("SELECT COUNT(*) FROM gmail_emails WHERE (category IS NULL OR category = 'unclassified') AND (status_desc IS NULL OR status_desc = 'Pending')")
    )).scalar_one()

    processed_last_5_min = (await db.execute(
        text("SELECT COUNT(*) FROM gmail_emails WHERE classified_at > now() - interval '5 minutes'")
    )).scalar_one()

    last_classified_at = (await db.execute(
        text("SELECT MAX(classified_at) FROM gmail_emails WHERE classified_at IS NOT NULL")
    )).scalar_one()

    minutes_since_last_cycle = None
    if last_classified_at:
        if last_classified_at.tzinfo is None:
            last_classified_at = last_classified_at.replace(tzinfo=timezone.utc)
        minutes_since_last_cycle = (now_utc - last_classified_at).total_seconds() / 60

    if minutes_since_last_cycle is not None and minutes_since_last_cycle > 5:
        classifier_status = "no_recent_activity"
    elif processed_last_5_min == 0 and unclassified_count > 100:
        classifier_status = "stuck"
    else:
        classifier_status = "healthy"

    classifier_health_dto = ClassifierHealthDTO(
        unclassified_count=unclassified_count,
        processed_last_5_min=processed_last_5_min,
        last_classified_at=last_classified_at,
        minutes_since_last_cycle=minutes_since_last_cycle,
        status=classifier_status,
    )

    # 8. Pending Applications count (total active matches awaiting review in the pending window)
    from models import Consultant, User
    from sqlalchemy.sql import exists
    from matching_router import PENDING_WINDOW_DAYS

    pending_cutoff = now_utc - timedelta(days=PENDING_WINDOW_DAYS)
    applied_exists = exists().where(
        Application.requirement_id == RequirementConsultantMatch.requirement_id,
        Application.consultant_id == RequirementConsultantMatch.consultant_id,
        Application.status == "SENT",
    )

    pending_apps_count = (await db.execute(
        select(func.count()).select_from(RequirementConsultantMatch)
        .join(Requirement, RequirementConsultantMatch.requirement_id == Requirement.id)
        .join(Consultant, RequirementConsultantMatch.consultant_id == Consultant.id)
        .join(User, User.id == Consultant.user_id)
        .where(
            Consultant.status == "ACTIVE",
            User.is_authorized == True,
            RequirementConsultantMatch.status == "MATCHING",
            ~applied_exists,
            RequirementConsultantMatch.created_at >= pending_cutoff,
        )
    )).scalar_one()

    # 9. OpenAI Limits
    openai_limit = int(os.getenv("OPENAI_MONTHLY_TOKEN_LIMIT", "300000000"))
    remaining_tokens = max(0, openai_limit - openai_total_tokens)
    used_pct = (openai_total_tokens / openai_limit) * 100.0 if openai_limit > 0 else 0.0
    openai_usage_dto = OpenAIUsageDTO(
        tokens_limit=format_large_number(openai_limit),
        tokens_remaining=format_large_number(remaining_tokens),
        tokens_used_pct=round(used_pct, 2),
        tokens_reset="End of Month"
    )

    # 10. Reporting Summary (TODAY, America/Chicago — same "Today" as the
    # Reporting page). Requirements = PARSED requirement emails only
    # (gmail_emails.status_desc = 'Parsed'; no Parsed - NR / Parsed - Dup /
    # Pending / Failed), split Public + Private with the account_mode rule —
    # identical to reports_router's "Requirements Received" card.
    from account_mode import load_account_modes
    _modes = await load_account_modes(db)
    # Today window = CST midnight -> now (same start/end as the Reporting
    # page's "Today"), so future-dated emails can't inflate the card.
    _rp: dict = {"rr_start": today_start_utc, "rr_end": now_utc}
    _norm = "LOWER(TRIM(COALESCE(ge.account_email, '')))"

    def _in_list(values, tag):
        keys = []
        for i, v in enumerate(sorted(values)):
            k = f"rr_{tag}_{i}"
            _rp[k] = v
            keys.append(f":{k}")
        return ", ".join(keys)

    _priv_parts = []
    if _modes.private:
        _priv_parts.append(f"{_norm} IN ({_in_list(_modes.private, 'p')})")
    _unlinked = "COALESCE(ge.mode, 'public') <> 'public'"
    if _modes.known:
        _unlinked = f"({_unlinked} AND {_norm} NOT IN ({_in_list(_modes.known, 'k')}))"
    _priv_parts.append(_unlinked)
    _priv_sql = "(" + " OR ".join(_priv_parts) + ")"

    _rr = (await db.execute(text(f"""
        SELECT
            COUNT(*) FILTER (WHERE NOT {_priv_sql}) AS pub,
            COUNT(*) FILTER (WHERE {_priv_sql}) AS priv
        FROM gmail_emails ge
        WHERE ge.status_desc = 'Parsed' AND ge.date >= :rr_start AND ge.date <= :rr_end
    """), _rp)).one()
    rep_public = int(_rr.pub or 0)
    rep_private = int(_rr.priv or 0)

    rep_jobs_applied = (await db.execute(
        select(func.count()).select_from(Application)
        .where(Application.status == "SENT", Application.sent_at >= today_start_utc, Application.sent_at <= now_utc)
    )).scalar_one()

    rep_emails_sent = (await db.execute(
        select(func.count()).select_from(EmailQueue)
        .where(EmailQueue.status == "SENT", EmailQueue.created_at >= today_start_utc, EmailQueue.created_at <= now_utc)
    )).scalar_one()

    reports_summary_dto = DashboardReportSummaryDTO(
        emails_processed=rep_public + rep_private,
        emails_processed_public=rep_public,
        emails_processed_private=rep_private,
        jobs_applied=rep_jobs_applied,
        emails_sent=rep_emails_sent,
    )

    return AdminDashboardSummaryDTO(
        emails_ingested_today=emails_ingested_today,
        unique_requirements_7d=unique_req_7d,
        new_matches_7d=new_matches_7d,
        applications_sent_7d=apps_sent_7d,
        open_errors=open_errors,
        ai_cost_month_usd=ai_cost_month_usd,
        classifier_health=classifier_health_dto,
        pending_applications_count=pending_apps_count,
        openai_usage=openai_usage_dto,
        reports_summary=reports_summary_dto,
    )