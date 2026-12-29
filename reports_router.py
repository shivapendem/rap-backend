from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy import func, text, and_, literal_column
from database import get_db, DATABASE_URL
from models import Email, Application, EmailQueue, User, Consultant, Requirement
from account_mode import load_account_modes, public_clause, private_clause
from auth import get_current_user
from pydantic import BaseModel
from typing import List, Optional
import datetime
from collections import Counter
from zoneinfo import ZoneInfo

router = APIRouter(prefix="/api/reports", tags=["Reports"])

class UserReportStat(BaseModel):
    user_id: int
    user_name: str
    user_role: str
    applications_sent: int
    emails_sent: int
    # Most recent send (application or queued email) inside the selected
    # date range. Optional so older clients/rows are unaffected.
    last_sent_at: Optional[datetime.datetime] = None
    # Earliest SENT application inside the selected date range (kept for
    # clients; the User Activity order is by count — see _sort_user_activity).
    first_sent_at: Optional[datetime.datetime] = None
    # True for the logged-in caller's own row — the frontend tags it "You".
    is_current_user: bool = False


# User Activity ordering: grouped by role (Admin, then Recruiter, then
# Consultant); inside each role the user with the MOST applications sent in
# the selected period comes first. Ties: more emails sent first, then name
# A–Z, then user_id. The logged-in user's row is not pinned — it sits in its
# place by count (the frontend still tags it "You").
_ROLE_PRIORITY = {"ADMIN": 0, "RECRUITER": 1, "CONSULTANT": 2}


def _sort_user_activity(rows: List["UserReportStat"]) -> List["UserReportStat"]:
    """Deterministic order: role priority -> applications_sent (high to low)
    -> emails_sent (high to low) -> name -> user_id. Unknown roles go after
    the three known ones; user_id keeps the order stable between refreshes."""

    def _key(u: "UserReportStat"):
        return (
            _ROLE_PRIORITY.get((u.user_role or "").upper(), len(_ROLE_PRIORITY)),
            -int(u.applications_sent or 0),
            -int(u.emails_sent or 0),
            (u.user_name or "").strip().lower(),
            u.user_id,
        )

    return sorted(rows, key=_key)


class DailyActivity(BaseModel):
    # CST calendar day (YYYY-MM-DD) and SENT applications on that day, scoped
    # to the caller exactly like jobs_applied. Days with 0 are omitted; the
    # frontend fills the gaps.
    date: str
    applications: int


class HourlyActivity(BaseModel):
    # CST hour of day (0-23) and SENT applications in that hour. Only filled
    # when the selected range is a single CST day (the "Today" view). Hours
    # with 0 are omitted; the frontend fills the gaps.
    hour: int
    applications: int


class VendorCount(BaseModel):
    vendor: str
    applications: int


class StatusCounts(BaseModel):
    sent: int = 0
    pending: int = 0
    failed: int = 0


class AdminReportResponse(BaseModel):
    emails_processed: int
    # "Requirements Received" card: emails_processed = public + private.
    # ADMIN: private = every Private Gmail account (or only the picked
    # recruiters' own Private Gmail when the Recruiter filter is on).
    # RECRUITER: private = their own Private Gmail only.
    # CONSULTANT: both None (card stays a system-wide total).
    emails_processed_public: Optional[int] = None
    emails_processed_private: Optional[int] = None
    # "all" | "own" | "recruiters" — tells the UI how to label Private.
    emails_processed_private_scope: Optional[str] = None
    jobs_applied: int
    emails_sent: int
    applications_per_user: List[UserReportStat]
    daily_activity: List[DailyActivity] = []
    # Same-length window immediately before the selected range (only when both
    # dates are given) so the dashboard can show a trend. None = no comparison.
    prev_jobs_applied: Optional[int] = None
    prev_emails_sent: Optional[int] = None
    # Org-wide parsed inbound emails in the previous window (same rule as
    # emails_processed) so that card can show a trend too.
    prev_emails_processed: Optional[int] = None
    # Same bucketing as daily_activity, for the previous window, so the chart
    # can draw "this period" against "previous period" day by day.
    prev_daily_activity: List[DailyActivity] = []
    # Single-day ranges only: per-hour buckets for the day and the day before.
    hourly_activity: List[HourlyActivity] = []
    prev_hourly_activity: List[HourlyActivity] = []
    # Applications by status for the caller's scope inside the range.
    status_counts: StatusCounts = StatusCounts()
    # Vendors with the most SENT applications inside the range (top 5).
    top_vendors: List[VendorCount] = []

@router.get("/", response_model=AdminReportResponse)
async def get_admin_reports(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    # Admin-only filters (comma-separated ids). consultant_ids = consultants
    # the applications were made for; recruiter_ids = users who sent them.
    consultant_ids: Optional[str] = Query(None),
    recruiter_ids: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user = Depends(get_current_user)
):
    # BUG FIX: was ADMIN-only. The React app's Reporting page is now
    # routed for all three roles (admin/recruiter/consultant each have
    # their own Reporting screen), so recruiters and consultants hitting
    # this endpoint got a hard 403 instead of their own numbers. Opened
    # up to all three roles; scoping to "your own activity only" for
    # non-admins happens per-query below instead of at the door.
    if current_user.role not in ("ADMIN", "RECRUITER", "CONSULTANT"):
        raise HTTPException(status_code=403, detail="Not authorized")

    # Parse dates if provided (normalize naive datetimes to UTC so mixed
    # aware/naive boundaries never raise TypeError on comparison).
    start_dt = None
    end_dt = None
    if start_date:
        try:
            start_dt = datetime.datetime.fromisoformat(start_date.replace('Z', '+00:00'))
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            pass
    if end_date:
        try:
            end_dt = datetime.datetime.fromisoformat(end_date.replace('Z', '+00:00'))
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            pass

    # 1. Emails Processed — inbound parsing volume has no per-consultant
    # equivalent (emails aren't addressed to consultants), so this stays
    # an org-wide figure for every role. The frontend already labels it
    # "system-wide" when shown on a scoped (recruiter/consultant) view.
    emails_processed = 0
    try:
        ge_clauses = [
            "(status_desc IN ('Parsed', 'Parsed - NR', 'Parsed - Dup')"
            " OR (status_desc IS NULL AND processed = true))"
        ]
        ge_params = {}
        if start_dt:
            ge_clauses.append("COALESCE(fetched_at, date) >= :start_dt")
            ge_params["start_dt"] = start_dt
        if end_dt:
            ge_clauses.append("COALESCE(fetched_at, date) <= :end_dt")
            ge_params["end_dt"] = end_dt
        ge_where = " AND ".join(ge_clauses)
        emails_processed = (
            await db.execute(text(f"SELECT COUNT(*) FROM gmail_emails WHERE {ge_where}"), ge_params)
        ).scalar_one() or 0
    except Exception:
        await db.rollback()
        email_query = select(func.count()).select_from(Email).where(Email.parse_status == 'PARSED')
        if start_dt:
            email_query = email_query.where(Email.received_at >= start_dt)
        if end_dt:
            email_query = email_query.where(Email.received_at <= end_dt)
        emails_processed = (await db.execute(email_query)).scalar_one() or 0

    # Resolve the current user's own Consultant row up front (only exists
    # for CONSULTANT accounts) — used to scope the two queries below.
    own_consultant_id = None
    if current_user.role == "CONSULTANT":
        cons_res = await db.execute(select(Consultant).where(Consultant.user_id == current_user.id))
        own_consultant = cons_res.scalars().first()
        own_consultant_id = own_consultant.id if own_consultant else None

    def _ids(raw: Optional[str]) -> List[int]:
        return [int(p) for p in (raw or "").split(",") if p.strip().isdigit()]

    # Reporting page Consultant / Recruiter dropdowns — admin only; the
    # cards and the User Activity table both follow them.
    f_cons = _ids(consultant_ids) if current_user.role == "ADMIN" else []
    f_recs = _ids(recruiter_ids) if current_user.role == "ADMIN" else []

    def _scope_apps(q):
        if current_user.role == "RECRUITER":
            q = q.where(Application.recruiter_id == current_user.id)
        elif current_user.role == "CONSULTANT":
            q = q.where(Application.consultant_id == (own_consultant_id or -1))
        if f_cons:
            q = q.where(Application.consultant_id.in_(f_cons))
        if f_recs:
            q = q.where(Application.recruiter_id.in_(f_recs))
        return q

    def _scope_queue(q):
        if current_user.role == "RECRUITER":
            q = q.where(EmailQueue.sent_by_user_id == current_user.id)
        elif current_user.role == "CONSULTANT":
            q = q.where(EmailQueue.consultant_id == (own_consultant_id or -1))
        if f_cons:
            q = q.where(EmailQueue.consultant_id.in_(f_cons))
        if f_recs:
            q = q.where(EmailQueue.sent_by_user_id.in_(f_recs))
        return q

    # 1b. Requirements Received = PARSED requirement emails only
    # (gmail_emails.status_desc = 'Parsed') — the same number as the Gmail
    # Ingestion page's "Parsed" count. Not counted: Parsed - NR (not a
    # requirement), Parsed - Dup (duplicate), Pending, Failed. Dated by the
    # email's own date (same column the Gmail page filters on) and split
    # Public + Private with the account_mode rule. Overrides
    # emails_processed for ADMIN / RECRUITER; CONSULTANT keeps the
    # system-wide figure above.
    emails_processed_public = None
    emails_processed_private = None
    emails_processed_private_scope = None
    if current_user.role in ("ADMIN", "RECRUITER"):
        _modes = await load_account_modes(db)
        _p: dict = {}
        _norm = "LOWER(TRIM(COALESCE(ge.account_email, '')))"

        def _in_list(values, tag):
            keys = []
            for i, v in enumerate(sorted(values)):
                k = f"rr_{tag}_{i}"
                _p[k] = v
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

        if current_user.role == "ADMIN" and not f_recs:
            emails_processed_private_scope = "all"
            _own_sql = "TRUE"
        else:
            if current_user.role == "RECRUITER":
                _own = [current_user.email or ""]
                emails_processed_private_scope = "own"
            else:
                _own = (await db.execute(select(User.email).where(User.id.in_(f_recs)))).scalars().all()
                emails_processed_private_scope = "recruiters"
            _own_norm = {(e or "").lower().strip() for e in _own if (e or "").strip()}
            _own_sql = f"{_norm} IN ({_in_list(_own_norm, 'o')})" if _own_norm else "FALSE"

        _where = ["ge.status_desc = 'Parsed'"]
        if start_dt:
            _where.append("ge.date >= :rr_start")
            _p["rr_start"] = start_dt
        if end_dt:
            _where.append("ge.date <= :rr_end")
            _p["rr_end"] = end_dt
        _row = (await db.execute(text(f"""
            SELECT
                COUNT(*) FILTER (WHERE NOT {_priv_sql}) AS pub,
                COUNT(*) FILTER (WHERE {_priv_sql} AND {_own_sql}) AS priv
            FROM gmail_emails ge
            WHERE {" AND ".join(_where)}
        """), _p)).one()
        emails_processed_public = int(_row.pub or 0)
        emails_processed_private = int(_row.priv or 0)
        emails_processed = emails_processed_public + emails_processed_private

    # 2. Jobs Applied (Applications) + 2c. previous-window trend, in ONE
    # round-trip. "Jobs Applied" = applications that actually went out
    # (status SENT), matching how "Emails Sent" filters EmailQueue.status.
    # Each window is a FILTER aggregate over one index range scan on
    # (recruiter_id|consultant_id, status, sent_at).
    has_prev = bool(start_dt and end_dt and end_dt > start_dt)
    _p_start = _p_end = None
    prev_emails_processed = None
    prev_daily_activity: List[DailyActivity] = []
    hourly_activity: List[HourlyActivity] = []
    prev_hourly_activity: List[HourlyActivity] = []

    if has_prev:
        _span = end_dt - start_dt
        _p_start, _p_end = start_dt - _span, start_dt
        if current_user.role in ("ADMIN", "RECRUITER"):
            _prev_p = dict(_p)
            _prev_p.pop("rr_start", None)
            _prev_p.pop("rr_end", None)
            _prev_p["p_start"] = _p_start
            _prev_p["p_end"] = _p_end
            _prev_row = (await db.execute(text(f"""
                SELECT
                    COUNT(*) FILTER (WHERE NOT {_priv_sql}) AS pub,
                    COUNT(*) FILTER (WHERE {_priv_sql} AND {_own_sql}) AS priv
                FROM gmail_emails ge
                WHERE ge.status_desc = 'Parsed'
                  AND ge.date >= :p_start
                  AND ge.date < :p_end
            """), _prev_p)).one()
            prev_emails_processed = int(_prev_row.pub or 0) + int(_prev_row.priv or 0)
        else:
            try:
                prev_ge_clauses = [
                    "(status_desc IN ('Parsed', 'Parsed - NR', 'Parsed - Dup')"
                    " OR (status_desc IS NULL AND processed = true))",
                    "COALESCE(fetched_at, date) >= :p_start",
                    "COALESCE(fetched_at, date) < :p_end",
                ]
                prev_ge_params = {"p_start": _p_start, "p_end": _p_end}
                prev_ge_where = " AND ".join(prev_ge_clauses)
                prev_emails_processed = (
                    await db.execute(text(f"SELECT COUNT(*) FROM gmail_emails WHERE {prev_ge_where}"), prev_ge_params)
                ).scalar_one() or 0
            except Exception:
                await db.rollback()
                prev_emails_processed = (await db.execute(
                    select(func.count()).select_from(Email).where(
                        Email.parse_status == 'PARSED',
                        Email.received_at >= _p_start,
                        Email.received_at < _p_end,
                    )
                )).scalar_one() or 0

    cur_cond = []
    if start_dt:
        cur_cond.append(Application.sent_at >= start_dt)
    if end_dt:
        cur_cond.append(Application.sent_at <= end_dt)

    sent_cols = [func.count().filter(and_(*cur_cond)) if cur_cond else func.count()]
    if has_prev:
        sent_cols.append(func.count().filter(and_(
            Application.sent_at >= _p_start, Application.sent_at < _p_end,
        )))
    sent_q = select(*sent_cols).select_from(Application).where(Application.status == "SENT")
    lower_bound = _p_start if has_prev else start_dt
    if lower_bound:
        sent_q = sent_q.where(Application.sent_at >= lower_bound)
    if end_dt:
        sent_q = sent_q.where(Application.sent_at <= end_dt)
    sent_row = (await db.execute(_scope_apps(sent_q))).one()
    jobs_applied = int(sent_row[0] or 0)
    prev_jobs_applied = int(sent_row[1] or 0) if has_prev else None

    # 2b. Daily activity + Hourly activity (when single-day range)
    _cst = ZoneInfo("America/Chicago")
    _day_counts: Counter = Counter()
    _cur_hours: Counter = Counter()
    _prev_hours: Counter = Counter()
    _prev_days: Counter = Counter()
    _single_day = has_prev and (_span <= datetime.timedelta(days=1))
    _start_aware = (start_dt if (start_dt and start_dt.tzinfo) else (start_dt.replace(tzinfo=datetime.timezone.utc) if start_dt else None))

    if DATABASE_URL.startswith("postgresql") and not has_prev:
        # Constants are inlined (literal_column) so the SELECT and GROUP BY
        # expressions are textually identical — separate bind params would
        # make Postgres reject the GROUP BY.
        day_col = func.to_char(
            func.timezone(literal_column("'America/Chicago'"), Application.sent_at),
            literal_column("'YYYY-MM-DD'"),
        )
        day_query = (
            select(day_col, func.count())
            .where(Application.status == "SENT", Application.sent_at.is_not(None))
            .group_by(day_col)
        )
        if start_dt:
            day_query = day_query.where(Application.sent_at >= start_dt)
        if end_dt:
            day_query = day_query.where(Application.sent_at <= end_dt)
        for d, n in (await db.execute(_scope_apps(day_query))).all():
            _day_counts[d] = int(n)
        daily_activity = [DailyActivity(date=d, applications=n) for d, n in sorted(_day_counts.items())]
    else:
        # Fetch timestamps covering both windows (if has_prev) or current window
        series_q = select(Application.sent_at).where(
            Application.status == "SENT", Application.sent_at.is_not(None)
        )
        if lower_bound:
            series_q = series_q.where(Application.sent_at >= lower_bound)
        if end_dt:
            series_q = series_q.where(Application.sent_at <= end_dt)
        for (ts,) in (await db.execute(_scope_apps(series_q))).all():
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=datetime.timezone.utc)
            local = ts.astimezone(_cst)
            if _start_aware and ts < _start_aware:
                _prev_days[local.date().isoformat()] += 1
                if _single_day:
                    _prev_hours[local.hour] += 1
            else:
                _day_counts[local.date().isoformat()] += 1
                if _single_day:
                    _cur_hours[local.hour] += 1
        daily_activity = [DailyActivity(date=d, applications=n) for d, n in sorted(_day_counts.items())]
        if has_prev:
            prev_daily_activity = [DailyActivity(date=d, applications=n) for d, n in sorted(_prev_days.items())]
            if _single_day:
                hourly_activity = [HourlyActivity(hour=h, applications=n) for h, n in sorted(_cur_hours.items())]
                prev_hourly_activity = [HourlyActivity(hour=h, applications=n) for h, n in sorted(_prev_hours.items())]

    # 2d. Status breakdown (created_at because PENDING/FAILED have no sent_at).
    _sq = select(Application.status, func.count()).select_from(Application).group_by(Application.status)
    if start_dt:
        _sq = _sq.where(Application.created_at >= start_dt)
    if end_dt:
        _sq = _sq.where(Application.created_at <= end_dt)
    _by_status = {(st or "").upper(): n for st, n in (await db.execute(_scope_apps(_sq))).all()}
    status_counts = StatusCounts(
        sent=_by_status.get("SENT", 0),
        pending=_by_status.get("PENDING", 0),
        # Failed applications being replayed (QUEUED) still count as failed.
        failed=_by_status.get("FAILED", 0) + _by_status.get("QUEUED", 0),
    )

    # 2e. Top vendors by SENT applications.
    _vq = (
        select(Requirement.vendor, func.count(Application.id).label("n"))
        .join(Requirement, Requirement.id == Application.requirement_id)
        .where(Application.status == "SENT", Requirement.vendor.is_not(None))
        .group_by(Requirement.vendor)
        .order_by(func.count(Application.id).desc())
        .limit(5)
    )
    if start_dt:
        _vq = _vq.where(Application.sent_at >= start_dt)
    if end_dt:
        _vq = _vq.where(Application.sent_at <= end_dt)
    top_vendors = [
        VendorCount(vendor=v, applications=n)
        for v, n in (await db.execute(_scope_apps(_vq))).all()
        if (v or "").strip()
    ]

    # 3. Emails Sent (EmailQueue) + previous-window trend in ONE round-trip.
    eq_cur = []
    if start_dt:
        eq_cur.append(EmailQueue.created_at >= start_dt)
    if end_dt:
        eq_cur.append(EmailQueue.created_at <= end_dt)
    eq_cols = [func.count().filter(and_(*eq_cur)) if eq_cur else func.count()]
    if has_prev:
        eq_cols.append(func.count().filter(and_(
            EmailQueue.created_at >= _p_start, EmailQueue.created_at < _p_end,
        )))
    queue_query = select(*eq_cols).select_from(EmailQueue).where(EmailQueue.status == 'SENT')
    eq_lower = _p_start if has_prev else start_dt
    if eq_lower:
        queue_query = queue_query.where(EmailQueue.created_at >= eq_lower)
    if end_dt:
        queue_query = queue_query.where(EmailQueue.created_at <= end_dt)
    queue_query = _scope_queue(queue_query)
    eq_row = (await db.execute(queue_query)).one()
    emails_sent = int(eq_row[0] or 0)
    prev_emails_sent = int(eq_row[1] or 0) if has_prev else None

    # 4. User Stats (Applications per user).
    # ADMIN: every sender. RECRUITER / CONSULTANT: only their own row
    # ("Your Activity") — counted by applications/emails THEY sent
    # (Application.recruiter_id / EmailQueue.sent_by_user_id hold the sender
    # for every role), so a consultant's row excludes recruiter-sent ones.
    # BUG FIX: this block used to run for ADMIN only, so the recruiter and
    # consultant Reporting pages always showed an empty "Your Activity".
    # Users with 0 sent applications in the period stay hidden (inner join).
    is_admin = current_user.role == "ADMIN"
    applications_per_user: List[UserReportStat] = []
    if current_user.role in ("ADMIN", "RECRUITER", "CONSULTANT"):
        # BUG FIX: was joining Application -> Consultant -> User via
        # Consultant.user_id == User.id — that attributes every application
        # to the CONSULTANT it was sent on behalf of, not to the staff
        # member (recruiter/admin) who actually sent it. Application.recruiter_id
        # (set in phase7.py's confirm_send whenever a RECRUITER sends) is
        # the real sender attribution — use that instead.
        # Attribute each SENT application to Application.recruiter_id when
        # present, falling back to Consultant.user_id when recruiter_id is NULL
        # (e.g. consultant-initiated or queued sends without recruiter_id).
        actor_user_id = func.coalesce(Application.recruiter_id, Consultant.user_id)
        stats_query = (
            select(
                User.id.label("user_id"),
                User.full_name.label("user_name"),
                User.role.label("user_role"),
                func.count(Application.id).label("app_count"),
                func.max(Application.sent_at).label("last_app_sent"),
                func.min(Application.sent_at).label("first_app_sent"),
            )
            .select_from(Application)
            .outerjoin(Consultant, Consultant.id == Application.consultant_id)
            .join(User, User.id == actor_user_id)
            .where(Application.status == "SENT")
            .group_by(User.id, User.full_name, User.role)
        )
        if not is_admin:
            stats_query = stats_query.where(User.id == current_user.id)
        if f_cons:
            stats_query = stats_query.where(Application.consultant_id.in_(f_cons))
        if f_recs:
            stats_query = stats_query.where(User.id.in_(f_recs))
        if start_dt:
            stats_query = stats_query.where(Application.sent_at >= start_dt)
        if end_dt:
            stats_query = stats_query.where(Application.sent_at <= end_dt)

        result = await db.execute(stats_query)
        user_stats = result.all()

        # Emails sent per user — now attributable via EmailQueue.sent_by_user_id,
        # which didn't exist when this table always reported 0 for every user.
        emails_query = (
            select(
                EmailQueue.sent_by_user_id.label("user_id"),
                func.count(EmailQueue.id).label("email_count"),
                func.max(EmailQueue.updated_at).label("last_email_sent"),
                func.min(EmailQueue.updated_at).label("first_email_sent"),
            )
            .where(EmailQueue.status == "SENT", EmailQueue.sent_by_user_id.is_not(None))
            .group_by(EmailQueue.sent_by_user_id)
        )
        if not is_admin:
            emails_query = emails_query.where(EmailQueue.sent_by_user_id == current_user.id)
        if f_cons:
            emails_query = emails_query.where(EmailQueue.consultant_id.in_(f_cons))
        if f_recs:
            emails_query = emails_query.where(EmailQueue.sent_by_user_id.in_(f_recs))
        if start_dt:
            emails_query = emails_query.where(EmailQueue.created_at >= start_dt)
        if end_dt:
            emails_query = emails_query.where(EmailQueue.created_at <= end_dt)
        _email_rows = (await db.execute(emails_query)).all()
        emails_by_user = {row.user_id: row.email_count for row in _email_rows}
        last_email_by_user = {row.user_id: row.last_email_sent for row in _email_rows}
        first_email_by_user = {row.user_id: row.first_email_sent for row in _email_rows}

        app_by_user = {row.user_id: row for row in user_stats}
        email_only_ids = [uid for uid in emails_by_user if uid not in app_by_user]
        extra_users: dict[int, tuple[str, str]] = {}
        if email_only_ids:
            u_rows = (await db.execute(
                select(User.id, User.full_name, User.role).where(User.id.in_(email_only_ids))
            )).all()
            extra_users = {uid: (name or "Unknown User", role or "") for uid, name, role in u_rows}

        all_user_ids = list(app_by_user.keys()) + [uid for uid in email_only_ids if uid in extra_users]
        for uid in all_user_ids:
            app_row = app_by_user.get(uid)
            user_name = (app_row.user_name or "Unknown User") if app_row else extra_users[uid][0]
            user_role = (app_row.user_role or "") if app_row else extra_users[uid][1]
            app_count = app_row.app_count if app_row else 0
            last_app_sent = app_row.last_app_sent if app_row else None
            first_app_sent = app_row.first_app_sent if app_row else None
            applications_per_user.append(UserReportStat(
                user_id=uid,
                user_name=user_name,
                user_role=user_role,
                applications_sent=app_count,
                emails_sent=emails_by_user.get(uid, 0),
                last_sent_at=max(
                    (t for t in (last_app_sent, last_email_by_user.get(uid)) if t is not None),
                    default=None,
                ),
                first_sent_at=min(
                    (t for t in (first_app_sent, first_email_by_user.get(uid)) if t is not None),
                    default=None,
                ),
                is_current_user=(uid == current_user.id),
            ))

        # Admin -> Recruiter -> Consultant; inside each role, most
        # applications sent first (see _sort_user_activity).
        applications_per_user = _sort_user_activity(applications_per_user)

    return AdminReportResponse(
        emails_processed=emails_processed,
        emails_processed_public=emails_processed_public,
        emails_processed_private=emails_processed_private,
        emails_processed_private_scope=emails_processed_private_scope,
        jobs_applied=jobs_applied,
        emails_sent=emails_sent,
        applications_per_user=applications_per_user,
        daily_activity=daily_activity,
        prev_jobs_applied=prev_jobs_applied,
        prev_emails_sent=prev_emails_sent,
        prev_emails_processed=prev_emails_processed,
        prev_daily_activity=prev_daily_activity,
        hourly_activity=hourly_activity,
        prev_hourly_activity=prev_hourly_activity,
        status_counts=status_counts,
        top_vendors=top_vendors,
    )
# ─────────────────────────────────────────────────────────────────────────────
# Recruiter dashboard · "Needs attention" panel (design 2-A).
# Three lists for the signed-in recruiter, all scoped to their own work:
#   failed   — their applications whose email failed (status FAILED), newest first
#   gmail    — their active consultants whose Gmail is not fully connected
#              (same CONNECTED / PAUSED / RECONNECT / NOT_CONNECTED rules as
#              User Management, phase_users_service._gmail_status_of)
#   profiles — their active consultants below 100% profile completeness
#              (same weights and labels as the profile page:
#              phase3_pkg.helpers.profile_completeness_checks)
# Read-only; batched queries (no per-consultant round trips).
# ─────────────────────────────────────────────────────────────────────────────
class AttentionFailed(BaseModel):
    application_id: int
    consultant_id: int
    consultant_name: str
    role: Optional[str] = None
    vendor: Optional[str] = None
    error: Optional[str] = None
    failed_at: Optional[datetime.datetime] = None
    # False once the time to apply has passed: a failed send can't be retried.
    retry_open: bool = True


class AttentionGmail(BaseModel):
    consultant_id: int
    consultant_name: str
    status: str  # PAUSED | RECONNECT | NOT_CONNECTED


class AttentionProfile(BaseModel):
    consultant_id: int
    consultant_name: str
    pct: int
    missing: List[str] = []


class NeedsAttentionResponse(BaseModel):
    failed: List[AttentionFailed] = []
    failed_total: int = 0
    gmail: List[AttentionGmail] = []
    profiles: List[AttentionProfile] = []


@router.get("/needs-attention", response_model=NeedsAttentionResponse)
async def get_needs_attention(
    db: AsyncSession = Depends(get_db),
    current_user = Depends(get_current_user),
):
    """Raw SQL on the real tables (like the rest of this router), and each of the
    three lists is independent: if one fails it is logged with the real error
    and the panel still shows the other two."""
    if current_user.role != "RECRUITER":
        return NeedsAttentionResponse()
    import logging
    from sqlalchemy import bindparam
    log = logging.getLogger("reports.needs_attention")
    rid = current_user.id
    out = NeedsAttentionResponse()

    # 1. Failed applications sent by this recruiter (QUEUED = already being retried).
    try:
        out.failed_total = (await db.execute(text(
            "SELECT COUNT(*) FROM applications WHERE recruiter_id = :rid AND status = 'FAILED'"
        ), {"rid": rid})).scalar_one() or 0
        if out.failed_total:
            rows = (await db.execute(text("""
                SELECT a.id, a.consultant_id, a.requirement_id, c.full_name, r.role, r.vendor,
                       a.vendor_email, r.vendor_email AS req_vendor_email,
                       a.error_message, a.updated_at
                FROM applications a
                JOIN consultants c ON c.id = a.consultant_id
                LEFT JOIN requirements r ON r.id = a.requirement_id
                WHERE a.recruiter_id = :rid AND a.status = 'FAILED'
                ORDER BY a.updated_at DESC NULLS LAST
                LIMIT 20
            """), {"rid": rid})).all()
            from permission_service import open_application_pairs
            open_pairs = await open_application_pairs(db, [(x.requirement_id, x.consultant_id) for x in rows])
            out.failed = [
                AttentionFailed(
                    application_id=x.id, consultant_id=x.consultant_id,
                    consultant_name=x.full_name or "Consultant", role=x.role,
                    vendor=x.vendor or x.vendor_email or x.req_vendor_email,
                    error=(x.error_message or "")[:160] or None, failed_at=x.updated_at,
                    retry_open=(x.requirement_id, x.consultant_id) in open_pairs,
                )
                for x in rows
            ]
    except Exception:
        log.exception("needs-attention: failed emails query failed")
        await db.rollback()

    # 2. This recruiter's active, enabled consultants.
    ids: List[int] = []
    try:
        ids = [r[0] for r in (await db.execute(text("""
            SELECT c.id FROM consultants c
            JOIN recruiter_consultants rc ON rc.consultant_id = c.id
            WHERE rc.recruiter_id = :rid AND rc.is_active = true AND c.is_enabled = true
            ORDER BY c.full_name
        """), {"rid": rid})).all()]
    except Exception:
        log.exception("needs-attention: consultants query failed")
        await db.rollback()
    if not ids:
        return out
    consultants = (await db.execute(select(Consultant).where(Consultant.id.in_(ids)))).scalars().all()
    consultants = sorted(consultants, key=lambda c: ids.index(c.id))

    # 2a. Gmail: same CONNECTED / PAUSED / RECONNECT / NOT_CONNECTED rules as
    #     User Management; any connected row for the consultant wins.
    try:
        from phase_users_service import _gmail_status_of
        tok_rows = (await db.execute(text("""
            SELECT consultant_id, is_active, send_permission_granted,
                   (refresh_token_encrypted IS NOT NULL) AS has_refresh
            FROM consultant_email_tokens
            WHERE consultant_id IN :ids
            ORDER BY updated_at DESC
        """).bindparams(bindparam("ids", expanding=True)), {"ids": ids})).all()
        status_by: dict = {}
        for t in tok_rows:
            st = _gmail_status_of(t.is_active, t.send_permission_granted, t.has_refresh)
            if status_by.get(t.consultant_id) != "CONNECTED":
                status_by[t.consultant_id] = "CONNECTED" if st == "CONNECTED" else status_by.get(t.consultant_id, st)
        out.gmail = [
            AttentionGmail(consultant_id=c.id, consultant_name=c.full_name or "Consultant",
                           status=status_by.get(c.id, "NOT_CONNECTED"))
            for c in consultants if status_by.get(c.id, "NOT_CONNECTED") != "CONNECTED"
        ]
    except Exception:
        log.exception("needs-attention: gmail status failed")
        await db.rollback()

    # 2b. Profile completeness: same weights and labels as the profile page.
    try:
        from phase3 import profile_completeness_checks
        exp_counts = dict((await db.execute(text("""
            SELECT consultant_id, COUNT(*) FROM consultant_experience
            WHERE consultant_id IN :ids GROUP BY consultant_id
        """).bindparams(bindparam("ids", expanding=True)), {"ids": ids})).all())
        user_ids = [c.user_id for c in consultants if getattr(c, "user_id", None)]
        resume_infos = dict((await db.execute(text(
            "SELECT id, resume_info FROM users WHERE id IN :uids"
        ).bindparams(bindparam("uids", expanding=True)), {"uids": user_ids})).all()) if user_ids else {}
        profiles = []
        for c in consultants:
            checks = profile_completeness_checks(c, exp_counts.get(c.id, 0), resume_infos.get(getattr(c, "user_id", None)))
            pct = sum(w for _, w, ok in checks if ok)
            if pct < 100:
                profiles.append(AttentionProfile(
                    consultant_id=c.id, consultant_name=c.full_name or "Consultant", pct=pct,
                    missing=[label for label, _, ok in checks if not ok],
                ))
        out.profiles = sorted(profiles, key=lambda p: p.pct)
    except Exception:
        log.exception("needs-attention: profile completeness failed")
        await db.rollback()

    return out