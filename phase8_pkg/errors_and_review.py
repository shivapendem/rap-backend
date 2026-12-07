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
from .schemas import *
from .helpers import require_admin, _CST_ZONE, _IS_POSTGRES, _parse_iso_date_bound

router = APIRouter()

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
    """Re-queues a failed item for its pipeline stage when supported:
    - Email: resets FAILED EmailQueue item back to QUEUED.
    - Parsing: marks raw gmail_emails row 'Reparse Requested'.
    - Matching: marks Requirement row 'REMATCH_REQUESTED' (unless CLOSED/REJECTED).
    Returns True only when a downstream item was actually re-queued.
    """
    category = _category_for_stage(err.error_stage)
    ident = err.source_id

    if category == "Email":
        from models import EmailQueue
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

    if category == "Parsing":
        email_id = err.raw_email_id
        if not email_id and (err.source_type or "").lower() in {"gmail_emails", "gmail_email", "raw_email"} and ident and str(ident).isdigit():
            email_id = int(ident)
        if not email_id:
            return False
        res = await db.execute(
            text("UPDATE gmail_emails SET status_desc = 'Reparse Requested' WHERE id = :eid"),
            {"eid": int(email_id)},
        )
        return bool(res.rowcount)

    if category == "Matching":
        req_id = err.requirement_id
        if not req_id and (err.source_type or "").lower() in {"requirements", "requirement"} and ident and str(ident).isdigit():
            req_id = int(ident)
        if not req_id:
            return False
        res = await db.execute(
            text(
                "UPDATE requirements SET status = 'REMATCH_REQUESTED' "
                "WHERE id = :rid AND status NOT IN ('CLOSED', 'REJECTED')"
            ),
            {"rid": int(req_id)},
        )
        return bool(res.rowcount)

    return False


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
        message="Item re-queued for processing." if requeued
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
        msg = f"Re-queued {requeued} of {len(rows)} items. The rest have no automatic re-run."
    else:
        msg = f"Recorded a retry on {len(rows)} errors. This stage has no automatic re-run."
    return ErrorActionResultDTO(success=True, affected=len(rows), requeued=requeued, message=msg)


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
        actor_user_id=str(current_user["user_id"]) if current_user.get("user_id") is not None else None,
        actor_name=current_user.get("sub", ""),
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
        actor_user_id=str(current_user["user_id"]) if current_user.get("user_id") is not None else None,
        actor_name=current_user.get("sub", ""),
        actor_role=current_user.get("role", ""), entity_type="ManualReviewQueue", entity_id=str(review_id))
    await db.commit()
    return {"success": True, "message": "Review rejected."}

