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
from .helpers import (
    APP_TIMEZONE,
    _CST_ZONE,
    _health_log,
    require_admin, format_large_number,
    get_api_latency_5m, _traffic_light, _queue_depth, _db_connection_usage,
)

router = APIRouter()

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

    await db.commit()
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

@router.get("/ai-usage/daily")
async def ai_usage_daily(
    days: int = Query(30, ge=1, le=365),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    import openai_usage_client as ouc

    await db.commit()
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
    
    tz = _CST_ZONE
    today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    
    # 7 days including today (today and 6 previous days)
    start_date = today - timedelta(days=6)
    
    # BUG FIX (wrong intake counts): this was dated by COALESCE(fetched_at,
    # date) — when the cron FETCHED the email — and counted only the raw
    # status_desc. Everything else (Emails Ingested Today card, Gmail
    # Ingestion page, Reporting "Requirements Received") dates by the
    # email's own `date` and uses the Gmail page's status rule, so the
    # chart never matched them (e.g. today's bar 9,298 vs the card 9,282;
    # weekend mail landed on Monday's bar). Now: same date column, same
    # day boundaries (app timezone), same status rule as
    # phase2's gmail status counts:
    #   Parsed  = 'Parsed', or Pending/blank that already has a requirement, or
    #             blank (old rows) and processed
    #   Pending = everything else that is Pending/blank (waiting for the parser)
    #   Parsed - NR / Parsed - Dup / Failed = their status as-is
    res = await db.execute(
        text("""
            SELECT
                t.day_key,
                COUNT(*) FILTER (WHERE t.status_desc = 'Parsed' OR (t.is_open AND t.is_done)) AS parsed,
                COUNT(*) FILTER (WHERE t.status_desc = 'Parsed - NR') AS parsed_nr,
                COUNT(*) FILTER (WHERE t.status_desc = 'Parsed - Dup') AS parsed_dup,
                COUNT(*) FILTER (WHERE t.status_desc IN ('Failed', 'Failed - Needs Review')) AS failed,
                COUNT(*) FILTER (WHERE t.is_open AND NOT t.is_done) AS pending
            FROM (
                SELECT
                    to_char(ge.date AT TIME ZONE :app_tz, 'YYYY-MM-DD') AS day_key,
                    ge.status_desc,
                    (ge.status_desc IS NULL OR ge.status_desc = 'Pending') AS is_open,
                    ((ge.status_desc IS NULL AND COALESCE(ge.processed, false) = true)
                     OR EXISTS (SELECT 1 FROM requirements r WHERE r.raw_email_id = ge.id)) AS is_done
                FROM gmail_emails ge
                WHERE ge.date >= :start AND ge.date < :end
            ) t
            GROUP BY t.day_key
        """),
        {
            "start": start_date.astimezone(zoneinfo.ZoneInfo("UTC")),
            "end": (today + timedelta(days=1)).astimezone(zoneinfo.ZoneInfo("UTC")),
            "app_tz": APP_TIMEZONE,
        }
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
        bucket.Parsed = int(row.get("parsed") or 0)
        bucket.Parsed_NR = int(row.get("parsed_nr") or 0)
        bucket.Parsed_Dup = int(row.get("parsed_dup") or 0)
        bucket.Failed = int(row.get("failed") or 0)
        bucket.Pending = int(row.get("pending") or 0)

    return list(days.values())

@router.get("/error-rate", response_model=ErrorRateDTO)
async def error_rate(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    from datetime import datetime, timedelta
    import zoneinfo
    
    tz = _CST_ZONE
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
        
    # Daily error rate for the line on the dashboard card (oldest day first).
    utc = zoneinfo.ZoneInfo("UTC")
    daily: list[float] = []
    for i in range(7, 0, -1):
        d_start = (today - timedelta(days=i)).astimezone(utc)
        d_end = (today - timedelta(days=i - 1)).astimezone(utc)
        d_emails = (await db.execute(
            text("SELECT COUNT(*) FROM gmail_emails WHERE COALESCE(fetched_at, date) >= :start AND COALESCE(fetched_at, date) < :end"),
            {"start": d_start, "end": d_end},
        )).scalar_one() or 0
        d_errors = (await db.execute(
            text("SELECT COUNT(*) FROM processing_errors WHERE occurred_at >= :start AND occurred_at < :end"),
            {"start": d_start, "end": d_end},
        )).scalar_one() or 0
        daily.append(round(d_errors / d_emails * 100, 2) if d_emails > 0 else 0.0)

    # Top 3 error stages in the current window.
    stage_rows = (await db.execute(
        text(
            "SELECT error_stage, COUNT(*) AS n FROM processing_errors "
            "WHERE occurred_at >= :start AND occurred_at < :end "
            "GROUP BY error_stage ORDER BY n DESC LIMIT 3"
        ),
        {"start": seven_days_ago.astimezone(utc), "end": today.astimezone(utc)},
    )).all()
    stages = [
        ErrorStageDTO(
            stage=str(r[0] or "unknown"),
            rate_pct=round((r[1] / current_emails * 100) if current_emails > 0 else 0.0, 2),
            share_pct=round((r[1] / current_errors * 100) if current_errors > 0 else 0.0, 1),
        )
        for r in stage_rows
    ]

    return ErrorRateDTO(
        error_rate_pct=error_rate_pct,
        trend=trend,
        prev_pct=prev_pct,
        daily=daily,
        stages=stages,
    )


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
        await db.rollback()
        indicators.append(HealthIndicator(name="database", status="error", detail=str(e)))

    overall = "ok" if all(i.status == "ok" for i in indicators) else "degraded"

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
        select(AuditLog)
        .where(
            AuditLog.action == "PARSE",
            AuditLog.meta["is_duplicate"].astext == "true",
        )
        .order_by(AuditLog.created_at.desc())
        .limit(2000)
    )
    dup_rows = result.scalars().all()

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
    await db.commit()
    try:
        month_ts = ouc.month_start_ts()
        cost_buckets = await ouc.fetch_costs_buckets(month_ts)
        usage_buckets = await ouc.fetch_usage_buckets(month_ts)
        summary = ouc.summarize(usage_buckets or [], cost_buckets=cost_buckets)
        openai_cost = summary["cost_usd"]
        openai_total_tokens = summary["tokens"]
    except Exception as exc:
        _health_log.warning("OpenAI usage fetch failed: %s", exc)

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