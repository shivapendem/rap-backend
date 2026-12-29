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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, and_, or_, text
from sqlalchemy.future import select as fselect

from database import get_db
from auth import decode_access_token, get_current_user
from models import (
    Application,
    ApplicationsDetailView,
    AuditLog,
    ProcessingError,
    ManualReviewQueue,
    AIUsageLog,
    AppSetting,
)
from phase8_audit_service import log_action, build_metadata_preview, describe_audit_rows
from phase8_ai_usage_service import get_budget_threshold, set_budget_threshold, estimate_cost
from .schemas import *
from .helpers import require_admin, _CST_ZONE, _parse_iso_date_bound, _csv_cst

router = APIRouter()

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
        filters.append(AuditLog.created_at >= _parse_iso_date_bound(date_from, "date_from", end_of_day=False))
    if date_to:
        filters.append(AuditLog.created_at <= _parse_iso_date_bound(date_to, "date_to", end_of_day=True))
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
                _cf_dt = datetime.strptime(_cf, "%Y-%m-%d").replace(tzinfo=_CST_ZONE)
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

    from permission_service import open_application_pairs
    open_pairs = await open_application_pairs(db, [(r.requirement_id, r.consultant_id) for r in results if r.status == "FAILED"])
    data = [
        ApplicationSentRowDTO(
            retry_open=row.status != "FAILED" or (row.requirement_id, row.consultant_id) in open_pairs,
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
    try:
        consultant_id_int = int(str(payload.consultant_id).strip())
        requirement_id_int = int(str(payload.requirement_id).strip())
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=422,
            detail="consultant_id and requirement_id must be valid numeric IDs.",
        )

    resume_id_int: Optional[int] = None
    if payload.resume_id is not None and str(payload.resume_id).strip():
        try:
            resume_id_int = int(str(payload.resume_id).strip())
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="resume_id must be a valid numeric ID.")

    status_val = (payload.status or "PENDING").strip().upper()
    if status_val not in {"PENDING", "SENT", "FAILED"}:
        raise HTTPException(status_code=422, detail="status must be one of: PENDING, SENT, FAILED")

    from models import Consultant, Requirement, GeneratedResume
    consultant = (await db.execute(select(Consultant).where(Consultant.id == consultant_id_int))).scalars().first()
    if not consultant:
        raise HTTPException(status_code=404, detail=f"Consultant {consultant_id_int} not found.")
    requirement = (await db.execute(select(Requirement).where(Requirement.id == requirement_id_int))).scalars().first()
    if not requirement:
        raise HTTPException(status_code=404, detail=f"Requirement {requirement_id_int} not found.")
    from permission_service import assert_open_for_application
    await assert_open_for_application(db, requirement_id_int, consultant_id_int)
    if resume_id_int is not None:
        gen_resume = (await db.execute(select(GeneratedResume).where(GeneratedResume.id == resume_id_int))).scalars().first()
        if not gen_resume:
            raise HTTPException(status_code=404, detail=f"GeneratedResume {resume_id_int} not found.")

    new_app = Application(
        consultant_id=consultant_id_int,
        requirement_id=requirement_id_int,
        generated_resume_id=resume_id_int,
        vendor_email=payload.vendor_email,
        status=status_val,
        ats_score_at_send=payload.ats_score,
    )
    db.add(new_app)
    try:
        await db.commit()
    except IntegrityError:
        # One application per consultant and requirement (uq_application_cons_req).
        await db.rollback()
        raise HTTPException(status_code=409, detail="This consultant already has an application for this requirement.")
    await db.refresh(new_app)
    return ApplicationSentRowDTO(
        id=str(new_app.id),
        timestamp=new_app.created_at.isoformat() if new_app.created_at else "",
        consultant_name=consultant.full_name or payload.consultant_name,
        consultant_id=str(new_app.consultant_id),
        requirement_id=str(new_app.requirement_id),
        role=requirement.role or payload.role,
        vendor_email=new_app.vendor_email,
        ats_score=float(new_app.ats_score_at_send) if new_app.ats_score_at_send is not None else None,
        resume_id=str(new_app.generated_resume_id) if new_app.generated_resume_id is not None else None,
        status=new_app.status,
    )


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


@router.get("/applications-feed", response_model=PaginatedApplicationsDTO)
async def list_applications_feed(
    page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
    sort_dir: str = Query("desc"), consultant_id: Optional[str] = None,
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    db: AsyncSession = Depends(get_db), _: dict = Depends(require_admin),
):
    filters = [AuditLog.action.in_(["SEND", "APPLICATION_SENT"])]
    # Same date_from tz-consistency fix as list_audit_logs above.
    if date_from:
        filters.append(AuditLog.created_at >= _parse_iso_date_bound(date_from, "date_from", end_of_day=False))
    if date_to:
        filters.append(AuditLog.created_at <= _parse_iso_date_bound(date_to, "date_to", end_of_day=True))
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

