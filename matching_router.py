from typing import Optional
from datetime import datetime, timezone, timedelta
import logging
import math
import os
import re

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, and_, exists, text, case, cast, literal, Text, BigInteger, any_, bindparam
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import aliased

from models import User, Consultant, Requirement, RequirementConsultantMatch, RecruiterConsultant, Application
from database import get_db
from auth import get_current_user
from account_mode import load_account_modes, effective_mode, public_clause, public_or_own_clause

router = APIRouter()
logger = logging.getLogger(__name__)

# Single engine now — this router no longer scores anything itself. Every
# endpoint here either reads RequirementConsultantMatch (the one table the
# matching engine writes) or marks requirements/emails for the cron worker
# to match. No background task runs in the backend.


# CR-6: rematch requests go into rematch_queue (consumed by the cron worker).
# requirements.status is no longer used as a queue. consultant_id 0 means
# "score every consultant". The same table definitions are in
# rap_python_cron/reparse_service.py and db_structure.sql.
REMATCH_WINDOW_DAYS = int(os.getenv("REMATCH_WINDOW_DAYS", "14"))

_REMATCH_DDL = (
    """
    CREATE TABLE IF NOT EXISTS rematch_queue (
        requirement_id bigint NOT NULL,
        consultant_id  bigint NOT NULL DEFAULT 0,
        requested_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
        run_id         bigint,
        attempts       integer NOT NULL DEFAULT 0,
        PRIMARY KEY (requirement_id, consultant_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_rematch_queue_run ON rematch_queue (run_id) WHERE run_id IS NOT NULL",
    """
    CREATE TABLE IF NOT EXISTS rematch_runs (
        id          bigserial PRIMARY KEY,
        total       integer NOT NULL DEFAULT 0,
        new_matches integer NOT NULL DEFAULT 0,
        cancelled   boolean NOT NULL DEFAULT false,
        started_at  timestamptz NOT NULL DEFAULT now()
    )
    """,
)


async def ensure_rematch_queue(engine) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("SELECT pg_advisory_xact_lock(726003, 0)"))
        for statement in _REMATCH_DDL:
            await conn.execute(text(statement))


async def queue_rematch(db, where: str, params: dict, consultant_id: int = 0, run_id: Optional[int] = None) -> int:
    """Queue the requirements matching `where` (a fixed SQL condition written
    in this code base, never user input). Does not commit. Returns the count."""
    result = await db.execute(
        text(f"""
            INSERT INTO rematch_queue (requirement_id, consultant_id, run_id)
            SELECT id, CAST(:rq_consultant AS bigint), CAST(:rq_run AS bigint)
            FROM requirements WHERE {where}
            ON CONFLICT (requirement_id, consultant_id) DO UPDATE SET
                requested_at = clock_timestamp(),
                attempts = 0,
                run_id = COALESCE(EXCLUDED.run_id, rematch_queue.run_id)
        """),
        {**params, "rq_consultant": consultant_id, "rq_run": run_id},
    )
    return result.rowcount


def _run_payload(status: str, total: int, processed: int, new_matches: int, run_id: Optional[int] = None) -> dict:
    now_iso = datetime.now(timezone.utc).isoformat()
    return {
        "run_id": run_id,
        "status": status,
        "started_at": None,
        "finished_at": None if status == "running" else now_iso,
        "total_requirements": total,
        "processed_requirements": processed,
        "new_matches": new_matches,
        "error": None,
        "cancel_requested": False,
    }


@router.post("/run")
async def trigger_matching_run(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Queues open requirements received in the last 24 hours for matching.
    Actual matching is handled exclusively by the cron worker.
    """
    if current_user.role not in ["ADMIN", "RECRUITER"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    await db.execute(text("DELETE FROM rematch_runs WHERE started_at < NOW() - INTERVAL '7 days'"))
    run_id = (await db.execute(text("INSERT INTO rematch_runs DEFAULT VALUES RETURNING id"))).scalar()
    total = await queue_rematch(
        db,
        "status NOT IN ('CLOSED', 'REJECTED') AND received_date >= NOW() - INTERVAL '24 hours'",
        {},
        run_id=run_id,
    )
    await db.execute(text("UPDATE rematch_runs SET total = :total WHERE id = :run"), {"total": total, "run": run_id})
    await db.commit()

    return {
        "success": True,
        "started": True,
        **_run_payload("running" if total > 0 else "completed", total, 0, 0, run_id),
    }


@router.post("/run/cancel")
async def cancel_matching_run(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    run_id: Optional[int] = Query(None),
):
    """Drops the waiting requests of one run (profile-edit requests are kept)."""
    if current_user.role not in ["ADMIN", "RECRUITER"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    if run_id is None:
        result = await db.execute(text("DELETE FROM rematch_queue WHERE consultant_id = 0"))
    else:
        result = await db.execute(text("DELETE FROM rematch_queue WHERE run_id = :run"), {"run": run_id})
        if result.rowcount:
            await db.execute(text("UPDATE rematch_runs SET cancelled = TRUE WHERE id = :run"), {"run": run_id})
    cancelled_count = result.rowcount
    await db.commit()
    return {"success": True, "cancelled": cancelled_count > 0}


@router.get("/run/status")
async def get_matching_run_status(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    run_id: Optional[int] = Query(None),
):
    if current_user.role not in ["ADMIN", "RECRUITER"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    if run_id is None:  # a page loaded before this change
        pending = (await db.execute(text("SELECT COUNT(DISTINCT requirement_id) FROM rematch_queue"))).scalar() or 0
        return _run_payload("running" if pending else "completed", pending, 0, 0)

    run = (await db.execute(
        text("SELECT total, new_matches, cancelled FROM rematch_runs WHERE id = :run"), {"run": run_id}
    )).mappings().first()
    if not run:
        return _run_payload("idle", 0, 0, 0, run_id)
    pending = (await db.execute(
        text("SELECT COUNT(*) FROM rematch_queue WHERE run_id = :run"), {"run": run_id}
    )).scalar() or 0
    status = "cancelled" if run["cancelled"] else "running" if pending else "completed"
    return _run_payload(status, run["total"], max(run["total"] - pending, 0), run["new_matches"], run_id)


def _safe_float(val):
    if val is None:
        return None
    try:
        f = float(val)
        return f if not (math.isnan(f) or math.isinf(f)) else None
    except (ValueError, TypeError):
        return None


# Same invisible/lookalike-space character set as phase2.py's Gmail
# search fix (get_gmail_emails) — kept identical rather than re-derived so
# the two never drift apart. See that file for the full rationale: these
# are Unicode characters (narrow no-break space, zero-width space, word
# joiner, etc.) that render as an ordinary space, or nothing at all, but
# aren't matched by a plain ILIKE substring comparison or by Postgres's
# (ASCII-only) \s.
_INVISIBLE_SPACE_CHARS = (
    "\u00A0\u1680\u180E\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2007\u2008\u2009\u200A\u200B\u200C\u200D\u202F\u205F\u3000"
    "\u2060\uFEFF"
)
_INVISIBLE_SPACE_SQL_CLASS = (
    "[\\u00A0\\u1680\\u180E\\u2000-\\u200D\\u202F\\u205F\\u3000\\u2060\\uFEFF]"
)


def _normalize_ws_col(col):
    """Same normalization as phase2.py's Gmail search, applied to a
    SQLAlchemy column expression instead of a raw SQL fragment: fold every
    invisible/lookalike space character to a plain space, then collapse
    whitespace runs, so a stored value can be substring-matched regardless
    of which whitespace variant it actually contains."""
    return func.regexp_replace(
        func.regexp_replace(col, _INVISIBLE_SPACE_SQL_CLASS, " ", "g"),
        r"\s+", " ", "g",
    )


# ---------------------------------------------------------------------------
# SAME-JOB COPIES ("the same requirement shows 3-4 times in Pending
# Applications"). One vendor email that reaches several of our Gmail
# accounts is saved once PER account when those accounts are private (a
# private copy is only compared with public rows and its own account's
# rows, never with another private account), and a public copy processed
# after the private ones is saved as well. Every copy is a real requirement
# row with its own matches, and this list shows one card per requirement --
# so the same job appeared once per copy.
#
# Fix, applied only when the list is read (nothing is changed or deleted;
# every copy stays saved and applyable): on the Pending and Not Eligible
# tabs each consultant sees one card per job. Among the copies the viewer
# can see, the PUBLIC copy is shown, otherwise the earliest. On the Pending
# tab a job the consultant already applied for or rejected on ANY copy stays
# out of Pending, so applying through one copy never makes the job reappear
# through another. "Same job" = same vendor email + role + JD hash + 7-day
# window -- the identity dedup.py uses for its own duplicate key.
# Rejected, Applied and All Applications are left exactly as before.
# Set COLLAPSE_SAME_JOB_COPIES=0 in the environment to switch it off.
# ---------------------------------------------------------------------------
COLLAPSE_SAME_JOB_COPIES = os.getenv("COLLAPSE_SAME_JOB_COPIES", "1").strip().lower() not in ("0", "false", "no", "off")
# Copies of one email are matched within minutes of each other; a few extra
# days of look-back for the "already decided" check is plenty.
_COLLAPSE_LOOKBACK_EXTRA_DAYS = 3


def _same_job_key():
    """One text value identifying 'the same job' across copies."""
    return func.concat_ws(
        "|",
        # No JD hash -> the row can never be grouped with another one.
        func.coalesce(Requirement.jd_hash, literal("id:") + cast(Requirement.id, Text)),
        func.lower(func.trim(func.coalesce(Requirement.vendor_email, ""))),
        func.lower(func.trim(Requirement.role)),
        # Same 7-day bucket as dedup.py's _dedup_time_bucket (days since
        # epoch // 7), so a genuine re-post weeks later is never merged.
        cast(func.coalesce(func.floor(func.extract("epoch", Requirement.received_date) / 604800.0), -1), Text),
    )


async def _received_accounts_for(db, req_ids, modes, allowed_private=None):
    """For each requirement id, the Gmail accounts that received a copy of the
    same job (same vendor email + role + JD hash + 7-day window), earliest copy
    first, as [{"email", "mode"}]. Admin display only -- lets the single card /
    row that is shown say which mailboxes it came from."""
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


# Pending / Rejected / Not Eligible tabs only list matches from the last N days.
PENDING_WINDOW_DAYS = 4


@router.get("/pending")
async def get_pending_matches(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    status: Optional[str] = Query(None),
    consultant_id: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    pageSize: int = Query(100, ge=1, le=200),
    search: Optional[str] = Query(None),
):
    """
    Matches for the current user's view, with optional status filter.
    Single query against RequirementConsultantMatch — the one table the
    matching engine writes, so this can never disagree with the
    Requirements page's per-requirement count again.

    PAGINATION UNIT: a page is `pageSize` REQUIREMENTS (default 100), each
    returned with ALL of its matching rows, so the UI's requirement cards
    are never split across pages. `total`/`totalPages` count requirements;
    `totalMatches` is the number of candidate-match rows across all pages.

    status values: MATCHING (default) | APPLIED | REJECTED | NOT_ELIGIBLE.
    Near Miss no longer exists anywhere — a soft/borderline role match is
    rejected at validate_match()'s gate itself, so every MATCHING row is
    a confident match by construction.

    BUG FIX ("Pending Applications not showing all pending applications"):
    this used to hard-code .limit(200) with no offset/page parameter at
    all — `total` was always reported accurately, but the actual rows
    were silently capped at 200 regardless of how many real matches
    existed, with no way to ever see the rest. Real pagination now:
    100 per page by default (matches the Requirements page's own
    pagination), page/pageSize both controllable by the caller.

    BUG FIX ("search for the requirement shows no results, even though
    it's visibly in the list" -- confirmed real case): the frontend used
    to apply the search box's text entirely client-side, AFTER the page
    was already fetched -- filtering whatever rows happened to be on the
    current page, not the real underlying set. Any match on a different
    page was silently never fetched at all, so no amount of correct
    search text could ever find it. The `search` param now applies here,
    in the SQL, alongside the other filters and BEFORE pagination -- so
    a real match is found regardless of which page it would otherwise
    fall on, exactly like the other server-side filters already are.
    Matches the same fields the old client-side filter did (requirement
    title/company, candidate name/email), with the same
    invisible-whitespace normalization as the Gmail search fix so a
    copy-pasted/ATS-templated title with a look-alike space character
    doesn't reintroduce that exact bug here too.
    """
    valid_statuses = {"MATCHING", "APPLIED", "REJECTED", "NOT_ELIGIBLE"}
    # "ALL" = every status (All Applications). Anything unknown/missing
    # still defaults to MATCHING, as before.
    requested_status = status.upper().strip() if status else ""
    show_all_statuses = requested_status == "ALL"
    target_status = requested_status if requested_status in valid_statuses else "MATCHING"

    normalized_search = None
    if search:
        _search_table = str.maketrans({c: " " for c in _INVISIBLE_SPACE_CHARS})
        normalized_search = re.sub(r"\s+", " ", search.translate(_search_table)).strip()

    # A match whose consultant already has a SENT application for that same
    # requirement is APPLIED, whatever the match row still says — this is the
    # per-consultant (requirement + consultant) check, so other consultants
    # on the same requirement are unaffected.
    pending_cutoff = datetime.now(timezone.utc) - timedelta(days=PENDING_WINDOW_DAYS)

    # Pre-resolve private requirement email scope for CONSULTANT and assigned roster for RECRUITER
    # once upfront so the main query uses flat index scans without correlated subqueries.
    consultant_allowed_emails = None
    cons_obj = None
    recruiter_assigned_ids: list[int] = []
    if current_user.role == "CONSULTANT":
        cons_obj = (await db.execute(
            select(Consultant).where(Consultant.user_id == current_user.id)
        )).scalars().first()
        if cons_obj:
            rec_assigned_q = select(User.email).join(
                RecruiterConsultant, RecruiterConsultant.recruiter_id == User.id
            ).where(
                RecruiterConsultant.consultant_id == cons_obj.id,
                RecruiterConsultant.is_active == True,
            )
            rec_emails = [r[0].lower().strip() for r in (await db.execute(rec_assigned_q)).all() if r[0]]
            if cons_obj.sales_recruiter_user_id:
                sr_res = await db.execute(select(User.email).where(User.id == cons_obj.sales_recruiter_user_id))
                sr_email = sr_res.scalar_one_or_none()
                if sr_email:
                    rec_emails.append(sr_email.lower().strip())
            user_email = (current_user.email or "").lower().strip()
            if user_email:
                rec_emails.append(user_email)
            consultant_allowed_emails = list(set(rec_emails))
        else:
            consultant_allowed_emails = []
    elif current_user.role == "RECRUITER":
        recruiter_assigned_ids = [
            r[0] for r in (await db.execute(
                select(RecruiterConsultant.consultant_id).where(
                    RecruiterConsultant.recruiter_id == current_user.id,
                    RecruiterConsultant.is_active == True,
                )
            )).all()
        ]

    # Public/Private is decided by the owning gmail account (read once, tiny table).
    _modes = await load_account_modes(db)

    # 1:1 LEFT JOIN on applications (unique on consultant_id + requirement_id) replaces
    # the correlated EXISTS subquery in both WHERE and SELECT.
    has_sent_app = Application.id.is_not(None)
    no_sent_app = Application.id.is_(None)

    def _base_stmt(select_clause, with_status=True):
        stmt = (
            select_clause
            .join(Requirement, RequirementConsultantMatch.requirement_id == Requirement.id)
            .join(Consultant, RequirementConsultantMatch.consultant_id == Consultant.id)
            .join(User, User.id == Consultant.user_id)
            .outerjoin(
                Application,
                and_(
                    Application.requirement_id == RequirementConsultantMatch.requirement_id,
                    Application.consultant_id == RequirementConsultantMatch.consultant_id,
                    Application.status == "SENT",
                ),
            )
            .where(
                Consultant.status == "ACTIVE",
                User.is_authorized == True,
            )
        )
        if not show_all_statuses and with_status:
            if target_status in ("MATCHING", "NOT_ELIGIBLE"):
                stmt = stmt.where(RequirementConsultantMatch.status == target_status, no_sent_app)
                # Pending and Not Eligible show only matches from the last
                # PENDING_WINDOW_DAYS days (older ones are hidden, not deleted).
                stmt = stmt.where(RequirementConsultantMatch.created_at >= pending_cutoff)
            elif target_status == "APPLIED":
                stmt = stmt.where(or_(
                    RequirementConsultantMatch.status == "APPLIED",
                    has_sent_app & (RequirementConsultantMatch.status != "REJECTED"),
                ))
            else:
                stmt = stmt.where(RequirementConsultantMatch.status == target_status)
                # Rejected: last PENDING_WINDOW_DAYS days by the date shown on the
                # card ("Rejected on" = updated_at, falling back to created_at).
                if target_status == "REJECTED":
                    stmt = stmt.where(func.coalesce(RequirementConsultantMatch.updated_at, RequirementConsultantMatch.created_at) >= pending_cutoff)
        if consultant_id:
            c_ids = [int(cid.strip()) for cid in consultant_id.split(',') if cid.strip().isdigit()][:100]
            if c_ids:
                stmt = stmt.where(RequirementConsultantMatch.consultant_id.in_(c_ids))
        if normalized_search:
            pattern = f"%{normalized_search}%"
            stmt = stmt.where(or_(
                _normalize_ws_col(Requirement.role).ilike(pattern),
                _normalize_ws_col(func.coalesce(Requirement.client, Requirement.vendor)).ilike(pattern),
                _normalize_ws_col(Consultant.full_name).ilike(pattern),
                _normalize_ws_col(Consultant.email).ilike(pattern),
            ))
        if current_user.role == "CONSULTANT":
            stmt = stmt.where(RequirementConsultantMatch.consultant_id == (cons_obj.id if cons_obj else -1))
            # Private requirement scoping for consultant:
            # Consultant sees matches from public jobs OR jobs received by their assigned recruiter(s) or their own email
            if consultant_allowed_emails:
                stmt = stmt.where(
                    public_or_own_clause(Requirement.mode, Requirement.account_email, _modes, consultant_allowed_emails)
                )
            else:
                stmt = stmt.where(public_clause(Requirement.mode, Requirement.account_email, _modes))

        elif current_user.role == "RECRUITER":
            if recruiter_assigned_ids:
                stmt = stmt.where(RequirementConsultantMatch.consultant_id.in_(recruiter_assigned_ids))
            else:
                stmt = stmt.where(RequirementConsultantMatch.consultant_id == -1)
            # Private requirement scoping for recruiter:
            # Recruiter sees matches from public jobs + private jobs matching their own email
            user_email = (current_user.email or "").lower().strip()
            stmt = stmt.where(
                public_or_own_clause(Requirement.mode, Requirement.account_email, _modes, user_email)
            )
        return stmt

    # ---- same-job copy collapse (see COLLAPSE_SAME_JOB_COPIES) -------------
    # Postgres only (extract(epoch ...)); anything else behaves exactly as before.
    collapse_copies = (
        COLLAPSE_SAME_JOB_COPIES
        and not show_all_statuses
        and target_status in ("MATCHING", "NOT_ELIGIBLE")
        and db.get_bind().dialect.name == "postgresql"
    )
    collapse_lookback = datetime.now(timezone.utc) - timedelta(
        days=PENDING_WINDOW_DAYS + _COLLAPSE_LOOKBACK_EXTRA_DAYS
    )

    def _collapsed(cols):
        """The normal filtered rows (_base_stmt) with each consultant's copies of
        the same job ranked, then only the rank-1 copy kept. The window sees the
        rows BEFORE the status filter, ranking a copy the consultant already
        applied for first, then one they rejected, then a normal pending one (a
        not-eligible copy last), then the public copy, then the
        earliest -- so a decision made on any copy keeps the job out of Pending
        instead of letting another copy re-appear. The status / time filters are
        applied after the ranking. Window and filter sit in ONE query block (no
        join to a second derived table), so the planner cannot pick a per-row
        re-scan of the window."""
        rn = func.row_number().over(
            partition_by=[RequirementConsultantMatch.consultant_id, _same_job_key()],
            order_by=[
                case(
                    (has_sent_app, 0),
                    (RequirementConsultantMatch.status == "APPLIED", 0),
                    (RequirementConsultantMatch.status == "REJECTED", 1),
                    (RequirementConsultantMatch.status == "NOT_ELIGIBLE", 3),
                    else_=2,
                ),
                case((public_clause(Requirement.mode, Requirement.account_email, _modes), 0), else_=1),
                Requirement.id.asc(),
                RequirementConsultantMatch.id.asc(),
            ],
        )
        sq = _base_stmt(select(
            *cols,
            RequirementConsultantMatch.status.label("_st"),
            has_sent_app.label("_app"),
            RequirementConsultantMatch.created_at.label("_ca"),
            rn.label("_rn"),
        ), with_status=False).where(RequirementConsultantMatch.created_at >= collapse_lookback).subquery()
        conds = [
            sq.c._rn == 1,
            sq.c._st == target_status,
            sq.c._app.is_(False),
            sq.c._ca >= pending_cutoff,
        ]
        return sq, conds

    # PAGINATION BY REQUIREMENT ("pagination shows fewer than 100"): a page
    # used to be 100 match ROWS, which the UI then folded into requirement
    # cards -- so a page showed far fewer than 100 cards, a requirement's
    # candidates could be split across two pages, and the "N to apply"
    # badge disagreed with the "N matched" pill. A page is now `pageSize`
    # REQUIREMENTS, each with ALL of its matching rows (same filters).
    #
    # Step 1: rank the requirements that have at least one row passing the
    # filters (newest match first) and page over THAT list. count(*) over()
    # runs after GROUP BY, so it is the number of requirements; the summed
    # per-group row counts give the number of match rows.
    if collapse_copies:
        _sq, _conds = _collapsed([
            RequirementConsultantMatch.requirement_id.label("rid"),
            RequirementConsultantMatch.created_at.label("created_at"),
            RequirementConsultantMatch.id.label("mid"),
        ])
        rank_stmt = (
            select(
                _sq.c.rid,
                func.max(_sq.c.created_at).label("latest"),
                func.count().over().label("_total_reqs"),
                func.sum(func.count(_sq.c.mid)).over().label("_total_rows"),
                func.array_agg(_sq.c.mid).label("_mids"),
            )
            .where(*_conds)
            .group_by(_sq.c.rid)
            .order_by(func.max(_sq.c.created_at).desc(), _sq.c.rid.desc())
            .offset((page - 1) * pageSize)
            .limit(pageSize)
        )
    else:
        rank_stmt = _base_stmt(select(
            RequirementConsultantMatch.requirement_id.label("rid"),
            func.max(RequirementConsultantMatch.created_at).label("latest"),
            func.count().over().label("_total_reqs"),
            func.sum(func.count(RequirementConsultantMatch.id)).over().label("_total_rows"),
        ))
        rank_stmt = (
            rank_stmt.group_by(RequirementConsultantMatch.requirement_id)
            .order_by(
                func.max(RequirementConsultantMatch.created_at).desc(),
                RequirementConsultantMatch.requirement_id.desc(),
            )
            .offset((page - 1) * pageSize)
            .limit(pageSize)
        )
    rank_rows = (await db.execute(rank_stmt)).mappings().all()

    if rank_rows:
        total_count = int(rank_rows[0]["_total_reqs"] or 0)
        total_rows = int(rank_rows[0]["_total_rows"] or 0)
    elif page > 1:
        # Page past the end: no rows to read the totals from, so count them.
        if collapse_copies:
            _csq, _cconds = _collapsed([
                RequirementConsultantMatch.requirement_id.label("rid"),
                RequirementConsultantMatch.id.label("mid"),
            ])
            count_stmt = select(func.count(func.distinct(_csq.c.rid)), func.count(_csq.c.mid)).where(*_cconds)
        else:
            count_stmt = _base_stmt(select(
                func.count(func.distinct(RequirementConsultantMatch.requirement_id)),
                func.count(RequirementConsultantMatch.id),
            ).select_from(RequirementConsultantMatch))
        c_reqs, c_rows = (await db.execute(count_stmt)).one()
        total_count, total_rows = int(c_reqs or 0), int(c_rows or 0)
    else:
        total_count, total_rows = 0, 0

    page_req_ids = [r["rid"] for r in rank_rows]
    req_rank = {rid: i for i, rid in enumerate(page_req_ids)}

    # Step 2: every row (same filters) for exactly those requirements.
    rows = []
    if page_req_ids:
        stmt = _base_stmt(select(
            RequirementConsultantMatch.id,
            RequirementConsultantMatch.requirement_id,
            Requirement.role.label("requirement_title"),
            func.coalesce(Requirement.client, Requirement.vendor).label("requirement_company"),
            Requirement.vendor_email.label("requirement_vendor_email"),
            Requirement.raw_email_id,
            Requirement.account_email,
            Requirement.mode,
            RequirementConsultantMatch.consultant_id,
            Consultant.full_name.label("consultant_name"),
            Consultant.email.label("consultant_email"),
            RequirementConsultantMatch.match_score,
            RequirementConsultantMatch.score_breakdown,
            RequirementConsultantMatch.match_reason,
            RequirementConsultantMatch.status,
            RequirementConsultantMatch.resume_status,
            RequirementConsultantMatch.created_at,
            RequirementConsultantMatch.updated_at,
            has_sent_app.label("has_sent_application"),
        )).where(RequirementConsultantMatch.requirement_id.in_(page_req_ids))
        if collapse_copies:
            # Only the copies the rank step kept (one array parameter, so the
            # driver's bind-parameter limit can never be hit).
            _keep_mids = [m for r in rank_rows for m in (r["_mids"] or [])]
            stmt = stmt.where(
                RequirementConsultantMatch.id == any_(bindparam("keep_mids", _keep_mids, type_=ARRAY(BigInteger)))
            )
        rows = list((await db.execute(stmt)).mappings().all())
        # Keep each requirement's rows together, in page order, best score first.
        rows.sort(key=lambda r: (
            req_rank.get(r["requirement_id"], len(req_rank)),
            -(_safe_float(r["match_score"]) or 0.0),
            -(r["id"] or 0),
        ))

    # PERF: Batch-load the "N matched" and "N more rejected" counts for the
    # current page's unique requirements in one quick grouped query, rather
    # than running 2 correlated subqueries per row.
    req_ids = list({row["requirement_id"] for row in rows if row["requirement_id"]})
    match_totals: dict[int, int] = {}
    rejected_totals: dict[int, int] = {}
    if req_ids:
        counts_stmt = (
            select(
                RequirementConsultantMatch.requirement_id,
                func.count(RequirementConsultantMatch.id)
                .filter(RequirementConsultantMatch.status.in_(("MATCHING", "APPLIED")))
                .label("match_total"),
                func.count(RequirementConsultantMatch.id)
                .filter(RequirementConsultantMatch.status == "REJECTED")
                .label("rejected_total"),
            )
            .where(RequirementConsultantMatch.requirement_id.in_(req_ids))
            .group_by(RequirementConsultantMatch.requirement_id)
        )
        counts_res = await db.execute(counts_stmt)
        for c_row in counts_res.all():
            match_totals[c_row.requirement_id] = c_row.match_total
            rejected_totals[c_row.requirement_id] = c_row.rejected_total

    # Which Gmail accounts received a copy of each job shown. Admin sees all;
    # recruiter / consultant only public ones plus the private mailboxes they
    # are already allowed to see (their own / assigned recruiters').
    admin_accounts = collapse_copies and bool(page_req_ids)
    if current_user.role == "ADMIN":
        _allowed_priv = None
    elif current_user.role == "CONSULTANT":
        _allowed_priv = set(consultant_allowed_emails or [])
    else:
        _allowed_priv = {(current_user.email or "").lower().strip()}
    received_by_req = await _received_accounts_for(db, page_req_ids, _modes, _allowed_priv) if admin_accounts else {}

    output = [
        {
            "id": row["id"],
            "requirement_id": row["requirement_id"],
            "requirement_title": row["requirement_title"],
            "requirement_company": row["requirement_company"],
            "requirement_vendor_email": row["requirement_vendor_email"],
            "raw_email_id": row["raw_email_id"],
            "account_email": row["account_email"],
            "mode": effective_mode(row["mode"], row["account_email"], _modes),
            "consultant_id": row["consultant_id"],
            "consultant_name": row["consultant_name"],
            "consultant_email": row["consultant_email"],
            "match_score": _safe_float(row["match_score"]),
            "score_breakdown": row["score_breakdown"] or {},
            "match_reason": row["match_reason"],
            "status": (
                "APPLIED"
                if row["has_sent_application"] and row["status"] in ("MATCHING", "NOT_ELIGIBLE")
                else row["status"]
            ),
            "resume_status": row["resume_status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "requirement_match_total": match_totals.get(row["requirement_id"], 0),
            "requirement_rejected_total": rejected_totals.get(row["requirement_id"], 0),
            **({"received_accounts": received_by_req.get(row["requirement_id"], [])} if admin_accounts else {}),
        }
        for row in rows
    ]

    return {
        "matches": output,
        # `total` / `totalPages` count REQUIREMENTS (what a page is made of);
        # `totalMatches` is the number of candidate-match rows across all pages.
        "total": total_count,
        "totalMatches": total_rows,
        "page": page,
        "pageSize": pageSize,
        "totalPages": (total_count + pageSize - 1) // pageSize if total_count else 1,
    }


async def _load_match_for_action(db: AsyncSession, match_id: int, current_user: User) -> RequirementConsultantMatch:
    result = await db.execute(select(RequirementConsultantMatch).where(RequirementConsultantMatch.id == match_id))
    match = result.scalars().first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")

    if current_user.role == "CONSULTANT":
        cons_check = await db.execute(
            select(Consultant.id).where(
                Consultant.id == match.consultant_id,
                Consultant.user_id == current_user.id,
            )
        )
        cons_id = cons_check.scalars().first()
        if not cons_id:
            raise HTTPException(status_code=404, detail="Match not found")

        # Verify requirement mode visibility for consultant
        req_res = await db.execute(select(Requirement.mode, Requirement.account_email).where(Requirement.id == match.requirement_id))
        req_row = req_res.first()
        if req_row and effective_mode(req_row[0], req_row[1], await load_account_modes(db)) == "private":
            req_acc = (req_row[1] or "").lower().strip()
            user_email = (current_user.email or "").lower().strip()
            if req_acc != user_email:
                cons_obj = (await db.execute(select(Consultant).where(Consultant.id == cons_id))).scalars().first()
                rec_assigned_q = select(User.email).join(
                    RecruiterConsultant, RecruiterConsultant.recruiter_id == User.id
                ).where(
                    RecruiterConsultant.consultant_id == cons_id,
                    RecruiterConsultant.is_active == True,
                )
                rec_emails = {r[0].lower().strip() for r in (await db.execute(rec_assigned_q)).all() if r[0]}
                if cons_obj and cons_obj.sales_recruiter_user_id:
                    sr_res = await db.execute(select(User.email).where(User.id == cons_obj.sales_recruiter_user_id))
                    sr_email = sr_res.scalar_one_or_none()
                    if sr_email:
                        rec_emails.add(sr_email.lower().strip())
                if req_acc not in rec_emails:
                    raise HTTPException(status_code=403, detail="Not authorized to act on this private match")

    elif current_user.role == "RECRUITER":
        assigned_check = await db.execute(
            select(RecruiterConsultant.id).where(
                RecruiterConsultant.recruiter_id == current_user.id,
                RecruiterConsultant.consultant_id == match.consultant_id,
                RecruiterConsultant.is_active == True,
            )
        )
        if not assigned_check.scalars().first():
            raise HTTPException(status_code=404, detail="Match not found")

        # Verify requirement mode visibility for recruiter
        req_res = await db.execute(select(Requirement.mode, Requirement.account_email).where(Requirement.id == match.requirement_id))
        req_row = req_res.first()
        if req_row and effective_mode(req_row[0], req_row[1], await load_account_modes(db)) == "private":
            req_acc = (req_row[1] or "").lower().strip()
            user_email = (current_user.email or "").lower().strip()
            if req_acc != user_email:
                raise HTTPException(status_code=403, detail="Not authorized to act on this private match")

    return match


@router.post("/{match_id}/apply")
async def mark_match_applied(
    match_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Mark a match as applied. Scoped to the caller's own/assigned consultants.

    Also allowed from NOT_ELIGIBLE — the engine's disqualification is a
    signal, not a hard block; a recruiter can still choose to push an
    application through for a match the engine flagged as no longer
    meeting the automatic criteria.
    """
    match = await _load_match_for_action(db, match_id, current_user)

    if match.status not in ("MATCHING", "NOT_ELIGIBLE"):
        raise HTTPException(status_code=400, detail="Only matching or no-longer-eligible rows can be applied")

    match.status = "APPLIED"
    await db.commit()
    return {"success": True}


@router.patch("/{match_id}/reject")
async def reject_match(
    match_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Reject a match, hiding it from the default Pending Applications view."""
    match = await _load_match_for_action(db, match_id, current_user)

    if match.status != "MATCHING":
        raise HTTPException(status_code=400, detail="Only currently-matching rows can be rejected")

    match.status = "REJECTED"
    await db.commit()
    return {"success": True, "message": "Match rejected successfully"}


async def _restore_one(db: AsyncSession, match_id: int, current_user: User) -> None:
    """REJECTED -> MATCHING for one match. Does not commit."""
    match = await _load_match_for_action(db, match_id, current_user)

    if match.status != "REJECTED":
        raise HTTPException(status_code=400, detail="Only rejected rows can be restored")

    match.status = "MATCHING"


@router.patch("/{match_id}/restore")
async def restore_match(
    match_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Undo a reject: move a REJECTED match back to MATCHING."""
    await _restore_one(db, match_id, current_user)
    await db.commit()
    return {"success": True, "message": "Match restored successfully"}


class BulkRestoreRequest(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=500)


@router.post("/restore-bulk")
async def restore_matches_bulk(
    body: BulkRestoreRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Restore many rejected matches in one request ("Restore all").

    Each row follows the single-row rules above; a row that can't be restored
    is reported in `failed` and does not stop the others.
    """
    ok_ids: list[int] = []
    failed: list[dict] = []
    for match_id in dict.fromkeys(body.ids):
        try:
            await _restore_one(db, match_id, current_user)
            ok_ids.append(match_id)
        except HTTPException as exc:
            failed.append({"id": match_id, "detail": exc.detail})
    await db.commit()
    return {"ok_ids": ok_ids, "failed": failed}