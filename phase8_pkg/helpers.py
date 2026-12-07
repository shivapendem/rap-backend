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


APP_TIMEZONE = os.getenv("APP_TIMEZONE", "America/Chicago").strip() or "America/Chicago"
_CST_ZONE = ZoneInfo(APP_TIMEZONE)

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
    return {"sub": user.email, "role": user.role, "user_id": user.id}



def _parse_iso_date_bound(raw: str, param_name: str, end_of_day: bool = False) -> datetime:
    suffix = "T23:59:59+00:00" if end_of_day else "T00:00:00+00:00"
    try:
        return datetime.fromisoformat(raw.strip() + suffix)
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail=f"{param_name} must be a valid ISO date (YYYY-MM-DD)",
        )


def _csv_cst(value) -> str:
    """UTC timestamp -> 'YYYY-MM-DD HH:MM:SS CDT/CST' in US Central."""
    if not value:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_CST_ZONE).strftime("%Y-%m-%d %H:%M:%S %Z")


def format_large_number(num: int) -> str:
    if num >= 1_000_000_000:
        return f"{num / 1_000_000_000:.1f}B".replace(".0B", "B")
    if num >= 1_000_000:
        return f"{num / 1_000_000:.1f}M".replace(".0M", "M")
    if num >= 1_000:
        return f"{num / 1_000:.1f}k".replace(".0k", "k")
    return str(num)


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

